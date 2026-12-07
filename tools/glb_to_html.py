#!/usr/bin/env python3
"""Turn a .glb file into a single self-contained HTML viewer.

The generated page embeds the GLB as Base64, pulls three.js (v0.170.0) from a
CDN through an import map, and renders the model with orbit / zoom / pan
controls, studio lighting, a subtle grid and a small HUD.

If the CDN cannot be reached the page shows a styled offline notice instead of
staying blank - a plain ``try { await import(...) } catch`` around the module
imports, plus a timeout guard and window.onerror as a safety net.

Usage::

    python tools/glb_to_html.py out/model.glb out/model.html --title "AK-47"
    python tools/glb_to_html.py out/model.glb out/model.html \
        --title "AK-47 - 熔岩" --subtitle "codm_skin_viewer demo"

Only the CDN is external: no local .js, .css or image files are referenced.
"""

from __future__ import annotations

import argparse
import base64
import html
import sys
from pathlib import Path
from string import Template

__all__ = ["build_html", "main"]

THREE_VERSION = "0.170.0"
THREE_CDN = "https://unpkg.com/three@%s" % THREE_VERSION
CDN_FALLBACK_TIMEOUT_MS = 20000

_HTML_TEMPLATE = Template(r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>$TITLE</title>
<style>
  :root {
    --bg: #0b0f16;
    --panel: rgba(15, 20, 30, 0.78);
    --panel-border: rgba(120, 150, 200, 0.22);
    --text: #e6edf7;
    --muted: #93a3bd;
    --dim: #6f809a;
    --accent: #6aa8ff;
    --accent-strong: rgba(90, 170, 255, 0.34);
    --danger: #ff8f8f;
  }

  * { box-sizing: border-box; }

  html, body {
    margin: 0;
    height: 100%;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei",
                 "PingFang SC", "Hiragino Sans GB", Roboto, Helvetica, Arial, sans-serif;
    overflow: hidden;
    -webkit-font-smoothing: antialiased;
  }

  #app {
    position: fixed;
    inset: 0;
    background:
      radial-gradient(circle at 50% 18%, #16202f 0%, #0b0f16 58%, #070a10 100%);
  }

  #app canvas { display: block; }

  #hud {
    position: fixed;
    top: 16px;
    left: 16px;
    z-index: 10;
    max-width: min(420px, calc(100vw - 32px));
    padding: 15px 17px 14px;
    border-radius: 13px;
    background: var(--panel);
    border: 1px solid var(--panel-border);
    box-shadow: 0 10px 34px rgba(0, 0, 0, 0.5), inset 0 1px 0 rgba(255, 255, 255, 0.04);
    backdrop-filter: blur(9px) saturate(1.05);
    -webkit-backdrop-filter: blur(9px) saturate(1.05);
    user-select: none;
  }

  #hud .eyebrow {
    display: flex;
    align-items: center;
    gap: 7px;
    margin: 0 0 7px;
    font-size: 10px;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    color: var(--dim);
  }

  #hud .eyebrow .dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--accent);
    box-shadow: 0 0 8px rgba(106, 168, 255, 0.9);
  }

  #hud h1 {
    margin: 0 0 5px;
    font-size: 17px;
    line-height: 1.28;
    font-weight: 650;
    letter-spacing: 0.01em;
    word-break: break-word;
  }

  #hud .subtitle {
    margin: 0 0 11px;
    font-size: 12px;
    line-height: 1.5;
    color: var(--muted);
    word-break: break-word;
  }

  #hud .subtitle:empty { display: none; }

  #hud .stats {
    display: flex;
    flex-wrap: wrap;
    gap: 4px 16px;
    margin: 0 0 12px;
    padding: 9px 0 0;
    border-top: 1px solid rgba(120, 150, 200, 0.14);
    font-size: 11px;
    color: var(--dim);
  }

  #hud .stats span { display: inline-flex; align-items: baseline; gap: 5px; }

  #hud .stats b {
    color: #cfe0f7;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    font-size: 12px;
  }

  #hud .row { display: flex; flex-wrap: wrap; gap: 8px; }

  button {
    font: inherit;
    font-size: 12px;
    line-height: 1;
    padding: 8px 12px;
    border-radius: 8px;
    cursor: pointer;
    color: #dce8fa;
    background: rgba(90, 130, 200, 0.16);
    border: 1px solid rgba(130, 170, 230, 0.3);
    transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
    -webkit-tap-highlight-color: transparent;
  }

  button:hover { background: rgba(90, 130, 200, 0.3); border-color: rgba(150, 190, 245, 0.5); }

  button:active { transform: translateY(1px); }

  button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }

  button.active {
    background: var(--accent-strong);
    border-color: rgba(140, 200, 255, 0.6);
    color: #ffffff;
  }

  #hint {
    position: fixed;
    bottom: 14px;
    left: 50%;
    z-index: 10;
    transform: translateX(-50%);
    font-size: 11px;
    color: var(--dim);
    letter-spacing: 0.01em;
    white-space: nowrap;
    pointer-events: none;
    user-select: none;
    text-shadow: 0 1px 6px rgba(0, 0, 0, 0.85);
  }

  #hint kbd {
    font: inherit;
    padding: 1px 5px;
    border-radius: 4px;
    border: 1px solid rgba(130, 160, 200, 0.3);
    background: rgba(255, 255, 255, 0.05);
    color: #b9c9e2;
  }

  #notice {
    position: fixed;
    inset: 0;
    z-index: 20;
    display: none;
    place-items: center;
    padding: 24px;
    background: radial-gradient(circle at 50% 30%, #16202f 0%, #080b11 70%);
  }

  #notice .notice-card {
    width: min(560px, 100%);
    padding: 24px 26px 22px;
    border-radius: 15px;
    background: linear-gradient(180deg, rgba(38, 22, 24, 0.96), rgba(17, 13, 15, 0.97));
    border: 1px solid rgba(220, 120, 120, 0.38);
    box-shadow: 0 18px 60px rgba(0, 0, 0, 0.6);
    text-align: left;
  }

  #notice .notice-badge {
    display: inline-block;
    margin-bottom: 12px;
    padding: 3px 9px;
    border-radius: 999px;
    font-size: 10px;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: #ffd2d2;
    background: rgba(220, 90, 90, 0.18);
    border: 1px solid rgba(230, 120, 120, 0.42);
  }

  #notice h2 {
    margin: 0 0 10px;
    font-size: 18px;
    font-weight: 650;
    color: #ffe9e9;
    letter-spacing: 0.01em;
  }

  #notice p {
    margin: 0 0 10px;
    font-size: 13px;
    line-height: 1.65;
    color: #d9b9b9;
    word-break: break-word;
  }

  #notice .notice-hint {
    margin: 0 0 16px;
    padding-top: 12px;
    border-top: 1px solid rgba(230, 140, 140, 0.18);
    font-size: 12px;
    color: #b08f8f;
  }

  #notice code {
    font-family: ui-monospace, SFMono-Regular, "Cascadia Mono", Consolas, monospace;
    font-size: 12px;
    padding: 1px 5px;
    border-radius: 4px;
    background: rgba(255, 255, 255, 0.07);
    color: #ffd7d7;
  }

  #notice button {
    background: rgba(200, 90, 90, 0.2);
    border-color: rgba(230, 130, 130, 0.45);
    color: #ffe4e4;
  }

  #notice button:hover {
    background: rgba(210, 100, 100, 0.34);
    border-color: rgba(240, 160, 160, 0.6);
  }

  @media (max-width: 520px) {
    #hud { top: 10px; left: 10px; right: 10px; max-width: none; padding: 12px 14px; }
    #hud h1 { font-size: 15px; }
    #hint { font-size: 10px; white-space: normal; text-align: center; width: calc(100% - 24px); }
  }

  @media (prefers-reduced-motion: reduce) {
    button { transition: none; }
  }
