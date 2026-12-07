"""UnityFS → SerializedFile → Mesh / Texture 提取。

引擎策略
--------
1. **unity-rs**（首选）：Rust + PyO3，SerializedFile v5–v22（含 **v18**），
   直接给出 positions/normals/uvs/sub_meshes；网格布局支持
   Unity 2017.3–2023 与 6000.x。
2. **UnityPy**（回退）：用 ``MeshExporter.export_mesh_obj`` 导出 OBJ 再解析成
   顶点数组（对应任务书里 "GLB 失败则先导出 OBJ 再转" 的思路）。
   注意它对 Unity 5.6.x 的类数据库不完全匹配，可能短读，因此只在主引擎不适用时使用。

任一引擎失败都会给出**可诊断的具体原因**，不会静默返回空结果冒充成功。
"""
from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass, field

from . import unityfs

CLASS_NAMES = {
    1: "GameObject", 4: "Transform", 21: "Material", 23: "MeshRenderer",
    28: "Texture2D", 33: "MeshFilter", 43: "Mesh", 48: "Shader",
    49: "TextAsset", 54: "Rigidbody", 114: "MonoBehaviour", 128: "Font",
    137: "SkinnedMeshRenderer", 142: "AssetBundle", 213: "Sprite",
    240: "SpriteAtlas",
}
MESH_CLASS = 43
TEXTURE_CLASS = 28

# unity-rs 支持网格布局的 Unity 版本区间
_UNITY_RS_MESH_MIN = (2017, 3)


class ExtractionError(RuntimeError):
    """提取失败，附带可诊断原因。"""


@dataclass
class ObjectRecord:
    file_index: int
    path_id: int
    class_id: int
    name: str
    byte_size: int
    container: str | None

    @property
    def class_name(self) -> str:
        return CLASS_NAMES.get(self.class_id, f"class_{self.class_id}")

    def as_dict(self) -> dict:
        return {
            "file_index": self.file_index,
            "path_id": self.path_id,
            "class_id": self.class_id,
            "class": self.class_name,
            "name": self.name,
            "byte_size": self.byte_size,
            "container": self.container,
        }


@dataclass
class MeshResult:
    name: str
    path_id: int
    positions: list[float]
    normals: list[float] | None
    uvs: list[float] | None
    indices: list[int]
    engine: str
    submesh_count: int = 1

    @property
    def vertex_count(self) -> int:
        return len(self.positions) // 3

    @property
    def triangle_count(self) -> int:
        return len(self.indices) // 3


@dataclass
class TextureResult:
    name: str
    path_id: int
    width: int
    height: int
    png: bytes
    engine: str


@dataclass
class BundleReport:
    path: str
    size: int
    unity_version: str
    unity_revision: str
    bundle_version: int
    serialized_version: int | None
    enable_type_tree: bool | None
    objects: list[ObjectRecord] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def counts(self) -> dict:
        out: dict[str, int] = {}
        for o in self.objects:
            out[o.class_name] = out.get(o.class_name, 0) + 1
        return dict(sorted(out.items(), key=lambda kv: -kv[1]))

    def meshes(self) -> list[ObjectRecord]:
        return [o for o in self.objects if o.class_id == MESH_CLASS]

    def textures(self) -> list[ObjectRecord]:
        return [o for o in self.objects if o.class_id == TEXTURE_CLASS]

    def mesh_engine(self) -> tuple[str | None, str]:
        """给出该 bundle 可用的网格引擎及原因。"""
        try:
            v = effective_unity_version(self.unity_version, self.unity_revision)
        except Exception:  # noqa: BLE001
            v = (0,)
        shown = self.unity_revision or self.unity_version
        if v >= _UNITY_RS_MESH_MIN:
            return "unity-rs", f"Unity {shown} 在 unity-rs 网格支持区间内"
        if not v:
            return None, "无法解析 Unity 版本号，无法判断网格布局"
        return None, (
            f"Unity {shown} 早于 unity-rs 网格支持下限 "
            f"{_UNITY_RS_MESH_MIN[0]}.{_UNITY_RS_MESH_MIN[1]}；"
            "UnityPy 回退仅在类数据库匹配时可用"
        )

    def as_dict(self) -> dict:
        engine, why = self.mesh_engine()
        return {
            "path": self.path,
            "size": self.size,
            "unity_version": self.unity_version,
            "unity_revision": self.unity_revision,
            "bundle_version": self.bundle_version,
            "serialized_version": self.serialized_version,
            "enable_type_tree": self.enable_type_tree,
            "counts": self.counts(),
            "mesh_count": len(self.meshes()),
            "texture_count": len(self.textures()),
            "mesh_engine": engine,
            "mesh_engine_reason": why,
            "notes": self.notes,
            "objects": [o.as_dict() for o in self.objects],
        }


