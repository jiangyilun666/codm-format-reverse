"""Unit tests for ``lib.glb_writer``.

Run with::

    .venv/Scripts/python.exe -m unittest tests.test_glb_writer -v

The tests deliberately implement a tiny GLB *reader* (container parsing plus
accessor decoding) instead of importing a glTF library, so they verify the
bytes that a real loader such as three.js ``GLTFLoader`` would consume.

A short ``TestHtmlBuilder`` block at the end also covers the self-contained
HTML wrapper from ``tools/glb_to_html.py`` (it is that tool's only test file).
"""

import base64
import json
import math
import re
import struct
import sys
import unittest
import zlib
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from lib.glb_writer import build_glb  # noqa: E402
from tools.glb_to_html import build_html  # noqa: E402

# --- GLB constants ---------------------------------------------------------
GLB_MAGIC = b"glTF"
JSON_CHUNK_TYPE = 0x4E4F534A
BIN_CHUNK_TYPE = 0x004E4942

# componentType -> (struct format char, item size)
COMPONENT_FORMATS = {5121: ("B", 1), 5123: ("H", 2), 5125: ("I", 4), 5126: ("f", 4)}
TYPE_COMPONENTS = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}


# ---------------------------------------------------------------------------
# Minimal GLB reader used by the assertions
# ---------------------------------------------------------------------------


def parse_glb(data):
    """Split a GLB container into header fields and chunks."""
    if len(data) < 12:
        raise AssertionError("GLB shorter than the 12 byte header")
    magic, version, length = struct.unpack_from("<4sII", data, 0)
    chunks = []
    offset = 12
    while offset < length:
        if offset + 8 > length:
            raise AssertionError("truncated chunk header at byte %d" % offset)
        chunk_length, chunk_type = struct.unpack_from("<II", data, offset)
        offset += 8
        payload = data[offset:offset + chunk_length]
        if len(payload) != chunk_length:
            raise AssertionError("chunk payload truncated")
        chunks.append({"type": chunk_type, "length": chunk_length, "payload": payload})
        offset += chunk_length
    return {"magic": magic, "version": version, "length": length, "chunks": chunks, "end": offset}


def gltf_json(glb):
    for chunk in glb["chunks"]:
        if chunk["type"] == JSON_CHUNK_TYPE:
            return json.loads(chunk["payload"].decode("utf-8"))
    raise AssertionError("no JSON chunk found")


def bin_payload(glb):
    for chunk in glb["chunks"]:
        if chunk["type"] == BIN_CHUNK_TYPE:
            return chunk["payload"]
    raise AssertionError("no BIN chunk found")


def read_accessor(gltf, binary, accessor_index):
    """Decode an accessor into a list of floats (SCALAR) or tuples."""
    accessor = gltf["accessors"][accessor_index]
    view = gltf["bufferViews"][accessor["bufferView"]]
    fmt_char, item_size = COMPONENT_FORMATS[accessor["componentType"]]
    components = TYPE_COMPONENTS[accessor["type"]]
    base = view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
    stride = view.get("byteStride") or item_size * components
    out = []
    for i in range(accessor["count"]):
        values = struct.unpack_from(
            "<" + fmt_char * components, binary, base + i * stride
        )
        out.append(values[0] if components == 1 else values)
    return out


def make_png(rgba=(220, 60, 60, 255), width=1, height=1):
    """Build a valid (uncompressed-ish) PNG in memory, without Pillow."""
    def chunk(tag, payload):
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)  # 8-bit RGBA
    rows = b""
    for _ in range(height):
        rows += b"\x00" + bytes(rgba) * width
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def make_quad():
    """Two triangles in the XY plane, facing +Z, with UVs."""
    return {
        "name": "quad",
        "positions": [
            -1.0, -1.0, 0.0,
             1.0, -1.0, 0.0,
             1.0,  1.0, 0.0,
            -1.0,  1.0, 0.0,
        ],
        "uvs": [0.0, 0.0, 1.0, 0.0, 1.0, 1.0, 0.0, 1.0],
        "indices": [0, 1, 2, 0, 2, 3],
    }


