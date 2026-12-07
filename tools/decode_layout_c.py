#!/usr/bin/env python
"""解 16 B/vertex 的紧凑顶点布局（布局 C），并导出武器模型。

候选假设（每顶点 16 B）：
    A  3×half + 4×u8 + 2×half    (6+4+4, 2B 余量)
    B  3×int16 + 4×u8 + 2×int16  (6+4+4, 2B 余量)
    C  3×int16 + 4×u8 + 2×u16
    D  4×half + 4×u8 + 2×half    (8+4+4 = 16)
    E  4×int16 + ... 需要 >= 16
    F  2×int16(pos xy) ...

量化反推：v_norm = (iv + 32768) / 65535  →  x = min + v_norm * (max - min)
"""
from __future__ import annotations

import json
import math
import os
import struct
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "lib"))
sys.path.insert(0, _HERE)

from codm import asset_store as ast  # noqa: E402

BASE = (
    r"C:\CODMGameApps\CN\emulator\Extract\CODM\CODM_Data"
    r"\StreamingAssets\AssetBundle\base"
)
SIG = b"\x01\x00\x00\x00\x00\x00\x00\x00"


def find_mesh(store, off0: int, vtx_want: int, win: int = 2 << 20):
    lo = max(0, off0 - win // 2)
    hi = min(store.total, off0 + win)
    buf = store.read(lo, hi - lo)
    p = buf.find(SIG)
    while p >= 0:
        if p + 0x54 <= len(buf):
            v, z0, idx, z1, z2, vtx = struct.unpack_from("<6I", buf, p)
            if (v == 1 and not (z0 or z1 or z2) and vtx == vtx_want
                    and 3 <= idx <= 4_000_000
                    and struct.unpack_from("<I", buf, p + 0x50)[0] == idx * 2):
                return lo + p
        p = buf.find(SIG, p + 1)
    return None


def read_layout_c(store, mesh_off: int) -> dict:
    """读出布局 C 的头部与顶点数据起点。"""
    d = store.read(mesh_off, 0x400)
    v, z0, idx, z1, z2, vtx = struct.unpack_from("<6I", d, 0)
    bounds = struct.unpack_from("<6f", d, 0x18)
    idx_bytes = struct.unpack_from("<I", d, 0x50)[0]
    after = 0x54 + idx_bytes
    hdr = store.read(mesh_off + after, 0x40)
    h = struct.unpack_from("<6I", hdr, 0)
    ch_count = h[3]
    table = struct.unpack_from(f"<{ch_count}I", hdr, 16) if ch_count else ()
    data_bytes_off = 16 + ch_count * 4
    data_bytes = struct.unpack_from("<I", hdr, data_bytes_off)[0]
    data_off = after + data_bytes_off + 4
    return {"index_count": idx, "vertex_count": vtx, "bounds": bounds,
            "index_bytes": idx_bytes, "header": h, "channels": table,
            "data_bytes": data_bytes, "data_offset": data_off,
            "stride": data_bytes // vtx if vtx else 0}


def half(b: bytes) -> float:
    return struct.unpack("<e", b)[0]


def test_hypotheses(store, info: dict, n: int = 400) -> list[dict]:
    vtx = info["vertex_count"]
    stride = info["stride"]
    bmin = info["bounds"][:3]
    bmax = info["bounds"][3:]
    data = store.read(info["data_offset"], min(stride * n, stride * vtx))
    res = []

    def score_pos(pts):
        inside = 0
        for (x, y, z) in pts:
            if not all(math.isfinite(v) for v in (x, y, z)):
                continue
            ok = 0
            for i, v in enumerate((x, y, z)):
                lo, hi = bmin[i], bmax[i]
                if lo - 1e-3 <= v <= hi + 1e-3:
                    ok += 1
            if ok == 3:
                inside += 1
        return inside / max(1, len(pts))

    def dequant(iv, i):
        return bmin[i] + ((iv + 32768) / 65535.0) * (bmax[i] - bmin[i])

    count = len(data) // stride
    for name, kind, comps in (
        ("3×half", "h", 3), ("3×int16", "i16", 3),
    ):
        pts = []
        for k in range(count):
            base = k * stride
            if kind == "h":
                pts.append(tuple(half(data[base + 2 * j : base + 2 * j + 2]) for j in range(comps)))
            else:
                raw = struct.unpack_from("<3h", data, base)
                pts.append(tuple(dequant(raw[j], j) for j in range(comps)))
        res.append({"name": name, "pos_score": score_pos(pts), "pts": pts[:3]})

    # int16 在 2B 偏移处（前面可能是 2B 其他字段）
    pts = []
    for k in range(count):
        base = k * stride + 2
        raw = struct.unpack_from("<3h", data, base)
        pts.append(tuple(dequant(raw[j], j) for j in range(3)))
    res.append({"name": "3×int16@+2", "pos_score": score_pos(pts), "pts": pts[:3]})

    # int16 直接缩放（不偏移 32768）
    pts = []
    for k in range(count):
        base = k * stride
        raw = struct.unpack_from("<3h", data, base)
        pts.append(tuple(raw[j] / 32767.0 * max(abs(bmin[j]), abs(bmax[j])) for j in range(3)))
    res.append({"name": "3×int16/32767", "pos_score": score_pos(pts), "pts": pts[:3]})

    return res


def main() -> int:
    rows = [json.loads(l) for l in open("out/mesh_catalog.jsonl", encoding="utf-8")]
    store = ast.AssetStore(BASE)
    store.build(cache_path="out/.store_cache.json")

    for gname in ("AK117BFH_UI_lod0", "S_luoxuan_3_16856MythicDLQ33"):
        cand = next((r for r in rows if r.get("name") == gname), None)
        if not cand:
            print(f"✗ {gname} 不在目录"); continue
        mo = find_mesh(store, cand["offset"], cand["vertex_count"])
        if mo is None:
            print(f"✗ {gname} 找不到网格"); continue
        info = read_layout_c(store, mo)
        print(f"\n{'=' * 74}\n{gname}  @{mo:,}")
        print(f"  vtx={info['vertex_count']:,} idx={info['index_count']:,} "
              f"stride={info['stride']} data_bytes={info['data_bytes']:,}")
        print(f"  通道表: {[hex(x) for x in info['channels']]}")
        b = info["bounds"]
        print(f"  bounds min=({b[0]:.4f},{b[1]:.4f},{b[2]:.4f}) "
              f"max=({b[3]:.4f},{b[4]:.4f},{b[5]:.4f})")
        if info["stride"] != 16:
            print(f"  ! stride 不是 16（{info['stride']}），仍按 16 试")
        print("  前 3 个顶点的 16 字节:")
        raw = store.read(info["data_offset"], 48)
        for k in range(3):
            print(f"    v{k}: {raw[k*16:(k+1)*16].hex(' ')}")
        for r in test_hypotheses(store, info):
            print(f"  {r['name']:<14} 落在 bounds 内 {r['pos_score']:>6.2%}  "
                  f"前3点={[tuple(round(x,3) for x in p) for p in r['pts']]}")
    store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
