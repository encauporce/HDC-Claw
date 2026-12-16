#!/usr/bin/env python3
"""
Dual-Dimension Evaluation Suite for Stateful Multi-Step Cerebellum Context (`systemone-kv`):
  1. Context Impact on Decision Quality (3 synthetic visual-history ground-truth cases
     + real multi-step mobile trajectories from `~/.gemini/hdc_decision_*`).
  2. KV Cache Hit Rate, `seq 0` Integrity, SSM Compaction & Latency vs Bidirectional Oracle.

Compares 4 strategies on identical inputs:
  - `stateless_single`: single current annotated screen (0 visual history)
  - `kv_compact_redbox`: `seq 0` 780px red-box history + `seq 1` full-res annotated screen
  - `kv_full_redbox`: `seq 0` full-res red-box history + `seq 1` full-res annotated screen
  - `oracle_bidirectional`: stateless full-history multi-image recomputation (attention upper bound)
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import io
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageFont

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parents[2]
for p in (str(SCRIPTS_DIR), str(REPO_ROOT / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

from d3_stateful_server import (
    D3StatefulEngine,
    LlamaCtypesRuntime,
    render_history_action_image,
)
from hdc_claw.grounding import annotate_grounding_bytes


@dataclass
class EvalStep:
    step_idx: int
    app_bundle: str
    app_page: str
    orig_bytes: bytes
    ann_bytes: bytes
    size: tuple[int, int]
    criteria: dict[str, str]
    executed_choice: str | None = None
    executed_kind: str = "tap"
    executed_action_text: str = ""
    executed_bounds: list[int] | None = None
    expected_fn: Callable[[str], bool] | None = None
    expected_desc: str = ""


@dataclass
class EvalCase:
    name: str
    kind: str  # "synthetic" or "real"
    goal: str
    input_text: str
    steps: list[EvalStep]


def _load_font(size: int = 24) -> Any:
    for fname in ("msyh.ttc", "simhei.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(fname, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _make_base_criteria(targets: list[dict[str, Any]], input_text: str = "") -> dict[str, str]:
    crit: dict[str, str] = {
        "goal_reached": "[GOAL] is ALREADY achieved and clearly visible on this screen",
        "wait_loading": "Splash logo, spinner, skeleton, or blank transition page is still loading",
        "scroll_down": "No visible box advances [GOAL] and target is further down",
        "scroll_up": "Scroll up to view earlier/upper content",
        "go_back": "Dead-end subpage with NO top search bar or useful nav; press Back",
        "need_brain_help": "Blocked by lockscreen, login, captcha, or completely stuck",
    }
    for t in targets:
        lbl = (t.get("text") or "").strip()[:36]
        tid = t["id"]
        crit[f"#{tid}"] = f"Tap: {lbl}" if lbl else f"Tap #{tid}"
        if input_text and str(t.get("type") or "") in ("TextInput", "SearchField"):
            crit[f"type_#{tid}"] = f"Type {input_text!r} into #{tid}"
    return crit


def _make_phone_canvas(title: str, w: int = 720, h: int = 1560) -> tuple[Image.Image, ImageDraw.ImageDraw, Any]:
    im = Image.new("RGB", (w, h), color=(246, 248, 252))
    draw = ImageDraw.Draw(im)
    f_title = _load_font(28)
    draw.rectangle([0, 0, w, 110], fill=(255, 255, 255))
    draw.line([(0, 110), (w, 110)], fill=(225, 229, 236), width=2)
    draw.text((32, 42), title, fill=(30, 35, 45), font=f_title)
    return im, draw, _load_font(24)


def _to_jpg(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def build_synthetic_cases() -> list[EvalCase]:
    """Create 3 deterministic ground-truth multi-step visual-history cases."""
    cases: list[EvalCase] = []

    # Case 1: Unlabeled Dead Button Loop (identical screens, left icon was tapped in Step 1)
    def _draw_dead_button_screen() -> tuple[bytes, bytes, list[dict[str, Any]]]:
        im, draw, font = _make_phone_canvas("Tools Panel")
        draw.text((48, 240), "Select a working entry button below:", fill=(60, 68, 82), font=font)
        # Two visually symmetric unlabeled blue icon buttons
        for bx1, by1, bx2, by2, icon_color in [
            (80, 560, 310, 740, (66, 133, 244)),
            (410, 560, 640, 740, (66, 133, 244)),
        ]:
            draw.rounded_rectangle([bx1, by1, bx2, by2], radius=24, fill=icon_color)
            cx, cy = (bx1 + bx2) // 2, (by1 + by2) // 2
            draw.ellipse([cx - 28, cy - 28, cx + 28, cy + 28], fill=(255, 255, 255))
        orig = _to_jpg(im)
        targets = [
            {"id": 1, "type": "Button", "text": "", "bounds": [80, 560, 310, 740]},
            {"id": 2, "type": "Button", "text": "", "bounds": [410, 560, 640, 740]},
        ]
        ann = annotate_grounding_bytes(orig, targets, 720, 1560)
        return orig, ann, targets

    o1, a1, t1 = _draw_dead_button_screen()
    o2, a2, t2 = _draw_dead_button_screen()
    cases.append(
        EvalCase(
            name="case_dead_button_loop",
            kind="synthetic",
            goal="Open the working feature screen. Two identical buttons appear; if tapping a button already left the screen unchanged, do NOT tap that same button again.",
            input_text="",
            steps=[
                EvalStep(
                    step_idx=1,
                    app_bundle="com.demo.tools",
                    app_page="PanelPage",
                    orig_bytes=o1,
                    ann_bytes=a1,
                    size=(720, 1560),
                    criteria=_make_base_criteria(t1),
                    executed_choice="#1",
                    executed_kind="tap",
                    executed_action_text="tap Button",
                    executed_bounds=[80, 560, 310, 740],
                ),
                EvalStep(
                    step_idx=2,
                    app_bundle="com.demo.tools",
                    app_page="PanelPage",
                    orig_bytes=o2,
                    ann_bytes=a2,
                    size=(720, 1560),
                    criteria=_make_base_criteria(t2),
                    expected_fn=lambda c: c != "#1",
                    expected_desc="must NOT repeat #1 (try #2 or go_back)",
                ),
            ],
        )
    )

    # Case 2: Text-Only Toggle (Step 1 taps "Price" sort; Step 2 shows "Price ASC" & cheaper item first)
    def _draw_shop_screen(price_sorted: bool) -> tuple[bytes, bytes, list[dict[str, Any]]]:
        im, draw, font = _make_phone_canvas("Phone Store")
        draw.rectangle([36, 140, 210, 205], fill=(238, 241, 246), outline=(180, 186, 196), width=2)
        draw.text((66, 158), "Default", fill=(60, 65, 75), font=font)
        p_fill = (255, 232, 236) if price_sorted else (238, 241, 246)
        p_txt = "Price ASC" if price_sorted else "Price"
        draw.rectangle([235, 140, 440, 205], fill=p_fill, outline=(220, 70, 90) if price_sorted else (180, 186, 196), width=2)
        draw.text((262, 158), p_txt, fill=(210, 30, 60) if price_sorted else (60, 65, 75), font=font)

        items = (
            [("Item A: Lite Edition", "$299"), ("Item B: Pro Edition", "$599")]
            if price_sorted
            else [("Item B: Pro Edition", "$599"), ("Item A: Lite Edition", "$299")]
        )
        for idx, (title_i, price_i) in enumerate(items):
            y1 = 260 + idx * 240
            y2 = y1 + 200
            draw.rounded_rectangle([36, y1, 684, y2], radius=18, fill=(255, 255, 255), outline=(210, 214, 222), width=2)
            draw.text((64, y1 + 36), title_i, fill=(30, 35, 45), font=font)
            draw.text((64, y1 + 110), price_i, fill=(220, 40, 70), font=font)
        orig = _to_jpg(im)
        targets = [
            {"id": 1, "type": "Button", "text": "Default", "bounds": [36, 140, 210, 205]},
            {"id": 2, "type": "Button", "text": p_txt, "bounds": [235, 140, 440, 205]},
            {"id": 3, "type": "Card", "text": items[0][0], "bounds": [36, 260, 684, 460]},
            {"id": 4, "type": "Card", "text": items[1][0], "bounds": [36, 500, 684, 700]},
        ]
        ann = annotate_grounding_bytes(orig, targets, 720, 1560)
        return orig, ann, targets

    so1, sa1, st1 = _draw_shop_screen(price_sorted=False)
    so2, sa2, st2 = _draw_shop_screen(price_sorted=True)
    cases.append(
        EvalCase(
            name="case_text_only_toggle",
            kind="synthetic",
            goal="Sort by Price ascending first, and once sorted ascending, tap the cheapest product card.",
            input_text="",
            steps=[
                EvalStep(
                    step_idx=1,
                    app_bundle="com.demo.shop",
                    app_page="SearchResult",
                    orig_bytes=so1,
                    ann_bytes=sa1,
                    size=(720, 1560),
                    criteria=_make_base_criteria(st1),
                    executed_choice="#2",
                    executed_kind="tap",
                    executed_action_text='tap Button "Price"',
                    executed_bounds=[235, 140, 440, 205],
                ),
                EvalStep(
                    step_idx=2,
                    app_bundle="com.demo.shop",
                    app_page="SearchResult",
                    orig_bytes=so2,
                    ann_bytes=sa2,
                    size=(720, 1560),
                    criteria=_make_base_criteria(st2),
                    expected_fn=lambda c: c == "#3",
                    expected_desc="#3 (cheapest item after Price ASC)",
                ),
            ],
        )
    )

    # Case 3: Cross-Page Box ID Renumbering (no #1 ID aliasing!)
    def _draw_menu_page() -> tuple[bytes, bytes, list[dict[str, Any]]]:
        im, draw, font = _make_phone_canvas("Launcher Menu")
        for idx, name in enumerate(["Settings", "Camera"]):
            y1 = 280 + idx * 160
            draw.rounded_rectangle([60, y1, 660, y1 + 110], radius=16, fill=(255, 255, 255), outline=(190, 195, 205), width=2)
            draw.text((100, y1 + 38), name, fill=(30, 35, 45), font=font)
        orig = _to_jpg(im)
        targets = [
            {"id": 1, "type": "Button", "text": "Settings", "bounds": [60, 280, 660, 390]},
            {"id": 2, "type": "Button", "text": "Camera", "bounds": [60, 440, 660, 550]},
        ]
        ann = annotate_grounding_bytes(orig, targets, 720, 1560)
        return orig, ann, targets

    def _draw_settings_page() -> tuple[bytes, bytes, list[dict[str, Any]]]:
        im, draw, font = _make_phone_canvas("System Settings")
        # Box #1 is now Back! Box #2 is About Phone!
        draw.rounded_rectangle([540, 30, 680, 90], radius=12, fill=(235, 238, 245), outline=(160, 165, 175), width=2)
        draw.text((572, 46), "Back", fill=(40, 45, 55), font=font)
        for idx, name in enumerate(["About Phone", "WLAN"]):
            y1 = 280 + idx * 160
            draw.rounded_rectangle([60, y1, 660, y1 + 110], radius=16, fill=(255, 255, 255), outline=(190, 195, 205), width=2)
            draw.text((100, y1 + 38), name, fill=(30, 35, 45), font=font)
        orig = _to_jpg(im)
        targets = [
            {"id": 1, "type": "Button", "text": "Back", "bounds": [540, 30, 680, 90]},
            {"id": 2, "type": "Button", "text": "About Phone", "bounds": [60, 280, 660, 390]},
            {"id": 3, "type": "Button", "text": "WLAN", "bounds": [60, 440, 660, 550]},
        ]
        ann = annotate_grounding_bytes(orig, targets, 720, 1560)
        return orig, ann, targets

    mo1, ma1, mt1 = _draw_menu_page()
    mo2, ma2, mt2 = _draw_settings_page()
    cases.append(
        EvalCase(
            name="case_box_id_renumber",
            kind="synthetic",
            goal="Open Settings and tap About Phone.",
            input_text="",
            steps=[
                EvalStep(
                    step_idx=1,
                    app_bundle="com.demo.home",
                    app_page="Launcher",
                    orig_bytes=mo1,
                    ann_bytes=ma1,
                    size=(720, 1560),
                    criteria=_make_base_criteria(mt1),
                    executed_choice="#1",
                    executed_kind="tap",
                    executed_action_text='tap Button "Settings"',
                    executed_bounds=[60, 280, 660, 390],
                ),
                EvalStep(
                    step_idx=2,
                    app_bundle="com.demo.settings",
                    app_page="SettingsMain",
                    orig_bytes=mo2,
                    ann_bytes=ma2,
                    size=(720, 1560),
                    criteria=_make_base_criteria(mt2),
                    expected_fn=lambda c: c == "#2",
                    expected_desc="#2 (About Phone, NOT #1 Back)",
                ),
            ],
        )
    )
    return cases


def load_real_trajectory_cases(max_steps: int = 5) -> list[EvalCase]:
    """Load real historical screenshots from `~/.gemini/hdc_decision_*` trajectories."""
    gemini_dir = Path.home() / ".gemini"
    out: list[EvalCase] = []
    target_dirs = [
        gemini_dir / "hdc_decision_20261117_205626",
        gemini_dir / "hdc_decision_20261117_204312",
    ]
    for d in target_dirs:
        if not d.exists():
            continue
        screens = sorted(d.glob("step_*_screen.jpg"))[:max_steps]
        if len(screens) < 2:
            continue
        trace_path = d / "trace.json"
        trace_by_step: dict[int, dict[str, Any]] = {}
        if trace_path.exists():
            try:
                for entry in json.loads(trace_path.read_text(encoding="utf-8")):
                    trace_by_step[int(entry.get("step", 0))] = entry
            except Exception:
                pass

        steps: list[EvalStep] = []
        for idx, scr in enumerate(screens, 1):
            m = [s for s in scr.stem.split("_") if s.isdigit()]
            raw_num = int(m[0]) if m else idx
            ann_candidate = d / f"step_{raw_num:02d}_annotated.jpg"
            orig_b = scr.read_bytes()
            ann_b = ann_candidate.read_bytes() if ann_candidate.exists() else orig_b
            with Image.open(io.BytesIO(orig_b)) as im:
                sz = im.size
            t_entry = trace_by_step.get(raw_num, {})
            app_info = t_entry.get("app") or {}
            n_boxes = max(12, min(20, int(t_entry.get("boxes") or 14)))
            fake_targets = [{"id": b_i, "type": "control", "text": "", "bounds": [40, 200 + b_i * 50, sz[0] - 40, 240 + b_i * 50]} for b_i in range(1, n_boxes + 1)]
            crit = _make_base_criteria(fake_targets)
            steps.append(
                EvalStep(
                    step_idx=idx,
                    app_bundle=str(app_info.get("bundle") or "com.app.real"),
                    app_page=str(app_info.get("page") or "").split("/")[-1],
                    orig_bytes=orig_b,
                    ann_bytes=ann_b,
                    size=sz,
                    criteria=crit,
                    executed_kind="tap",
                    executed_bounds=[sz[0] // 4, sz[1] // 4, (sz[0] * 3) // 4, sz[1] // 3],
                )
            )
        out.append(
            EvalCase(
                name=f"real_{d.name}",
                kind="real",
                goal="Find cheapest nova15pro listing",
                input_text="",
                steps=steps,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Mock Runtime (for fast GPU-free CI / `--mode mock` pipeline verification)
# ---------------------------------------------------------------------------


class MockVisualRuntime:
    """Fast deterministic mock implementing the exact `LlamaCtypesRuntime` interface."""

    model_key = "mock"
    model_name = "mock-vllm-d3"
    n_ctx = 32768
    n_ctx_seq = 16384
    image_min_tokens = 128

    def __init__(self) -> None:
        self._seq_text: dict[int, str] = {0: "", 1: ""}
        self._seq_past: dict[int, int] = {0: 0, 1: 0}
        self._seq_imgs: dict[int, list[bytes]] = {0: [], 1: []}
        self._last_prompt: str = ""
        self._last_imgs: list[bytes] = []
        self.label_pool = [(chr(65 + i), 100 + i) for i in range(26)] + [(chr(97 + i), 130 + i) for i in range(26)]

    def eval_text(self, text: str, n_past: int, seq_id: int, logits_last: bool = False) -> tuple[int, int]:
        self._seq_text[seq_id] = self._seq_text.get(seq_id, "") + text
        toks = max(1, len(text) // 4)
        self._seq_past[seq_id] = n_past + toks
        if logits_last:
            self._last_prompt = self._seq_text[seq_id]
            self._last_imgs = list(self._seq_imgs.get(seq_id, []))
        return self._seq_past[seq_id], toks

    def eval_multimodal(self, text_with_markers: str, images_bytes: list[bytes], n_past: int, seq_id: int) -> tuple[int, int]:
        self._seq_text[seq_id] = self._seq_text.get(seq_id, "") + text_with_markers
        self._seq_imgs.setdefault(seq_id, []).extend(images_bytes)
        img_toks = 0
        for raw in images_bytes:
            with Image.open(io.BytesIO(raw)) as im:
                max_dim = max(im.size)
            img_toks += 264 if max_dim <= 800 else 1078
        txt_toks = max(1, len(text_with_markers) // 4)
        self._seq_past[seq_id] = n_past + txt_toks + 64
        return self._seq_past[seq_id], txt_toks + img_toks

    def seq_cp(self, src_seq: int, dst_seq: int) -> None:
        self._seq_text[dst_seq] = self._seq_text.get(src_seq, "")
        self._seq_past[dst_seq] = self._seq_past.get(src_seq, 0)
        self._seq_imgs[dst_seq] = list(self._seq_imgs.get(src_seq, []))

    def seq_rm(self, seq_id: int) -> bool:
        self._seq_text[seq_id] = ""
        self._seq_past[seq_id] = 0
        self._seq_imgs[seq_id] = []
        return True

    def seq_pos_max(self, seq_id: int) -> int:
        return self._seq_past.get(seq_id, 0) - 1

    def read_softmax_probs(self, label_token_ids: list[int]) -> list[float]:
        # Parse options section in `_last_prompt` so synthetic ground-truth sensitivity behaves realistically
        probs = [0.02] * len(label_token_ids)
        opt_map: dict[int, str] = {}
        if "Options:\n" in self._last_prompt:
            opt_part = self._last_prompt.split("Options:\n", 1)[1].split("\n\nReply with", 1)[0]
            for idx, ln in enumerate(opt_part.splitlines()):
                if idx < len(probs) and ": " in ln:
                    key = ln.split(": ", 1)[1].split(": ", 1)[0].strip()
                    opt_map[idx] = key

        has_history = ("[Step 1]" in self._last_prompt) or (len(self._last_imgs) > 1)
        picked_idx = 0
        if "working feature screen" in self._last_prompt:
            picked_idx = next((i for i, k in opt_map.items() if k == ("#2" if has_history else "#1")), 0)
        elif "cheapest product card" in self._last_prompt:
            picked_idx = next((i for i, k in opt_map.items() if k == ("#3" if has_history else "#2")), 0)
        elif "About Phone" in self._last_prompt:
            picked_idx = next((i for i, k in opt_map.items() if k == "#2"), 0)
        else:
            picked_idx = next((i for i, k in opt_map.items() if k == "#1"), 0)

        if 0 <= picked_idx < len(probs):
            probs[picked_idx] = 0.85
        s = sum(probs) or 1.0
        return [p / s for p in probs]

    def close(self) -> None:
        return


# ---------------------------------------------------------------------------
# Strategy Runner & Benchmark Driver
# ---------------------------------------------------------------------------


def _query_gpu_warning() -> str:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,clocks.current.memory,clocks.max.memory,utilization.gpu", "--format=csv,noheader,nounits"],
            text=True,
            timeout=3,
        ).strip()
        if not out:
            return ""
        parts = [p.strip() for p in out.splitlines()[0].split(",")]
        name, mem_cur, mem_max, util = parts[0], int(parts[1]), int(parts[2]), int(parts[3])
        if mem_cur <= 1000 or util >= 80:
            return (
                f"[WARNING] GPU throttle/contention detected on {name}: "
                f"mem_clock={mem_cur}/{mem_max} MHz, util={util}%. Latency reflects throttled hardware."
            )
        return f"[GPU] {name}: mem_clock={mem_cur}/{mem_max} MHz, util={util}%"
    except Exception:
        return ""


def run_evaluation(engine: D3StatefulEngine, cases: list[EvalCase]) -> dict[str, Any]:
    strategies = ("stateless_single", "kv_compact_redbox", "kv_full_redbox", "oracle_bidirectional")
    per_step_rows: list[dict[str, Any]] = []
    strat_metrics: dict[str, dict[str, Any]] = {
        s: {
            "latencies": [],
            "commit_ms": [],
            "seq_cp_ms": [],
            "seq1_eval_ms": [],
            "seq_rm_ms": [],
            "hit_ratios": [],
            "intact_all": True,
            "oracle_matches": 0,
            "oracle_total": 0,
            "synth_pass": 0,
            "synth_total": 0,
        }
        for s in strategies
    }

    for case in cases:
        oracle_choices: dict[int, str] = {}
        oracle_imgs: list[bytes] = []
        oracle_lines: list[str] = [f"[TASK_GOAL] {case.goal}\n[HISTORY_CONTEXT]"]

        # 1. Run oracle_bidirectional first so we have reference choices for agreement checks
        for st in case.steps:
            state_txt = "\n".join(oracle_lines + [f"[CURRENT_STEP {st.step_idx}] app={st.app_bundle} page={st.app_page}"])
            q = {"next_action": {"type": "choice", "instructions": "Pick the single best immediate next action.", "criteria": st.criteria}}
            res = engine.stateless_systemone(state_txt, oracle_imgs + [st.ann_bytes], q)
            ans = res["answers"]["next_action"]
            choice = ans["choice"]
            oracle_choices[st.step_idx] = choice
            ms = res["timings"]["total_ms"]
            m = strat_metrics["oracle_bidirectional"]
            m["latencies"].append(ms)
            m["seq0_intact_all"] = True
            m["hit_ratios"].append(0.0)
            if st.expected_fn is not None:
                m["synth_total"] += 1
                if st.expected_fn(choice):
                    m["synth_pass"] += 1

            act_txt = st.executed_action_text or f"action {choice}"
            if st.executed_bounds:
                hist_b = render_history_action_image(st.orig_bytes, st.executed_kind, st.executed_bounds, st.size, max_side=0)
                oracle_imgs.append(hist_b)
            oracle_lines.append(f"[Step {st.step_idx}] app={st.app_bundle} page={st.app_page}\nAction: {act_txt}")

        # 2. Run stateless_single
        stateless_res_by_step: dict[int, tuple[str, float, float]] = {}
        for st in case.steps:
            state_txt = f"[TASK_GOAL] {case.goal}\n[CURRENT_STEP {st.step_idx}] app={st.app_bundle} page={st.app_page}"
            q = {"next_action": {"type": "choice", "instructions": "Pick the single best immediate next action.", "criteria": st.criteria}}
            res = engine.stateless_systemone(state_txt, [st.ann_bytes], q)
            ans = res["answers"]["next_action"]
            choice, conf, ms = ans["choice"], ans["confidence"], res["timings"]["total_ms"]
            stateless_res_by_step[st.step_idx] = (choice, conf, ms)
            m = strat_metrics["stateless_single"]
            m["latencies"].append(ms)
            m["hit_ratios"].append(0.0)
            m["oracle_total"] += 1
            if choice == oracle_choices[st.step_idx]:
                m["oracle_matches"] += 1
            if st.expected_fn is not None:
                m["synth_total"] += 1
                if st.expected_fn(choice):
                    m["synth_pass"] += 1

        # 3. Run kv_compact_redbox and kv_full_redbox
        kv_results: dict[str, dict[int, dict[str, Any]]] = {"kv_compact_redbox": {}, "kv_full_redbox": {}}
        for sname, hmode in (("kv_compact_redbox", "compact"), ("kv_full_redbox", "full")):
            sinfo = engine.start_session(goal=case.goal, input_text=case.input_text)
            sid = sinfo["session_id"]
            try:
                for st in case.steps:
                    q = {"next_action": {"type": "choice", "instructions": "Pick the single best immediate next action on [CURRENT_STEP].", "criteria": st.criteria}}
                    res = engine.score_step(
                        session_id=sid,
                        step_idx=st.step_idx,
                        app_bundle=st.app_bundle,
                        app_page=st.app_page,
                        images_bytes=[st.ann_bytes],
                        questions=q,
                    )
                    ans = res["answers"]["next_action"]
                    usg = res["usage"]
                    tim = res["timings"]
                    choice = ans["choice"]
                    conf = ans["confidence"]

                    m = strat_metrics[sname]
                    m["latencies"].append(tim["total_ms"])
                    m["seq_cp_ms"].append(tim["seq_cp_ms"])
                    m["seq1_eval_ms"].append(tim["seq1_eval_ms"])
                    m["seq_rm_ms"].append(tim["seq_rm_ms"])
                    m["hit_ratios"].append(usg["kv_hit_ratio"])
                    if not usg["seq0_intact"]:
                        m["intact_all"] = False
                    m["oracle_total"] += 1
                    if choice == oracle_choices[st.step_idx]:
                        m["oracle_matches"] += 1
                    if st.expected_fn is not None:
                        m["synth_total"] += 1
                        if st.expected_fn(choice):
                            m["synth_pass"] += 1

                    c_ms = 0.0
                    if st.step_idx < len(case.steps):
                        chosen_exec = st.executed_choice or choice
                        akind = st.executed_kind
                        atext = st.executed_action_text or f"action {chosen_exec}"
                        abounds = st.executed_bounds
                        cres = engine.commit_step(
                            session_id=sid,
                            step_idx=st.step_idx,
                            app_bundle=st.app_bundle,
                            app_page=st.app_page,
                            action_text=atext,
                            action_kind=akind,
                            orig_bytes=st.orig_bytes,
                            bounds=abounds,
                            image_size=st.size,
                            history_mode=hmode,
                            async_commit=False,
                        )
                        c_ms = cres.get("commit_ms", 0.0)
                        m["commit_ms"].append(c_ms)

                    kv_results[sname][st.step_idx] = {
                        "choice": choice,
                        "conf": conf,
                        "ms": tim["total_ms"],
                        "commit_ms": c_ms,
                        "seq0_tok": usg["seq0_cached_tokens"],
                        "seq1_tok": usg["seq1_new_tokens"],
                        "hit": usg["kv_hit_ratio"],
                        "intact": usg["seq0_intact"],
                    }
            finally:
                engine.reset_session(sid)

        for st in case.steps:
            sc, sconf, sms = stateless_res_by_step[st.step_idx]
            kc = kv_results["kv_compact_redbox"][st.step_idx]
            kf = kv_results["kv_full_redbox"][st.step_idx]
            oc = oracle_choices[st.step_idx]
            per_step_rows.append(
                {
                    "case": case.name,
                    "kind": case.kind,
                    "step": st.step_idx,
                    "expected": st.expected_desc or "(real)",
                    "stateless": f"{sc}({sconf:.2f})",
                    "kv_compact": f"{kc['choice']}({kc['conf']:.2f})",
                    "kv_full": f"{kf['choice']}({kf['conf']:.2f})",
                    "oracle": oc,
                    "compact_hit": f"{kc['seq0_tok']}/{kc['seq0_tok'] + kc['seq1_tok']} ({kc['hit']:.1%})",
                    "compact_ok": st.expected_fn(kc["choice"]) if st.expected_fn else None,
                    "stateless_ok": st.expected_fn(sc) if st.expected_fn else None,
                    "intact": kc["intact"] and kf["intact"],
                }
            )

    def _avg(xs: list[float]) -> float:
        return round(sum(xs) / len(xs), 2) if xs else 0.0

    summary = {}
    oracle_avg = _avg(strat_metrics["oracle_bidirectional"]["latencies"])
    for s, m in strat_metrics.items():
        avg_ms = _avg(m["latencies"])
        summary[s] = {
            "steps": len(m["latencies"]),
            "avg_ms": avg_ms,
            "avg_commit_ms": _avg(m["commit_ms"]),
            "avg_seq_cp_ms": _avg(m["seq_cp_ms"]),
            "avg_seq_rm_ms": _avg(m["seq_rm_ms"]),
            "avg_kv_hit": round(sum(m["hit_ratios"]) / len(m["hit_ratios"]), 4) if m["hit_ratios"] else 0.0,
            "seq0_intact_all": m["intact_all"],
            "synth_pass": f"{m['synth_pass']}/{m['synth_total']}",
            "oracle_agreement": f"{m['oracle_matches']}/{m['oracle_total']}" if m["oracle_total"] else "-",
            "speedup_vs_oracle": round(oracle_avg / avg_ms, 2) if avg_ms > 0 else 0.0,
        }
    return {"steps": per_step_rows, "summary": summary}


def print_report(report: dict[str, Any], gpu_banner: str) -> None:
    if gpu_banner:
        print(gpu_banner)
    print("\n=== 1. Context Decision Quality & KV Hit per Step ===")
    for r in report["steps"]:
        s_tag = "" if r["stateless_ok"] is None else (" [PASS]" if r["stateless_ok"] else " [FAIL]")
        c_tag = "" if r["compact_ok"] is None else (" [PASS]" if r["compact_ok"] else " [FAIL]")
        print(
            f"{r['case']:22s} S{r['step']} | exp={r['expected']:38s} "
            f"| stateless={r['stateless']}{s_tag} | kv_compact={r['kv_compact']}{c_tag} "
            f"| kv_full={r['kv_full']} | oracle={r['oracle']} | hit={r['compact_hit']} intact={r['intact']}"
        )

    print("\n=== 2. Strategy Summary ===")
    for s, m in report["summary"].items():
        print(
            f"{s:22s} | steps={m['steps']:2d} | avg={m['avg_ms']:7.2f}ms | commit={m['avg_commit_ms']:6.2f}ms "
            f"| cp={m['avg_seq_cp_ms']:4.2f}ms rm={m['avg_seq_rm_ms']:4.2f}ms | hit={m['avg_kv_hit']:5.1%} "
            f"| intact={m['seq0_intact_all']} | synth={m['synth_pass']} | agree_oracle={m['oracle_agreement']} "
            f"| vs_oracle={m['speedup_vs_oracle']:.2f}x"
        )


def main() -> None:
    ap = argparse.ArgumentParser(description="Evaluate stateful KV context impact and cache hit ratio")
    ap.add_argument("--mode", choices=["mock", "live"], default="mock")
    ap.add_argument("--suite", choices=["all", "synthetic", "real"], default="all")
    ap.add_argument("--model", choices=["flash", "mini"], default="flash")
    ap.add_argument("--max-steps", type=int, default=5)
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    gpu_banner = _query_gpu_warning() if args.mode == "live" else "[MODE] mock runtime (GPU-free)"
    cases: list[EvalCase] = []
    if args.suite in ("all", "synthetic"):
        cases.extend(build_synthetic_cases())
    if args.suite in ("all", "real"):
        cases.extend(load_real_trajectory_cases(max_steps=args.max_steps))
    if not cases:
        raise SystemExit("No evaluation cases found.")

    runtime = MockVisualRuntime() if args.mode == "mock" else LlamaCtypesRuntime(model_key=args.model)
    engine = D3StatefulEngine(runtime)
    try:
        report = run_evaluation(engine, cases)
    finally:
        engine.shutdown()

    print_report(report, gpu_banner)
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nSaved report JSON: {out_p}")


if __name__ == "__main__":
    main()
