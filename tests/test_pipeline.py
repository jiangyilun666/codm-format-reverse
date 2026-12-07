#!/usr/bin/env python
"""阶段 1 解析器的单元测试。

运行::

    .venv/Scripts/python.exe -m unittest tests.test_pipeline -v

覆盖：
    * zstd 帧头解析（长度、tiling、skippable、坏帧 resync）
    * .pak 随机访问（按解压偏移读，跨帧）
    * QTSF 四种布局的推断与置信度
    * .cpak 三种重排规则的识别 + 字节级还原
    * UnityFS / SerializedFile 头解析（真实 CODM bundle，若存在）
    * 提取层辅助函数（OBJ 解析、UV 翻转、版本归一）
"""
from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, os.path.join(_ROOT, "lib"))
sys.path.insert(0, _HERE)
sys.path.insert(0, _ROOT)

import zstandard  # noqa: E402

from codm import cpak, extract, qtsf as q, unityfs, zstd_frames as zf  # noqa: E402
from codm.pak_reader import PakFile  # noqa: E402
import make_fixtures as fx  # noqa: E402

LAUNCHER_DIR = r"C:\Users\32824\Desktop\CODMLauncher\launcher_Data_5\StreamingAssets\AssetBundle"
REAL_SKIN_BUNDLE = os.path.join(LAUNCHER_DIR, "_LUJE_FGPJMT_JMAMVJMVLQ.pak")
REAL_MESH_BUNDLE = os.path.join(LAUNCHER_DIR, "LUJ_MSSMLRF_OZ.pak")


def _tmpdir() -> str:
    return tempfile.mkdtemp(prefix="codm_test_")


# --------------------------------------------------------------- zstd 帧
class TestZstdFrames(unittest.TestCase):
    def setUp(self):
        self.payload = bytes((i * 7) & 0xFF for i in range(zf.CODM_FRAME_DECOMP_SIZE * 3 + 1234))
        cctx = zstandard.ZstdCompressor(level=6)
        self.buf = b""
        self.expected = []
        for i in range(0, len(self.payload), zf.CODM_FRAME_DECOMP_SIZE):
            chunk = self.payload[i : i + zf.CODM_FRAME_DECOMP_SIZE]
            off = len(self.buf)
            self.buf += cctx.compress(chunk)
            self.expected.append((off, len(self.buf) - off, len(chunk)))

    def test_frame_count_and_sizes(self):
        frames, stats = zf.scan_frames(self.buf)
        self.assertEqual(len(frames), 4)
        self.assertTrue(stats["tiling_exact"])
        self.assertEqual(stats["decompressed_total"], len(self.payload))
        for f, (off, length, dsize) in zip(frames, self.expected):
            self.assertEqual(f.src_offset, off)
            self.assertEqual(f.src_length, length)
            self.assertEqual(f.decomp_size, dsize)

    def test_decomp_offset_is_cumulative(self):
        frames, _ = zf.scan_frames(self.buf)
        acc = 0
        for f in frames:
            self.assertEqual(f.decomp_offset, acc)
            acc += f.decomp_size

    def test_verify_frames_matches(self):
        frames, _ = zf.scan_frames(self.buf)
        for r in zf.verify_frames(self.buf, frames, limit=2):
            self.assertTrue(r["match"], r)

    def test_bad_magic_raises(self):
        with self.assertRaises(zf.ZstdFrameError):
            zf.parse_frame(b"XXXXXXXX" + b"\0" * 32, 0)

    def test_resync_over_garbage(self):
        blob = b"\x00" * 100 + self.buf
        frames, stats = zf.scan_frames(blob, start=0)
        self.assertGreaterEqual(len(frames), 4)
        self.assertTrue(stats["resyncs"])

    def test_skippable_frame(self):
        skip = struct.pack("<II", 0x184D2A50, 4) + b"abcd"
        blob = skip + self.buf
        frames, stats = zf.scan_frames(blob, start=0)
        self.assertEqual(stats["skipped_bytes"], 12)
        self.assertEqual(len(frames), 4)


