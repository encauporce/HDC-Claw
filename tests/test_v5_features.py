"""Unit tests for HDC-Claw v5.0 Grounding, HdcController, CLI consolidation, and Skill sync."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from hdc_claw import (
    HdcController,
    annotate_grounding_bytes,
    build_grounding,
    build_input_text_shell_cmd,
    format_compact_stdout,
    has_uied_deps,
    resolve_app_target,
)
from hdc_claw.cli import build_parser, cmd_skill


def _make_canvas_bytes(width: int = 720, height: int = 1560) -> bytes:
    im = Image.new("RGB", (width, height), color=(250, 250, 252))
    draw = ImageDraw.Draw(im)
    draw.rectangle([40, 180, width - 40, 260], fill=(235, 238, 245), outline=(80, 90, 110), width=3)
    draw.rectangle([60, 420, 320, 560], fill=(255, 110, 60), outline=(40, 40, 40), width=2)
    draw.rectangle([380, 420, 660, 560], fill=(60, 140, 240), outline=(40, 40, 40), width=2)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class _FakeSession:
    host = "127.0.0.1"
    port = 33743
    is_daemon_client = True

    def __init__(self, tree: dict, jpg: bytes):
        self.tree = tree
        self.jpg = jpg
        self.commands: list[str] = []
        self.telemetry_logs: list[dict] = []

    def _call(self, payload: dict, timeout: float = 1.0) -> dict:
        self.telemetry_logs.append(payload)
        return {"ok": True}

    def run_shell(self, command: str, timeout: float = 10.0, use_pty: bool = False) -> str:
        self.commands.append(command)
        if "bm dump -n com.example.app" in command:
            return '  "mainElementName": "RealMainAbility",\n  "name": "WidgetAbility"\n'
        return "No Error"

    def run_shell_bytes(self, command: str, timeout: float = 15.0, use_pty: bool = False) -> bytes:
        self.commands.append(command)
        return self.jpg + b"\n__HDC_JSON__\n" + json.dumps(self.tree).encode("utf-8")

    def close(self) -> None:
        pass


class TestV5Features(unittest.TestCase):
    def test_input_text_clear_first_sends_ctrl_a_and_del(self):
        cmd = build_input_text_shell_cmd(500, 210, "nova15pro", clear_first=True, submit=True)
        self.assertIn("sleep 0.30", cmd)
        self.assertIn("uitest uiInput keyEvent 2072 2017", cmd)
        self.assertIn("uitest uiInput keyEvent 2055", cmd)
        self.assertIn("uitest uiInput inputText 500 210", cmd)
        self.assertIn("2054", cmd)

    def test_resolve_app_target_prefers_main_element_name(self):
        sess = _FakeSession({}, b"")
        b, a = resolve_app_target(sess, bundle="com.example.app")
        self.assertEqual((b, a), ("com.example.app", "RealMainAbility"))

    def test_build_grounding_native_and_uied_auto(self):
        jpg = _make_canvas_bytes(720, 1560)
        blind_tree = {
            "attributes": {"bounds": "[0,0][720,1560]", "bundleName": "com.test.app"},
            "children": [
                {"attributes": {"type": "XComponent", "bounds": "[0,150][720,1450]"}, "children": []}
            ],
        }
        res = build_grounding(blind_tree, jpg, ground_mode="auto")
        self.assertEqual(res["size"], [720, 1560])
        if has_uied_deps():
            self.assertTrue(res["used_uied"])
            self.assertGreater(res["box_count"], 0)
            ann = annotate_grounding_bytes(jpg, res["targets"], 720, 1560)
            self.assertGreater(len(ann), 1000)

    def test_controller_observe_step_and_forbid_guard(self):
        tree = {
            "attributes": {"bounds": "[0,0][1000,2000]", "bundleName": "com.shop.app"},
            "children": [
                {
                    "attributes": {
                        "type": "Button",
                        "clickable": "true",
                        "enabled": "true",
                        "text": "确认收货",
                        "bounds": "[700,1850][960,1960]",
                    },
                    "children": [],
                },
                {
                    "attributes": {
                        "type": "Button",
                        "clickable": "true",
                        "enabled": "true",
                        "text": "返回",
                        "bounds": "[20,120][100,200]",
                    },
                    "children": [],
                },
            ],
        }
        jpg = _make_canvas_bytes(1000, 2000)
        fake = _FakeSession(tree, jpg)

        with tempfile.TemporaryDirectory() as tmp:
            ctrl = HdcController()
            ctrl._sess = fake
            obs = ctrl.observe(preset="fast", ground="native", out_dir=tmp, step_idx=1)
            self.assertEqual(obs["size"], [1000, 2000])
            self.assertEqual(obs["box_count"], 2)
            self.assertTrue(Path(obs["annotated_path"]).exists())

            # Target #1 is top-left narrow back button ("返回"), target #2 is bottom ("确认收货")
            blocked = ctrl.step({"action": "tap", "target_id": 2, "forbid": ["确认收货"]})
            self.assertEqual(blocked["status"], "blocked_forbid")

            # Narrow non-input button with fallback_tap_on_narrow downgrades tap_and_type -> tap
            res = ctrl.step(
                {"action": "tap_and_type", "target_id": 1, "text": "abc", "fallback_tap_on_narrow": True}
            )
            self.assertEqual(res["action"], "tap_fallback_narrow")
            self.assertIn("uinput -T -c 60 160", res["command"])

            # Semantic swipe left defaults to keep_ms=220
            sw = ctrl.step({"action": "swipe", "direction": "left"})
            self.assertIn("-k 220", sw["command"])

            # Verify compact stdout renders step --observe-after single-hop summary
            obs_step = ctrl.step({"action": "tap", "target_id": 1}, observe_after=True, out_dir=tmp)
            compact = format_compact_stdout("step", obs_step, Path(tmp) / "out.json")
            self.assertIn("observe:", compact)
            self.assertIn("boxes:", compact)
            self.assertIn("annotated=", compact)
            argvs = [p.get("argv", "") for p in fake.telemetry_logs if p.get("op") == "log"]
            self.assertTrue(any(a.startswith("controller.observe") for a in argvs))
            self.assertTrue(any(a.startswith("controller.step") for a in argvs))

    def test_decision_loop_task_queue_continue_append_and_resume(self):
        import importlib.util
        import types

        loop_path = Path(__file__).resolve().parents[1] / "skills" / "harmonyos-hdc" / "scripts" / "decision_loop.py"
        spec = importlib.util.spec_from_file_location("decision_loop_test", loop_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        class _Ans:
            def __init__(self, choice: str, conf: float = 0.92):
                self.choice = choice
                self.confidence = conf

        class _FakeClient:
            def __init__(self, on_call):
                self.on_call = on_call
                self.decisions = types.SimpleNamespace(create=self._create)

            def _create(self, **_kwargs):
                return self.on_call()

        tree = {
            "attributes": {"bounds": "[0,0][720,1560]", "bundleName": "com.demo.app"},
            "children": [
                {
                    "attributes": {
                        "type": "Button",
                        "clickable": "true",
                        "enabled": "true",
                        "text": "结果已展示",
                        "bounds": "[40,200][680,300]",
                    },
                    "children": [],
                }
            ],
        }
        jpg = _make_canvas_bytes(720, 1560)
        fake = _FakeSession(tree, jpg)

        with tempfile.TemporaryDirectory() as tmp:
            q_path = Path(tmp) / "queue.json"
            q_path.write_text(
                json.dumps(
                    {
                        "tasks": [
                            {"id": "t1", "goal": "task 1", "on_fail": "continue"},
                            {"id": "t2", "goal": "task 2", "on_fail": "pause"},
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            call_idx = {"n": 0}

            def _next_decision():
                call_idx["n"] += 1
                if call_idx["n"] == 1:
                    # t1 hits handoff -> since on_fail="continue", queue must proceed to t2 AND pick up t3 appended on disk
                    doc = json.loads(q_path.read_text(encoding="utf-8"))
                    doc["tasks"].append({"id": "t3", "kind": "step", "step": {"action": "wait", "seconds": 0.0}})
                    q_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
                    return types.SimpleNamespace(
                        answers={
                            "screen_state": _Ans("need_brain_help", 0.90),
                            "target_box": _Ans("none", 0.50),
                            "interaction_mode": _Ans("tap", 0.90),
                            "action_risk": _Ans("safe", 0.95),
                        }
                    )
                return types.SimpleNamespace(
                    answers={
                        "screen_state": _Ans("goal_reached", 0.95),
                        "target_box": _Ans("none", 0.60),
                        "interaction_mode": _Ans("tap", 0.95),
                        "action_risk": _Ans("safe", 0.95),
                    }
                )

            ctrl = HdcController(emit_telemetry=False)
            ctrl._sess = fake
            res_doc = mod._run_task_queue(ctrl, _FakeClient(_next_decision), q_path, Path(tmp) / "runs")
            statuses = {t["id"]: t["status"] for t in res_doc["tasks"]}
            self.assertEqual(statuses, {"t1": "handoff", "t2": "goal_reached", "t3": "goal_reached"})

            # Brain rewrites t1 back to pending and resumes -> only t1 runs cleanly
            res_doc["tasks"][0]["status"] = "pending"
            mod._save_queue_doc(q_path, res_doc)
            res_doc2 = mod._run_task_queue(ctrl, _FakeClient(_next_decision), q_path, Path(tmp) / "runs2")
            self.assertEqual(res_doc2["tasks"][0]["status"], "goal_reached")
            self.assertEqual(call_idx["n"], 3)

    def test_v5_cli_consolidation_and_skill_install(self):
        parser = build_parser()
        # Verify new v5 subcommands exist and legacy overlapping ones are gone
        sub_choices = None
        for act in parser._actions:
            if hasattr(act, "choices") and isinstance(act.choices, dict) and "observe" in act.choices:
                sub_choices = set(act.choices.keys())
                break
        self.assertIsNotNone(sub_choices)
        for expected in ("observe", "step", "swipe", "key", "skill", "tap", "input-text", "screen"):
            self.assertIn(expected, sub_choices)
        self.assertNotIn("ui", sub_choices)
        self.assertNotIn("long-screen", sub_choices)

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src_skill"
            (src / "scripts").mkdir(parents=True)
            (src / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            (src / "scripts" / "decision_loop.py").write_text("# loop\n", encoding="utf-8")

            dst = Path(tmp) / "dst_skill"
            (dst / "scripts").mkdir(parents=True)
            (dst / "scripts" / "hdc_tool.py").write_text("# legacy\n", encoding="utf-8")

            class _Args:
                action = "install"
                source = str(src)
                target = str(dst)
                output = str(Path(tmp) / "skill_out.json")

            cmd_skill(_Args())
            self.assertTrue((dst / "SKILL.md").exists())
            self.assertTrue((dst / "scripts" / "decision_loop.py").exists())
            self.assertFalse((dst / "scripts" / "hdc_tool.py").exists())

    def test_fused_step_observe_local_reground_and_swipe_cache(self):
        import importlib.util
        import types

        jpg = _make_canvas_bytes(720, 1560)
        tree = {
            "attributes": {"bounds": "[0,0][720,1560]", "bundleName": "com.shop.app"},
            "children": [
                {
                    "attributes": {
                        "type": "Button",
                        "clickable": "true",
                        "enabled": "true",
                        "text": "搜索",
                        "bounds": "[40,180][680,260]",
                    },
                    "children": [],
                }
            ],
        }
        fake = _FakeSession(tree, jpg)

        with tempfile.TemporaryDirectory() as tmp:
            ctrl = HdcController()
            ctrl._sess = fake
            obs1 = ctrl.observe(preset="fast", ground="native", out_dir=tmp, step_idx=1)
            self.assertEqual(len(fake.commands), 1)

            # Fused step(..., observe_after=True) executes action + settle + snapshot + dumpLayout in 1 shell command
            fake.commands.clear()
            fused = ctrl.step({"action": "tap", "target_id": 1}, observe_after=True, out_dir=tmp, step_idx=2)
            self.assertEqual(len(fake.commands), 1)
            self.assertIn("uinput -T -c", fake.commands[0])
            self.assertIn("snapshot_display", fake.commands[0])
            self.assertIn("uitest dumpLayout", fake.commands[0])
            self.assertEqual(fused["observation"]["screenshot_path"], str(Path(tmp) / "step_02_screen.jpg"))

            # Local reground uses 0 device commands
            fake.commands.clear()
            reg = ctrl.reground(obs1, ground="uied", out_dir=tmp, step_idx=1)
            self.assertEqual(len(fake.commands), 0)
            self.assertTrue(reg["regrounded"])
            if has_uied_deps():
                self.assertTrue(reg["used_uied"])

            # Verify directional swipe reuses cached screen size without extra snapshot capture
            fake.commands.clear()
            from hdc_claw.cli import cmd_swipe

            with patch("hdc_claw.cli.HdcController") as mock_cls:
                inst = mock_cls.return_value.__enter__.return_value
                inst.infer_cached_screen_size.return_value = (720, 1560)
                inst.step.return_value = {"action": "swipe", "status": "ok", "command": "uinput"}

                class _SwipeArgs:
                    host = "127.0.0.1"
                    port = 33743
                    scan = False
                    no_daemon = True
                    engine = "uinput"
                    direction = "down"
                    x = y = x2 = y2 = None
                    duration = 400
                    keep_ms = 220
                    wait_after = 0.4
                    feedback = "none"
                    annotate = False
                    keep_device_temp = False
                    preset = "fast"
                    output = str(Path(tmp) / "swipe_out.json")

                cmd_swipe(_SwipeArgs())
                inst.observe.assert_not_called()
                inst.step.assert_called_once()

        # Verify decision_loop uses 1-hop fused step(observe_after=True) and local reground
        loop_path = Path(__file__).resolve().parents[1] / "skills" / "harmonyos-hdc" / "scripts" / "decision_loop.py"
        spec = importlib.util.spec_from_file_location("decision_loop_v5_fused", loop_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        class _Ans:
            def __init__(self, choice: str, conf: float):
                self.choice = choice
                self.confidence = conf

        blind_tree = {
            "attributes": {"bounds": "[0,0][720,1560]", "bundleName": "com.blind.app"},
            "children": [{"attributes": {"type": "XComponent", "bounds": "[0,150][720,1450]"}, "children": []}],
        }
        # Only 1 labeled native node so first pass returns low confidence and triggers local reground
        low_tree = {
            "attributes": {"bounds": "[0,0][720,1560]", "bundleName": "com.shop.app"},
            "children": [
                {
                    "attributes": {
                        "type": "Button",
                        "clickable": "true",
                        "enabled": "true",
                        "text": "菜单",
                        "bounds": "[40,180][160,240]",
                    },
                    "children": [],
                }
            ],
        }
        fake2 = _FakeSession(low_tree, jpg)

        with tempfile.TemporaryDirectory() as tmp2:
            ctrl2 = HdcController(emit_telemetry=False)
            ctrl2._sess = fake2
            ctrl2._last_tree = blind_tree

            seq = iter([
                types.SimpleNamespace(
                    answers={
                        "screen_state": _Ans("ready_to_act", 0.90),
                        "target_box": _Ans("none", 0.20),
                        "action_risk": _Ans("safe", 0.95),
                    }
                ),
                types.SimpleNamespace(
                    answers={
                        "screen_state": _Ans("ready_to_act", 0.92),
                        "target_box": _Ans("#1", 0.85),
                        "action_risk": _Ans("safe", 0.96),
                    }
                ),
                types.SimpleNamespace(
                    answers={
                        "screen_state": _Ans("goal_reached", 0.95),
                        "target_box": _Ans("none", 0.70),
                        "action_risk": _Ans("safe", 0.95),
                    }
                ),
            ])
            fake_client = types.SimpleNamespace(
                decisions=types.SimpleNamespace(create=lambda **_kw: next(seq))
            )
            res = mod._execute_decision_task(
                ctrl2,
                fake_client,
                {"id": "fused", "goal": "tap menu", "max_steps": 3},
                Path(tmp2),
            )
            self.assertEqual(res["status"], "goal_reached")
            # Expect only 2 device shell calls total: initial observe + 1 fused step+observe
            self.assertEqual(len(fake2.commands), 2)
            trace = json.loads((Path(tmp2) / "trace.json").read_text(encoding="utf-8"))
            self.assertEqual(trace[0]["decision_calls"], 2)

    def test_parallel_queue_wait_event_wakes_on_failure_while_queue_continues(self):
        import importlib.util
        import threading
        import time as _time
        import types

        loop_path = Path(__file__).resolve().parents[1] / "skills" / "harmonyos-hdc" / "scripts" / "decision_loop.py"
        spec = importlib.util.spec_from_file_location("decision_loop_parallel_test", loop_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        class _Ans:
            def __init__(self, choice: str, conf: float = 0.92):
                self.choice = choice
                self.confidence = conf

        tree = {
            "attributes": {"bounds": "[0,0][720,1560]", "bundleName": "com.demo.app"},
            "children": [
                {
                    "attributes": {
                        "type": "Button",
                        "clickable": "true",
                        "enabled": "true",
                        "text": "结果已展示",
                        "bounds": "[40,200][680,300]",
                    },
                    "children": [],
                }
            ],
        }
        jpg = _make_canvas_bytes(720, 1560)
        fake = _FakeSession(tree, jpg)

        with tempfile.TemporaryDirectory() as tmp:
            q_path = Path(tmp) / "parallel_queue.json"
            q_path.write_text(
                json.dumps(
                    {
                        "tasks": [
                            {"id": "jd", "goal": "jd fail", "on_fail": "continue"},
                            {"id": "tb_slow", "kind": "step", "step": {"action": "wait", "seconds": 0.70}, "on_fail": "continue"},
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            def _create(**_kwargs):
                return types.SimpleNamespace(
                    answers={
                        "screen_state": _Ans("need_brain_help", 0.90),
                        "target_box": _Ans("none", 0.50),
                        "action_risk": _Ans("safe", 0.95),
                    }
                )

            def _create_ok_after(**_kwargs):
                return types.SimpleNamespace(
                    answers={
                        "screen_state": _Ans("goal_reached", 0.95),
                        "target_box": _Ans("none", 0.70),
                        "action_risk": _Ans("safe", 0.95),
                    }
                )

            call_count = {"n": 0}

            def _dispatch(**kwargs):
                call_count["n"] += 1
                return _create(**kwargs) if call_count["n"] == 1 else _create_ok_after(**kwargs)

            ctrl = HdcController(emit_telemetry=False)
            ctrl._sess = fake
            client = types.SimpleNamespace(decisions=types.SimpleNamespace(create=_dispatch))

            queue_done: dict[str, Any] = {}

            def _worker():
                queue_done["doc"] = mod._run_task_queue(ctrl, client, q_path, Path(tmp) / "runs")

            th = threading.Thread(target=_worker, daemon=True)
            th.start()

            # Watcher MUST wake up immediately on jd failure BEFORE tb_slow (0.45s) finishes!
            t0 = _time.perf_counter()
            ev_res = mod._wait_for_queue_event(q_path, on="fail", after_seq=0, poll_ms=20, timeout_sec=5.0)
            wake_dt = _time.perf_counter() - t0
            self.assertEqual(ev_res["event"]["type"], "task_done")
            self.assertEqual(ev_res["event"]["id"], "jd")
            self.assertEqual(ev_res["event"]["status"], "handoff")
            self.assertLess(wake_dt, 0.40)

            # While tb_slow is still running in background, Brain atomically hot-appends jd_retry into tasks.json!
            mod.append_queue_tasks(q_path, [{"id": "jd_retry", "goal": "retry ok", "on_fail": "continue"}])

            # Wait for remaining queue completion
            fin_res = mod._wait_for_queue_event(q_path, on="fail", after_seq=ev_res["next_seq"], poll_ms=20, timeout_sec=5.0)
            th.join(timeout=5.0)
            self.assertEqual(fin_res["event"]["type"], "queue_finished")
            statuses = {t["id"]: t["status"] for t in queue_done["doc"]["tasks"]}
            self.assertEqual(statuses, {"jd": "handoff", "tb_slow": "goal_reached", "jd_retry": "goal_reached"})

    def test_dual_grounding_badge_collision_avoidance_and_dual_image_decision(self):
        import importlib.util
        import types
        from hdc_claw.grounding import _place_non_overlapping_badge, _rect_inter_area

        jpg = _make_canvas_bytes(720, 1560)
        # Rich native tree (>=6 buttons + bottom bar + top status-bar `< 淘宝` pill)
        rich_children = [
            {
                "attributes": {
                    "type": "Button",
                    "clickable": "true",
                    "enabled": "true",
                    "text": "淘宝",
                    "bounds": "[20,25][140,68]",
                },
                "children": [],
            }
        ]
        for idx in range(6):
            x1 = 40 + (idx % 3) * 220
            y1 = 1400 if idx >= 3 else 700
            rich_children.append(
                {
                    "attributes": {
                        "type": "Button",
                        "clickable": "true",
                        "enabled": "true",
                        "text": f"按钮{idx}",
                        "bounds": f"[{x1},{y1}][{x1+180},{y1+120}]",
                    },
                    "children": [],
                }
            )
        rich_tree = {"attributes": {"bounds": "[0,0][720,1560]", "bundleName": "com.shop.app"}, "children": rich_children}
        res = build_grounding(rich_tree, jpg, ground_mode="auto")
        # OS status-bar `< 淘宝` pill must be filtered out
        self.assertFalse(any(t.get("text") == "淘宝" for t in res["targets"]))
        if has_uied_deps():
            # Dual mode must enable UIED alongside rich native tree
            self.assertTrue(res["used_uied"])
            self.assertTrue(any(t.get("source") == "uied" for t in res["targets"]))

        # Badge placement on clustered adjacent boxes must yield zero pairwise overlap
        placed: list[tuple[int, int, int, int]] = []
        for box in [(40, 200, 120, 260), (42, 202, 122, 262), (44, 204, 124, 264)]:
            r = _place_non_overlapping_badge(box[0], box[1], box[2], box[3], 28, 18, 720, 1560, placed)
            for prev in placed:
                self.assertEqual(_rect_inter_area(r, prev), 0)
            placed.append(r)

        ann_bytes = annotate_grounding_bytes(jpg, res["targets"], 720, 1560)
        self.assertGreater(len(ann_bytes), 1000)

        # Verify decision_loop._ask_decision sends BOTH clean original + annotated image blocks
        loop_path = Path(__file__).resolve().parents[1] / "skills" / "harmonyos-hdc" / "scripts" / "decision_loop.py"
        spec = importlib.util.spec_from_file_location("decision_loop_dual_img", loop_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        captured_calls: list[dict] = []

        class _Ans:
            def __init__(self, choice: str, conf: float = 0.9):
                self.choice = choice
                self.confidence = conf

        def _fake_create(**kwargs):
            captured_calls.append(kwargs)
            return types.SimpleNamespace(
                answers={
                    "screen_state": _Ans("goal_reached", 0.95),
                    "target_box": _Ans("none", 0.7),
                    "action_risk": _Ans("safe", 0.95),
                }
            )

        with tempfile.TemporaryDirectory() as tmp:
            orig_p = Path(tmp) / "orig.jpg"
            ann_p = Path(tmp) / "ann.jpg"
            orig_p.write_bytes(jpg)
            ann_p.write_bytes(ann_bytes)
            obs = {
                "screenshot_path": str(orig_p),
                "annotated_path": str(ann_p),
                "app": {"bundle": "com.shop.app", "page": "main"},
                "targets": res["targets"],
            }
            fake_client = types.SimpleNamespace(decisions=types.SimpleNamespace(create=_fake_create))
            mod._ask_decision(fake_client, obs, "find item", "", [], [], True, [], [], True, "medium")
            self.assertEqual(len(captured_calls), 1)
            imgs = [blk for blk in captured_calls[0]["input"] if blk.get("type") == "image"]
            self.assertEqual(len(imgs), 2)
            self.assertNotEqual(imgs[0]["data"], imgs[1]["data"])

    def test_systemone_and_lmstudio_backend_adapters_and_no_high_recheck(self):
        import base64
        import importlib.util
        import types
        from unittest import mock

        loop_path = Path(__file__).resolve().parents[1] / "skills" / "harmonyos-hdc" / "scripts" / "decision_loop.py"
        spec = importlib.util.spec_from_file_location("decision_loop_backends", loop_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # 1. SystemOne adapter converts input_blocks -> {model, state, images, questions}
        seen_sys: list[tuple[str, dict]] = []

        def _fake_http_sys(url, payload=None, timeout_sec=30.0, headers=None):
            seen_sys.append((url, payload))
            return {
                "answers": {
                    "screen_state": {"type": "choice", "choice": "ready_to_act", "confidence": 0.78},
                    "target_box": {"type": "choice", "choice": "#3", "confidence": 0.65, "probabilities": {"#3": 0.65}},
                    "interaction_mode": {"type": "choice", "choice": "tap_and_type", "confidence": 0.74},
                    "action_risk": {"type": "choice", "choice": "safe", "confidence": 0.99},
                },
                "usage": {"input_tokens": 900, "output_tokens": 0},
            }

        with mock.patch.object(mod, "_http_json", side_effect=_fake_http_sys):
            cli = mod.SystemOneDecisionClient("http://127.0.0.1:8899", model="vllm-d3-flash", timeout_ms=20000)
            self.assertFalse(cli.supports_resolution)
            res = cli.decisions.create(
                model="gemini-decision-1",
                input=[
                    {"type": "image", "data": base64.b64encode(b"orig").decode(), "mime_type": "image/jpeg"},
                    {"type": "image", "data": base64.b64encode(b"ann").decode(), "mime_type": "image/jpeg"},
                    {"type": "text", "text": "[GOAL] search"},
                ],
                questions={"target_box": {"type": "choice", "instructions": "pick", "criteria": {"#3": "box 3"}}},
            )
            self.assertEqual(seen_sys[0][0], "http://127.0.0.1:8899/v1/systemone")
            self.assertEqual(seen_sys[0][1]["model"], "vllm-d3-flash")
            self.assertEqual(len(seen_sys[0][1]["images"]), 2)
            self.assertTrue(seen_sys[0][1]["images"][0].startswith("data:image/jpeg;base64,"))
            self.assertIn("[GOAL] search", seen_sys[0][1]["state"])
            self.assertEqual(res.answers["target_box"].choice, "#3")
            self.assertAlmostEqual(res.answers["target_box"].confidence, 0.65)

        # 2. OpenAI-compatible LM Studio VLM adapter strips <think> blocks and parses structured JSON
        seen_oai: list[tuple[str, dict]] = []

        def _fake_http_oai(url, payload=None, timeout_sec=30.0, headers=None):
            seen_oai.append((url, payload))
            return {
                "choices": [
                    {
                        "message": {
                            "content": "<think>checking box 3</think>\n"
                            + json.dumps(
                                {
                                    "screen_state": "ready_to_act",
                                    "target_box": "#3",
                                    "interaction_mode": "tap_and_type",
                                    "action_risk": "safe",
                                    "confidence": 0.91,
                                }
                            )
                        }
                    }
                ]
            }

        with mock.patch.object(mod, "_http_json", side_effect=_fake_http_oai):
            vlm = mod.OpenAICompatDecisionClient("http://127.0.0.1:1234/v1", model="local-vlm")
            res2 = vlm.decisions.create(
                model="gemini-decision-1",
                input=[
                    {"type": "image", "data": "AA==", "mime_type": "image/jpeg"},
                    {"type": "text", "text": "pick box"},
                ],
                questions={
                    "screen_state": {"type": "choice", "instructions": "s", "criteria": {"ready_to_act": "ok"}},
                    "target_box": {"type": "choice", "instructions": "b", "criteria": {"#3": "box 3"}},
                    "interaction_mode": {"type": "choice", "instructions": "m", "criteria": {"tap_and_type": "t"}},
                    "action_risk": {"type": "choice", "instructions": "r", "criteria": {"safe": "s"}},
                },
            )
            self.assertEqual(seen_oai[0][0], "http://127.0.0.1:1234/v1/chat/completions")
            self.assertEqual(seen_oai[0][1]["model"], "local-vlm")
            self.assertEqual(res2.answers["target_box"].choice, "#3")
            self.assertAlmostEqual(res2.answers["target_box"].confidence, 0.91)

        # 3. Local backend with supports_resolution=False skips redundant high-res recheck even if conf < 0.35
        jpg = _make_canvas_bytes(720, 1560)
        tree = {
            "attributes": {"bounds": "[0,0][720,1560]", "bundleName": "com.shop.app"},
            "children": [
                {"attributes": {"type": "Button", "clickable": "true", "enabled": "true", "text": "搜索", "bounds": "[80,120][600,190]"}, "children": []}
            ],
        }
        fake_sess = _FakeSession(tree, jpg)
        ctrl = HdcController(emit_telemetry=False)
        ctrl._sess = fake_sess
        call_counter = {"n": 0}

        class _LowConfLocalClient:
            supports_resolution = False
            model = "vllm-d3-flash"

            class decisions:
                @staticmethod
                def create(**_kw):
                    call_counter["n"] += 1
                    return types.SimpleNamespace(
                        answers={
                            "screen_state": types.SimpleNamespace(choice="ready_to_act", confidence=0.8),
                            "target_box": types.SimpleNamespace(choice="#1", confidence=0.22),
                            "interaction_mode": types.SimpleNamespace(choice="tap", confidence=0.7),
                            "action_risk": types.SimpleNamespace(choice="safe", confidence=0.95),
                        }
                    )

        with tempfile.TemporaryDirectory() as tmp:
            obs = ctrl.observe(out_dir=Path(tmp), step_idx=1, ground="native")
            obs["used_uied"] = True
            _, _, _, calls = mod._decide_with_fallback(
                ctrl, _LowConfLocalClient(), obs, "goal", "", [], [], True, [], [], True, "fast", Path(tmp), 1
            )
            self.assertEqual(calls, 1)
            self.assertEqual(call_counter["n"], 1)

    def test_adaptive_clean_badges_and_yolo_grounding_modes(self):
        import inspect
        import os
        from unittest import mock
        from hdc_claw.grounding import _place_non_overlapping_badge
        from hdc_claw.yolo_core import extract_yolo_boxes, resolve_yolo_model_path

        self.assertEqual(inspect.signature(extract_yolo_boxes).parameters["conf"].default, 0.03)
        self.assertEqual(build_parser().parse_args(["observe", "--ground", "yolo_uied"]).ground, "yolo_uied")

        # Small 24x24 icon should get an outside-corner badge instead of covering its center
        small_badge = _place_non_overlapping_badge(300, 300, 324, 324, 34, 22, 720, 1560, [])
        self.assertLessEqual(small_badge[3], 300)

        # Spacious 300x100 bar should get a centered badge
        big_badge = _place_non_overlapping_badge(100, 400, 400, 500, 34, 22, 720, 1560, [])
        bc_x = (big_badge[0] + big_badge[2]) // 2
        bc_y = (big_badge[1] + big_badge[3]) // 2
        self.assertTrue(220 <= bc_x <= 280 and 430 <= bc_y <= 470)

        jpg = _make_canvas_bytes(720, 1560)
        tree = {
            "attributes": {"bounds": "[0,0][720,1560]", "bundleName": "com.test.app"},
            "children": [
                {
                    "attributes": {"type": "Button", "clickable": "true", "enabled": "true", "text": "搜索", "bounds": "[40,120][680,190]"},
                    "children": [],
                }
            ],
        }
        fake_yolo = [
            {"bounds": [42, 122, 678, 188], "type": "yolo", "text": "", "source": "yolo", "confidence": 0.9},
            {"bounds": [640, 240, 680, 280], "type": "yolo", "text": "", "source": "yolo", "confidence": 0.85},
        ]
        fake_uied = [
            {"bounds": [60, 135, 160, 175], "type": "uied", "text": "", "source": "uied"},  # >60% inside YOLO/native row -> skipped
            {"bounds": [50, 600, 360, 650], "type": "uied", "text": "", "source": "uied"},  # pure-text empty row -> kept
        ]
        with mock.patch("hdc_claw.grounding.extract_yolo_boxes", return_value=fake_yolo):
            r_yolo = build_grounding(tree, jpg, ground_mode="yolo")
            self.assertTrue(r_yolo["used_yolo"])
            self.assertFalse(r_yolo["used_uied"])
            self.assertEqual(r_yolo["box_count"], 2)  # duplicate over native skipped, extra icon kept

            r_only = build_grounding(tree, jpg, ground_mode="yolo_only")
            self.assertTrue(r_only["used_yolo"])
            self.assertEqual(r_only["box_count"], 2)
            self.assertTrue(all(t["source"] == "yolo" for t in r_only["targets"]))

            with (
                mock.patch("hdc_claw.grounding.has_uied_deps", return_value=True),
                mock.patch("hdc_claw.grounding.extract_uied_boxes", return_value=fake_uied),
            ):
                r_yu = build_grounding(None, jpg, ground_mode="yolo_uied")
                self.assertTrue(r_yu["used_yolo"])
                self.assertTrue(r_yu["used_uied"])
                self.assertEqual(r_yu["box_count"], 3)
                self.assertEqual(sum(1 for t in r_yu["targets"] if t["source"] == "uied"), 1)

        with tempfile.TemporaryDirectory() as tmp:
            fake_pt = Path(tmp) / "custom_icon.pt"
            fake_pt.write_bytes(b"pt")
            with mock.patch.dict(os.environ, {"HDC_YOLO_MODEL": str(fake_pt)}):
                self.assertEqual(resolve_yolo_model_path(), fake_pt)


if __name__ == "__main__":
    unittest.main()
