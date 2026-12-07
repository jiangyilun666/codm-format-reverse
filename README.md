# CODM Format Reverse

[![CI](https://github.com/jiangyilun666/codm-format-reverse/actions/workflows/ci.yml/badge.svg)](https://github.com/jiangyilun666/codm-format-reverse/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/jiangyilun666/codm-format-reverse)](https://github.com/jiangyilun666/codm-format-reverse/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

> 一个纯静态、纯 Python 的《使命召唤手游》(CODM) 私有资产格式逆向解析框架。
>
> **A pure-Python, fully static reverse-engineering framework for Call of Duty: Mobile's proprietary asset pipeline.**
> No injection, no runtime tampering, no network. Just bytes, math, and a few well-placed hex dumps.

---

## 这是什么

CODM PC 模拟器的资源不是一层壳，而是**五层套娃**：

```
AssetBundle_base_N.pak
│
├─ [1] Zstd 分帧        RFC 8878 帧头解析，不解压全文随机访问
├─ [2] QTSF 索引        候选布局枚举 + 语义置信度打分
├─ [3] .cpak 逻辑卷      UnityFS 魔数 + size 指纹配对（不猜重排规则）
├─ [4] UnityFS          bundle 头 / blocks / 目录，含剥离类型树判定
└─ [5] 多流交错顶点      u16 大端通道描述符 → stride 20 / 60
```

本项目从**字节级**正面拆解这五层，并落成一套可复用框架：从 `.pak` 一路到「浏览器里能转、能看的枪模」。

## 四大底层技术

### ① 纯静态剥离 Typetree

类型树被剥离后，依赖内嵌类型树的通用工具会直接失败。我们不看结构、只看证据：
扫出所有 `UnityFS` 魔数，用每个对象头里自带的 `size` 做**指纹配对**，把逻辑记录与物理偏移对上，
再反推重排形状（恒等 / 逆序 / 块置换 / 步长交织）。
`lib/codm/qtsf.py` · `lib/codm/cpak.py` · `lib/codm/unityfs.py` · `lib/codm/unitypy_compat.py`

### ② 致命的 2 字节对齐陷阱

索引数量为奇数时，索引字节数对 4 取模余 2，引擎在顶点流前补 **2 字节对齐占位**。
绝大多数解析器会把它当成顶点数据，导致后面坐标全错（屏幕上就是「满天碎玻璃」）。
修正只有一行：

```python
after = (base + 3) & ~3   # 跳过 2 字节 padding，顶点流重新对齐
```

`tools/decode_skinned.py`

### ③ 多流交错顶点

每个顶点通道用 **u16 大端**描述：高 8 位 = 流索引，低 8 位 = 流内字节偏移；
类型码 `0=f32 / 1=f16 / 2=u8 / 5=切线 f32`。多路流按序拼接，位置恒定在流 0 的第一个 `f32×3`。
据此解码，可还原 `stride 20` 与 `stride 60` 两种交错布局。
`tools/export_batch_ui.py`

### ④ 坐标自动重组

模型导出朝向是乱的。按三轴跨度自动排序：最长轴 → X（枪管水平），次长 → Y（上），最短 → Z。任何朝向的枪，一键平放。

```python
def orient_gun(pos):
    spans = pos.max(0) - pos.min(0)
    order = np.argsort(spans)[::-1]
    return pos[:, order]
```

`tools/export_batch_ui.py`

## 快速开始

```bash
# 依赖
pip install -r requirements.txt

# 1) 环境自检（不需要任何游戏文件）
python main.py --selftest -o out/selftest

# 2) 处理真实 .pak（先设好你自己的提取路径）
#    Windows 示例：
set CODM_BASE=C:\path\to\CODM_Data\StreamingAssets\AssetBundle\base
python main.py "%CODM_BASE%\AssetBundle_base_5.pak" -o out/run1

# 3) 批量导出静态 UI 武器（命名白名单 + 2 字节对齐 + orient_gun）
python tools/export_batch_ui.py
```

> 各工具顶部的 `BASE` 常量指向游戏提取目录，请改成你自己的路径（或统一用环境变量 `CODM_BASE`）。

## 目录结构

```
codm-format-reverse/
├── main.py                  # 入口：路径 → 全流程 → HTML
├── lib/
│   ├── codm/                # 五层框架核心
│   │   ├── zstd_frames.py   # ① zstd 帧头解析（不解压）
│   │   ├── qtsf.py          # ② QTSF 候选布局 + 置信度
│   │   ├── cpak.py          # ③ .cpak size 指纹配对
│   │   ├── unityfs.py       # ④ UnityFS / SerializedFile
│   │   ├── unitypy_compat.py# ④ 剥离类型树绕过
│   │   ├── extract.py       # Mesh / Texture 提取
│   │   ├── pak_reader.py    # .pak 头与帧索引
│   │   ├── pipeline.py      # 复用流程
│   │   └── asset_store.py   # 全流随机读
│   └── glb_writer.py        # 零依赖 glTF 2.0 写出
├── tools/                   # 阶段工具（见文件头 docstring）
├── tests/                   # 36 解析用例 + 54 GLB/HTML 用例
└── docs/
    ├── 核心代码.md          # 四大技术核心代码
    ├── 终极战报.md          # 完整技术战报 + 失败记录
    ├── html_viewer.md       # 查看器说明
    └── environment_report.md
```

## 能力边界（诚实版）

| 已解决 | 未解决 |
|---|---|
| 五层格式链（Zstd → QTSF → .cpak → UnityFS → 顶点） | 第一人称蒙皮网格（256 根骨骼的私有量化压缩格式） |
| 静态 UI 武器网格（11 把：M1887×6、AK117、KN44、OTS9、Type19、UZI） | 私有 Swizzle 加密贴图（像素数据疑似分块重排 / XOR） |
| 2 字节对齐修正 | 动态取证（ACE 反作弊拦截注入与内存读取） |
| 多流交错顶点解码（stride 20/60） | |
| 坐标自动重组 + 单文件 HTML 查看器 | |

**重要：本项目是「解码器」，不是「编码器」。** 它只读本地文件，不修改游戏文件、不注入、不联网、不绕过任何运行时保护。完整失败记录见 [`docs/终极战报.md`](docs/终极战报.md)。

## 合规声明

- 本项目仅用于**逆向工程与安全研究学习**，不提供任何破解、外挂或商业用途。
- 仓库**不包含任何游戏资产**（模型 / 贴图），以尊重原权利人版权。
- 请勿使用本项目修改游戏文件、绕过反作弊或从事任何违反用户协议的行为。
- 游戏名称、资产版权归其各自权利人所有。

## License

[MIT](LICENSE)

## 致谢

- [zstandard](https://github.com/indygreg/python-zstandard)、[numpy](https://numpy.org/)、[Pillow](https://python-pillow.org/)、[trimesh](https://trimesh.org/)、[three.js](https://threejs.org/)
- UnityPy（作为对照实现参考，核心解析已独立重写）
