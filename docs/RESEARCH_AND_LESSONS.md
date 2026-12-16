# HDC-Claw Research & Engineering Lessons

> **Scope**: Technical evolution, architectural tradeoffs, 4-model grounding/latency benchmarks, and production failure forensics distilled from building and real-device-testing **HDC-Claw** across HarmonyOS NEXT/6.0 (`hdc`) and Android (`adb`).

---

## 1. System Architecture Overview (Brain–Cerebellum–Hand)

HDC-Claw separates **high-level planning (Brain)**, **low-latency multimodal routing & discrete coordinate grounding (Cerebellum)**, and **protocol-level device control (Hand)**:

```mermaid
flowchart TB
    subgraph Brain["Brain Layer (Main Agent / Planner)"]
        B1["Task Decomposition & Phase Goals (tasks.json)"]
        B2["L0 Evidence Verification & Handoff Rescue"]
        B3["Streamlined SKILL.md Operational Manual"]
    end

    subgraph Queue["Orchestration Layer (decision_loop.py)"]
        Q1["Parallel Task Queue (--queue / --wait-event)"]
        Q2["Action Guards (2-Cycle Oscillation / Flat-XY / Wait-Loading)"]
        Q3["Two-Stage Frame Curation (q_new_useful + q_keep_extra)"]
    end

    subgraph Cerebellum["Cerebellum Layer (Local / Cloud VLM)"]
        C1["systemone-kv (d3_stateful_server.py, 127.0.0.1:8898)"]
        C2["3-Partition KV: seq 0 History / seq 1 Current / seq 2 Axis Branch"]
        C3["Zero-Box XY (26-bin A..Z + nbr3 + Y->X|Y) / SoM (G_adaptive_clean)"]
        C4["LM Studio / OpenAI-Compat / Gemini Decision Fallback"]
    end

    subgraph Hand["Driver Layer (src/hdc_claw/)"]
        H1["HdcController (fused step --observe-after / CPU reground)"]
        H2["LocalHdcDaemonServer (127.0.0.1:18710 keep-alive)"]
        H3["HDC Stack (protocol.py: RSA-3072 / uinput / uitest)"]
        H4["ADB Stack (adb_core.py: AdbSession / XML->OHOS / Unicode Fallback)"]
        H5["Vision & Grounding (vision.py / grounding.py / yolo_core.py / uied_core.py)"]
    end

    B1 --> Q1
    Q1 --> C1
    Q2 --> C1
    C1 --> C2
    C2 --> C3
    Q1 -. "Non-CUDA / Cloud Fallback" .-> C4
    Q1 --> H1
    H1 --> H2
    H2 --> H3
    H2 --> H4
    H1 --> H5
    C1 --> Q3
    Q3 --> B2
```

### Evolution Timeline

```mermaid
flowchart LR
    V1["v1.0.0\nPure-Python HDC Stack\nPersistent Daemon"] --> V33["v3.3\n-F Closed-Loop Feedback\nDaemon Telemetry"]
    V33 --> V4["v4.0.0\nBrain-Cerebellum Split\nCompact Stdout & fast|hd"]
    V4 --> V5["v5.0.0\nHdcController Fused step\nUIED Grounding & --queue"]
    V5 --> V51["v5.x\nG_adaptive_clean & YOLO+UIED\nLocal SystemOne / LM Studio"]
    V51 --> V52["Current\nsystemone-kv (seq 0/1/2)\nZero-Box 26-bin XY & HDC+ADB Parity"]
```

---

## 2. Six Technical Exploration Tracks (Adopted vs Pivoted/Abandoned)

