#!/usr/bin/env python
"""CODM 皮肤查看器 — 主入口。

一条命令串起全部阶段::

    输入路径 (.pak 或目录)
        │
        ├─ 阶段1a  pak_frame_scanner : zstd 帧索引（不解压）
        ├─ 阶段1b  qtsf_parser       : QTSF 索引 off/size/name（布局推断）
        ├─ 阶段1c  cpak_order_analyzer: .cpak 重排分析（size 指纹配对）
        ├─ 阶段1d  rev18_extractor   : UnityFS -> SerializedFile rev17/18 -> Mesh/Texture -> GLB
        └─ 阶段2   glb_to_html       : GLB Base64 内嵌 -> 单文件 HTML（three.js from CDN）

用法::

    # 处理单个 .pak
    python main.py "D:/codm/AssetBundle_base_5.pak" -o out/run1

    # 处理整个目录（找所有 .pak）
    python main.py "D:/codm/" -o out/run1

    # 只跑自检：用合成网格验证 GLB -> HTML 全链路（不需要真实样本）
    python main.py --selftest

    # 只要清单，不导出
    python main.py sample.pak --inspect
"""
from __future__ import annotations

import argparse
import json
import os
import struct
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "lib"))
sys.path.insert(0, os.path.join(_HERE, "tools"))

import glb_writer  # noqa: E402
from codm import cpak, extract, pipeline, qtsf as q, unityfs  # noqa: E402
from codm.pak_reader import PakFile  # noqa: E402

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


# ------------------------------------------------------------------ 工具
def find_paks(path: str) -> list[str]:
    if os.path.isfile(path):
        return [path]
    out: list[str] = []
    for root, _dirs, files in os.walk(path):
        for fn in sorted(files):
            if fn.lower().endswith((".pak", ".bundle", ".unity3d")):
                out.append(os.path.join(root, fn))
    return out


def classify(path: str) -> str:
    """判断容器类型：'unityfs' | 'zstd_pak' | 'unknown'。"""
    with open(path, "rb") as fh:
        head = fh.read(1 << 16)
    if head[:8] == unityfs.UNITYFS_MAGIC:
        return "unityfs"
    if head.find(ZSTD_MAGIC) >= 0:
        return "zstd_pak"
    # 头部可能很长，再探一次更大的范围
    try:
        with PakFile(path) as pak:
            if pak._find_magic() is not None:
                return "zstd_pak"
    except Exception:  # noqa: BLE001
        pass
    return "unknown"


# ------------------------------------------------------------------ 阶段1：容器
def stage1_container(path: str, outdir: str, *, filter_kw: tuple[str, ...],
                     max_mb: int, search_mb: int, log: list[str]) -> list[str]:
    """把输入变成一组 UnityFS bundle 文件路径。"""
    kind = classify(path)
    log.append(f"[{os.path.basename(path)}] 容器类型: {kind}")

    if kind == "unityfs":
        log.append("  裸 UnityFS bundle，跳过解包层")
        return [path]
    if kind != "zstd_pak":
        log.append("  ! 既不是 UnityFS 也不是 zstd 分帧 .pak，跳过")
        return []

    bundle_dir = os.path.join(outdir, "_bundles")
    os.makedirs(bundle_dir, exist_ok=True)
    with PakFile(path) as pak:
        probe = pak.probe_header()
        log.append(f"  大小 {pak.size:,} B, 首个帧魔数 @ {probe.first_magic_offset}, "
                   f"数据区起始一致={probe.data_start_matches}")
        stats = pak.build_index()
        log.append(f"  帧数 {stats['frame_count']:,}, 解压总长 "
                   f"{stats['decompressed_total']:,} B, 严丝合缝={stats['tiling_exact']}")
        if not stats["tiling_exact"]:
            log.append(f"  ! 帧链不完整，尾部残留 {stats['trailing_bytes']} B")

        try:
            idx, qoff = pipeline.parse_qtsf_from_pak(pak, search_mb)
        except q.QtsfLowConfidence as e:
            idx = e.index
            log.append(f"  ! QTSF 置信度仅 {idx.confidence:.3f}，继续用最佳候选")
        except q.QtsfNotFound as e:
            log.append(f"  ! 找不到 QTSF: {e}")
            return []
        log.append(f"  QTSF: {len(idx.records):,} 条, 布局 {idx.layout}, "
                   f"置信度 {idx.confidence:.3f}, 扩展名 {idx.by_extension()}")

        recs = idx.filter_keywords(filter_kw) if filter_kw else idx.records
        log.append(f"  关键词 {filter_kw} 命中 {len(recs)} 条")
        if not recs:
            log.append("  ! 没有命中记录，改用全部记录")
            recs = idx.records

        span = pak.decompressed_size if not max_mb else min(pak.decompressed_size, max_mb << 20)
        stream = pak.read_decompressed(0, span)
        rep = cpak.analyze(recs, stream)
        log.append(f"  .cpak: UnityFS 命中 {rep.unityfs_found}, "
                   f"需人工介入={rep.need_human}")
        if rep.rule:
            log.append(f"  推断重排规则: {rep.rule.name} — {rep.rule.description} "
                       f"(conf={rep.rule.confidence:.3f})")
        if rep.need_human or not rep.best:
            for n in rep.notes:
                log.append(f"  ! {n}")
            return []

        written = cpak.apply_mapping(recs, rep.best.mapping, stream)
        paths: list[str] = []
        for e in written:
            if not e["ok"]:
                log.append(f"  ! 切片失败 {e['name']}: {e.get('error')}")
                continue
            blob = stream[e["physical_offset"]: e["physical_offset"] + e["declared_size"]]
            safe = e["name"].replace("/", "_").replace("\\", "_")
            if not safe.endswith(".pak"):
                safe += ".pak"
            dst = os.path.join(bundle_dir, safe)
            with open(dst, "wb") as fh:
                fh.write(blob)
            paths.append(dst)
        log.append(f"  切出 {len(paths)} 个 bundle")
        return paths


