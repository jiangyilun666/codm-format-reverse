"""glTF 2.0 binary (.glb) writer used by codm_skin_viewer.

No third-party dependency is required: only the Python standard library is
used.  When numpy happens to be importable it is used as an optional
accelerator for the face-normal accumulation pass, but the module behaves
identically (same output) without it.

Typical use::

    from lib.glb_writer import build_glb

    data = build_glb([
        {
            "name": "Tube001",
            "positions": [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0],
            "indices": [0, 1, 2],
            "material": {"roughnessFactor": 0.6},
        }
    ])
    with open("out/tube.glb", "wb") as fh:
        fh.write(data)

Container layout produced here (glTF 2.0, GLB):

    header (12 bytes): magic 'glTF' | version 2 | total byte length
    chunk 0: JSON, spaces (0x20) as padding to a 4 byte boundary
    chunk 1: BIN,  zero bytes (0x00) as padding to a 4 byte boundary

Every attribute lives in its own bufferView/accessor, every byteOffset is a
multiple of four, and POSITION accessors always carry the required min/max
arrays (computed from the float32 values that are actually written, so the
bounds are exact and never exclude a stored value).
"""

from __future__ import annotations

import array
import json
import math
import struct
import sys

try:  # optional accelerator only -- the writer must work without numpy
    import numpy as _np  # type: ignore
except Exception:  # pragma: no cover - numpy is optional
    _np = None

__all__ = ["build_glb"]


# ---------------------------------------------------------------------------
# Constants (glTF 2.0 enums / GLB chunk types)
# ---------------------------------------------------------------------------

_GLB_MAGIC = b"glTF"
_GLB_VERSION = 2

_CHUNK_TYPE_JSON = 0x4E4F534A  # 'JSON'
_CHUNK_TYPE_BIN = 0x004E4942  # 'BIN\0'

_COMPONENT_TYPE_FLOAT = 5126
_COMPONENT_TYPE_USHORT = 5123
_COMPONENT_TYPE_UINT = 5125

_TARGET_ARRAY_BUFFER = 34962
_TARGET_ELEMENT_ARRAY_BUFFER = 34963

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"

_ALPHA_MODES = ("OPAQUE", "MASK", "BLEND")

# Largest finite float32; anything beyond this cannot be stored in a VEC3/UV
# accessor and would make array.array('f') raise OverflowError instead of a
# readable ValueError.
_FLOAT32_MAX = 3.4028234663852886e38


# ---------------------------------------------------------------------------
# Small numeric / packing helpers
# ---------------------------------------------------------------------------


def _pack_f32(values):
    """Pack a flat sequence of floats as little-endian float32 bytes."""
    arr = array.array("f", values)
    if arr.itemsize != 4:  # pragma: no cover - exotic platform guard
        return struct.pack("<%df" % len(values), *[float(v) for v in values])
    if sys.byteorder != "little":  # pragma: no cover - big endian hosts
        arr.byteswap()
    return arr.tobytes()


def _f32_bounds(values):
    """Return (min3, max3) using the float32-rounded positions."""
    arr = array.array("f", values)
    xs = arr[0::3]
    ys = arr[1::3]
    zs = arr[2::3]
    return [min(xs), min(ys), min(zs)], [max(xs), max(ys), max(zs)]


def _pack_uint16(values):
    arr = array.array("H", values)
    if arr.itemsize != 2:  # pragma: no cover - exotic platform guard
        return struct.pack("<%dH" % len(values), *values)
    if sys.byteorder != "little":  # pragma: no cover
        arr.byteswap()
    return arr.tobytes()


def _pack_uint32(values):
    arr = array.array("I", values)
    if arr.itemsize != 4:  # pragma: no cover - exotic platform guard
        return struct.pack("<%dI" % len(values), *values)
    if sys.byteorder != "little":  # pragma: no cover
        arr.byteswap()
    return arr.tobytes()


def _numbers(values, label):
    """Coerce a flat sequence to a list of finite floats."""
    if values is None:
        raise ValueError("%s is required" % label)
    if isinstance(values, (str, bytes, bytearray, memoryview)):
        raise ValueError("%s must be a sequence of numbers, not %s"
                         % (label, type(values).__name__))
    if _np is not None and isinstance(values, _np.ndarray):
        values = values.reshape(-1).tolist()
    try:
        out = [float(v) for v in values]
    except (TypeError, ValueError) as exc:
        raise ValueError("%s must contain only numbers (%s)" % (label, exc)) from exc
    for pos, value in enumerate(out):
        if not math.isfinite(value):
            raise ValueError("%s[%d] is not a finite number (%r)" % (label, pos, value))
        if abs(value) > _FLOAT32_MAX:
            raise ValueError("%s[%d] is outside the float32 range (%r)"
                             % (label, pos, value))
    return out


