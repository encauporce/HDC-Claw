---
name: harmonyos-hdc
description: >-
  Pure-Python HarmonyOS NEXT / 6.0 + Android ADB device automation toolkit
  (HDC-Claw v5.0). Supports visual cerebellum loops (`decision_loop.py` via
  `systemone-kv`) with parallel Brain task queueing (`--queue` + `--wait-event`)
  and direct `hdc-claw` CLI precision ops.
---

# HarmonyOS HDC & Android ADB Automation (`HDC-Claw` v5.0)

`hdc-claw` is a model-agnostic device automation toolkit (`--driver auto|hdc|adb`, `--device <profile>`, `--serial <id>`, `--host <ip>`, `--port <port>`, `-q`). Global commands omit `--driver` to use the active profile in `~/.gemini/hdc_config.json`.

## 1. Device & Package Discovery (HDC & ADB)

- **Check Connection & Profiles**: `hdc-claw config --list-devices` | `hdc-claw connect [--driver adb --serial <id> | --host <ip> --port <port>]`
- **Find Installed App Packages**:
  - HarmonyOS (`hdc`): `hdc-claw -q shell --cmd "bm dump -a" | findstr /i "<keyword>"`
  - Android (`adb`): `hdc-claw -q shell --cmd "pm list packages -3" | findstr /i "<keyword>"`
- **Built-in Chinese App Aliases** (usable in `app`): `微信`, `淘宝`, `京东`, `拼多多`, `支付宝`, `QQ`, `腾讯会议`, `微信读书`, `抖音`, `小红书`, `哔哩哔哩` (`B站`), `美团`, `高德`.
- **Android 10 Unicode Note**: Zero-APK `adb` text input accepts ASCII/pinyin; non-ASCII raises `AdbError` if the ROM lacks `cmd clipboard` / root clipboard / `ADBKeyboard`.

## 2. Visual Cerebellum Workflow (`decision_loop.py`)

`decision_loop.py` (`--backend systemone-kv`) drives the phone step-by-step using a local visual classifier (`--d3-model flash|mini`), automatically wakes/keeps the screen on, and returns curated `event.evidence_images`, `event.trajectory`, and `event.readable_texts`. Keep each task's `goal` focused on **one linear visible stage** (avoid multi-branch `if/else` conditions or asking for UI elements you have not seen on screen).

### `tasks.json` Task Fields

| Field | Required | Meaning & Behavior |
| --- | --- | --- |
| `id` | Yes | Unique task card ID (e.g. `"search_app1"`, `"drill_detail"`) |
| `app` | No | App alias or package/bundle ID to launch. **Omit or leave `""` to continue in place from the current screen** (ideal for `--insert-next` follow-ups when an entry is already visible!) |
| `input_text` | Conditional | **Must be set whenever a task needs to type or search text** (text written only inside `goal` will not enable `type`) |
| `goal` | Yes | Single-stage visible objective and clear `goal_reached` stop condition |
| `forbid` | Recommended | Substrings blocked from clicking (e.g. `["提交", "付款", "退出登录", "删除"]`) |
| `max_steps` | No | Max steps for this card (default `12`) |
| `on_fail` | No | Set `"continue"` in multi-card queues so later cards still run if one hands off |

### A. Parallel Queue + Event Watcher (Recommended for Multi-App / Multi-Stage)

Write `tasks.json` (in Windows PowerShell, separate commands with `;` and pass `@file.json` paths rather than inline escaped JSON):
```json
{
  "auto_normal_screen": true,
  "tasks": [
    {"id": "app1", "app": "淘宝", "input_text": "目标商品", "max_steps": 12, "forbid": ["立即付款", "确认收货"], "goal": "关闭弹窗并搜索目标商品，看到结果列表后选 goal_reached", "on_fail": "continue"},
    {"id": "app2", "app": "京东", "input_text": "目标商品", "max_steps": 12, "forbid": ["去结算", "提交订单"], "goal": "关闭弹窗并搜索目标商品，看到结果列表后选 goal_reached", "on_fail": "continue"}
  ]
}
```
1. **Start the queue in the background** (`--keep-alive-sec 20` keeps the worker ready for follow-ups after initial cards drain):
   ```powershell
   python -u "<skill_dir>\scripts\decision_loop.py" --backend systemone-kv --d3-model flash --queue tasks.json --keep-alive-sec 20 --restore-normal
   ```
2. **Wait for the next completed card in the background** (after launching `--wait-event` in background, end your turn and wait for the completion notification; inspect returned `event.evidence_images` with `read_file`, steer the queue if needed, then re-arm with `--after-seq <next_seq>`):
   ```powershell
   python "<skill_dir>\scripts\decision_loop.py" --wait-event tasks.json --on any --after-seq 0
   ```
3. **Steer the live queue cleanly**:
   - Insert immediate follow-up (`--insert-next '@next.json'`): `... --queue tasks.json --insert-next '@next.json'`
   - Append to tail (`--append-task '@more.json'`), cancel (`--cancel-task <id|all>`), stop (`--stop-queue`), or check status (`--queue-status`).

### B. Single-Stage Shortcut (`--goal`)

```powershell
python -u "<skill_dir>\scripts\decision_loop.py" --backend systemone-kv --d3-model flash --app <pkg_or_alias> --max-steps 12 --input-text "<query>" --forbid 付款 提交 --restore-normal --goal "1)关闭弹窗; 2)搜索关键词; 3)看到目标列表选 goal_reached"
```

## 3. Direct CLI Precision Ops (`hdc-claw`)

Use directly for 1–3 step targeted rescues, known native-text taps, or long-page capture:
- `hdc-claw observe [--preset fast|hd] [--ground auto|native|uied|off]`
- `hdc-claw step --action tap --target-id 17 [--forbid 确认收货] --observe-after` *(supports `tap_and_type`, `swipe`, `key`, `launch`, `batch`, `--json`)*
- `hdc-claw tap --text "搜索" -F auto` | `hdc-claw input-text --target-text "搜索" --text "keyword" --clear-first --submit -F auto`
- `hdc-claw swipe --direction down --keep-ms 220 -F auto` | `hdc-claw key --val Back -F auto` | `hdc-claw dump-ui --filter "<regex>"`
- `hdc-claw screen --mode long-snapshot --pages 4 --keep-ms 220 --preset hd` *(preferred for scanning multi-page lists in one shot)*

## 4. Verification & Safety

- Always verify curated `event.evidence_images` / `final_screen` via `read_file` before reporting results.
- Never trigger irreversible actions (payment, checkout, form submission, account logout/delete) or guess lockscreen PINs.
- Always ensure screen power returns to normal (`--restore-normal` or `hdc-claw screen --mode normal`).
- Full command schemas & flags: [references/commands.md](references/commands.md).