def make_cube(size=1.0, *, with_uvs=True, with_normals=False):
    """A unit cube with 24 vertices (4 per face) -> 12 triangles."""
    half = size * 0.5
    corners = [
        ((0.0, 0.0, 1.0), [(-half, -half, half), (half, -half, half), (half, half, half), (-half, half, half)]),
        ((0.0, 0.0, -1.0), [(half, -half, -half), (-half, -half, -half), (-half, half, -half), (half, half, -half)]),
        ((1.0, 0.0, 0.0), [(half, -half, half), (half, -half, -half), (half, half, -half), (half, half, half)]),
        ((-1.0, 0.0, 0.0), [(-half, -half, -half), (-half, -half, half), (-half, half, half), (-half, half, -half)]),
        ((0.0, 1.0, 0.0), [(-half, half, half), (half, half, half), (half, half, -half), (-half, half, -half)]),
        ((0.0, -1.0, 0.0), [(-half, -half, -half), (half, -half, -half), (half, -half, half), (-half, -half, half)]),
    ]
    positions = []
    normals = []
    uvs = []
    indices = []
    quad_uv = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
    for normal, face_corners in corners:
        base = len(positions) // 3
        for x, y, z in face_corners:
            positions.extend([x, y, z])
            normals.extend(normal)
        if with_uvs:
            for u, v in quad_uv:
                uvs.extend([u, v])
        indices.extend([base, base + 1, base + 2, base, base + 2, base + 3])

    mesh = {"name": "cube", "positions": positions, "indices": indices}
    if with_uvs:
        mesh["uvs"] = uvs
    if with_normals:
        mesh["normals"] = normals
    return mesh


def accessor_for(gltf, mesh_index, key):
    """Return (accessor index, accessor dict) for a primitive attribute."""
    primitive = gltf["meshes"][mesh_index]["primitives"][0]
    index = primitive["attributes"][key]
    return index, gltf["accessors"][index]


# ---------------------------------------------------------------------------
# Tests: container
# ---------------------------------------------------------------------------


