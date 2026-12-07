# 阶段 0 — 环境自检报告

采集时间：2026-12-01 21:10 ~ 21:25 (Asia/Shanghai)
宿主：Windows，工作区 `C:\Users\32824\Documents\deepseek-harness\default-workspace`
DSH profile：`desktop`；Web GUI：`http://127.0.0.1:59574`

## 1. 运行时版本

| 组件 | 实测 | 要求 | 结论 |
|---|---|---|---|
| Node.js | **v24.21.0** | >= 24.9.0 | ✅ 通过 |
| npm | 11.19.0 | — | ✅ |
| pnpm | 12.11.2 | — | ✅ |
| Python (默认) | **3.11.2** | — | ✅ |
| Python (3.14) | 3.14.8 | — | ⚠️ 备用，未用作主运行时 |
| git | 2.56.0.windows.4 | — | ✅ |
| Rust/cargo | 位于 `C:\Users\32824\.cargo\bin` | 需要时用 | ✅ 可用 |
| `dsh` CLI | **不在 PATH** | — | ⚠️ 见下 |

### 关于 `dsh` 不可用

`dsh --version` → `command not found`；`npx dsh` 也无法定位可执行文件。

**这不是阻塞项**，原因是本机 DSH 是 **Electron 桌面版**，不是全局 npm 安装：

- 应用目录：`C:\Users\32824\AppData\Local\Programs\DeepSeek Harness\`
  （含 `DeepSeek Harness.exe` / `resources/app.asar`）
- 实现代码检出目录：`.../resources/app.asar/dsh/`
- 环境变量已注入：`DSH_HOME`、`DSH_PROFILE=desktop`、`DSH_PROFILE_DIR`、`DSH_WEB_URL`

因此没有独立的 `dsh` 命令属于**预期行为**，不影响任何开发能力。`dsh_doctor` 提示的 `npm install -g @deepseek-ai/dsh` 是针对 CLI 安装形态的建议，此处**不执行**（会引入第二套与桌面版并存的 DSH，属于典型冲突源）。

## 2. 内置诊断（dsh_doctor）

用图形化管理器内置的诊断能力检查环境 / 端口 / 插件解析状态。

> 注意：`dsh_doctor` 默认参数是 `profile=web, port=3080`，与本机实际（`desktop` / `59574`）不符，首次运行会误报。已用正确参数复跑。

**profile=desktop, port=59574 结果：Pass 35 / Fail 7 / Warn 5**

逐条判定（已核实，不是照抄工具结论）：

| 诊断项 | 工具结论 | 实际判定 | 依据 |
|---|---|---|---|
| `dsh command unavailable` | XX | **误报/不适用** | Electron 安装形态，无独立 CLI |
| `--dump-config failed` | XX | **连带误报** | 直接源于上一条（命令不存在） |
| `bundle missing: dsh-experimental-agent-team-profile` | XX | **误报** | 运行时 `include:agent-team` / `include:tool-agent-team` / `include:ui-agent-team` 全部 `enabled+active` |
| `bundle missing: dsh-experimental-plugin-market-bundle` | XX | **误报** | `include:plugin-market`、`include:ui-plugin-market` 均 active |
| `bundle missing: dsh-experimental-auto-review` | XX | **误报** | `include:auto-review` active |
| `bundle missing: dsh-experimental-inspector-profile` | XX | **误报** | `include:experimental-inspector`、`include:session-inspector` active |
| `bundle missing: dsh-personalized-recommendations` | XX | **误报** | `include:creation-recommendations`、`include:plugin-recommendations` + 对应 UI 均 active |
| `port 59574 is in use` | -- | **正常** | 该端口正是当前运行中的 GUI 本体 |
| `no HTTP 200 on port 59574` | -- | **正常** | 实测 `HTTP 401`（0.0035s），API 需要鉴权，服务存活 |
| `dir missing: scripts` | -- | 正常 | 首次启动自动创建，非必需 |

**结论：环境健康。7 个 Fail 全部为「桌面版安装形态 + 工具默认参数」导致的误报，无一需要修复。**

之所以判定那 5 个 "bundle missing" 是误报而不是真缺失：`plugin_manager list_plugins` 显示这些 entry 的 `fiberPhase` 为 `active`。模块从 Electron 自带的 `node_modules` 解析，而非 profile 目录，而 `dsh_doctor` 只检查 profile 目录，所以报"缺失"。

**因此不执行 `pnpm install` 修复**：当前安装是完好的，在一个能正常工作的 profile 上重跑安装会带来无谓的中断风险。

## 3. 必需能力盘点

| 能力 | 提供方 | 状态 |
|---|---|---|
| Shell / 子进程执行 | `dsh-ops` → `ops_bash` | ✅ |
| 文件读/写/编辑 | `ops_inspect_local_file` / `write` / `edit` | ✅ |
| 文件检索（glob/grep） | `ops_glob` / `ops_grep` | ✅ |
| Python 执行 | 系统 Python 3.11 + 项目内 venv | ✅ |
| 二进制分析 | Python (`zstandard`, `struct`, `numpy`) | ✅ |
| Web 搜索/抓取 | `dsh-free-search` + `web_fetch` | ✅ |
| 后台长任务 | `job_output` / `job_kill` | ✅ |

## 4. 插件冲突分析

`list_plugins` 总数 **235 条 entry**（本次审计时的快照；启用 `dsh-python-env` 后为 **236**）；`list_bundles` 共 **54 个 bundle**。

### 4.1 已知的"重复执行器"——已由上游解决，无需动作

下列内置工具插件全部处于 **disabled**，功能已被 `dsh-ops` 的 `ops_*` 工具族取代：

```
tool-bash, tool-pwsh, tool-jobs, tool-fs, tool-fs-search,
tool-web, tool-todo, tool-goal, tool-skill,
tool-subagent, tool-subagent-control, tool-subagent-fork,
tool-workflow, tool-executor-ptc, tool-plugin-manager, fs-observation-policy
```

即：**不存在两套同时生效的 shell 执行器或文件工具**。这是刻意设计（`dsh-base` → `dsh-web-app` 的 bundle `overrides` 列表里显式覆盖了这些 rowId），不是故障。

### 4.2 沙箱后端

- `bash-sandbox` = disabled，`pwsh-sandbox` = enabled → 当前实际走 `dsh-bash-sandbox` 之外的路径（`ops` 自带 niubash）。
- 未发现同时生效的沙箱后端冲突。

### 4.3 插件市场/管理器并存

同时启用：`dshmarket`（dsh-m）、`plugin-market`+`ui-plugin-market`（内置市场）、`plugin-manager`+`ui-plugin-manager`（内置管理器）、`@jorinyang/dsh-doctor`。
另有 `dsh-m`(另一市场) 处于 disabled。

判定：内置 `plugin-manager` 是 profile 管理的**唯一权威**（其 entry `readOnlyReason = management-required`），其余是市场/诊断，职责不重叠，**不构成冲突**。

### 4.4 功能性冲突扫描结果

逐一检查后，**没有发现需要 disable 的冲突插件**。理由：任何 disable 都会减少现有可用工具，而当前工具集已在正常工作。

## 5. 结论

- Node ≥ 24.9.0 ✅；`dsh` 无 CLI 属桌面版正常形态，不阻塞。
- 环境 35 项通过；7 项"失败"经核实全为误报。
- 无冲突插件需要禁用。
- 需要**启用** `dsh-python-env`（已安装但默认关闭），见 `plugin_changes.md`。
