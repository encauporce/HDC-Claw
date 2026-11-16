---
name: harmonyos-hdc
description: >-
  Pure-Python HarmonyOS NEXT / 6.0 HDC (OpenHarmony Device Connector) wireless
  debugging client and Agent UI automation toolkit (v4.0). Implements the
  Brain (Main) – Cerebellum (Subagent) – Hand (hdc-claw) 3-layer architecture,
  5-part rolling handoff context, single-hop Compact Stdout feedback (eliminating
  redundant read_file turns), fast|hd VLM image presets, zero-inertia dead-stop
  scrolling (-k 220ms), device temp auto-cleanup, and a live daemon console.
---

# HarmonyOS HDC Wireless Debugging & Agent UI Automation (`HDC-Claw` v4.0)

## 1. Brain–Cerebellum–Hand 3-Layer Architecture (三层协同与分代接力规约)

| Layer | Role | Model / Tool | Responsibility |
| :--- | :--- | :--- | :--- |
| **大脑 (Brain)** | 主 Agent | High-tier model | 统筹全局规划、**唯一状态编辑者**、核验阶段产出并裁剪过时笔记 |
| **小脑 (Cerebellum)** | 子 Agent | `invoke_subagent` (`Model="flash"`) | 单棒 **8~10 步** 运动闭环，吸收所有中间截图，只带 4 段汇报退场 |
| **手 (Hand)** | `hdc-claw` | Pure-Python CLI (v4.0) | 物理操控 + **Compact Stdout 单跳直出** + `--preset fast|hd` 视觉压缩 |

### Delegation & 5-Part Rolling Context Rules
1. **Direct vs. Delegate**: Simple 1–2 command actions run directly in the Brain. Multi-step UI navigation, form filling, H5 workflows, or multi-slice reading MUST be delegated to a short-lived Cerebellum subagent (`Model="flash"`, or `"flash_lite"` for purely mechanical steps).
2. **Inline Cheat Sheet (Zero Cold-Start Turn)**: Paste the fixed 16-line 《手操作速查卡》 at the top of the subagent Prompt so it acts immediately on Turn 1 without wasting a `read_file` turn on `SKILL.md`.
3. **5-Section Prompt Order** (Brain edits & prunes every epoch):
   `1. 操作 Skills (固定速查卡) → 2. 大目标 → 3. 已完成阶段目标 → 4. 笔记 (已知信息 & 避坑) → 5. 本棒阶段目标 (+ 最新截图路径)`
4. **Triple Exit / Stop-Loss Cap**: Stop immediately on ① stage goal achieved, ② **~8–10 device commands**, or ③ same action failed **2 consecutive times**.

### Copy-Paste 5-Part Subagent Prompt Template
```text
## 1. 操作 Skills（固定《手操作速查卡》— 禁止调 read_file 读本说明书，直接执行 hdc-claw）
- 单跳直出（省轮次）：tap / input-text / launch / batch / screen 默认直接在终端打印 <=15 行高密度摘要与坐标；看到终端输出即可决策下一步，无需再调 read_file 读 hdc_last_output.json！
- 常用闭环指令：
  • 点击：hdc-claw tap --text "目标" -F auto [-W 0.5]
  • 输入：hdc-claw input-text --target-text "输入框" --text "内容" [--submit] -F diff
  • 连招（确定性多步必合并）：hdc-claw batch --steps '["tap-text A", "sleep 0.3", "tap-text B"]' -F auto
  • 看图：优先 -F diff；仅当视觉必要时加 -F auto / -F screen（默认 --preset fast 720px，仅小字密集阅读时加 --preset hd），用 read_file 看返回的 screen 路径。
- 退场铁律（满足任一立刻停止）：① 本棒阶段目标完成；② 已执行 8~10 条设备命令；③ 同一操作连续失败 2 次。
- 必须按 4 行格式向主 Agent 收口汇报：
  1) 完成情况：<达成 | 未完待续-到达步数上限 | 失败止损>
  2) 新事实：<本棒确认的页面信息/已填字段/进度>
  3) 新踩的坑：<无效坐标/弹窗/耗时规则>
  4) 最新状态：<最新截图路径 + 当前界面简述>

## 2. 大目标
<填写用户总目标与核心约束>

## 3. 已完成阶段目标
<填写之前经主 Agent 验收通过的阶段里程碑；首棒填“无”>

## 4. 笔记（已知信息 & 避坑）
<填写当前阶段相关账号/参数/避坑记录；过时信息由主 Agent 剔除>

## 5. 本棒阶段目标
<明确本棒唯一需攻克的子阶段目标与验收标志；如有交接截图请附 path>
```

---

## 2. Core v4.0 Architecture & Highlights