</style>
</head>
<body>
<div id="app"></div>

<div id="hud">
  <p class="eyebrow"><span class="dot"></span>codm skin viewer</p>
  <h1>$TITLE</h1>
  <p class="subtitle" id="hud-subtitle">$SUBTITLE</p>
  <p class="stats">
    <span><b id="stat-meshes">&mdash;</b>网格</span>
    <span><b id="stat-triangles">&mdash;</b>三角面</span>
    <span><b id="stat-vertices">&mdash;</b>顶点</span>
  </p>
  <div class="row">
    <button type="button" id="btn-reset" title="重置相机 (R)">重置视角</button>
    <button type="button" id="btn-wire" title="线框模式 (W)" aria-pressed="false">线框</button>
  </div>
</div>

<div id="hint">左键拖动旋转 &middot; 滚轮缩放 &middot; 右键 / 双指平移 &middot; <kbd>R</kbd> 重置 <kbd>W</kbd> 线框</div>

<div id="notice" role="alert">
  <div class="notice-card">
    <span class="notice-badge">offline</span>
    <h2>three.js CDN 不可用 &mdash; 离线</h2>
    <p id="notice-msg">无法从 CDN 加载 three.js 模块，这个页面在没有 three.js 的情况下无法渲染 3D 模型。请检查网络或代理设置后重试。</p>
    <p class="notice-hint">模型数据（GLB）已经 Base64 内嵌在 HTML 里，不需要额外下载任何文件；页面唯一的外部依赖是 CDN 上的 three.js。</p>
    <button type="button" onclick="location.reload()">重试</button>
  </div>
