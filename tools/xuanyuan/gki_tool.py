#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GKI boot 修补与伪回锁测试工具。

用途：
  1. inspect  检查 GKI boot 镜像的 header / kernel version / AVB 状态。
  2. patch    清理 GKI_boot.img 中 stock-boot 遗留的零填充和旧 AVB 块，再用 romtool
               自签 AVB key 重签为 PABL-FB trailing 校验接受的标准 GKI 布局。
               注意：这里只修补 boot 镜像布局/AVB，不会改内核代码。
  3. test     在已进入伪回锁 GPT + PABL-FB Fastboot 的设备上，把 GKI 作为
               kernel_boot_ab 尾随内核刷入，重启后通过 adb 检查 GKI 与绿色/锁定状态。

示例（WSL / Linux）：
  python3 bin/flash/gki_tool.py inspect bin/config/GKI_boot.img --stock bin/flash/fakelock/boot.img
  python3 bin/flash/gki_tool.py patch bin/config/GKI_boot.img -o /tmp/GKI_boot_clean.img
  python3 bin/flash/gki_tool.py test /tmp/GKI_boot_clean.img            # dry-run
  python3 bin/flash/gki_tool.py test /tmp/GKI_boot_clean.img --apply    # 真机测试

  配合 trailing_boot_tool.py，可把清理后的 GKI 作为尾随 boot 与 PABL-FB 前段离线打包。

Windows 可直接运行 bin/flash/GKI测试工具.bat（会暂停显示输出）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent                 # packaged flash fallback
for _candidate in (HERE, HERE.parent, HERE.parents[1]):
    if (_candidate / "bin" / "config" / "GKI_boot.img").exists():
        ROOT = _candidate
        break
AVBTOOL = ROOT / "bin" / "avb" / "avbtool.py"
CONFIG = ROOT / "bin" / "config" / "romtool_config.json"
DEFAULT_GKI = ROOT / "bin" / "config" / "GKI_boot.img"
if not DEFAULT_GKI.exists() and (HERE / "images" / "GKI_boot.img").exists():
    DEFAULT_GKI = HERE / "images" / "GKI_boot.img"
DEFAULT_STOCK = HERE / "fakelock" / "boot.img"


