#!/usr/bin/env python
"""按头部指纹在解压流里直接扫描 Mesh 资产 —— 完全不依赖索引偏移。

Mesh 头指纹（实测）::

    u32 1 | u32 0 | u32 index_count | u32 0 | u32 0 | u32 vertex_count
    f32[3] bounds_min | f32[3] bounds_max
    ...
    u32 index_bytes  (= index_count × 2)

校验条件：
    * index_count、vertex_count 都在合理区间
    * 6 个 float 都是有限值，且 bounds 的 min <= max
    * 在固定偏移处能找到 index_bytes == index_count × 2

用法::
    # 在武器 bundle 附近 800 MB 里找
    python tools/scan_meshes.py --center 8320307860 --radius 400MB
    # 或者指定绝对区间
    python tools/scan_meshes.py --start 8.0GB --end 8.8GB
"""
from __future__ import annotations

import argparse
import json
import math
import os
import struct
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "lib"))

from codm import asset_store as ast  # noqa: E402
from codm.pak_reader import PakFile  # noqa: E402

BASE = (
    r"C:\CODMGameApps\CN\emulator\Extract\CODM\CODM_Data"
    r"\StreamingAssets\AssetBundle\base"
)
SIG = b"\x01\x00\x00\x00\x00\x00\x00\x00"   # u32 1, u32 0
MIN_IDX, MAX_IDX = 3, 4_000_000
MIN_VTX, MAX_VTX = 2, 4_000_000


def parse_size(s: str) -> int:
    s = s.strip().upper()
    mult = 1
    for suf, m in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if s.endswith(suf):
            return int(float(s[: -len(suf)]) * m)
    return int(s, 0) if s.startswith("0x") else int(s)


def check_mesh(buf: bytes, p: int) -> dict | None:
    """在 buf[p:] 处校验 Mesh 头，返回字段或 None。"""
    if p + 0x54 > len(buf):
        return None
    try:
        v, z0, idx, z1, z2, vtx = struct.unpack_from("<6I", buf, p)
    except struct.error:
        return None
    if v != 1 or z0 or z1 or z2:
        return None
    if not (MIN_IDX <= idx <= MAX_IDX) or not (MIN_VTX <= vtx <= MAX_VTX):
        return None
    b = struct.unpack_from("<6f", buf, p + 0x18)
    if not all(math.isfinite(x) and abs(x) < 1e6 for x in b):
        return None
    if b[0] > b[3] or b[1] > b[4] or b[2] > b[5]:
        return None
    idx_bytes = struct.unpack_from("<I", buf, p + 0x50)[0]
    if idx_bytes != idx * 2:
        return None
    return {"index_count": idx, "vertex_count": vtx, "index_bytes": idx_bytes,
            "bounds_min": b[:3], "bounds_max": b[3:]}