| Track | Explored Approach | Measured Evidence | Verdict | Root Cause / Decision Rationale |
| :--- | :--- | :--- | :---: | :--- |
| **Box-Free Grounding** | Pure OpenCV UIED | `OSWorld-G` 8-case strict GT: `0/8 ~ 1/8`, `3.56s ~ 38.62s` | **Pivoted** | Pixel connected-components miss dark/low-contrast controls; `mask.copy()` loop is slow. |
| **Box-Free Grounding** | OmniParser v2 YOLO + UIED Fusion | `ScreenSpot-v2` (501 tasks) recall rose from `90.2%` (`YOLO 0.08`) to **`97.6%`** (`YOLO 0.03 + UIED`) | **Adopted (SoM)** | YOLO recovers small icons; UIED recovers text blocks; `>60%` containment deduplication. |
| **SoM Badge Style** | `G_adaptive_clean` (v1) vs `v2` / `v3` | 84-cell matrix: v1 **`6/6`** on local & cloud; 501-task `d3-mini` **`90.42%`**, cloud **`91.42%`**; `v2`/`v3` net gain only `+5`/`+2` | **v1 Adopted**<br>**v2/v3 Abandoned** | External badges (`v2`) cause adjacent-row misassignment; translucent centers (`v3`) still occlude small icons. |
| **Card Explode / Fill** | `SEAM_EXPLODED` & `Voronoi` Mask | `SEAM` 501 tasks: `89.82%` (`1952.6 ms`); `Voronoi` CPU `123~201 ms` with **ghosted text** | **Abandoned** | Splitting breaks global spatial topology (Icon accuracy drops, ~400ms slower); Voronoi introduces hallucinations. |
| **Scatter Fallback** | 255-option cap + scatter points on 2nd image | No-scatter **`6/6`** (`avg_P=0.866`); 2nd-image scatter **`5/6`** (`avg_P=0.499`) | **Pivoted** | Filling 255 options dilutes softmax mass; replaced by Zero-Box XY. |
| **Zero-Box XY** | Autoregressive / 10-bin / 32-bin vs **26-bin `A..Z` + `nbr3` + `Y→X\|Y`** | Autoregressive repeats `8888`; 32-bin triggers **`Z`-cliff** (`217px` drift); 26-bin + `nbr3` achieves **`38.36 px`** avg error (`seq1` `665 ms`); `Y→X\|Y` lifts Y conf from `0.079` to **`0.309~0.496`** | **Adopted** | `vllm-d3` under-activates on non-`A..Z` labels; 26-bin `A..Z` avoids `Z`-cliff, `nbr3` interpolates continuously, and `Y→X\|Y` resolves vertical hot-zone ambiguity. |
| **Stateful KV** | 3-Partition (`seq 0/1/2`) + `compact` Red-Box History | Visual tokens/frame cut from `[4096, 1078, 1]` to **`[4096, 264, 1]`**; `flash` synthetic oracle **`3/3` (100%)**, 14-step mean `978.51 ms` (**`2.00×`** faster) | **Adopted** | Clean raw images + single action red-box prevent `#id` cross-talk and heuristic text pollution. |
| **Frame Curation** | In-step `q_new_useful` + Terminal `q_keep_extra` | `loading` frames score `0.10~0.25`, keyframes `0.81~0.96`; terminal pruning shrinks `seq0` tokens `1614 -> 1080` | **Adopted** | Text-only `seq 1 -> seq 2` fork adds zero image encoding cost and drops redundant intermediate frames. |
| **Swipe Damping & Guards** | `keep_ms` dwell + 2-Cycle / Flat-XY / Wait Guards | ADB `duration_ms + keep_ms` damps inertia; catches `#2 <-> go_back` loops and scroll ping-pong | **Adopted** | High-conf `go_back` resets single-step counters; explicit cycle & dual-axis flat guards (`x_conf < 0.25 and y_conf < 0.29`) are required. |
| **Cross-Driver & Prompt** | ADB Parity (`get_wm_size`, Unicode markers) + `SKILL.md` Rewrite | Fixes `ground="off"` size mismatch & Android 10 `rc=0` silent failure; trims 15 `NEVER` rules to an 83-line manual | **Adopted** | Logical screen size must come from `raw_bytes`/`wm size`; stacked negative rules dilute agent attention. |

---

## 3. Decision Model Architecture Comparison (`vllm-d3` vs `LiquidAI/d1-2B` vs `gemini-decision-2`)

Direct GGUF metadata inspection and `llama.cpp 2.83.0` runtime probing revealed a fundamental architectural split among "System-1 / Decision" models:

