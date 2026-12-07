"""QTSF 索引解析 —— 布局未知，因此用「候选布局 + 打分」推断。

已知（来自任务书 / 逆向文章片段）：
    * 记录只有三个字段：off / size / name
    * 名字形如 ``cod_models$weapons$weapon_1619_pkm.pak``

未知（必须从样本反推）：
    头部长度、magic 后有几个 u32、count 字段位置、
    off/size 是 u32 还是 u64、name 是 NUL 结尾还是长度前缀、有无 footer。

本模块不假设任何一种，而是枚举候选布局，逐一对记录做**语义校验**打分，
把全部候选的置信度都暴露出来，并明确标出「无法唯一确定」。
"""
from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field

QTSF_MAGIC = b"QTSF"

# 允许出现的扩展名（真实客户端主要是 .pak / .cpak）
KNOWN_EXTS = (".pak", ".cpak", ".bundle", ".asset", ".res", ".resS", ".bytes")

_PRINTABLE = re.compile(rb"^[ -~]{1,512}$")


class QtsfNotFound(ValueError):
    """数据流里没有 QTSF 魔数。"""


@dataclass
class QtsfRecord:
    off: int
    size: int
    name: str
    index: int = -1

    def as_dict(self) -> dict:
        return {"index": self.index, "off": self.off, "size": self.size, "name": self.name}


