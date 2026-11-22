# HDC-Claw v5.0 Command & Driver Reference

All subcommands accept global `--host <ip> --port <port> [--scan] [--no-daemon] [-q]` and optional `--output <path>` (defaults to `~/.gemini/hdc_last_output.json`).

## 1. Everyday Cerebellum & Queue Reference (`decision_loop.py`)

In normal workflows, the Brain specifies intent via `--goal` or `tasks.json` and lets `decision_loop.py` drive the phone. Supported backends (`--backend auto|systemone|lmstudio|gemini`):
- `--backend systemone [--systemone-url http://127.0.0.1:8899/v1/systemone]` — native `/v1/systemone` protocol for local `vllm-d3-flash` (auto-launches LM Studio's downloaded `vllm-d3-flash-GGUF` via bundled `llama-server.exe` with `-b 6144 -ub 6144` when port `8899` isn't already running; `--no-auto-start` to disable).
- `--backend lmstudio [--base-url http://127.0.0.1:1234/v1] [--model <id>]` — OpenAI-compatible `/v1/chat/completions` VLM endpoint.
- `--backend gemini` — `gemini-decision-1` (`GEMINI_API_KEY` + `google-genai`, default `--timeout-ms 12000`).

### Single-Intent Mode
`python scripts/decision_loop.py [--backend auto|systemone|lmstudio|gemini] --app <alias_or_bundle> --goal "<unconditional sequential stages>" [--input-text "..."] [--forbid 确认收货 立即付款] [--max-steps 8] [--preset fast|hd] [--timeout-ms 0] [--restore-normal]`

### Background Task Queue (`--queue tasks.json [--restore-normal] [--timeout-ms 12000]`)
Run multiple stage intents in one Keep-Alive session; outcomes + monotonic `event_seq`/`events` are written atomically under a file lock after each task so an external Brain can concurrently call `append_queue_tasks(...)` or append pending cards while the queue runs:
```json
{
  "auto_normal_screen": true,
  "tasks": [
    {"id": "jd", "app": "com.jd.hm.mall", "input_text": "ns2pro手柄", "goal": "...", "on_fail": "continue"},
    {"id": "tb", "app": "com.taobao.taobao4hmos", "ability": "Taobao_mainAbility", "input_text": "ns2pro手柄", "goal": "...", "on_fail": "continue"},
    {"id": "sku_check", "kind": "step", "step": {"action": "swipe", "direction": "down"}, "observe_after": true}
  ]
}
```
Each task gets updated with `"status"` (`goal_reached` | `handoff` | `stopped` | `max_steps` | `error`), `"reason"`, `"final_screen"`, `"annotated_path"`, `"readable_texts"`, and `"trace_path"`. On failure/handoff, inspect `final_screen` / `annotated_path` first rather than loading full `trace.json` into context.

### Parallel Brain ∥ Cerebellum Watcher (`--wait-event tasks.json`)
Zero-LLM watcher (no `google-genai` / `GEMINI_API_KEY` needed) that exits immediately to wake the Brain on matching queue events while `--queue` continues running subsequent tasks on the phone:
- `python decision_loop.py --wait-event tasks.json --on fail --after-seq 0 [--poll-ms 250] [--wait-timeout-sec 0]`
- `--on fail`: wakes on any non-`goal_reached` `task_done` or `queue_finished`.
- `--on any`: wakes on every `task_done` or `queue_finished`.
- Returns `{"event": {...}, "next_seq": N, "queue_status": "running|paused|idle", "tasks": [...]}` cleanly so the Brain can inspect failures, append retries via `append_queue_tasks` (or edit `tasks.json`), and re-arm `--wait-event --after-seq N`.

### `--extra-actions` Format
Pass inline JSON or a `.json` file path:
```json
[
  {
    "name": "swipe_sku_left",
    "when": "Horizontally swipe a product carousel or SKU row left at target_box height",
    "step": {"action": "swipe", "x": "{int(pw*0.82)}", "y": "{cy}", "x2": "{int(pw*0.18)}", "y2": "{cy}", "keep_ms": 220}
  },
  {
    "name": "long_press_copy",
    "when": "Long press target_box to open copy/context menu",
    "step": {"action": "long_click", "target_id": "{box_id}"}
  }
]
```

## 2. Brain Rescue, Precision Ops & Direct Driver Reference (`observe` / `step` / `HdcController`)