def run(cmd: Sequence[str], timeout: int = 300) -> Tuple[int, str]:
    try:
        p = subprocess.run(
            list(map(str, cmd)),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return p.returncode, p.stdout or ""
    except FileNotFoundError:
        return 127, f"找不到可执行文件: {cmd[0]}"
    except subprocess.TimeoutExpired as e:
        out = e.stdout or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        return 124, out + "\n命令超时: " + " ".join(map(str, cmd))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_boot_header(path: Path) -> Dict[str, object]:
    data = path.open("rb").read(4096)
    if data[:8] != b"ANDROID!":
        raise ValueError(f"{path}: 不是 Android bootimg")
    import struct
    return {
        "kernel_size": struct.unpack_from("<I", data, 8)[0],
        "ramdisk_size": struct.unpack_from("<I", data, 12)[0],
        "os_version_raw": struct.unpack_from("<I", data, 16)[0],
        "header_size": struct.unpack_from("<I", data, 20)[0],
        "header_version": struct.unpack_from("<I", data, 40)[0],
    }


def pure_payload_end(path: Path) -> int:
    """Return the Android boot payload end using the same v3/v4 rules as PABL-FB."""
    import struct
    data = path.open("rb").read(4096)
    if data[:8] != b"ANDROID!":
        raise ValueError(f"{path}: 不是 Android bootimg")
    kernel_size = struct.unpack_from("<I", data, 8)[0]
    ramdisk_size = struct.unpack_from("<I", data, 12)[0]
    header_version = struct.unpack_from("<I", data, 40)[0]
    if header_version <= 2:
        raise ValueError("本工具只支持 Android boot header v3/v4")
    if header_version == 4:
        sig_size = struct.unpack_from("<I", data, 1580)[0]
    else:
        sig_size = 0
    return 4096 + ((kernel_size + 4095) // 4096) * 4096 + ((ramdisk_size + 4095) // 4096) * 4096 + ((sig_size + 4095) // 4096) * 4096


def kernel_version(path: Path) -> Optional[str]:
    with path.open("rb") as f:
        data = f.read(64 * 1024 * 1024)
    pos = data.find(b"Linux version ")
    if pos < 0:
        return None
    end = data.find(b"\0", pos)
    if end < 0:
        end = min(len(data), pos + 300)
    s = data[pos:end].split(b"\n", 1)[0].decode("utf-8", "replace").strip()
    return s


def avb_info(path: Path) -> Dict[str, object]:
    rc, text = run([sys.executable, str(AVBTOOL), "info_image", "--image", str(path)], 120)
    result: Dict[str, object] = {"raw": text, "rc": rc}
    m = re.search(r"Original image size:\s+(\d+)", text)
    if m:
        result["original_size"] = int(m.group(1))
    m = re.search(r"Public key \(sha1\):\s*([0-9a-fA-F]+)", text)
    if m:
        result["key_sha1"] = m.group(1)
    m = re.search(r"Image Size:\s+(\d+)", text)
    if m:
        result["descriptor_size"] = int(m.group(1))
    m = re.search(r"Digest:\s*([0-9a-fA-F]+)", text)
    if m:
        result["descriptor_digest"] = m.group(1)
    result["props"] = {
        k.strip(): v
        for k, v in re.findall(r"Prop:\s*(.*?)\s*->\s*'([^']*)'", text)
    }
    return result


def avb_verify(path: Path) -> Tuple[bool, str]:
    """Verify the embedded boot AVB hash descriptor without requiring Windows OpenSSL.

    avbtool.py's cryptographic signature check shells out to the Unix `openssl`
    binary. Windows does not ship it, so use avbtool's own parser to read the
    hash descriptor and recompute SHA256(salt || image[0:image_size]) with
    hashlib. This checks the actual GKI payload hash; signatures are separately
    covered by the known AVB key sha1 shown by inspect.
    """
    try:
        from importlib.machinery import SourceFileLoader
        mod = SourceFileLoader("gki_tool_avbtool", str(AVBTOOL)).load_module()
        tool = mod.Avb()
        _, _header, descs, _ = tool._parse_image(mod.ImageHandler(str(path), read_only=True))
        desc = None
        for d in descs:
            if isinstance(d, mod.AvbHashDescriptor) and d.partition_name == "boot":
                desc = d
                break
        if desc is None:
            return False, "AVB hash descriptor for partition boot not found"
        data = path.read_bytes()
        if desc.image_size > len(data):
            return False, f"AVB descriptor image_size {desc.image_size} exceeds file {len(data)}"
        ha = hashlib.new(desc.hash_algorithm)
        ha.update(desc.salt)
        ha.update(data[:desc.image_size])
        got = ha.hexdigest()
        expected = bytes(desc.digest).hex()
        if got != expected:
            return False, f"{desc.hash_algorithm} digest does not match descriptor (got {got}, expected {expected})"
        return True, f"{desc.partition_name}: AVB {desc.hash_algorithm} hash OK for {desc.image_size} bytes"
    except Exception as e:  # noqa: BLE001
        return False, f"AVB hash check error: {e}"


def inspect_one(path: Path, stock: Optional[Path] = None) -> Dict[str, object]:
    print("=" * 64)
    print(f"GKI boot 镜像: {path}")
    print(f"大小: {path.stat().st_size:,} bytes")
    print(f"SHA256: {sha256_file(path)}")
    try:
        hdr = parse_boot_header(path)
    except Exception as e:  # noqa: BLE001
        print(f"boot header 解析失败: {e}")
        return {"ok": False}
    print(f"boot header version: {hdr['header_version']}  header_size: {hdr['header_size']}")
    print(f"kernel_size: {hdr['kernel_size']:,}  ramdisk_size: {hdr['ramdisk_size']:,}  os_version_raw: {hdr['os_version_raw']:#x}")
    kv = kernel_version(path)
    print("kernel version: " + (kv or "(未找到 Linux version)"))
    info = avb_info(path)
    print(f"AVB key sha1: {info.get('key_sha1', '?')}")
    print(f"AVB original image size: {info.get('original_size', '?')}  descriptor image size: {info.get('descriptor_size', '?')}")
    print(f"AVB descriptor digest: {info.get('descriptor_digest', '?')}")
    try:
        pure = pure_payload_end(path)
        print(f"Android PurePayloadEnd: 0x{pure:x}")
        orig = info.get("original_size")
        if isinstance(orig, int) and orig > pure + 0x10000:
            print("提示: AVB 元数据与原 payload 之间有较大零填充（stock boot 布局带旧 AVB 块）；")
            print("      PABL-FB trailing 校验可能拒绝，请先运行 patch 清理并重签。")
    except Exception as e:  # noqa: BLE001
        print(f"PurePayloadEnd 计算失败: {e}")
    for k, v in info.get("props", {}).items():
        print(f"  {k} = {v}")
    ok, text = avb_verify(path)
    print("AVB hash: " + ("OK" if ok else "FAILED / STALE"))
    if not ok:
        for line in text.splitlines():
            if any(x in line.lower() for x in ("does not match", "error", "failed", "not found")):
                print("  " + line.strip())
    if stock and stock.exists():
        skv = kernel_version(stock)
        print("-" * 64)
        print(f"原厂 boot: {stock}")
        print("stock kernel version: " + (skv or "(未找到 Linux version)"))
        sh = parse_boot_header(stock)
        print(f"stock kernel_size: {sh['kernel_size']:,}  ramdisk_size: {sh['ramdisk_size']:,}")
        print("kernel version 是否相同:", kv == skv)
    print("=" * 64)
    return {"ok": ok, "header": hdr, "kernel_version": kv, "avb": info}


class ConfigAdapter:
    def __init__(self, cfg: Dict[str, object]):
        self.cfg = cfg

    def get(self, key: str, default: object = None) -> object:
        if key == "avb_settings":
            return self.cfg.get("avb_settings", default)
        return self.cfg.get(key, default)


def patch_image(source: Path, output: Path) -> int:
    source = source.resolve()
    output = output.resolve()
    if source == output:
        print("错误: 输出文件不能和输入文件相同，以免破坏原始 GKI。")
        return 1
    if not source.exists():
        print(f"错误: 找不到 GKI: {source}")
        return 1
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"读取 romtool 配置失败: {e}")
        return 1
    output.parent.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(ROOT / "bin" / "pymake"))
    try:
        from SelfSignAvb import SelfSignAvb
    except Exception as e:  # noqa: BLE001
        print(f"导入 SelfSignAvb 失败: {e}")
        return 1
    signer = SelfSignAvb(str(ROOT), ConfigAdapter(cfg))
    with tempfile.TemporaryDirectory(prefix="gki_tool_sign_") as td:
        signer.work = Path(td)
        try:
            pure = pure_payload_end(source)
            source_data = source.read_bytes()
            if len(source_data) < pure:
                raise ValueError("boot 镜像被截断")
            orig_size = avb_info(source).get("original_size")
            # Only clean the unusual >64 KiB zero gap of the custom GKI inside
            # the stock boot layout. A normal stock boot has a 16 KiB GKI
            # signature gap and must keep its original AVB/signature layout.
            clean_gap = isinstance(orig_size, int) and orig_size > pure + 0x10000
            mod = signer._load_avbtool()
            _, header, descs, _ = signer._parse_image(source)
            orig_desc = signer._descriptor_for(descs, "AvbHashDescriptor", "boot")
            props = []
            for d in descs:
                if isinstance(d, mod.AvbPropertyDescriptor):
                    props.append((d.key, d.value.decode("utf-8", errors="replace")))
            if clean_gap:
                # Strip stock-boot zero padding before the old AVB block. The
                # source GKI_boot.img is a custom kernel inside a stock boot
                # layout: AVB is at the stock kernel end, while the custom GKI
                # payload ends much earlier. PABL-FB's trailing validator only
                # allows <=64 KiB of extra padding, so remove the 216 KiB gap.
                output.write_bytes(source_data[:pure])
                signer._add_hash_footer(
                    output, "boot", source.stat().st_size, bytes(orig_desc.salt).hex(),
                    Path(td) / "GKI_boot_desc.img", key=signer.key,
                    rollback_index=int(header.rollback_index), props=props, flags=signer.flags,
                )
            else:
                shutil.copy2(source, output)
                signer._sign_chain_boot(output, Path(td) / "GKI_boot_desc.img")
            r = signer._verify_chain_boot(output)
        except Exception as e:  # noqa: BLE001
            print(f"重签 GKI AVB 失败: {e}")
            return 1
        print(r.stdout)
        if r.returncode != 0:
            print("重签后的 AVB 验证失败:")
            print(r.stderr)
            return 1
        if clean_gap:
            print(f"已清理 GKI payload 后的 {len(source_data) - pure:,} 字节尾部/旧 AVB 块（kernel 未改动）")
        else:
            print("镜像未检测到 >64 KiB 的 stock-layout GKI 零间隙；保留原 AVB 布局并仅重签。")
    print("GKI AVB 清理/重签成功:")
    print(f"  {output}")
    print(f"  SHA256: {sha256_file(output)}")
    inspect_one(output, DEFAULT_STOCK)
    return 0