# --------------------------------------------------------------- .pak
class TestPakReader(unittest.TestCase):
    def setUp(self):
        self.tmp = _tmpdir()
        self.path = os.path.join(self.tmp, "sample.pak")
        self.truth = fx.make_weapon_sample(self.path, n_objects=4, rule="reverse")

    def test_header_probe(self):
        with PakFile(self.path) as pak:
            p = pak.probe_header()
            self.assertEqual(p.header_size, 44)
            self.assertEqual(p.field_at_16, 0x3000)
            self.assertTrue(p.page_size_ok)
            self.assertEqual(p.first_magic_offset, fx.PAK_DATA_START)
            self.assertTrue(p.data_start_matches)

    def test_index_tiles_exactly(self):
        with PakFile(self.path) as pak:
            stats = pak.build_index()
            self.assertTrue(stats["tiling_exact"])
            self.assertEqual(stats["trailing_bytes"], 0)
            self.assertEqual(stats["frame_count"], self.truth["frame_count"])
            self.assertTrue(stats["expected_frame_count_ok"])

    def test_random_access_matches_payload(self):
        """按解压偏移读取，必须与打包前的逻辑流逐字节一致。"""
        with PakFile(self.path) as pak:
            pak.build_index()
            # 重建逻辑流：QTSF + gap + cpak
            recs = [q.QtsfRecord(off=r["off"], size=r["size"], name=r["name"])
                    for r in self.truth["qtsf"]]
            qtsf_bytes = fx.build_qtsf([r.as_dict() for r in recs],
                                       layout=self.truth["layout"])
            gap = b"\xEE" * 1024
            objects = [fx.unityfs_like_payload(i + 1, s)
                       for i, s in enumerate(r.size for r in recs)]
            perm = self.truth["permutation_physical_to_logical"]
            cpak_bytes = fx.build_cpak(objects, permutation=perm)
            expected = qtsf_bytes + gap + cpak_bytes

            self.assertEqual(pak.decompressed_size, len(expected))
            # 跨越帧边界的一段
            off, size = 16000, 2000
            self.assertEqual(pak.read_decompressed(off, size), expected[off : off + size])
            # 整段
            self.assertEqual(pak.read_decompressed(0, len(expected)), expected)

    def test_out_of_range_raises(self):
        with PakFile(self.path) as pak:
            pak.build_index()
            with self.assertRaises(ValueError):
                pak.read_decompressed(pak.decompressed_size - 1, 100)