def _indices(values, label, vertex_count):
    """Coerce a flat sequence to a list of in-range non-negative ints."""
    if values is None:
        raise ValueError("%s is required" % label)
    if isinstance(values, (str, bytes, bytearray, memoryview)):
        raise ValueError("%s must be a sequence of integers, not %s"
                         % (label, type(values).__name__))
    if _np is not None and isinstance(values, _np.ndarray):
        values = values.reshape(-1).tolist()
    try:
        raw = list(values)
    except TypeError as exc:
        raise ValueError("%s must be a sequence of integers (%s)" % (label, exc)) from exc
    out = []
    for pos, item in enumerate(raw):
        if isinstance(item, bool):
            raise ValueError("%s[%d] must be an integer, got bool" % (label, pos))
        try:
            ivalue = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError("%s[%d] must be an integer, got %r"
                             % (label, pos, item)) from exc
        if ivalue != item:
            raise ValueError("%s[%d] must be an integer, got %r" % (label, pos, item))
        if ivalue < 0 or ivalue >= vertex_count:
            raise ValueError(
                "%s[%d] = %d is out of range for %d vertices (valid range 0..%d)"
                % (label, pos, ivalue, vertex_count, vertex_count - 1)
            )
        out.append(ivalue)
    return out


def _clamp01(value, label):
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("%s must be a number, got %r" % (label, value)) from exc
    if not math.isfinite(number):
        raise ValueError("%s must be a finite number, got %r" % (label, value))
    return 0.0 if number < 0.0 else 1.0 if number > 1.0 else number


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------