### `hdc-claw observe`
Single daemon round-trip capturing compressed JPEG + `dumpLayout` + native/UIED grounding (`#1..#N`).
- `--preset fast|hd` (`fast`: 720px/q=58; `hd`: 1000px/q=68)
- `--ground auto|native|uied|yolo|yolo_only|yolo_uied|off` (`auto`: runs BOTH `dumpLayout` native targets and pure-OpenCV UIED together when `hdc-claw[uied]` is installed; `yolo`/`yolo_only`: uses optional `hdc-claw[yolo]` OmniParser icon detector at `conf=0.03`; `yolo_uied`: fuses YOLO `conf=0.03` with UIED via `>60%` containment dedup; skips top OS status-bar pills and draws adaptive `G_adaptive_clean` `#1..#N` badges)
- `--out-dir <dir> --step-idx <n> --include-tree --full-res`

### `hdc-claw step`
Executes one canonical action against the latest `observe` snapshot (in-memory in `HdcController` or cross-process via `~/.gemini/hdc_last_observe.json`).
- Pass JSON via `--json '{"action":"tap","target_id":17}'` or `--stdin`, or CLI flags (`--action`, `--target-id`, `--x`, `--y`, `--direction`, `--text`, `--val`, `--app`, `--forbid`, `--observe-after`).
- Supported `action` values: `tap` (`click`/`double-click`/`long-click`), `tap_and_type` (runs `Ctrl+A` + `Del` clear + base64 input + Enter by default), `swipe` (`direction=up|down|left|right` or `x,y,x2,y2`, default dead-stop `--keep-ms 220`), `key` (`Back`/`Home`/`2054`), `launch`, `wait`, `shell`, `batch`.

### Python In-Process API
```python
from hdc_claw import HdcController

with HdcController(host="192.168.1.243", port=33743) as ctrl:
    obs = ctrl.observe(preset="fast", ground="auto")
    # Single-shot fused (action + wait + snapshot_display + dumpLayout in 1 shell pipeline):
    res = ctrl.step({"action": "tap", "target_id": 17}, observe_after=True)
    # CPU-only local UIED re-grounding on existing obs (0 device calls):
    uied_obs = ctrl.reground(obs, ground="uied")
```

## 3. Hand Atoms (`tap`, `swipe`, `key`, `input-text`, `launch`, `screen`, `dump-ui`, `batch`, `deliver-file`)

- **`tap`**: `--text <str> | --key <str> | --x <int> --y <int>` `[--action click|double-click|long-click] [--index N] [--fresh] [-F none|diff|summary|full|screen|both|auto|crop] [--annotate] [--preset fast|hd]`
- **`swipe`**: `--direction up|down|left|right | --x --y --x2 --y2` `[--duration 400] [--keep-ms 220] [-F ...]`
- **`key`**: `--val Back|Home|2054|...` `[-F ...]`
- **`input-text`**: `--text <utf8> [--target-text <str> | --x --y] [--clear-first] [--submit] [--hide-keyboard] [-F ...]` (`--clear-first` sends `Ctrl+A` + `Del` before typing).
- **`launch`**: `--app <alias_or_bundle> | --bundle <id> [--ability <name>] [--list-apps] [-F ...]` (prioritizes `mainElementName` automatically).
- **`screen --mode ...`**:
  - `snapshot` / `ground` (`--preset fast|hd`, `--full-res`; defaults to compressed `fast` `720px/q=58`, `hd` / `--full-res` recommended when dense/small text needs clarity)
  - `long-snapshot [--pages 4] [--keep-ms 220] [--preset fast|hd]` (zero-inertia scroll + native slices; defaults to `fast`)
  - `keep-awake [--timeout-ms 1800000]` / `performance` (mode 602) / `normal` (mode 600 + default timeout)
- **`dump-ui`**: `[--filter <regex>] [--raw] [--use-cache] [--include-statusbar]`
- **`batch`**: `--steps '["tap-text 搜索", "wait-text 历史 4.0", "dump-diff"]' [-F auto]`
- **`deliver-file`**: `--file <path> [--open-with <app>]`

## 4. Admin & Skill Sync (`connect`, `shell`, `push`, `pull`, `install`, `clean-temp`, `daemon`, `config`, `skill`)

- `hdc-claw connect --host <ip> --port <port> [--scan]` (daemon runs on `127.0.0.1:18710`, log at `~/.gemini/hdc_daemon.log`)
- `hdc-claw config --output-dir <path>`
- `hdc-claw clean-temp [--keep-b64]`
- `hdc-claw skill install [--target <dir>]` — syncs canonical `skills/harmonyos-hdc/` (default `~/.gemini/config/skills/harmonyos-hdc/`).

## 5. Device Safety & Environment Notes

- **Lockscreen**: `uitest snapshot_display` captures blank/black on secure PIN screens; `power-shell wakeup` cannot unlock. Stop and request physical unlock.
- **Git Bash on Windows**: Prefix `MSYS_NO_PATHCONV=1` when passing remote paths like `/data/local/tmp/...`, or run from PowerShell.