class TestContainer(unittest.TestCase):
    def setUp(self):
        self.mesh = make_cube()
        self.glb_bytes = build_glb([self.mesh])
        self.glb = parse_glb(self.glb_bytes)
        self.gltf = gltf_json(self.glb)

    def test_header_magic_version_length(self):
        self.assertEqual(self.glb["magic"], GLB_MAGIC)
        self.assertEqual(self.glb["version"], 2)
        self.assertEqual(self.glb["length"], len(self.glb_bytes))
        self.assertEqual(self.glb["end"], len(self.glb_bytes))

    def test_chunk_order_and_alignment(self):
        types = [chunk["type"] for chunk in self.glb["chunks"]]
        self.assertEqual(types, [JSON_CHUNK_TYPE, BIN_CHUNK_TYPE])
        for chunk in self.glb["chunks"]:
            self.assertEqual(chunk["length"] % 4, 0, "chunk length must be 4 byte aligned")
        self.assertEqual(len(self.glb_bytes) % 4, 0)
        self.assertEqual(len(self.glb_bytes), self.glb["length"])

    def test_json_chunk_padded_with_spaces(self):
        payload = self.glb["chunks"][0]["payload"]
        stripped = payload.rstrip(b" ")
        padding = len(payload) - len(stripped)
        self.assertLessEqual(padding, 3)
        self.assertEqual(payload[len(stripped):], b" " * padding)
        json.loads(stripped.decode("utf-8"))  # still valid JSON

    def test_bin_chunk_padded_with_zeros(self):
        payload = self.glb["chunks"][1]["payload"]
        buffer_length = self.gltf["buffers"][0]["byteLength"]
        # byteLength is itself 4-byte aligned here, so the chunk equals the
        # buffer; any alignment padding after the last view must be zero.
        self.assertEqual(len(payload), buffer_length)
        end = max(view["byteOffset"] + view["byteLength"]
                  for view in self.gltf["bufferViews"])
        tail = payload[end:]
        self.assertLessEqual(len(tail), 3)
        self.assertEqual(tail, b"\x00" * len(tail))

    def test_asset_block(self):
        self.assertEqual(self.gltf["asset"]["version"], "2.0")
        self.assertEqual(self.gltf["asset"]["generator"], "codm_skin_viewer")

    def test_custom_asset_and_scene_names(self):
        gltf = gltf_json(parse_glb(build_glb([self.mesh], name="my scene", generator="unit-test")))
        self.assertEqual(gltf["asset"]["generator"], "unit-test")
        self.assertEqual(gltf["scenes"][0]["name"], "my scene")

    def test_scene_graph_points_at_nodes(self):
        self.assertEqual(self.gltf["scene"], 0)
        self.assertEqual(len(self.gltf["scenes"]), 1)
        self.assertEqual(self.gltf["scenes"][0]["nodes"], [0])
        self.assertEqual(len(self.gltf["nodes"]), 1)
        node = self.gltf["nodes"][0]
        self.assertEqual(node["mesh"], 0)
        self.assertEqual(self.gltf["meshes"][0]["name"], "cube")
        self.assertEqual(self.gltf["meshes"][0]["primitives"][0]["mode"], 4)

    def test_position_accessor_has_min_max(self):
        _, accessor = accessor_for(self.gltf, 0, "POSITION")
        self.assertEqual(accessor["type"], "VEC3")
        self.assertEqual(accessor["componentType"], 5126)
        self.assertEqual(len(accessor["min"]), 3)
        self.assertEqual(len(accessor["max"]), 3)
        for low, high in zip(accessor["min"], accessor["max"]):
            self.assertLessEqual(low, high)
        # The cube is centered on the origin with half extent 0.5.
        self.assertEqual(accessor["min"], [-0.5, -0.5, -0.5])
        self.assertEqual(accessor["max"], [0.5, 0.5, 0.5])

    def test_min_max_are_exact_for_stored_float32(self):
        # Use values that are not exactly representable in float32.
        mesh = {
            "name": "odd",
            "positions": [0.1, -0.2, 0.3, 0.7000001, 0.4, -0.5555555, 0.2, 0.9, 0.1234567],
            "indices": [0, 1, 2],
        }
        glb = parse_glb(build_glb([mesh]))
        gltf = gltf_json(glb)
        binary = bin_payload(glb)
        _, accessor = accessor_for(gltf, 0, "POSITION")
        stored = read_accessor(gltf, binary, 0)
        for axis in range(3):
            column = [vector[axis] for vector in stored]
            self.assertEqual(accessor["min"][axis], min(column))
            self.assertEqual(accessor["max"][axis], max(column))

    def test_buffer_view_offsets_are_aligned(self):
        for view in self.gltf["bufferViews"]:
            self.assertEqual(view["byteOffset"] % 4, 0)
            self.assertGreater(view["byteLength"], 0)
            self.assertEqual(view["buffer"], 0)
        for accessor in self.gltf["accessors"]:
            self.assertEqual(accessor.get("byteOffset", 0) % 4, 0)
            self.assertIn(accessor["bufferView"], range(len(self.gltf["bufferViews"])))

    def test_attribute_views_are_tightly_sized(self):
        vertex_count = len(self.mesh["positions"]) // 3
        _, position_accessor = accessor_for(self.gltf, 0, "POSITION")
        position_view = self.gltf["bufferViews"][position_accessor["bufferView"]]
        self.assertEqual(position_view["byteLength"], vertex_count * 3 * 4)
        self.assertEqual(position_view["target"], 34962)

        primitive = self.gltf["meshes"][0]["primitives"][0]
        index_accessor = self.gltf["accessors"][primitive["indices"]]
        index_view = self.gltf["bufferViews"][index_accessor["bufferView"]]
        self.assertEqual(index_view["byteLength"], len(self.mesh["indices"]) * 2)
        self.assertEqual(index_view["target"], 34963)

    def test_empty_mesh_list_produces_valid_container(self):
        glb = parse_glb(build_glb([]))
        self.assertEqual(glb["magic"], GLB_MAGIC)
        self.assertEqual(glb["length"], len(build_glb([])))
        types = [chunk["type"] for chunk in glb["chunks"]]
        self.assertEqual(types, [JSON_CHUNK_TYPE])  # no BIN chunk without geometry
        gltf = gltf_json(glb)
        self.assertEqual(gltf["scenes"][0]["nodes"], [])


