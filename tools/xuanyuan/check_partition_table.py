#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在 fastboot 模式下读取分区表，判断是官方还是伪回锁 GPT。

这是只读检测工具，不会执行 flash/erase/reboot 等写操作。

判定规则（Xiaomi 15 Ultra / PABL-FB NO_AVB）：
  - 官方分区表: 存在 vbmeta_a / pvmfw_a / pvmfw_b，且没有伪回锁标记
  - 伪回锁分区表: 存在 xbmeta_a/xbmeta_b 或 qvmfw_a/qvmfw_b（兼容旧的 xvmfw_*）
  - 两者同时存在: 混合/异常
  - 都不存在: 未知

退出码:
  0 = 官方分区表
  2 = 伪回锁分区表
  3 = 未知或混合分区表
  1 = 无法连接 fastboot / 工具错误
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Set, Tuple

OFFICIAL_MARKERS = ("vbmeta_a", "pvmfw_a", "pvmfw_b")
FAKELOCK_MARKERS = (
    "xbmeta_a", "xbmeta_b", "qvmfw_a", "qvmfw_b", "xvmfw_a", "xvmfw_b",
)
PROBE_NAMES = tuple(dict.fromkeys(OFFICIAL_MARKERS + FAKELOCK_MARKERS))

PARTITION_RE = re.compile(
    r"partition-(?:size|type)\s*:\s*([^:\s]+)\s*:", re.IGNORECASE
)


def log(message: str = "") -> None:
    print(message, flush=True)


def find_fastboot(override: str | None) -> str:
    if override:
        return override
    here = Path(__file__).resolve().parent
    if os.name == "nt":
        candidates = [
            here / "fakelock" / "fastboot.exe",
            here / "bin" / "fastboot.exe",
            here / "fastboot.exe",
        ]
        for candidate in candidates:
            if candidate.exists():
                return str(candidate)
        found = shutil.which("fastboot.exe") or shutil.which("fastboot")
        return found or "fastboot.exe"
    found = shutil.which("fastboot")
    return found or "fastboot"


def run_fastboot(fastboot: str, args: List[str], serial: str | None = None,
                 timeout: int = 60) -> Tuple[int, str]:
    command = [fastboot]
    if serial:
        command += ["-s", serial]
    command += args
    try:
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError:
        return 127, f"找不到 fastboot 可执行文件: {fastboot}"
    except PermissionError as e:
        return 126, f"无法执行 fastboot: {e}"
    except subprocess.TimeoutExpired as e:
        out = e.stdout or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        return 124, out + f"\nfastboot 超时 ({timeout}s): {' '.join(command)}"
    except Exception as e:  # noqa: BLE001
        return 1, f"调用 fastboot 失败: {e}"
    return completed.returncode, completed.stdout or ""


def parse_devices(output: str) -> List[str]:
    devices: List[str] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = re.match(r"^(\S+)\s+fastboot(?:\s|$)", line, re.IGNORECASE)
        if match:
            devices.append(match.group(1))
    return devices


def parse_partition_names(output: str) -> Set[str]:
    names: Set[str] = set()
    for raw in output.splitlines():
        line = raw.replace("\r", "").strip()
        line = re.sub(r"^\(bootloader\)\s*", "", line, flags=re.IGNORECASE)
        match = PARTITION_RE.search(line)
        if match:
            names.add(match.group(1))
    return names


def probe_partition(fastboot: str, serial: str, name: str) -> bool:
    rc, output = run_fastboot(
        fastboot,
        ["getvar", f"partition-size:{name}"],
        serial=serial,
        timeout=20,
    )
    pattern = re.compile(
        r"partition-size:" + re.escape(name) +
        r":\s*(0x[0-9a-fA-F]+|\d+)", re.IGNORECASE
    )
    for line in output.splitlines():
        match = pattern.search(line.strip())
        if match:
            try:
                size = int(match.group(1), 0)
            except ValueError:
                continue
            if size > 0:
                return True
    return False


def parse_current_slot(output: str) -> str | None:
    match = re.search(r"current-slot\s*:\s*([ab])\b", output, re.IGNORECASE)
    return match.group(1).lower() if match else None


