#!/usr/bin/env python
"""诊断：逐字段转储 SerializedFile 头，校验解析器用的偏移是否正确。

用途：确认 `codm.unityfs.parse_serializedfile_header` 里每个字段的字节位置，
尤其是 v18 相关分支（endian / unityVersion / targetPlatform / enable_type_tree）。

用法::

    python tools/diag_serializedfile.py <UnityFS bundle 或裸 .pak>
"""
from __future__ import annotations

import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))

from codm import unityfs  # noqa: E402

DEFAULT = (
    r"C:\Users\32824\Desktop\CODMLauncher\launcher_Data_5"
    r"\StreamingAssets\AssetBundle\_LUJE_FGPJMT_JMAMVJMVLQ.pak"
)


def cstr(b: bytes, off: int, limit: int = 256) -> tuple[str, int]:
    end = b.find(b"\0", off, off + limit)
    if end < 0:
        return "<未终止>", off
    return b[off:end].decode("utf-8", "replace"), end + 1


def dump(buf: bytes, label: str) -> None:
    print(f"\n{'=' * 74}\n{label}  ({len(buf):,} B)\n{'=' * 74}")
    for i in range(0, 64, 8):
        row = buf[i : i + 8]
        print(f"  {i:02x}: {row.hex(' '):<24} |"
              f"{''.join(chr(c) if 32 <= c < 127 else '.' for c in row)}|")

    metadata_size = struct.unpack_from(">I", buf, 0)[0]
    file_size = struct.unpack_from(">I", buf, 4)[0]
    version = struct.unpack_from(">I", buf, 8)[0]
    data_offset = struct.unpack_from(">I", buf, 12)[0]
    print("\n  固定 4 字段（大端，忽略 endian 标志）:")
    print(f"    metadata_size = {metadata_size}")
    print(f"    file_size     = {file_size}   <- 应与实际长度 {len(buf)} 相等"
          f"  {'✅' if file_size == len(buf) else '❌'}")
    print(f"    version       = {version}")
    print(f"    data_offset   = {data_offset} (0x{data_offset:x})")

    if version >= 22:
        print("\n  v22+ 大文件头")
        sf = unityfs.parse_serializedfile_header(buf)
        for k, v in sf.as_dict().items():
            print(f"    {k} = {v}")
        return

    endian_flag = buf[16]
    print(f"\n  偏移 16: endian 标志 = {endian_flag} "
          f"({'big' if endian_flag else 'little'})，17..19 保留 = {buf[17:20].hex()}")
    print("  -> v22 之前**没有**重复的 metadata_size/file_size；"
          "偏移 20 起直接是 unityVersion 字符串")

    sf = unityfs.parse_serializedfile_header(buf)
    print("\n  自实现解析器结果（字段顺序已按 Unity 实现校正）:")
    for k, v in sf.as_dict().items():
        print(f"    {k} = {v}")
    if sf.unity_version:
        raw = sf.unity_version
        print(f"\n  unityVersion 原文 = {raw!r}（长度 {len(raw)}）")
        if "\n" in raw:
            print("  ! 含换行符 —— 版本串被改动过，严格校验版本号的工具会在此失败")


def main() -> int:
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        print(__doc__)
        return 0
    path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT
    if not os.path.isfile(path):
        print(f"错误: 文件不存在: {path}", file=sys.stderr)
        return 2
    with open(path, "rb") as fh:
        data = fh.read()
    print(f"文件: {path}")
    if unityfs.is_unityfs(data):
        h = unityfs.parse_header(data)
        print("UnityFS 头:", h.as_dict())
        info = unityfs.read_all(data)
        for name, payload in info["files"].items():
            dump(payload, f"CAB: {name}")
            break
    else:
        dump(data, os.path.basename(path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