def find_fastboot(override: Optional[str] = None) -> str:
    if override:
        return override
    if os.name == "nt":
        for p in (HERE / "fakelock" / "fastboot.exe", HERE / "bin" / "fastboot.exe", HERE / "fastboot.exe"):
            if p.exists():
                return str(p)
        return shutil.which("fastboot.exe") or "fastboot.exe"
    return shutil.which("fastboot") or "fastboot"


def find_adb(override: Optional[str] = None) -> str:
    if override:
        return override
    if os.name == "nt":
        for p in (HERE / "fakelock" / "adb.exe", HERE / "bin" / "adb.exe", HERE / "adb.exe"):
            if p.exists():
                return str(p)
        return shutil.which("adb.exe") or "adb.exe"
    return shutil.which("adb") or "adb"


def pick_serial(fastboot: str, serial: Optional[str]) -> Optional[str]:
    rc, text = run([fastboot, "devices"], 20)
    if rc != 0:
        print(f"无法执行 fastboot devices: {text.strip()}")
        return None
    devices: List[str] = []
    for line in text.splitlines():
        m = re.match(r"^\s*(\S+)\s+fastboot(?:\s|$)", line)
        if m:
            devices.append(m.group(1))
    if serial:
        if serial in devices:
            return serial
        print(f"错误: 指定序列号 {serial} 不在 fastboot devices 中: {devices}")
        return None
    if len(devices) == 1:
        return devices[0]
    if not devices:
        print("未检测到 fastboot 设备。")
        return None
    print("检测到多个 fastboot 设备，请使用 --serial 指定: " + ", ".join(devices))
    return None


