#!/usr/bin/env python
"""把武器网格（SoA int16 量化）正确导出为 OBJ + GLB + 单文件 HTML。

实测布局（布局 C，2026-12-02 修正）::

    位置 = 连续 f32 三元组 (x, y, z)，12 B/顶点 —— **不是 int16 量化**。
    （旧结论 int16 SoA 会把枪解成平板/碎块；f32 stride3 相干度 97.8%，渲染为正确枪形。）
    记录级 stride = 16 B（12 B 位置 + 4 B 其它通道），data_bytes = 16 × vtx + 4。
    索引 = u16 LE，起点 0x54，idx_bytes = idx_count × 2。

顶点数据起点在「索引区之后」的顶点流头 + 通道表 + data_bytes 之后，
且是**相对网格起点**的偏移（调用 store.read 时必须加上网格绝对偏移）。

用法::
    python tools/export_weapon.py AK117BFH_UI_lod0
    python tools/export_weapon.py --all-weapon     # 导出全部武器网格的 OBJ
"""
from __future__ import annotations

import json
import os
import struct
import sys

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "lib"))
sys.path.insert(0, os.path.join(_HERE, "..", "tools"))
sys.path.insert(0, os.path.join(_HERE, ".."))

from codm import asset_store as ast  # noqa: E402

BASE = (
    r"C:\CODMGameApps\CN\emulator\Extract\CODM\CODM_Data"
    r"\StreamingAssets\AssetBundle\base"
)
SIG = b"\x01\x00\x00\x00\x00\x00\x00\x00"


def locate(store, rows, gname: str) -> tuple[int, dict]:
    cand = next((r for r in rows if r.get("name") == gname), None)
    if cand is None:
        raise KeyError(gname)
    lo = max(0, cand["offset"] - (2 << 20))
    buf = store.read(lo, 4 << 20)
    p = buf.find(SIG)
    while p >= 0:
        v, z0, idx, z1, z2, vtx = struct.unpack_from("<6I", buf, p)
        if v == 1 and not (z0 or z1 or z2) and vtx == cand["vertex_count"]:
            return lo + p, cand
        p = buf.find(SIG, p + 1)
    raise RuntimeError(f"找不到 {gname}")


def extract_mesh(store, rows, gname: str) -> dict:
    mo, cand = locate(store, rows, gname)
    d = store.read(mo, 0x60)
    v, z0, idx_n, z1, z2, vtx = struct.unpack_from("<6I", d, 0)
    bounds = struct.unpack_from("<6f", d, 0x18)
    idx_bytes = struct.unpack_from("<I", d, 0x50)[0]
    idx = np.frombuffer(store.read(mo + 0x54, idx_bytes), dtype="<u2").astype(np.int64)
    after = 0x54 + idx_bytes
    hdr = store.read(mo + after, 0x40)
    ch = struct.unpack_from("<I", hdr, 12)[0]
    data_bytes = struct.unpack_from("<I", hdr, 16 + ch * 4)[0]
    data_off = after + 16 + ch * 4 + 4
    raw = store.read(mo + data_off, vtx * 12)   # ← 关键：mo + 局部偏移
    # 位置是连续 f32 (x,y,z) 三元组，12 B/顶点；按 int16 SoA 解会得到平板。
    pos = np.frombuffer(raw, dtype="<f4").reshape(vtx, 3).astype(np.float64)
    stride = data_bytes // vtx if vtx else 0
    return {"name": gname, "vertex_count": vtx, "index_count": idx_n,
            "bounds": bounds, "stride": stride, "indices": idx, "positions": pos}


def write_obj(mesh: dict, path: str) -> None:
    pos, idx, vtx = mesh["positions"], mesh["indices"], mesh["vertex_count"]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"# {mesh['name']} vtx={vtx} tri={len(idx)//3}\n")
        for k in range(vtx):
            fh.write(f"v {pos[k, 0]:.6f} {pos[k, 1]:.6f} {pos[k, 2]:.6f}\n")
        for t in range(0, len(idx) - 2, 3):
            fh.write(f"f {idx[t]+1} {idx[t+1]+1} {idx[t+2]+1}\n")


def main() -> int:
    rows = [json.loads(l) for l in open("out/mesh_catalog.jsonl", encoding="utf-8")]
    store = ast.AssetStore(BASE)
    store.build(cache_path="out/.store_cache.json")

    names = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not names:
        names = ["AK117BFH_UI_lod0", "Wea01_M1887CHBMWEA_UI008"]

    import glb_writer
    from glb_to_html import build_html

    os.makedirs("out/web_gun", exist_ok=True)
    for nm in names:
        try:
            mesh = extract_mesh(store, rows, nm)
        except (KeyError, RuntimeError) as e:
            print(f"✗ {nm}: {e}")
            continue
        safe = nm.replace("/", "_")
        write_obj(mesh, f"out/web_gun/{safe}.obj")
        pos = mesh["positions"].ravel().tolist()
        idx = mesh["indices"].tolist()
        payload = [{"name": nm, "positions": pos, "indices": idx,
                    "material": {"baseColorFactor": [0.32, 0.34, 0.36, 1.0],
                                 "metallicFactor": 0.4, "roughnessFactor": 0.5,
                                 "doubleSided": True}}]
        glb = glb_writer.build_glb(payload, name=nm)
        open(f"out/web_gun/{safe}.glb", "wb").write(glb)
        html = build_html(glb, f"CODM · {nm}",
                          subtitle=f"{mesh['vertex_count']:,} 顶点 / "
                                   f"{mesh['index_count']//3:,} 三角面 / stride {mesh['stride']}")
        open(f"out/web_gun/{safe}.html", "w", encoding="utf-8").write(html)
        dims = [round(float(mesh['positions'][:, i].max() - mesh['positions'][:, i].min()), 4)
                for i in range(3)]
        print(f"✓ {nm}: vtx={mesh['vertex_count']:,} tri={mesh['index_count']//3:,} "
              f"stride={mesh['stride']} dims={dims}")
        print(f"  -> out/web_gun/{safe}.html")
    store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
