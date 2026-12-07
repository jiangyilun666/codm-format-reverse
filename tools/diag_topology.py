#!/usr/bin/env python
"""拓扑 + 着色渲染诊断：判断导出的 OBJ 网格是「碎裂」还是「连贯」。

用法::
    python tools/diag_topology.py out/web_gun/AK117BFH_UI_lod0.obj [...]
输出:
    - 控制台: 连通分量 / 边长 / 面积 统计
    - out/render/<stem>_topo.png : 2x2 正交着色视图
    - out/render/<stem>_topo.json: 统计
"""
from __future__ import annotations

import json
import math
import os
import sys

import numpy as np
from PIL import Image, ImageDraw


# ---------------------------------------------------------------- load
def load_obj(path: str):
    verts = []
    faces = []
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            if line[:2] == "v ":
                p = line.split()
                if len(p) >= 4:
                    verts.append((float(p[1]), float(p[2]), float(p[3])))
            elif line[:2] == "f ":
                p = line.split()
                if len(p) >= 4:
                    tri = [int(tok.split("/")[0]) - 1 for tok in p[1:]]
                    for k in range(1, len(tri) - 1):
                        faces.append((tri[0], tri[k], tri[k + 1]))
    return np.asarray(verts, dtype=np.float64), np.asarray(faces, dtype=np.int64)


# ---------------------------------------------------------------- topo
class UF:
    def __init__(self, n: int):
        self.p = list(range(n))

    def find(self, a: int) -> int:
        p = self.p
        while p[a] != a:
            p[a] = p[p[a]]
            a = p[a]
        return a

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


def component_sizes(nv: int, faces: np.ndarray):
    uf = UF(nv)
    for tri in faces:
        a, b, c = int(tri[0]), int(tri[1]), int(tri[2])
        uf.union(a, b)
        uf.union(b, c)
    used = np.unique(faces)
    cnt: dict[int, int] = {}
    for v in used:
        r = uf.find(int(v))
        cnt[r] = cnt.get(r, 0) + 1
    return sorted(cnt.values(), reverse=True)


def edge_lengths(verts: np.ndarray, faces: np.ndarray) -> np.ndarray:
    edges = set()
    for tri in faces:
        a, b, c = int(tri[0]), int(tri[1]), int(tri[2])
        for x, y in ((a, b), (b, c), (c, a)):
            edges.add((min(x, y), max(x, y)))
    E = np.asarray(list(edges), dtype=np.int64)
    return np.linalg.norm(verts[E[:, 0]] - verts[E[:, 1]], axis=1)


def face_area(verts: np.ndarray, faces: np.ndarray) -> np.ndarray:
    a = verts[faces[:, 0]]
    b = verts[faces[:, 1]]
    c = verts[faces[:, 2]]
    return 0.5 * np.linalg.norm(np.cross(b - a, c - a), axis=1)


# ---------------------------------------------------------------- render
def face_normals(verts: np.ndarray, faces: np.ndarray) -> np.ndarray:
    a = verts[faces[:, 0]]
    b = verts[faces[:, 1]]
    c = verts[faces[:, 2]]
    n = np.cross(b - a, c - a)
    ln = np.linalg.norm(n, axis=1)
    ln[ln == 0] = 1.0
    return n / ln[:, None]


def rotation(yaw: float, pitch: float, roll: float) -> np.ndarray:
    y, p, r = math.radians(yaw), math.radians(pitch), math.radians(roll)
    Ry = np.array([[math.cos(y), 0, math.sin(y)], [0, 1, 0], [-math.sin(y), 0, math.cos(y)]])
    Rx = np.array([[1, 0, 0], [0, math.cos(p), -math.sin(p)], [0, math.sin(p), math.cos(p)]])
    Rz = np.array([[math.cos(r), -math.sin(r), 0], [math.sin(r), math.cos(r), 0], [0, 0, 1]])
    return Rz @ Rx @ Ry