# --------------------------------------------------------------- 检查
def _unity_rs_open(path: str):
    import unity_rs

    return unity_rs.UnityRs(path)


def effective_unity_version(unity_version: str, unity_revision: str) -> tuple[int, ...]:
    """取一个可信的 Unity 版本元组。

    CODM 样本里 UnityFS 头的 unityVersion 常被打成占位符 ``5.x.x``，
    真实版本在 unityRevision（如 ``5.6.4p4``）里。占位符时改用后者。
    """
    v = unityfs._parse_unity_version(unity_version)
    if len(v) >= 2 and v[0] >= 5 and "x" not in (unity_version or "").lower():
        return v
    r = unityfs._parse_unity_version(unity_revision)
    return r if r and r[0] else v


def inspect_bundle(path: str) -> BundleReport:
    """读取 UnityFS 头 + 内部 SerializedFile 头 + 对象清单。"""
    with open(path, "rb") as fh:
        data = fh.read()
    if not unityfs.is_unityfs(data):
        raise ExtractionError(f"不是 UnityFS bundle（前 8 字节 {data[:8]!r}）")

    h = unityfs.parse_header(data)
    rep = BundleReport(
        path=path,
        size=len(data),
        unity_version=h.unity_version,
        unity_revision=h.unity_revision,
        bundle_version=h.version,
        serialized_version=None,
        enable_type_tree=None,
    )

    # 自实现解析：拿到 SerializedFile 版本与 typetree 状态（诊断用）
    try:
        info = unityfs.read_all(data)
        # 优先看 CAB- 命名的条目，其次按名字顺序；解析成功即停
        ordered = sorted(
            info["files"].items(),
            key=lambda kv: (not kv[0].startswith("CAB-"), kv[0]),
        )
        for _name, payload in ordered:
            if not payload:
                continue
            try:
                sf = unityfs.parse_serializedfile_header(payload)
            except Exception:  # noqa: BLE001
                continue
            rep.serialized_version = sf.version
            rep.enable_type_tree = sf.enable_type_tree
            rep.notes.extend(sf.notes)
            break
    except Exception as e:  # noqa: BLE001
        rep.notes.append(f"自实现 UnityFS 解析失败: {type(e).__name__}: {e}")

    # 对象清单：优先 unity-rs（它对容器对象的 typetree 更宽容）
    try:
        u = _unity_rs_open(path)
        for o in u.objects():
            rep.objects.append(
                ObjectRecord(
                    file_index=o.file_index,
                    path_id=o.path_id,
                    class_id=o.class_id,
                    name=o.name,
                    byte_size=o.byte_size,
                    container=o.container,
                )
            )
    except Exception as e:  # noqa: BLE001
        rep.notes.append(f"unity-rs 枚举对象失败: {type(e).__name__}: {e}")

    # unity-rs 没读到对象（或直接抛错）时回退 UnityPy
    if not rep.objects:
        try:
            import contextlib
            import io

            from . import unitypy_compat

            unitypy_compat.apply_container_patch()
            import UnityPy

            # UnityPy 用 print 报告解析失败，这里吞掉以免污染 CLI 输出
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                env = UnityPy.load(path)
            for f in _iter_unitypy_files(env):
                objs = getattr(f, "objects", None)
                if not objs:
                    continue
                for obj in objs.values() if isinstance(objs, dict) else objs:
                    cid = getattr(obj.type, "value", 0)
                    rep.objects.append(
                        ObjectRecord(0, obj.path_id, int(cid),
                                     getattr(obj, "name", "") or "", 0, None)
                    )
        except Exception as e2:  # noqa: BLE001
            rep.notes.append(f"UnityPy 枚举对象也失败: {type(e2).__name__}: {e2}")

    if not rep.objects:
        rep.notes.append("两个引擎都没枚举出任何对象：该 bundle 可能不是有效 UnityFS 或内容为空")

    return rep