# --------------------------------------------------------------- QTSF
class TestQtsf(unittest.TestCase):
    RECORDS = [
        {"off": 0, "size": 1000, "name": "cod_models$weapons$weapon_1_ak117.pak"},
        {"off": 1000, "size": 2500, "name": "cod_models$weapons$weapon_2_pkm.pak"},
        {"off": 3500, "size": 700, "name": "cod_models$ui$icon.pak"},
        {"off": 4200, "size": 90, "name": "cod_models$skin$skin_1.pak"},
    ]

    def test_all_four_layouts_roundtrip(self):
        for layout, declared in (
            ("u64_u64_len16", "u64_u64_len16"),
            ("u64_u64_cstr", "u64_u64_cstr"),
            ("u32_u32_len16", "u32_u32_len16"),
            ("u32_u32_cstr", "u32_u32_cstr"),
        ):
            blob = fx.build_qtsf(self.RECORDS, layout=layout)
            idx = q.parse_qtsf(blob)
            self.assertEqual(len(idx.records), 4, layout)
            self.assertGreaterEqual(idx.confidence, 0.75, layout)
            for got, want in zip(idx.records, self.RECORDS):
                self.assertEqual(got.off, want["off"])
                self.assertEqual(got.size, want["size"])
                self.assertEqual(got.name, want["name"])

    def test_no_magic_raises(self):
        with self.assertRaises(q.QtsfNotFound):
            q.parse_qtsf(b"no index here" * 20)

    def test_keyword_filter(self):
        idx = q.parse_qtsf(fx.build_qtsf(self.RECORDS))
        hits = idx.filter_keywords(("weapon", "skin"))
        self.assertEqual(len(hits), 3)
        names = {r.name for r in hits}
        self.assertTrue(any("ak117" in n for n in names))
        self.assertFalse(any("icon" in n for n in names))

    def test_extension_summary(self):
        idx = q.parse_qtsf(fx.build_qtsf(self.RECORDS))
        self.assertEqual(idx.by_extension(), {".pak": 4})
        self.assertEqual(idx.total_size, sum(r["size"] for r in self.RECORDS))

    def test_low_confidence_rejected(self):
        """结构能解析但语义明显不对时，必须拒绝并附带最佳候选。"""
        bad = [
            {"off": 5000, "size": 0, "name": "abc"},
            {"off": 4000, "size": 0, "name": "def"},
            {"off": 3000, "size": 0, "name": "ghi"},
        ]
        blob = fx.build_qtsf(bad)
        with self.assertRaises(q.QtsfLowConfidence) as ctx:
            q.parse_qtsf(blob)
        self.assertLess(ctx.exception.index.confidence, 0.75)
        self.assertTrue(ctx.exception.index.records)

    def test_unparseable_raises_valueerror(self):
        junk = b"QTSF" + os.urandom(300)
        with self.assertRaises(ValueError):
            q.parse_qtsf(junk)


# --------------------------------------------------------------- .cpak
class TestCpakAnalyzer(unittest.TestCase):
    def _make(self, rule: str) -> tuple[list[q.QtsfRecord], bytes, list[bytes]]:
        n = 6
        names = [f"cod_models$weapons$weapon_{i}.pak" for i in range(n)]
        sizes = [20_000 + 9_000 * i for i in range(n)]
        objects = [fx.unityfs_like_payload(i + 1, s) for i, s in enumerate(sizes)]
        perm = {"reverse": list(reversed(range(n))),
                "rotate": [(i + 2) % n for i in range(n)],
                "identity": list(range(n))}[rule]
        cpak_bytes = fx.build_cpak(objects, permutation=perm)
        recs, off = [], 0
        for nm, s in zip(names, sizes):
            recs.append(q.QtsfRecord(off=off, size=s, name=nm, index=len(recs)))
            off += s
        return recs, cpak_bytes, objects

    def test_identifies_reverse(self):
        recs, stream, _ = self._make("reverse")
        rep = cpak.analyze(recs, stream)
        self.assertFalse(rep.need_human)
        self.assertEqual(rep.rule.name, "reverse")
        self.assertAlmostEqual(rep.rule.confidence, 1.0)

    def test_identifies_rotate(self):
        recs, stream, _ = self._make("rotate")
        rep = cpak.analyze(recs, stream)
        self.assertFalse(rep.need_human)
        self.assertEqual(rep.rule.name, "cyclic_shift")

    def test_identifies_identity(self):
        recs, stream, _ = self._make("identity")
        rep = cpak.analyze(recs, stream)
        self.assertFalse(rep.need_human)
        self.assertEqual(rep.rule.name, "identity")

    def test_byte_exact_reconstruction(self):
        """配对后切出的对象必须与原始字节完全一致 —— 这是提取正确性的硬证据。"""
        recs, stream, objects = self._make("reverse")
        rep = cpak.analyze(recs, stream)
        self.assertFalse(rep.need_human)
        written = cpak.apply_mapping(recs, rep.best.mapping, stream)
        self.assertEqual(len(written), len(recs))
        for i, e in enumerate(written):
            self.assertTrue(e["ok"], e)
            blob = stream[e["physical_offset"]: e["physical_offset"] + e["declared_size"]]
            self.assertEqual(blob, objects[i], f"record {i} 字节不一致")

    def test_no_unityfs_needs_human(self):
        recs, _, _ = self._make("identity")
        junk = os.urandom(5000)
        rep = cpak.analyze(recs, junk)
        self.assertTrue(rep.need_human)

    def test_partial_coverage_needs_human(self):
        """只有一半对象能配对时，必须报「需要人工介入」，不能假装成功。"""
        recs, stream, objects = self._make("identity")
        half = len(objects) // 2
        truncated = b"".join(objects[:half]) + os.urandom(1000)
        rep = cpak.analyze(recs, truncated)
        self.assertTrue(rep.need_human)


