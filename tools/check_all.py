#!/usr/bin/env python
"""一键全面自检 — 语法 / 静态 / 单元测试 / 工具回归 / 全链路 / 产物校验。

任何一项失败都返回非 0，用来做交付前的可重复验证（而不是靠记忆宣称"跑过了"）。

用法::

    .venv/Scripts/python.exe tools/check_all.py
    .venv/Scripts/python.exe tools/check_all.py --quiet
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
if not os.path.isfile(PY):
    PY = sys.executable

REAL_DIR = (
    r"C:\Users\32824\Desktop\CODMLauncher\launcher_Data_5"
    r"\StreamingAssets\AssetBundle"
)

failures: list[str] = []
steps: list[tuple[str, bool, str]] = []


def run(name: str, args: list[str], *, expect: int = 0, must_contain: list[str] | None = None) -> str:
    proc = subprocess.run(
        [PY] + args, cwd=ROOT, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=600,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    ok = proc.returncode == expect
    detail = f"exit={proc.returncode}"
    if ok and must_contain:
        missing = [m for m in must_contain if m not in out]
        if missing:
            ok = False
            detail += f" 缺少输出: {missing}"
    if proc.returncode != expect:
        tail = "\n".join(out.strip().splitlines()[-12:])
        detail += f"\n{tail}"
    steps.append((name, ok, detail))
    if not ok:
        failures.append(name)
    return out


def main() -> int:
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        print(__doc__)
        return 0
    quiet = "--quiet" in sys.argv
    tmp = tempfile.mkdtemp(prefix="codm_check_")
    try:
        # 1. 语法
        run("语法编译 compileall", ["-m", "compileall", "-q", ROOT])

        # 1b. 所有 CLI 的 --help 必须成功退出（防止参数解析回归）
        tools = sorted(f for f in os.listdir(os.path.join(ROOT, "tools")) if f.endswith(".py"))
        bad_help = []
        for t in tools:
            proc = subprocess.run([PY, os.path.join("tools", t), "--help"], cwd=ROOT,
                                  capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=120)
            if proc.returncode != 0:
                bad_help.append(t)
        steps.append(("所有 CLI --help", not bad_help,
                      f"{len(tools)} 个工具" + ("" if not bad_help else f" 失败: {bad_help}")))
        if bad_help:
            failures.append("所有 CLI --help")

        # 2. 静态：未使用导入
        run("静态检查 lint_imports", ["tools/lint_imports.py", "."],
            must_contain=["未发现未使用导入"])

        # 3. 单元测试
        run("单元测试 unittest", ["-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"],
            must_contain=["OK"])

        # 4. 合成样本 + 工具回归
        fixture = os.path.join(tmp, "sample.pak")
        run("生成合成样本", ["tests/make_fixtures.py", fixture, "--rule", "reverse"])
        run("阶段1a 帧扫描", ["tools/pak_frame_scanner.py", fixture, "--verify", "1"],
            must_contain=["一致性: 通过", "'match': True"])
        run("阶段1b QTSF", ["tools/qtsf_parser.py", fixture],
            must_contain=["置信度:   0.9401", "唯一: True"])
        run("阶段1c .cpak 重排", ["tools/cpak_order_analyzer.py", fixture],
            must_contain=["reverse"])

        # 5. 渲染层自检
        selftest_dir = os.path.join(tmp, "selftest")
        run("阶段2 自检(GLB->HTML)", ["main.py", "--selftest", "-o", selftest_dir],
            must_contain=["自检: 通过"])
        run("HTML 自包含校验", ["tools/verify_html.py",
                             os.path.join(selftest_dir, "_selftest.html")],
            must_contain=["OK", "自包含"])

        # 6. 五层全链路（到 bundle 切出）
        run("全链路(合成五层)", ["main.py", fixture, "-o", os.path.join(tmp, "run")],
            expect=6, must_contain=["切出", "推断重排规则: reverse"])

        # 7. 真实样本未被改动
        if os.path.isdir(REAL_DIR):
            paks = [f for f in os.listdir(REAL_DIR) if f.endswith(".pak")]
            total = sum(os.path.getsize(os.path.join(REAL_DIR, f)) for f in paks)
            ok = len(paks) == 13 and total == 5_014_651
            steps.append(("原始样本完整性", ok,
                          f"{len(paks)} 个 pak, {total:,} B"
                          + ("" if ok else "  (预期 13 个 / 5,014,651 B)")))
            if not ok:
                failures.append("原始样本完整性")
        else:
            steps.append(("原始样本完整性", True, "样本目录不存在，跳过"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    width = max(len(s[0]) for s in steps)
    for name, ok, detail in steps:
        line = f"  {'PASS' if ok else 'FAIL'}  {name:<{width}}  {detail.splitlines()[0]}"
        print(line)
        if not ok and not quiet:
            for extra in detail.splitlines()[1:]:
                print(f"        {extra}")

    print()
    if failures:
        print(f"失败 {len(failures)} 项: {failures}")
        return 1
    print(f"全部 {len(steps)} 项通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