</div>

<noscript>
  <style>
    #notice { display: grid !important; }
    #notice-msg { display: none; }
  </style>
</noscript>

<script type="importmap">
{
  "imports": {
    "three": "$THREE_MODULE",
    "three/addons/": "$THREE_ADDONS"
  }
}
</script>

<script type="module">
  /* The GLB payload is embedded as Base64 and decoded to an ArrayBuffer at
     runtime, so the page needs no local or network asset for the model. */
  const GLB_DATA_URI = "data:application/octet-stream;base64,$GLB_B64";
  const NOTICE_TIMEOUT_MS = $TIMEOUT_MS;
  const NOTICE_DEFAULT = "无法从 CDN 加载 three.js 模块，这个页面在没有 three.js 的情况下无法渲染 3D 模型。请检查网络或代理设置后重试。";

  let viewerReady = false;
  const notice = document.getElementById("notice");
  const noticeMsg = document.getElementById("notice-msg");

  function showNotice(message) {
    if (noticeMsg && message) noticeMsg.textContent = message;
    else if (noticeMsg) noticeMsg.textContent = NOTICE_DEFAULT;
    if (notice) notice.style.display = "grid";
  }

  function hideNotice() {
    if (notice) notice.style.display = "none";
  }

  function tagged(kind, message) {
    const error = new Error(message);
    error.kind = kind;
    return error;
  }

  /* Anything that explodes before the viewer is live must explain itself. */
  window.addEventListener("error", function (event) {
    if (viewerReady) return;
    showNotice("加载脚本出错：" + (event && event.message ? event.message : "未知错误"));
  }, true);

  window.addEventListener("unhandledrejection", function (event) {
    if (viewerReady) return;
    const reason = event && event.reason
      ? (event.reason.message || String(event.reason))
      : "未知原因";
    showNotice("模块加载失败：" + reason);
  });

  /* Last resort: if the dynamic import hangs (offline but no error), the
     timeout reveals the same notice instead of leaving a black page. */
  const bootGuard = window.setTimeout(function () {
    if (viewerReady) return;
    showNotice("等待 three.js CDN 超时（" + Math.round(NOTICE_TIMEOUT_MS / 1000) +
      " 秒）。请检查网络或代理设置后刷新页面。");
  }, NOTICE_TIMEOUT_MS);

  function base64ToArrayBuffer(base64) {
    const binary = atob(base64);
    const length = binary.length;
    const bytes = new Uint8Array(length);
    for (let i = 0; i < length; i += 1) {
      bytes[i] = binary.charCodeAt(i);
    }
    return bytes.buffer;
  }

  function formatInt(value) {
    const number = Number(value) || 0;
    return number.toLocaleString("en-US");
  }

  /* ------------------------------------------------------------------ */
  /* Viewer                                                             */
  /* ------------------------------------------------------------------ */

  async function startViewer(THREE, OrbitControls, GLTFLoader) {
    const app = document.getElementById("app");

    let renderer;
    try {
      renderer = new THREE.WebGLRenderer({ antialias: true, alpha: false });
    } catch (error) {
      throw tagged("webgl", errors(error));
    }
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.setSize(window.innerWidth, window.innerHeight);
    renderer.outputColorSpace = THREE.SRGBColorSpace;
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 1.0;
    renderer.domElement.style.display = "block";
    app.appendChild(renderer.domElement);

    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x0b0f16);

    const camera = new THREE.PerspectiveCamera(
      42, window.innerWidth / Math.max(window.innerHeight, 1), 0.01, 10000
    );
    camera.position.set(2.6, 2.0, 3.4);

    const controls = new OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.dampingFactor = 0.075;
    controls.rotateSpeed = 0.85;
    controls.zoomSpeed = 0.9;
    controls.panSpeed = 0.8;
    controls.screenSpacePanning = true;

    /* Neutral studio lighting: one hemisphere plus two directionals. */
    const hemisphere = new THREE.HemisphereLight(0xdfe9ff, 0x39404f, 1.05);
    hemisphere.position.set(0, 20, 0);
    scene.add(hemisphere);

    const keyLight = new THREE.DirectionalLight(0xffffff, 2.1);
    keyLight.position.set(4.5, 8.0, 5.5);
    scene.add(keyLight);

    const fillLight = new THREE.DirectionalLight(0xa8c6ff, 0.9);
    fillLight.position.set(-5.0, 3.0, -4.0);
    scene.add(fillLight);

    /* Subtle ground grid; re-scaled below to the model size. */
    const grid = new THREE.GridHelper(10, 20, 0x3a4a66, 0x1d2634);
    grid.material.transparent = true;
    grid.material.opacity = 0.55;
    grid.material.depthWrite = false;
    scene.add(grid);

    /* --- decode the embedded GLB ------------------------------------- */
    const base64 = GLB_DATA_URI.slice(GLB_DATA_URI.indexOf(",") + 1);
    const arrayBuffer = base64ToArrayBuffer(base64);

    const loader = new GLTFLoader();
    const gltf = await new Promise(function (resolve, reject) {
      loader.parse(arrayBuffer, "", resolve, function (error) {
        reject(tagged("glb", "GLB 解析失败：" + errors(error)));
      });
    });

    const model = gltf.scene || (gltf.scenes && gltf.scenes[0]);
    if (!model) throw tagged("glb", "GLB 解析失败：文件里没有场景");
    scene.add(model);
    model.updateMatrixWorld(true);

    /* Base colour textures are authored in sRGB; make that explicit so
       three.js decodes them correctly instead of treating them as data. */
    model.traverse(function (object) {
      if (!object.isMesh) return;
      const materials = Array.isArray(object.material) ? object.material : [object.material];
      materials.forEach(function (material) {
        if (!material) return;
        if (material.map) material.map.colorSpace = THREE.SRGBColorSpace;
        if (material.emissiveMap) material.emissiveMap.colorSpace = THREE.SRGBColorSpace;
        material.needsUpdate = true;
      });
    });

    /* --- HUD statistics ---------------------------------------------- */
    let meshCount = 0;
    let triangleCount = 0;
    let vertexCount = 0;
    model.traverse(function (object) {
      if (!object.isMesh || !object.geometry) return;
      meshCount += 1;
      const geometry = object.geometry;
      const position = geometry.getAttribute("position");
      if (position) vertexCount += position.count;
      const index = geometry.getIndex();
      if (index) triangleCount += Math.floor(index.count / 3);
      else if (position) triangleCount += Math.floor(position.count / 3);
    });
    document.getElementById("stat-meshes").textContent = formatInt(meshCount);
    document.getElementById("stat-triangles").textContent = formatInt(triangleCount);
    document.getElementById("stat-vertices").textContent = formatInt(vertexCount);

    /* --- auto frame --------------------------------------------------- */
    const box = new THREE.Box3().setFromObject(model);
    const size = box.getSize(new THREE.Vector3());
    const center = box.getCenter(new THREE.Vector3());
    const sphere = box.getBoundingSphere(new THREE.Sphere());

    /* An empty or degenerate model must not poison the camera maths. */
    const usable = Number.isFinite(center.x) && Number.isFinite(center.y) &&
      Number.isFinite(center.z) && Number.isFinite(size.length());
    if (!usable) {
      center.set(0, 0, 0);
      size.set(1, 1, 1);
    }

    let radius = sphere.radius;
    if (!Number.isFinite(radius) || radius <= 0) {
      radius = Math.max(size.length() * 0.5, 1);
    }

    const fov = (camera.fov * Math.PI) / 180;
    const fitDistance = (radius / Math.sin(fov / 2)) * 1.15;
    const direction = new THREE.Vector3(0.9, 0.62, 1.15).normalize();

    camera.near = Math.max(radius / 500, 0.001);
    camera.far = Math.max(radius * 40, camera.near * 4);
    camera.updateProjectionMatrix();
    camera.position.copy(center).addScaledVector(direction, fitDistance);
    controls.target.copy(center);
    controls.minDistance = Math.max(radius * 0.08, camera.near * 4);
    controls.maxDistance = Math.max(radius * 40, fitDistance * 6);
    controls.update();

    const gridScale = Math.max((radius * 3.2) / 10, 0.0001);
    grid.scale.setScalar(gridScale);
    const floorY = Number.isFinite(box.min.y) ? box.min.y : center.y - radius;
    grid.position.set(center.x, floorY, center.z);

    /* --- reset view --------------------------------------------------- */
    const homePosition = camera.position.clone();
    const homeTarget = controls.target.clone();

    function resetView() {
      camera.position.copy(homePosition);
      controls.target.copy(homeTarget);
      controls.update();
    }

    document.getElementById("btn-reset").addEventListener("click", resetView);

    /* --- wireframe ---------------------------------------------------- */
    const wireButton = document.getElementById("btn-wire");
    let wireframe = false;

    function applyWireframe() {
      model.traverse(function (object) {
        if (!object.isMesh) return;
        const materials = Array.isArray(object.material) ? object.material : [object.material];
        materials.forEach(function (material) {
          if (!material) return;
          material.wireframe = wireframe;
          material.needsUpdate = true;
        });
      });
    }

    function toggleWireframe() {
      wireframe = !wireframe;
      wireButton.classList.toggle("active", wireframe);
      wireButton.setAttribute("aria-pressed", wireframe ? "true" : "false");
      applyWireframe();
    }

    wireButton.addEventListener("click", toggleWireframe);

    window.addEventListener("keydown", function (event) {
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      const key = (event.key || "").toLowerCase();
      if (key === "r") resetView();
      else if (key === "w") toggleWireframe();
    });

    /* --- resize / render --------------------------------------------- */
    function resize() {
      const width = window.innerWidth;
      const height = Math.max(window.innerHeight, 1);
      camera.aspect = width / height;
      camera.updateProjectionMatrix();
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      renderer.setSize(width, height);
    }

    window.addEventListener("resize", resize);

    renderer.setAnimationLoop(function () {
      controls.update();
      renderer.render(scene, camera);
    });
  }

  function errors(error) {
    if (!error) return "未知错误";
    if (typeof error === "string") return error;
    if (error.message) return error.message;
    return String(error);
  }

  /* ------------------------------------------------------------------ */
  /* Boot: dynamic import so a CDN failure is catchable, never fatal.   */
  /* ------------------------------------------------------------------ */

  try {
    const THREE = await import("three");
    const controlsModule = await import("three/addons/controls/OrbitControls.js");
    const loaderModule = await import("three/addons/loaders/GLTFLoader.js");

    await startViewer(THREE, controlsModule.OrbitControls, loaderModule.GLTFLoader);

    viewerReady = true;
    window.clearTimeout(bootGuard);
    hideNotice();
  } catch (error) {
    window.clearTimeout(bootGuard);
    const kind = error && error.kind;
    if (kind === "glb") showNotice(error.message);
    else if (kind === "webgl") showNotice("WebGL 初始化失败：" + errors(error));
    else {
      showNotice("three.js CDN 不可用 — 离线：" + errors(error) +
        "（three.js 版本 $THREE_VERSION）");
    }
  }