def classify(names: Set[str]) -> Tuple[str, List[str], List[str]]:
    official = [name for name in OFFICIAL_MARKERS if name in names]
    fakelock = [name for name in FAKELOCK_MARKERS if name in names]
    if official and fakelock:
        return "mixed", official, fakelock
    if fakelock:
        return "fakelock", official, fakelock
    if official:
        return "official", official, fakelock
    return "unknown", official, fakelock


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="读取 fastboot 设备分区表，判断官方或伪回锁分区表（只读）"
    )
    parser.add_argument("--fastboot", help="fastboot 可执行文件路径")
    parser.add_argument("--serial", help="设备序列号（多设备时指定）")
    parser.add_argument("--verbose", action="store_true", help="显示 fastboot 原始输出")
    parser.add_argument("--timeout", type=int, default=60, help="getvar all 超时秒数")
    args = parser.parse_args(argv)

    fastboot = find_fastboot(args.fastboot)
    log("=" * 56)
    log("  Xiaomi 15 Ultra / 高通 fastboot 分区表检测")
    log("=" * 56)
    log(f"fastboot: {fastboot}")

    rc, device_output = run_fastboot(fastboot, ["devices"], timeout=20)
    devices = parse_devices(device_output) if rc == 0 else []
    if not devices:
        log("未检测到 fastboot 设备。")
        log("请先让手机进入 fastboot 模式，并确认 USB 驱动正常。")
        if device_output.strip():
            log("fastboot 输出:")
            log(device_output.strip())
        return 1

    serial = args.serial
    if serial:
        if serial not in devices:
            log(f"指定的序列号不在 fastboot devices 中: {serial}")
            log("当前在线设备: " + ", ".join(devices))
            return 1
    elif len(devices) == 1:
        serial = devices[0]
    else:
        log("检测到多个 fastboot 设备，请使用 --serial 指定:")
        for item in devices:
            log(f"  {item}")
        return 1

    log(f"设备序列号: {serial}")
    rc, all_output = run_fastboot(
        fastboot, ["getvar", "all"], serial=serial, timeout=args.timeout
    )
    if args.verbose:
        log("--- fastboot getvar all ---")
        log(all_output.rstrip())
        log("--- end ---")

    names = parse_partition_names(all_output)
    if not (names & set(PROBE_NAMES)):
        # 某些 fastboot 实现不把物理 GPT 分区放进 getvar all，逐个探测关键分区名。
        for name in PROBE_NAMES:
            if probe_partition(fastboot, serial, name):
                names.add(name)

    rc_slot, slot_output = run_fastboot(
        fastboot, ["getvar", "current-slot"], serial=serial, timeout=20
    )
    slot = parse_current_slot(slot_output)

    log("")
    log(f"读取到的分区条目数: {len(names)}")
    if slot:
        log(f"当前活动槽位: {slot}")
    log("")
    log("官方分区标记:")
    for name in OFFICIAL_MARKERS:
        log(f"  {name:12s}: {'存在' if name in names else '不存在'}")
    log("伪回锁分区标记:")
    for name in FAKELOCK_MARKERS:
        log(f"  {name:12s}: {'存在' if name in names else '不存在'}")

    kind, official, fakelock = classify(names)
    log("")
    log("-" * 56)
    if kind == "official":
        log("结论：官方分区表")
        log("依据：检测到 vbmeta_a/pvmfw 等官方布局标记，未发现伪回锁标记。")
        code = 0
    elif kind == "fakelock":
        log("结论：伪回锁分区表")
        log("依据：检测到 " + ", ".join(fakelock) + "（PABL-FB NO_AVB 布局）。")
        code = 2
    elif kind == "mixed":
        log("结论：混合/异常分区表")
        log("依据：同时检测到官方标记和伪回锁标记，请不要继续刷机。")
        log("官方标记: " + ", ".join(official))
        log("伪回锁标记: " + ", ".join(fakelock))
        code = 3
    else:
        log("结论：未知分区表")
        log("未检测到官方或伪回锁的关键分区标记。请确认 fastboot 能返回完整分区表。")
        code = 3
    log("-" * 56)
    return code


if __name__ == "__main__":
    sys.exit(main())
