#!/usr/bin/env python
"""rev18_extractor — UnityFS → SerializedFile(rev17/rev18) → Mesh/Texture → GLB。

支持两种输入：

1. **裸 UnityFS bundle**（文件以 ``UnityFS`` 开头，CODM 的 .pak 很多是这种壳）。
2. **真实五层 .pak**（zstd 分帧 → QTSF → .cpak → UnityFS）：自动跑
   pak_frame_scanner / qtsf / cpak 三步拿到 bundle 字节。

输出：``<out>/<name>.glb`` + ``<out>/textures/*.png`` + ``<out>/report.json``。

设计原则：**不伪造成功**。任一环节失败都写进报告并给出可诊断原因；
网格引擎因 Unity 版本不适用时，明确说清是哪一版、为什么、需要什么。

用法::

    python tools/rev18_extractor.py bundle.pak --list
    python tools/rev18_extractor.py bundle.pak -o out/skin
    python tools/rev18_extractor.py real_multilayer.pak -o out/skin --filter weapons,skin
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "lib"))
sys.path.insert(0, os.path.join(_HERE, ".."))

import glb_writer  # noqa: E402  位于 lib/glb_writer.py
from codm import cpak, extract, pipeline, qtsf as q, unityfs  # noqa: E402
from codm.pak_reader import PakFile  # noqa: E402

DEFAULT_KEYWORDS = ("weapons", "weapon", "skin", "gun")


def collect_bundles(args, workdir: str) -> tuple[list[tuple[str, str]], list[str]]:
    """返回 ([(bundle_path, 来源说明)], 日志)。"""
    path = args.input
    logs: list[str] = []
    if not os.path.isfile(path):
        raise SystemExit(f"错误: 文件不存在: {path}")

    with open(path, "rb") as fh:
        head = fh.read(8)
    if head == unityfs.UNITYFS_MAGIC:
        logs.append("输入是裸 UnityFS bundle，直接处理")
        return [(path, "direct")], logs

    # 真实五层 .pak
    logs.append("输入不是裸 UnityFS，尝试按五层 .pak 解析")
    bundles: list[tuple[str, str]] = []
    with PakFile(path) as pak:
        pak.build_index()
        logs.append(f"帧索引: {len(pak.frames):,} 帧, 解压总长 {pak.decompressed_size:,} B")
        try:
            idx, qoff = pipeline.parse_qtsf_from_pak(pak, args.search_mb)
        except q.QtsfLowConfidence as e:
            idx = e.index
            logs.append(f"! QTSF 置信度仅 {idx.confidence:.3f}（继续用最佳候选）")
        except q.QtsfNotFound as e:
            raise SystemExit(f"错误: {e}")
        logs.append(f"QTSF: {len(idx.records)} 条记录, 布局 {idx.layout}, "
                    f"置信度 {idx.confidence:.3f}")

        recs = idx.filter_keywords(tuple(args.filter.split(","))) if args.filter else idx.records
        logs.append(f"关键词过滤后 {len(recs)} 条记录")

        span = pak.decompressed_size if not args.max_mb else min(
            pak.decompressed_size, args.max_mb << 20)
        stream = pak.read_decompressed(0, span)
        rep = cpak.analyze(recs, stream)
        logs.append(f".cpak 分析: UnityFS 命中 {rep.unityfs_found}, "
                    f"需要人工介入={rep.need_human}")
        if rep.need_human or not rep.best:
            for n in rep.notes:
                logs.append(f"  · {n}")
            logs.append("无法可靠重建 .cpak 顺序，未提取任何 bundle")
            return [], logs
        mapping = rep.best.mapping
        written = cpak.apply_mapping(recs, mapping, stream)
        os.makedirs(workdir, exist_ok=True)
        for e in written:
            if not e["ok"]:
                continue
            blob = stream[e["physical_offset"]: e["physical_offset"] + e["declared_size"]]
            safe = e["name"].replace("/", "_").replace("\\", "_")
            if not safe.endswith(".pak"):
                safe += ".pak"
            dst = os.path.join(workdir, safe)
            with open(dst, "wb") as fh:
                fh.write(blob)
            bundles.append((dst, f"cpak:{e['name']}"))
        logs.append(f"从 .cpak 切出 {len(bundles)} 个 bundle")
    return bundles, logs


def main() -> int:
    ap = argparse.ArgumentParser(description="UnityFS -> Mesh/Texture -> GLB")
    ap.add_argument("input", help="UnityFS bundle 或五层 .pak")
    ap.add_argument("-o", "--out", default="out/extract", help="输出目录")
    ap.add_argument("--list", action="store_true", help="只列对象，不导出")
    ap.add_argument("--filter", default=",".join(DEFAULT_KEYWORDS), help="五层 pak 的关键词过滤")
    ap.add_argument("--max-mb", type=int, default=0, help="五层 pak 只分析前 N MiB")
    ap.add_argument("--search-mb", type=int, default=64, help="QTSF 搜索范围 (MiB)")
    ap.add_argument("--max-bundles", type=int, default=8, help="最多处理多少个 bundle")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    workdir = os.path.join(args.out, "_bundles")
    bundles, logs = collect_bundles(args, workdir)
    for line in logs:
        print(line)

    report = {
        "input": args.input,
        "log": logs,
        "bundles": [],
        "meshes": [],
        "textures": [],
        "glb": [],
        "errors": [],
    }

    if not bundles:
        print("\n没有可处理的 bundle。")
        with open(os.path.join(args.out, "report.json"), "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        return 5

    texdir = os.path.join(args.out, "textures")
    os.makedirs(texdir, exist_ok=True)

    for bpath, origin in bundles[: args.max_bundles]:
        print(f"\n=== bundle: {os.path.basename(bpath)} ({origin}) ===")
        try:
            info = extract.inspect_bundle(bpath)
        except Exception as e:  # noqa: BLE001
            msg = f"{os.path.basename(bpath)}: 检查失败 {type(e).__name__}: {e}"
            print(f"  ! {msg}")
            report["errors"].append(msg)
            continue

        entry = info.as_dict()
        entry["origin"] = origin
        report["bundles"].append(entry)
        print(f"  Unity {info.unity_version} / bundle v{info.bundle_version} / "
              f"SerializedFile v{info.serialized_version} / typetree={info.enable_type_tree}")
        print(f"  对象: {info.counts()}")
        eng, why = info.mesh_engine()
        print(f"  网格引擎: {eng or '无'} — {why}")

        if args.list:
            for o in info.objects:
                print(f"    [{o.class_name:<16}] path_id={o.path_id:<6} {o.name!r} "
                      f"{o.byte_size}B {o.container or ''}")
            continue

        # ---- 贴图 ----
        bundle_textures: list[str] = []
        for t in info.textures():
            try:
                res = extract.read_texture(bpath, t.file_index, t.path_id)
            except Exception as e:  # noqa: BLE001
                msg = f"{t.name}: 贴图读取失败 {type(e).__name__}: {e}"
                print(f"    ! {msg}")
                report["errors"].append(msg)
                continue
            fn = f"{t.name or t.path_id}_{t.path_id}.png".replace("/", "_")
            with open(os.path.join(texdir, fn), "wb") as fh:
                fh.write(res.png)
            report["textures"].append(
                {"name": res.name, "path_id": t.path_id, "width": res.width,
                 "height": res.height, "png": os.path.join("textures", fn),
                 "engine": res.engine, "bundle": os.path.basename(bpath)}
            )
            bundle_textures.append(fn)
            print(f"    [纹理] {res.name} {res.width}x{res.height} -> {fn}")

        # ---- 网格 -> GLB ----
        mesh_entries = []
        for m in info.meshes():
            try:
                mr = extract.read_mesh_any(bpath, m.file_index, m.path_id)
            except Exception as e:  # noqa: BLE001
                msg = f"{m.name}: 网格提取失败 {e}"
                print(f"    ! {msg}")
                report["errors"].append(msg)
                continue
            mesh_entries.append(mr)
            report["meshes"].append(
                {"name": mr.name, "path_id": mr.path_id, "vertices": mr.vertex_count,
                 "triangles": mr.triangle_count, "engine": mr.engine}
            )
            print(f"    [网格] {mr.name} {mr.vertex_count} 顶点 / "
                  f"{mr.triangle_count} 三角面 ({mr.engine})")

        if not mesh_entries:
            continue

        # 只绑定本 bundle 自己的贴图
        png = None
        if bundle_textures:
            p = os.path.join(texdir, bundle_textures[0])
            if os.path.isfile(p):
                with open(p, "rb") as fh:
                    png = fh.read()

        meshes = []
        for mr in mesh_entries:
            meshes.append({
                "name": mr.name,
                "positions": mr.positions,
                "normals": mr.normals,
                "uvs": mr.uvs,
                "indices": mr.indices,
                "material": {
                    "baseColorTexture": png,
                    "baseColorFactor": [0.85, 0.85, 0.9, 1.0],
                    "metallicFactor": 0.1,
                    "roughnessFactor": 0.7,
                    "doubleSided": True,
                },
            })
        try:
            glb = glb_writer.build_glb(meshes, name=os.path.splitext(os.path.basename(bpath))[0])
        except Exception as e:  # noqa: BLE001
            msg = f"GLB 构建失败 {type(e).__name__}: {e}"
            print(f"    ! {msg}")
            report["errors"].append(msg)
            continue
        glb_name = os.path.splitext(os.path.basename(bpath))[0] + ".glb"
        glb_path = os.path.join(args.out, glb_name)
        with open(glb_path, "wb") as fh:
            fh.write(glb)
        report["glb"].append({"file": glb_name, "bytes": len(glb),
                              "meshes": len(meshes)})
        print(f"    [GLB] {glb_name} ({len(glb):,} B)")

    with open(os.path.join(args.out, "report.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print(f"\n报告: {os.path.join(args.out, 'report.json')}")

    ok = bool(report["glb"])
    if not ok:
        print("\n>>> 未产出任何 GLB。上面每条失败原因都写进了 report.json。")
    return 0 if ok else 6


if __name__ == "__main__":
    sys.exit(main())