</script>
</body>
</html>
""")


def build_html(glb_bytes: bytes, title: str, *, subtitle: str = "") -> str:
    """Return a single self-contained HTML document for ``glb_bytes``.

    ``glb_bytes`` must be a valid GLB container (the 4 byte ``glTF`` magic is
    checked). ``title`` and ``subtitle`` are HTML-escaped; the GLB itself is
    embedded as Base64 so the result has no local file dependencies.
    """
    if not isinstance(glb_bytes, (bytes, bytearray, memoryview)):
        raise ValueError("glb_bytes must be bytes, got %s" % type(glb_bytes).__name__)
    payload = bytes(glb_bytes)
    if len(payload) < 12:
        raise ValueError("glb_bytes is too short to be a GLB container (%d bytes)" % len(payload))
    if payload[:4] != b"glTF":
        raise ValueError("glb_bytes is not a GLB container: magic is %r, expected b'glTF'"
                         % payload[:4])

    if title is None:
        title = "GLB 预览"
    if not isinstance(title, str):
        raise ValueError("title must be a string, got %s" % type(title).__name__)
    if subtitle is None:
        subtitle = ""
    if not isinstance(subtitle, str):
        raise ValueError("subtitle must be a string, got %s" % type(subtitle).__name__)

    encoded = base64.b64encode(payload).decode("ascii")

    return _HTML_TEMPLATE.safe_substitute(
        TITLE=html.escape(title),
        SUBTITLE=html.escape(subtitle),
        GLB_B64=encoded,
        THREE_MODULE="%s/build/three.module.js" % THREE_CDN,
        THREE_ADDONS="%s/examples/jsm/" % THREE_CDN,
        THREE_VERSION=THREE_VERSION,
        TIMEOUT_MS=str(CDN_FALLBACK_TIMEOUT_MS),
    )


def _force_utf8_stdio() -> None:
    """Make Chinese paths/messages readable on UTF-8 terminals (MSYS, VS Code).

    Python on Windows otherwise encodes stdout with the console code page
    (cp936 here), which shows up as mojibake in a UTF-8 shell.
    """
    for stream in (sys.stdout, sys.stderr):
        encoding = getattr(stream, "encoding", None)
        if not encoding:
            continue
        if encoding.lower().replace("-", "").startswith("utf8"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError):  # pragma: no cover - exotic streams
            pass


def main(argv=None) -> int:
    """CLI entry point: convert one .glb to one self-contained .html."""
    _force_utf8_stdio()
    parser = argparse.ArgumentParser(
        prog="glb_to_html.py",
        description="把 .glb 打包成单文件 HTML 查看器（three.js 走 CDN）。",
    )
    parser.add_argument("input", help="输入 .glb 文件路径")
    parser.add_argument("output", help="输出 .html 文件路径")
    parser.add_argument("--title", default=None, help="页面标题（默认取输入文件名）")
    parser.add_argument("--subtitle", default="", help="副标题（可留空）")
    args = parser.parse_args(argv)

    source = Path(args.input)
    target = Path(args.output)

    try:
        glb_bytes = source.read_bytes()
    except OSError as exc:
        print("错误：无法读取输入文件 %s（%s）" % (source, exc), file=sys.stderr)
        return 2

    if len(glb_bytes) < 12 or glb_bytes[:4] != b"glTF":
        print("错误：%s 不是 GLB 文件（缺少 'glTF' magic）" % source, file=sys.stderr)
        return 2

    title = args.title if args.title else source.stem

    try:
        document = build_html(glb_bytes, title, subtitle=args.subtitle)
    except ValueError as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 2

    try:
        if str(target.parent) and not target.parent.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(document, encoding="utf-8")
    except OSError as exc:
        print("错误：无法写入输出文件 %s（%s）" % (target, exc), file=sys.stderr)
        return 2

    try:
        size = target.stat().st_size
    except OSError:
        size = len(document.encode("utf-8"))

    print("输出：%s" % target)
    print("大小：%d 字节（%.1f KB）" % (size, size / 1024.0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