| Dimension | `vllm-d3-mini` / `flash` | `LiquidAI/d1-2B` | `gemini-decision-2` (Cloud) |
| :--- | :--- | :--- | :--- |
| **Backbone** | `qwen35` (32L: 24 SSM + 8 Full Attn) | `lfm3` (24L: 13 ShortConv + 5 SWA-256 + 6 Full Attn) | Proprietary Multimodal Decision Model |
| **Decision Type** | `vllm-d3` | `lfm3-d1` (`temp=1.3374`) | Decisions API (`v1beta`, 256K ctx) |
| **Causal / KV Reuse** | **Stateful incremental KV + SSM** (`pos_max` advances; supports `seq 0 → seq 1`) | **Non-causal single-`ubatch` encoder** (`pos_max = -1`; no cross-call KV reuse) | Stateless API (`cached=0` in multi-frame test) |
| **Autoregressive Gen** | Supported (logits sliced at 1st token) | Disabled (`without text generation, use /v1/systemone`) | Probability-only (`$0` output tokens) |
| **Why It Matters** | Supports multi-frame history KV in `d3_stateful_server.py` | Splitting image & question across two `decode` calls blinds the question; within `/v1/systemone`, multiple questions share 1 `mmproj` image encode (~176ms + ~18ms/Q) | Packing `Action + Y + X` into 1 call costs only `~48ms` extra text overhead |

---

## 4. 4-Model Grounding & Latency Benchmarks

### 4.1 5-Target Real UI 26-Bin XY Suite (`720×1558`, `nbr3` Interpolation)

Evaluated on the same 5 real UI targets (search icon, chat row, contacts tab, back arrow `<`, action button) using RTX CUDA12 (`llama.cpp 2.83.0`) for local models and `v1beta` Decisions API for `gemini-decision-2`:

