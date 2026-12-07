#!/usr/bin/env python
"""资产清单扫描 — 用 unity-rs 遍历 bundle/目录，统计 class_id 并定位 Mesh / Texture2D。

用法:
    python tools/asset_inventory.py <path...>        # 文件或目录
    python tools/asset_inventory.py <path> --json

只读。用于确认真实样本里到底有没有可导出的网格和贴图。
"""
from __future__ import annotations

import json
import os
import sys

# Unity ClassID → 名称
CLASS_NAMES = {
    1: "GameObject", 4: "Transform", 21: "Material", 28: "Texture2D",
    43: "Mesh", 48: "Shader", 49: "TextAsset", 114: "MonoBehaviour",
    128: "Font", 142: "AssetBundle", 213: "Sprite", 83: "AudioClip",
    74: "AnimationClip", 90: "Avatar", 95: "Animator", 137: "SkinnedMeshRenderer",
    23: "MeshRenderer", 33: "MeshFilter", 65: "BoxCollider", 111: "Animation",
    240: "SpriteAtlas", 91: "AnimatorController", 221: "AnimatorOverrideController",
}


def iter_inputs(paths: list[str]) -> list[str]:
    out: list[str] = []
    for p in paths:
        if os.path.isdir(p):
            for root, _dirs, files in os.walk(p):
                for fn in sorted(files):
                    if fn.lower().endswith((".pak", ".bundle", ".unity3d", ".assets")):
                        out.append(os.path.join(root, fn))
        else:
            out.append(p)
    return out


def scan(path: str) -> dict:
    import unity_rs

    rec = {
        "path": os.path.basename(path),
        "size": os.path.getsize(path),
        "ok": False,
        "unity_version": None,
        "objects": 0,
        "classes": {},
        "meshes": [],
        "textures": [],
        "materials": [],
        "error": None,
    }
    try:
        u = unity_rs.UnityRs(path)
        files = u.files()
        if files:
            rec["unity_version"] = files[0].unity_version
        counts: dict[int, int] = {}
        for o in u.objects():
            counts[o.class_id] = counts.get(o.class_id, 0) + 1
            entry = {
                "class_id": o.class_id,
                "path_id": o.path_id,
                "name": o.name,
                "bytes": o.byte_size,
                "container": o.container,
            }
            if o.class_id == 43:
                rec["meshes"].append(entry)
            elif o.class_id == 28:
                rec["textures"].append(entry)
            elif o.class_id == 21:
                rec["materials"].append(entry)
        rec["objects"] = sum(counts.values())
        rec["classes"] = {
            CLASS_NAMES.get(k, f"class_{k}"): v for k, v in sorted(counts.items())
        }
        rec["ok"] = True
    except Exception as e:  # noqa: BLE001
        rec["error"] = f"{type(e).__name__}: {e}"
    return rec


def main() -> int:
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        print(__doc__)
        return 0
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    as_json = "--json" in sys.argv
    if not args:
        print(__doc__)
        return 2
    records = [scan(p) for p in iter_inputs(args)]

    if as_json:
        print(json.dumps(records, ensure_ascii=False, indent=2))
        return 0

    tot_mesh = tot_tex = 0
    print(f"{'file':<44} {'unity':>9} {'obj':>4}  classes")
    print("-" * 110)
    for r in records:
        if not r["ok"]:
            print(f"{r['path']:<44} {'FAIL':>9} {'':>4}  {r['error']}")
            continue
        cls = ", ".join(f"{k}:{v}" for k, v in r["classes"].items())
        print(f"{r['path']:<44} {r['unity_version']:>9} {r['objects']:>4}  {cls}")
        tot_mesh += len(r["meshes"])
        tot_tex += len(r["textures"])

    print("-" * 110)
    print(f"合计: Mesh={tot_mesh}  Texture2D={tot_tex}")
    for r in records:
        for m in r["meshes"]:
            print(f"  [Mesh] {r['path']} pathid={m['path_id']} {m['name']!r} {m['bytes']}B {m['container']}")
        for t in r["textures"]:
            print(f"  [Tex ] {r['path']} pathid={t['path_id']} {t['name']!r} {t['bytes']}B {t['container']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