# ---------------------------------------------------------------------------
# Tests: geometry round trip
# ---------------------------------------------------------------------------


class TestGeometry(unittest.TestCase):
    def test_quad_round_trip(self):
        mesh = make_quad()
        glb = parse_glb(build_glb([mesh]))
        gltf = gltf_json(glb)
        binary = bin_payload(glb)

        primitive = gltf["meshes"][0]["primitives"][0]
        self.assertEqual(set(primitive["attributes"]), {"POSITION", "NORMAL", "TEXCOORD_0"})

        position_index, position_accessor = accessor_for(gltf, 0, "POSITION")
        self.assertEqual(position_accessor["count"], 4)

        positions = read_accessor(gltf, binary, position_index)
        flat = [value for vector in positions for value in vector]
        for got, want in zip(flat, mesh["positions"]):
            self.assertAlmostEqual(got, want, places=6)

        uv_index, uv_accessor = accessor_for(gltf, 0, "TEXCOORD_0")
        self.assertEqual(uv_accessor["count"], 4)
        self.assertEqual(uv_accessor["type"], "VEC2")
        uvs = read_accessor(gltf, binary, uv_index)
        flat_uvs = [value for pair in uvs for value in pair]
        for got, want in zip(flat_uvs, mesh["uvs"]):
            self.assertAlmostEqual(got, want, places=6)

        index_accessor = gltf["accessors"][primitive["indices"]]
        self.assertEqual(index_accessor["count"], 6)
        self.assertEqual(index_accessor["componentType"], 5123)
        self.assertEqual(read_accessor(gltf, binary, primitive["indices"]), mesh["indices"])

    def test_index_component_choice(self):
        # 24 vertices -> unsigned short
        gltf = gltf_json(parse_glb(build_glb([make_cube()])))
        primitive = gltf["meshes"][0]["primitives"][0]
        self.assertEqual(gltf["accessors"][primitive["indices"]]["componentType"], 5123)

    def test_indices_use_unsigned_int_above_65535(self):
        vertex_count = 65537
        positions = [0.0] * (vertex_count * 3)
        # Give the three referenced vertices distinct coordinates.
        positions[65536 * 3 + 0] = 1.0
        mesh = {"name": "big", "positions": positions, "indices": [0, 1, 65536]}
        glb = parse_glb(build_glb([mesh]))
        gltf = gltf_json(glb)
        binary = bin_payload(glb)

        primitive = gltf["meshes"][0]["primitives"][0]
        index_accessor = gltf["accessors"][primitive["indices"]]
        self.assertEqual(index_accessor["componentType"], 5125, "must use UNSIGNED_INT")
        self.assertEqual(index_accessor["count"], 3)
        self.assertEqual(read_accessor(gltf, binary, primitive["indices"]), [0, 1, 65536])

        position_accessor = gltf["accessors"][primitive["attributes"]["POSITION"]]
        self.assertEqual(position_accessor["count"], vertex_count)
        self.assertEqual(position_accessor["min"], [0.0, 0.0, 0.0])
        self.assertEqual(position_accessor["max"], [1.0, 0.0, 0.0])

        index_view = gltf["bufferViews"][index_accessor["bufferView"]]
        self.assertEqual(index_view["byteLength"], 3 * 4)

    def test_unsigned_short_boundary_at_65535(self):
        vertex_count = 65536
        mesh = {
            "name": "boundary",
            "positions": [0.0] * (vertex_count * 3),
            "indices": [0, 1, 65535],
        }
        gltf = gltf_json(parse_glb(build_glb([mesh])))
        primitive = gltf["meshes"][0]["primitives"][0]
        self.assertEqual(gltf["accessors"][primitive["indices"]]["componentType"], 5123)

    def test_multiple_meshes(self):
        cube = make_cube()
        quad = make_quad()
        glb = parse_glb(build_glb([cube, quad], name="two"))
        gltf = gltf_json(glb)
        self.assertEqual(len(gltf["meshes"]), 2)
        self.assertEqual(len(gltf["nodes"]), 2)
        self.assertEqual(gltf["scenes"][0]["nodes"], [0, 1])
        self.assertEqual(gltf["nodes"][1]["mesh"], 1)
        # Every mesh keeps its own accessors/views (one per attribute + indices).
        expected = 0
        for entry in gltf["meshes"]:
            primitive = entry["primitives"][0]
            expected += len(primitive["attributes"]) + 1
        self.assertEqual(len(gltf["accessors"]), expected)
        self.assertEqual(len(gltf["bufferViews"]), len(gltf["accessors"]))


