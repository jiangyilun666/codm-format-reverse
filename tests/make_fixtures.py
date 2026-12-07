#!/usr/bin/env python
"""合成样本生成器 — 为阶段 1 的解析器提供可验证的 ground truth。

**重要**：这些是 *合成* 样本，用于验证解析逻辑是否正确，
不代表真实 CODM 的二进制布局。真实布局必须用用户提供的 .pak 反推。

生成的 .pak 结构（按任务书描述）：:

    [0 .. 44)              44 字节头，偏移 16 = 0x3000 (LE u32)
    [44 .. 0x1a024)        填充（真实文件里是元数据/其它区，这里填 0）
    [0x1a024 ..)           zstd independent frames，每帧解压 16384 B

解压后的逻辑流::

    QTSF 索引  (magic 'QTSF' + version + count + records)
    <gap 填充>
    .cpak 逻辑卷（若干对象，每个以 UnityFS 魔数开头，按 permutation 重排）

用法::

    python tests/make_fixtures.py out/synthetic_sample.pak
    python tests/make_fixtures.py out/ --all
"""
from __future__ import annotations

import argparse
import json
import os
import struct
import sys

import zstandard

FRAME = 16_384
PAK_HEADER_SIZE = 44
PAK_PAGE_SIZE = 0x3000
PAK_DATA_START = 0x1A024
QTSF_MAGIC = b"QTSF"


# ---------------------------------------------------------------- QTSF 写出
def build_qtsf(records: list[dict], *, layout: str = "u64_u64_len16", version: int = 1) -> bytes:
    """按指定布局序列化 QTSF 索引。

    records: [{"off": int, "size": int, "name": str}, ...]
    layout 之一:
        u64_u64_len16    off u64 | size u64 | name_len u16 | name
        u64_u64_cstr     off u64 | size u64 | name NUL
        u32_u32_len16    off u32 | size u32 | name_len u16 | name
        u32_u32_cstr     off u32 | size u32 | name NUL
    """
    out = bytearray()
    out += QTSF_MAGIC
    out += struct.pack("<II", version, len(records))
    for r in records:
        name = r["name"].encode("utf-8")
        if layout == "u64_u64_len16":
            out += struct.pack("<QQH", r["off"], r["size"], len(name)) + name
        elif layout == "u64_u64_cstr":
            out += struct.pack("<QQ", r["off"], r["size"]) + name + b"\0"
        elif layout == "u32_u32_len16":
            out += struct.pack("<IIH", r["off"], r["size"], len(name)) + name
        elif layout == "u32_u32_cstr":
            out += struct.pack("<II", r["off"], r["size"]) + name + b"\0"
        else:
            raise ValueError(f"未知 layout: {layout}")
    return bytes(out)


# ---------------------------------------------------------------- .cpak 写出
def unityfs_like_payload(seed: int, size: int) -> bytes:
    """伪造一个以 UnityFS 魔数开头的对象，内部填充可区分的数据。"""
    if size < 64:
        raise ValueError("对象至少 64 字节")
    head = b"UnityFS\0" + struct.pack(">I", 6) + b"5.x.x\0" + b"2019.4.40f1\0"
    head += struct.pack(">q", size) + struct.pack(">I", 0) + struct.pack(">I", 0)
    head += struct.pack(">I", 0)
    body = bytes((seed * 37 + i * 13) & 0xFF for i in range(max(0, size - len(head))))
    return head + body


def build_cpak(objects: list[bytes], *, permutation: list[int] | None = None) -> bytes:
    """把对象按 permutation 的物理顺序拼接。permutation[i] 是第 i 个物理位置放逻辑第几个对象。"""
    if permutation is None:
        permutation = list(range(len(objects)))
    if sorted(permutation) != list(range(len(objects))):
        raise ValueError("permutation 必须是 0..n-1 的排列")
    return b"".join(objects[i] for i in permutation)


