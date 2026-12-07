#!/usr/bin/env python
"""Verify f32 position decode and whether seam-duplicate vertices cause the
component count to be inflated.  Also writes a corrected OBJ.
"""
from __future__ import annotations

import json
import os
import struct
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "lib"))

from codm import asset_store as ast  # noqa: E402
import diag_topology as dt  # noqa: E402

BASE = (
    r"C:\CODMGameApps\CN\emulator\Extract\CODM\CODM_Data"
    r"\StreamingAssets\AssetBundle\base"
)
SIG = b"\x01\x00\x00\x00\x00\x00\x00\x00"


def find_mesh(store, off0, vtx_want, win=2 << 20):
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


def load_mesh(store, name):
    rows = [json.loads(l) for l in open("out/mesh_catalog.jsonl", encoding="utf-8")]
    cand = next(r for r in rows if r.get("name") == name)
    mo = find_mesh(store, cand["offset"], cand["vertex_count"])
    d = store.read(mo, 0x60)
    v, z0, idx_n, z1, z2, vtx = struct.unpack_from("<6I", d, 0)
    b = struct.unpack_from("<6f", d, 0x18)
    idx_bytes = struct.unpack_from("<I", d, 0x50)[0]
    after = 0x54 + idx_bytes
    hdr = store.read(mo + after, 0x40)
    ch = struct.unpack_from("<6I", hdr, 0)[3]
    data_off = after + 16 + ch * 4 + 4
    idx = np.frombuffer(store.read(mo + 0x54, idx_bytes), dtype="<u2")
    faces = idx[:(len(idx) // 3) * 3].reshape(-1, 3).astype(np.int64)
    # ---- the fix: positions are contiguous f32 (x,y,z) triples, 12 B/vertex ----
    raw = store.read(mo + data_off, vtx * 12)
    pos = np.frombuffer(raw, dtype="<f4").reshape(vtx, 3).astype(np.float64)
    return vtx, faces, pos, b


def main() -> int:
    import trimesh
    store = ast.AssetStore(BASE)
    store.build(cache_path="out/.store_cache.json")

    for name in ("AK117BFH_UI_lod0", "Wea01_M1887CHBMWEA_UI008"):
        vtx, faces, pos, b = load_mesh(store, name)
        lo, hi = pos.min(0), pos.max(0)
        uniq = len(np.unique(np.round(pos, 6), axis=0))
        tm0 = trimesh.Trimesh(vertices=pos, faces=faces, process=False)
        c0 = tm0.split(only_watertight=False)
        tm1 = trimesh.Trimesh(vertices=pos, faces=faces, process=True)
        c1 = tm1.split(only_watertight=False)
        print(f"\n=== {name} ===")
        print(f"  vtx={vtx} faces={len(faces)}")
        print(f"  dims XYZ = {[round(x,4) for x in (hi-lo)]}  bounds={[round(x,4) for x in b]}")
        print(f"  unique rounded positions = {uniq}/{vtx}  (seam duplicates = {vtx-uniq})")
        print(f"  RAW components (no merge)     = {len(c0)}  top={sorted([len(c.vertices) for c in c0],reverse=True)[:6]}")
        print(f"  MERGED components (weld seams) = {len(c1)}  verts {len(tm1.vertices)} "
              f"top={sorted([len(c.vertices) for c in c1],reverse=True)[:6]}")
        dt.render_grid(pos, faces, os.path.join("out", "render", f"{name}_f32.png"))
        with open(os.path.join("out", "web_gun", f"{name}_F32.obj"), "w", encoding="utf-8") as fh:
            fh.write(f"# {name} F32 vtx={vtx} tri={len(faces)}\n")
            for k in range(vtx):
                fh.write(f"v {pos[k,0]:.6f} {pos[k,1]:.6f} {pos[k,2]:.6f}\n")
            for t in range(len(faces)):
                fh.write(f"f {faces[t,0]+1} {faces[t,1]+1} {faces[t,2]+1}\n")
    store.close()
    print("\nwrote out/web_gun/*_F32.obj and out/render/*_f32.png")
    return 0


if __name__ == "__main__":
    sys.exit(main())
