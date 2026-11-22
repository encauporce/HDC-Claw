---
name: harmonyos-hdc
description: >-
  Pure-Python HarmonyOS NEXT / 6.0 HDC wireless device control & automation
  toolkit (HDC-Claw v5.0). Everyday default: Brain delegates intent to the
  Cerebellum (`decision_loop.py` `--goal` / `--queue` + `--wait-event`); Brain
  uses direct single-hop commands (`observe`/`step --observe-after`/`batch`/
  `long-snapshot`) only for hard rescues, precision ops, or Key-free fallback.
---

# HarmonyOS HDC Device Automation (`HDC-Claw` v5.0)

`hdc-claw` is a model-agnostic **Hand** toolkit (`pip install -e ".[uied]"` enables offline pure-OpenCV UIED alongside native `dumpLayout`). Global flags on every command: `--host <ip> --port <port> [--scan] [--no-daemon] [-q] [--output <path>]`.

## 0. Brain–Cerebellum–Hand Operating Rules (Read First)

1. **Everyday Routine = Brain Gives Intent Only, Cerebellum Drives (`Priority 1`)**:
   - For normal app navigation, searching, browsing, form filling, or multi-app comparisons, **do NOT micromanage clicks/swipes from the Brain**.
   - Hand the **intent** (`--goal` or `tasks.json`) to the Cerebellum (`scripts/decision_loop.py`), which sees raw + `#id`-annotated screenshots, runs dual `dumpUI + UIED` grounding with badge collision avoidance, and executes fused `step(..., observe_after=True)` loops autonomously.
   - *(Fallback if `GEMINI_API_KEY` / `google-genai` is unavailable: spawn a fast subagent as Cerebellum or use Section 2 direct commands.)*
2. **Hard / Escalated / Precision Ops = Brain Uses Direct Commands (`Priority 2`)**:
   - Step in with direct `hdc-claw` CLI commands **only when**:
     - **Cerebellum failed or handed off** (`handoff` / `max_steps` / `stopped` / `error`): inspect `final_screen` (and `annotated_path` if needed; keep `trace.json` summarized rather than dumping raw JSON into context), then either execute a surgical `step` / `batch` rescue or hot-append a clearer retry card into `tasks.json`.
     - **Specialized / precision operations**: zero-inertia `screen --mode long-snapshot`, file transfer `deliver-file`, exact `batch` macros, ambiguous captchas/sliders, or irreversible actions (`确认收货`, `立即付款`) paused by `--safe-handoff`.
3. **Wake & Verification Discipline**:
   - Set `hdc-claw screen --mode keep-awake --timeout-ms 1800000` before automated runs and restore `hdc-claw screen --mode normal` (or pass `--restore-normal`) afterwards.
   - Always `read_file` on final `final_screen` / `screenshot_path` before quoting prices or results; never guess lockscreen PINs.

## 1. Priority 1 — Everyday Default: Delegate Intent to Cerebellum (`scripts/decision_loop.py`)