# ---------------------------------------------------------------- .pak 打包
def pack_pak(payload: bytes, *, frame_size: int = FRAME, level: int = 6) -> bytes:
    """把逻辑流切成 frame_size 的块，各自压成独立 zstd 帧，加上 44 B 头。"""
    cctx = zstandard.ZstdCompressor(level=level)
    body = bytearray()
    for i in range(0, len(payload), frame_size):
        chunk = payload[i : i + frame_size]
        body += cctx.compress(chunk)

    header = bytearray(PAK_HEADER_SIZE)
    # 偏移 0..16 放一个可辨识的标识，便于人工确认
    header[0:8] = b"CODMFIXT"
    struct.pack_into("<I", header, 16, PAK_PAGE_SIZE)
    struct.pack_into("<I", header, 20, len(payload) & 0xFFFFFFFF)
    struct.pack_into("<I", header, 40, frame_size)

    pad = b"\0" * (PAK_DATA_START - PAK_HEADER_SIZE)
    return bytes(header) + pad + bytes(body)


# ---------------------------------------------------------------- 场景构造
def make_weapon_sample(
    out_path: str,
    *,
    n_objects: int = 6,
    layout: str = "u64_u64_len16",
    rule: str = "reverse",
) -> dict:
    """构造一个内含 weapons 皮肤对象的样本，并返回 ground truth。"""
    names = [
        "cod_models$weapons$weapon_1619_pkm.pak",
        "cod_models$weapons$weapon_1601_ak117.pak",
        "cod_models$weapons$weapon_1607_dlq33.pak",
        "cod_models$weapons$weapon_1703_qq9.pak",
        "cod_models$characters$character_4101_ghost.pak",
        "cod_models$weapons$weapon_1802_kn44.pak",
        "cod_models$weapons$weapon_1901_fennec.pak",
        "cod_models$ui$icon_weapon.pak",
    ][:n_objects]

    # 对象要比 16 KiB 帧大，才能覆盖跨帧读取路径
    sizes = [20_000 + 9_000 * i for i in range(n_objects)]
    objects = [unityfs_like_payload(i + 1, s) for i, s in enumerate(sizes)]

    # 逻辑顺序 = 索引顺序；物理顺序按 rule 重排
    if rule == "reverse":
        perm = list(reversed(range(n_objects)))
    elif rule == "rotate":
        perm = [(i + 2) % n_objects for i in range(n_objects)]
    elif rule == "identity":
        perm = list(range(n_objects))
    else:
        raise ValueError(f"未知 rule: {rule}")
    cpak = build_cpak(objects, permutation=perm)

    # 逻辑记录：off 按索引顺序累加
    records, off = [], 0
    for name, size in zip(names, sizes):
        records.append({"off": off, "size": size, "name": name})
        off += size

    qtsf = build_qtsf(records, layout=layout)
    gap = b"\xEE" * 1024
    payload = qtsf + gap + cpak
    pak = pack_pak(payload)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "wb") as fh:
        fh.write(pak)

    truth = {
        "path": out_path,
        "layout": layout,
        "rule": rule,
        "permutation_physical_to_logical": perm,
        "qtsf": records,
        "qtsf_offset_in_payload": 0,
        "qtsf_length": len(qtsf),
        "cpak_offset_in_payload": len(qtsf) + len(gap),
        "cpak_length": len(cpak),
        "payload_length": len(payload),
        "pak_size": len(pak),
        "frame_count": (len(payload) + FRAME - 1) // FRAME,
        "header": {
            "size": PAK_HEADER_SIZE,
            "page_size_at_16": hex(PAK_PAGE_SIZE),
            "data_start": hex(PAK_DATA_START),
        },
    }
    truth_path = os.path.splitext(out_path)[0] + ".truth.json"
    with open(truth_path, "w", encoding="utf-8") as fh:
        json.dump(truth, fh, ensure_ascii=False, indent=2)
    return truth


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", help="输出 .pak 路径")
    ap.add_argument("--layout", default="u64_u64_len16",
                    choices=["u64_u64_len16", "u64_u64_cstr", "u32_u32_len16", "u32_u32_cstr"])
    ap.add_argument("--rule", default="reverse", choices=["reverse", "rotate", "identity"])
    ap.add_argument("--objects", type=int, default=6)
    args = ap.parse_args()
    truth = make_weapon_sample(args.out, n_objects=args.objects, layout=args.layout, rule=args.rule)
    print(json.dumps(truth, ensure_ascii=False, indent=2))
    print(f"\n已写出: {args.out}")
    print(f"ground truth: {os.path.splitext(args.out)[0]}.truth.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