@dataclass
class QtsfIndex:
    records: list[QtsfRecord]
    layout: str
    confidence: float
    magic_offset: int
    header: dict
    candidates: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    unique: bool = True

    # ---- 便捷视图 ----
    @property
    def total_size(self) -> int:
        return sum(r.size for r in self.records)

    def by_extension(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.records:
            dot = r.name.rfind(".")
            ext = r.name[dot:].lower() if dot >= 0 else "<none>"
            out[ext] = out.get(ext, 0) + 1
        return dict(sorted(out.items(), key=lambda kv: -kv[1]))

    def filter_keywords(self, keywords: tuple[str, ...]) -> list[QtsfRecord]:
        kw = tuple(k.lower() for k in keywords)
        return [r for r in self.records if any(k in r.name.lower() for k in kw)]

    def summary(self) -> dict:
        return {
            "layout": self.layout,
            "confidence": round(self.confidence, 4),
            "count": len(self.records),
            "total_size": self.total_size,
            "magic_offset": self.magic_offset,
            "unique": self.unique,
            "by_extension": self.by_extension(),
            "notes": self.notes,
        }


# ------------------------------------------------------------------ 候选布局
@dataclass(frozen=True)
class _Layout:
    name: str
    off_fmt: str  # "<Q" / "<I"
    size_fmt: str
    name_mode: str  # "len16" / "len32" / "cstr"

    @property
    def off_size(self) -> int:
        return struct.calcsize(self.off_fmt) + struct.calcsize(self.size_fmt)


LAYOUTS = (
    _Layout("u64_u64_len16", "<Q", "<Q", "len16"),
    _Layout("u64_u64_cstr", "<Q", "<Q", "cstr"),
    _Layout("u64_u64_len32", "<Q", "<Q", "len32"),
    _Layout("u32_u32_len16", "<I", "<I", "len16"),
    _Layout("u32_u32_cstr", "<I", "<I", "cstr"),
    _Layout("u64_u32_len16", "<Q", "<I", "len16"),
    _Layout("u32_u64_len16", "<I", "<Q", "len16"),
)

# 头部候选：(version 字段起点相对 magic, count 字段起点相对 magic, 记录起点相对 magic)
HEADER_VARIANTS = (
    ("v@4 count@8 rec@12", 4, 8, 12),
    ("count@4 rec@8", None, 4, 8),
    ("v@4 count@8 rec@16", 4, 8, 16),
    ("v@4 count@12 rec@16", 4, 12, 16),
    ("v@8 count@12 rec@16", 8, 12, 16),
    ("rec@8(no count)", None, None, 8),
    ("rec@16(no count)", None, None, 16),
)


def _read_name(data: bytes, p: int, mode: str) -> tuple[str, int] | None:
    """读一个名字，返回 (name, next_pos) 或 None。"""
    n = len(data)
    if mode == "len16":
        if p + 2 > n:
            return None
        ln = struct.unpack_from("<H", data, p)[0]
        p += 2
        if ln == 0 or ln > 512 or p + ln > n:
            return None
        raw = data[p : p + ln]
        p += ln
    elif mode == "len32":
        if p + 4 > n:
            return None
        ln = struct.unpack_from("<I", data, p)[0]
        p += 4
        if ln == 0 or ln > 512 or p + ln > n:
            return None
        raw = data[p : p + ln]
        p += ln
    else:  # cstr
        end = data.find(b"\0", p, min(p + 513, n))
        if end < 0 or end == p:
            return None
        raw = data[p:end]
        p = end + 1
    if not _PRINTABLE.match(raw):
        return None
    try:
        return raw.decode("utf-8"), p
    except UnicodeDecodeError:
        return raw.decode("latin-1"), p


def _score(
    records: list[QtsfRecord], consumed: int, available: int, declared: int | None
) -> tuple[float, dict]:
    """对一组解析结果打分，返回 (0..1, 分项明细)。"""
    n = len(records)
    if n == 0:
        return 0.0, {"reason": "无记录"}

    named = sum(1 for r in records if r.name)
    ext_ok = sum(1 for r in records if r.name.lower().endswith(KNOWN_EXTS))
    dollar = sum(1 for r in records if "$" in r.name)
    mono = sum(1 for a, b in zip(records, records[1:]) if b.off >= a.off)
    nonoverlap = sum(
        1 for a, b in zip(records, records[1:]) if b.off >= a.off + a.size
    )
    size_ok = sum(1 for r in records if 0 < r.size <= (1 << 31))
    off_ok = sum(1 for r in records if 0 <= r.off <= (1 << 40))

    ratios = {
        "named": named / n,
        "ext_ok": ext_ok / n,
        "dollar_path": dollar / n,
        "monotonic": mono / max(1, n - 1),
        "non_overlap": nonoverlap / max(1, n - 1),
        "size_sane": size_ok / n,
        "off_sane": off_ok / n,
        "consumed": min(1.0, consumed / available) if available else 0.0,
        "count_honored": 1.0
        if (not declared or declared == n)
        else min(1.0, n / declared),
    }
    weights = {
        "named": 0.16,
        "ext_ok": 0.20,
        "dollar_path": 0.10,
        "monotonic": 0.14,
        "non_overlap": 0.14,
        "size_sane": 0.08,
        "off_sane": 0.04,
        "consumed": 0.06,
        "count_honored": 0.08,
    }
    total = sum(ratios[k] * weights[k] for k in weights)
    return total, {k: round(v, 4) for k, v in ratios.items()}


def _try_layout(
    data: bytes,
    magic_off: int,
    layout: _Layout,
    version_off: int | None,
    count_off: int | None,
    rec_off: int,
    *,
    max_records: int = 2_000_000,
) -> dict | None:
    start = magic_off + rec_off
    if start >= len(data):
        return None

    declared = None
    version = None
    if count_off is not None and magic_off + count_off + 4 <= len(data):
        declared = struct.unpack_from("<I", data, magic_off + count_off)[0]
        if not (0 < declared <= max_records):
            declared = None
    if version_off is not None and magic_off + version_off + 4 <= len(data):
        version = struct.unpack_from("<I", data, magic_off + version_off)[0]

    base = magic_off
    records: list[QtsfRecord] = []
    p = start
    limit = declared if declared else max_records
    while len(records) < limit and p + layout.off_size <= len(data):
        try:
            off = struct.unpack_from(layout.off_fmt, data, p)[0]
            size = struct.unpack_from(layout.size_fmt, data, p + struct.calcsize(layout.off_fmt))[0]
        except struct.error:
            break
        p += layout.off_size
        got = _read_name(data, p, layout.name_mode)
        if got is None:
            break
        name, p = got
        records.append(QtsfRecord(off=off, size=size, name=name, index=len(records)))

    if not records:
        return None
    consumed = p - base
    score, detail = _score(records, consumed, len(data) - base, declared)
    return {
        "layout": layout.name,
        "header": f"rec@{rec_off}",
        "rec_off": rec_off,
        "declared_count": declared,
        "version": version,
        "parsed": len(records),
        "consumed": consumed,
        "score": score,
        "detail": detail,
        "records": records,
    }


def parse_qtsf(data: bytes, *, magic: bytes = QTSF_MAGIC, min_confidence: float = 0.75) -> QtsfIndex:
    """在 ``data`` 中定位并解析 QTSF 索引，返回最佳布局及其置信度。

    Raises:
        QtsfNotFound: 没有魔数
        ValueError: 所有候选布局都远低于 ``min_confidence``
    """
    magic_off = data.find(magic)
    if magic_off < 0:
        raise QtsfNotFound("数据中未找到 QTSF 魔数")

    candidates: list[dict] = []
    for layout in LAYOUTS:
        for hname, voff, coff, roff in HEADER_VARIANTS:
            cand = _try_layout(data, magic_off, layout, voff, coff, roff)
            if cand is None:
                continue
            cand["header"] = hname
            candidates.append(cand)

    if not candidates:
        raise ValueError("QTSF 魔数存在，但没有任何候选布局能读出记录")

    candidates.sort(key=lambda c: (-c["score"], -c["parsed"]))
    best = candidates[0]
    second = candidates[1] if len(candidates) > 1 else None

    notes: list[str] = []
    unique = True
    if second and abs(best["score"] - second["score"]) < 0.02 and second["parsed"] == best["parsed"]:
        unique = False
        notes.append(
            f"两种布局得分接近（{best['layout']}/{best['header']} = {best['score']:.3f} vs "
            f"{second['layout']}/{second['header']} = {second['score']:.3f}），无法唯一确定"
        )
    if best["declared_count"] is not None and best["declared_count"] != best["parsed"]:
        notes.append(
            f"声明 count={best['declared_count']} 但只解析出 {best['parsed']} 条"
        )
    if best["score"] < min_confidence:
        notes.append(
            f"最佳置信度 {best['score']:.3f} < 阈值 {min_confidence}，需要人工介入"
        )

    idx = QtsfIndex(
        records=best["records"],
        layout=f"{best['layout']} / {best['header']}",
        confidence=best["score"],
        magic_offset=magic_off,
        header={
            "version": best["version"],
            "declared_count": best["declared_count"],
            "record_offset_in_stream": magic_off + best["rec_off"],
            "consumed": best["consumed"],
        },
        candidates=[
            {
                "layout": c["layout"],
                "header": c["header"],
                "parsed": c["parsed"],
                "declared_count": c["declared_count"],
                "score": round(c["score"], 4),
                "detail": c["detail"],
            }
            for c in candidates[:8]
        ],
        notes=notes,
        unique=unique,
    )
    if best["score"] < min_confidence:
        raise QtsfLowConfidence(idx)
    return idx


class QtsfLowConfidence(ValueError):
    """置信度不足，但已附带最佳候选（调用方应输出「需要人工介入」）。"""

    def __init__(self, index: QtsfIndex):
        super().__init__(
            f"QTSF 布局推断置信度仅 {index.confidence:.3f}，无法可靠使用"
        )
        self.index = index
