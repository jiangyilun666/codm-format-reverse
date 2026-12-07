# GLB → 单文件 HTML 查看器

`tools/glb_to_html.py` 把一个 `.glb` 文件打包成一个**独立的 HTML 文件**：模型以 Base64 内嵌，
页面用 three.js 渲染，可旋转 / 缩放 / 平移。生成的 HTML 不引用任何本地 `.js` / `.css` / 图片，
唯一的外部依赖是 CDN 上的 three.js。

上游数据来自 `lib/glb_writer.py`（`build_glb(...)` 生成 GLB 字节）。

## API

```python
from tools.glb_to_html import build_html

html = build_html(
    glb_bytes,            # bytes：必须是合法 GLB（校验 'glTF' magic）
    "AK-47 熔岩",          # title：页面标题 / HUD 主标题
    subtitle="codm_skin_viewer",   # 可选，HUD 副标题
)
```

- 返回 `str`（完整 HTML 文档，UTF-8）。
- `title` / `subtitle` 会被 HTML 转义，可以安全传入任意文本。
- 异常：`glb_bytes` 不是 `bytes`、长度不足 12 字节、或 magic 不是 `glTF` 时抛
  `ValueError`（消息里说明具体原因）；`title` / `subtitle` 类型不对同样抛 `ValueError`。

## CLI

```bash
.venv/Scripts/python.exe tools/glb_to_html.py <in.glb> <out.html> \
    --title "AK-47" --subtitle "可选副标题"
```

示例：

```bash
.venv/Scripts/python.exe tools/glb_to_html.py out/_selftest_cube.glb out/_selftest_cube.html \
    --title "CODM Skin Viewer — 自检立方体" --subtitle "generated cube · 12 triangles"
# 输出：out\_selftest_cube.html
# 大小：22885 字节（22.3 KB）
```

- `--title` 省略时取输入文件名（不含扩展名）。
- 输出目录不存在会自动创建。
- 成功时打印输出路径和字节大小；失败时向 stderr 打印可读错误并以退出码 `2` 结束
  （输入不存在、不是 GLB、写入失败）。

## 页面能力

- **交互**：左键拖动旋转、滚轮缩放、右键 / 双指平移；`OrbitControls` 带阻尼。
- **自动取景**：加载后按包围球计算相机距离与 `near`/`far`，模型居中显示；网格贴到模型底部。
- **光照**：半球光 + 两盏平行光（key / fill），无 HDR、无环境贴图，中性影棚效果。
- **颜色**：`renderer.outputColorSpace = THREE.SRGBColorSpace`，`baseColorTexture` 按 sRGB 解码，
  ACES Filmic 色调映射。
- **HUD**：标题、副标题、网格数 / 三角面数 / 顶点数、`重置视角`、`线框` 开关。
- **快捷键**：`R` 重置视角，`W` 切换线框。
- **网格地面**：`GridHelper`，按模型尺寸缩放。
- **窗口缩放**：监听 `resize`，更新 `aspect` 与渲染尺寸。

## CDN 与离线回退

three.js 通过 import map 从 unpkg 固定版本加载（`three@0.170.0`）：

```
https://unpkg.com/three@0.170.0/build/three.module.js
https://unpkg.com/three@0.170.0/examples/jsm/          # OrbitControls / GLTFLoader
```

模块用**动态 `import()`** 加载，因此失败可以被捕获，不会白屏：

```js
try {
  const THREE = await import("three");
  ...
} catch (error) {
  showNotice("three.js CDN 不可用 — 离线：" + error.message);
}
```

回退机制共四层，任意一层触发都会显示同一张深色提示卡
（标题固定为 **“three.js CDN 不可用 — 离线”**，带“重试”按钮）：

1. `try { await import(...) } catch` —— CDN 直接报错（DNS 失败、连接被拒、返回 404）。
2. `setTimeout` 守卫（20 秒）—— 请求一直挂起、既没成功也没报错时兜底。
3. `window.addEventListener("error", ..., true)` 与 `unhandledrejection` —— 其它加载期脚本错误。
4. `<noscript>` —— 浏览器禁用 JS 时强制显示同一张提示卡。

失败时页面仍保留标题、副标题和统计占位（显示 `—`），并明确告知模型数据已经内嵌、
不需要额外下载；不会出现“黑屏且没有任何说明”的情况。

## 已知限制

- **必须联网**：three.js 来自 CDN，断网时 3D 部分不可用（回退提示卡会说明原因）。
  模型数据本身在 HTML 里，不需要额外下载。
- **需要 WebGL2**：three.js r163 起只支持 WebGL2；老显卡 / 老旧浏览器上会提示
  `WebGL 初始化失败`。无头环境可用 SwiftShader（`--enable-unsafe-swiftshader`）验证。
- **版本写死**：`THREE_VERSION = "0.170.0"`，不自动跟随上游升级；升级后需重新生成页面。
- **CDN 域名**：默认 unpkg。如需完全离线，只能自行把 three.js 构建产物内联进模板
  （会显著增大文件，且不在本工具范围内）。
- **材质范围**：只支持 `build_glb` 能写出的内容 —— `baseColorTexture`、`baseColorFactor`、
  `metallicFactor`、`roughnessFactor`、`doubleSided`、`alphaMode`；法线贴图 / metallicRoughness
  贴图 / 动画 / 骨骼不支持。
- **文件体积**：HTML 大小 ≈ GLB × 1.37（Base64）+ 约 20 KB 模板；大模型会得到很大的单文件。
- **`file://` 打开**：现代浏览器允许 `file://` 页面加载 https 模块（已用 Edge 无头模式实测），
  但个别浏览器 / 企业策略会限制，必要时用本地 HTTP 服务器打开。

## 验证

```bash
# 单元测试（含 GLB 容器、访问器、法线、纹理、错误分支，以及 HTML 打包回归）
.venv/Scripts/python.exe -m unittest tests.test_glb_writer -v

# 生成一个自检立方体的 GLB（24 顶点 / 12 三角面 / 内嵌 PNG）
#   见 tests/test_glb_writer.py 里的 make_cube() / make_png()
.venv/Scripts/python.exe tools/glb_to_html.py out/_selftest_cube.glb out/_selftest_cube.html --title "自检立方体"

# 重新打开 GLB 校验 magic
.venv/Scripts/python.exe -c "d=open('out/_selftest_cube.glb','rb').read(); assert d[:4]==b'glTF'; print(len(d))"

# 可选：项目里的独立自包含校验器（交叉验证内嵌 GLB 与离线兜底）
.venv/Scripts/python.exe tools/verify_html.py out/_selftest_cube.html
```

实测结果（2026-12-01，Windows + Python 3.11）：

- `tests.test_glb_writer`：**54 个测试全部通过**。
- GLB 容器：magic `glTF`、version 2、header 长度等于文件长度、chunk 4 字节对齐。
- 生成页面：22885 字节（22.3 KB），包含 `data:application/octet-stream;base64,` 与 `GLTFLoader`，
  Base64 解码后与输入 GLB **逐字节一致**，无任何本地文件引用。
- 无头 Edge（`--headless=new`）实测：模型加载后 HUD 显示 `1 网格 / 12 三角面 / 24 顶点`，
  提示卡隐藏、canvas 存在；把 `unpkg.com` 映射到 `127.0.0.1` 模拟断网后，提示卡可见且
  文案为 “three.js CDN 不可用 — 离线：Failed to fetch dynamically imported module ...”。
- `tools/verify_html.py` 交叉校验：`OK … 自包含、GLB 完整、CDN+离线兜底齐备`。
