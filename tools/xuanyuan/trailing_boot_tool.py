#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 PABL-FB 前段 + 尾随 Android boot / 原厂 boot 打包成可用于测试的 boot 分区镜像。

PABL-FB 的 boot 分区布局（96 MiB，PABL-FB 固件约定）：
  0x000000 .. 0x7FEFFF  PABL-FB 前段（ANDROID!/UEFI Fastboot 镜像）
  0x7FF000 .. 0x7FFFFF  PABT 元数据块（64 字节 + 补零）
  0x800000 .. 0x5FFFFFF 尾随 Android boot（本工具支持 Android boot header v3/v4）

本工具做的是“把原厂 boot 或 GKI 作为尾随内核放进 boot 分区”的离线打包，
不修改 GKI 内核代码，也不替代 PABL-FB 固件。pack 出的 raw boot 镜像可用于：
  - 原厂 Fastboot: fastboot flash boot_ab boot_trailing.img
  - PABL-FB Fastboot: fastboot flash raw_boot_ab boot_trailing.img
请优先在临时 boot 分区/已备份设备上测试。

用法：
  python3 bin/flash/trailing_boot_tool.py pack \
      --front bin/flash/fakelock/xuanyuan_fakelock.img \
      --trailing bin/flash/fakelock/boot.img \
      -o build/boot_trailing_stock.img

  python3 bin/flash/trailing_boot_tool.py pack \
      --front bin/flash/fakelock/xuanyuan_fakelock.img \
      --trailing bin/config/GKI_boot.img \
      -o build/boot_trailing_gki.img

  python3 bin/flash/trailing_boot_tool.py inspect build/boot_trailing_stock.img