# ------------------------------------------------------------------ 阶段1d + 2
def stage2_assets(bundle_paths: list[str], outdir: str, *, log: list[str],
                  max_bundles: int = 8) -> dict:
    """bundle -> GLB + PNG。"""
    texdir = os.path.join(outdir, "textures")
    os.makedirs(texdir, exist_ok=True)
    result = {"glb": [], "meshes": [], "textures": [], "errors": [], "bundles": []}

    for bpath in bundle_paths[:max_bundles]:
        name = os.path.basename(bpath)
        log.append(f"[{name}] 检查 bundle")
        try:
            info = extract.inspect_bundle(bpath)
        except Exception as e:  # noqa: BLE001
            msg = f"{name}: 检查失败 {type(e).__name__}: {e}"
            log.append(f"  ! {msg}")
            result["errors"].append(msg)
            continue

        eng, why = info.mesh_engine()
        result["bundles"].append({**info.as_dict(), "mesh_engine": eng,
                                  "mesh_engine_reason": why})
        log.append(f"  Unity {info.unity_revision or info.unity_version}, "
                   f"bundle v{info.bundle_version}, SerializedFile v{info.serialized_version}, "
                   f"typetree={info.enable_type_tree}")
        log.append(f"  对象 {info.counts()}")
        log.append(f"  网格引擎: {eng or '无'} — {why}")

        # 贴图：只绑定**本 bundle 自己**的贴图，避免串到上一个 bundle 的贴图上
        bundle_textures: list[str] = []
        for t in info.textures():
            try:
                res = extract.read_texture(bpath, t.file_index, t.path_id)
            except Exception as e:  # noqa: BLE001
                msg = f"{name}/{t.name}: 贴图失败 {e}"
                log.append(f"  ! {msg}")
                result["errors"].append(msg)
                continue
            fn = f"{name}.{t.name or t.path_id}.png".replace("/", "_")
            with open(os.path.join(texdir, fn), "wb") as fh:
                fh.write(res.png)
            result["textures"].append({
                "name": res.name, "width": res.width, "height": res.height,
                "png": os.path.join("textures", fn), "engine": res.engine,
                "bundle": name,
            })
            bundle_textures.append(fn)
            log.append(f"  [纹理] {res.name} {res.width}x{res.height}")

        meshes = []
        for m in info.meshes():
            try:
                mr = extract.read_mesh_any(bpath, m.file_index, m.path_id)
            except Exception as e:  # noqa: BLE001
                msg = f"{name}/{m.name}: 网格失败 {e}"
                log.append(f"  ! {msg}")
                result["errors"].append(msg)
                continue
            meshes.append(mr)
            result["meshes"].append({
                "name": mr.name, "vertices": mr.vertex_count,
                "triangles": mr.triangle_count, "engine": mr.engine,
            })
            log.append(f"  [网格] {mr.name} {mr.vertex_count} 顶点 / "
                       f"{mr.triangle_count} 面 ({mr.engine})")

        if not meshes:
            continue

        png = None
        if bundle_textures:
            p = os.path.join(texdir, bundle_textures[0])
            if os.path.isfile(p):
                with open(p, "rb") as fh:
                    png = fh.read()
        payload = [{
            "name": mr.name, "positions": mr.positions, "normals": mr.normals,
            "uvs": mr.uvs, "indices": mr.indices,
            "material": {"baseColorTexture": png, "baseColorFactor": [.85, .85, .9, 1],
                         "metallicFactor": .1, "roughnessFactor": .7, "doubleSided": True},
        } for mr in meshes]
        glb = glb_writer.build_glb(payload, name=os.path.splitext(name)[0])
        glb_name = os.path.splitext(name)[0] + ".glb"
        with open(os.path.join(outdir, glb_name), "wb") as fh:
            fh.write(glb)
        result["glb"].append({"file": glb_name, "bytes": len(glb), "meshes": len(payload)})
        log.append(f"  [GLB] {glb_name} ({len(glb):,} B)")
    return result


