#!/usr/bin/env python
"""pak_frame_scanner — 只扫描 .pak 的 zstd 帧头，建立帧索引，不解压。

CODM PC 模拟器的 .pak 数据区是 independent-frame zstd 流，每帧解压后
固定 16,384 B。本工具只按 RFC 8878 解析帧头/块头算长度，因此对 70 GB
文件也是线性扫描、内存占用恒定。

用法::

    # 只探测头部
    python tools/pak_frame_scanner.py sample.pak --probe-only

    # 建索引 + 统计
    python tools/pak_frame_scanner.py sample.pak

    # 建索引 + 真解压前 8 帧与末帧做交叉验证
    python tools/pak_frame_scanner.py sample.pak --verify 8

    # 写出紧凑二进制索引（20 B/帧）
    python tools/pak_frame_scanner.py sample.pak --index-out out/sample.idx

    # 随机访问测试：从解压偏移 0x1a024 读 64 字节
    python tools/pak_frame_scanner.py sample.pak --read 106532 64

只读：不会修改任何 .pak 文件。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))

from codm import zstd_frames as zf  # noqa: E402
from codm.pak_reader import PakFile  # noqa: E402


def human(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n} B"


def main() -> int:
    ap = argparse.ArgumentParser(description="扫描 .pak 的 zstd 帧头并建立帧索引")
    ap.add_argument("pak", help=".pak 文件路径")
    ap.add_argument("--probe-only", action="store_true", help="只探测头部，不建索引")
    ap.add_argument("--verify", type=int, default=0, metavar="N", help="解压前 N 帧与末帧验证")
    ap.add_argument("--index-out", help="写出紧凑二进制索引")
    ap.add_argument("--json", help="把完整统计写到该 JSON 文件")
    ap.add_argument("--read", nargs=2, type=lambda s: int(s, 0), metavar=("OFF", "SIZE"),
                    help="按解压偏移随机读 SIZE 字节（十进制或 0x 十六进制）")
    ap.add_argument("--expected-frame-size", type=int, default=zf.CODM_FRAME_DECOMP_SIZE)
    args = ap.parse_args()

    if not os.path.isfile(args.pak):
        print(f"错误: 文件不存在: {args.pak}", file=sys.stderr)
        return 2

    with PakFile(args.pak) as pak:
        print(f"文件: {args.pak}")
        print(f"大小: {pak.size} ({human(pak.size)})")

        print("\n=== 头部探测 ===")
        probe = pak.probe_header()
        print(f"  头部 {probe.header_size} B: {probe.header_hex[:88]}...")
        if probe.field_at_16 is not None:
            print(f"  偏移16 字段: 0x{probe.field_at_16:08x} (page_size_ok={probe.page_size_ok})")
        print(f"  首个 zstd 帧魔数偏移: {probe.first_magic_offset}")
        print(f"  与预期数据区起始(0x{probe.expected_data_start:x})一致: {probe.data_start_matches}")
        for n in probe.notes:
            print(f"  ! {n}")

        if probe.first_magic_offset is None:
            print("\n结论: 该文件不是 zstd 分帧 .pak（可能是裸 UnityFS bundle 或其它格式）")
            return 3

        if args.probe_only:
            return 0

        print("\n=== 建立帧索引 ===")
        stats = pak.build_index(expected_frame_size=args.expected_frame_size)
        n = stats["frame_count"]
        print(f"  帧数: {n:,}")
        print(f"  解压总长: {stats['decompressed_total']:,} B ({human(stats['decompressed_total'])})")
        print(f"  压缩数据区: 0x{stats['start']:x} .. 0x{stats['data_end']:x}")
        print(f"  严丝合缝(无空洞无残留): {stats['tiling_exact']}  尾部残留: {stats['trailing_bytes']} B")
        print(f"  预期帧数(解压总长/帧长): {stats['expected_frame_count']:,} -> 一致: {stats['expected_frame_count_ok']}")
        if stats.get("non_standard_sizes"):
            bad = stats["non_standard_sizes"]
            mids = [b for b in bad if b["index"] != n - 1]
            print(f"  非 16384 B 的帧: {len(bad)} 个（其中非末帧 {len(mids)} 个）")
            for b in (mids or bad)[:5]:
                print(f"    - 帧 {b['index']}: {b['size']} B")
        if stats.get("resyncs"):
            print(f"  ! resync 次数: {len(stats['resyncs'])}（前 3 次: {stats['resyncs'][:3]}）")
        if stats.get("skipped_bytes"):
            print(f"  ! 跳过字节: {stats['skipped_bytes']}")

        # 一致性断言
        problems = []
        if not stats["tiling_exact"]:
            problems.append(f"数据区未严丝合缝，尾部残留 {stats['trailing_bytes']} B")
        if stats.get("resyncs"):
            problems.append(f"发生 {len(stats['resyncs'])} 次 resync（帧链断裂）")
        if stats.get("non_standard_sizes"):
            mids = [b for b in stats["non_standard_sizes"] if b["index"] != n - 1]
            if mids:
                problems.append(f"{len(mids)} 个中间帧大小不是 16384 B")
        print(f"\n  一致性: {'通过' if not problems else '异常'} {problems if problems else ''}")

        if args.verify:
            print(f"\n=== 真解压验证（前 {args.verify} 帧 + 末帧）===")
            for r in zf.verify_frames(pak.buffer(), pak.frames, limit=args.verify):
                print(f"  {r}")

        if args.read:
            off, size = args.read
            print(f"\n=== 随机访问: 解压偏移 {off} 读 {size} B ===")
            data = pak.read_decompressed(off, size)
            print(f"  长度 {len(data)}")
            print(f"  十六进制: {data[:64].hex(' ')}")
            print(f"  ASCII: {''.join(chr(c) if 32 <= c < 127 else '.' for c in data[:64])}")

        if args.index_out:
            written = zf.write_index_binary(pak.frames, args.index_out)
            print(f"\n索引已写出: {args.index_out} ({written:,} B, 20 B/帧)")

        if args.json:
            payload = {"probe": probe.as_dict(), "stats": stats}
            with open(args.json, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            print(f"\n统计已写出: {args.json}")

    return 0 if not problems else 4


if __name__ == "__main__":
    sys.exit(main())
