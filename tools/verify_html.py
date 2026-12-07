#!/usr/bin/env python
"""verify_html — 校验单文件 HTML 查看器是否真的自包含、GLB 是否完整内嵌。

检查项：
    1. HTML 里能提取到 Base64 块，且解码后是合法 GLB（魔数 glTF / 长度自洽）
    2. 解码结果与对应 .glb 文件逐字节一致
    3. 页面含 GLTFLoader 与 OrbitControls
    4. 页面含 Base64 解码逻辑
    5. 页面不含任何本地相对文件引用（.js / .png / .glb / .bin）
    6. 页面含 three.js CDN 引用，且含离线兜底提示

用法::

    python tools/verify_html.py out/selftest/_selftest.html out/selftest/_selftest.glb
    python tools/verify_html.py out/run1/*.html          # 自动找同名 .glb
"""
from __future__ import annotations

import base64
import json
import os
import re
import struct
import sys

_B64_BLOB = re.compile(r"[A-Za-z0-9+/]{400,}={0,2}")
_LOCAL_REF = re.compile(r"""(?:src|href)\s*=\s*["'](?!https?:|data:|#|javascript:)([^"']+)["']""")
_CDN = re.compile(r"https://[^\"'\s>]*three[^\"'\s>]*")


def extract_glb(html: str) -> bytes | None:
    """从 HTML 中找出最大的 Base64 块并尝试解码成 GLB。"""
    best: bytes | None = None
    for m in _B64_BLOB.finditer(html):
        s = m.group(0)
        pad = "=" * (-len(s) % 4)
        try:
            raw = base64.b64decode(s + pad, validate=True)
        except Exception:  # noqa: BLE001
            continue
        if raw[:4] == b"glTF" and (best is None or len(raw) > len(best)):
            best = raw
    return best


def verify(html_path: str, glb_path: str | None = None) -> list[str]:
    problems: list[str] = []
    with open(html_path, encoding="utf-8") as fh:
        html = fh.read()

    glb = extract_glb(html)
    if glb is None:
        problems.append("HTML 中没有可解码的 Base64 GLB 块")
    else:
        total = struct.unpack("<I", glb[8:12])[0]
        if total != len(glb):
            problems.append(f"GLB 长度字段 {total} != 解码实际 {len(glb)}")
        try:
            jlen = struct.unpack("<I", glb[12:16])[0]
            doc = json.loads(glb[20 : 20 + jlen].decode("utf-8"))
            if doc.get("asset", {}).get("version") != "2.0":
                problems.append("GLB asset.version 不是 2.0")
            if not doc.get("meshes"):
                problems.append("GLB 里没有 mesh")
        except Exception as e:  # noqa: BLE001
            problems.append(f"GLB JSON chunk 解析失败: {e}")
        if glb_path and os.path.isfile(glb_path):
            with open(glb_path, "rb") as fh:
                if fh.read() != glb:
                    problems.append(f"内嵌 GLB 与 {os.path.basename(glb_path)} 不一致")

    for token in ("GLTFLoader", "OrbitControls"):
        if token not in html:
            problems.append(f"缺少 {token}")
    low = html.lower()
    if "atob" not in low and "base64" not in low:
        problems.append("缺少 Base64 解码逻辑")
    if "离线" not in html and "offline" not in low:
        problems.append("缺少 CDN 失败时的离线兜底提示")
    if not _CDN.search(html):
        problems.append("没有 three.js CDN 引用")

    for ref in _LOCAL_REF.findall(html):
        problems.append(f"引用了本地文件（会破坏自包含）: {ref}")
    return problems


def main() -> int:
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        print(__doc__)
        return 0
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    if not args:
        print(__doc__)
        return 2
    bad = 0
    for html_path in args:
        glb_path = os.path.splitext(html_path)[0] + ".glb"
        problems = verify(html_path, glb_path if os.path.isfile(glb_path) else None)
        size = os.path.getsize(html_path)
        if problems:
            bad += 1
            print(f"FAIL {html_path} ({size:,} B)")
            for p in problems:
                print(f"   ! {p}")
        else:
            print(f"OK   {html_path} ({size:,} B) — 自包含、GLB 完整、CDN+离线兜底齐备")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
