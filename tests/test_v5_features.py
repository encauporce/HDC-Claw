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
                        answers={"next_action": _Ans("need_brain_help", 0.90)}
                    )
                return types.SimpleNamespace(
                    answers={"next_action": _Ans("goal_reached", 0.95)}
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
                    answers={"next_action": _Ans("need_brain_help", 0.20)}
                ),
                types.SimpleNamespace(
                    answers={"next_action": _Ans("#1", 0.85)}
                ),
                types.SimpleNamespace(
                    answers={"next_action": _Ans("goal_reached", 0.95)}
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
                    answers={"next_action": _Ans("need_brain_help", 0.90)}
                )

            def _create_ok_after(**_kwargs):
                return types.SimpleNamespace(
                    answers={"next_action": _Ans("goal_reached", 0.95)}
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
                answers={"next_action": _Ans("goal_reached", 0.95)}
            )

        with tempfile.TemporaryDirectory() as tmp:
            orig_p = Path(tmp) / "orig.jpg"
            ann_p = Path(tmp) / "ann.jpg"
            orig_p.write_bytes(jpg)
            ann_p.write_bytes(ann_bytes)
            obs = {
                "screenshot_path": str(orig_p),
                "annotated_path": str(ann_p),
                "size": [720, 1560],
                "app": {"bundle": "com.shop.app", "page": "main"},
                "targets": res["targets"],
            }
            fake_client = types.SimpleNamespace(decisions=types.SimpleNamespace(create=_fake_create))
            mod._ask_decision(fake_client, obs, "find item", "", [], [], True, [], [], True, "medium")
            self.assertEqual(len(captured_calls), 1)
            imgs = [blk for blk in captured_calls[0]["input"] if blk.get("type") == "image"]
            self.assertEqual(len(imgs), 2)
            self.assertNotEqual(imgs[0]["data"], imgs[1]["data"])
            self.assertEqual(list(captured_calls[0]["questions"].keys()), ["next_action"])

            # With input_text & safe_handoff=True: STILL strictly 1 question with type_#i and irreversible guard
            mod._ask_decision(fake_client, obs, "search nova15pro", "nova15pro", [], [], True, [], [], True, "medium")
            self.assertEqual(len(captured_calls), 2)
            q2 = captured_calls[1]["questions"]
            self.assertEqual(list(q2.keys()), ["next_action"])
            crit = q2["next_action"]["criteria"]
            for ctrl_opt in ("goal_reached", "scroll_down", "go_back", "need_brain_help"):
                self.assertIn(ctrl_opt, crit)
            self.assertIn("irreversible commit", crit["need_brain_help"])
            self.assertTrue(any(k.startswith("type_#") for k in crit))

        # 1. SystemOne & LM Studio tests use single next_action question cleanly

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
                    "next_action": {"type": "choice", "choice": "type_#3", "confidence": 0.65, "probabilities": {"type_#3": 0.65}},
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
                questions={"next_action": {"type": "choice", "instructions": "pick", "criteria": {"type_#3": "Type 'nova' into #3"}}},
            )
            self.assertEqual(seen_sys[0][0], "http://127.0.0.1:8899/v1/systemone")
            self.assertEqual(seen_sys[0][1]["model"], "vllm-d3-flash")
            self.assertEqual(len(seen_sys[0][1]["images"]), 2)
            self.assertTrue(seen_sys[0][1]["images"][0].startswith("data:image/jpeg;base64,"))
            self.assertIn("[GOAL] search", seen_sys[0][1]["state"])
            self.assertEqual(res.answers["next_action"].choice, "type_#3")
            self.assertAlmostEqual(res.answers["next_action"].confidence, 0.65)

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
                                    "next_action": "#3",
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
                    "next_action": {"type": "choice", "instructions": "pick", "criteria": {"#3": "Tap #3"}},
                },
            )
            self.assertEqual(seen_oai[0][0], "http://127.0.0.1:1234/v1/chat/completions")
            self.assertEqual(seen_oai[0][1]["model"], "local-vlm")
            self.assertEqual(res2.answers["next_action"].choice, "#3")
            self.assertAlmostEqual(res2.answers["next_action"].confidence, 0.91)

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
                            "next_action": types.SimpleNamespace(choice="#1", confidence=0.22),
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

    def test_stateful_redbox_compositing_and_semantic_action(self):
        import importlib.util
        scripts_dir = Path(__file__).resolve().parents[1] / "skills" / "harmonyos-hdc" / "scripts"
        if str(scripts_dir) not in __import__("sys").path:
            __import__("sys").path.insert(0, str(scripts_dir))
        import d3_stateful_server as srv

        spec = importlib.util.spec_from_file_location("decision_loop_mod", scripts_dir / "decision_loop.py")
        dl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dl)

        orig = _make_canvas_bytes(1080, 2400)
        for kind, bnd in [
            ("tap", [80, 300, 500, 420]),
            ("type", [80, 160, 960, 260]),
            ("scroll_down", None),
            ("scroll_up", None),
            ("go_back", None),
        ]:
            out = srv.render_history_action_image(orig, kind, bounds=bnd, image_size=(1080, 2400), max_side=780)
            with Image.open(io.BytesIO(out)) as im:
                self.assertEqual(max(im.size), 780)
                px = list(im.getdata())
                has_red = any(r > 200 and g < 90 and b < 110 for (r, g, b) in px)
                self.assertTrue(has_red, f"Expected red action marker for kind={kind}")

        obs = {
            "targets": [
                {"id": 1, "type": "Button", "text": "价格升序", "bounds": [10, 20, 100, 80]},
                {"id": 2, "type": "SearchField", "text": "搜索", "bounds": [20, 90, 600, 170]},
                {"id": 3, "type": "Image", "text": "", "bounds": [610, 90, 690, 170]},
            ]
        }
        k1, t1, b1 = dl._format_semantic_action("#1", obs, "nova15pro")
        self.assertEqual((k1, b1), ("tap", [10, 20, 100, 80]))
        self.assertIn("价格升序", t1)
        self.assertNotIn("#", t1)

        k2, t2, b2 = dl._format_semantic_action("type_#2", obs, "nova15pro")
        self.assertEqual((k2, b2), ("type", [20, 90, 600, 170]))
        self.assertIn("nova15pro", t2)
        self.assertNotIn("#", t2)

        k3, t3, b3 = dl._format_semantic_action("#3", obs, "")
        self.assertEqual((k3, b3), ("tap", [610, 90, 690, 170]))
        self.assertNotIn("#", t3)

        k4, t4, b4 = dl._format_semantic_action("scroll_down", obs, "")
        self.assertEqual((k4, t4, b4), ("scroll_down", "scroll_down", None))

    def test_single_token_label_pool_and_ssm_checkpoint_reset(self):
        scripts_dir = Path(__file__).resolve().parents[1] / "skills" / "harmonyos-hdc" / "scripts"
        if str(scripts_dir) not in __import__("sys").path:
            __import__("sys").path.insert(0, str(scripts_dir))
        import d3_stateful_server as srv
        import eval_stateful_kv as ev

        vocab_map = {ch: idx + 10 for idx, ch in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789")}
        next_tid = 200
        for c1 in "ABCDEFGHI":
            for c2 in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                vocab_map[c1 + c2] = next_tid
                next_tid += 1

        pool = srv.build_single_token_label_pool(lambda s: [vocab_map[s]] if s in vocab_map else [1, 2], max_labels=180)
        self.assertEqual(len(pool), 180)
        self.assertEqual(len({lb for lb, _ in pool}), 180)
        self.assertEqual(len({tid for _, tid in pool}), 180)

        crit_140 = {f"#{i}": f"Tap #{i}" for i in range(1, 141)}
        qtype, _, ordered, tids = srv.prepare_question_options({"type": "choice", "criteria": crit_140}, pool)
        self.assertEqual(qtype, "choice")
        self.assertEqual(len(ordered), 140)
        self.assertEqual(len(tids), 140)

        rt = ev.MockVisualRuntime()
        eng = srv.D3StatefulEngine(rt, keep_recent_frames=2)
        try:
            sinfo = eng.start_session(goal="Test compaction", max_history_frames=3, soft_token_limit=2200)
            sid = sinfo["session_id"]
            jpg = _make_canvas_bytes(720, 1560)
            for step_i in range(1, 5):
                eng.commit_step(
                    session_id=sid,
                    step_idx=step_i,
                    app_bundle="com.test.app",
                    app_page=f"Page{step_i}",
                    action_text=f'tap Button "Btn{step_i}"',
                    action_kind="tap",
                    orig_bytes=jpg,
                    bounds=[40, 200, 300, 300],
                    image_size=(720, 1560),
                    history_mode="compact",
                    async_commit=False,
                )
            self.assertGreaterEqual(eng.compacted_count, 1)
            self.assertEqual(eng.seq0_frames, 2)
            self.assertIn("[EARLIER_ACTIONS]", rt._seq_text[0])
            self.assertNotIn("NO_SCREEN_CHANGE", rt._seq_text[0])
            self.assertNotIn("AVOID_REPEATING", rt._seq_text[0])
        finally:
            eng.shutdown()

    def test_stateful_kv_http_pipeline_and_queue_isolation(self):
        import importlib.util
        import threading
        from http.server import ThreadingHTTPServer

        scripts_dir = Path(__file__).resolve().parents[1] / "skills" / "harmonyos-hdc" / "scripts"
        if str(scripts_dir) not in __import__("sys").path:
            __import__("sys").path.insert(0, str(scripts_dir))
        import d3_stateful_server as srv
        import eval_stateful_kv as ev

        spec = importlib.util.spec_from_file_location("decision_loop_mod2", scripts_dir / "decision_loop.py")
        dl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dl)

        class _ScriptedMockRuntime(ev.MockVisualRuntime):
            def __init__(self):
                super().__init__()
                self.scored_prompts: list[str] = []
                self.script = [
                    ("wait_loading", 0.90),
                    ("need_brain_help", 0.20),  # step 2 initial (triggers AUTO-UIED!)
                    ("goal_reached", 0.95),     # step 2 after UIED
                    ("goal_reached", 0.95),     # task 2 step 1
                ]

            def eval_text(self, text: str, n_past: int, seq_id: int, logits_last: bool = False):
                res = super().eval_text(text, n_past, seq_id, logits_last=logits_last)
                if logits_last:
                    self.scored_prompts.append(self._last_prompt)
                return res

            def read_softmax_probs(self, label_token_ids: list[int]) -> list[float]:
                opt_part = self._last_prompt.split("Options:\n", 1)[1].split("\n\nReply with", 1)[0]
                keys = [ln.split(": ", 1)[1].split(": ", 1)[0].strip() for ln in opt_part.splitlines() if ": " in ln]
                want_key, want_conf = self.script.pop(0) if self.script else ("goal_reached", 0.9)
                idx = keys.index(want_key) if want_key in keys else 0
                rest_p = (1.0 - want_conf) / max(1, len(label_token_ids) - 1)
                return [want_conf if i == idx else rest_p for i in range(len(label_token_ids))]

        rt = _ScriptedMockRuntime()
        eng = srv.D3StatefulEngine(rt)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv._make_handler(eng, lambda: None))
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()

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

        client = dl.StatefulSystemOneClient(base_url=f"http://127.0.0.1:{port}", model="mock")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                q_path = Path(tmp) / "tasks.json"
                q_path.write_text(
                    json.dumps(
                        {
                            "tasks": [
                                {"id": "t1", "goal": "Goal 1", "max_steps": 4, "ground": "native", "history_mode": "compact"},
                                {"id": "t2", "goal": "Goal 2", "max_steps": 2, "ground": "native", "history_mode": "compact"},
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                doc = dl._run_task_queue(ctrl, client, q_path, Path(tmp) / "run")
                self.assertEqual([t["status"] for t in doc["tasks"]], ["goal_reached", "goal_reached"])

                trace1 = json.loads((Path(tmp) / "run" / "t1" / "trace.json").read_text(encoding="utf-8"))
                self.assertEqual(len(trace1), 2)
                self.assertIn("kv_stats", trace1[1])
                self.assertTrue(trace1[1]["kv_stats"]["seq0_intact"])
                # wait_loading committed text-only (0 frames!), and AUTO-UIED did not duplicate commit
                self.assertEqual(trace1[1]["decision_calls"], 2)
                self.assertEqual(trace1[1]["kv_stats"]["seq0_frames"], 0)
                # Ensure prompt is strictly pure-data without heuristic conclusions
                for pr in rt.scored_prompts:
                    self.assertNotIn("NO_SCREEN_CHANGE", pr)
                    self.assertNotIn("AVOID_REPEATING", pr)
                    self.assertNotIn("SCENE_CHANGED", pr)
        finally:
            httpd.shutdown()
            httpd.server_close()
            eng.shutdown()

        # Verify eval suite passes cleanly in mock mode across all 3 synthetic cases
        eval_eng = srv.D3StatefulEngine(ev.MockVisualRuntime())
        try:
            rep = ev.run_evaluation(eval_eng, ev.build_synthetic_cases())
            self.assertEqual(rep["summary"]["kv_compact_redbox"]["synth_pass"], "3/3")
            self.assertEqual(rep["summary"]["stateless_single"]["synth_pass"], "1/3")
            self.assertTrue(rep["summary"]["kv_compact_redbox"]["seq0_intact_all"])
        finally:
            eval_eng.shutdown()

    def test_harmonyos_wechat_alias_and_stateful_bugfixes(self):
        import importlib.util
        import threading
        import types
        import urllib.request
        from http.server import ThreadingHTTPServer
        from unittest import mock

        # 1. KNOWN_APPS maps HarmonyOS 微信 -> com.tencent.wechat with dynamic mainElementName resolution
        class _WechatSess(_FakeSession):
            def run_shell(self, command: str, timeout: float = 10.0, use_pty: bool = False) -> str:
                self.commands.append(command)
                if "bm dump -n com.tencent.wechat" in command:
                    return '  "mainElementName": "EntryAbility",\n'
                return "No Error"

        w_sess = _WechatSess({}, b"")
        self.assertEqual(resolve_app_target(w_sess, app="微信"), ("com.tencent.wechat", "EntryAbility"))
        b_tb, a_tb = resolve_app_target(w_sess, app="淘宝")
        self.assertEqual(b_tb, "com.taobao.taobao4hmos")
        self.assertEqual(a_tb, "MainAbility")

        scripts_dir = Path(__file__).resolve().parents[1] / "skills" / "harmonyos-hdc" / "scripts"
        if str(scripts_dir) not in __import__("sys").path:
            __import__("sys").path.insert(0, str(scripts_dir))
        import d3_stateful_server as srv
        import eval_stateful_kv as ev

        spec = importlib.util.spec_from_file_location("decision_loop_mod3", scripts_dir / "decision_loop.py")
        dl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dl)

        # 2. systemone-kv pass 1 sends 2 images (compact orig <= 780px + full ann) in 1 call (no dual-seq1 tax)
        import base64
        with tempfile.TemporaryDirectory() as tmp:
            orig_p = Path(tmp) / "orig.jpg"
            ann_p = Path(tmp) / "ann.jpg"
            orig_p.write_bytes(_make_canvas_bytes(1320, 2856))
            ann_p.write_bytes(_make_canvas_bytes(1320, 2856))
            obs = {
                "screenshot_path": str(orig_p),
                "annotated_path": str(ann_p),
                "app": {"bundle": "com.tencent.wechat", "page": "pages/Index"},
                "size": [1320, 2856],
                "used_uied": True,
                "used_yolo": False,
                "targets": [{"id": 1, "type": "Button", "text": "发现", "bounds": [700, 2600, 900, 2750]}],
            }
            seen_batches: list[list[bytes]] = []

            class _FakeKVClient:
                supports_resolution = False
                supports_stateful_kv = True

                def score_step(self, step_idx, app_bundle, app_page, images_b64, questions):
                    seen_batches.append([base64.b64decode(x) for x in images_b64])
                    res = types.SimpleNamespace(
                        answers={"next_action": types.SimpleNamespace(choice="#1", confidence=0.32)},
                        usage={},
                        timings={},
                    )
                    return res, 12.0

            _, _, _, calls_compact = dl._decide_with_fallback(
                mock.MagicMock(),
                _FakeKVClient(),
                obs,
                "goal",
                "",
                [],
                [],
                True,
                [],
                [],
                True,
                "fast",
                Path(tmp),
                1,
                current_orig_mode="compact",
            )
            self.assertEqual(calls_compact, 1)
            self.assertEqual(len(seen_batches), 1)
            self.assertEqual(len(seen_batches[0]), 2)
            with Image.open(io.BytesIO(seen_batches[0][0])) as im_orig:
                self.assertLessEqual(max(im_orig.size), 780)
            with Image.open(io.BytesIO(seen_batches[0][1])) as im_ann:
                self.assertEqual(im_ann.size, (1320, 2856))

            seen_batches.clear()
            _, _, _, calls_off = dl._decide_with_fallback(
                mock.MagicMock(),
                _FakeKVClient(),
                obs,
                "goal",
                "",
                [],
                [],
                True,
                [],
                [],
                True,
                "fast",
                Path(tmp),
                1,
                current_orig_mode="off",
            )
            self.assertEqual(calls_off, 2)
            self.assertEqual([len(b) for b in seen_batches], [1, 2])

        # 3. Low-confidence fast handoff stops on 2nd consecutive <0.30 without executing blind step 2,
        #    and resets streak on wait_loading or >=0.30
        def _run_scripted_loop(scripted_choices: list[tuple[str, float]]):
            with tempfile.TemporaryDirectory() as tmp:
                img_a = Path(tmp) / "screen_a.jpg"
                img_b = Path(tmp) / "screen_b.jpg"
                # Distinct images so no_change_streak never triggers first
                img_a.write_bytes(_make_canvas_bytes(720, 1560))
                im_alt = Image.new("RGB", (720, 1560), color=(20, 30, 40))
                buf_alt = io.BytesIO()
                im_alt.save(buf_alt, format="JPEG", quality=85)
                img_b.write_bytes(buf_alt.getvalue())
                seq = iter(scripted_choices)
                step_calls: list[dict] = []
                toggle = {"i": 0}

                def _make_obs(label_suffix: int):
                    toggle["i"] += 1
                    sp = str(img_a if (toggle["i"] % 2 == 1) else img_b)
                    return {
                        "screenshot_path": sp,
                        "annotated_path": sp,
                        "app": {"bundle": "com.tencent.wechat", "page": "pages/Index"},
                        "capture_ms": 100.0,
                        "grounding_ms": 20.0,
                        "regrounded": False,
                        "used_uied": True,
                        "used_yolo": False,
                        "box_count": 2,
                        "targets": [
                            {"id": 1, "type": "Button", "text": f"A{label_suffix}", "bounds": [10, 10, 100, 60]},
                            {"id": 2, "type": "Button", "text": f"B{label_suffix}", "bounds": [10, 80, 100, 140]},
                        ],
                        "readable_texts": [f"A{label_suffix}", f"B{label_suffix}"],
                        "size": [720, 1560],
                    }

                class _FakeCtrl:
                    platform = "hdc"

                    def observe(self, **_kw):
                        return _make_obs(toggle["i"])

                    def step(self, spec, **_kw):
                        step_calls.append(spec)
                        return {
                            "status": "ok",
                            "action": spec.get("action"),
                            "summary": f"did {spec.get('action')}",
                            "elapsed_ms": 50.0,
                            "observation": _make_obs(toggle["i"]),
                        }

                class _ScriptClient:
                    supports_resolution = False
                    supports_stateful_kv = False
                    model = "mock"

                    class decisions:
                        @staticmethod
                        def create(**_kw):
                            c, p = next(seq)
                            return types.SimpleNamespace(
                                answers={"next_action": types.SimpleNamespace(choice=c, confidence=p)}
                            )

                out = dl._execute_decision_task(
                    _FakeCtrl(),
                    _ScriptClient(),
                    {
                        "goal": "Open forum",
                        "max_steps": 8,
                        "ground": "native",
                        "low_conf_threshold": 0.30,
                        "low_conf_streak": 2,
                    },
                    Path(tmp) / "run",
                )
                return out, step_calls

        res_handoff, steps_handoff = _run_scripted_loop([("#1", 0.25), ("#2", 0.28), ("#1", 0.90)])
        self.assertEqual(res_handoff["status"], "handoff")
        self.assertIn("low-confidence", res_handoff["reason"])
        self.assertEqual(res_handoff["steps_executed"], 2)
        self.assertEqual(len(steps_handoff), 1)  # executed #1, stopped before executing blind #2

        res_reset, steps_reset = _run_scripted_loop(
            [("#1", 0.25), ("wait_loading", 0.20), ("#2", 0.28), ("#1", 0.85), ("goal_reached", 0.95)]
        )
        self.assertEqual(res_reset["status"], "goal_reached")
        self.assertEqual(len(steps_reset), 3)

        # 4. d3_stateful_server /v1/shutdown + model_key reuse / mismatch respawn
        rt_shut = ev.MockVisualRuntime()
        eng_shut = srv.D3StatefulEngine(rt_shut)
        httpd_shut = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            srv._make_handler(
                eng_shut,
                lambda: None,
                on_shutdown=lambda: threading.Thread(target=httpd_shut.shutdown, daemon=True).start(),
            ),
        )
        port_shut = httpd_shut.server_address[1]
        th_shut = threading.Thread(target=httpd_shut.serve_forever, daemon=True)
        th_shut.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port_shut}/v1/shutdown",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=2.0) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(json.loads(resp.read().decode("utf-8"))["shutting_down"])
            th_shut.join(timeout=2.5)
            self.assertFalse(th_shut.is_alive())
        finally:
            httpd_shut.server_close()
            eng_shut.shutdown()

        # Matching model_key reuses existing server without spawning
        with (
            mock.patch.object(dl, "_probe_http_json", return_value={"status": "ok", "model_key": "flash"}),
            mock.patch.object(dl, "_http_json") as m_http,
            mock.patch.object(dl, "_spawn_detached_background") as m_spawn,
        ):
            out_url = dl._ensure_local_stateful_server("http://127.0.0.1:8898", d3_model="flash", auto_start=True)
            self.assertEqual(out_url, "http://127.0.0.1:8898")
            m_http.assert_not_called()
            m_spawn.assert_not_called()

        # Mismatched model_key shuts down old server and respawns with requested model
        probe_seq = iter(
            [
                {"status": "ok", "model_key": "mini"},
                None,
                {"status": "ok", "model_key": "flash"},
            ]
        )
        with (
            mock.patch.object(dl, "_probe_http_json", side_effect=lambda *_a, **_kw: next(probe_seq, {"status": "ok", "model_key": "flash"})),
            mock.patch.object(dl, "_http_json", return_value={"ok": True}) as m_http2,
            mock.patch.object(dl, "_unload_lmstudio_d3_models"),
            mock.patch.object(dl, "_spawn_detached_background") as m_spawn2,
        ):
            out_url2 = dl._ensure_local_stateful_server("http://127.0.0.1:8898", d3_model="flash", auto_start=True)
            self.assertEqual(out_url2, "http://127.0.0.1:8898")
            m_http2.assert_called_once()
            self.assertTrue(str(m_http2.call_args[0][0]).endswith("/v1/shutdown"))
            m_spawn2.assert_called_once()
            spawned_cmd = m_spawn2.call_args[0][0]
            self.assertIn("flash", spawned_cmd)
            self.assertIn("--idle-timeout-sec", spawned_cmd)
            self.assertIn("1800", spawned_cmd)

    def test_live_queue_controls_keep_alive_and_backend_auto(self):
        import contextlib
        import importlib.util
        import os
        import sys
        import threading
        import time
        from unittest import mock

        scripts_dir = Path(__file__).resolve().parents[1] / "skills" / "harmonyos-hdc" / "scripts"
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        spec = importlib.util.spec_from_file_location("decision_loop_qctrl", scripts_dir / "decision_loop.py")
        dl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dl)

        # 1. --backend auto prefers systemone-kv when 8898/health responds ok
        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(
                dl,
                "_probe_http_json",
                side_effect=lambda url, **_kw: {"status": "ok", "model_key": "flash"} if "8898" in url else None,
            ),
            mock.patch.object(dl, "_ensure_local_stateful_server", return_value="http://127.0.0.1:8898"),
        ):
            os.environ.pop("STATEFUL_SYSTEMONE_URL", None)
            os.environ.pop("SYSTEMONE_URL", None)
            os.environ.pop("LMSTUDIO_URL", None)
            os.environ.pop("GEMINI_API_KEY", None)
            backend_chosen, _, model_chosen = dl._create_decision_client(
                backend="auto",
                model="",
                base_url="",
                systemone_url="",
                timeout_ms=0,
                auto_start=True,
                stateful_url="",
                d3_model="flash",
            )
            self.assertEqual(backend_chosen, "systemone-kv")
            self.assertEqual(model_chosen, "vllm-d3-flash")

        # 2. Live queue controls: insert_next runs ahead of lower-priority pending,
        #    cancel_queue_tasks skips cancelled IDs, keep-alive executes hot-appended task,
        #    and request_stop_queue exits keep-alive cleanly + emits queue_finished.
        with tempfile.TemporaryDirectory() as tmp:
            q_path = Path(tmp) / "tasks.json"
            q_path.write_text(
                json.dumps(
                    {
                        "tasks": [
                            {"id": "t1", "kind": "step", "step": {"action": "wait", "seconds": 0.05, "tag": "t1"}, "on_fail": "continue"},
                            {"id": "t2_hold", "kind": "step", "step": {"action": "wait", "seconds": 0.60, "tag": "hold"}, "on_fail": "continue"},
                            {"id": "t_skip", "kind": "step", "step": {"action": "wait", "seconds": 0.05, "tag": "skip"}, "on_fail": "continue"},
                            {"id": "t_low", "kind": "step", "step": {"action": "wait", "seconds": 0.05, "tag": "low"}, "on_fail": "continue"},
                        ]
                    }
                ),
                encoding="utf-8",
            )

            exec_order: list[str] = []

            class _FakeQueueCtrl:
                platform = "hdc"

                def step(self, step_spec, **_kw):
                    exec_order.append(step_spec.get("tag", step_spec.get("action", "step")))
                    if step_spec.get("action") == "wait":
                        time.sleep(float(step_spec.get("seconds", 0.05)))
                    return {
                        "status": "ok",
                        "summary": "ok",
                        "observation": {"screenshot_path": "", "annotated_path": "", "readable_texts": []},
                    }

            done_holder: dict[str, dict] = {}

            def _run_q():
                done_holder["doc"] = dl._run_task_queue(
                    _FakeQueueCtrl(),
                    mock.MagicMock(),
                    q_path,
                    Path(tmp) / "runs",
                    keep_alive_sec=5.0,
                )

            th = threading.Thread(target=_run_q, daemon=True)
            th.start()
            try:
                ev1 = dl._wait_for_queue_event(q_path, on="any", after_seq=0, poll_ms=25, timeout_sec=3.0)
                self.assertEqual(ev1["event"]["id"], "t1")
                # While t2_hold (0.60s) is running, cancel t_skip and insert t_urgent ahead of t_low
                _, cancelled = dl.cancel_queue_tasks(q_path, ["t_skip"])
                self.assertEqual(cancelled, ["t_skip"])
                dl.insert_next_queue_tasks(
                    q_path,
                    [{"id": "t_urgent", "kind": "step", "step": {"action": "wait", "seconds": 0.02, "tag": "urgent"}, "on_fail": "continue"}],
                )
                ev2 = dl._wait_for_queue_event(q_path, on="any", after_seq=ev1["next_seq"], poll_ms=25, timeout_sec=3.0)
                self.assertEqual(ev2["event"]["id"], "t2_hold")
                ev3 = dl._wait_for_queue_event(q_path, on="any", after_seq=ev2["next_seq"], poll_ms=25, timeout_sec=3.0)
                self.assertEqual(ev3["event"]["id"], "t_urgent")
                ev4 = dl._wait_for_queue_event(q_path, on="any", after_seq=ev3["next_seq"], poll_ms=25, timeout_sec=3.0)
                self.assertEqual(ev4["event"]["id"], "t_low")

                # While worker is in keep-alive idle wait, hot-append t_hot then stop cleanly
                dl.append_queue_tasks(
                    q_path,
                    [{"id": "t_hot", "kind": "step", "step": {"action": "wait", "seconds": 0.02, "tag": "hot"}, "on_fail": "continue"}],
                )
                ev5 = dl._wait_for_queue_event(q_path, on="any", after_seq=ev4["next_seq"], poll_ms=25, timeout_sec=3.0)
                self.assertEqual(ev5["event"]["id"], "t_hot")

                dl.request_stop_queue(q_path)
                ev_fin = dl._wait_for_queue_event(q_path, on="any", after_seq=ev5["next_seq"], poll_ms=25, timeout_sec=3.0)
                self.assertEqual(ev_fin["event"]["type"], "queue_finished")
            finally:
                try:
                    dl.request_stop_queue(q_path)
                except Exception:
                    pass
                th.join(timeout=3.0)
            self.assertFalse(th.is_alive())

            summary = dl.get_queue_summary(q_path)
            status_map = {t["id"]: t["status"] for t in summary["tasks"]}
            self.assertEqual(status_map["t_skip"], "cancelled")
            self.assertEqual(status_map["t_urgent"], "goal_reached")
            self.assertEqual(status_map["t_low"], "goal_reached")
            self.assertEqual(status_map["t_hot"], "goal_reached")
            self.assertNotIn("skip", exec_order)
            self.assertLess(exec_order.index("urgent"), exec_order.index("low"))
            self.assertEqual(exec_order[-1], "hot")

        # 3. CLI control fast-path runs zero-LLM / zero-HDC
        with tempfile.TemporaryDirectory() as tmp2:
            q2 = Path(tmp2) / "cli_q.json"
            q2.write_text(json.dumps({"tasks": [{"id": "base1", "goal": "g1"}]}), encoding="utf-8")
            with (
                mock.patch.object(dl, "_create_decision_client", side_effect=AssertionError("must not init LLM")),
                mock.patch.object(dl, "HdcController", side_effect=AssertionError("must not open HDC")),
            ):
                for argv in [
                    ["decision_loop.py", "--queue", str(q2), "--insert-next", '{"id":"u0","goal":"ug","on_fail":"continue"}'],
                    ["decision_loop.py", "--queue", str(q2), "--append-task", '{"id":"tail1","goal":"tg","on_fail":"continue"}'],
                    ["decision_loop.py", "--queue", str(q2), "--cancel-task", "base1"],
                    ["decision_loop.py", "--queue", str(q2), "--queue-status"],
                    ["decision_loop.py", "--queue", str(q2), "--stop-queue"],
                ]:
                    buf = io.StringIO()
                    with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(buf):
                        dl.main()
                    parsed_out = json.loads(buf.getvalue())
                    self.assertIn("summary", parsed_out)
            fin_sum = dl.get_queue_summary(q2)
            self.assertEqual([t["id"] for t in fin_sum["tasks"]], ["u0", "base1", "tail1"])
            self.assertTrue(fin_sum["stop_requested"])
            self.assertTrue(all(t["status"] == "cancelled" for t in fin_sum["tasks"]))

    def test_seq2_two_stage_frame_curation_and_l0_event_digest(self):
        import importlib.util
        import json
        import sys
        import tempfile
        import threading
        from http.server import ThreadingHTTPServer
        from pathlib import Path

        scripts_dir = Path(__file__).resolve().parents[1] / "skills" / "harmonyos-hdc" / "scripts"
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        import d3_stateful_server as srv
        import eval_stateful_kv as ev

        spec = importlib.util.spec_from_file_location("decision_loop_curate", scripts_dir / "decision_loop.py")
        dl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dl)

        class _Seq3CurationMockRuntime(ev.MockVisualRuntime):
            def __init__(self):
                super().__init__()
                self.n_seq_max = 3
                self.model_key = "flash"
                self.backend_kind = "vulkan"
                self.mm_calls = 0

            def eval_multimodal(self, text_with_markers: str, images_bytes: list[bytes], n_past: int, seq_id: int):
                self.mm_calls += 1
                return super().eval_multimodal(text_with_markers, images_bytes, n_past, seq_id)

            def read_softmax_probs(self, label_token_ids: list[int]) -> list[float]:
                prompt = self._last_prompt
                if "[CURATION_REVIEW]" in prompt or "NOT already shown in [HISTORY_CONTEXT]" in prompt:
                    if "[CURATION_REVIEW]" in prompt and "STILL needs in addition to `[Step " in prompt:
                        # Terminal prune: keep Step 1 (0.474 >= 0.45 threshold), drop Step 2 (0.22)
                        p_true = 0.474 if "Looking at `[Step 1]`" in prompt else 0.22
                    else:
                        # In-step q_new_useful: Step 1 & Step 2 useful, Step 3 false
                        p_true = 0.85 if "[CURRENT_STEP 1]" in prompt or "[CURRENT_STEP 2]" in prompt else 0.18
                    return [p_true, 1.0 - p_true]
                opt_part = prompt.split("Options:\n", 1)[1].split("\n\nReply with", 1)[0]
                keys = [ln.split(": ", 1)[1].split(": ", 1)[0].strip() for ln in opt_part.splitlines() if ": " in ln]
                want_key = "goal_reached" if "[CURRENT_STEP 3]" in prompt else "#1"
                idx = keys.index(want_key) if want_key in keys else 0
                rest_p = (1.0 - 0.90) / max(1, len(label_token_ids) - 1)
                return [0.90 if i == idx else rest_p for i in range(len(label_token_ids))]

        rt = _Seq3CurationMockRuntime()
        eng = srv.D3StatefulEngine(rt)
        try:
            sinfo = eng.start_session(goal="Check homework", max_history_frames=16)
            sid = sinfo["session_id"]
            jpg = _make_canvas_bytes(720, 1560)

            # Multi-question score_step encodes image ONCE on seq 1 and scores both questions on seq 2
            mm_before = rt.mm_calls
            sres = eng.score_step(
                session_id=sid,
                step_idx=1,
                app_bundle="com.test.hw",
                app_page="Main",
                images_bytes=[jpg],
                questions={
                    "next_action": {"type": "choice", "instructions": "pick", "criteria": {"#1": "Tap #1", "goal_reached": "Done"}},
                    "new_useful": {"type": "noul", "instructions": dl.Q_NEW_USEFUL_TMPL},
                },
            )
            self.assertEqual(rt.mm_calls - mm_before, 1)
            self.assertTrue(sres["usage"]["seq0_intact"])
            self.assertAlmostEqual(sres["answers"]["new_useful"]["noul"], 0.85, places=3)

            eng.commit_step(sid, 1, "com.test.hw", "Main", "tap #1", orig_bytes=jpg, async_commit=False)
            eng.commit_step(sid, 2, "com.test.hw", "List", "tap #1", orig_bytes=jpg, async_commit=False)
            eng.commit_step(sid, 3, "com.test.hw", "Final", "final", orig_bytes=jpg, async_commit=False)

            cur = eng.curate_frames(sid, candidate_steps=[1, 2], final_step=3)
            self.assertTrue(cur["usage"]["seq0_intact"])
            self.assertGreaterEqual(cur["scores"]["1"], 0.45)
            self.assertLess(cur["scores"]["2"], 0.45)
        finally:
            eng.shutdown()

        # End-to-end queue test verifying L0 digest (evidence_images, trajectory, readable_texts; NO trace_path/annotated_path)
        rt2 = _Seq3CurationMockRuntime()
        eng2 = srv.D3StatefulEngine(rt2)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv._make_handler(eng2, lambda: None))
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                shots = []
                for idx in range(1, 5):
                    im = Image.new("RGB", (720, 1560), color=(20 * idx, 40 * idx, 60 * idx))
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=85)
                    sp = Path(tmp) / f"s{idx}.jpg"
                    sp.write_bytes(buf.getvalue())
                    shots.append(str(sp))

                turn = {"i": 0}

                class _MultiStepCtrl:
                    platform = "hdc"

                    def _obs(self, step_num: int):
                        sp = shots[min(step_num - 1, len(shots) - 1)]
                        return {
                            "screenshot_path": sp,
                            "annotated_path": sp + ".ann.jpg",
                            "app": {"bundle": "com.test.hw", "page": f"Page{step_num}"},
                            "capture_ms": 10.0,
                            "grounding_ms": 5.0,
                            "regrounded": False,
                            "used_uied": True,
                            "used_yolo": False,
                            "box_count": 1,
                            "targets": [{"id": 1, "type": "Button", "text": f"Btn{step_num}", "bounds": [10, 10, 100, 60]}],
                            "readable_texts": [f"Text{step_num}"],
                            "size": [720, 1560],
                        }

                    def observe(self, **_kw):
                        turn["i"] += 1
                        return self._obs(turn["i"])

                    def step(self, spec, **_kw):
                        turn["i"] += 1
                        return {"status": "ok", "action": spec.get("action"), "summary": "ok", "elapsed_ms": 10.0, "observation": self._obs(turn["i"])}

                q_path = Path(tmp) / "tasks.json"
                q_path.write_text(json.dumps({"tasks": [{"id": "hw1", "goal": "Check homework", "max_steps": 4}]}), encoding="utf-8")
                client = dl.StatefulSystemOneClient(base_url=f"http://127.0.0.1:{port}", model="vllm-d3-flash")
                run_dir = Path(tmp) / "runs"
                q_stdout = io.StringIO()
                with __import__("contextlib").redirect_stdout(q_stdout):
                    doc = dl._run_task_queue(_MultiStepCtrl(), client, q_path, run_dir, quiet_log=True)
                self.assertNotIn("[STEP ", q_stdout.getvalue())
                self.assertNotIn("[CURATE]", q_stdout.getvalue())
                self.assertIn("[QUEUE << hw1]", q_stdout.getvalue())
                self.assertIn("QUEUE SUMMARY", q_stdout.getvalue())
                qlog_txt = (run_dir / "queue.log").read_text(encoding="utf-8")
                self.assertIn("[STEP 1]", qlog_txt)
                self.assertIn("[CURATE]", qlog_txt)
                done_ev = next(e for e in doc["events"] if e["type"] == "task_done")
                self.assertIn("evidence_images", done_ev)
                self.assertIn("trajectory", done_ev)
                self.assertIn("readable_texts", done_ev)
                self.assertNotIn("trace_path", done_ev)
                self.assertNotIn("annotated_path", done_ev)
                roles_steps = [(x["role"], x["step"]) for x in done_ev["evidence_images"]]
                # Step 1 survived terminal pruning (>0.50); Step 2 was pruned (<0.50); Step 3 is final!
                self.assertEqual(roles_steps, [("evidence", 1), ("final", 3)])
                summary = dl.get_queue_summary(q_path)
                self.assertNotIn("annotated_path", summary["tasks"][0])
        finally:
            httpd.shutdown()
            httpd.server_close()
            eng2.shutdown()

    def test_xy_26bin_two_stage_scoring_swipe_drag_and_oscillation_guard(self):
        import importlib.util
        import json
        import sys
        import tempfile
        import threading
        import types
        from http.server import ThreadingHTTPServer
        from pathlib import Path
        from unittest import mock

        scripts_dir = Path(__file__).resolve().parents[1] / "skills" / "harmonyos-hdc" / "scripts"
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        import d3_stateful_server as srv
        import eval_stateful_kv as ev

        spec = importlib.util.spec_from_file_location("decision_loop_xy", scripts_dir / "decision_loop.py")
        dl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dl)

        # 1. Pure compute_bin_coord uses 26 bins (A..Z) and nbr3 blends across bin edge without tail bias
        probs_26 = [0.001] * 26
        probs_26[21] = 0.50  # bin V
        probs_26[22] = 0.30  # bin W
        nbr3, arg, bidx, bconf = srv.compute_bin_coord(probs_26, n_bins=26)
        self.assertEqual(bidx, 21)
        self.assertAlmostEqual(bconf, 0.50, places=3)
        self.assertAlmostEqual(arg, 21.5 / 26.0, places=4)
        self.assertGreater(nbr3, arg)  # Neighbor W pulls rightward

        # 2. History image rendering supports raw XY point crosshairs and swipe/drag arrows
        raw_jpg = _make_canvas_bytes(720, 1558)
        pt_img = srv.render_history_action_image(raw_jpg, "tap", point=[360, 400], image_size=(720, 1558))
        sw_img = srv.render_history_action_image(raw_jpg, "swipe_at", swipe_vec=[100, 300, 500, 300], image_size=(720, 1558))
        self.assertNotEqual(pt_img, raw_jpg)
        self.assertNotEqual(sw_img, raw_jpg)

        # 3. D3StatefulEngine.score_xy_step Stage 1 + Stage 2 (single image encode on seq 1, A..Z bins only)
        class _XYMockRuntime(ev.MockVisualRuntime):
            def __init__(self):
                super().__init__()
                self.n_seq_max = 3
                self.model_key = "flash"
                self.backend_kind = "cuda"
                self.mm_calls = 0

            def eval_multimodal(self, text_with_markers: str, images_bytes: list[bytes], n_past: int, seq_id: int):
                self.mm_calls += 1
                return super().eval_multimodal(text_with_markers, images_bytes, n_past, seq_id)

            def read_softmax_probs(self, label_token_ids: list[int]) -> list[float]:
                prompt = self._last_prompt
                if "[CURATION_REVIEW]" in prompt or "NOT already shown in [HISTORY_CONTEXT]" in prompt:
                    return [0.80, 0.20]
                opt_part = prompt.split("Options:\n", 1)[1].split("\n\nReply with", 1)[0]
                keys = [ln.split(": ", 1)[1].split(": ", 1)[0].strip() for ln in opt_part.splitlines() if ": " in ln]
                if "bin_00" in keys:
                    self.assertLessEqual(len(keys), 26)
                    if "X2 coordinate" in prompt:
                        want = "bin_20"
                    elif "Y2 coordinate" in prompt:
                        want = "bin_15"
                    elif "X coordinate" in prompt:
                        want = "bin_21"
                    else:
                        want = "bin_02"
                    idx = keys.index(want)
                    rest = (1.0 - 0.70) / max(1, len(keys) - 1)
                    return [0.70 if i == idx else rest for i in range(len(keys))]
                if "swipe direction" in prompt:
                    idx = keys.index("left_long")
                    rest = (1.0 - 0.85) / max(1, len(keys) - 1)
                    return [0.85 if i == idx else rest for i in range(len(keys))]
                if "[CURRENT_STEP 1]" in prompt:
                    want_act = "tap"
                elif "[CURRENT_STEP 2]" in prompt:
                    want_act = "swipe_at"
                elif "[CURRENT_STEP 3]" in prompt:
                    want_act = "drag"
                elif "[CURRENT_STEP 4]" in prompt:
                    want_act = "scroll_down"
                else:
                    want_act = "goal_reached"
                idx = keys.index(want_act)
                rest = (1.0 - 0.90) / max(1, len(keys) - 1)
                return [0.90 if i == idx else rest for i in range(len(keys))]

            assertEqual = self.assertEqual
            assertLessEqual = self.assertLessEqual

        rt = _XYMockRuntime()
        eng = srv.D3StatefulEngine(rt)
        try:
            sid = eng.start_session(goal="Test XY mode")["session_id"]

            mm0 = rt.mm_calls
            r1 = eng.score_xy_step(sid, 1, "com.test.app", "P1", raw_jpg)
            self.assertEqual(rt.mm_calls - mm0, 1)
            self.assertEqual(r1["action_type"], "tap")
            self.assertTrue(r1["usage"]["seq0_intact"])
            self.assertEqual(r1["coords"]["x_bin"], 21)
            self.assertEqual(r1["coords"]["y_bin"], 2)

            r2 = eng.score_xy_step(sid, 2, "com.test.app", "P2", raw_jpg)
            self.assertEqual(r2["action_type"], "swipe_at")
            self.assertEqual(r2["swipe_dir_dist"], "left_long")

            r3 = eng.score_xy_step(sid, 3, "com.test.app", "P3", raw_jpg)
            self.assertEqual(r3["action_type"], "drag")
            self.assertIn("x2", r3["coords"])
            self.assertEqual(r3["coords"]["x2_bin"], 20)

            # scroll_down exits after Stage 1 without asking bin_00..bin_25
            r4 = eng.score_xy_step(sid, 4, "com.test.app", "P4", raw_jpg)
            self.assertEqual(r4["action_type"], "scroll_down")
            self.assertIsNone(r4["coords"])
        finally:
            eng.shutdown()

        # 4. End-to-end decision_loop in action_mode="auto" over CUDA HTTP server + forbid_terms & oscillation guards
        rt2 = _XYMockRuntime()
        eng2 = srv.D3StatefulEngine(rt2)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv._make_handler(eng2, lambda: None))
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                shots = []
                for idx in range(1, 7):
                    im = Image.new("RGB", (720, 1558), color=(30 * idx, 20 * idx, 15 * idx))
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=85)
                    sp = Path(tmp) / f"xy_{idx}.jpg"
                    sp.write_bytes(buf.getvalue())
                    shots.append(str(sp))

                turn = {"i": 0}
                recorded_specs = []
                seen_grounds = []

                class _XYCtrl:
                    platform = "hdc"
                    _last_tree = {
                        "attributes": {"bounds": "[0,0][720,1558]"},
                        "children": [
                            {"attributes": {"text": "SafeBtn", "bounds": "[560,120][640,180]", "clickable": "true"}},
                        ],
                    }

                    def _obs(self, k: int):
                        sp = shots[min(k - 1, len(shots) - 1)]
                        return {
                            "screenshot_path": sp,
                            "annotated_path": sp,
                            "app": {"bundle": "com.test.app", "page": f"Page{k}"},
                            "capture_ms": 10.0,
                            "grounding_ms": 0.0,
                            "regrounded": False,
                            "used_uied": False,
                            "used_yolo": False,
                            "box_count": 0,
                            "targets": [],
                            "readable_texts": [f"Text{k}"],
                            "size": [720, 1558],
                        }

                    def observe(self, **kw):
                        seen_grounds.append(kw.get("ground"))
                        turn["i"] += 1
                        return self._obs(turn["i"])

                    def step(self, spec, **kw):
                        seen_grounds.append(kw.get("ground"))
                        recorded_specs.append(spec)
                        turn["i"] += 1
                        return {"status": "ok", "action": spec.get("action"), "summary": "ok", "elapsed_ms": 10.0, "observation": self._obs(turn["i"])}

                client = dl.StatefulSystemOneClient(base_url=f"http://127.0.0.1:{port}", model="vllm-d3-flash")
                self.assertEqual(client.get_backend_kind(), "cuda")
                out = dl._execute_decision_task(
                    _XYCtrl(),
                    client,
                    {"id": "xy_run", "goal": "Reach step 5", "max_steps": 6, "action_mode": "auto"},
                    Path(tmp) / "run_xy",
                )
                self.assertEqual(out["status"], "goal_reached")
                self.assertTrue(all(g == "off" for g in seen_grounds))
                self.assertEqual(recorded_specs[0]["action"], "tap")
                self.assertAlmostEqual(recorded_specs[0]["x"], 595, delta=15)
                self.assertEqual(recorded_specs[1]["action"], "swipe")
                self.assertLess(recorded_specs[1]["x2"], recorded_specs[1]["x"])  # left_long
                self.assertEqual(recorded_specs[2]["action"], "swipe")
                self.assertEqual(recorded_specs[3]["action"], "scroll_down")

                # Forbid point guard blocks tap inside compact forbidden control
                hit = dl._check_forbid_at_point(_XYCtrl(), {"size": [720, 1558], "targets": []}, 595, 150, ["SafeBtn"])
                self.assertIn("SafeBtn", hit or "")

                # _finalize_observation with ground="off" preserves raw device logical size even when preset shrinks JPEG
                with mock.patch("hdc_claw.controller._observe_state_path", return_value=Path(tmp) / "obs_state.json"):
                    raw_900 = _make_canvas_bytes(900, 1800)
                    ctrl_sz = HdcController(driver="adb", use_daemon=False)
                    ctrl_sz.platform = "adb"
                    ctrl_sz.host = ""
                    ctrl_sz.port = 0
                    obs_sz = ctrl_sz._finalize_observation(
                        raw_bytes=raw_900,
                        tree=None,
                        capture_ms=10.0,
                        preset="fast",
                        ground="off",
                        out_dir=Path(tmp) / "sz_out",
                        step_idx=1,
                    )
                    self.assertEqual(obs_sz["image_resolution"], [720, 1440])
                    self.assertEqual(obs_sz["size"], [900, 1800])

                # 2-cycle oscillation A->B->A->B + go_back preserving low_conf_count triggers handoff early
                img_a = Path(shots[0])
                img_b = Path(shots[1])
                osc_i = {"n": 0}
                osc_seq = iter([("#1", 0.25), ("go_back", 0.55), ("#1", 0.25), ("#1", 0.25)])

                class _OscCtrl:
                    platform = "hdc"

                    def _obs(self):
                        osc_i["n"] += 1
                        sp = str(img_a if (osc_i["n"] % 2 == 1) else img_b)
                        return {
                            "screenshot_path": sp,
                            "annotated_path": sp,
                            "app": {"bundle": "com.osc", "page": f"P{osc_i['n'] % 2}"},
                            "capture_ms": 5.0,
                            "grounding_ms": 1.0,
                            "regrounded": False,
                            "used_uied": True,
                            "used_yolo": False,
                            "box_count": 1,
                            "targets": [{"id": 1, "type": "Btn", "text": f"B{osc_i['n']}", "bounds": [0, 0, 50, 50]}],
                            "readable_texts": [f"T{osc_i['n']}"],
                            "size": [720, 1558],
                        }

                    def observe(self, **_kw):
                        return self._obs()

                    def step(self, spec, **_kw):
                        return {"status": "ok", "action": spec.get("action"), "summary": "ok", "elapsed_ms": 5.0, "observation": self._obs()}

                class _OscClient:
                    supports_resolution = False
                    supports_stateful_kv = False
                    model = "mock"

                    class decisions:
                        @staticmethod
                        def create(**_kw):
                            c, p = next(osc_seq)
                            return types.SimpleNamespace(
                                answers={"next_action": types.SimpleNamespace(choice=c, confidence=p)}
                            )

                osc_out = dl._execute_decision_task(
                    _OscCtrl(),
                    _OscClient(),
                    {"id": "osc", "goal": "No loop", "max_steps": 10, "ground": "native", "low_conf_threshold": 0.30, "low_conf_streak": 2},
                    Path(tmp) / "run_osc",
                )
                self.assertEqual(osc_out["status"], "handoff")
                self.assertIn("low-confidence", osc_out["reason"])
                self.assertEqual(osc_out["steps_executed"], 3)

                # Separate test with high-confidence alternating actions triggers 2-cycle oscillation handoff at step 4
                osc_i2 = {"n": 0}
                osc_seq2 = iter([("#1", 0.80), ("go_back", 0.80), ("#1", 0.80), ("#1", 0.80)])

                class _OscClient2:
                    supports_resolution = False
                    supports_stateful_kv = False
                    model = "mock"

                    class decisions:
                        @staticmethod
                        def create(**_kw):
                            c, p = next(osc_seq2)
                            return types.SimpleNamespace(
                                answers={"next_action": types.SimpleNamespace(choice=c, confidence=p)}
                            )

                class _OscCtrl2(_OscCtrl):
                    def _obs(self):
                        osc_i2["n"] += 1
                        sp = str(img_a if (osc_i2["n"] % 2 == 1) else img_b)
                        return {
                            "screenshot_path": sp,
                            "annotated_path": sp,
                            "app": {"bundle": "com.osc", "page": f"P{osc_i2['n'] % 2}"},
                            "capture_ms": 5.0,
                            "grounding_ms": 1.0,
                            "regrounded": False,
                            "used_uied": True,
                            "used_yolo": False,
                            "box_count": 1,
                            "targets": [{"id": 1, "type": "Btn", "text": f"B{osc_i2['n']}", "bounds": [0, 0, 50, 50]}],
                            "readable_texts": [f"T{osc_i2['n']}"],
                            "size": [720, 1558],
                        }

                osc_out2 = dl._execute_decision_task(
                    _OscCtrl2(),
                    _OscClient2(),
                    {"id": "osc2", "goal": "No loop", "max_steps": 10, "ground": "native"},
                    Path(tmp) / "run_osc2",
                )
                self.assertEqual(osc_out2["status"], "handoff")
                self.assertIn("oscillation", osc_out2["reason"].lower())
                self.assertEqual(osc_out2["steps_executed"], 3)

                # Vertical scroll ping-pong (scroll_down <-> scroll_up, reversals >= 3) triggers handoff even on distinct frames
                def _run_scroll_case(run_name: str, actions_seq):
                    sc_i = {"n": 0}
                    sc_it = iter(actions_seq)
                    executed_actions: list[str] = []

                    class _ScrollClient:
                        supports_resolution = False
                        supports_stateful_kv = False
                        model = "mock"

                        class decisions:
                            @staticmethod
                            def create(**_kw):
                                c, p = next(sc_it)
                                return types.SimpleNamespace(
                                    answers={"next_action": types.SimpleNamespace(choice=c, confidence=p)}
                                )

                    class _ScrollCtrl(_OscCtrl):
                        def _obs(self):
                            sc_i["n"] += 1
                            sp = str(shots[(sc_i["n"] - 1) % len(shots)])
                            return {
                                "screenshot_path": sp,
                                "annotated_path": sp,
                                "app": {"bundle": "com.scroll", "page": f"Page{sc_i['n']}"},
                                "capture_ms": 5.0,
                                "grounding_ms": 1.0,
                                "regrounded": False,
                                "used_uied": True,
                                "used_yolo": False,
                                "box_count": 1,
                                "targets": [{"id": 1, "type": "Btn", "text": f"B{sc_i['n']}", "bounds": [0, 0, 50, 50]}],
                                "readable_texts": [f"ScrollT{sc_i['n']}"],
                                "size": [720, 1558],
                            }

                        def step(self, spec, **kw):
                            executed_actions.append(str(spec.get("action") or ""))
                            return super().step(spec, **kw)

                    res = dl._execute_decision_task(
                        _ScrollCtrl(),
                        _ScrollClient(),
                        {"id": run_name, "goal": "Scroll test", "max_steps": 10, "ground": "native"},
                        Path(tmp) / run_name,
                    )
                    return res, executed_actions

                scroll_osc_out, scroll_osc_exec = _run_scroll_case(
                    "scroll_osc",
                    [("scroll_down", 0.80), ("scroll_up", 0.80), ("scroll_down", 0.80), ("scroll_up", 0.80)],
                )
                self.assertEqual(scroll_osc_out["status"], "handoff")
                self.assertIn("Scroll oscillation detected", scroll_osc_out["reason"])
                self.assertEqual(scroll_osc_out["steps_executed"], 4)
                self.assertEqual(scroll_osc_exec, ["scroll_down", "scroll_up", "scroll_down"])

                scroll_ok_out, scroll_ok_exec = _run_scroll_case(
                    "scroll_ok",
                    [
                        ("scroll_up", 0.80),
                        ("scroll_up", 0.80),
                        ("scroll_down", 0.80),
                        ("scroll_down", 0.80),
                        ("goal_reached", 0.95),
                    ],
                )
                self.assertEqual(scroll_ok_out["status"], "goal_reached")
                self.assertEqual(scroll_ok_out["steps_executed"], 5)
                self.assertEqual(scroll_ok_exec, ["scroll_up", "scroll_up", "scroll_down", "scroll_down"])

                # wait_loading on static frames uses its own >=4 limit instead of tripping 2-step no_change_streak
                def _run_wait_case(run_name: str, actions_seq):
                    wc_it = iter(actions_seq)
                    static_sp = str(shots[0])

                    class _WaitClient:
                        supports_resolution = False
                        supports_stateful_kv = False
                        model = "mock"

                        class decisions:
                            @staticmethod
                            def create(**_kw):
                                c, p = next(wc_it)
                                return types.SimpleNamespace(
                                    answers={"next_action": types.SimpleNamespace(choice=c, confidence=p)}
                                )

                    class _WaitCtrl(_OscCtrl):
                        def _obs(self):
                            return {
                                "screenshot_path": static_sp,
                                "annotated_path": static_sp,
                                "app": {"bundle": "com.wait", "page": "Loading"},
                                "capture_ms": 5.0,
                                "grounding_ms": 1.0,
                                "regrounded": False,
                                "used_uied": True,
                                "used_yolo": False,
                                "box_count": 1,
                                "targets": [{"id": 1, "type": "Btn", "text": "Static", "bounds": [0, 0, 50, 50]}],
                                "readable_texts": ["Loading"],
                                "size": [720, 1558],
                            }

                    return dl._execute_decision_task(
                        _WaitCtrl(),
                        _WaitClient(),
                        {"id": run_name, "goal": "Wait test", "max_steps": 10, "ground": "native"},
                        Path(tmp) / run_name,
                    )

                with mock.patch.object(dl.time, "sleep", return_value=None):
                    wait3_out = _run_wait_case(
                        "wait3_ok",
                        [("wait_loading", 0.90), ("wait_loading", 0.90), ("wait_loading", 0.90), ("goal_reached", 0.95)],
                    )
                    self.assertEqual(wait3_out["status"], "goal_reached")
                    self.assertEqual(wait3_out["steps_executed"], 4)

                    wait4_out = _run_wait_case(
                        "wait4_stop",
                        [("wait_loading", 0.90), ("wait_loading", 0.90), ("wait_loading", 0.90), ("wait_loading", 0.90)],
                    )
                    self.assertEqual(wait4_out["status"], "stopped")
                    self.assertIn("4 consecutive wait_loading steps", wait4_out["reason"])

                # Stage 2 XY confidence: wide horizontal bar (x_conf=0.09, y_conf=0.40) passes;
                # two consecutive both-axis flat XY predictions (x_conf=0.12, y_conf=0.20) handoff
                def _run_xy_conf_case(run_name: str, xy_seq):
                    xc_i = {"n": 0}
                    xc_it = iter(xy_seq)
                    committed_texts: list[str] = []

                    class _XYConfClient:
                        supports_resolution = False
                        supports_stateful_kv = True
                        model = "mock"
                        enable_in_step_curation = False

                        def get_backend_kind(self):
                            return "cuda"

                        def start_session(self, **_kw):
                            return {"session_id": "mock_sess"}

                        def score_xy_step(self, **_kw):
                            act, aconf, xconf, yconf = next(xc_it)
                            res = {
                                "action_type": act,
                                "action_conf": aconf,
                                "coords": (
                                    {
                                        "x": 0.360,
                                        "y": 0.096,
                                        "x_arg": 0.36538,
                                        "y_arg": 0.09615,
                                        "x_bin": 9,
                                        "y_bin": 2,
                                        "x_conf": xconf,
                                        "y_conf": yconf,
                                        "n_bins": 26,
                                    }
                                    if act in ("tap", "type")
                                    else None
                                ),
                                "swipe_dir_dist": None,
                                "new_useful": None,
                                "usage": {},
                                "timings": {},
                            }
                            return res, 5.0

                        def commit_step(self, **kw):
                            committed_texts.append(str(kw.get("action_text") or ""))
                            return {"ok": True}

                        def reset_session(self, **_kw):
                            return {"ok": True}

                    class _XYConfCtrl(_OscCtrl):
                        def _obs(self):
                            xc_i["n"] += 1
                            sp = str(shots[(xc_i["n"] - 1) % len(shots)])
                            return {
                                "screenshot_path": sp,
                                "annotated_path": sp,
                                "app": {"bundle": "com.xyconf", "page": f"Page{xc_i['n']}"},
                                "capture_ms": 5.0,
                                "grounding_ms": 0.0,
                                "regrounded": False,
                                "used_uied": False,
                                "used_yolo": False,
                                "box_count": 0,
                                "targets": [],
                                "readable_texts": [f"XYConf{xc_i['n']}"],
                                "size": [720, 1558],
                            }

                    res = dl._execute_decision_task(
                        _XYConfCtrl(),
                        _XYConfClient(),
                        {"id": run_name, "goal": "XY conf test", "max_steps": 8, "action_mode": "xy"},
                        Path(tmp) / run_name,
                    )
                    return res, committed_texts

                wide_out, wide_commits = _run_xy_conf_case(
                    "xy_wide_ok",
                    [("tap", 0.80, 0.09, 0.40), ("tap", 0.80, 0.09, 0.40), ("goal_reached", 0.95, 0.0, 0.0)],
                )
                self.assertEqual(wide_out["status"], "goal_reached")
                self.assertTrue(wide_commits and "X=360/J, Y=096/C" in wide_commits[0])

                flat_out, _ = _run_xy_conf_case(
                    "xy_flat_handoff",
                    [("tap", 0.45, 0.12, 0.20), ("tap", 0.45, 0.12, 0.20)],
                )
                self.assertEqual(flat_out["status"], "handoff")
                self.assertIn("low-confidence", flat_out["reason"])
                self.assertIn("flat XY", flat_out["reason"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            eng2.shutdown()


if __name__ == "__main__":
    unittest.main()