Multi-backend support via `--backend auto|systemone|lmstudio|gemini`:
- **Local Zero-Key Decision Model (`systemone`, e.g. LM Studio `vllm-d3-flash`)**: auto-detects `http://127.0.0.1:8899/v1/systemone` (or auto-launches LM Studio's downloaded `vllm-d3-flash-GGUF` via bundled `llama-server.exe` with `-ub 6144`); requires zero cloud keys or `google-genai`.
- **Local LM Studio Chat/Vision VLM (`lmstudio`)**: connects to `http://127.0.0.1:1234/v1` (or `--base-url`) using OpenAI-compatible JSON schema outputs.
- **Cloud Gemini (`gemini`)**: `gemini-decision-1` (`GEMINI_API_KEY` + `pip install google-genai`).
All backends use dual `dumpUI + OpenCV UIED` grounding, diagonal-intersection `#id` badges, and dual-image (`raw + annotated`) inputs with `--safe-handoff` ON by default.

- **Single Intent (`--goal`)**:
  ```powershell
  python "<skill_dir>\scripts\decision_loop.py" --app com.taobao.taobao4hmos --ability Taobao_mainAbility --max-steps 8 --input-text "nova15pro" --forbid 确认收货 立即付款 --restore-normal --goal "1)若有弹窗先关闭; 2)点顶部搜索框用 tap_and_type 输入 nova15pro 提交; 3)仅当结果页清晰展示商品及价格时才选 goal_reached"
  ```
- **Multi-Task Queue (`--queue tasks.json`) + Parallel Brain ∥ Cerebellum Watcher (`--wait-event`)**:
  Write a JSON task list (`id`, `app`, `goal`, `input_text`, `forbid`, `extra_actions`, `on_fail`: `"pause"|"continue"`; plus optional `"kind": "step"` for deterministic steps) and run `--queue tasks.json --restore-normal` in background:
  - **Fail-fast (`"on_fail": "pause"`, default)**: pauses immediately on any non-`goal_reached` step and wakes the Brain.
  - **Parallel overlap (`"on_fail": "continue"`)**: launch the **0-AI watcher** alongside the queue:
    ```powershell
    python "<skill_dir>\scripts\decision_loop.py" --wait-event tasks.json --on fail --after-seq 0
    ```
    When task #1 fails while task #2/#3 keep running on the phone, `--wait-event` exits immediately with `event` + `next_seq`. Brain inspects `final_screen`, calls `append_queue_tasks` (or edits `tasks.json`) to append a retry card, and re-arms `--wait-event --after-seq <next_seq>` in parallel.
- **Goal Phrasing**: Write **unconditional sequential stages** in `--goal`; pass `--extra-actions` JSON for dynamic gestures (`swipe` SKU bars, `long_click` copy) using `{cx}/{cy}/{pw}/{ph}/{box_id}`.

## 2. Priority 2 — Hard Rescues, Precision Ops & Key-Free Fallback (`hdc-claw` CLI)

Use these directly only when rescuing a stuck Cerebellum stage, handling precision/irreversible/long-page operations, or running without `decision_loop.py`:

1. **Observe Once + Fused Step Loop (`observe` + `step --observe-after`)** — *1 on-device pipeline (`action + settle + snapshot + dumpLayout`)*:
   - `hdc-claw observe [--preset fast|hd] [--ground auto|native|uied|yolo|yolo_only|yolo_uied|off]`
   - `hdc-claw step --action tap --target-id 17 [--forbid 确认收货] --observe-after`
   *(Also supports `tap_and_type --target-id N --text ...`, `swipe --direction up|down|left|right`, `key --val Back|Home`, `launch`, `batch`, or `--json '{...}'`.)*
2. **High-Compression Closed-Loop Combos (`batch` / `input-text` / `tap -F`)**:
   - `hdc-claw batch --steps '["tap-text 搜索", "wait-text 历史 4.0", "tap-text 清空"]' -F auto`
   - `hdc-claw input-text --target-text "搜索" --text "关键词" --clear-first --submit -F auto`
   - `hdc-claw tap --text "设置" -F auto [--preset fast|hd]` / `launch --app "淘宝" -F auto` / `swipe --direction up --keep-ms 220 -F auto` / `key --val Back -F auto`
3. **Zero-Inertia Long Page Slices (`screen --mode long-snapshot`)** — *dense multi-page reading without inertial drift*:
   - `hdc-claw screen --mode long-snapshot --pages 4 --keep-ms 220 [--preset fast|hd]`
4. **File Handoff (`deliver-file`)**:
   - `hdc-claw deliver-file --file C:\path\to\file.ics --open-with "日历"`

## 3. Connection, Admin & Deep Reference

- Connect & manage: `connect --host <ip> --port <port> [--scan]`, `daemon --action status|start|stop`, `dump-ui [--filter <re>] [--use-cache]`, `shell --cmd "..."`, `push/pull`, `install --hap`, `clean-temp`, `config --output-dir <dir>`, `skill install|status [--target <dir>]`.
- Full schemas (`tasks.json`, `--wait-event`, `--extra-actions`, `HdcController` Python SDK): [references/commands.md](references/commands.md).