def _accumulate_face_normals(positions, indices, vertex_count):
    """Area weighted accumulation of triangle normals into vertices."""
    if _np is not None:
        points = _np.asarray(positions, dtype=_np.float64).reshape(-1, 3)
        faces = _np.asarray(indices, dtype=_np.int64).reshape(-1, 3)
        v0 = points[faces[:, 0]]
        v1 = points[faces[:, 1]]
        v2 = points[faces[:, 2]]
        face_normals = _np.cross(v1 - v0, v2 - v0)
        accumulated = _np.zeros((vertex_count, 3), dtype=_np.float64)
        flat = faces.reshape(-1)
        for axis in range(3):
            accumulated[:, axis] = _np.bincount(
                flat,
                weights=_np.repeat(face_normals[:, axis], 3),
                minlength=vertex_count,
            )
        return accumulated.reshape(-1).tolist()

    accumulated = [0.0] * (vertex_count * 3)
    for tri in range(len(indices) // 3):
        i0 = indices[tri * 3]
        i1 = indices[tri * 3 + 1]
        i2 = indices[tri * 3 + 2]

        ax, ay, az = positions[i0 * 3], positions[i0 * 3 + 1], positions[i0 * 3 + 2]
        bx, by, bz = positions[i1 * 3], positions[i1 * 3 + 1], positions[i1 * 3 + 2]
        cx, cy, cz = positions[i2 * 3], positions[i2 * 3 + 1], positions[i2 * 3 + 2]

        ux, uy, uz = bx - ax, by - ay, bz - az
        vx, vy, vz = cx - ax, cy - ay, cz - az

        nx = uy * vz - uz * vy
        ny = uz * vx - ux * vz
        nz = ux * vy - uy * vx

        for vertex in (i0, i1, i2):
            base = vertex * 3
            accumulated[base] += nx
            accumulated[base + 1] += ny
            accumulated[base + 2] += nz
    return accumulated


def _normalize_flat(vectors, vertex_count, fallback=(0.0, 0.0, 1.0)):
    """Normalize a flat VEC3 list; degenerate vectors get the fallback."""
    if _np is not None:
        data = _np.asarray(vectors, dtype=_np.float64).reshape(-1, 3)
        lengths = _np.sqrt(_np.einsum("ij,ij->i", data, data))
        out = _np.zeros_like(data)
        good = lengths > 1e-12
        out[good] = data[good] / lengths[good, None]
        if not bool(good.all()):
            out[~good] = fallback
        return out.reshape(-1).tolist()

    out = [0.0] * (vertex_count * 3)
    fx, fy, fz = fallback
    for index in range(vertex_count):
        base = index * 3
        x, y, z = vectors[base], vectors[base + 1], vectors[base + 2]
        length = math.sqrt(x * x + y * y + z * z)
        if length > 1e-12:
            out[base] = x / length
            out[base + 1] = y / length
            out[base + 2] = z / length
        else:
            out[base] = fx
            out[base + 1] = fy
            out[base + 2] = fz
    return out


def _sniff_image_mime(payload):
    if payload.startswith(_PNG_MAGIC):
        return "image/png"
    if payload.startswith(_JPEG_MAGIC):
        return "image/jpeg"
    raise ValueError(
        "baseColorTexture must be PNG or JPEG bytes (got %d bytes starting with %r)"
        % (len(payload), payload[:8])
    )


def _coerce_texture(payload, label):
    if payload is None:
        return None
    if isinstance(payload, memoryview):
        payload = payload.tobytes()
    elif isinstance(payload, bytearray):
        payload = bytes(payload)
    elif isinstance(payload, (list, tuple)):
        try:
            payload = bytes(payload)
        except (TypeError, ValueError) as exc:
            raise ValueError("%s must be raw image bytes (%s)" % (label, exc)) from exc
    if not isinstance(payload, bytes):
        raise ValueError("%s must be raw image bytes, got %s"
                         % (label, type(payload).__name__))
    if not payload:
        raise ValueError("%s is empty" % label)
    return payload


# ---------------------------------------------------------------------------
# Buffer builder
# ---------------------------------------------------------------------------


class _BufferBuilder:
    """Accumulates one binary buffer plus the matching glTF views/accessors."""

    def __init__(self):
        self.bin = bytearray()
        self.buffer_views = []
        self.accessors = []

    def add_view(self, payload, target=None):
        # Align the start of the view; trailing data is aligned here as well so
        # the next view is aligned too (the last alignment pad is redundant but
        # harmless: buffer.byteLength may be up to 3 bytes shorter than the
        # padded BIN chunk, which is exactly the layout glTF expects).
        while len(self.bin) % 4:
            self.bin.append(0x00)
        offset = len(self.bin)
        self.bin.extend(payload)
        length = len(payload)
        view = {"buffer": 0, "byteOffset": offset, "byteLength": length}
        if target is not None:
            view["target"] = target
        self.buffer_views.append(view)
        while len(self.bin) % 4:
            self.bin.append(0x00)
        return len(self.buffer_views) - 1

    def add_accessor(self, view_index, component_type, count, accessor_type, bounds=None):
        accessor = {
            "bufferView": view_index,
            "componentType": component_type,
            "count": count,
            "type": accessor_type,
        }
        if bounds is not None:
            minimum, maximum = bounds
            accessor["min"] = [float(v) for v in minimum]
            accessor["max"] = [float(v) for v in maximum]
        self.accessors.append(accessor)
        return len(self.accessors) - 1


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_glb(meshes, *, name="asset", generator="codm_skin_viewer"):
    """Build a complete GLB (glTF 2.0 binary) byte string.

    Parameters
    ----------
    meshes:
        Iterable of mesh dictionaries, each with the keys ``positions``
        (flat xyz floats), ``indices`` (flat triangle indices), and the
        optional keys ``name``, ``normals``, ``uvs`` and ``material``.
    name:
        Scene name stored on the glTF scene.
    generator:
        Value written to ``asset.generator``.

    Returns
    -------
    bytes
        The whole GLB container.  Raises ``ValueError`` with a readable
        message when the input is inconsistent.
    """
    if meshes is None:
        raise ValueError("meshes must be an iterable of mesh dicts, got None")
    if isinstance(meshes, dict):
        raise ValueError("meshes must be an iterable of mesh dicts, not a single dict")
    try:
        mesh_list = list(meshes)
    except TypeError as exc:
        raise ValueError("meshes must be an iterable of mesh dicts (%s)" % exc) from exc

    builder = _BufferBuilder()
    gltf_meshes = []
    gltf_nodes = []
    gltf_materials = []
    gltf_textures = []
    gltf_images = []
    gltf_samplers = []
    sampler_index = None

    scene_min = [math.inf] * 3
    scene_max = [-math.inf] * 3

    for mesh_index, entry in enumerate(mesh_list):
        if not isinstance(entry, dict):
            raise ValueError("mesh[%d] must be a dict, got %s"
                             % (mesh_index, type(entry).__name__))

        raw_name = entry.get("name")
        mesh_name = str(raw_name) if raw_name is not None else "mesh_%d" % mesh_index
        label = "mesh[%d] %r" % (mesh_index, mesh_name)

        positions = _numbers(entry.get("positions"), label + " positions")
        if not positions:
            raise ValueError("%s positions is empty" % label)
        if len(positions) % 3:
            raise ValueError("%s positions length %d is not a multiple of 3"
                             % (label, len(positions)))
        vertex_count = len(positions) // 3

        indices = _indices(entry.get("indices"), label + " indices", vertex_count)
        if not indices:
            raise ValueError("%s indices is empty" % label)
        if len(indices) % 3:
            raise ValueError("%s indices length %d is not a multiple of 3 (triangles required)"
                             % (label, len(indices)))

        # --- material -----------------------------------------------------
        material_cfg = entry.get("material")
        if material_cfg is None:
            material_cfg = {}
        elif not isinstance(material_cfg, dict):
            raise ValueError("%s material must be a dict, got %s"
                             % (label, type(material_cfg).__name__))

        texture_bytes = _coerce_texture(
            material_cfg.get("baseColorTexture"), label + " material.baseColorTexture"
        )

        # --- normals ------------------------------------------------------
        raw_normals = entry.get("normals")
        if raw_normals is None:
            normals = _normalize_flat(
                _accumulate_face_normals(positions, indices, vertex_count), vertex_count
            )
        else:
            normals = _numbers(raw_normals, label + " normals")
            if len(normals) != vertex_count * 3:
                raise ValueError(
                    "%s normals length %d does not match %d vertices (expected %d)"
                    % (label, len(normals), vertex_count, vertex_count * 3)
                )
            normals = _normalize_flat(normals, vertex_count)

        # --- uvs ----------------------------------------------------------
        raw_uvs = entry.get("uvs")
        if raw_uvs is None:
            # A texture without texture coordinates would sample texel (0, 0)
            # for every fragment; synthesizing zeros keeps the texture bound
            # (and lets the viewer at least show a flat colour) instead of
            # leaving TEXCOORD_0 dangling.
            uvs = [0.0] * (vertex_count * 2) if texture_bytes is not None else None
        else:
            uvs = _numbers(raw_uvs, label + " uvs")
            if len(uvs) != vertex_count * 2:
                raise ValueError(
                    "%s uvs length %d does not match %d vertices (expected %d)"
                    % (label, len(uvs), vertex_count, vertex_count * 2)
                )

        # --- attributes ---------------------------------------------------
        attributes = {}

        position_bytes = _pack_f32(positions)
        position_bounds = _f32_bounds(positions)
        position_view = builder.add_view(position_bytes, _TARGET_ARRAY_BUFFER)
        attributes["POSITION"] = builder.add_accessor(
            position_view, _COMPONENT_TYPE_FLOAT, vertex_count, "VEC3", position_bounds
        )

        normal_bytes = _pack_f32(normals)
        normal_view = builder.add_view(normal_bytes, _TARGET_ARRAY_BUFFER)
        attributes["NORMAL"] = builder.add_accessor(
            normal_view, _COMPONENT_TYPE_FLOAT, vertex_count, "VEC3"
        )

        if uvs is not None:
            uv_bytes = _pack_f32(uvs)
            uv_view = builder.add_view(uv_bytes, _TARGET_ARRAY_BUFFER)
            attributes["TEXCOORD_0"] = builder.add_accessor(
                uv_view, _COMPONENT_TYPE_FLOAT, vertex_count, "VEC2"
            )

        # --- indices ------------------------------------------------------
        max_index = max(indices)
        if max_index <= 0xFFFF:
            index_component = _COMPONENT_TYPE_USHORT
            index_bytes = _pack_uint16(indices)
        else:
            index_component = _COMPONENT_TYPE_UINT
            index_bytes = _pack_uint32(indices)
        index_view = builder.add_view(index_bytes, _TARGET_ELEMENT_ARRAY_BUFFER)
        index_accessor = builder.add_accessor(
            index_view, index_component, len(indices), "SCALAR"
        )

        # --- material / texture ------------------------------------------
        material_index = None
        if material_cfg or texture_bytes is not None:
            pbr = {}
            base_color = material_cfg.get("baseColorFactor", [1.0, 1.0, 1.0, 1.0])
            if base_color is not None:
                if isinstance(base_color, (str, bytes, bytearray)):
                    raise ValueError("%s material.baseColorFactor must be a list of numbers"
                                     % label)
                color = list(base_color)
                if len(color) == 3:
                    color.append(1.0)
                if len(color) != 4:
                    raise ValueError(
                        "%s material.baseColorFactor must have 3 or 4 components, got %d"
                        % (label, len(color))
                    )
                pbr["baseColorFactor"] = [
                    _clamp01(value, label + " material.baseColorFactor") for value in color
                ]

            if texture_bytes is not None:
                mime = _sniff_image_mime(texture_bytes)
                image_view = builder.add_view(texture_bytes)
                gltf_images.append({"bufferView": image_view, "mimeType": mime})
                if sampler_index is None:
                    sampler_index = len(gltf_samplers)
                    gltf_samplers.append({
                        "magFilter": 9729,   # LINEAR
                        "minFilter": 9987,   # LINEAR_MIPMAP_LINEAR
                        "wrapS": 10497,      # REPEAT
                        "wrapT": 10497,      # REPEAT
                    })
                gltf_textures.append({
                    "sampler": sampler_index,
                    "source": len(gltf_images) - 1,
                })
                pbr["baseColorTexture"] = {"index": len(gltf_textures) - 1}

            pbr["metallicFactor"] = _clamp01(
                material_cfg.get("metallicFactor", 0.0), label + " material.metallicFactor"
            )
            pbr["roughnessFactor"] = _clamp01(
                material_cfg.get("roughnessFactor", 0.8), label + " material.roughnessFactor"
            )

            alpha_mode = material_cfg.get("alphaMode", "OPAQUE")
            if alpha_mode is None:
                alpha_mode = "OPAQUE"
            alpha_mode = str(alpha_mode).upper()
            if alpha_mode not in _ALPHA_MODES:
                raise ValueError("%s material.alphaMode must be one of %s, got %r"
                                 % (label, ", ".join(_ALPHA_MODES), alpha_mode))

            material = {
                "name": mesh_name,
                "pbrMetallicRoughness": pbr,
                "doubleSided": bool(material_cfg.get("doubleSided", True)),
                "alphaMode": alpha_mode,
            }
            if alpha_mode == "MASK":
                material["alphaCutoff"] = _clamp01(
                    material_cfg.get("alphaCutoff", 0.5), label + " material.alphaCutoff"
                )
            gltf_materials.append(material)
            material_index = len(gltf_materials) - 1

        primitive = {"attributes": attributes, "indices": index_accessor, "mode": 4}
        if material_index is not None:
            primitive["material"] = material_index

        gltf_meshes.append({"name": mesh_name, "primitives": [primitive]})
        gltf_nodes.append({"name": mesh_name, "mesh": len(gltf_meshes) - 1})

        for axis in range(3):
            scene_min[axis] = min(scene_min[axis], position_bounds[0][axis])
            scene_max[axis] = max(scene_max[axis], position_bounds[1][axis])

    # --- center the scene on the origin (viewer friendly) -----------------
    if gltf_nodes:
        center = [(scene_min[axis] + scene_max[axis]) * 0.5 for axis in range(3)]
        if any(abs(value) > 1e-9 for value in center):
            translation = [-center[0], -center[1], -center[2]]
            translation = [0.0 if value == 0 else value for value in translation]
            for node in gltf_nodes:
                node["translation"] = list(translation)

    # --- assemble the document -------------------------------------------
    gltf = {
        "asset": {"version": "2.0", "generator": str(generator)},
        "scene": 0,
        "scenes": [{"name": str(name), "nodes": list(range(len(gltf_nodes)))}],
        "nodes": gltf_nodes,
    }
    if gltf_meshes:
        gltf["meshes"] = gltf_meshes
    if gltf_materials:
        gltf["materials"] = gltf_materials
    if gltf_textures:
        gltf["textures"] = gltf_textures
    if gltf_images:
        gltf["images"] = gltf_images
    if gltf_samplers:
        gltf["samplers"] = gltf_samplers
    if builder.accessors:
        gltf["accessors"] = builder.accessors
    if builder.buffer_views:
        gltf["bufferViews"] = builder.buffer_views
        gltf["buffers"] = [{"byteLength": len(builder.bin)}]

    # --- JSON chunk -------------------------------------------------------
    json_bytes = json.dumps(gltf, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    json_bytes += b" " * ((4 - len(json_bytes) % 4) % 4)

    # --- BIN chunk --------------------------------------------------------
    has_bin = bool(builder.buffer_views)
    bin_bytes = b""
    if has_bin:
        bin_bytes = bytes(builder.bin)
        bin_bytes += b"\x00" * ((4 - len(bin_bytes) % 4) % 4)

    total_length = 12 + 8 + len(json_bytes) + (8 + len(bin_bytes) if has_bin else 0)

    out = bytearray()
    out += struct.pack("<4sII", _GLB_MAGIC, _GLB_VERSION, total_length)
    out += struct.pack("<II", len(json_bytes), _CHUNK_TYPE_JSON)
    out += json_bytes
    if has_bin:
        out += struct.pack("<II", len(bin_bytes), _CHUNK_TYPE_BIN)
        out += bin_bytes

    return bytes(out)
