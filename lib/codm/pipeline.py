"""高层管线辅助：把 "在 .pak 里找到并解析 QTSF" 这类操作收敛到一处。

tools/*.py 只负责命令行表现，复用这里的实现，避免各自抄一份。
"""
from __future__ import annotations

from . import qtsf as q
from .pak_reader import PakFile


def locate_qtsf_bytes(pak: PakFile, search_mb: int = 64, chunk_mb: int = 8) -> tuple[bytes, int]:
    """在解压流中定位 QTSF 魔数。

    只读解压流的前 ``search_mb`` MiB，不整包解压。

    Returns:
        (从魔数开始的数据块, 该块在解压流中的偏移)
    """
    limit = min(pak.decompressed_size, search_mb << 20)
    window = bytearray()
    off = 0
    step = chunk_mb << 20
    while off < limit:
        take = min(step, limit - off)
        window += pak.read_decompressed(off, take)
        off += take
        i = window.find(q.QTSF_MAGIC)
        if i >= 0:
            base = off - len(window) + i
            # 索引表通常远小于 16 MiB；多读一些保证记录完整
            need = min(64 << 20, pak.decompressed_size - base)
            have = len(window) - i
            if need > have:
                window += pak.read_decompressed(off, min(need - have, 64 << 20))
            return bytes(window[i:]), base
    raise q.QtsfNotFound(
        f"在解压流前 {search_mb} MiB 内未找到 QTSF 魔数；可用更大的 --search-mb"
    )


def parse_qtsf_from_pak(
    pak: PakFile, search_mb: int = 64
) -> tuple[q.QtsfIndex, int]:
    """在 .pak 中定位并解析 QTSF 索引。

    Returns:
        (QtsfIndex, QTSF 在解压流中的偏移)

    Raises:
        QtsfNotFound / QtsfLowConfidence
    """
    data, base = locate_qtsf_bytes(pak, search_mb)
    return q.parse_qtsf(data), base
