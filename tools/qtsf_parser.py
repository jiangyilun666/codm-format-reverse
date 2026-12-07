#!/usr/bin/env python
"""qtsf_parser — 解析 QTSF 索引，输出 off/size/name 列表并筛出武器/皮肤相关记录。

布局未知，所以用候选布局 + 置信度打分（见 lib/codm/qtsf.py）。
如果无法唯一确定，脚本会明确输出「需要人工介入」，而不是假装成功。

用法::

    # 从 .pak 里自动找 QTSF
    python tools/qtsf_parser.py sample.pak

    # 扩大搜索范围（默认只在解压流前 64 MiB 找）
    python tools/qtsf_parser.py sample.pak --search-mb 512

    # 直接从已解压的原始流解析
    python tools/qtsf_parser.py --raw decompressed.bin

    # 只列武器/皮肤记录，导出 JSON
    python tools/qtsf_parser.py sample.pak --filter weapons,skin,gun --json out/qtsf.json

只读：不会修改任何输入文件。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))

from codm import pipeline, qtsf as q  # noqa: E402
from codm.pak_reader import PakFile  # noqa: E402

DEFAULT_KEYWORDS = ("weapons", "weapon", "skin", "gun")


def main() -> int:
    ap = argparse.ArgumentParser(description="解析 QTSF 索引")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("pak", nargs="?", help=".pak 文件")
    src.add_argument("--raw", help="已解压的原始流文件")
    ap.add_argument("--search-mb", type=int, default=64, help="在解压流中搜索的范围 (MiB)")
    ap.add_argument("--filter", default=",".join(DEFAULT_KEYWORDS),
                    help=f"关键词过滤，逗号分隔（默认 {','.join(DEFAULT_KEYWORDS)}）")
    ap.add_argument("--json", help="把索引写到该 JSON 文件")
    ap.add_argument("--limit-list", type=int, default=40, help="终端最多列出多少条")
    args = ap.parse_args()

    if args.raw:
        data = open(args.raw, "rb").read()
        base_off = 0
        print(f"原始流: {args.raw} ({len(data):,} B)")
    else:
        if not os.path.isfile(args.pak):
            print(f"错误: 文件不存在: {args.pak}", file=sys.stderr)
            return 2
        with PakFile(args.pak) as pak:
            print(f"文件: {args.pak} ({pak.size:,} B)")
            print("建立帧索引...")
            pak.build_index()
            print(f"  帧数 {len(pak.frames):,}，解压总长 {pak.decompressed_size:,} B")
            data, base_off = pipeline.locate_qtsf_bytes(pak, args.search_mb)
            print(f"  QTSF 位于解压偏移 0x{base_off:x}")

    print("\n=== 布局推断 ===")
    try:
        idx = q.parse_qtsf(data)
    except q.QtsfLowConfidence as e:
        idx = e.index
        print(f"! 置信度不足: {idx.confidence:.3f}")
    except q.QtsfNotFound as e:
        print(f"错误: {e}", file=sys.stderr)
        return 3

    print(f"  选定布局: {idx.layout}")
    print(f"  置信度:   {idx.confidence:.4f}  唯一: {idx.unique}")
    print(f"  记录数:   {len(idx.records):,}   总 size: {idx.total_size:,} B")
    print(f"  按扩展名: {idx.by_extension()}")
    print("\n  候选布局（前 8）:")
    print(f"    {'layout':<16} {'header':<22} {'parsed':>8} {'declared':>9} {'score':>6}")
    for c in idx.candidates:
        print(f"    {c['layout']:<16} {c['header']:<22} {c['parsed']:>8} "
              f"{str(c['declared_count']):>9} {c['score']:>6.3f}")
    for n in idx.notes:
        print(f"  ! {n}")

    if idx.confidence < 0.75:
        print("\n>>> 需要人工介入：布局无法可靠确定。")
        print(">>> 请提供最小样本（例如只含 QTSF 索引头 + 前若干条记录的前 64 KiB 解压字节），")
        print(">>> 或告知 QTSF 记录的字段宽度与名字编码方式。")
        # 仍然把最佳候选写出去，便于人工比对
    elif not idx.unique:
        print("\n>>> 注意：存在得分接近的多种布局，请用 --json 导出后人工确认字段宽度。")

    kws = tuple(k.strip() for k in args.filter.split(",") if k.strip())
    hits = idx.filter_keywords(kws) if kws else idx.records
    print(f"\n=== 关键词命中 {kws} -> {len(hits)} 条 ===")
    for r in hits[: args.limit_list]:
        print(f"  [{r.index:>6}] off=0x{r.off:<10x} size={r.size:<10} {r.name}")
    if len(hits) > args.limit_list:
        print(f"  ... 还有 {len(hits) - args.limit_list} 条")

    if args.json:
        out = {
            "source": args.raw or args.pak,
            "qtsf_decompressed_offset": base_off,
            "layout": idx.layout,
            "confidence": idx.confidence,
            "unique": idx.unique,
            "notes": idx.notes,
            "candidates": idx.candidates,
            "by_extension": idx.by_extension(),
            "records": [r.as_dict() for r in idx.records],
            "keyword_hits": [r.as_dict() for r in hits],
        }
        os.makedirs(os.path.dirname(os.path.abspath(args.json)), exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        print(f"\n已写出: {args.json}")

    return 0 if idx.confidence >= 0.75 else 5


if __name__ == "__main__":
    sys.exit(main())