def _iter_unitypy_files(env):
    for f in env.files.values():
        yield f
        for inner in (getattr(f, "files", {}) or {}).values():
            yield inner


# --------------------------------------------------------------- 网格
def _flat(seq) -> list[float]:
    """把 list[tuple] 或扁平 list 统一成扁平 float 列表。"""
    if not seq:
        return []
    first = seq[0]
    if isinstance(first, (int, float)):
        return [float(x) for x in seq]
    out: list[float] = []
    for t in seq:
        out.extend(float(x) for x in t)
    return out


def read_mesh(path: str, file_index: int, path_id: int) -> MeshResult:
    """用 unity-rs 读网格。"""
    u = _unity_rs_open(path)
    obj = None
    for o in u.objects():
        if o.path_id == path_id and o.class_id == MESH_CLASS and o.file_index == file_index:
            obj = o
            break
    if obj is None:
        for o in u.objects():
            if o.path_id == path_id and o.class_id == MESH_CLASS:
                obj = o
                break
    if obj is None:
        raise ExtractionError(f"bundle 中没有 path_id={path_id} 的 Mesh")
    try:
        m = u.read_mesh(obj.file_index, path_id)
    except NotImplementedError as e:
        raise ExtractionError(f"unity-rs 不支持该 Unity 版本的网格布局: {e}") from e

    positions = _flat(m.positions)
    normals = _flat(m.normals) if getattr(m, "normals", None) else None
    uvs = _flat(m.uvs) if getattr(m, "uvs", None) else None
    # Unity UV 原点在左下，glTF 在左上 -> 翻转 V
    if uvs:
        uvs = [1.0 - v if i % 2 else v for i, v in enumerate(uvs)]

    indices: list[int] = []
    subs = list(getattr(m, "sub_meshes", []) or [])
    for s in subs:
        idx = getattr(s, "indices", None)
        if idx:
            indices.extend(int(i) for i in idx)
    if not indices:
        # 没有 submesh 索引时退化为顺序三角面
        n = len(positions) // 3
        indices = list(range(n))

    return MeshResult(
        name=obj.name or f"mesh_{path_id}",
        path_id=path_id,
        positions=positions,
        normals=normals,
        uvs=uvs,
        indices=indices,
        engine="unity-rs",
        submesh_count=max(1, len(subs)),
    )


_OBJ_V = re.compile(r"^v\s+(-?[\d.eE+]+)\s+(-?[\d.eE+]+)\s+(-?[\d.eE+]+)")
_OBJ_VT = re.compile(r"^vt\s+(-?[\d.eE+]+)\s+(-?[\d.eE+]+)")
_OBJ_VN = re.compile(r"^vn\s+(-?[\d.eE+]+)\s+(-?[\d.eE+]+)\s+(-?[\d.eE+]+)")
_OBJ_F = re.compile(r"^f\s+(.+)$")