1. **Zero Binary Dependency**: Pure Python socket implementation of the HDC binary protocol; no `hdc.exe`, no DevEco Studio, no OpenHarmony SDK required.
2. **Compact Stdout Single-Hop Feedback (v4.0 Default)**: Action commands (`tap`, `input-text`, `launch`, `batch`, `ui`, `long-screen`, `shell`, `screen`) print a `<=15`-line summary directly to `stdout` so Cerebellum subagents skip redundant `read_file` calls (`--quiet-stdout` / `-q` suppresses inline summaries).
3. **Dual VLM Screenshot Presets (`--preset fast|hd`)**: `fast` (720px wide, q=58 Progressive JPEG, ~25–45KB, default for action feedback & `screen --mode snapshot`) and `hd` (1000px wide, q=68, default for `long-screen`).
4. **Single-Packet Binary-Clean Execution (`CMD_UNITY_EXECUTE = 1001` + `TCP_NODELAY`)** & **Local Keep-Alive Daemon (`127.0.0.1:18710`)**.
5. **Kernel-Level `/bin/uinput` Touch & Key Fast-Path** & **Warm UI Tree Cache**.
6. **Closed-Loop Feedback (`-F`)**: `diff`/`summary`/`full` (UI), `screen` (image), `both` (UI+image in one pipeline), `auto` (UI unless canvas-empty), `crop` (matched element region), plus `--annotate`.
7. **Taobao-Resilient Zero-Inertia Scrolling (`-k 220`) & Native Slices**.
8. **Device Temp Hygiene**, **Live Daemon Console**, **Zero-Config Outputs**, and **Correct Power Modes**.

---

## 3. Quick Start

```powershell
# 1. Connect and warm up the daemon
hdc-claw connect
hdc-claw screen --mode keep-awake --timeout-ms 7200000

# 2. Launch an app and get a post-launch summary in ONE command
hdc-claw launch --app "淘宝" -F summary

# 3. Tap by text and get a UI diff in ONE command
hdc-claw tap --text "我的淘宝" -F diff

# 4. UI diff + annotated screenshot from the same on-device pipeline
hdc-claw tap --text "我的订单" -F both --annotate

# 5. Auto feedback for mixed/canvas pages
hdc-claw tap --text "立即购买" -F auto

# 6. Crop the matched element only
hdc-claw tap --text "筛选" -F crop

# 7. High-compression snapshot (~55-80KB Progressive JPEG)
hdc-claw screen --mode snapshot

# 8. Long page capture with zero-inertia dead-stop scrolling
hdc-claw long-screen --pages 4
# -> Inspect slices (long_screen_slice_01.jpg, ...) piece-by-piece
```

---

## 4. Feedback modes in one line

| Mode | Returns |
|---|---|
| `-F diff` | Structured UI diff (`scene_changed`, added/removed elements, interactive targets) |
| `-F summary` / `-F full` | Post-action element list (50 / all) |
| `-F screen` | Compressed JPEG (`~/.gemini/hdc_last_feedback.jpeg`); add `--annotate` for boxes + IDs |
| `-F both` | UI diff **and** screenshot from one on-device pipeline |
| `-F auto` | UI when the tree has readable text; screenshot on canvas-only pages |
| `-F crop` | Only the matched element's region (`-F crop` requires `tap`/`input-text`) |

`-W <sec>` sets the settle wait (default 0.35 s; 0.8 s for `launch`). `--wait-change` re-dumps once after an extra 0.45 s for animations.

---

## 5. Output defaults

```powershell
hdc-claw config                              # show current output_dir
hdc-claw config --output-dir D:\hdc_runs     # set once; every later command reuses it
hdc-claw screen --mode snapshot              # -> D:\hdc_runs\hdc_last_screen.jpg
hdc-claw tap --text "搜索" -F diff --output tap.json   # explicit path still wins
```

A failed command overwrites the default JSON with `{"status":"error","subcommand":"...","error":"..."}` so you never read a stale success.

---

## 6. Daemon console

The window at `127.0.0.1:18710` prints one row per CLI command:

```text
TIME          ID    DUR     GAP      CMD
18:10:16.678  #001  2.15s   —        connect
18:10:20.114  #002  486ms   598ms    tap --text 搜索 -F diff
18:10:23.902  #003  2.76s   2.76s    dump-ui                     SLOW
```

- `DUR` = client end-to-end time; `GAP` = previous command end → this start (includes agent think time).
- `daemon --verbose` (or `HDC_DAEMON_VERBOSE=1`) adds per-op sub-lines; multi-op commands get a one-line ops summary by default.
- Full log: `~/.gemini/hdc_daemon.log` (UTF-8, rotates at 2 MB, keeps one backup).

---

## 7. Lock screen and safe operation

- **No remote unlock.** `power-shell wakeup` only lights the screen; the PIN page is a secure window. Never blind-tap PIN digits — repeated failures can lock the device. Ask the user for one physical unlock, then keep the screen awake.
- `uitest dumpLayout -i` exposes the bouncer tree and the 3x3+0 keypad geometry, but digit labels are blank and keys are not clickable — diagnostic only. `-i` also includes lock-screen notification text; delete the dump after use.
- `uitest screenCap` / `snapshot_display` on the PIN page are black except the status bar/home indicator (secure-layer mask).
- Prevent locking: `hdc-claw screen --mode keep-awake --timeout-ms 7200000` at session start; enable the developer option "充电时屏幕不休眠"; on a dedicated device, removing the lock-screen PIN is the zero-maintenance option.

---

## 8. Troubleshooting

- `Connection ... failed` → wireless debugging port rotated or the screen slept. Run `hdc-claw --scan connect`, then `hdc-claw screen --mode keep-awake`.
- Stale daemon holding a dead port → `hdc-claw daemon --action stop`, then re-connect (it respawns).
- `No UI element matched ...` → run `hdc-claw dump-ui` and inspect the scene; a system dialog or soft keyboard usually covers the target.
- Chinese in `--steps` JSON: quote the whole array with single quotes in Git Bash; nested single quotes need `'"'"'`.
- `pull`/`push` from Git Bash mangles remote absolute paths (`/data/local/tmp/...` → `C:/Program Files/Git/...`): prefix `MSYS_NO_PATHCONV=1` or run from PowerShell.
