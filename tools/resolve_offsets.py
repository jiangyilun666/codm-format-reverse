#!/usr/bin/env python
"""用 UnityFS 锚点求解每条索引记录在逻辑流中的真实偏移。

原理
----
* 对象在流里连续拼接 → 偏移 = 前序 size 累加（`cumsum`）。
* `.pak` 的 UnityFS 头自带 size，扫描得到的锚点是**绝对真值**。
* 若两个相邻锚点之间的实际跨度 < 我的 size 累加，说明中间有若干记录在流里
  **不存在**（索引多出来的条目）。用子集和精确找出它们，剔除后重算。

输出 `out/boundaries.json`：
    {name, size, offset, absent}
其中 `absent=True` 表示该记录在流里不存在，只有索引元数据。

用法::
    python tools/resolve_offsets.py
"""
from __future__ import annotations

import glob
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "lib"))

from codm import asset_store as ast  # noqa: E402

BASE = (
    r"C:\CODMGameApps\CN\emulator\Extract\CODM\CODM_Data"
    r"\StreamingAssets\AssetBundle\base"
)
INDEX = os.path.join(BASE, "AssetBundle_base.pak")


def load_anchors(pattern: str = "out/anchors/anchors_*.json") -> list[dict]:
    anchors: list[dict] = []
    for f in sorted(glob.glob(pattern)):
        with open(f, encoding="utf-8") as fh:
            anchors.extend(json.load(fh)["anchors"])
    anchors.sort(key=lambda a: a["offset"])
    return anchors


def subset_sum(cands: list[int], sizes: dict[int, int], target: int) -> list[int] | None:
    """在 cands 里找一组，使 size 之和 == target。DFS + 剪枝。"""
    cands = sorted(cands, key=lambda j: -sizes[j])
    n = len(cands)
    # 后缀和剪枝
    suffix = [0] * (n + 1)
    for k in range(n - 1, -1, -1):
        suffix[k] = suffix[k + 1] + sizes[cands[k]]

    def dfs(k: int, remain: int, acc: list[int]) -> list[int] | None:
        if remain == 0:
            return acc
        if k >= n or suffix[k] < remain:
            return None
        for t in range(k, n):
            s = sizes[cands[t]]
            if s > remain:
                continue
            r = dfs(t + 1, remain - s, acc + [cands[t]])
            if r is not None:
                return r
        return None

    return dfs(0, target, [])


def main() -> int:
    entries = ast.parse_index_package(INDEX)
    anchors = load_anchors()
    print(f"entries {len(entries):,}  anchors {len(anchors):,}")

    sizes = {i: e.size for i, e in enumerate(entries)}
    pref = [0]
    for e in entries:
        pref.append(pref[-1] + e.size)

    paks = [(i, e) for i, e in enumerate(entries) if e.is_bundle]
    pairs: list[tuple[int, int]] = []
    pi = 0
    for a in anchors:
        while pi < len(paks):
            i, e = paks[pi]
            if e.size == a["size"]:
                pairs.append((i, a["offset"]))
                pi += 1
                break
            pi += 1
    print(f"锚点配对 {len(pairs):,}")

    absent: set[int] = set()
    for round_no in range(20):
        # 重算前缀和（跳过 absent）
        run = 0
        runpref = [0]
        for i in range(len(entries)):
            if i not in absent:
                run += entries[i].size
            runpref.append(run)

        bad_segments = []
        for (i1, A1), (i2, A2) in zip(pairs, pairs[1:]):
            if i2 <= i1:
                continue
            d = (A2 - A1) - (runpref[i2] - runpref[i1])
            if d != 0:
                bad_segments.append((i1, i2, d))
        print(f"第 {round_no+1} 轮：不一致区间 {len(bad_segments)}，已标记 {len(absent)}")

        if not bad_segments:
            break
        progressed = False
        for i1, i2, d in bad_segments:
            if d >= 0:
                continue
            need = -d
            cands = [j for j in range(i1 + 1, i2) if j not in absent]
            if not cands:
                continue
            sol = subset_sum(cands, sizes, need)
            if sol:
                absent.update(sol)
                progressed = True
        if not progressed:
            print("  无法继续求解，停止")
            break

    # 最终重算
    pos = 0
    bounds = []
    for i, e in enumerate(entries):
        if i in absent:
            bounds.append({"name": e.name, "size": e.size, "offset": None, "absent": True})
            continue
        bounds.append({"name": e.name, "size": e.size, "offset": pos, "absent": False})
        pos += e.size

    ok = sum(1 for i, A in pairs if bounds[i]["offset"] == A)
    print(f"\n最终：流总长 {pos:,}，锚点对齐 {ok}/{len(pairs)} ({ok/len(pairs):.2%})")
    print(f"标记 absent {len(absent)} 条")
    for j in sorted(absent):
        print(f"  entry#{j} size={entries[j].size:,} {entries[j].name[:56]}")

    doc = {"stream_total": pos, "anchors": len(anchors),
           "pairs": len(pairs), "anchors_matched": ok,
           "absent_count": len(absent), "absent": sorted(absent), "bounds": bounds}
    out = "out/boundaries.json"
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
    print(f"已写出 {out}（{os.path.getsize(out):,} B）")
    return 0 if ok == len(pairs) else 4


if __name__ == "__main__":
    sys.exit(main())