# ---------------------------------------------------------------------------
# Tests: normals
# ---------------------------------------------------------------------------


class TestNormals(unittest.TestCase):
    def test_synthesized_normals_are_unit_and_planar(self):
        mesh = make_quad()  # no normals given
        glb = parse_glb(build_glb([mesh]))
        gltf = gltf_json(glb)
        binary = bin_payload(glb)

        normal_index, normal_accessor = accessor_for(gltf, 0, "NORMAL")
        self.assertEqual(normal_accessor["count"], 4)
        normals = read_accessor(gltf, binary, normal_index)
        for nx, ny, nz in normals:
            self.assertAlmostEqual(nx, 0.0, places=6)
            self.assertAlmostEqual(ny, 0.0, places=6)
            self.assertAlmostEqual(nz, 1.0, places=6)
            self.assertAlmostEqual(
                math.sqrt(nx * nx + ny * ny + nz * nz), 1.0, places=5
            )

    def test_synthesized_normals_for_cube_faces(self):
        mesh = make_cube()  # per-face vertices, no normals supplied
        glb = parse_glb(build_glb([mesh]))
        gltf = gltf_json(glb)
        binary = bin_payload(glb)
        normal_index, _ = accessor_for(gltf, 0, "NORMAL")
        normals = read_accessor(gltf, binary, normal_index)
        self.assertEqual(len(normals), 24)
        for vector in normals:
            self.assertAlmostEqual(len(vector), 3)
            self.assertAlmostEqual(
                math.sqrt(sum(component * component for component in vector)), 1.0, places=5
            )
        # The +Z face is the first four vertices.
        for vector in normals[:4]:
            self.assertAlmostEqual(vector[2], 1.0, places=5)

    def test_provided_normals_are_normalized(self):
        mesh = make_quad()
        mesh["normals"] = [0.0, 0.0, 5.0] * 4  # not unit length
        glb = parse_glb(build_glb([mesh]))
        gltf = gltf_json(glb)
        binary = bin_payload(glb)
        normal_index, _ = accessor_for(gltf, 0, "NORMAL")
        for nx, ny, nz in read_accessor(gltf, binary, normal_index):
            self.assertAlmostEqual(nx, 0.0, places=6)
            self.assertAlmostEqual(ny, 0.0, places=6)
            self.assertAlmostEqual(nz, 1.0, places=6)

    def test_degenerate_normals_fall_back_to_positive_z(self):
        mesh = {
            "name": "degenerate",
            "positions": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "indices": [0, 1, 2],
        }
        glb = parse_glb(build_glb([mesh]))
        gltf = gltf_json(glb)
        binary = bin_payload(glb)
        normal_index, _ = accessor_for(gltf, 0, "NORMAL")
        for vector in read_accessor(gltf, binary, normal_index):
            self.assertEqual(tuple(vector), (0.0, 0.0, 1.0))