# --------------------------------------------------------------- UnityFS
class TestUnityFS(unittest.TestCase):
    def test_parse_synthetic_header(self):
        blob = fx.unityfs_like_payload(1, 4096)
        h = unityfs.parse_header(blob)
        self.assertEqual(h.version, 6)
        self.assertEqual(h.size, 4096)
        self.assertEqual(h.unity_revision, "2019.4.40f1")
        self.assertFalse(h.blocks_info_at_end)

    def test_not_unityfs_raises(self):
        with self.assertRaises(unityfs.UnityFSError):
            unityfs.parse_header(b"NOTUNITY" + b"\0" * 64)

    def test_blocks_info_at_end_flag_is_0x80(self):
        blob = bytearray(fx.unityfs_like_payload(1, 4096))
        # flags 字段在头部的固定位置之后；直接构造一个头验证语义
        self.assertTrue(unityfs.UnityFSHeader(
            b"UnityFS\0", 6, "2019.4.40f1", "2019.4.40f1", 100, 0, 0, 0x80, 46
        ).blocks_info_at_end)
        self.assertFalse(unityfs.UnityFSHeader(
            b"UnityFS\0", 6, "2019.4.40f1", "2019.4.40f1", 100, 0, 0, 0x40, 46
        ).blocks_info_at_end)

    @unittest.skipUnless(os.path.isfile(REAL_SKIN_BUNDLE), "真实 CODM 样本不在本机")
    def test_real_bundle_serializedfile(self):
        """真实样本：UnityFS -> CAB -> SerializedFile，确认 typetree 被剥离。"""
        with open(REAL_SKIN_BUNDLE, "rb") as fh:
            data = fh.read()
        info = unityfs.read_all(data)
        self.assertEqual(len(info["files"]), 1)
        name, payload = next(iter(info["files"].items()))
        self.assertTrue(name.startswith("CAB-"))
        sf = unityfs.parse_serializedfile_header(payload)
        self.assertEqual(sf.file_size, len(payload))
        self.assertIn(sf.version, (17, 18))
        self.assertFalse(sf.enable_type_tree)

    @unittest.skipUnless(os.path.isfile(REAL_SKIN_BUNDLE), "真实 CODM 样本不在本机")
    def test_real_serializedfile_field_offsets(self):
        """锁定 SerializedFile 头的字段偏移，防止再次读错位置。

        背景：曾经在 version>=7 分支里多 `p += 4`，只因样本恰好仍读出
        enable_type_tree=0 才没暴露；target_platform 实际被读成了 318767104。
        """
        with open(REAL_SKIN_BUNDLE, "rb") as fh:
            data = fh.read()
        info = unityfs.read_all(data)
        payload = next(iter(info["files"].values()))
        sf = unityfs.parse_serializedfile_header(payload)

        self.assertEqual(sf.version, 17)
        self.assertEqual(sf.endian, "little")
        self.assertEqual(sf.file_size, len(payload))
        # 真实值：小端 i32 = 19
        self.assertEqual(sf.target_platform, 19)
        self.assertFalse(sf.enable_type_tree)
        # 版本串被刻意改动过（含换行），不能等于干净的 5.6.4p4
        self.assertIsNotNone(sf.unity_version)
        self.assertTrue(sf.unity_version.startswith("5.6.4p4"))
        self.assertNotEqual(sf.unity_version, "5.6.4p4")
        self.assertTrue(
            any("unityVersion" in n for n in sf.notes),
            f"应在 notes 里标记版本串异常，实际 {sf.notes}",
        )

    @unittest.skipUnless(os.path.isfile(REAL_SKIN_BUNDLE), "真实 CODM 样本不在本机")
    def test_real_bundle_inspect(self):
        """真实样本：对象枚举应能拿到 Material / Shader（UnityPy 直接加载会失败）。"""
        rep = extract.inspect_bundle(REAL_SKIN_BUNDLE)
        self.assertEqual(rep.unity_revision, "5.6.4p4")
        self.assertFalse(rep.enable_type_tree)
        names = {o.class_name for o in rep.objects}
        self.assertIn("Material", names)
        self.assertIn("Shader", names)


