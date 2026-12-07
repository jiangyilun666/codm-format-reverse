"""QTSF 索引包解析 + 跨 .pak 的逻辑流读取。

实测结构（AssetBundle_base.pak，1.9.5.235 客户端）::

    -- 块头（自描述，32 B）--
    u32 self_offset     必须等于块自身在文件中的偏移
    u32 sentinel        0xFFFFFFFF
    u32 block_size      含块头在内的总长
    u8[8] hash
    u32 8
    u32 hint
    u16 2
    u16 0
    -- payload(block_size - 32) --
    "QTSF"
    u8[16] digest
    u32    name_len
    char[] name                （hash + .pak / .cpak）
    u8[pad]                    pad = (-(24+name_len)) % 4
    u32    size                该对象在逻辑流中的长度
    ... 其余元数据

逻辑流 = `AssetBundle_base_0.pak` … `_21.pak` 逐个解压后首尾相接；
对象 i 的起点 = Σ size[0..i-1]。

`.pak` = UnityFS bundle 容器；`.cpak` = 带名字头的原始资产（u32 len + name + data）。
"""
from __future__ import annotations

import json
import os
import struct
from dataclasses import dataclass, field

from . import zstd_frames as zf
from .pak_reader import PakFile

BLOCK_HEADER = 32
SENTINEL = 0xFFFFFFFF
MAX_BLOCK = 1 << 20


@dataclass
class IndexEntry:
    block_pos: int
    block_size: int
    digest: bytes
    name: str
    size: int

    @property
    def digest8(self) -> bytes:
        return self.digest[:8]

    @property
    def ext(self) -> str:
        dot = self.name.rfind(".")
        return self.name[dot + 1 :].lower() if dot >= 0 else ""

    @property
    def is_bundle(self) -> bool:
        return self.ext == "pak"

    @property
    def is_raw_asset(self) -> bool:
        return self.ext == "cpak"

    def as_dict(self) -> dict:
        return {
            "block_pos": self.block_pos,
            "block_size": self.block_size,
            "digest": self.digest.hex(),
            "name": self.name,
            "size": self.size,
        }


def parse_index_package(path: str) -> list[IndexEntry]:
    """扫描 QTSF_PACKAGE 索引包，返回全部记录。

    用 ``self_offset == 当前偏移`` 作为签名，能跨过块之间的 4 KiB 对齐空隙。
    """
    with open(path, "rb") as fh:
        buf = fh.read()
    entries: list[IndexEntry] = []
    pos = 0x1000
    n = len(buf)
    while pos + BLOCK_HEADER <= n:
        self_off, sentinel, size = struct.unpack_from("<III", buf, pos)
        if (
            self_off == pos
            and sentinel == SENTINEL
            and BLOCK_HEADER < size < MAX_BLOCK
            and pos + size <= n
        ):
            payload = buf[pos + BLOCK_HEADER : pos + size]
            if payload[:4] == b"QTSF" and len(payload) > 24:
                name_len = struct.unpack_from("<I", payload, 20)[0]
                if 4 <= name_len <= 512 and 24 + name_len <= len(payload):
                    pad = (-(24 + name_len)) % 4
                    fields = payload[24 + name_len + pad :]
                    if len(fields) >= 4:
                        entries.append(
                            IndexEntry(
                                block_pos=pos,
                                block_size=size,
                                digest=payload[4:20],
                                name=payload[24 : 24 + name_len].decode("ascii", "replace"),
                                size=struct.unpack_from("<I", fields, 0)[0],
                            )
                        )
                        pos += size
                        continue
        pos += 4
    return entries


def parse_packorder(path: str) -> list[bytes]:
    """解析 AssetBundle_base_packorder.bin（QPKO），返回 8 字节 key 列表。"""
    with open(path, "rb") as fh:
        blob = fh.read()
    if blob[:4] != b"QPKO":
        raise ValueError(f"不是 QPKO 文件: {blob[:4]!r}")
    count = struct.unpack_from("<I", blob, 8)[0]
    if len(blob) != 12 + count * 8:
        raise ValueError(f"长度不符: {len(blob)} != {12 + count * 8}")
    return [blob[12 + i * 8 : 20 + i * 8] for i in range(count)]


# ------------------------------------------------------------------ 逻辑流
class AssetStore:
    """把 `_0.._21.pak` 拼成一条可按全局偏移随机读的逻辑流。

    建表只扫帧头（不解压），所以对 40 GB 数据也很快；读的时候只解压命中的帧。
    """

    def __init__(self, base_dir: str):
        self.base_dir = base_dir
        self.spans: list[dict] = []
        self.total = 0
        self._cache: dict[str, object] = {}

    def build(self, *, cache_path: str | None = None) -> dict:
        if cache_path and os.path.isfile(cache_path):
            with open(cache_path, encoding="utf-8") as fh:
                doc = json.load(fh)
            if doc.get("base_dir") == self.base_dir:
                self.spans = doc["spans"]
                self.total = doc["total"]
                return {"cached": True, "total": self.total, "paks": len(self.spans)}

        names = []
        for i in range(0, 100):
            p = os.path.join(self.base_dir, f"AssetBundle_base_{i}.pak")
            if not os.path.isfile(p):
                break
            names.append(p)
        if not names:
            raise FileNotFoundError(f"{self.base_dir} 下没有 AssetBundle_base_N.pak")

        spans = []
        total = 0
        for i, p in enumerate(names):
            with PakFile(p) as pak:
                st = pak.build_index()
            size = st["decompressed_total"]
            spans.append({"index": i, "path": p, "start": total,
                          "decompressed_size": size,
                          "frame_count": st["frame_count"]})
            total += size
        self.spans, self.total = spans, total

        if cache_path:
            os.makedirs(os.path.dirname(os.path.abspath(cache_path)), exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as fh:
                json.dump({"base_dir": self.base_dir, "spans": spans, "total": total}, fh, indent=2)
        return {"cached": False, "total": total, "paks": len(spans)}

    def _pak(self, path: str):
        if path not in self._cache:
            pak = PakFile(path)
            pak.build_index()
            self._cache[path] = pak
        return self._cache[path]

    def close(self) -> None:
        for pak in self._cache.values():
            pak.close()
        self._cache.clear()

    def read(self, off: int, size: int) -> bytes:
        """按全局解压偏移读 size 字节（可跨 pak 边界）。"""
        if off < 0 or size < 0:
            raise ValueError("off/size 必须非负")
        if off + size > self.total:
            raise ValueError(f"越界: [{off}, {off+size}) > {self.total}")
        out = bytearray()
        cur = off
        remaining = size
        while remaining > 0:
            span = next((s for s in self.spans
                         if s["start"] <= cur < s["start"] + s["decompressed_size"]), None)
            if span is None:
                raise ValueError(f"全局偏移 {cur} 不在任何 pak 范围内")
            local = cur - span["start"]
            take = min(remaining, span["decompressed_size"] - local)
            pak = self._pak(span["path"])
            out += pak.read_decompressed(local, take)
            cur += take
            remaining -= take
        return bytes(out)