def render_view(verts, faces, normals, h, v, d, W, H, pad, color=(0.62, 0.66, 0.72)):
    if h < 0:
        R = rotation(35, 25, 10)
        P = verts @ R.T
        N = normals @ R.T
        h, v, d = 0, 1, 2
    else:
        P, N = verts, normals

    sx, sy, sd = P[:, h], P[:, v], P[:, d]
    minx, maxx = float(sx.min()), float(sx.max())
    miny, maxy = float(sy.min()), float(sy.max())
    span = max(maxx - minx, maxy - miny, 1e-9)
    scale = (min(W, H) - 2 * pad) / span
    cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
    px = (sx - cx) * scale + W / 2
    py = H / 2 - (sy - cy) * scale

    zbuf = np.full((H, W), -1e30, dtype=np.float64)
    img = np.zeros((H, W, 3), dtype=np.float64)
    L = np.array([0.30, 0.52, 0.80])
    L /= np.linalg.norm(L)
    shade = 0.22 + 0.78 * np.abs(N[:, h] * L[0] + N[:, v] * L[1] + N[:, d] * L[2])
    base = np.asarray(color)

    a, b, c = faces[:, 0], faces[:, 1], faces[:, 2]
    for t in range(len(faces)):
        i0, i1, i2 = int(a[t]), int(b[t]), int(c[t])
        x0, y0 = px[i0], py[i0]
        x1, y1 = px[i1], py[i1]
        x2, y2 = px[i2], py[i2]
        xmin = max(int(math.floor(min(x0, x1, x2))), 0)
        xmax = min(int(math.ceil(max(x0, x1, x2))), W - 1)
        ymin = max(int(math.floor(min(y0, y1, y2))), 0)
        ymax = min(int(math.ceil(max(y0, y1, y2))), H - 1)
        if xmin > xmax or ymin > ymax:
            continue
        denom = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)
        if abs(denom) < 1e-9:
            continue
        xs = np.arange(xmin, xmax + 1)
        ys = np.arange(ymin, ymax + 1)
        XX, YY = np.meshgrid(xs, ys)
        l0 = ((y1 - y2) * (XX - x2) + (x2 - x1) * (YY - y2)) / denom
        l1 = ((y2 - y0) * (XX - x2) + (x0 - x2) * (YY - y2)) / denom
        l2 = 1.0 - l0 - l1
        mask = (l0 >= -1e-6) & (l1 >= -1e-6) & (l2 >= -1e-6)
        if not mask.any():
            continue
        z = l0 * sd[i0] + l1 * sd[i1] + l2 * sd[i2]
        subz = zbuf[ymin:ymax + 1, xmin:xmax + 1]
        better = mask & (z > subz)
        if not better.any():
            continue
        subz[better] = z[better]
        subi = img[ymin:ymax + 1, xmin:xmax + 1]
        subi[better] = base * shade[t]

    return Image.fromarray(np.clip(img * 255, 0, 255).astype(np.uint8))


def render_grid(verts, faces, out_path, W=520, H=420, pad=22):
    n = face_normals(verts, faces)
    views = [("XY  long x thick", 0, 1, 2), ("XZ  long x height", 0, 2, 1),
             ("YZ  thick x height", 1, 2, 0), ("ISO", -1, -1, -1)]
    grid = Image.new("RGB", (2 * W, 2 * H), (18, 20, 24))
    draw = ImageDraw.Draw(grid)
    for i, (label, h, v, d) in enumerate(views):
        im = render_view(verts, faces, n, h, v, d, W, H, pad)
        ox, oy = (i % 2) * W, (i // 2) * H
        grid.paste(im, (ox, oy))
        draw.text((ox + 8, oy + 6), label, fill=(200, 205, 210))
    grid.save(out_path)
    return grid


# ---------------------------------------------------------------- report
def analyze(path: str, out_dir: str) -> dict:
    verts, faces = load_obj(path)
    nv, nf = len(verts), len(faces)
    dims = (verts.max(axis=0) - verts.min(axis=0)).tolist()
    comps = component_sizes(nv, faces)
    used = np.unique(faces)
    total_used = len(used)
    el = edge_lengths(verts, faces)
    fa = face_area(verts, faces)

    med = float(np.median(el)) if len(el) else 0.0
    p99 = float(np.percentile(el, 99)) if len(el) else 0.0
    small = sum(1 for s in comps if s < 10)
    largest_share = comps[0] / total_used if total_used else 0.0

    rep = {
        "file": os.path.basename(path),
        "vertices": nv,
        "faces": nf,
        "used_vertices": total_used,
        "dims": [round(x, 5) for x in dims],
        "components": len(comps),
        "component_sizes_top": comps[:12],
        "components_lt_10v": small,
        "largest_component_share": round(largest_share, 4),
        "edge_median": round(med, 6),
        "edge_p99": round(p99, 6),
        "edge_p99_over_median": round(p99 / med, 3) if med else None,
        "degenerate_faces": int((fa < 1e-12).sum()),
        "zero_area_ratio": round(float((fa < 1e-12).mean()), 5) if nf else None,
        "verdict": (
            "CONNECTED" if (len(comps) <= 6 and largest_share > 0.9)
            else "FRAGMENTED"
        ),
    }
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(path))[0]
    png = os.path.join(out_dir, f"{stem}_topo.png")
    render_grid(verts, faces, png)
    rep["png"] = png
    json.dump(rep, open(os.path.join(out_dir, f"{stem}_topo.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return rep


def main() -> int:
    paths = sys.argv[1:] or ["out/web_gun/AK117BFH_UI_lod0.obj"]
    out_dir = os.environ.get("TOPO_OUT", "out/render")
    for p in paths:
        if not os.path.exists(p):
            print(f"!! missing {p}")
            continue
        analyze(p, out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