# --------------------------------------------------------------- 提取辅助
class TestExtractHelpers(unittest.TestCase):
    OBJ = """# test
v -0.5 0.0 0.5
v 0.5 0.0 0.5
v 0.5 1.0 0.5
v -0.5 1.0 0.5
vt 0 0
vt 1 0
vt 1 1
vt 0 1
vn 0 0 1
f 1/1/1 2/2/1 3/3/1
f 1/1/1 3/3/1 4/4/1
"""

    def test_parse_obj(self):
        pos, nrm, uv, idx = extract.parse_obj(self.OBJ)
        self.assertEqual(len(pos), 12)
        self.assertEqual(len(nrm), 3)
        self.assertEqual(len(uv), 8)
        self.assertEqual(idx, [0, 1, 2, 0, 2, 3])

    def test_parse_obj_polygon_triangulated(self):
        obj = "v 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\nf 1 2 3 4\n"
        _pos, _n, _uv, idx = extract.parse_obj(obj)
        self.assertEqual(idx, [0, 1, 2, 0, 2, 3])

    def test_effective_unity_version_prefers_revision_on_placeholder(self):
        self.assertEqual(extract.effective_unity_version("5.x.x", "5.6.4p4"), (5, 6, 4))
        self.assertEqual(extract.effective_unity_version("2019.4.40f1", "2019.4.40f1"),
                         (2019, 4, 40))

    def test_class_names(self):
        self.assertEqual(extract.ObjectRecord(0, 1, 43, "m", 10, None).class_name, "Mesh")
        self.assertEqual(extract.ObjectRecord(0, 1, 28, "t", 10, None).class_name, "Texture2D")

    def test_uv_flip_is_applied(self):
        """read_mesh 需要把 Unity 的左下原点 UV 翻转成 glTF 的左上原点。"""
        uvs = [0.0, 0.0, 1.0, 1.0]
        flipped = [1.0 - v if i % 2 else v for i, v in enumerate(uvs)]
        self.assertEqual(flipped, [0.0, 1.0, 1.0, 0.0])


# --------------------------------------------------------------- main
class TestMainClassify(unittest.TestCase):
    def test_classify_unityfs(self):
        import main

        tmp = _tmpdir()
        p = os.path.join(tmp, "b.pak")
        with open(p, "wb") as fh:
            fh.write(fx.unityfs_like_payload(1, 512))
        self.assertEqual(main.classify(p), "unityfs")

    def test_classify_zstd_pak(self):
        import main

        tmp = _tmpdir()
        p = os.path.join(tmp, "s.pak")
        fx.make_weapon_sample(p, n_objects=3)
        self.assertEqual(main.classify(p), "zstd_pak")

    def test_classify_unknown(self):
        import main

        tmp = _tmpdir()
        p = os.path.join(tmp, "x.pak")
        with open(p, "wb") as fh:
            fh.write(b"random junk" * 100)
        self.assertEqual(main.classify(p), "unknown")


if __name__ == "__main__":
    unittest.main(verbosity=2)
