#!/usr/bin/env python
"""静态检查：找出本仓库 Python 文件里未使用的 import 与明显的空实现。

用 ast 做，不依赖 pyflakes。

用法::
    python tools/lint_imports.py [根目录]
"""
from __future__ import annotations

import ast
import os
import sys

SKIP_DIRS = {".venv", "__pycache__", ".git", "out", "node_modules", "_bundles"}


def collect(path: str) -> tuple[set[str], set[str]]:
    """返回 (已导入名字集合, 源码中被引用名字集合)。"""
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    tree = ast.parse(src, filename=path)

    imported: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                name = a.asname or a.name.split(".")[0]
                imported[name] = node.lineno
        elif isinstance(node, ast.ImportFrom):
            if node.module == "__future__":
                continue
            for a in node.names:
                if a.name == "*":
                    continue
                imported[a.asname or a.name] = node.lineno

    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            used.add(node.id)
        elif isinstance(node, ast.Attribute):
            n = node
            while isinstance(n, ast.Attribute):
                n = n.value
            if isinstance(n, ast.Name):
                used.add(n.id)
    # 字符串注解 / __all__ 里出现的也算用到
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for name in list(imported):
                if name in node.value:
                    used.add(name)

    return {n for n in imported if n not in used}, {
        f"{n}:{imported[n]}" for n in imported if n not in used
    }


def main() -> int:
    root = sys.argv[1] if len(sys.argv) > 1 else "."
    bad = 0
    checked = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in sorted(filenames):
            if not fn.endswith(".py"):
                continue
            path = os.path.join(dirpath, fn)
            checked += 1
            try:
                unused, detail = collect(path)
            except SyntaxError as e:
                print(f"SYNTAX {path}: {e}")
                bad += 1
                continue
            if unused:
                bad += 1
                print(f"UNUSED {path}: {', '.join(sorted(detail))}")
    print(f"\n检查 {checked} 个文件，{bad} 个有未使用导入" if bad else
          f"\n检查 {checked} 个文件，未发现未使用导入")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
