"""CODM 皮肤查看器的解析核心库。

模块划分::

    zstd_frames   zstd 帧头解析（不解压）
    pak_reader    .pak 容器：头部探测 / 帧索引 / 随机读
    qtsf          QTSF 索引解析（布局推断）
    cpak          .cpak 逻辑卷重排分析
    unityfs       UnityFS bundle 解析
    gltf          GLB 写出（见 lib/glb_writer.py，独立无依赖）
"""

__all__ = ["zstd_frames", "pak_reader", "qtsf", "cpak", "unityfs"]
