#!/usr/bin/env python
"""Export verified-good static UI guns, unified orientation + naming whitelist.

Fixes:
  1. orient_gun: reorder axes so longest (barrel) -> X horizontal, middle
     (height) -> Y up, shortest (width) -> Z.  All guns lie flat.
  2. Naming whitelist/blacklist (replaces geometric shape filters): only
     weapon-model meshes pass; FX/Plane/parts/decals are dropped by name.
  3. Grid array, metallic-grey with nice PBR values.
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
# --- 命名白名单：只有这些武器型号的「完整枪身」才导出 ---
WEAPON_MODELS = ("M1887", "AK117", "KN44", "OTS9", "Type19", "UZI")

# 通用武器词（用户要求的白名单关键字）
GENERIC_WEAPON = ("weapon", "gun", "rifle")

# --- 命名黑名单：特效件 / 部件 / 贴花 / 非枪资产（大小写不敏感）---
BLACKLIST = (
    # 用户点名的 5 类
    "fx", "plane", "glass", "muzzle", "charm",
    # 枪械部件（管子/曲面）
    "muz", "grip", "mag", "bar", "stock", "sto", "sig", "sight", "bone",
    "cyl", "tube", "decal", "frame", "mask", "sphere", "circle", "torus", "cone",
    # 特效 / 贴花
    "killmore", "huanwen", "glow", "deng", "qiangwei", "qiangtou",
    "trail", "screen", "ngui", "kangjia", "bloom", "ejector",
    "suipian", "frag", "bullet", "gunfire", "danke", "shell", "ammo",
    "zhuzi", "koshka", "redgun", "huan", "qiu",
    # 非枪资产 / 视模型
    "throw", "gameplay", "box", "props", "ext", "stimshot",
    "1p", "3p",
)

# 反碎片保护：完整枪身 >= 3229 顶点，碎片/贴花 <= 874
MIN_VERTS = 1000


def _norm(name):
    return name.lower().replace("_", "").replace("-", "")


def name_ok(name):
    """命名白名单 + 黑名单（不再用几何形状过滤）。"""
    t = _norm(name)
    if any(b in t for b in BLACKLIST):
        return False
    return (any(_norm(m) in t for m in WEAPON_MODELS)
            or any(g in t for g in GENERIC_WEAPON))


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
    """网格拓扑连贯度（0..1）：用于剔除解码失败的坏网格（读错 offset / 蒙皮），
    不是「枪形」过滤。真实枪身连贯度高（>0.9），读错的网格边长得不到一致尺度。"""
    if len(faces) == 0 or not np.isfinite(pos).all():
        return 0.0
    a, b, c = pos[faces[:, 0]], pos[faces[:, 1]], pos[faces[:, 2]]
    e = np.concatenate([np.linalg.norm(b - a, axis=1),
                        np.linalg.norm(c - b, axis=1),
                        np.linalg.norm(c - a, axis=1)])
    span = float((pos.max(0) - pos.min(0)).max())
    return float(np.mean(e < 0.05 * span)) if span > 0 else 0.0


def decode_positions(store, mo, vtx):
    """Stream-aware 顶点解码。

    通道描述符 = u16 大端：高 8 位 = 流索引，低 8 位 = 该流内的字节偏移。
    type: 0=f32(4B/分量), 1=f16(2B/分量), 2=u8(1B/分量), 其他按 4B 估。
    各流按序首尾相接（流 0 在前）；位置永远是流 0 里第一个 f32x3。
    关键：之前 decode_layout_c 硬编码 stride=12（只读 vtx*12 连续字节），
    对「位置+法线+UV 交错」的 AoS 网格会读串位（KN44 解成立方体的根因）。
    """
    d = store.read(mo, 0x60)
    idx_bytes = struct.unpack_from("<I", d, 0x50)[0]
    after = 0x54 + idx_bytes
    sh = store.read(mo + after, 0x60)
    _h0, _h1, _hvc, chc = struct.unpack_from("<4I", sh, 0)
    chc = chc if 0 < chc <= 16 else 0
    widths = {0: 4, 1: 2, 2: 1}  # 每分量字节数
    stream_stride: dict[int, int] = {}
    pos_boff: int | None = None
    for i in range(chc):
        off, ct, cp = struct.unpack_from(">HBB", sh, 16 + i * 4)
        if cp <= 0:
            continue
        stream = off >> 8
        boff = off & 0xFF
        w = widths.get(ct, 4) * cp
        stream_stride[stream] = max(stream_stride.get(stream, 0), boff + w)
        if pos_boff is None and stream == 0 and ct == 0 and cp == 3:
            pos_boff = boff
    if pos_boff is None:
        return None
    s0 = stream_stride.get(0, 12)
    data_off = after + 16 + chc * 4 + 4
    data_bytes = struct.unpack_from("<I", store.read(mo + data_off - 4, 4), 0)[0]
    if data_bytes < vtx * s0 or data_bytes > vtx * 4096:
        return None
    blob = store.read(mo + data_off, data_bytes)
    pos = np.empty((vtx, 3), dtype=np.float64)
    for v in range(vtx):
        pos[v] = struct.unpack_from("<3f", blob, v * s0 + pos_boff)
    return pos


def orient_gun(pos):
    """Reorder axes so longest->X (barrel horizontal), middle->Y (up), shortest->Z."""
    spans = pos.max(0) - pos.min(0)
    order = np.argsort(spans)[::-1]  # longest, middle, shortest
    return pos[:, order]


def main() -> int:
    rows = [json.loads(l) for l in open("out/mesh_catalog.jsonl", encoding="utf-8")]
    by_name = {}
    for r in rows:
        if name_ok(r["name"]):
            by_name.setdefault(r["name"], []).append(r)
    print(f"命名白名单候选={len(by_name)}")

    store = ast.AssetStore(BASE)
    store.build(cache_path="out/.store_cache.json")

    payloads = []
    for nm, entries in by_name.items():
        entries.sort(key=lambda r: r["vertex_count"], reverse=True)  # 优先完整枪身
        for r in entries:
            if r["vertex_count"] < MIN_VERTS:
                continue
            try:
                mo = find_mesh(store, r["offset"], r["vertex_count"])
                if mo is None:
                    continue
                d = store.read(mo, 0x60)
                idx_bytes = struct.unpack_from("<I", d, 0x50)[0]
                idx = np.frombuffer(store.read(mo + 0x54, idx_bytes), dtype="<u2")
                faces = idx[:(len(idx) // 3) * 3].reshape(-1, 3).astype(np.int64)
                if len(faces) < 20:
                    continue
                pos = decode_positions(store, mo, r["vertex_count"])
                if pos is None or not np.isfinite(pos).all():
                    continue
                # 解码校验：坐标天文数字（读错 offset）→ 丢弃
                if float((pos.max(0) - pos.min(0)).max()) > 3.0:
                    continue
                # 解码校验：拓扑不连贯（读错 offset / 蒙皮）→ 丢弃
                if coherence(pos, faces) < 0.85:
                    continue
                pos = orient_gun(pos)
                pos = pos - pos.mean(0)
                span = pos.max(0) - pos.min(0)
                pos = pos / float(span.max()) * 0.9
                payloads.append({
                    "name": nm, "positions": pos.ravel().tolist(),
                    "indices": faces.ravel().tolist(),
                    "material": {"baseColorFactor": [0.70, 0.73, 0.80, 1.0],
                                 "metallicFactor": 0.95, "roughnessFactor": 0.28},
                })
                print(f"  ok {nm}: vtx={r['vertex_count']} "
                      f"dims=[{span[0]:.2f},{span[1]:.2f},{span[2]:.2f}]")
                break
            except Exception:  # noqa: BLE001
                continue
    store.close()

    n = len(payloads)
    cols = max(1, math.ceil(math.sqrt(n)))
    for i, m in enumerate(payloads):
        gx = (i % cols) - cols / 2.0
        gz = (i // cols) - (n // cols) / 2.0
        p = np.asarray(m["positions"], dtype=np.float64).reshape(-1, 3)
        p[:, 0] += gx * 2.2
        p[:, 2] += gz * 2.2
        m["positions"] = p.ravel().tolist()

    glb = glb_writer.build_glb(payloads, name="codm_ui_weapons")
    with open("out/web_gun/batch_ui.html", "w", encoding="utf-8") as fh:
        fh.write(build_html(glb, "CODM 武器（静态 UI 展示）", subtitle=f"{n} 个完整枪械 · 金属灰 · 平放"))
    print(f"\nexported {n} -> out/web_gun/batch_ui.html ({len(glb)/1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
