"""`.cpak` 逻辑卷重排分析器。

问题
----
QTSF 索引里记录的是 **逻辑** off/size（按索引顺序累加）。真实 `.cpak`
数据区里对象却是按另一种顺序摆放的（"顺序重排 + 轻量混淆"）。
把逻辑顺序当成物理顺序去切，切出来的字节就不是 UnityFS。

策略（关键设计）
----------------
**不猜规则，先用物理指纹把记录和位置配对，再回过头描述规则。**

每个对象都是 UnityFS bundle，它的头里自带一个 ``size`` i64 字段。
于是物理侧可以扫出所有 ``UnityFS`` 魔数位置，并读出各自声明的大小；
逻辑侧每个 QTSF 记录也带 size。用 ``size`` 做指纹配对，就能得到
「记录 i → 物理偏移 p」的映射 —— 这个映射**不需要事先知道重排规则**。

配对到手后再统计这个映射的形状（恒等 / 常偏移 / 逆序 / 块置换 / 步长交织），
把规则描述出来，并给出置信度。配对覆盖率不足时明确输出「需要人工介入」。

绝不伪造：没有配对成功就报告失败，不输出"提取成功"。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import unityfs

MAX_UNITYFS_SCAN = 1 << 31  # 2 GiB 上限，避免误伤超大流


@dataclass
class PhysicalObject:
    """流中被识别出的一个 UnityFS 对象。"""

    offset: int
    declared_size: int
    unity_version: str
    unity_revision: str
    bundle_version: int

    def as_dict(self) -> dict:
        return {
            "offset": self.offset,
            "declared_size": self.declared_size,
            "unity_version": self.unity_version,
            "unity_revision": self.unity_revision,
            "bundle_version": self.bundle_version,
        }


@dataclass
class Hypothesis:
    """一个重排假设及其置信度。"""

    name: str
    description: str
    confidence: float
    verified: int = 0
    total: int = 0
    params: dict = field(default_factory=dict)
    mapping: list[int | None] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def coverage(self) -> float:
        return self.verified / self.total if self.total else 0.0

    def as_dict(self, *, include_mapping: bool = False) -> dict:
        d = {
            "name": self.name,
            "description": self.description,
            "confidence": round(self.confidence, 4),
            "verified": self.verified,
            "total": self.total,
            "coverage": round(self.coverage, 4),
            "params": self.params,
            "notes": self.notes,
        }
        if include_mapping:
            d["mapping"] = self.mapping
        return d


@dataclass
class AnalysisReport:
    total_records: int
    unityfs_found: int
    hypotheses: list[Hypothesis]
    best: Hypothesis | None
    need_human: bool
    notes: list[str] = field(default_factory=list)
    scattered: list[PhysicalObject] = field(default_factory=list)
    rule: Hypothesis | None = None

    def as_dict(self) -> dict:
        return {
            "total_records": self.total_records,
            "unityfs_found": self.unityfs_found,
            "need_human": self.need_human,
            "notes": self.notes,
            "rule": self.rule.as_dict() if self.rule else None,
            "hypotheses": [h.as_dict() for h in self.hypotheses],
            "best": self.best.as_dict() if self.best else None,
        }


# ------------------------------------------------------------------ 物理扫描
def scan_unityfs_objects(stream: bytes, *, max_hits: int = 200_000) -> list[PhysicalObject]:
    """扫描流中所有 UnityFS 对象并读出其声明大小。"""
    out: list[PhysicalObject] = []
    magic = unityfs.UNITYFS_MAGIC
    p = 0
    n = min(len(stream), MAX_UNITYFS_SCAN)
    while len(out) < max_hits:
        i = stream.find(magic, p, n)
        if i < 0:
            break
        try:
            h = unityfs.parse_header(stream, i)
            if 0 < h.size <= len(stream) - i + (1 << 20):
                out.append(
                    PhysicalObject(
                        offset=i,
                        declared_size=h.size,
                        unity_version=h.unity_version,
                        unity_revision=h.unity_revision,
                        bundle_version=h.version,
                    )
                )
        except Exception:  # noqa: BLE001
            pass
        p = i + len(magic)
    return out


def _pair_by_size(
    records: list, physical: list[PhysicalObject]
) -> tuple[list[int | None], list[int]]:
    """按 declared_size 把记录配对到物理对象。

    Returns: (mapping, ambiguous_indices)
    """
    by_size: dict[int, list[int]] = {}
    for po in physical:
        by_size.setdefault(po.declared_size, []).append(po.offset)
    for v in by_size.values():
        v.sort()

    mapping: list[int | None] = [None] * len(records)
    ambiguous: list[int] = []
    used: dict[int, int] = {}  # size -> 已消耗个数
    for i, r in enumerate(records):
        cand = by_size.get(r.size)
        if not cand:
            continue
        k = used.get(r.size, 0)
        if k >= len(cand):
            continue
        # 同一 size 有多个候选时按出现顺序分配，并标记为歧义
        if len(cand) > 1:
            ambiguous.append(i)
        mapping[i] = cand[k]
        used[r.size] = k + 1
    return mapping, ambiguous


# ------------------------------------------------------------------ 规则刻画
def _characterize(
    records: list, mapping: list[int | None], base: int
) -> list[Hypothesis]:
    """根据已求得的映射，判断物理顺序相对逻辑顺序是哪种形状。"""
    paired = [(i, p) for i, p in enumerate(mapping) if p is not None]
    hyps: list[Hypothesis] = []
    if len(paired) < 2:
        return hyps

    # 逻辑顺序 = 记录下标顺序；物理顺序 = 按偏移排序后的名次
    phys_sorted = sorted(p for _, p in paired)
    rank = {p: r for r, p in enumerate(phys_sorted)}
    seq = [rank[p] for _, p in paired]  # 第 i 条记录落在物理第几名

    # H: 恒等
    ident = sum(1 for k, v in enumerate(seq) if v == k)
    hyps.append(
        Hypothesis(
            "identity",
            "物理顺序 == 索引顺序",
            ident / len(seq),
            ident,
            len(seq),
            params={"shift": paired[0][1] - records[paired[0][0]].off} if paired else {},
        )
    )

    # H: 逆序
    rev = sum(1 for k, v in enumerate(seq) if v == len(seq) - 1 - k)
    hyps.append(Hypothesis("reverse", "物理顺序是索引顺序的倒序", rev / len(seq), rev, len(seq)))

    # H: 常偏移（顺序相同，只是基准偏移不同）
    deltas = [p - records[i].off for i, p in paired]
    if deltas:
        d0 = deltas[0]
        same = sum(1 for d in deltas if d == d0)
        hyps.append(
            Hypothesis(
                "constant_shift",
                "物理偏移 = 逻辑偏移 + 常量",
                same / len(deltas),
                same,
                len(deltas),
                params={"shift": d0},
            )
        )

    # H: 循环移位
    for k in range(1, min(len(seq), 64)):
        hit = sum(1 for a, v in enumerate(seq) if v == (a + k) % len(seq))
        if hit / len(seq) > 0.6:
            hyps.append(
                Hypothesis("cyclic_shift", f"物理名次 = 逻辑下标 + {k} (mod n)",
                           hit / len(seq), hit, len(seq), params={"k": k})
            )
            break

    # H: 块置换 —— 按块大小 B 切分，看物理块序是否只是逻辑块序的置换
    cum = []
    acc = base
    for r in records:
        cum.append(acc)
        acc += r.size
    for B in (256, 512, 1024, 2048, 4096, 8192, 16384, 32768, 65536, 131072, 262144):
        logical_blocks = [c // B for c in cum]
        phys_blocks = [p // B for p in phys_sorted]
        # 至少要覆盖 2 个块，否则「块置换」恒真，是个假阳性
        if len(set(logical_blocks)) < 2:
            continue
        if sorted(logical_blocks[: len(phys_blocks)]) != sorted(phys_blocks):
            continue
        # 块序必须真的变了，否则就是 identity
        if logical_blocks[: len(phys_blocks)] == phys_blocks:
            continue
        hyps.append(
            Hypothesis(
                "block_permutation",
                f"以 {B} B 为块的置换（块序被打乱、块内不乱）",
                0.9,
                len(phys_blocks),
                len(phys_blocks),
                params={"block_size": B},
            )
        )
        break

    # H: 步长交织
    strides = []
    for a, b in zip(phys_sorted, phys_sorted[1:]):
        strides.append(b - a)
    if strides:
        common = max(set(strides), key=strides.count)
        frac = strides.count(common) / len(strides)
        if frac > 0.5:
            hyps.append(
                Hypothesis(
                    "stride_interleave",
                    f"物理对象以固定步长 {common} 排列",
                    frac,
                    strides.count(common),
                    len(strides),
                    params={"stride": common},
                )
            )

    hyps.sort(key=lambda h: -h.confidence)
    return hyps


# ------------------------------------------------------------------ 主入口
def analyze(
    records: list,
    stream: bytes,
    *,
    base_offset: int = 0,
    magic: bytes = b"UnityFS",
) -> AnalysisReport:
    """分析 records 相对 ``stream`` 的重排关系。

    Args:
        records: 带 ``off`` / ``size`` / ``name`` 的记录（QTSF 解析结果）
        stream: 逻辑解压流（或至少覆盖 .cpak 区域的切片）
        base_offset: records.off 相对于 stream 起点的基准偏移
    """
    recs = [r for r in records if r.size > 0]
    notes: list[str] = []
    physical = scan_unityfs_objects(stream)
    notes.append(f"物理侧扫描到 {len(physical)} 个 UnityFS 对象")

    hyps: list[Hypothesis] = []
    best: Hypothesis | None = None
    need_human = True

    if not physical:
        notes.append("流中没有 UnityFS 魔数 —— 可能该区域不是 bundle 区，或对象被压缩/加密")
        return AnalysisReport(len(recs), 0, [], None, True, notes)

    # --- 主假设：按 size 指纹配对（不依赖规则） ---
    mapping, ambiguous = _pair_by_size(recs, physical)
    verified = sum(1 for m in mapping if m is not None)
    coverage = verified / len(recs) if recs else 0.0

    size_hyp = Hypothesis(
        "size_fingerprint",
        "用 UnityFS 头里的 size 字段把记录与物理位置配对（规则无关）",
        confidence=coverage,
        verified=verified,
        total=len(recs),
        params={"ambiguous": len(ambiguous)},
        mapping=mapping,
        notes=[],
    )
    if ambiguous:
        size_hyp.notes.append(
            f"{len(ambiguous)} 条记录因存在同尺寸对象而无法唯一配对（已按出现顺序分配）"
        )
    if len(physical) > len(recs):
        size_hyp.notes.append(
            f"物理对象数 {len(physical)} 多于记录数 {len(recs)}："
            f"流中可能还包含其它 .cpak 卷的对象"
        )
    hyps.append(size_hyp)

    # --- 规则刻画 ---
    char = _characterize(recs, mapping, base_offset)
    hyps.extend(char)

    if coverage >= 0.999 and not ambiguous:
        best = size_hyp
        best.confidence = 0.99
        need_human = False
        notes.append("配对完整且无歧义 —— 可直接按映射提取，无需知道重排规则")
    elif coverage >= 0.95:
        best = max(char + [size_hyp], key=lambda h: h.confidence) if char else size_hyp
        if best is size_hyp:
            best.confidence = coverage
        need_human = False
        notes.append(
            f"配对覆盖率 {coverage:.1%}，可用；未配对记录需单独处理"
        )
    else:
        best = max(char, key=lambda h: h.confidence) if char else None
        need_human = True
        notes.append(
            f"size 指纹配对覆盖率仅 {coverage:.1%} —— 无法可靠重建物理顺序"
        )
        notes.append(
            "请提供：.cpak 区域的连续字节切片（例如某个 .cpak 卷的前 4 MiB）+ 对应 QTSF 记录，"
            "或告知重排规则（是否按固定块大小置换、块大小是多少）"
        )

    rule = max(char, key=lambda h: h.confidence) if char else None
    return AnalysisReport(
        total_records=len(recs),
        unityfs_found=len(physical),
        hypotheses=hyps,
        best=best,
        need_human=need_human,
        notes=notes,
        scattered=physical,
        rule=rule,
    )


def apply_mapping(records: list, mapping: list[int | None], stream: bytes,
                  *, base_offset: int = 0) -> list[dict]:
    """按映射把每个记录切成字节切片并做基本校验。"""
    out = []
    for i, r in enumerate(records):
        p = mapping[i] if i < len(mapping) else None
        entry = {"index": i, "name": r.name, "declared_size": r.size,
                 "physical_offset": p, "ok": False}
        if p is None:
            entry["error"] = "未配对"
            out.append(entry)
            continue
        blob = stream[p : p + r.size]
        entry["extracted_len"] = len(blob)
        if len(blob) != r.size:
            entry["error"] = f"切片长度 {len(blob)} != 声明 {r.size}"
        elif not blob.startswith(unityfs.UNITYFS_MAGIC):
            entry["error"] = "切片不以 UnityFS 开头"
        else:
            try:
                h = unityfs.parse_header(blob)
                entry["ok"] = h.size == r.size
                entry["unity_version"] = h.unity_version
                entry["unity_revision"] = h.unity_revision
                if not entry["ok"]:
                    entry["error"] = f"头部 size {h.size} != 记录 size {r.size}"
            except Exception as e:  # noqa: BLE001
                entry["error"] = f"{type(e).__name__}: {e}"
        out.append(entry)
    return out
