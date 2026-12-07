"""UnityPy 兼容补丁。

问题
----
UnityPy 在 ``SerializedFile.__init__`` 末尾会解析 class_id=142 (AssetBundle)
对象以取得 container 表。CODM 的样本是 **stripped typetree**
(``enable_type_tree = 0``)，且 Unity 5.6.x 的 AssetBundle 布局与 UnityPy
内置类数据库不完全一致，于是在这一步抛
``ValueError: Expected to read 816 bytes, but only read 812 bytes``，
整个 bundle 直接加载失败 —— 这正是通用工具（AssetStudio / UABE）卡住的同一处。

解法
----
只针对 AssetBundle 对象做容错：解析失败时返回一个带空 container/预加载表的替身，
让 SerializedFile 继续可用（Mesh / Texture2D 等对象照常可读）。
非 AssetBundle 对象的失败仍然原样抛出，不掩盖真实错误。
"""
from __future__ import annotations

_APPLIED = False


class _AssetBundleStub:
    """AssetBundle 容器解析失败时的替身。"""

    m_Container: list = []
    m_PreloadTable: list = []
    m_AssetBundleName: str = ""
    m_Dependencies: list = []
    m_IsStreamedSceneAssetBundle: bool = False
    m_RuntimeCompatibility: int = 0


def apply_container_patch() -> bool:
    """幂等地给 UnityPy 打上 AssetBundle 容错补丁。

    Returns:
        True 表示本次调用实际安装了补丁；False 表示之前已装过。
    """
    global _APPLIED
    if _APPLIED:
        return False

    from UnityPy.files import ObjectReader

    orig = ObjectReader.parse_as_object

    def parse_as_object_safe(self, *args, **kwargs):
        try:
            return orig(self, *args, **kwargs)
        except Exception:  # noqa: BLE001
            if getattr(self, "class_id", None) == 142:
                return _AssetBundleStub()
            raise

    ObjectReader.parse_as_object = parse_as_object_safe
    _APPLIED = True
    return True