# ---------------------------------------------------------------------------
# Tests: textures / materials / UVs
# ---------------------------------------------------------------------------


class TestTexturesAndMaterials(unittest.TestCase):
    def test_uvs_synthesized_when_texture_present(self):
        png = make_png()
        mesh = make_cube(with_uvs=False)
        mesh["material"] = {"baseColorTexture": png}
        glb = parse_glb(build_glb([mesh]))
        gltf = gltf_json(glb)
        binary = bin_payload(glb)

        self.assertIn("TEXCOORD_0", gltf["meshes"][0]["primitives"][0]["attributes"])
        uv_index, uv_accessor = accessor_for(gltf, 0, "TEXCOORD_0")
        self.assertEqual(uv_accessor["count"], 24)
        self.assertEqual(uv_accessor["type"], "VEC2")
        for pair in read_accessor(gltf, binary, uv_index):
            self.assertEqual(tuple(pair), (0.0, 0.0))

        # Texture plumbing
        self.assertEqual(len(gltf["images"]), 1)
        image = gltf["images"][0]
        self.assertEqual(image["mimeType"], "image/png")
        image_view = gltf["bufferViews"][image["bufferView"]]
        self.assertEqual(image_view["byteLength"], len(png))
        offset = image_view["byteOffset"]
        self.assertEqual(binary[offset:offset + len(png)], png)
        self.assertNotIn("target", image_view)

        self.assertEqual(len(gltf["textures"]), 1)
        texture = gltf["textures"][0]
        self.assertEqual(texture["source"], 0)
        self.assertEqual(texture["sampler"], 0)
        sampler = gltf["samplers"][0]
        self.assertEqual(sampler["magFilter"], 9729)
        self.assertEqual(sampler["minFilter"], 9987)
        self.assertEqual(sampler["wrapS"], 10497)
        self.assertEqual(sampler["wrapT"], 10497)

        material = gltf["materials"][0]
        self.assertEqual(material["pbrMetallicRoughness"]["baseColorTexture"]["index"], 0)
        self.assertNotIn("alphaMode", material.get("extensions", {}))
        self.assertEqual(material["alphaMode"], "OPAQUE")

    def test_no_texture_no_texcoord(self):
        mesh = make_cube(with_uvs=False)
        gltf = gltf_json(parse_glb(build_glb([mesh])))
        self.assertNotIn("TEXCOORD_0", gltf["meshes"][0]["primitives"][0]["attributes"])
        self.assertNotIn("images", gltf)
        self.assertNotIn("materials", gltf)

    def test_material_defaults_and_overrides(self):
        mesh = make_quad()
        mesh["material"] = {
            "baseColorFactor": [0.2, 0.4, 0.6],
            "metallicFactor": 0.25,
            "roughnessFactor": 0.35,
            "doubleSided": False,
            "alphaMode": "BLEND",
        }
        gltf = gltf_json(parse_glb(build_glb([mesh])))
        material = gltf["materials"][0]
        pbr = material["pbrMetallicRoughness"]
        self.assertEqual(pbr["baseColorFactor"], [0.2, 0.4, 0.6, 1.0])
        self.assertAlmostEqual(pbr["metallicFactor"], 0.25)
        self.assertAlmostEqual(pbr["roughnessFactor"], 0.35)
        self.assertFalse(material["doubleSided"])
        self.assertEqual(material["alphaMode"], "BLEND")

    def test_material_defaults_when_mostly_empty(self):
        mesh = make_quad()
        mesh["material"] = {}
        gltf = gltf_json(parse_glb(build_glb([mesh])))
        # An empty material dict is treated as "no material override".
        self.assertNotIn("materials", gltf)
        self.assertNotIn("material", gltf["meshes"][0]["primitives"][0])

    def test_material_alpha_mask_cutoff(self):
        mesh = make_quad()
        mesh["material"] = {"alphaMode": "MASK", "alphaCutoff": 0.25}
        gltf = gltf_json(parse_glb(build_glb([mesh])))
        material = gltf["materials"][0]
        self.assertEqual(material["alphaMode"], "MASK")
        self.assertAlmostEqual(material["alphaCutoff"], 0.25)

    def test_jpeg_texture_is_tagged_correctly(self):
        mesh = make_quad()
        mesh["material"] = {"baseColorTexture": b"\xff\xd8\xff\xe0" + b"\x00" * 16}
        gltf = gltf_json(parse_glb(build_glb([mesh])))
        self.assertEqual(gltf["images"][0]["mimeType"], "image/jpeg")