def fix_offset(store, off: int, want: dict) -> int | None:
    """用 store 直读校验偏移；漂移通常是帧长(16384)的整数倍，按此搜索。"""
    cands = [off]
    for k in (-2, -1, 1, 2, -3, 3, -4, 4):
        cands.append(off + k * 16384)
    for c in cands:
        if c < 0 or c + 0x54 > store.total:
            continue
        try:
            buf = store.read(c, 0x60)
        except Exception:  # noqa: BLE001
            continue
        r = check_mesh(buf, 0)
        if r and r["index_count"] == want["index_count"] and r["vertex_count"] == want["vertex_count"]:
            return c
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--center", default="", help="中心偏移")
    ap.add_argument("--radius", default="400MB")
    ap.add_argument("--start", default="")
    ap.add_argument("--end", default="")
    ap.add_argument("--max", type=int, default=40, help="最多报告多少个候选")
    ap.add_argument("--catalog", default="", help="边扫边增量写 jsonl（支持断点续跑）")
    ap.add_argument("--progress", default="", help="已完成 pak 的进度文件")
    args = ap.parse_args()

    store = ast.AssetStore(BASE)
    info = store.build(cache_path="out/.store_cache.json")
    total = store.total

    if args.start:
        lo = parse_size(args.start)
        hi = parse_size(args.end) if args.end else min(total, lo + parse_size(args.radius))
    else:
        c = parse_size(args.center or "0")
        r = parse_size(args.radius)
        lo = max(0, c - r // 2)
        hi = min(total, c + r)
    print(f"扫描区间 [{lo:,}, {hi:,})  共 {(hi-lo)/2**30:.2f} GiB")

    hits: list[dict] = []
    import zstandard
    OVERLAP = 0x200
    bad_frames = 0
    scanned = 0
    skipped_total = 0     # 坏帧跳过的解压字节数（真实流里存在，但无法解出）

    done: set[int] = set()
    if args.progress and os.path.isfile(args.progress):
        with open(args.progress, encoding="utf-8") as fh:
            done = set(json.load(fh).get("done", []))
    cat_fh = open(args.catalog, "a", encoding="utf-8") if args.catalog else None
    hit_mark = 0

    for span in store.spans:
        si = span["index"]
        if si in done:
            continue
        s_lo, s_hi = span["start"], span["start"] + span["decompressed_size"]
        if s_hi <= lo:
            continue
        if s_lo >= hi:
            break
        # 本 pak 内需要扫的局部区间
        a = max(lo, s_lo) - s_lo
        b = min(hi, s_hi) - s_lo
        if b <= a:
            continue

        pak = PakFile(span["path"])
        pak.build_index()
        dctx = zstandard.ZstdDecompressor()
        buf = bytearray()
        buf_global = s_lo
        searched = 0
        pos = 0
        added = 0
        for f in pak.frames:
            if pos >= b:
                break
            try:
                chunk = dctx.decompress(
                    pak.read_raw(f.src_offset, f.src_length), max_output_size=64 << 20)
            except Exception:  # noqa: BLE001
                bad_frames += 1
                step = f.decomp_size if f.decomp_size and f.decomp_size > 0 else 0
                pos += step
                skipped_total += step
                continue
            buf += chunk
            p = buf.find(SIG, searched)
            while p >= 0:
                r = check_mesh(buf, p)
                if r and buf_global + p + skipped_total >= a + s_lo \
                        and buf_global + p + skipped_total < b + s_lo:
                    name = ""
                    nb = buf[max(0, p - 100) : p]
                    for nl_off in range(len(nb) - 4, -1, -1):
                        nl = struct.unpack_from("<I", nb, nl_off)[0]
                        if 4 <= nl <= 40 and nl_off + 4 + nl == len(nb):
                            try:
                                nm = nb[nl_off + 4 :].decode("ascii")
                                if nm.isprintable():
                                    name = nm
                            except UnicodeDecodeError:
                                pass
                            break
                    hits.append({"offset": buf_global + p + skipped_total,
                                 "name": name, **r})
                    if len(hits) >= args.max:
                        break
                p = buf.find(SIG, p + 4)
            if len(hits) >= args.max:
                break
            pos += len(chunk)
            searched = max(0, len(buf) - 0x60)
            if len(buf) > (1 << 20):
                drop = len(buf) - OVERLAP
                del buf[:drop]
                buf_global += drop
                searched = max(0, searched - drop)
            added += len(chunk)
        pak.close()
        scanned += added
        print(f"  ... pak{si} 已扫 {scanned/2**30:.2f} GiB，候选 {len(hits)}，"
              f"坏帧 {bad_frames}", flush=True)
        if cat_fh:
            for h in hits[hit_mark:]:
                cat_fh.write(json.dumps(h, ensure_ascii=False) + "\n")
            cat_fh.flush()
            hit_mark = len(hits)
            done.add(si)
            if args.progress:
                with open(args.progress, "w", encoding="utf-8") as fh:
                    json.dump({"done": sorted(done)}, fh)
            continue
        if len(hits) >= args.max:
            break
    if cat_fh:
        cat_fh.close()

    store.close()
    print(f"\n找到 Mesh 候选 {len(hits)} 个（落盘前逐个校验偏移）")
    store2 = ast.AssetStore(BASE)
    store2.build(cache_path="out/.store_cache.json")
    ok = 0
    for h in hits:
        real = fix_offset(store2, h["offset"], h)
        if real is not None:
            h["drift"] = real - h["offset"]
            h["offset"] = real
            ok += 1
    store2.close()
    print(f"偏移校验通过 {ok}/{len(hits)}")
    print(f"{'offset':>14} {'idx':>9} {'vtx':>9} {'bounds_min':<30} name")
    for h in hits:
        bmin = "(" + ", ".join(f"{x:.3f}" for x in h["bounds_min"]) + ")"
        print(f"{h['offset']:>14,} {h['index_count']:>9,} {h['vertex_count']:>9,} "
              f"{bmin:<30} {h['name']}")
    if hits:
        with open("out/mesh_scan.json", "w") as fh:
            json.dump(hits, fh, indent=1)
        print("\n已保存 out/mesh_scan.json")
    return 0 if hits else 3


if __name__ == "__main__":
    sys.exit(main())
