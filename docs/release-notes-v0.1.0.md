# v0.1.0 — Initial Release

> **CODM Format Reverse** · 首个公开版本：一套纯静态、纯 Python 的《使命召唤手游》私有资产格式逆向解析框架。
>
> A pure-Python, fully static reverse-engineering framework for Call of Duty: Mobile's proprietary asset pipeline.

---

## 🌟 Highlights

### 五层格式链，从字节级正面拆解

```
AssetBundle_base_N.pak
├─ [1] Zstd 分帧        RFC 8878 帧头解析，不解压全文随机访问
├─ [2] QTSF 索引        候选布局枚举 + 语义置信度打分
├─ [3] .cpak 逻辑卷      UnityFS 魔数 + size 指纹配对（不猜重排规则）
├─ [4] UnityFS          bundle 头 / blocks / 目录，含剥离类型树判定
└─ [5] 多流交错顶点      u16 大端通道描述符 → stride 20 / 60
```

### 四大底层技术

1. **纯静态剥离 Typetree** — 不依赖内嵌类型树，用魔数 + size 指纹配对把逻辑记录与物理偏移对齐，再反推重排形状。
2. **致命的 2 字节对齐陷阱** — 索引数量为奇数时引擎在顶点流前补 2 字节占位；`after = (base + 3) & ~3` 一行修正，碎玻璃瞬间变回枪模。
3. **多流交错顶点** — 通道描述符 = u16 大端（高 8 位流索引 / 低 8 位字节偏移），还原 stride 20 与 60 两种布局。
4. **坐标自动重组** — 按三轴跨度排序，任何朝向的枪一键平放。

## 📦 包含内容

- `lib/codm/` — 五层框架核心（zstd_frames / qtsf / cpak / unityfs / unitypy_compat / extract / pak_reader / pipeline / asset_store）
- `lib/glb_writer.py` — 零依赖 glTF 2.0 写出
- `tools/` — 24 个阶段工具
- `tests/` — **90 个用例**（36 解析 + 54 GLB/HTML），CI 全绿
- `docs/` — 核心代码、终极战报、查看器说明

## ⚠️ 能力边界（诚实版）

| 已解决 | 未解决 |
|---|---|
| 五层格式链 | 第一人称蒙皮网格（256 根骨骼的私有量化压缩） |
| 静态 UI 武器网格（11 把） | 私有 Swizzle 加密贴图 |
| 2 字节对齐修正 | 动态取证（ACE 反作弊拦截注入与内存读取） |
| 多流顶点解码 / 坐标重组 | |

**本项目是「解码器」，不是「编码器」**：只读本地文件，不修改游戏文件、不注入、不联网、不绕过任何运行时保护。

## 🚀 Quick Start

```bash
pip install -r requirements.txt
python main.py --selftest -o out/selftest          # 无需游戏文件
python main.py "<你的路径>/AssetBundle_base_5.pak" -o out/run1
```

## ⚖️ 合规声明

- 仅用于逆向工程与安全研究学习，不提供破解/外挂/商业用途。
- 仓库不包含任何游戏资产（模型/贴图），尊重原权利人版权。
- 请勿用于修改游戏文件或绕过反作弊。

## License

MIT