def stage3_html(outdir: str, glb_entries: list[dict], title: str, log: list[str]) -> list[dict]:
    """GLB -> 单文件 HTML。"""
    if not glb_entries:
        return []
    from glb_to_html import build_html

    out: list[dict] = []
    for g in glb_entries:
        src = os.path.join(outdir, g["file"])
        with open(src, "rb") as fh:
            glb = fh.read()
        html = build_html(glb, title, subtitle=os.path.basename(g["file"]))
        name = os.path.splitext(g["file"])[0] + ".html"
        dst = os.path.join(outdir, name)
        with open(dst, "w", encoding="utf-8") as fh:
            fh.write(html)
        out.append({"file": name, "bytes": len(html.encode("utf-8"))})
        log.append(f"[HTML] {name} ({len(html.encode('utf-8')):,} B)")
    return out


# ------------------------------------------------------------------ 自检
def selftest(outdir: str) -> int:
    """用合成网格验证 GLB -> 单文件 HTML 全链路（不依赖真实样本）。"""
    os.makedirs(outdir, exist_ok=True)
    log: list[str] = []

    # 造一个可辨识的网格：一个带 UV 的立方体 + 一个斜面
    cube_v = [
        -1, -1, -1, 1, -1, -1, 1, 1, -1, -1, 1, -1,
        -1, -1, 1, 1, -1, 1, 1, 1, 1, -1, 1, 1,
    ]
    cube_f = [
        0, 1, 2, 0, 2, 3, 4, 6, 5, 4, 7, 6, 0, 4, 5, 0, 5, 1,
        1, 5, 6, 1, 6, 2, 2, 6, 7, 2, 7, 3, 3, 7, 4, 3, 4, 0,
    ]
    uvs = []
    for _ in range(8):
        uvs.extend([0.0, 0.0])
    meshes = [{"name": "selftest_cube", "positions": cube_v, "indices": cube_f,
               "uvs": uvs, "material": {"baseColorFactor": [0.9, 0.6, 0.2, 1.0],
                                        "doubleSided": True}}]
    glb = glb_writer.build_glb(meshes, name="selftest")
    glb_path = os.path.join(outdir, "_selftest.glb")
    with open(glb_path, "wb") as fh:
        fh.write(glb)
    log.append(f"GLB: {glb_path} ({len(glb):,} B)")

    from glb_to_html import build_html

    html = build_html(glb, "CODM 皮肤查看器 · 自检", subtitle="synthetic cube")
    html_path = os.path.join(outdir, "_selftest.html")
    with open(html_path, "w", encoding="utf-8") as fh:
        fh.write(html)
    log.append(f"HTML: {html_path} ({len(html.encode('utf-8')):,} B)")

    # 校验
    problems = []
    with open(glb_path, "rb") as fh:
        blob = fh.read()
    if blob[:4] != b"glTF":
        problems.append("GLB 魔数不是 glTF")
    total = struct.unpack("<I", blob[8:12])[0]
    if total != len(blob):
        problems.append(f"GLB 长度字段 {total} != 实际 {len(blob)}")
    with open(html_path, encoding="utf-8") as fh:
        text = fh.read()
    if "GLTFLoader" not in text:
        problems.append("HTML 里没有 GLTFLoader")
    if "OrbitControls" not in text:
        problems.append("HTML 里没有 OrbitControls")
    if "base64" not in text.lower() and "atob" not in text.lower():
        problems.append("HTML 里没有 Base64 解码逻辑")
    for p in problems:
        log.append(f"! {p}")

    for line in log:
        print(line)
    print("\n自检: " + ("通过" if not problems else f"失败 {problems}"))
    return 0 if not problems else 7