# ---------------------------------------------------------------------------
# Tests: validation errors
# ---------------------------------------------------------------------------


class TestValidation(unittest.TestCase):
    def test_positions_length_not_multiple_of_three(self):
        with self.assertRaisesRegex(ValueError, "multiple of 3"):
            build_glb([{"positions": [0.0, 0.0], "indices": [0, 1, 2]}])

    def test_indices_length_not_multiple_of_three(self):
        with self.assertRaisesRegex(ValueError, "multiple of 3"):
            build_glb([{"positions": [0.0] * 9, "indices": [0, 1]}])

    def test_index_out_of_range(self):
        with self.assertRaisesRegex(ValueError, "out of range"):
            build_glb([{"positions": [0.0] * 9, "indices": [0, 1, 3]}])

    def test_negative_index(self):
        with self.assertRaisesRegex(ValueError, "out of range"):
            build_glb([{"positions": [0.0] * 9, "indices": [0, 1, -1]}])

    def test_non_integer_index(self):
        with self.assertRaisesRegex(ValueError, "must be an integer"):
            build_glb([{"positions": [0.0] * 9, "indices": [0, 1, 1.5]}])

    def test_uv_length_mismatch(self):
        mesh = make_quad()
        mesh["uvs"] = [0.0, 0.0, 1.0, 1.0]  # 2 pairs for 4 vertices
        with self.assertRaisesRegex(ValueError, "uvs"):
            build_glb([mesh])

    def test_normal_length_mismatch(self):
        mesh = make_quad()
        mesh["normals"] = [0.0, 0.0, 1.0]  # 1 vector for 4 vertices
        with self.assertRaisesRegex(ValueError, "normals"):
            build_glb([mesh])

    def test_missing_positions(self):
        with self.assertRaisesRegex(ValueError, "positions is required"):
            build_glb([{"indices": [0, 1, 2]}])

    def test_missing_indices(self):
        with self.assertRaisesRegex(ValueError, "indices is required"):
            build_glb([{"positions": [0.0] * 9}])

    def test_empty_positions(self):
        with self.assertRaisesRegex(ValueError, "positions is empty"):
            build_glb([{"positions": [], "indices": []}])

    def test_non_finite_position(self):
        with self.assertRaisesRegex(ValueError, "finite"):
            build_glb([{"positions": [0.0, 0.0, float("nan")], "indices": [0, 0, 0]}])

    def test_position_outside_float32_range(self):
        with self.assertRaisesRegex(ValueError, "float32"):
            build_glb([{"positions": [0.0, 0.0, 1e40], "indices": [0, 0, 0]}])

    def test_mesh_entry_not_a_dict(self):
        with self.assertRaisesRegex(ValueError, "must be a dict"):
            build_glb([["not a dict"]])

    def test_meshes_is_a_single_dict(self):
        with self.assertRaisesRegex(ValueError, "not a single dict"):
            build_glb({"positions": [0.0] * 9, "indices": [0, 1, 2]})

    def test_bad_alpha_mode(self):
        mesh = make_quad()
        mesh["material"] = {"alphaMode": "TRANSLUCENT"}
        with self.assertRaisesRegex(ValueError, "alphaMode"):
            build_glb([mesh])

    def test_bad_texture_bytes(self):
        mesh = make_quad()
        mesh["material"] = {"baseColorTexture": b"not an image"}
        with self.assertRaisesRegex(ValueError, "PNG or JPEG"):
            build_glb([mesh])


