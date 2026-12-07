"""zstd 帧解析（只读帧头，不解压）。

CODM PC 模拟器的 .pak 数据区是 **independent frames** 的 zstd 流：
每个帧解压后固定 16,384 B，帧魔数 28 b5 2f fd。

本模块只按 RFC 8878 解析帧头与块头来算出一帧的**精确压缩长度**，
不解压任何数据，因此可以在 70 GB 文件上做线性扫描而不吃内存。

RFC 8878 帧结构回顾::

    Magic_Number             4 B   28 B5 2F FD
    Frame_Header_Descriptor  1 B
    Window_Descriptor        1 B   仅当 Single_Segment_flag == 0
    Dictionary_ID            0/1/2/4 B
    Frame_Content_Size       0/1/2/4/8 B
    Block_Header + payload   ... 每块 3 B 头
    Content_Checksum         4 B   仅当 Content_Checksum_flag == 1
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, asdict

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
SKIPPABLE_MIN = 0x184D2A50
SKIPPABLE_MAX = 0x184D2A5F

CODM_FRAME_DECOMP_SIZE = 16_384  # 任务书给定的常量

# 三种块类型
BLOCK_RAW = 0
BLOCK_RLE = 1
BLOCK_COMPRESSED = 2

# 字典 ID 长度表（按 Dictionary_ID_flag）
_DICT_ID_SIZES = (0, 1, 2, 4)


@dataclass
class Frame:
    """一个 zstd 帧的元数据。"""

    index: int
    src_offset: int  # 在文件中的压缩起始偏移
    src_length: int  # 压缩后长度
    decomp_offset: int  # 解压流中的起始偏移（= index * frame_size）
    decomp_size: int  # 解压后大小；-1 表示帧头未声明
    has_checksum: bool
    single_segment: bool

    def as_dict(self) -> dict:
        return asdict(self)

    # 便于塞进 struct '<QQI'
    def pack(self) -> bytes:  # (decomp_offset u64, src_offset u64, src_length u32)
        return struct.pack("<QQI", self.decomp_offset, self.src_offset, self.src_length)


class ZstdFrameError(ValueError):
    """帧头不合法。"""


def _le_uint(b: bytes, off: int, size: int) -> int:
    return int.from_bytes(b[off : off + size], "little")


def parse_frame(buf: bytes, off: int) -> tuple[int, int, bool, bool]:
    """解析位于 ``off`` 的一个 zstd 帧。

    Returns:
        (compressed_length, frame_content_size, has_checksum, single_segment)

    ``frame_content_size`` 在帧头未声明时为 -1。
    """
    if buf[off : off + 4] != ZSTD_MAGIC:
        raise ZstdFrameError(f"offset {off}: magic {buf[off:off + 4].hex()} != 28b52ffd")

    fhd = buf[off + 4]
    fcs_flag = (fhd >> 6) & 0x03
    single_segment = (fhd >> 5) & 0x01
    has_checksum = bool((fhd >> 2) & 0x01)
    reserved = (fhd >> 3) & 0x01
    did_flag = fhd & 0x03
    if reserved:
        raise ZstdFrameError(f"offset {off}: reserved bit set in FHD")

    p = off + 5
    if not single_segment:
        p += 1  # Window_Descriptor
    p += _DICT_ID_SIZES[did_flag]

    # Frame_Content_Size
    if fcs_flag == 0:
        fcs_size = 1 if single_segment else 0
    else:
        fcs_size = (2, 4, 8)[fcs_flag - 1]
    fcs = -1
    if fcs_size:
        raw = _le_uint(buf, p, fcs_size)
        # fcs_flag == 1 时值加 256（RFC 8878 规定）
        fcs = raw + 256 if fcs_flag == 1 else raw
        p += fcs_size

    # 块循环
    nblocks = 0
    while True:
        if p + 3 > len(buf):
            raise ZstdFrameError(f"offset {off}: truncated block header")
        bh = buf[p] | (buf[p + 1] << 8) | (buf[p + 2] << 16)
        last = bh & 0x01
        btype = (bh >> 1) & 0x03
        bsize = (bh >> 3) & 0x1FFFFF
        p += 3
        if btype == BLOCK_RLE:
            p += 1  # RLE 块只有 1 字节
        else:
            p += bsize
        nblocks += 1
        if p > len(buf):
            raise ZstdFrameError(f"offset {off}: block payload overruns buffer")
        if last:
            break
        if nblocks > 1_000_000:
            raise ZstdFrameError(f"offset {off}: implausible block count")

    if has_checksum:
        p += 4
    if p > len(buf):
        raise ZstdFrameError(f"offset {off}: checksum overruns buffer")
    return p - off, fcs, has_checksum, bool(single_segment)


def is_skippable(buf: bytes, off: int) -> int | None:
    """若是 skippable frame，返回其总长，否则 None。"""
    if off + 8 > len(buf):
        return None
    magic = _le_uint(buf, off, 4)
    if SKIPPABLE_MIN <= magic <= SKIPPABLE_MAX:
        size = _le_uint(buf, off + 4, 4)
        return 8 + size
    return None


def scan_frames(
    buf: bytes,
    *,
    start: int = 0,
    expected_frame_size: int = CODM_FRAME_DECOMP_SIZE,
    allow_resync: bool = True,
    max_resync_gap: int = 1 << 24,
) -> tuple[list[Frame], dict]:
    """从 ``start`` 起顺序扫描所有 zstd 帧。

    Returns:
        (frames, stats)

    stats 里包含 tiling 诊断：是否严丝合缝、末帧大小、是否发生过 resync。
    """
    frames: list[Frame] = []
    stats = {
        "start": start,
        "total_bytes": len(buf),
        "resyncs": [],
        "skipped_bytes": 0,
        "truncated_tail": 0,
        "non_standard_sizes": [],
    }
    if start >= len(buf):
        return frames, stats

    off = start
    idx = 0
    decomp_off = 0
    while off + 4 <= len(buf):
        skip = is_skippable(buf, off)
        if skip is not None:
            off += skip
            stats["skipped_bytes"] += skip
            stats["resyncs"].append({"at": off - skip, "kind": "skippable", "len": skip})
            continue

        if buf[off : off + 4] != ZSTD_MAGIC:
            if not allow_resync:
                break
            nxt = buf.find(ZSTD_MAGIC, off, min(off + max_resync_gap, len(buf)))
            if nxt < 0:
                stats["truncated_tail"] = len(buf) - off
                break
            stats["resyncs"].append({"from": off, "to": nxt, "kind": "gap"})
            off = nxt
            continue

        try:
            length, fcs, checksum, single = parse_frame(buf, off)
        except ZstdFrameError as e:
            if not allow_resync:
                stats["parse_error"] = str(e)
                break
            nxt = buf.find(ZSTD_MAGIC, off + 1, min(off + max_resync_gap, len(buf)))
            if nxt < 0:
                stats["tearing"] = f"at {off}: {e}"
                stats["truncated_tail"] = len(buf) - off
                break
            stats["resyncs"].append({"from": off, "to": nxt, "kind": "bad_frame", "err": str(e)})
            off = nxt
            continue

        frame = Frame(
            index=idx,
            src_offset=off,
            src_length=length,
            decomp_offset=decomp_off,
            decomp_size=fcs,
            has_checksum=checksum,
            single_segment=single,
        )
        frames.append(frame)
        if fcs not in (-1, expected_frame_size):
            # 最后一帧可以短于 16 KiB；中间帧不该短
            stats["non_standard_sizes"].append({"index": idx, "size": fcs})

        # 解压偏移：若帧头声明了大小就用它，否则按常量推进
        step = fcs if fcs >= 0 else expected_frame_size
        decomp_off += step
        off += length
        idx += 1

    stats["frame_count"] = len(frames)
    stats["data_end"] = off
    stats["trailing_bytes"] = len(buf) - off
    stats["decompressed_total"] = decomp_off
    stats["tiling_exact"] = off == len(buf)
    return frames, stats


def verify_frames(buf: bytes, frames: list[Frame], limit: int = 8) -> list[dict]:
    """真正解压前 ``limit`` 帧 + 最后一帧，核对声明大小。

    只在需要交叉验证时调用（解压是有成本的）。
    """
    try:
        import zstandard  # noqa: F401
    except ImportError:
        return [{"error": "zstandard 未安装，无法验证"}]

    dctx = zstandard.ZstdDecompressor()
    results = []
    picks = list(frames[:limit])
    if len(frames) > limit:
        picks.append(frames[-1])
    for f in picks:
        raw = buf[f.src_offset : f.src_offset + f.src_length]
        rec = {"index": f.index, "src_length": f.src_length}
        try:
            out = dctx.decompress(raw, max_output_size=64 << 20)
            rec["decompressed"] = len(out)
            rec["declared"] = f.decomp_size
            rec["match"] = f.decomp_size in (-1, len(out))
            rec["first4"] = out[:4].hex()
        except Exception as e:  # noqa: BLE001
            rec["error"] = f"{type(e).__name__}: {e}"
        results.append(rec)
    return results


def write_index_binary(frames: list[Frame], path: str) -> int:
    """把帧索引写成紧凑二进制：每帧 20 B (decomp_off u64, src_off u64, src_len u32)。"""
    with open(path, "wb") as fh:
        for f in frames:
            fh.write(f.pack())
    return 20 * len(frames)
