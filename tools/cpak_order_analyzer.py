#!/usr/bin/env python
"""cpak_order_analyzer — 推断 .cpak 逻辑卷的重排规则。

核心思路：**不猜规则**。先用 UnityFS 头里的 size 字段把 QTSF 记录与
物理位置配对（规则无关），再根据配对结果反推规则形状（恒等/逆序/块置换/步长），
每条假设都给出置信度。配对不可靠时明确输出「需要人工介入」。

用法::

    python tools/cpak_order_analyzer.py sample.pak
    python tools/cpak_order_analyzer.py sample.pak --records out/qtsf.json
    python tools/cpak_order_analyzer.py sample.pak --max-mb 512
    python tools/cpak_order_analyzer.py sample.pak --extract out/cpak_objects

只读：不会修改任何输入文件。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))

from codm import cpak, pipeline, qtsf as q  # noqa: E402
from codm.pak_reader import PakFile  # noqa: E402


def load_records(path: str) -> tuple[list[q.QtsfRecord], int]:
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    recs = [
        q.QtsfRecord(off=r["off"], size=r["size"], name=r["name"], index=r.get("index", i))
        for i, r in enumerate(doc["records"])
    ]
    return recs, int(doc.get("qtsf_decompressed_offset", 0))


def main() -> int:
    ap = argparse.ArgumentParser(description="推断 .cpak 重排规则")
    ap.add_argument("pak", help=".pak 文件")
    ap.add_argument("--records", help="qtsf_parser.py 导出的 JSON（省略则自动解析）")
    ap.add_argument("--max-mb", type=int, default=0, help="只分析解压流前 N MiB（0=全部）")
    ap.add_argument("--extract", help="把配对成功的对象写到该目录")
    ap.add_argument("--json", help="把分析报告写到该 JSON")
    ap.add_argument("--search-mb", type=int, default=64, help="QTSF 搜索范围 (MiB)")
    args = ap.parse_args()

    if not os.path.isfile(args.pak):
        print(f"错误: 文件不存在: {args.pak}", file=sys.stderr)
        return 2

    with PakFile(args.pak) as pak:
        print("建立帧索引...")
        pak.build_index()
        total = pak.decompressed_size
        print(f"  帧数 {len(pak.frames):,}，解压总长 {total:,} B")

        # ---- 记录 ----
        if args.records:
            recs, qtsf_off = load_records(args.records)
            print(f"从 {args.records} 读入 {len(recs)} 条记录")
        else:
            print("定位并解析 QTSF...")
            try:
                idx, qtsf_off = pipeline.parse_qtsf_from_pak(pak, args.search_mb)
            except q.QtsfLowConfidence as e:
                idx = e.index
                print(f"  ! QTSF 置信度仅 {idx.confidence:.3f}")
            recs = idx.records
            print(f"  解析出 {len(recs)} 条记录（索引位于解压偏移 0x{qtsf_off:x}，"
                  f"布局 {idx.layout}）")

        if not recs:
            print("错误: 没有记录可分析", file=sys.stderr)
            return 3

        # ---- 解压流 ----
        span = total if not args.max_mb else min(total, args.max_mb << 20)
        print(f"\n读取解压流 0 .. {span:,} B")
        stream = pak.read_decompressed(0, span)

        print("\n=== 重排分析 ===")
        report = cpak.analyze(recs, stream, base_offset=0)
        print(f"  记录数:       {report.total_records}")
        print(f"  UnityFS 命中: {report.unityfs_found}")
        print(f"\n  假设（按置信度）:")
        print(f"    {'name':<20} {'conf':>7} {'verified':>9}  description")
        for h in report.hypotheses:
            print(f"    {h.name:<20} {h.confidence:>7.4f} {h.verified:>4}/{h.total:<4} {h.description}")
            for n in h.notes:
                print(f"      ! {n}")

        if report.rule:
            print(f"\n  推断出的重排规则: {report.rule.name} — {report.rule.description}"
                  f"  (conf={report.rule.confidence:.4f})")
        if report.best:
            print(f"  提取用映射: {report.best.name} (conf={report.best.confidence:.4f})")
        for n in report.notes:
            print(f"  · {n}")

        if report.need_human:
            print("\n>>> 需要人工介入：无法可靠确定 .cpak 重排规则。")
            print(">>> 需要的输入（任选其一）：")
            print(">>>   1) 单个 .cpak 卷的连续字节切片（例如前 4 MiB）+ 对应 QTSF 记录；")
            print(">>>   2) 重排是否以固定块大小置换，块大小是多少；")
            print(">>>   3) packorder.bin 等辅助索引文件。")
        else:
            print("\n>>> 配对可用，可进入提取。")

        extracted = None
        if report.best and not report.need_human and args.extract:
            extracted = cpak.apply_mapping(recs, report.best.mapping, stream)
            os.makedirs(args.extract, exist_ok=True)
            ok = 0
            for e in extracted:
                if not e["ok"]:
                    continue
                blob = stream[e["physical_offset"]: e["physical_offset"] + e["declared_size"]]
                safe = e["name"].replace("/", "_").replace("\\", "_")
                with open(os.path.join(args.extract, safe), "wb") as fh:
                    fh.write(blob)
                e["sha256"] = hashlib.sha256(blob).hexdigest()[:16]
                ok += 1
            print(f"\n  已切出 {ok}/{len(extracted)} 个对象到 {args.extract}")

        if args.json:
            payload = report.as_dict()
            if extracted:
                payload["extracted"] = extracted
            os.makedirs(os.path.dirname(os.path.abspath(args.json)), exist_ok=True)
            with open(args.json, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            print(f"\n报告已写出: {args.json}")

    return 0 if not report.need_human else 5


if __name__ == "__main__":
    sys.exit(main())