"""

from __future__ import annotations

import argparse
import hashlib
import os
import struct
import sys
import zlib
from pathlib import Path
from typing import Dict, Optional

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent if not (HERE.parents[1] / "bin" / "config" / "GKI_boot.img").exists() else HERE.parents[1]
DEFAULT_FRONT = HERE / "fakelock" / "xuanyuan_fakelock.img"
DEFAULT_TRAILING = HERE / "fakelock" / "boot.img"

PAGE = 4096
PABL_META_OFFSET = 0x7FF000
PABL_PAYLOAD_OFFSET = 0x800000
PABL_FRONT_LIMIT = PABL_META_OFFSET
PABL_TRAILING_MAGIC = 0x54424150       # 'PABT' little-endian
PABL_TRAILING_VERSION = 1
PABL_TB_FLAG_ZERO_TRIMMED = 0x02
PABL_TB_FLAG_AVB_COMPACTED = 0x04
PABL_TB_FLAG_LOSSLESS_AVB = 0x08
DEFAULT_PARTITION_SIZE = 100663296     # 96 MiB, xuanyuan boot_a/b
AVB_FOOTER_SIZE = 64
MAX_VBMETA_SIZE = 0x100000
GKI_AVB_EXTRA_MAX = 0x10000


def align_up(value: int, alignment: int) -> int:
    return (value + alignment - 1) // alignment * alignment


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_android_boot(data: bytes) -> Dict[str, int]:
    """Compute PurePayloadEnd exactly like TrailingBoot.c ComputeAndroidBootPayloadEnd()."""
    if len(data) < PAGE:
        raise ValueError("镜像小于 4096 字节")
    if data[:8] != b"ANDROID!":
        raise ValueError("缺少 ANDROID! boot magic")
    kernel_size = struct.unpack_from("<I", data, 8)[0]
    ramdisk_size = struct.unpack_from("<I", data, 12)[0]
    os_version = struct.unpack_from("<I", data, 16)[0]
    header_size = struct.unpack_from("<I", data, 20)[0]
    header_version = struct.unpack_from("<I", data, 40)[0]
    if header_version > 4:
        raise ValueError(f"不支持的 boot header_version={header_version}")
    if header_version <= 2:
        raise ValueError("本工具当前只支持 Android boot header v3/v4（目标设备为 v4）")
    if kernel_size == 0:
        raise ValueError("boot header kernel_size=0")
    total = PAGE + align_up(kernel_size, PAGE) + align_up(ramdisk_size, PAGE)
    if header_version == 4:
        if header_size < 1584:
            raise ValueError(f"v4 header_size 过小: {header_size}")
        # PABL-FB 与 AOSP boot_img_hdr_v4 一致：signature_size 位于 v3 header 末尾。
        sig_size = struct.unpack_from("<I", data, 1580)[0]
        total += align_up(sig_size, PAGE)
    if total > len(data):
        raise ValueError(f"boot 数据被截断: 需要 {total}, 实际 {len(data)}")
    return {
        "header_version": header_version,
        "header_size": header_size,
        "kernel_size": kernel_size,
        "ramdisk_size": ramdisk_size,
        "os_version": os_version,
        "pure_payload_end": total,
    }


def plan_trailing(data: bytes) -> Dict[str, object]:
    """Reproduce PABL-FB ValidateAndPlanTrailingBootImage() structural plan."""
    size = len(data)
    boot = parse_android_boot(data)
    pure = boot["pure_payload_end"]
    plan: Dict[str, object] = {
        **boot,
        "image_size": size,
        "flags": 0,
        "stored_size": pure,
        "has_compacted_avb": False,
        "orig_image_size": 0,
        "orig_vbmeta_offset": 0,
        "orig_partition_size": 0,
        "rewritten_footer": b"",
        "payload": data[:pure],
    }
    if size == pure:
        return plan
    footer_start = size - AVB_FOOTER_SIZE
    footer = data[footer_start:] if footer_start >= 0 else b""
    if size >= pure + AVB_FOOTER_SIZE and footer[:4] == b"AVBf":
        ver_major, ver_minor, orig, vbmeta_off, vbmeta_size = struct.unpack_from(">IIQQQ", footer, 4)
        if ver_major != 1:
            raise ValueError(f"AVB footer version_major={ver_major} 不支持")
        if orig < pure or vbmeta_off < orig or vbmeta_size < 256 or vbmeta_size > MAX_VBMETA_SIZE:
            raise ValueError(
                f"AVB footer 字段非法: orig={orig} vbmeta_off={vbmeta_off} vbmeta_size={vbmeta_size}"
            )
        if vbmeta_off > footer_start or vbmeta_size > footer_start - vbmeta_off:
            raise ValueError("AVB vbmeta 超出镜像 footer 前范围")
        if data[vbmeta_off:vbmeta_off + 4] != b"AVB0":
            raise ValueError("AVB footer 指向的 vbmeta 无 AVB0 magic")
        if orig > pure:
            gap = data[pure:orig]
            first_nz = next((i for i, b in enumerate(gap) if b != 0), None)
            if first_nz is not None:
                # GKI v4 可能在 PurePayloadEnd 后放 4K 对齐的 AVB0 证书块（<=64KiB）
                if not (len(gap) <= GKI_AVB_EXTRA_MAX and len(gap) % PAGE == 0
                        and gap[:4] == b"AVB0"):
                    raise ValueError(f"PurePayloadEnd 到 AVB OriginalSize 之间有非零数据: 0x{pure + first_nz:x}")
        if any(data[orig:vbmeta_off]):
            raise ValueError("AVB OriginalSize 到 vbmeta_off 之间有非零填充")
        if any(data[vbmeta_off + vbmeta_size:footer_start]):
            raise ValueError("AVB vbmeta 到 footer 之间有非零填充")
        compact_size = orig + vbmeta_size + AVB_FOOTER_SIZE
        if compact_size > 0xFFFFFFFF:
            raise ValueError("compact AVB size 溢出 UINT32")
        new_footer = bytearray(footer)
        struct.pack_into(">Q", new_footer, 12, orig)
        struct.pack_into(">Q", new_footer, 20, orig)
        payload = data[:orig] + data[vbmeta_off:vbmeta_off + vbmeta_size] + bytes(new_footer)
        plan.update({
            "flags": PABL_TB_FLAG_AVB_COMPACTED | PABL_TB_FLAG_ZERO_TRIMMED | PABL_TB_FLAG_LOSSLESS_AVB,
            "stored_size": compact_size,
            "has_compacted_avb": True,
            "orig_image_size": orig,
            "orig_vbmeta_offset": vbmeta_off,
            "orig_partition_size": size,
            "rewritten_footer": bytes(new_footer),
            "payload": payload,
            "avb_compacted": True,
        })
        return plan
    # 无 AVB：仅允许 pure payload 后面全部为零的镜像
    if any(data[pure:]):
        first_nz = pure + next(i for i, b in enumerate(data[pure:]) if b != 0)
        raise ValueError(f"尾随载荷后存在非零数据，且不是合法 AVB: 0x{first_nz:x}")
    plan["flags"] = PABL_TB_FLAG_ZERO_TRIMMED
    return plan


def validate_front(path: Path) -> Dict[str, object]:
    data = path.read_bytes()
    if len(data) > PABL_FRONT_LIMIT:
        raise ValueError(f"PABL-FB 前段 {len(data):,} 字节超过 0x7FF000")
    boot = parse_android_boot(data)
    if boot["pure_payload_end"] > PABL_FRONT_LIMIT:
        raise ValueError(
            f"PABL-FB 前段 payload 结束 0x{boot['pure_payload_end']:x} 超过 0x7FF000，可能不是 PABL-FB 镜像"
        )
    return {**boot, "file_size": len(data)}


def pack(front: Path, trailing: Path, output: Path, partition_size: int = DEFAULT_PARTITION_SIZE,
         allow_invalid_avb: bool = False) -> int:
    front = front.resolve()
    trailing = trailing.resolve()
    output = output.resolve()
    if not front.exists():
        print(f"找不到 PABL-FB 前段: {front}")
        return 1
    if not trailing.exists():
        print(f"找不到尾随 boot: {trailing}")
        return 1
    try:
        front_info = validate_front(front)
    except Exception as e:  # noqa: BLE001
        print(f"PABL-FB 前段校验失败: {e}")
        return 1
    try:
        tdata = trailing.read_bytes()
        tplan = plan_trailing(tdata)
    except Exception as e:  # noqa: BLE001
        print(f"尾随 boot 校验失败: {e}")
        return 1
    stored = int(tplan["stored_size"])
    aligned = align_up(stored, PAGE)
    if aligned > partition_size - PABL_PAYLOAD_OFFSET:
        print(f"尾随 boot 超出 boot 分区容量: 需要 0x{aligned:x}, 可用 0x{partition_size - PABL_PAYLOAD_OFFSET:x}")
        return 1
    payload = tplan["payload"]
    if not isinstance(payload, (bytes, bytearray)):
        print("内部错误: payload 类型异常")
        return 1
    payload_crc = zlib.crc32(payload) & 0xFFFFFFFF
    meta = struct.pack(
        "<IHHQQIIIQQQI",
        PABL_TRAILING_MAGIC, PABL_TRAILING_VERSION, 64,
        PABL_PAYLOAD_OFFSET, stored,
        int(tplan["header_version"]), int(tplan["flags"]), payload_crc,
        int(tplan["orig_image_size"]), int(tplan["orig_vbmeta_offset"]), int(tplan["orig_partition_size"]),
        0,
    )
    meta = meta[:60] + struct.pack("<I", zlib.crc32(meta[:60]) & 0xFFFFFFFF)
    if len(meta) != 64:
        raise RuntimeError("metadata size != 64")

    out = bytearray(partition_size)
    fdata = front.read_bytes()
    out[:len(fdata)] = fdata
    out[PABL_PAYLOAD_OFFSET:PABL_PAYLOAD_OFFSET + len(payload)] = payload
    out[PABL_META_OFFSET:PABL_META_OFFSET + 64] = meta
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(out)

    print("=" * 64)
    print("PABL-FB 尾随 boot 打包完成")
    print(f"  输出: {output}")
    print(f"  大小: {len(out):,} bytes")
    print(f"  SHA256: {sha256_file(output)}")
    print("")
    print("PABL-FB 前段:")
    print(f"  {front}")
    print(f"  header v{front_info['header_version']}, kernel={front_info['kernel_size']:,} B, payload_end=0x{front_info['pure_payload_end']:x}")
    print("尾随 boot:")
    print(f"  {trailing}")
    print(f"  header v{tplan['header_version']}, pure_payload_end=0x{tplan['pure_payload_end']:x}, "
          f"stored_size=0x{stored:x} ({stored:,} B)")
    print(f"  flags=0x{int(tplan['flags']):08x}, compacted_avb={bool(tplan['has_compacted_avb'])}")
    if tplan["has_compacted_avb"]:
        print(f"  orig_image_size=0x{int(tplan['orig_image_size']):x}, "
              f"orig_vbmeta_offset=0x{int(tplan['orig_vbmeta_offset']):x}, "
              f"orig_partition_size=0x{int(tplan['orig_partition_size']):x}")
    print(f"  payload_crc32=0x{payload_crc:08x}, meta_crc32=0x{struct.unpack('<I', meta[60:64])[0]:08x}")
    print(f"  PABT @ 0x{PABL_META_OFFSET:x}, payload @ 0x{PABL_PAYLOAD_OFFSET:x}")
    if tplan["has_compacted_avb"] and not allow_invalid_avb:
        print("提示: 本工具只按 PABL-FB 结构打包，不验证 AVB hash；若尾随是未重签的 GKI_boot.img，")
        print("      NO_AVB 可启动，但正常 AVB 验证会因旧 hash 失败。可用 gki_tool.py patch 先重签。")
    print("=" * 64)
    return 0


def inspect_image(image: Path) -> int:
    image = image.resolve()
    if not image.exists():
        print(f"找不到镜像: {image}")
        return 1
    data = image.read_bytes()
    print("=" * 64)
    print(f"boot 分区镜像: {image}")
    print(f"大小: {len(data):,} bytes  SHA256: {sha256_file(image)}")
    try:
        front = parse_android_boot(data)
    except Exception as e:  # noqa: BLE001
        print(f"前段解析失败: {e}")
        return 1
    print(f"PABL-FB 前段: header v{front['header_version']}, kernel={front['kernel_size']:,}, "
          f"payload_end=0x{front['pure_payload_end']:x}")
    meta = data[PABL_META_OFFSET:PABL_META_OFFSET + 64]
    magic, version, header_size, payload_off, payload_size, header_ver, flags, payload_crc, \
        orig_image, orig_vbmeta_off, orig_partition, meta_crc = struct.unpack("<IHHQQIIIQQQI", meta)
    print(f"PABT: magic=0x{magic:08x}, version={version}, header_size={header_size}, "
          f"payload_offset=0x{payload_off:x}, payload_size=0x{payload_size:x}")
    print(f"      header_version={header_ver}, flags=0x{flags:08x}, "
          f"orig_image=0x{orig_image:x}, orig_vbmeta_off=0x{orig_vbmeta_off:x}, orig_partition=0x{orig_partition:x}")
    expected_meta_crc = zlib.crc32(meta[:60]) & 0xFFFFFFFF
    print(f"      payload_crc32=0x{payload_crc:08x}, meta_crc32=0x{meta_crc:08x} "
          f"({'OK' if meta_crc == expected_meta_crc else 'INVALID'})")
    if magic != PABL_TRAILING_MAGIC or version != 1 or header_size != 64:
        print("PABT 头部不合法")
        return 1
    if payload_off != PABL_PAYLOAD_OFFSET or payload_size < PAGE:
        print("PABT 载荷偏移/大小不合法")
        return 1
    if align_up(payload_size, PAGE) > len(data) - PABL_PAYLOAD_OFFSET:
        print("PABT 载荷超出镜像")
        return 1
    payload = data[PABL_PAYLOAD_OFFSET:PABL_PAYLOAD_OFFSET + payload_size]
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    print(f"payload crc32: 0x{crc:08x} ({'OK' if crc == payload_crc else 'INVALID'})")
    if payload_crc != crc:
        return 1
    try:
        if flags & PABL_TB_FLAG_AVB_COMPACTED:
            if flags & PABL_TB_FLAG_LOSSLESS_AVB:
                vbmeta = payload[orig_image:orig_image + (payload_size - orig_image - AVB_FOOTER_SIZE)]
                footer = payload[payload_size - AVB_FOOTER_SIZE:]
                print(f"compacted AVB: data={orig_image:,} B, vbmeta={len(vbmeta):,} B, footer=64 B, "
                      f"footer magic={footer[:4]!r}")
                if vbmeta[:4] != b"AVB0" or footer[:4] != b"AVBf":
                    print("compacted AVB 结构不合法")
                    return 1
                # 还原尾随原始镜像只用于检测 header（不写回）
                reconstructed = (payload[:orig_image] + bytes(orig_vbmeta_off - orig_image) +
                                 vbmeta + bytes(max(0, orig_partition - orig_vbmeta_off - len(vbmeta) - AVB_FOOTER_SIZE)) +
                                 footer)[:orig_partition]
                ti = parse_android_boot(reconstructed)
            else:
                ti = parse_android_boot(payload)
        else:
            ti = parse_android_boot(payload)
        print(f"尾随 boot: header v{ti['header_version']}, kernel={ti['kernel_size']:,}, "
              f"pure_end=0x{ti['pure_payload_end']:x}")
    except Exception as e:  # noqa: BLE001
        print(f"尾随 boot header 检查失败: {e}")
        return 1
    print("结论: PABT 与尾随 boot 基本结构 OK")
    print("=" * 64)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="PABL-FB 尾随 boot 打包 / 检查工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("pack", help="将 PABL-FB 前段 + 尾随 boot 打包为 boot 分区镜像")
    p.add_argument("--front", default=str(DEFAULT_FRONT), help="PABL-FB 前段 bootimg")
    p.add_argument("--trailing", default=str(DEFAULT_TRAILING), help="尾随 Android bootimg（原厂 boot 或 GKI）")
    p.add_argument("-o", "--output", default=str(Path.cwd() / "boot_trailing.img"))
    p.add_argument("--partition-size", type=lambda x: int(x, 0), default=DEFAULT_PARTITION_SIZE)
    p.add_argument("--allow-invalid-avb", action="store_true", help="不提示 AVB hash 可能过期")

    p = sub.add_parser("inspect", help="检查已打包的 boot 分区镜像")
    p.add_argument("image")

    args = parser.parse_args()
    if args.command == "pack":
        return pack(Path(args.front), Path(args.trailing), Path(args.output), args.partition_size, args.allow_invalid_avb)
    if args.command == "inspect":
        return inspect_image(Path(args.image))
    return 1


if __name__ == "__main__":
    sys.exit(main())