# ------------------------------------------------------------------ main
def main() -> int:
    ap = argparse.ArgumentParser(
        description="CODM 皮肤查看器：.pak -> 解包 -> Mesh/Texture -> GLB -> 单文件 HTML")
    ap.add_argument("input", nargs="?", help=".pak 文件或目录")
    ap.add_argument("-o", "--out", default="out/run", help="输出目录")
    ap.add_argument("--filter", default="weapons,weapon,skin,gun", help="QTSF 名字关键词")
    ap.add_argument("--max-mb", type=int, default=0, help="五层 pak 只分析前 N MiB")
    ap.add_argument("--search-mb", type=int, default=64, help="QTSF 搜索范围 (MiB)")
    ap.add_argument("--max-bundles", type=int, default=8, help="最多处理多少 bundle")
    ap.add_argument("--inspect", action="store_true", help="只输出清单，不导出")
    ap.add_argument("--selftest", action="store_true", help="跑合成网格全链路自检")
    ap.add_argument("--title", default="CODM 皮肤查看器", help="HTML 标题")
    args = ap.parse_args()

    outdir = os.path.abspath(args.out)
    os.makedirs(outdir, exist_ok=True)

    if args.selftest:
        return selftest(outdir)
    if not args.input:
        ap.print_help()
        return 2

    t0 = time.time()
    log: list[str] = []
    filter_kw = tuple(k.strip().lower() for k in args.filter.split(",") if k.strip())

    paks = find_paks(args.input)
    log.append(f"输入: {args.input} -> 找到 {len(paks)} 个 .pak")
    if not paks:
        print("没有找到 .pak 文件")
        return 3

    all_bundles: list[str] = []
    for p in paks:
        all_bundles.extend(stage1_container(
            p, outdir, filter_kw=filter_kw, max_mb=args.max_mb,
            search_mb=args.search_mb, log=log))

    if args.inspect:
        for b in all_bundles:
            try:
                info = extract.inspect_bundle(b)
                log.append(f"\n[{os.path.basename(b)}] Unity "
                           f"{info.unity_revision or info.unity_version} "
                           f"SFv{info.serialized_version} {info.counts()}")
                eng, why = info.mesh_engine()
                log.append(f"  网格引擎 {eng or '无'} — {why}")
            except Exception as e:  # noqa: BLE001
                log.append(f"[{os.path.basename(b)}] 检查失败: {e}")
        for line in log:
            print(line)
        return 0

    assets = stage2_assets(all_bundles, outdir, log=log, max_bundles=args.max_bundles)
    htmls = stage3_html(outdir, assets["glb"], args.title, log)

    manifest = {
        "input": args.input,
        "output_dir": outdir,
        "elapsed_s": round(time.time() - t0, 2),
        "paks": paks,
        "bundles": all_bundles,
        "assets": assets,
        "html": htmls,
        "log": log,
        "ok": bool(htmls),
        "need_human": (not htmls) and bool(assets["errors"]),
    }
    with open(os.path.join(outdir, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)

    for line in log:
        print(line)
    print(f"\n耗时 {manifest['elapsed_s']}s")
    print(f"清单: {os.path.join(outdir, 'manifest.json')}")
    if htmls:
        print(f"完成：生成 {len(htmls)} 个单文件 HTML")
        for h in htmls:
            print(f"  {os.path.join(outdir, h['file'])}")
        return 0
    print("\n未产出 HTML。原因见上面的 ! 行与 manifest.json。")
    return 6


if __name__ == "__main__":
    sys.exit(main())
