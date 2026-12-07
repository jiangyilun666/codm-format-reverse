"""`.pak` 容器读取：44 字节头 + zstd 分帧数据区 + 随机访问。

设计要点
--------
* 帧索引只解帧头（见 :mod:`codm.zstd_frames`），70 GB 文件也能秒级建索引。
* 随机读：按 ``解压偏移`` 二分定位起始帧，顺次解压到够长为上。
* 全程只读，绝不修改原始 .pak。
"""
from __future__ import annotations

import bisect
import mmap
import os
import struct
from dataclasses import dataclass, field

from . import zstd_frames as zf

CODM_PAK_HEADER_SIZE = 44
CODM_PAK_PAGE_SIZE = 0x3000  # 任务书：头偏移 16 处为 00 00 30 00
CODM_PAK_DATA_START = 0x1A024  # 任务书：数据区起始


@dataclass
class PakProbe:
    """头部探测结果（用于确认样本是否符合预期布局）。"""

    path: str
    file_size: int
    header_size: int = CODM_PAK_HEADER_SIZE
    header_hex: str = ""
    field_at_16: int | None = None
    page_size_ok: bool | None = None
    first_magic_offset: int | None = None
    expected_data_start: int = CODM_PAK_DATA_START
    data_start_matches: bool | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "path": self.path,
            "file_size": self.file_size,
            "header_size": self.header_size,
            "header_hex": self.header_hex,
            "field_at_16": self.field_at_16,
            "page_size_ok": self.page_size_ok,
            "first_magic_offset": self.first_magic_offset,
            "expected_data_start": self.expected_data_start,
            "data_start_matches": self.data_start_matches,
            "notes": self.notes,
        }


