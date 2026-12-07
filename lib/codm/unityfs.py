"""UnityFS bundle 解析（自实现，不依赖第三方库）。

为什么自己写：UnityPy 在本项目的真实样本上会在 AssetBundle 容器对象的
typetree 上跑偏（报 "Expected to read 816 bytes, but only read 812"），
而 .cpak 重排分析只需要**读 bundle 头把对象 size 取出来**。
自己实现可以精确控制、并在失败时给出可诊断的信息。

实现范围：
    * UnityFS 头（大端）
    * BlocksInfo 解压（none / LZMA / LZ4 / LZ4HC）
    * 数据块解压
    * 目录项（path/size/flags）→ 内部文件字节
    * SerializedFile 头解析（含 v18 / stripped typetree 判定）
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

UNITYFS_MAGIC = b"UnityFS\0"

# blocksInfo / block 的压缩类型
COMPRESSION_NONE = 0
COMPRESSION_LZMA = 1
COMPRESSION_LZ4 = 2
COMPRESSION_LZ4HC = 3

COMPRESSION_NAMES = {
    0: "none",
    1: "LZMA",
    2: "LZ4",
    3: "LZ4HC",
}


class UnityFSError(ValueError):
    pass


@dataclass
class UnityFSHeader:
    signature: bytes
    version: int
    unity_version: str
    unity_revision: str
    size: int
    compressed_blocks_info_size: int
    uncompressed_blocks_info_size: int
    flags: int
    header_end: int

    @property
    def compression(self) -> int:
        return self.flags & 0x3F

    @property
    def compression_name(self) -> str:
        return COMPRESSION_NAMES.get(self.compression, f"unknown({self.compression})")

    @property
    def blocks_info_at_end(self) -> bool:
        # 注意：是 0x80，不是 0x40（0x40 = BlocksAndDirectoryInfoCombined）
        return bool(self.flags & 0x80)

    @property
    def needs_asset_bundle_encryption(self) -> bool:
        v = _parse_unity_version(self.unity_version)
        return bool(self.flags & 0x1400) and v >= (2020,)

    def as_dict(self) -> dict:
        return {
            "version": self.version,
            "unity_version": self.unity_version,
            "unity_revision": self.unity_revision,
            "size": self.size,
            "compressed_blocks_info_size": self.compressed_blocks_info_size,
            "uncompressed_blocks_info_size": self.uncompressed_blocks_info_size,
            "flags": f"0x{self.flags:08x}",
            "compression": self.compression_name,
            "blocks_info_at_end": self.blocks_info_at_end,
            "header_end": self.header_end,
        }


@dataclass
class DirectoryNode:
    offset: int
    size: int
    flags: int
    path: str


@dataclass
class BlockInfo:
    uncompressed_size: int
    compressed_size: int
    flags: int

    @property
    def compression(self) -> int:
        return self.flags & 0x3F

    @property
    def is_compressed(self) -> bool:
        # 块的压缩类型就在低 6 位；0 表示未压缩，没有单独的 0x40 标志位。
        return (self.flags & 0x3F) != COMPRESSION_NONE


def is_unityfs(buf: bytes, off: int = 0) -> bool:
    return buf[off : off + len(UNITYFS_MAGIC)] == UNITYFS_MAGIC


def _cstr(buf: bytes, off: int, limit: int = 4096) -> tuple[str, int]:
    end = buf.find(b"\0", off, min(off + limit, len(buf)))
    if end < 0:
        raise UnityFSError(f"offset {off}: 未找到字符串终止符")
    return buf[off:end].decode("utf-8", "replace"), end + 1


def _parse_unity_version(s: str) -> tuple[int, ...]:
    """'2019.4.40f1' -> (2019, 4, 40)；'5.6.4p4' -> (5, 6, 4)。"""
    import re

    m = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", s or "")
    if not m:
        return (0,)
    parts = [int(x) for x in m.groups() if x is not None]
    return tuple(parts)


def parse_header(buf: bytes, off: int = 0) -> UnityFSHeader:
    """解析 UnityFS 头（所有整数大端）。"""
    if not is_unityfs(buf, off):
        raise UnityFSError(f"offset {off}: 不是 UnityFS（前 8 字节 {buf[off:off + 8]!r}）")
    p = off + 8
    version = struct.unpack_from(">I", buf, p)[0]
    p += 4
    uv, p = _cstr(buf, p, 256)
    ur, p = _cstr(buf, p, 256)
    size = struct.unpack_from(">q", buf, p)[0]
    p += 8
    cbis = struct.unpack_from(">I", buf, p)[0]
    p += 4
    ubis = struct.unpack_from(">I", buf, p)[0]
    p += 4
    flags = struct.unpack_from(">I", buf, p)[0]
    p += 4

    # 头部对齐规则（与 UnityPy BundleFile.read_fs 一致）：
    # 仅当 bundle 版本 >= 7，或 Unity >= 2019.4.15 时对齐到 16 字节。
    # 老版本（如 Unity 5.6 + bundle v6）直接紧接 flags，不做对齐。
    uv_tuple = _parse_unity_version(uv)
    aligned = p
    if version >= 7 or uv_tuple >= (2019, 4, 15):
        aligned = off + ((p - off + 15) // 16) * 16

    return UnityFSHeader(
        signature=UNITYFS_MAGIC,
        version=version,
        unity_version=uv,
        unity_revision=ur,
        size=size,
        compressed_blocks_info_size=cbis,
        uncompressed_blocks_info_size=ubis,
        flags=flags,
        header_end=aligned,
    )


def read_object_size(buf: bytes, off: int = 0) -> tuple[int, UnityFSHeader]:
    """只读 UnityFS 头拿到对象自身声明的大小。

    .cpak 重排分析用这个给每个物理对象打「尺寸指纹」，
    从而把索引记录与物理位置配对，而无需知道重排规则。
    """
    h = parse_header(buf, off)
    return h.size, h


# --------------------------------------------------------------- 解压
def _decompress_lzma(data: bytes, uncompressed_size: int) -> bytes:
    import lzma

    # Unity 的 LZMA 是裸 LZMA1 流，前 5 字节是 properties
    filters = lzma._decode_filter_properties(lzma.FILTER_LZMA1, data[:5])
    dec = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=[filters])
    return dec.decompress(data[5:], max_length=uncompressed_size)


def decompress(compression: int, data: bytes, uncompressed_size: int) -> bytes:
    if compression == COMPRESSION_NONE:
        return data
    if compression == COMPRESSION_LZMA:
        return _decompress_lzma(data, uncompressed_size)
    if compression in (COMPRESSION_LZ4, COMPRESSION_LZ4HC):
        import lz4.block

        return lz4.block.decompress(data, uncompressed_size=uncompressed_size)
    raise UnityFSError(f"不支持的压缩类型 {compression}")


def parse_blocks_info(raw: bytes) -> tuple[list[BlockInfo], list[DirectoryNode]]:
    """解析已解压的 BlocksInfo（大端）。"""
    p = 0
    # 16 字节 hash
    p += 16
    if p + 4 > len(raw):
        raise UnityFSError("BlocksInfo 太短")
    n_blocks = struct.unpack_from(">I", raw, p)[0]
    p += 4
    blocks: list[BlockInfo] = []
    for _ in range(n_blocks):
        us, cs, fl = struct.unpack_from(">IIH", raw, p)
        p += 10
        blocks.append(BlockInfo(us, cs, fl))
    n_nodes = struct.unpack_from(">I", raw, p)[0]
    p += 4
    nodes: list[DirectoryNode] = []
    for _ in range(n_nodes):
        offset, size, fl = struct.unpack_from(">qqI", raw, p)
        p += 20
        path, p = _cstr(raw, p)
        nodes.append(DirectoryNode(offset, size, fl, path))
    return blocks, nodes


def read_all(buf: bytes) -> dict:
    """完整读出 UnityFS 的所有内部文件。

    Returns:
        {"header": UnityFSHeader, "blocks": [...], "nodes": [...], "files": {path: bytes}}
    """
    h = parse_header(buf, 0)
    if h.blocks_info_at_end:
        bi_start = len(buf) - h.compressed_blocks_info_size
    else:
        bi_start = h.header_end

    if not h.blocks_info_at_end:
        # UnityFS v6 且 blocksInfoAtEnd==0 时头部还带 16 字节 padding（见 UnityFS.cs）
        pass

    bi_raw = buf[bi_start : bi_start + h.compressed_blocks_info_size]
    if len(bi_raw) < h.compressed_blocks_info_size:
        raise UnityFSError("BlocksInfo 截断")
    bi = decompress(h.compression, bi_raw, h.uncompressed_blocks_info_size)
    blocks, nodes = parse_blocks_info(bi)

    # 数据块区
    if h.blocks_info_at_end:
        data_start = h.header_end
    else:
        data_start = bi_start + h.compressed_blocks_info_size

    out = bytearray()
    p = data_start
    for b in blocks:
        chunk = buf[p : p + b.compressed_size]
        if len(chunk) < b.compressed_size:
            raise UnityFSError("数据块截断")
        if b.is_compressed:
            out += decompress(b.compression, chunk, b.uncompressed_size)
        else:
            out += chunk
        p += b.compressed_size

    files: dict[str, bytes] = {}
    for n in nodes:
        files[n.path] = bytes(out[n.offset : n.offset + n.size])
    return {"header": h, "blocks": blocks, "nodes": nodes, "files": files}


# --------------------------------------------------------------- SerializedFile
@dataclass
class SerializedFileHeader:
    metadata_size: int
    file_size: int
    version: int
    data_offset: int
    endian: str = "big"
    unity_version: str | None = None
    target_platform: int | None = None
    enable_type_tree: bool | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "metadata_size": self.metadata_size,
            "file_size": self.file_size,
            "version": self.version,
            "data_offset": self.data_offset,
            "endian": self.endian,
            "unity_version": self.unity_version,
            "target_platform": self.target_platform,
            "enable_type_tree": self.enable_type_tree,
            "notes": self.notes,
        }


def parse_serializedfile_header(buf: bytes) -> SerializedFileHeader:
    """解析 SerializedFile 头。

    字段顺序严格按 Unity 的实现（与 UnityPy ``SerializedFile.__init__`` 一致）::

        metadata_size  u32 BE
        file_size      u32 BE
        version        u32 BE
        data_offset    u32 BE
        -- v>=9 --
        endian         1 B   (非 0 = 大端)
        reserved       3 B
        -- v>=22 --
        metadata_size  u32 / file_size i64 / data_offset i64 / unknown i64
        -- 以下按上面得到的 endianness --
        unity_version  cstring   (v>=7)
        target_platform i32      (v>=8)
        enable_type_tree bool    (v>=13)

    注意：**v22 之前头里没有重复的 metadata_size/file_size**，
    偏移 20 直接就是 unityVersion 字符串。早期实现按"有重复字段"解析会
    把字符串切错位置，只是恰好仍读到 enable_type_tree = 0 才没暴露。
    """
    if len(buf) < 20:
        raise UnityFSError("SerializedFile 太短")

    # 前 4 个 u32 恒为大端（Unity 读取器初始 endianness）
    metadata_size = struct.unpack_from(">I", buf, 0)[0]
    file_size = struct.unpack_from(">I", buf, 4)[0]
    version = struct.unpack_from(">I", buf, 8)[0]
    data_offset = struct.unpack_from(">I", buf, 12)[0]
    notes: list[str] = []

    endian = ">"
    if version >= 9:
        endian = ">" if buf[16] else "<"
        p = 20  # 1 B endian + 3 B reserved
        if version >= 22:
            metadata_size = struct.unpack_from(f"{endian}I", buf, p)[0]
            file_size = struct.unpack_from(f"{endian}q", buf, p + 4)[0]
            data_offset = struct.unpack_from(f"{endian}q", buf, p + 12)[0]
            p += 28  # u32 + i64 + i64 + i64(unknown)
            notes.append("v22+ 大文件头")
    else:
        # v<9 时头信息靠近文件尾部
        p = max(0, file_size - metadata_size)
        endian = ">" if buf[p] else "<"
        p += 1

    endian_name = "big" if endian == ">" else "little"

    unity_version = None
    if version >= 7:
        unity_version, p = _cstr(buf, p, 256)
        # CODM 的版本串被刻意改过，常带换行和额外字符
        if "\n" in unity_version or not unity_version[:1].isdigit():
            notes.append(f"unityVersion 字符串异常: {unity_version!r}（疑似被改动）")

    target_platform = None
    if version >= 8:
        target_platform = struct.unpack_from(f"{endian}i", buf, p)[0]
        p += 4

    enable_type_tree = None
    if version >= 13:
        enable_type_tree = bool(buf[p])
        notes.append(f"enable_type_tree = {enable_type_tree}")
        if enable_type_tree is False:
            notes.append("stripped typetree：依赖内嵌类型树的通用工具会直接失败")
    if version == 18:
        notes.append("rev18：off/size 为 32 位，单个 SerializedFile 必须 < 4 GiB")

    return SerializedFileHeader(
        metadata_size=metadata_size,
        file_size=file_size,
        version=version,
        data_offset=data_offset,
        endian=endian_name,
        unity_version=unity_version,
        target_platform=target_platform,
        enable_type_tree=enable_type_tree,
        notes=notes,
    )


def describe(buf: bytes) -> dict:
    """诊断用：头 + 内部文件清单 + 每个 SerializedFile 的版本/typetree。"""
    info = read_all(buf)
    result = {"header": info["header"].as_dict(), "files": {}}
    for path, data in info["files"].items():
        entry = {"size": len(data), "kind": "other"}
        head4 = data[:16]
        if head4[:8] == b"UnityFS\0":
            entry["kind"] = "UnityFS"
        elif head4[:4] == b"CAB-" or path.startswith("CAB-"):
            entry["kind"] = "SerializedFile"
            try:
                sf = parse_serializedfile_header(data)
                entry["serializedfile"] = sf.as_dict()
            except Exception as e:  # noqa: BLE001
                entry["serializedfile"] = {"error": f"{type(e).__name__}: {e}"}
        else:
            entry["first4"] = head4.hex()
        result["files"][path] = entry
    return result
