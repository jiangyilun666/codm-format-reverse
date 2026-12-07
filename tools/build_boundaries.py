#!/usr/bin/env python
"""单趟顺序扫描 77.6 GB 逻辑流，建立永久准确的全局边界表（支持断点续跑）。

思路
----
`.pak` bundle 一定以 `UnityFS` 开头且头部自带 `size`。顺序解压整条逻辑流，
记录每个 `UnityFS` 的全局偏移与声明大小 → 10,988 个可靠锚点。
再按 packorder 顺序走一遍：
  * `.pak`  → 用锚点表里的真实偏移（锚点会清零累积误差）
  * `.cpak` → 从上一个锚点按已知 size 累加（对象连续拼接）

检查点
------
每个 pak 的锚点单独写到 `out/anchors/anchors_<si>.json`。
中途被打断后重跑会自动跳过已完成的 pak（`--force` 可强制重扫）。

用法::
    python tools/build_boundaries.py                 # 续跑/全量
    python tools/build_boundaries.py --max-gb 4      # 只扫前 4 GB（调试）
"""
from __future__ import annotations

import argparse
import json
import os
import struct
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "lib"))

from codm import asset_store as ast, unityfs as U  # noqa: E402
from codm.pak_reader import PakFile  # noqa: E402

BASE = (
    r"C:\CODMGameApps\CN\emulator\Extract\CODM\CODM_Data"
    r"\StreamingAssets\AssetBundle\base"
)
INDEX = os.path.join(BASE, "AssetBundle_base.pak")
MAGIC = b"UnityFS"
HEADER_NEED = 256


def scan_pak(span: dict, si: int, local_limit: int) -> tuple[list[dict], int]:
    """顺序解压一个 pak，返回 (锚点列表, 坏帧数)。内存恒定。"""
    import zstandard

    start = span["start"]
    pak = PakFile(span["path"])
    pak.build_index()
    dctx = zstandard.ZstdDecompressor()
    anchors: list[dict] = []
    bad = 0
    buf = bytearray()
    buf_global = start
    searched = 0
    pos = 0

    for f in pak.frames:
        if pos >= local_limit:
            break
        try:
            chunk = dctx.decompress(
                pak.read_raw(f.src_offset, f.src_length), max_output_size=64 << 20)
        except Exception:  # noqa: BLE001
            bad += 1
            pos += (f.decomp_size if f.decomp_size and f.decomp_size > 0 else 0)
            continue

        buf += chunk
        p = buf.find(MAGIC, searched)
        while p >= 0:
            if p + HEADER_NEED > len(buf):
                break
            try:
                h = U.parse_header(bytes(buf[p : p + HEADER_NEED]))
                anchors.append({"offset": buf_global + p, "size": h.size,
                                "unity": h.unity_revision})
            except Exception:  # noqa: BLE001
                pass
            p = buf.find(MAGIC, p + 1)

        pos += len(chunk)
        searched = max(0, len(buf) - (HEADER_NEED - 1))
        if len(buf) > 4096:
            drop = len(buf) - 1024
            del buf[:drop]
            buf_global += drop
            searched = max(0, searched - drop)
        if pos >= local_limit:
            break

    pak.close()
    return anchors, bad


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-gb", type=float, default=0.0)
    ap.add_argument("--out", default="out/boundaries.json")
    ap.add_argument("--checkpoint-dir", default="out/anchors")
    ap.add_argument("--force", action="store_true", help="忽略检查点重扫")
    args = ap.parse_args()

    t0 = time.time()
    entries = ast.parse_index_package(INDEX)
    keys = ast.parse_packorder(BASE + r"\AssetBundle_base_packorder.bin")
    by_key = {e.digest8: e for e in entries}
    ordered = [by_key[k] for k in keys if k in by_key]
    print(f"packorder 可定位对象 {len(ordered):,}", flush=True)

    store = ast.AssetStore(BASE)
    info = store.build(cache_path="out/.store_cache.json")
    spans, total = store.spans, store.total
    limit = total if not args.max_gb else int(args.max_gb * (1 << 30))
    print(f"逻辑流 {total:,} B，扫描 {limit:,} B，{len(spans)} 个 pak", flush=True)

    os.makedirs(args.checkpoint_dir, exist_ok=True)
    anchors: list[dict] = []
    bad_total = 0
    scanned = 0

    for si, span in enumerate(spans):
        if scanned >= limit:
            break
        take = min(span["decompressed_size"], limit - scanned)
        ck = os.path.join(args.checkpoint_dir, f"anchors_{si:02d}.json")
        if os.path.isfile(ck) and not args.force:
            with open(ck, encoding="utf-8") as fh:
                got = json.load(fh)
            anchors.extend(got["anchors"])
            bad_total += got.get("bad_frames", 0)
            scanned += take
            print(f"[{si+1}/{len(spans)}] 检查点已存在，跳过（锚点 {len(got['anchors'])}）",
                  flush=True)
            continue

        got, bad = scan_pak(span, si, take)
        anchors.extend(got)
        bad_total += bad
        with open(ck, "w", encoding="utf-8") as fh:
            json.dump({"pak": si, "anchors": got, "bad_frames": bad}, fh)
        scanned += take
        print(f"[{si+1}/{len(spans)}] 锚点 +{len(got)}（累计 {len(anchors):,}），"
              f"坏帧 {bad}（累计 {bad_total}），{time.time()-t0:.0f}s", flush=True)

    print(f"\n阶段1 完成：锚点 {len(anchors):,}，坏帧 {bad_total}", flush=True)

    # ---------- 阶段 2：用锚点重建全部对象偏移 ----------
    from collections import defaultdict

    by_size: dict[int, list[int]] = defaultdict(list)
    for a in anchors:
        by_size[a["size"]].append(a["offset"])
    for v in by_size.values():
        v.sort()

    bounds: list[dict] = []
    pos = 0
    corrections = 0
    for e in ordered:
        if e.is_bundle and by_size.get(e.size):
            real = by_size[e.size].pop(0)
            if real != pos:
                corrections += 1
            pos = real
        bounds.append({"name": e.name, "size": e.size, "offset": pos})
        pos += e.size

    print(f"阶段2 完成：边界 {len(bounds):,}，锚点校正 {corrections:,} 次", flush=True)

    doc = {"stream_total": total, "scanned": scanned, "anchors": len(anchors),
           "bad_frames": bad_total, "corrections": corrections, "bounds": bounds}
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
    print(f"已写出 {args.out}（{os.path.getsize(args.out):,} B），"
          f"总耗时 {time.time()-t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