def wait_adb(adb: str, serial: Optional[str], timeout: int) -> Optional[str]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        rc, text = run([adb, "devices"], 15)
        devices: List[str] = []
        for line in text.splitlines():
            m = re.match(r"^\s*(\S+)\s+device\s*$", line)
            if m:
                devices.append(m.group(1))
        if serial and serial in devices:
            return serial
        if not serial and len(devices) == 1:
            return devices[0]
        if not serial and len(devices) > 1:
            print("检测到多个 adb 设备，请用 --serial 指定。")
            return None
        time.sleep(2)
    return None


def adb_get(adb: str, serial: str, command: List[str]) -> str:
    rc, text = run([adb, "-s", serial] + command, 30)
    return text.strip()


def test_image(image: Path, fastboot_arg: Optional[str], adb_arg: Optional[str],
               serial_arg: Optional[str], apply: bool, allow_invalid_avb: bool,
               wait_seconds: int, expected_state: str = "auto") -> int:
    image = image.resolve()
    if not image.exists():
        print(f"错误: 找不到 GKI: {image}")
        return 1
    info = inspect_one(image)
    if not info.get("ok", False):
        print("警告: 该 GKI 的 AVB hash/footer 当前无效或仍是旧 digest。")
        if not allow_invalid_avb:
            print("建议先执行: python3 bin/flash/gki_tool.py patch <GKI> -o <输出.img>")
            print("再对输出文件运行 test；如明确要测 NO_AVB 可加 --allow-invalid-avb。")
            return 1
    fastboot = find_fastboot(fastboot_arg)
    serial = pick_serial(fastboot, serial_arg)
    if not serial:
        return 1
    sys.path.insert(0, str(HERE))
    try:
        import check_partition_table as cpt
    except Exception as e:  # noqa: BLE001
        print(f"导入 check_partition_table 失败: {e}")
        return 1
    print("先检查分区表，要求当前必须是伪回锁 GPT（PABL-FB 尾随内核布局）...")
    args = ["--fastboot", fastboot, "--serial", serial]
    state_rc = cpt.main(args)
    if state_rc != 2:
        print("当前不是伪回锁分区表，不能按本流程刷 GKI 尾随内核。")
        print("若现在为官方 GPT，请先运行 线刷.txt 选择 F 或手动切换伪回锁。")
        return 1
    commands = [
        [fastboot, "-s", serial, "flash", "kernel_boot_ab", str(image)],
        [fastboot, "-s", serial, "oem", "set-primary-boot", "android"],
        [fastboot, "-s", serial, "reboot"],
    ]
    print("将执行:")
    for c in commands:
        print("  " + " ".join(c))
    if not apply:
        print("这是 dry-run；确认无误后加 --apply 执行。")
        return 0
    for c in commands:
        print("执行:", " ".join(c))
        rc, text = run(c, 300)
        print(text)
        if rc != 0:
            print(f"命令失败，退出码 {rc}: " + " ".join(c))
            return 1
    adb = find_adb(adb_arg)
    adb_serial = wait_adb(adb, serial, wait_seconds)
    if not adb_serial:
        print("等待 adb 设备超时；如果设备已启动，也可手动运行 adb 检查。")
        return 1
    props = [
        "ro.boot.verifiedbootstate",
        "ro.boot.vbmeta.device_state",
        "ro.boot.veritymode",
        "ro.build.fingerprint",
        "ro.product.device",
        "ro.boot.vbmeta.digest",
    ]
    print("=" * 64)
    print("GKI 启动检查")
    uname = adb_get(adb, adb_serial, ["shell", "uname", "-r"])
    print("uname -r: " + uname)
    kv = info.get("kernel_version") or ""
    kv_token = kv.split("Linux version ", 1)[-1].split(" ", 1)[0] if "Linux version " in kv else ""
    uname_ok = bool(uname and kv_token and kv_token in uname)
    print("内核版本匹配: " + ("YES" if uname_ok else f"NO (expected {kv_token})"))
    values: Dict[str, str] = {}
    for name in props:
        value = adb_get(adb, adb_serial, ["shell", "getprop", name])
        values[name] = value
        print(f"{name}: {value}")
    state = values.get("ro.boot.verifiedbootstate", "")
    device_state = values.get("ro.boot.vbmeta.device_state", "")
    green = state == "green" and device_state == "locked"
    orange = state == "orange" and device_state == "unlocked"
    if expected_state == "green":
        state_ok = green
        mode_label = "伪回锁(GREEN/Locked)"
    elif expected_state == "orange":
        state_ok = orange
        mode_label = "Orange 解锁模式(ORANGE/Unlocked)"
    else:
        state_ok = green or orange
        mode_label = "伪回锁(GREEN/Locked)" if green else ("Orange 解锁模式(ORANGE/Unlocked)" if orange else "未知")
    print("=" * 64)
    print(f"verifiedbootstate: {state or '(空)'}")
    print(f"vbmeta.device_state: {device_state or '(空)'}")
    print(f"期望状态: {expected_state}；状态判定: {'PASS' if state_ok else 'FAIL'}")
    print(f"GKI kernel 版本匹配: {'PASS' if uname_ok else 'FAIL'}")
    ok = state_ok and uname_ok
    print("结论: " + (mode_label + " + GKI 测试 PASS" if ok else "状态 + GKI 测试 FAIL（请查看上面的值）"))
    return 0 if ok else 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="GKI boot AVB 修补与 PABL-FB 伪回锁测试工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("inspect", help="检查 GKI boot header、kernel version 和 AVB 状态")
    p.add_argument("image", nargs="?", default=str(DEFAULT_GKI))
    p.add_argument("--stock", default=str(DEFAULT_STOCK))

    p = sub.add_parser("patch", help="清理 stock 遗留填充并重签 GKI boot chain AVB")
    p.add_argument("image", nargs="?", default=str(DEFAULT_GKI))
    p.add_argument("-o", "--output", default=None)

    p = sub.add_parser("test", help="在伪回锁 PABL-FB 下刷入 GKI 尾随内核并检查启动状态")
    p.add_argument("image", nargs="?", default=str(DEFAULT_GKI))
    p.add_argument("--fastboot", default=None)
    p.add_argument("--adb", default=None)
    p.add_argument("--serial", default=None)
    p.add_argument("--apply", action="store_true", help="真正写入 kernel_boot_ab 并重启（默认只 dry-run）")
    p.add_argument("--allow-invalid-avb", action="store_true", help="允许使用 AVB 校验失败的 GKI 进行 NO_AVB 测试")
    p.add_argument("--wait", type=int, default=180, help="等待 adb 设备的秒数")
    p.add_argument("--expected-state", choices=["auto", "green", "orange"], default="auto",
                   help="期望的 Verified Boot 状态: green=伪回锁; orange=解锁数据兼容; auto=两者皆可")

    args = parser.parse_args(argv)
    if args.command == "inspect":
        image = Path(args.image)
        if not image.exists():
            print(f"找不到: {image}")
            return 1
        info = inspect_one(image, Path(args.stock) if args.stock else None)
        return 0 if info.get("ok") else 2
    if args.command == "patch":
        image = Path(args.image)
        output = Path(args.output) if args.output else image.with_name(image.stem + "_selfsigned.img")
        return patch_image(image, output)
    if args.command == "test":
        return test_image(Path(args.image), args.fastboot, args.adb, args.serial,
                          args.apply, args.allow_invalid_avb, args.wait, args.expected_state)
    return 1


if __name__ == "__main__":
    sys.exit(main())
