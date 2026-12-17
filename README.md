# HDC-Claw v5.0 🐾

[![Status: Archived](https://img.shields.io/badge/Status-Archived%20(Superseded%20by%20Live--Stream%20Agents)-lightgrey.svg)](#status-archived)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Python 3.9+](https://img.shields.io/badge/python-3.9+-green.svg)](https://www.python.org/downloads/)
[![HarmonyOS](https://img.shields.io/badge/HarmonyOS-NEXT%20%2F%206.0-red.svg)](https://developer.huawei.com/consumer/cn/harmonyos/)
[![Android](https://img.shields.io/badge/Android-Pure--Python%20ADB-3DDC84.svg)](https://developer.android.com/tools/adb)
[![OpenHarmony](https://img.shields.io/badge/Protocol-OpenHarmony%20HDC-orange.svg)](https://gitee.com/openharmony)
[![Version: v5.0.0](https://img.shields.io/badge/Version-v5.0.0-brightgreen)](https://github.com/encauporce/HDC-Claw)

**Pure-Python HarmonyOS NEXT / 6.0 (HDC) & Android (ADB) Automation Toolkit, Stateful KV Zero-Box XY Cerebellum, and Multimodal Decision Benchmarks.**

Zero external binaries (`hdc.exe` / DevEco Studio / SDK not required for HarmonyOS; pure-Python ADB wire protocol client in `src/hdc_claw/adb_core.py`). Zero LLM vendor lock-in inside `src/hdc_claw/`. Native RSA-3072 handshake, persistent keep-alive daemon (`<15ms` latency), kernel-level `/bin/uinput` & ADB input injection, **Dual Grounding (`dumpLayout` / Android XML + OpenCV UIED + YOLO) & Zero-Box 26-Bin XY (`Y→X|Y` + `nbr3`)**, **Stateful 3-Partition KV (`seq 0/1/2`) Cerebellum**, **Single-Shot Fused `step --observe-after`**, and a portable `harmonyos-hdc` Agent Skill (`hdc-claw skill install`).

[中文文档](#中文文档) | [English Documentation](#english-documentation) | [Research & Benchmarks](docs/RESEARCH_AND_LESSONS.md)

> [!NOTE]
> <a name="status-archived"></a>**Project Status — Archived / Discontinued (2026-12)**:
> With the arrival of real-time live-video-stream Computer Use agents (e.g., OpenAI **Skydive**), step-by-step static screenshot loops and discrete coordinate-grounding workarounds on small VLMs have been superseded in paradigm. Active feature development on HDC-Claw is now **archived**. The pure-Python HarmonyOS NEXT (`hdc`) & Android (`adb`) driver layers, `HdcController`, and the complete research & 4-model benchmark archive ([`docs/RESEARCH_AND_LESSONS.md`](docs/RESEARCH_AND_LESSONS.md)) remain open-source for reference and reuse.

---

### 🆕 What's New

- **Dual-Driver Parity (`hdc` + Pure-Python `adb`)**:
  - `src/hdc_claw/adb_core.py` speaks the ADB server TCP wire protocol (`127.0.0.1:5037`) directly, translates Android `uiautomator` XML into the unified HarmonyOS layout schema, matches `keep_ms` scroll damping, resolves logical `wm size` cleanly even with `--ground off`, and handles zero-APK Unicode input fallbacks (including Android 10 `rc=0` silent error detection).
  - Manage multiple devices effortlessly via `--driver hdc|adb`, `--device <name>`, and `hdc-claw config --add-device ...`.
- **Stateful KV Cerebellum & Zero-Box 26-Bin XY (`skills/harmonyos-hdc/scripts/d3_stateful_server.py`)**:
  - Dedicated `llama.cpp` ctypes engine (`systemone-kv`) with 3-partition KV cache (`seq 0` append-only clean history with single red-box action markers, `seq 1` ephemeral scoring fork, `seq 2` conditional axis/curation fork), two-stage frame curation (`q_new_useful` + terminal `q_keep_extra`), and **26-bin `A..Z` `nbr3` Zero-Box XY** (`Y→X|Y` conditional localization).
  - Built-in safety guards: 2-cycle `A->B->A->B` oscillation breaker, vertical scroll ping-pong guard, separate `wait_loading` streak limit, and dual-axis flat-XY confidence handoff.
- **Model-Agnostic `observe` + Fused `step --observe-after` (`HdcController`)**:
  - `hdc-claw observe` captures compressed JPEG + UI tree + numbered targets (`#1..#N`) in a single daemon round-trip.
  - `hdc-claw step --observe-after` executes **action + settle + next screen capture + UI tree** in one pipeline, cutting closed-loop round-trips in half.
- **Research Archive & Reproducible Benchmarks**:
  - See [`docs/RESEARCH_AND_LESSONS.md`](docs/RESEARCH_AND_LESSONS.md) for the full 6-track technical exploration archive, 5 real-device failure forensic case studies, and [`benchmarks/`](benchmarks/) for reproducible scripts.

---

<a name="english-documentation"></a>
## English Documentation

### 🚀 Installation

```bash
git clone https://github.com/encauporce/HDC-Claw.git
cd HDC-Claw

# Recommended: core + offline pure-OpenCV UIED visual boxing
pip install -e ".[uied]"

# Minimal install (native dumpLayout tree only, no OpenCV/NumPy)
pip install -e .
```

Verify installation:

```bash
hdc-claw --version   # -> hdc-claw 5.0.0
```

**Install the Agent Skill (`harmonyos-hdc`)** so your AI coding agent discovers the commands automatically:

```bash
# Default target: ~/.gemini/config/skills/harmonyos-hdc
hdc-claw skill install

# Or install into Claude Code / Codex / Cursor / custom workspace skill folder:
hdc-claw skill install --target ~/.claude/skills/harmonyos-hdc
hdc-claw skill install --target ~/.codex/skills/harmonyos-hdc
```

---

### 🤖 Brain–Cerebellum–Hand Operating Model

1. **Everyday Default — Brain Gives Intent Only, Cerebellum Drives (`scripts/decision_loop.py`)**
   - For routine app flows (launching, searching, browsing, multi-app price comparison), the main Agent (**Brain**) simply delegates **intent** (`--goal` or `--queue tasks.json`) to the **Cerebellum** (`--backend auto|systemone|lmstudio|gemini`) instead of micromanaging step-by-step clicks.
   - Supports **local zero-API-key decision models** (e.g., LM Studio's `vllm-d3-flash` over `/v1/systemone` with auto-start helper on `127.0.0.1:8899`, or general VLMs on `127.0.0.1:1234/v1`) as well as cloud `gemini-decision-1`.
   - Sends **both** un-occluded original + `#1..#N` annotated images, and pairs `--queue tasks.json` with the **zero-LLM** `--wait-event` watcher so the Brain only wakes on final completion or specific failures.
2. **Escalation / Precision / Key-Free Fallback — Brain Uses Direct Commands (`hdc-claw` CLI / `HdcController`)**
   - The Brain steps in directly with `observe` / `step --observe-after` / `batch` / `screen --mode long-snapshot` / `deliver-file` only when rescuing a stuck/handed-off Cerebellum stage, handling delicate/irreversible ops, reading dense multi-page slices, or running in a 100% Key-free setup (any VLM/LLM acts as Brain+Eye directly — `src/hdc_claw/` itself has zero AI SDK dependencies).

---

### 🔌 Device Prerequisites

1. On the HarmonyOS device, turn on **Developer options → Wireless debugging**, and note the `IP:port`.
2. Ensure PC and phone/tablet are on the **same LAN / hotspot** (no USB transport in this pure-Python wireless client).
3. Run `hdc-claw --host <ip> --port <port> connect` (or `--scan` to probe `30000-49999`), and accept the **HDC debugging authorization** prompt (RSA-3072) on the device.
4. Keep the screen awake during automated runs (`hdc-claw screen --mode keep-awake --timeout-ms 1800000`) and restore afterwards (`hdc-claw screen --mode normal`).

---

### 💻 Quick CLI Workflow

```powershell
# 1. Connect and inspect grounded boxes (#1..#N via dumpUI + OpenCV UIED)
hdc-claw --host 192.168.1.115 --port 35429 connect
hdc-claw observe --preset fast --ground auto

# 2. Act on #id and capture next frame in ONE fused on-device pipeline
hdc-claw step --action tap --target-id 17 --observe-after
hdc-claw step --action tap_and_type --target-id 4 --text "DDR5 32G" --observe-after

# 3. Single-hop combo / input / closed-loop primitives
hdc-claw launch --app "淘宝" -F auto
hdc-claw input-text --target-text "搜索" --text "关键词" --clear-first --submit -F auto
hdc-claw batch --steps '["tap-text 搜索", "wait-text 历史 4.0", "dump-diff"]' -F auto
hdc-claw swipe --direction up --keep-ms 220 -F auto
hdc-claw screen --mode long-snapshot --pages 4 --keep-ms 220

# 4. Multi-device profiles (HarmonyOS HDC + Android ADB)
hdc-claw config --add-device phone --device-driver adb --device-serial 192.168.1.50:5555
hdc-claw config --add-device matepad --device-driver hdc --device-host 192.168.1.100 --device-port 35429
hdc-claw --device phone observe --preset fast --ground auto

# 5. Change default output dir (defaults to ~/.gemini/)
hdc-claw config --output-dir D:\hdc_runs
```

---

### 📊 Research & 4-Model Benchmarks

Full technical evolution, abandoned vs adopted explorations, and failure forensics are documented in [**`docs/RESEARCH_AND_LESSONS.md`**](docs/RESEARCH_AND_LESSONS.md) (reproducible scripts in [`benchmarks/`](benchmarks/)).

5-target real UI 26-bin Zero-Box XY benchmark (`720×1558`, `nbr3` interpolation):

| Model / Mode | Mean Pixel Error | Action Acc (`tap`) | Step Latency | Notes |
| :--- | :---: | :---: | :---: | :--- |
| **`gemini-decision-2`** (`1-call Act+Y+X`) | **13.3 px** | 5/5 (`0.82–0.99`) | 869.9 ms avg | Best accuracy (`~$0.00027/step`); keep to 1 current frame + text history |
| **`vllm-d3-mini-Q4_K_M`** (`2Q X+Y` / Prod `Y→X\|Y`) | 26.0 / 38.4 px | 5/5 | ~590–665 ms | Sweet spot for local Zero-Box 26-bin XY |
| **`vllm-d3-flash-Q8_0`** (`2Q X+Y` + Stateful KV) | 28.6 px | 5/5 | ~870–979 ms | Best local multi-frame Stateful KV (`3/3` synthetic oracle) |
| **`LiquidAI/d1-2B-Q8_0`** (`1-call Act+Y+X`) | 59.2 px | 5/5 (`0.51–0.98`) | **227–243 ms** | Non-causal single-`ubatch` (`pos_max=-1`), ultra-fast single-frame router |

---

### 📦 Subcommand Reference (All 20 Subcommands)

Matches `hdc-claw --help` (`src/hdc_claw/cli.py`):

| Subcommand | What it does |
| :--- | :--- |
| `observe` | Single-session capture of compressed JPEG + `dumpLayout` + dual/native/UIED `#1..#N` grounding |
| `step` | Execute canonical action (`tap`, `tap_and_type`, `swipe`, `key`, `launch`, `wait`, `shell`, `batch`), optionally fused with `--observe-after` |
| `connect` | Handshake, optionally `--scan` `30000-49999`, and warm up daemon |
| `daemon` | Manage keep-alive multiplexer on `127.0.0.1:18710` (`--action start\|stop\|status\|serve`) |
| `shell` | Execute a device shell command over `CMD_UNITY_EXECUTE (1001)` |
| `dump-ui` | Dump HarmonyOS UI layout tree (semantic-compact by default) |
| `tap` | Locate element by `--text`/`--key` (warm cache) or `--x`/`--y`, tap via `uinput`, optional `-F` feedback |
| `input-text` | UTF-8 text injection (`--target-text` / `--x --y`, `--clear-first` [`Ctrl+A`+`Del`], `--submit`, `--hide-keyboard`) |
| `batch` | Run multiple deterministic steps in one session (`tap-text`, `wait-text`, `click`, `swipe`, `text`, `sleep`, …) |
| `launch` | Launch app by Chinese/English alias or bundle name (`--list-apps`) |
| `swipe` | Zero-inertia `-k 220ms` directional or coordinate swipe (`--direction up\|down\|left\|right`) |
| `key` | Send key event (`Back`, `Home`, `2054`, …) |
| `screen` | `keep-awake`, `performance`, `normal`, `snapshot`, `ground`, or zero-inertia `long-snapshot` |
| `push` / `pull` | Binary-clean file transfer with SHA256 verification on push |
| `install` | Push and install a local `.hap` package |
| `deliver-file` | Deliver local file to HarmonyOS public Download folder and optionally open with target app |
| `clean-temp` | Clean leftover device `/data/local/tmp` images/UI dumps |
| `config` | Configure default output directory (`--output-dir`) |
| `skill` | Sync or inspect canonical `harmonyos-hdc` agent skill installation (`install` / `status` / `--target`) |

Global flags on every command: `--host`, `--port`, `--scan`, `--no-daemon`, `-q` / `--quiet-stdout`.

---

### 🐍 Python SDK Usage

See `examples/` for runnable scripts:
- [`examples/v5_controller_and_step.py`](examples/v5_controller_and_step.py) — `HdcController` with `observe()`, fused `step(..., observe_after=True)`, and 0-device-call `reground()`.
- [`examples/quick_start.py`](examples/quick_start.py) — Low-level `resolve_session` + `dump_ui_tree` + closed-loop tap.
- [`examples/agent_closed_loop.py`](examples/agent_closed_loop.py) — Warm cache lookup + `run_long_screen` zero-inertia slices.

```python
from hdc_claw import HdcController

with HdcController(host="192.168.1.115", port=35429) as ctrl:
    obs = ctrl.observe(preset="fast", ground="auto")
    res = ctrl.step({"action": "tap", "target_id": obs["targets"][0]["id"]}, observe_after=True)
    local_uied = ctrl.reground(obs, ground="uied")  # 0 device calls
```

---

### ⚠️ Known Limitations

- **Wireless HDC only**: No USB transport; device and host must share an L2 LAN/hotspot.
- **Ephemeral port**: Port changes when Wireless debugging restarts; re-run `connect`.
- **Secure PIN lockscreens**: `uitest snapshot_display` returns black frames on secure lockscreens; ask the user to unlock physically.
- **Default artifact dir (`~/.gemini/`)**: Legacy default output dir (`hdc_last_output.json`, `hdc_last_observe.json`, `hdc_daemon.log`), customizable anytime with `hdc-claw config --output-dir <dir>`. Does not imply runtime dependency on Gemini when using core `hdc-claw`.

---

<a name="中文文档"></a>
## 中文文档

> [!NOTE]
> **项目状态说明 — 已归档 / 停止迭代（2026-12）**：
> 随着以 OpenAI **Skydive** 为代表的实时视频流 Computer Use 范式出现，基于「静态单步截图 + 小模型离散坐标定位/标注工程代偿」的路线已被新一代原生端到端模型降维替代，本项目现已**正式归档并停止功能迭代**。纯 Python 鸿蒙 (`hdc`) / 安卓 (`adb`) 双驱动底座、`HdcController` 以及完整的实验复盘与 4 模型基准记录（[docs/RESEARCH_AND_LESSONS.md](docs/RESEARCH_AND_LESSONS.md)）继续保留开源，供参考与复用。

### 🌟 核心特性（v5.0 架构总览）

- **纯 Python 零外部二进制依赖**：内置 HDC Socket 协议与 RSA-3072 握手鉴权，无需 `hdc.exe`、DevEco Studio 或 OpenHarmony SDK。
- **核心工具包 100% 模型中立（Model-Agnostic）**：`src/hdc_claw/` 不包含任何大模型厂商 SDK，任何 Agent（Claude Code、Codex、Cursor、Gemini CLI、OpenCode、Antigravity 等）都可直接作为“大脑+眼睛”通过 CLI 或 `HdcController` 驱动真机。
- **单发融合管道（`observe` / `step --observe-after`）**：将 `动作执行 + 等待稳定 + snapshot_display + dumpLayout` 压进 **1 条设备端 Shell 管道**；`HdcController.reground()` 支持 **0 次设备通信**本地重算视觉框。
- **默认双通道标框 + 避让防遮挡（`dumpUI + OpenCV UIED`）**：安装 `hdc-claw[uied]` 后，`ground="auto"` 自动融合原生布局树控件与纯 OpenCV 视觉检测框，过滤顶部 OS 状态栏返回胶囊，并通过避让算法与白边描边放置 `#1..#N` 标号徽章，避免数字重叠盖字。
- **零惯性淘宝级长截屏（`-k 220`）**：通过 `uinput -T -m ... -k 220` 急停消除瀑布流惯性漂移，支持多切片长图采集。
- **内置可分发 Skill + 可选高速小脑脚本**：`skills/harmonyos-hdc/` 可通过 `hdc-claw skill install [--target <目录>]` 一键安装给其它 Agent；`scripts/decision_loop.py` 提供可选的双图 `gemini-decision-1` 自动小脑、`--queue` 多平台任务队列及零大模型依赖的 `--wait-event` 大小脑并行唤醒器。

---

### 📦 安装与给其他 Agent 接入

#### 1. 安装包本体

```bash
git clone https://github.com/encauporce/HDC-Claw.git
cd HDC-Claw

# 推荐：完整安装（含纯本地 OpenCV UIED 视觉检测）
pip install -e ".[uied]"

# 可选：仅当需要使用内置 scripts/decision_loop.py 自动小脑脚本时再装 google-genai
pip install google-genai
```

#### 2. 安装/同步 Skill 到你的 Agent 目录

```bash
# 安装到默认路径 (~/.gemini/config/skills/harmonyos-hdc)
hdc-claw skill install

# 若给其他 Agent 使用，可用 --target 指定其 Skill 目录：
hdc-claw skill install --target ~/.claude/skills/harmonyos-hdc
hdc-claw skill install --target ~/.codex/skills/harmonyos-hdc
```

#### 3. 真机无线连接一次即可开始

1. 手机端开启「开发者选项 → 无线调试」，记住 `IP:端口`。
2. 电脑与手机处于**同一局域网/热点**，执行连接并在手机弹窗点击允许调试：
   ```powershell
   hdc-claw --host <手机IP> --port <端口> connect
   ```
3. 跑前防息屏、跑后恢复：`hdc-claw screen --mode keep-awake --timeout-ms 1800000` / `hdc-claw screen --mode normal`。

#### 4. 大小脑协作分工规范（怎么让 Agent 用）

- **日常默认（大脑只给意图，小脑全权跑闭环）**：
  支持本地零 Key 的 LM Studio 决策模型（`vllm-d3-flash` 走 `/v1/systemone`，自动拉起或直连 `127.0.0.1:8899`）、本地 VLM（`127.0.0.1:1234/v1`）以及云端 `gemini-decision-1`（`--backend auto|systemone|lmstudio|gemini`）。主 Agent 只需把目标意图（`--goal` 或 `tasks.json`）交给 `decision_loop.py`，并用 `--wait-event tasks.json --on fail` 并行监听，小脑会自动完成双图识别与融合推进。
- **困难接管 / 精细动作 / 无 Key 兜底（大脑直接用命令）**：
  仅当小脑返回 `handoff` / `max_steps` 需救场、遇到高风险/验证码/精细长截屏（`long-snapshot`）/传文件（`deliver-file`），或无 `GEMINI_API_KEY` 环境时，才由大脑（或子 Agent）直接调用 `observe` + `step --observe-after` / `batch` / `input-text` 亲自控制。

---

### 🧪 运行单元测试与基准脚本

无需连接真机即可运行纯单元测试套件（**30 个用例**覆盖 HarmonyOS HDC 协议、Android ADB 驱动对等、UI 工具、缓存复用、双通道标框防重叠、`systemone-kv` 3 分区 KV、26 档 Zero-Box XY、震荡熔断与并行队列唤醒）：

```bash
python -m unittest discover -s tests -v
```

完整技术演进档案、模型架构对比、4 模型 26 档 XY 精度/延迟实测与故障复盘见 [docs/RESEARCH_AND_LESSONS.md](docs/RESEARCH_AND_LESSONS.md)，可复现评测脚本见 [benchmarks/](benchmarks/)。

---

### 📄 开源许可证

本项目基于 [MIT 许可证](LICENSE) 开源。
