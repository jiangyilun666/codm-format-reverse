#!/usr/bin/env python
"""Decode 1P/3P interleaved meshes correctly.

stride = data_bytes / vtx (integer).  data_bytes is found by scanning for the
u32 whose value == vtx * k (24..80).  Position = first f32x3 channel, at data
offset 0.  Exports OBJ + GLB + single-file HTML (metallic grey).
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
sys.path.insert(0, os.path.join(HERE, ".."))

from codm import asset_store as ast  # noqa: E402
import glb_writer  # noqa: E402
from glb_to_html import build_html  # noqa: E402

BASE = (
    r"C:\CODMGameApps\CN\emulator\Extract\CODM\CODM_Data"
    r"\StreamingAssets\AssetBundle\base"
)
SIG = b"\x01\x00\x00\x00\x00\x00\x00\x00"


def find_mesh(store, off0, vtx_want, win=2 << 21):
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


def coherence(pos, faces):
    if len(faces) == 0 or not np.isfinite(pos).all():
        return 0.0
    a, b, c = pos[faces[:, 0]], pos[faces[:, 1]], pos[faces[:, 2]]
    e = np.concatenate([np.linalg.norm(b - a, axis=1),
                        np.linalg.norm(c - b, axis=1),
                        np.linalg.norm(c - a, axis=1)])
    span = float((pos.max(0) - pos.min(0)).max())
    if span <= 0:
        return 0.0
    return float(np.mean(e < 0.05 * span))


def decode(store, mo, vtx, faces):
    d = store.read(mo, 0x60)
    idx_bytes = struct.unpack_from("<I", d, 0x50)[0]
    after = 0x54 + idx_bytes
    region = store.read(mo + after, 256)
    # find data_bytes: u32 D where D == vtx * stride, stride in [24,80]
    for off in range(0, 200):
        D = struct.unpack_from("<I", region, off)[0]
        if D % vtx == 0 and 24 <= D // vtx <= 80:
            stride = D // vtx
            data_off = after + off + 4
            blob = store.read(mo + data_off, vtx * stride)
            arr = np.frombuffer(blob, dtype="<f4")
            step = stride // 4
            x = arr[0::step][:vtx]
            y = arr[1::step][:vtx]
            z = arr[2::step][:vtx]
            if min(len(x), len(y), len(z)) < vtx:
                continue
            pos = np.stack([x, y, z], axis=1).astype(np.float64)
            if not np.isfinite(pos).all():
                continue
            coh = coherence(pos, faces)
            return stride, coh, pos
    return None


def main() -> int:
    names = sys.argv[1:] or ["Wea01_M1887CHBMWEA_1P003", "Wea01_AK47ICBRifle_1P002"]
    cat = {json.loads(l)["name"]: json.loads(l)
           for l in open("out/mesh_catalog.jsonl", encoding="utf-8")}
    store = ast.AssetStore(BASE)
    store.build(cache_path="out/.store_cache.json")
    payloads = []
    for name in names:
        r = cat[name]
        mo = find_mesh(store, r["offset"], r["vertex_count"])
        if mo is None:
            print(f"{name}: no hit")
            continue
        d = store.read(mo, 0x60)
        idx_bytes = struct.unpack_from("<I", d, 0x50)[0]
        idx = np.frombuffer(store.read(mo + 0x54, idx_bytes), dtype="<u2")
        faces = idx[:(len(idx) // 3) * 3].reshape(-1, 3).astype(np.int64)
        res = decode(store, mo, r["vertex_count"], faces)
        if res is None:
            print(f"{name}: no valid stride")
            continue
        stride, coh, pos = res
        dims = (pos.max(0) - pos.min(0)).tolist()
        print(f"{name}: stride={stride} coh={coh:.3f} "
              f"dims=[{dims[0]:.3f},{dims[1]:.3f},{dims[2]:.3f}]")
        payloads.append({
            "name": name, "positions": pos.ravel().tolist(),
            "indices": faces.ravel().tolist(),
            "material": {"baseColorFactor": [0.72, 0.74, 0.8, 1.0],
                         "metallicFactor": 0.9, "roughnessFactor": 0.35},
        })
        safe = name.replace("/", "_")
        with open(f"out/web_gun/{safe}.obj", "w", encoding="utf-8") as fh:
            fh.write(f"# {name} vtx={len(pos)} tri={len(faces)}\n")
            for k in range(len(pos)):
                fh.write(f"v {pos[k,0]:.6f} {pos[k,1]:.6f} {pos[k,2]:.6f}\n")
            for t in range(len(faces)):
                fh.write(f"f {faces[t,0]+1} {faces[t,1]+1} {faces[t,2]+1}\n")
    store.close()

    if payloads:
        glb = glb_writer.build_glb(payloads, name="codm_1p_weapons")
        with open("out/web_gun/1p_weapons.glb", "wb") as fh:
            fh.write(glb)
        html = build_html(glb, "CODM 实战武器（1P）", subtitle=f"{len(payloads)} 个网格 · 金属灰")
        with open("out/web_gun/1p_weapons.html", "w", encoding="utf-8") as fh:
            fh.write(html)
        print(f"exported {len(payloads)} -> out/web_gun/1p_weapons.html "
              f"({len(glb)/1e6:.1f} MB glb)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
