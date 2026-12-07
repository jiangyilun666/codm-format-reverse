#!/usr/bin/env python
"""环境与工具能力探针 — 阶段 0/1 的实测依据。

用法:
    python tools/probe_assets.py            # 只探工具能力
    python tools/probe_assets.py <bundle>   # 额外打开一个 UnityFS bundle 并列出对象

只读：不修改任何输入文件。
"""
from __future__ import annotations

import json
import sys
import traceback


def hdr(title: str) -> None:
    print(f"\n{'=' * 70}\n{title}\n{'=' * 70}")


def probe_unitypy() -> dict:
    hdr("UnityPy")
    out: dict = {}
    try:
        import UnityPy

        out["version"] = getattr(UnityPy, "__version__", "?")
        print("version:", out["version"])
        # 关键：SerializedFile 版本支持范围
        from UnityPy.files import SerializedFile

        out["SerializedFile"] = str(SerializedFile)
        from UnityPy.helpers.TypeTreeHelper import TTH

        out["TypeTreeHelper"] = str(TTH)
        print("TypeTreeHelper import ok:", TTH)
        from UnityPy.export import MeshExporter

        out["MeshExporter"] = str(MeshExporter)
        print("MeshExporter:", MeshExporter)
        out["MeshExporter_methods"] = [
            m for m in dir(MeshExporter) if not m.startswith("_")
        ]
        print("MeshExporter methods:", out["MeshExporter_methods"])
    except Exception:
        out["error"] = traceback.format_exc(limit=3)
        print(out["error"])
    return out


def probe_unity_rs() -> dict:
    hdr("unity-rs")
    out: dict = {}
    try:
        import unity_rs

        out["version"] = getattr(unity_rs, "__version__", "?")
        print("version:", out["version"])
        out["top_level"] = [n for n in dir(unity_rs) if not n.startswith("_")]
        print("top-level:", out["top_level"])
        for cls_name in ("UnityRs", "Studio", "Asset"):
            obj = getattr(unity_rs, cls_name, None)
            if obj is not None:
                out[f"{cls_name}_methods"] = [
                    m for m in dir(obj) if not m.startswith("_")
                ]
                print(f"{cls_name}:", out[f"{cls_name}_methods"][:40])
    except Exception:
        out["error"] = traceback.format_exc(limit=3)
        print(out["error"])
    return out


def probe_bundle(path: str) -> dict:
    hdr(f"Bundle: {path}")
    out: dict = {}
    import UnityPy

    env = UnityPy.load(path)
    files = []
    f = env.file
    files.append(repr(f))
    print("file:", repr(f))
    for attr in ("version", "unity_version", "big_id_enabled", "endian"):
        v = getattr(f, attr, None)
        if v is not None:
            out[attr] = str(v)
            print(f"  {attr} = {v}")

    # 走到 SerializedFile 层
    type_counts: dict = {}
    samples = []
    if hasattr(f, "objects"):
        for obj in f.objects.values() if isinstance(f.objects, dict) else f.objects:
            tname = getattr(getattr(obj, "type", None), "name", None) or str(
                getattr(obj, "type", "?")
            )
            type_counts[tname] = type_counts.get(tname, 0) + 1
            if len(samples) < 12:
                try:
                    samples.append(
                        {"type": tname, "pathid": getattr(obj, "path_id", None),
                         "name": getattr(obj, "peek_name", lambda: None)()}
                    )
                except Exception:
                    samples.append({"type": tname, "err": True})
    out["type_counts"] = type_counts
    out["samples"] = samples
    print("object type counts:", json.dumps(type_counts, ensure_ascii=False))
    for s in samples:
        print("  sample:", s)
    return out


def main() -> int:
    result = {"unitypy": probe_unitypy(), "unity_rs": probe_unity_rs()}
    if len(sys.argv) > 1:
        try:
            result["bundle"] = probe_bundle(sys.argv[1])
        except Exception:
            traceback.print_exc()
            result["bundle"] = {"error": traceback.format_exc(limit=4)}
    hdr("JSON 摘要")
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str)[:4000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