class PakFile:
    """只读 `.pak` 访问器。"""

    def __init__(self, path: str):
        self.path = path
        self.fh = open(path, "rb")
        self.size = os.path.getsize(path)
        self._mm: mmap.mmap | None = None
        self.frames: list[zf.Frame] = []
        self._decomp_offsets: list[int] = []
        self.stats: dict = {}

    # ---- 生命周期 ----
    def close(self) -> None:
        if self._mm is not None:
            self._mm.close()
            self._mm = None
        self.fh.close()

    def __enter__(self) -> "PakFile":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- 底层读 ----
    def buffer(self) -> mmap.mmap:
        if self._mm is None:
            self._mm = mmap.mmap(self.fh.fileno(), 0, access=mmap.ACCESS_READ)
        return self._mm

    def read_raw(self, offset: int, size: int) -> bytes:
        self.fh.seek(offset)
        return self.fh.read(size)

    # ---- 头部探测 ----
    def probe_header(self) -> PakProbe:
        head = self.read_raw(0, min(4096, self.size))
        p = PakProbe(
            path=self.path,
            file_size=self.size,
            header_hex=head[:CODM_PAK_HEADER_SIZE].hex(),
        )
        if len(head) >= 20:
            p.field_at_16 = struct.unpack("<I", head[16:20])[0]
            p.page_size_ok = p.field_at_16 == CODM_PAK_PAGE_SIZE
            if not p.page_size_ok:
                p.notes.append(
                    f"偏移16字段为 0x{p.field_at_16:08x}，预期 0x{CODM_PAK_PAGE_SIZE:08x}"
                )

        # 找第一个 zstd 帧魔数
        idx = head.find(zf.ZSTD_MAGIC)
        if idx < 0:
            # 头部可能很长（真实样本魔数在 0x1a024），退化为按块搜索
            idx = self._find_magic()
        p.first_magic_offset = idx

        if idx is not None:
            p.data_start_matches = idx == CODM_PAK_DATA_START
            if not p.data_start_matches:
                p.notes.append(
                    f"首个帧魔数在 0x{idx:x}，与预期数据区起始 0x{CODM_PAK_DATA_START:x} 不同"
                )
        else:
            p.notes.append("在文件中未找到任何 zstd 帧魔数 — 可能不是分帧 zstd 的 .pak")
        return p

    def _find_magic(self) -> int | None:
        """按 1 MiB 分块在整文件里找首个 zstd 帧魔数。"""
        chunk = 1 << 20
        overlap = 3
        pos = 0
        prev_tail = b""
        while pos < self.size:
            data = prev_tail + self.read_raw(pos, chunk)
            i = data.find(zf.ZSTD_MAGIC)
            if i >= 0:
                return pos - len(prev_tail) + i
            prev_tail = data[-overlap:]
            pos += chunk
        return None

    # ---- 索引 ----
    def build_index(
        self,
        *,
        expected_frame_size: int = zf.CODM_FRAME_DECOMP_SIZE,
        start: int | None = None,
        progress_every: int = 0,
    ) -> dict:
        """扫描全部帧头建立索引。返回统计信息。"""
        buf = self.buffer()
        if start is None:
            probe = self.probe_header()
            start = probe.first_magic_offset
            if start is None:
                raise ValueError("未找到 zstd 帧魔数，无法建立索引")

        if progress_every and self.size > (256 << 20):
            # 大文件分块扫描，避免一次性 find 全文件
            self.frames, self.stats = self._scan_chunked(buf, start, expected_frame_size, progress_every)
        else:
            self.frames, self.stats = zf.scan_frames(
                buf, start=start, expected_frame_size=expected_frame_size
            )
        self._decomp_offsets = [f.decomp_offset for f in self.frames]
        self.stats["expected_frame_count"] = (
            -(-self.stats.get("decompressed_total", 0) // expected_frame_size)
            if expected_frame_size
            else None
        )
        self.stats["expected_frame_count_ok"] = (
            self.stats["expected_frame_count"] == len(self.frames)
            if self.stats.get("expected_frame_count") is not None
            else None
        )
        return self.stats

    def _scan_chunked(self, buf, start, expected_frame_size, progress_every):
        """分块扫描大文件（每块独立 parse，跨块接续偏移）。"""
        frames: list[zf.Frame] = []
        stats = {
            "start": start, "total_bytes": self.size, "resyncs": [],
            "skipped_bytes": 0, "truncated_tail": 0, "non_standard_sizes": [],
        }
        off = start
        idx = 0
        decomp_off = 0
        while off + 4 <= self.size:
            try:
                length, fcs, checksum, single = zf.parse_frame(buf, off)
            except zf.ZstdFrameError as e:
                nxt = buf.find(zf.ZSTD_MAGIC, off + 1, min(off + (1 << 24), self.size))
                if nxt < 0:
                    stats["tearing"] = f"at {off}: {e}"
                    stats["truncated_tail"] = self.size - off
                    break
                stats["resyncs"].append({"from": off, "to": nxt, "kind": "bad_frame", "err": str(e)})
                off = nxt
                continue
            frames.append(zf.Frame(idx, off, length, decomp_off, fcs, checksum, single))
            if fcs not in (-1, expected_frame_size):
                stats["non_standard_sizes"].append({"index": idx, "size": fcs})
            decomp_off += fcs if fcs >= 0 else expected_frame_size
            off += length
            idx += 1
            if progress_every and idx % progress_every == 0:
                print(f"  ... {idx} 帧, offset 0x{off:x}/{self.size:x}", flush=True)
        stats["frame_count"] = len(frames)
        stats["data_end"] = off
        stats["trailing_bytes"] = self.size - off
        stats["decompressed_total"] = decomp_off
        stats["tiling_exact"] = off == self.size
        return frames, stats

    # ---- 随机访问 ----
    @property
    def decompressed_size(self) -> int:
        return self.stats.get("decompressed_total", 0)

    def read_decompressed(self, decomp_off: int, size: int) -> bytes:
        """按解压偏移随机读。用于按 QTSF 的 off/size 取对象。"""
        if not self.frames:
            raise RuntimeError("索引未建立，先调用 build_index()")
        if decomp_off < 0 or size < 0:
            raise ValueError("decomp_off/size 必须非负")
        if decomp_off + size > self.decompressed_size:
            raise ValueError(
                f"越界: 请求 [{decomp_off}, {decomp_off + size}) 超出解压总长 {self.decompressed_size}"
            )

        import zstandard

        dctx = zstandard.ZstdDecompressor()
        i = max(0, bisect.bisect_right(self._decomp_offsets, decomp_off) - 1)
        # 起始帧内的相对偏移
        skip = decomp_off - self._decomp_offsets[i]
        out = bytearray()
        while i < len(self.frames) and len(out) < skip + size:
            f = self.frames[i]
            raw = self.read_raw(f.src_offset, f.src_length)
            out += dctx.decompress(raw, max_output_size=64 << 20)
            i += 1
        return bytes(out[skip : skip + size])
