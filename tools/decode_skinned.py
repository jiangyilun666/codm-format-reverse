#!/usr/bin/env python
"""解析并解码 1P 蒙皮网格（Wea01_M1887CHBMWEA_1P003）。

破解点：
  1. 顶点流头有 2 字节对齐（index_count 为奇数时 idx_bytes mod 4 == 2）。
  2. 顶点数据结束后紧跟着「骨骼段」（Skeleton）：骨名 + TRS 变换 + 权重/索引。

用法：
  --dump    打印骨骼段结构（骨数候选、TRS 变换、权重/索引候选）。
  --lbs     尝试 Linear Blend Skinning 并导出 GLB/HTML。
"""
from __future__ import annotations

import json
import struct
import sys

import numpy as np

import os
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
sys.path.insert(0, os.path.join(HERE, ".."))

from codm import asset_store as ast  # noqa: E402
import glb_writer  # noqa: E402
from glb_to_html import build_html  # noqa: E402

BASE = (
    r"C:\\CODMGameApps\\CN\\emulator\\Extract\\CODM\\CODM_Data"
    r"\\StreamingAssets\\AssetBundle\\base"
)
SIG = b"\x01\x00\x00\x00\x00\x00\x00\x00"
NAME = "Wea01_M1887CHBMWEA_1P003"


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


def parse_mesh(store, mo, vtx):
    """返回 (positions, indices, stride, channels, mesh_end)。"""
    d = store.read(mo, 0x60)
    idxc = struct.unpack_from("<I", d, 0x08)[0]
    idx_bytes = struct.unpack_from("<I", d, 0x50)[0]
    idx = np.frombuffer(store.read(mo + 0x54, idx_bytes), dtype="<u2")
    faces = idx[:(len(idx) // 3) * 3].reshape(-1, 3).astype(np.int64)
    # 顶点流头 4 字节对齐
    base = 0x54 + idx_bytes
    after = (base + 3) & ~3
    sh = store.read(mo + after, 0x60)
    _h0, _h1, hvc, chc = struct.unpack_from("<4I", sh, 0)
    chc = chc if 0 < chc <= 16 else 0
    widths = {0: 4, 1: 2, 2: 1}
    stream_stride: dict[int, int] = {}
    channels = []
    pos_boff = None
    for i in range(chc):
        off, ct, cp = struct.unpack_from(">HBB", sh, 16 + i * 4)
        stream = off >> 8
        boff = off & 0xFF
        if cp > 0:
            w = widths.get(ct, 4) * cp
            stream_stride[stream] = max(stream_stride.get(stream, 0), boff + w)
        if pos_boff is None and stream == 0 and ct == 0 and cp == 3:
            pos_boff = boff
        channels.append((stream, boff, ct, cp))
    s0 = stream_stride.get(0, 12)
    data_off = after + 16 + chc * 4 + 4
    data_bytes = struct.unpack_from("<I", store.read(mo + data_off - 4, 4), 0)[0]
    blob = store.read(mo + data_off, data_bytes)
    pos = np.empty((vtx, 3), dtype=np.float64)
    for v in range(vtx):
        pos[v] = struct.unpack_from("<3f", blob, v * s0 + pos_boff)
    mesh_end = mo + data_off + data_bytes
    return pos, faces, s0, channels, mesh_end


def quat_to_matrix(q):
    x, y, z, w = q
    return np.array([
        [1 - 2*(y*y+z*z), 2*(x*y - z*w), 2*(x*z + y*w)],
        [2*(x*y + z*w), 1 - 2*(x*x+z*z), 2*(y*z - x*w)],
        [2*(x*z - y*w), 2*(y*z + x*w), 1 - 2*(x*x+y*y)],
    ], dtype=np.float64)


def trs_to_matrix(pos, quat, scale):
    m = np.eye(4, dtype=np.float64)
    m[:3, :3] = quat_to_matrix(quat) @ np.diag(scale)
    m[:3, 3] = pos
    return m


def dump(store):
    cat = {json.loads(l)["name"]: json.loads(l)
           for l in open("out/mesh_catalog.jsonl", encoding="utf-8")}
    r = cat[NAME]
    vtx = r["vertex_count"]
    mo = find_mesh(store, r["offset"], vtx)
    pos, faces, stride, channels, mesh_end = parse_mesh(store, mo, vtx)
    print(f"mesh: mo={mo} vtx={vtx} idx={r['index_count']} stride={stride}")
    print(f"  pos span = {[round(float(x), 4) for x in (pos.max(0)-pos.min(0))]}")
    print(f"  mesh_end = {mesh_end}")

    # 对象边界 = 下一个 mesh 的 offset
    offs = sorted(set(x["offset"] for x in cat.values()))
    i = offs.index(r["offset"])
    next_off = offs[i + 1] if i + 1 < len(offs) else store.total
    skel = store.read(mesh_end, next_off - mesh_end)
    n = len(skel)
    print(f"skeleton size = {n} B ({n/1024:.1f} KB)")

    arr = np.frombuffer(skel, dtype="<f4")

    # 1) 向量化找长度前缀字符串
    names = []
    k = 0
    while k < n - 4:
        ln = struct.unpack_from("<I", skel, k)[0]
        if 4 <= ln <= 256 and k + 4 + ln <= n:
            s = skel[k + 4:k + 4 + ln]
            if all(32 <= c < 127 for c in s):
                names.append((k, s.decode("ascii")))
                k += 4 + ln
                continue
        k += 1
    print(f"length-prefixed strings: {len(names)}")
    for off, nm in names:
        print(f"  @0x{off:05x}: {nm!r}")

    # 2) 向量化找单位四元数（TRS 旋转）
    q0, q1, q2, q3 = arr[:-3], arr[1:-2], arr[2:-1], arr[3:]
    norm2 = q0*q0 + q1*q1 + q2*q2 + q3*q3
    unit = np.abs(norm2 - 1.0) < 0.0005
    # 只保留 4 字节对齐、且 scale（j+7..j+9）≈1 的（TRS 特征）
    hits = []
    for j in np.nonzero(unit)[0]:
        if j * 4 % 4 != 0:
            continue
        if j + 10 > len(arr):
            continue
        sc = arr[j+7:j+10]
        if float(np.abs(sc - 1.0).max()) < 0.02:
            hits.append((j*4, [round(float(x),4) for x in arr[j:j+4]],
                         [round(float(x),4) for x in arr[j+4:j+7]],
                         [round(float(x),4) for x in sc]))
    print(f"TRS candidates (unit quat + scale~1): {len(hits)}")
    for off, q, p, s in hits[:40]:
        print(f"  @0x{off:05x}: q={q} pos={p} scale={s}")

    # 3) 向量化找 4x4 bindpose 矩阵（row-major 尾行 [0,0,0,1]）
    m12, m13, m14, m15 = arr[12::16], arr[13::16], arr[14::16], arr[15::16]
    tail_ok = (np.abs(m12) < 1e-3) & (np.abs(m13) < 1e-3) & (np.abs(m14) < 1e-3) & (np.abs(m15 - 1.0) < 1e-3)
    idx16 = np.nonzero(tail_ok)[0]
    print(f"4x4 row-major bindpose (tail [0,0,0,1]): {len(idx16)} @ offsets {[(int(x)*64) for x in idx16[:20]]}")

    return pos, faces, mesh_end, skel


def main() -> int:
    store = ast.AssetStore(BASE)
    store.build(cache_path="out/.store_cache.json")
    try:
        dump(store)
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
