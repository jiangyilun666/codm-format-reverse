#!/usr/bin/env python
"""把解析出的 Mesh 渲染成 PNG 预览图，用于肉眼确认几何是否合理。

零 3D 依赖：自己算旋转矩阵 + 正交投影，用 Pillow 画线框/填充。

用法::
    python tools/render_mesh_preview.py out/cpak_raw/Plane005.data.bin -o out/preview
"""
from __future__ import annotations

import argparse
import math
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "lib"))
sys.path.insert(0, _HERE)

import numpy as np  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from cpak_mesh_to_obj import MeshParseError, parse_mesh  # noqa: E402


def project(pts: np.ndarray, yaw: float, pitch: float) -> np.ndarray:
    cy, sy = math.cos(yaw), math.sin(yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)
    ry = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]], dtype=np.float64)
    rx = np.array([[1, 0, 0], [0, cp, -sp], [0, sp, cp]], dtype=np.float64)
    return pts @ ry.T @ rx.T


def render(mesh: dict, out_png: str, size: int = 640, views: int = 4) -> dict:
    pos = np.array(mesh["positions"], dtype=np.float64)
    idx = np.array(mesh["indices"], dtype=np.int64).reshape(-1, 3)
    nrm = np.array(mesh["normals"], dtype=np.float64) if mesh["normals"] else None

    center = pos.mean(axis=0)
    p = pos - center
    scale = np.abs(p).max() or 1.0
    p = p / scale

    tiles = []
    for v in range(views):
        yaw = 2 * math.pi * v / views
        pitch = 0.35 if v % 2 == 0 else -0.35
        r = project(p, yaw, pitch)
        xy = r[:, :2]
        x, y = xy[:, 0], xy[:, 1]
        pad = 0.06
        span = max(x.max() - x.min(), y.max() - y.min(), 1e-9) * (1 + pad)
        cx, cy = (x.max() + x.min()) / 2, (y.max() + y.min()) / 2
        px = (x - cx) / span * (size * 0.92) + size / 2
        py = size / 2 - (y - cy) / span * (size * 0.92)

        img = Image.new("RGB", (size, size), (14, 16, 20))
        dr = ImageDraw.Draw(img)
        dr.ellipse([4, 4, size - 5, size - 5], outline=(45, 50, 60))

        # 用面法线做简单明暗
        tri_z = r[idx, 2]
        order = np.argsort(tri_z.mean(axis=1))
        for t in order:
            a, b, c = idx[t]
            if a >= len(px) or b >= len(px) or c >= len(px):
                continue
            # 面法线决定亮度
            v0, v1, v2 = p[a], p[b], p[c]
            n = np.cross(v1 - v0, v2 - v0)
            ln = np.linalg.norm(n)
            if ln < 1e-12:
                continue
            n = n / ln
            shade = 0.25 + 0.75 * abs(float(n @ np.array([0.4, 0.6, 0.7]) / np.linalg.norm([0.4, 0.6, 0.7])))
            col = (int(60 + 150 * shade), int(80 + 150 * shade), int(110 + 130 * shade))
            dr.polygon([(px[a], py[a]), (px[b], py[b]), (px[c], py[c])], fill=col)
        dr.text((10, 8), f"view {v+1}/{views}  yaw={math.degrees(yaw):.0f}deg", fill=(180, 190, 205))
        tiles.append(img)

    W = size * views
    canvas = Image.new("RGB", (W, size), (10, 12, 15))
    for i, t in enumerate(tiles):
        canvas.paste(t, (i * size, 0))
    os.makedirs(os.path.dirname(os.path.abspath(out_png)), exist_ok=True)
    canvas.save(out_png)

    # 几何合理性
    dims = pos.max(axis=0) - pos.min(axis=0)
    return {
        "png": out_png,
        "vertices": len(pos),
        "triangles": len(idx),
        "dims": [round(float(x), 4) for x in dims],
        "flat_axis": int(np.argmin(dims)),
        "normals_unit": None if nrm is None else round(float(np.abs(np.linalg.norm(nrm, axis=1) - 1).mean()), 5),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="渲染 Mesh 预览 PNG")
    ap.add_argument("src", help=".data.bin 文件或目录")
    ap.add_argument("-o", "--out", default="out/preview")
    ap.add_argument("--size", type=int, default=640)
    args = ap.parse_args()

    files = []
    if os.path.isdir(args.src):
        files = [os.path.join(args.src, f) for f in sorted(os.listdir(args.src))
                 if f.endswith(".data.bin")]
    else:
        files = [args.src]
    if not files:
        print("没有输入文件", file=sys.stderr)
        return 2

    ok = 0
    for fp in files:
        name = os.path.basename(fp).replace(".data.bin", "")
        with open(fp, "rb") as fh:
            d = fh.read()
        try:
            mesh = parse_mesh(d)
        except MeshParseError as e:
            print(f"✗ {name}: {e}")
            continue
        png = os.path.join(args.out, name + ".png")
        info = render(mesh, png, size=args.size)
        print(f"✓ {name}: {info['vertices']} 顶点 / {info['triangles']} 面  "
              f"尺寸={info['dims']}  最扁的轴={['x','y','z'][info['flat_axis']]}  "
              f"法线单位化误差={info['normals_unit']}")
        print(f"  -> {png}")
        ok += 1
    return 0 if ok else 3


if __name__ == "__main__":
    sys.exit(main())