def parse_obj(text: str) -> tuple[list[float], list[float] | None, list[float] | None, list[int]]:
    """解析 OBJ（支持 v/vt/vn/f，f 支持 v、v/vt、v//vn、v/vt/vn）。"""
    positions: list[float] = []
    uvs: list[float] = []
    normals: list[float] = []
    indices: list[int] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("v "):
            m = _OBJ_V.match(line)
            if m:
                positions.extend(float(g) for g in m.groups())
        elif line.startswith("vt "):
            m = _OBJ_VT.match(line)
            if m:
                uvs.extend(float(g) for g in m.groups())
        elif line.startswith("vn "):
            m = _OBJ_VN.match(line)
            if m:
                normals.extend(float(g) for g in m.groups())
        elif line.startswith("f "):
            m = _OBJ_F.match(line)
            if not m:
                continue
            verts = m.group(1).split()
            face: list[int] = []
            for v in verts:
                part = v.split("/")[0]
                if part:
                    face.append(int(part) - 1)
            # 多边形三角化（扇形）
            for k in range(1, len(face) - 1):
                indices.extend([face[0], face[k], face[k + 1]])
    return positions, (normals or None), (uvs or None), indices


def read_mesh_via_unitypy(path: str, file_index: int, path_id: int) -> MeshResult:
    """回退：用 UnityPy 的 MeshExporter 导出 OBJ，再解析成顶点数组。"""
    from . import unitypy_compat

    unitypy_compat.apply_container_patch()
    import UnityPy
    from UnityPy.export import MeshExporter

    env = UnityPy.load(path)
    target = None
    for f in _iter_unitypy_files(env):
        objs = getattr(f, "objects", None)
        if not objs:
            continue
        for obj in objs.values() if isinstance(objs, dict) else objs:
            if getattr(obj.type, "name", "") == "Mesh" and obj.path_id == path_id:
                target = obj
                break
        if target:
            break
    if target is None:
        raise ExtractionError(f"UnityPy 未找到 path_id={path_id} 的 Mesh")

    with tempfile.TemporaryDirectory() as td:
        try:
            MeshExporter.export_mesh_obj(target, td)
        except Exception as e:  # noqa: BLE001
            raise ExtractionError(f"UnityPy MeshExporter 失败: {type(e).__name__}: {e}") from e
        objs = [p for p in os.listdir(td) if p.lower().endswith(".obj")]
        if not objs:
            raise ExtractionError("UnityPy MeshExporter 未产出 OBJ 文件")
        text = open(os.path.join(td, objs[0]), encoding="utf-8", errors="replace").read()

    positions, normals, uvs, indices = parse_obj(text)
    if not positions:
        raise ExtractionError("OBJ 解析后没有顶点")
    if uvs:
        uvs = [1.0 - v if i % 2 else v for i, v in enumerate(uvs)]
    return MeshResult(
        name=os.path.splitext(objs[0])[0],
        path_id=path_id,
        positions=positions,
        normals=normals,
        uvs=uvs,
        indices=indices,
        engine="unitypy-obj",
    )


def read_mesh_any(path: str, file_index: int, path_id: int) -> MeshResult:
    """先 unity-rs，失败再 UnityPy。抛出的错误包含两条路径的原因。"""
    errors: list[str] = []
    try:
        return read_mesh(path, file_index, path_id)
    except Exception as e:  # noqa: BLE001
        errors.append(f"unity-rs: {type(e).__name__}: {e}")
    try:
        return read_mesh_via_unitypy(path, file_index, path_id)
    except Exception as e:  # noqa: BLE001
        errors.append(f"UnityPy: {type(e).__name__}: {e}")
    raise ExtractionError("两条提取路径都失败 -> " + " | ".join(errors))


# --------------------------------------------------------------- 贴图
def read_texture(path: str, file_index: int, path_id: int) -> TextureResult:
    u = _unity_rs_open(path)
    obj = None
    for o in u.objects():
        if o.path_id == path_id and o.class_id == TEXTURE_CLASS:
            obj = o
            break
    if obj is None:
        raise ExtractionError(f"bundle 中没有 path_id={path_id} 的 Texture2D")
    try:
        img = u.read_texture(obj.file_index, path_id)
    except NotImplementedError as e:
        raise ExtractionError(
            f"贴图没有内嵌像素数据（可能流式存放在外部 .resS）: {e}"
        ) from e
    png = img.encode("png")
    return TextureResult(
        name=obj.name or f"tex_{path_id}",
        path_id=path_id,
        width=img.width,
        height=img.height,
        png=png,
        engine="unity-rs",
    )
