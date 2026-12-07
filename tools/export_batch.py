#!/usr/bin/env python
"""Final batch export of weapon meshes.

Decode rule (standardised):
  * interleaved A/B: stride = data_bytes / vtx (integer, 20..80), position =
    first f32x3 channel at data offset 0.
  * layout C fallback: contiguous f32 (x,y,z) triples, 12 B/vertex.
  * rotate -90 deg about X  (Z-up -> Y-up): (x,y,z) -> (x, z, -y).
  * normalise each mesh to unit size, lay out in a grid, metallic grey.

Outputs out/web_gun/batch.html (single-file) + out/batch_summary.json.
"""
from __future__ import annotations

import json
import math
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

NON_WEAPON = ("SnowMan", "Christmas", "Gingerbread", "Tree", "Plane", "EXT_", "FX_")


def is_weapon(name: str) -> bool:
    if any(x in name for x in NON_WEAPON):
        return False
    return any(t in name for t in (
        "Wea", "Rai", "Muz", "_1P", "_3P", "Pistol", "Rifle", "Melee",
        "Knife", "Lethal", "Tactical", "Bone_L"))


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


def decode_mesh(store, mo, vtx, faces):
    d = store.read(mo, 0x60)
    idx_bytes = struct.unpack_from("<I", d, 0x50)[0]
    after = 0x54 + idx_bytes
    cands = []

    # interleaved A/B: stride = data_bytes/vtx, position @ data offset 0
    region = store.read(mo + after, 256)
    for off in range(0, 200):
        D = struct.unpack_from("<I", region, off)[0]
        if D % vtx == 0 and 20 <= D // vtx <= 80:
            stride = D // vtx
            data_off = after + off + 4
            blob = store.read(mo + data_off, vtx * stride)
            arr = np.frombuffer(blob, dtype="<f4")
            step = stride // 4
            if step < 3:
                continue
            x = arr[0::step][:vtx]
            y = arr[1::step][:vtx]
            z = arr[2::step][:vtx]
            if min(len(x), len(y), len(z)) == vtx:
                pos = np.stack([x, y, z], axis=1).astype(np.float64)
                if np.isfinite(pos).all():
                    cands.append(pos)

    # layout C: contiguous f32 triples
    hdr = store.read(mo + after, 0x40)
    ch = struct.unpack_from("<I", hdr, 12)[0]
    ch = ch if 0 < ch < 64 else 0
    data_off_c = after + 16 + ch * 4 + 4
    raw = store.read(mo + data_off_c, vtx * 12)
    pos_c = np.frombuffer(raw, dtype="<f4")[: vtx * 3].reshape(vtx, 3).astype(np.float64)
    if np.isfinite(pos_c).all():
        cands.append(pos_c)

    if not cands:
        return None
    return max(cands, key=lambda p: coherence(p, faces))


def rot_n90x(pos):
    return np.stack([pos[:, 0], pos[:, 2], -pos[:, 1]], axis=1)


def main() -> int:
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    cat = [json.loads(l) for l in open("out/mesh_catalog.jsonl", encoding="utf-8")]
    sel = [r for r in cat if is_weapon(r["name"]) and 50 <= r["vertex_count"] <= 200_000]
    if limit > 0:
        sel = sel[:limit]
    print(f"candidates={len(sel)}")

    store = ast.AssetStore(BASE)
    store.build(cache_path="out/.store_cache.json")

    payloads = []
    summary = []
    for i, r in enumerate(sel):
        nm = r["name"]
        try:
            mo = find_mesh(store, r["offset"], r["vertex_count"])
            if mo is None:
                summary.append({"name": nm, "ok": False, "why": "no fingerprint"})
                continue
            d = store.read(mo, 0x60)
            idx_bytes = struct.unpack_from("<I", d, 0x50)[0]
            idx = np.frombuffer(store.read(mo + 0x54, idx_bytes), dtype="<u2")
            faces = idx[:(len(idx) // 3) * 3].reshape(-1, 3).astype(np.int64)
            pos = decode_mesh(store, mo, r["vertex_count"], faces)
            if pos is None or len(faces) < 20:
                summary.append({"name": nm, "ok": False, "why": "no decode"})
                continue
            coh = coherence(pos, faces)
            pos = rot_n90x(pos)
            pos = pos - pos.mean(0)
            span = float((pos.max(0) - pos.min(0)).max()) or 1.0
            pos = pos / span * 0.9
            payloads.append({
                "name": nm, "positions": pos.ravel().tolist(),
                "indices": faces.ravel().tolist(),
                "material": {"baseColorFactor": [0.72, 0.74, 0.8, 1.0],
                             "metallicFactor": 0.9, "roughnessFactor": 0.35},
            })
            summary.append({"name": nm, "ok": True, "vtx": r["vertex_count"], "coh": round(coh, 3)})
            print(f"  [{i}] {nm}: vtx={r['vertex_count']} coh={coh:.3f}")
        except Exception as e:  # noqa: BLE001
            summary.append({"name": nm, "ok": False, "why": str(e)[:60]})
    store.close()

    n = len(payloads)
    cols = max(1, math.ceil(math.sqrt(n)))
    for i, m in enumerate(payloads):
        gx = (i % cols) - cols / 2.0
        gz = (i // cols) - (n // cols) / 2.0
        p = np.asarray(m["positions"], dtype=np.float64).reshape(-1, 3)
        p[:, 0] += gx * 2.0
        p[:, 2] += gz * 2.0
        m["positions"] = p.ravel().tolist()

    glb = glb_writer.build_glb(payloads, name="codm_weapon_batch")
    with open("out/web_gun/batch.html", "w", encoding="utf-8") as fh:
        fh.write(build_html(glb, "CODM 武器批量", subtitle=f"{n} 个网格 · 金属灰"))
    ok = [s for s in summary if s["ok"]]
    json.dump(summary, open("out/batch_summary.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    print(f"\nexported {n}/{len(sel)} -> out/web_gun/batch.html ({len(glb)/1e6:.1f} MB)")
    print(f"skipped {len(summary)-len(ok)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