| Target (`GT px`) | `vllm-d3-flash-Q8_0`<br>(2Q X+Y) | `vllm-d3-mini-Q4_K_M`<br>(2Q X+Y) | `vllm-d3-mini-Q4_K_M`<br>(Prod `Y→X\|Y`) | `LiquidAI/d1-2B-Q8_0`<br>(1-call `Act+Y+X`) | `LiquidAI/d1-2B-Q8_0`<br>(Chained `Y→X\|Y`) | `gemini-decision-2`<br>(1-call `Act+Y+X`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| 1. Search Icon `(599, 137)` | 12.0 px | 11.7 px | **7.4 px** | 43.5 px | 43.0 px | 10.8 px |
| 2. Chat Row `(252, 475)` | 51.3 px | 51.3 px | 53.4 px | 131.0 px | 106.4 px | **18.3 px** |
| 3. Contacts Tab `(648, 1446)` | 33.4 px | 22.5 px | 72.9 px | 61.9 px | 60.3 px | **19.8 px** |
| 4. Back Arrow `<` `(52, 150)` | 10.0 px | 13.1 px | 16.1 px | 16.3 px | 19.6 px | **2.5 px** |
| 5. Action Button `(360, 626)` | 36.3 px | 31.2 px | 42.0 px | 43.3 px | 207.6 px | **15.0 px** |
| **Mean Pixel Error** | **28.6 px** | **26.0 px** | **38.4 px** | **59.2 px** | **87.4 px** | **13.3 px** |
| **Action (`tap`)** | — | — | 5/5 | 5/5 (`0.51–0.98`) | — | 5/5 (`0.82–0.99`) |
| **Latency / Step** | ~870 ms | ~590 ms | ~635 ms | **227–243 ms** | ~399 ms | 869.9 ms (`648–1137 ms`) |

*Takeaway*:
- **`vllm-d3-flash-Q8_0`** remains the gold standard for **multi-frame stateful KV** (`3/3` synthetic oracle, `978.5 ms`/step).
- **`vllm-d3-mini-Q4_K_M`** is the sweet spot for **local Zero-Box 26-bin XY** (`26–38 px` error, `~590–665 ms`).
- **`LiquidAI/d1-2B-Q8_0`** is ultra-fast (**`~233 ms`**) for **single-frame action/stop routing**, but its 2B capacity yields flat X-axis distributions on small targets.
- **`gemini-decision-2`** achieves **`13.3 px`** mean error in **`~0.87 s`** at **~$0.00027/step** (`2684` input tokens at `$0.10/1M`, `$0` output), provided you send **1 current frame + text history** rather than stacking multiple raw images.

### 4.2 `gemini-decision-2` Controlled Latency Ablation

| Probe Configuration | Payload Size | Token Breakdown | Mean Latency (Runs) | Attribution |
| :--- | :---: | :--- | :---: | :--- |
| 1. Text-only (1Q, 4 opts) | — | `text: 93` | **`325.3 ms`** (`329/319/328`) | Network/proxy RTT + minimal forward baseline |
| 2. Text-only (3Q, 4+26+26 opts) | — | `text: 1507` | **`373.2 ms`** (`373/373`) | **+48 ms** for 3 concurrent questions & 1500+ option tokens |
| 3. `32×32` tiny JPEG (1Q) | `0.78 KB` | `text: 94, image: 1089` | **`933.4 ms`** (`850/1016`) | Cloud encoder still maps even `32×32` to `1089` image tokens |
| 4. `360×779` q75 JPEG (1Q) | `19.3 KB` | `text: 94, image: 1078` | **`1103.0 ms`** (`1469/737`) | Same `1078` image tokens as full-res; no token savings |
| 5. `720×1558` orig JPEG (1Q) | `35.7 KB` | `text: 94, image: 1078` | **`781.3 ms`** (`786/776`) | Upload bandwidth is not the bottleneck |
| 6. `720×1558` orig JPEG (3Q: Act+Y+X) | `35.7 KB` | `text: 1508, image: 1078` | **`986.1 ms`** (`1154/818`) | Packing 3 questions into 1 call is nearly free |
| 7. 3× `720×1558` orig JPEGs (1Q) | `107 KB` | `text: 94, image: 3234` | **`1368.3 ms`** (`1556/1180`) | Multi-frame stacking inflates tokens (`3×1078`) & tail jitter |

*(In a 5-step rolling multi-image test with `cached=0`, `gemini-decision-2` averaged `3084.6 ms` vs `gemini-decision-1`'s `1220.3 ms`.)*

---

## 5. Failure Forensics & Reusable Engineering Checklists

### 5.1 Five Production Failure Case Studies

1. **Brain 45+ Turn Manual CLI Degradation**: Stopping the cerebellum queue mid-task caused the planner to fall back to manual `observe` / `dump-ui` / `tap` loops for 45+ turns (`1109 s`, `6.60M` cache read vs `13 turns / 281 s / 386k` when delegated cleanly).
2. **Stage 2 Repeat-Tap Amnesia**: Stateless single-frame scoring repeated the same failing tap 6–10 times in a row. Fixed by `seq 0` append-only clean history with single red-box action markers and removing Stage 2 `"Look ONLY at [CURRENT_STEP]"` amnesia.
3. **Android 10 Unicode `rc=0` Silent False-Success**: `cmd clipboard set-text` on Android 10 printed `"No shell command implementation."` while exiting `0`. Fixed in [`src/hdc_claw/adb_core.py`](../src/hdc_claw/adb_core.py) by checking stdout error markers, probing `su -c`, and raising `AdbError`.
4. **`--ground off` Resolution Mismatch**: Deriving `obs["size"]` from compressed `fast` images instead of raw capture resolution caused ~18–20% tap drift. Fixed in [`src/hdc_claw/controller.py`](../src/hdc_claw/controller.py) using `raw_bytes` + `AdbSession.get_wm_size()`.
5. **Vertical Scroll Ping-Pong Oscillation**: High-confidence `go_back` or alternating `scroll_down`/`scroll_up` reset naive low-confidence counters. Fixed in [`skills/harmonyos-hdc/scripts/decision_loop.py`](../skills/harmonyos-hdc/scripts/decision_loop.py) with 2-cycle (`A->B->A->B`) detection, vertical reversal guards (`reversals >= 3`), separate `wait_loading_streak >= 4`, and dual-axis flat-XY checks (`x_conf < 0.25 and y_conf < 0.29`).

### 5.2 Actionable Checklist for GUI Agent Builders

- **Keep label pools strictly inside fine-tuned priors**: Use `26-bin A..Z` + `nbr3` + `Y→X|Y`; never overflow past `Z` or reorder `Question → Options`.
- **Never pollute KV prefixes with stale `#id`s or heuristic text**: Store clean frames + single-target red boxes in `seq 0`; fork ephemeral evaluations onto `seq 1/2` and `seq_rm` immediately.
- **Never trust `rc == 0` alone on mobile shell commands**: Always inspect stdout/stderr for `"not implemented"` / permission denials and fail loudly.
- **Decouple VLM input resolution from device tap coordinates**: Always compute physical tap coordinates from raw device dimensions (`wm size` / `raw_bytes`).
- **Write Agent Skills as concise positive contracts**: Replace long lists of `NEVER` prohibitions with a compact `<100`-line operational manual containing exact CLI flags and field semantics (`app: ""` = in-place continuation).