class TestHtmlBuilder(unittest.TestCase):
    """Regression cover for the single-file HTML viewer wrapper."""

    def setUp(self):
        self.glb_bytes = build_glb([make_cube()], name="demo")
        self.html = build_html(self.glb_bytes, "预览标题", subtitle="副标题")

    def test_embeds_the_glb_as_base64(self):
        self.assertIn("data:application/octet-stream;base64,", self.html)
        match = re.search(r"data:application/octet-stream;base64,([A-Za-z0-9+/=]+)", self.html)
        self.assertIsNotNone(match)
        self.assertEqual(base64.b64decode(match.group(1)), self.glb_bytes)

    def test_uses_three_loader_and_controls(self):
        self.assertIn("GLTFLoader", self.html)
        self.assertIn("OrbitControls", self.html)
        self.assertIn("SRGBColorSpace", self.html)
        self.assertIn("enableDamping", self.html)

    def test_pins_a_real_three_version_via_import_map(self):
        self.assertIn('<script type="importmap">', self.html)
        self.assertIn(
            "https://unpkg.com/three@0.170.0/build/three.module.js", self.html
        )
        self.assertIn("https://unpkg.com/three@0.170.0/examples/jsm/", self.html)

    def test_offline_fallback_is_present(self):
        # The styled notice, the dynamic import wrapper and the timeout guard.
        self.assertIn("three.js CDN 不可用 — 离线", self.html)
        self.assertIn("<noscript>", self.html)
        self.assertIn("showNotice", self.html)
        self.assertIn('await import("three")', self.html)

    def test_references_no_local_files(self):
        refs = re.findall(
            r'(?:src|href)\s*=\s*["\'](?!https?:|data:|#)([^"\']+)["\']', self.html
        )
        self.assertEqual(refs, [])

    def test_escapes_title_and_subtitle(self):
        html = build_html(
            self.glb_bytes,
            '<b>标题 & "引号"</b>',
            subtitle="<script>alert(1)</script>",
        )
        self.assertNotIn("<b>标题", html)
        self.assertIn("&lt;b&gt;", html)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_leaves_no_unresolved_template_tokens(self):
        for token in ("$TITLE", "$SUBTITLE", "$GLB_B64", "$THREE_MODULE",
                      "$THREE_ADDONS", "$THREE_VERSION", "$TIMEOUT_MS"):
            self.assertNotIn(token, self.html)

    def test_output_is_valid_utf8_with_charset(self):
        self.assertIn('<meta charset="utf-8">', self.html)
        self.html.encode("utf-8")

    def test_rejects_non_glb_payload(self):
        with self.assertRaisesRegex(ValueError, "not a GLB"):
            build_html(b"hello world, definitely not a glb", "x")

    def test_rejects_short_payload(self):
        with self.assertRaisesRegex(ValueError, "too short"):
            build_html(b"glTF", "x")

    def test_rejects_non_bytes(self):
        with self.assertRaisesRegex(ValueError, "must be bytes"):
            build_html("not bytes", "x")


if __name__ == "__main__":
    unittest.main(verbosity=2)
