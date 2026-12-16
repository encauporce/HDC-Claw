"""
Model-Agnostic Closed-Loop Device Controller (`HdcController`) for HDC-Claw.

Maintains a single persistent session (daemon IPC when available) and exposes
the canonical `observe()` -> `step(action_spec)` contract for any external AI
model, classifier (`gemini-decision-1`), Flash/VLM agent, or script.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import time
from pathlib import Path
from typing import Any

from . import config
from .adb_core import (
    KNOWN_APPS_ANDROID,
    _is_native_ascii_text,
    build_adb_launch_cmd,
)
from .config import hdc_output_dir
from .daemon import report_command_telemetry, resolve_session
from .grounding import (
    annotate_grounding_bytes,
    build_grounding,
    infer_logical_screen_size,
)
from .protocol import ANSI_ESCAPE_RE
from .ui import (
    KNOWN_APPS,
    _capture_screen_and_tree,
    _meaningful_ui_score,
    analyze_and_flatten_ui,
    build_input_text_shell_cmd,
    build_key_shell_cmd,
    build_swipe_shell_cmd,
    build_tap_shell_cmd,
    capture_screenshot_bytes,
    load_ui_cache,
    parse_bounds,
    resolve_element_from_cache_or_dump,
    save_ui_cache,
)
from .vision import compress_image_bytes, resolve_vlm_preset

OBSERVE_STATE_FILENAME = "hdc_last_observe.json"


def _observe_state_path() -> Path:
    return hdc_output_dir() / OBSERVE_STATE_FILENAME


def build_launch_shell_cmd(
    bundle: str,
    ability: str = "",
    uri: str = "",
    platform: str = "hdc",
) -> str:
    if platform == "adb":
        return build_adb_launch_cmd(bundle=bundle, ability=ability, uri=uri)
    uri_part = f" -U '{uri}'" if uri else ""
    return f"aa start -b {bundle} -a {ability}{uri_part}"


def resolve_app_target(
    sess: Any,
    app: str | None = None,
    bundle: str | None = None,
    ability: str | None = None,
) -> tuple[str, str]:
    """Resolve app alias/bundle name and true launcher ability/activity on device."""
    platform = getattr(sess, "platform", "hdc")
    b = bundle
    a = ability
    app_map = KNOWN_APPS_ANDROID if platform == "adb" else KNOWN_APPS
    if app:
        raw_app = app.strip()
        key = raw_app.lower()
        mapped: tuple[str, str] | None = None
        if key in app_map:
            mapped = app_map[key]
        elif raw_app in app_map:
            mapped = app_map[raw_app]
        if mapped is not None:
            b = b or mapped[0]
            if not a:
                a = mapped[1]
        else:
            b = b or raw_app

    if not b:
        raise ValueError("Specify app or bundle name.")

    if platform == "adb":
        if not a:
            try:
                raw_act = sess.run_shell(
                    f"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER {shlex.quote(b)}",
                    timeout=8.0,
                )
                for line in reversed(raw_act.splitlines()):
                    s_line = line.strip()
                    if "/" in s_line and not s_line.startswith("priority="):
                        pkg_part, act_part = s_line.split("/", 1)
                        if pkg_part.strip() == b:
                            a = act_part.strip()
                        else:
                            a = s_line
                        break
            except Exception:
                a = ""
        return b, (a or "")

    if not a:
        dump_raw = sess.run_shell(
            f"bm dump -n {b} | grep -E '\"mainElementName\"|\"name\": \".*Ability\"' | head -n 20",
            timeout=8.0,
        )
        main_el = re.search(r'"mainElementName":\s*"([^"]+)"', dump_raw)
        if main_el:
            a = main_el.group(1)
        else:
            found = re.findall(r'"name":\s*"([^"]*Ability[^"]*)"', dump_raw)
            for pref in ("MainAbility", "EntryAbility"):
                if pref in found:
                    a = pref
                    break
            if not a and found:
                a = found[0]
        if not a:
            a = "MainAbility"
    return b, a


class HdcController:
    """
    Reusable single-session closed-loop controller for HarmonyOS / Android automation.

    Exposes two model-agnostic primitives:
      - `observe(...)`: capture screenshot + UI tree + optional UIED grounding (`#1..#N`)
      - `step(action_spec, ...)`: execute a canonical action (by `target_id`, coords, text, or direction)
    """

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        force_scan: bool = False,
        use_daemon: bool = True,
        engine: str = "uinput",
        emit_telemetry: bool = True,
        device: str | None = None,
        driver: str | None = None,
        serial: str | None = None,
    ):
        self.host = host
        self.port = port
        self.force_scan = force_scan
        self.use_daemon = use_daemon
        self.engine = engine
        self.emit_telemetry = emit_telemetry
        self.device = device
        self.driver = driver
        self.serial = serial
        self.platform = "hdc"
        self._sess: Any = None
        self.last_observation: dict[str, Any] | None = None
        self._last_tree: dict | None = None

    def infer_cached_screen_size(self) -> tuple[int, int] | None:
        """Infer logical screen dimensions from in-memory/disk cache without device I/O."""
        obs = self._load_recent_observation()
        if obs and isinstance(obs.get("size"), (list, tuple)) and len(obs["size"]) == 2:
            w, h = int(obs["size"][0]), int(obs["size"][1])
            if w > 0 and h > 0:
                return w, h
        if self._last_tree and isinstance(self._last_tree, dict):
            b = parse_bounds((self._last_tree.get("attributes") or {}).get("bounds", ""))
            if b and b["x2"] > 0 and b["y2"] > 0:
                return int(b["x2"]), int(b["y2"])
        cache = load_ui_cache()
        if cache:
            els = cache.get("elements") or []
            max_x = max_y = 0
            for el in els:
                b = parse_bounds(el.get("bounds", ""))
                if b:
                    max_x = max(max_x, int(b["x2"]))
                    max_y = max(max_y, int(b["y2"]))
            if max_x >= 320 and max_y >= 480:
                return max_x, max_y
        return None

    def __enter__(self) -> "HdcController":
        self.ensure_session()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def ensure_session(self) -> Any:
        if self._sess is None:
            if not config.CLIENT_META.get("id"):
                config.CLIENT_META["id"] = f"{os.getpid()}-ctrl"
            self._sess = resolve_session(
                self.host,
                self.port,
                force_scan=self.force_scan,
                use_daemon=self.use_daemon,
                device=self.device,
                driver=self.driver,
                serial=self.serial,
            )
            self.host = getattr(self._sess, "host", self.host)
            self.port = getattr(self._sess, "port", self.port)
            self.serial = getattr(self._sess, "serial", self.serial)
            self.platform = getattr(self._sess, "platform", "hdc")
        return self._sess

    def close(self) -> None:
        if self._sess is not None:
            try:
                self._sess.close()
            finally:
                self._sess = None

    def _load_recent_observation(self) -> dict[str, Any] | None:
        if self.last_observation is not None:
            return self.last_observation
        state_file = _observe_state_path()
        if state_file.exists():
            try:
                return json.loads(state_file.read_text(encoding="utf-8"))
            except Exception:
                return None
        return None

    def _finalize_observation(
        self,
        raw_bytes: bytes,
        tree: dict | None,
        capture_ms: float,
        preset: str = "fast",
        ground: str = "auto",
        out_dir: str | Path | None = None,
        stem: str | None = None,
        step_idx: int | None = None,
        full_res: bool = False,
        include_tree: bool = False,
        already_compressed: tuple[int, int, int] | None = None,
        host_port: tuple[str, int] | None = None,
        via_daemon: bool = False,
    ) -> dict[str, Any]:
        """Build grounding, draw annotated screenshot, cache state, and return canonical observation."""
        ground_mode = (ground or "auto").lower()
        if already_compressed is not None:
            comp_bytes = raw_bytes
            img_w, img_h, raw_len = already_compressed
        else:
            max_w, quality = resolve_vlm_preset(preset, full_res=full_res)
            comp_bytes, img_w, img_h, raw_len = compress_image_bytes(
                raw_bytes, quality=quality, max_width=max_w, fmt="JPEG"
            )

        save_dir = Path(out_dir) if out_dir else hdc_output_dir()
        save_dir.mkdir(parents=True, exist_ok=True)
        base_name = stem or (f"step_{step_idx:02d}" if step_idx is not None else "hdc_last_observe")
        screen_path = save_dir / f"{base_name}_screen.jpg"
        if not (already_compressed is not None and screen_path.exists()):
            screen_path.write_bytes(comp_bytes)

        if already_compressed is not None:
            pw, ph = infer_logical_screen_size(tree, None) if isinstance(tree, dict) else (
                self.infer_cached_screen_size() or infer_logical_screen_size(None, comp_bytes)
            )
        else:
            pw, ph = infer_logical_screen_size(tree, raw_bytes)
            sess_obj = getattr(self, "_sess", None)
            if tree is None and self.platform == "adb" and sess_obj is not None:
                get_wm = getattr(sess_obj, "get_wm_size", None)
                if callable(get_wm):
                    wm_sz = get_wm()
                    if wm_sz and len(wm_sz) >= 2 and wm_sz[0] > 0 and wm_sz[1] > 0:
                        wm_w, wm_h = int(wm_sz[0]), int(wm_sz[1])
                        if pw > 0 and ph > 0 and (pw > ph) != (wm_w > wm_h):
                            wm_w, wm_h = wm_h, wm_w
                        pw, ph = wm_w, wm_h
        g_res = build_grounding(
            tree=tree,
            image_source=comp_bytes,
            logical_w=pw,
            logical_h=ph,
            ground_mode=ground_mode,
        )

        h_val, p_val = host_port or (self.host or "", int(self.port or 0))
        if tree is not None:
            self._last_tree = tree
            try:
                scene, els = analyze_and_flatten_ui(tree, compact=True)
                save_ui_cache(h_val, p_val, tree, scene, els, serial=getattr(self, "serial", None))
            except Exception:
                pass

        annotated_path: Path | None = None
        if ground_mode != "off" and g_res["targets"]:
            _, quality = resolve_vlm_preset(preset, full_res=full_res)
            ann_bytes = annotate_grounding_bytes(
                comp_bytes, g_res["targets"], pw, ph, quality=max(quality, 72)
            )
            annotated_path = save_dir / f"{base_name}_annotated.jpg"
            annotated_path.write_bytes(ann_bytes)

        obs: dict[str, Any] = {
            "platform": self.platform,
            "host": h_val,
            "port": p_val,
            "via_daemon": via_daemon,
            "preset": "native" if full_res else preset,
            "image_resolution": [img_w, img_h],
            "raw_bytes": raw_len,
            "compressed_bytes": len(comp_bytes),
            "capture_ms": capture_ms,
            "screenshot_path": str(screen_path),
            "annotated_path": str(annotated_path) if annotated_path else str(screen_path),
            **g_res,
        }
        if self.serial:
            obs["serial"] = self.serial
        if include_tree and tree is not None:
            obs["tree"] = tree

        self.last_observation = obs
        try:
            _observe_state_path().write_text(
                json.dumps(
                    {
                        "host": obs["host"],
                        "port": obs["port"],
                        "size": obs["size"],
                        "targets": obs["targets"],
                        "screenshot_path": obs["screenshot_path"],
                        "annotated_path": obs["annotated_path"],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass
        return obs

    def observe(
        self,
        preset: str = "fast",
        ground: str = "auto",
        out_dir: str | Path | None = None,
        stem: str | None = None,
        step_idx: int | None = None,
        full_res: bool = False,
        keep_device_temp: bool = False,
        include_tree: bool = False,
    ) -> dict[str, Any]:
        """
        Capture screenshot + UI layout tree in one session pipeline and run grounding.

        Returns structured observation `{app, size, used_uied, box_count, targets,
        readable_texts, screenshot_path, annotated_path, capture_ms, grounding_ms}`.
        """
        t0 = time.perf_counter()
        started_at = time.time()
        sess = self.ensure_session()
        ground_mode = (ground or "auto").lower()
        ok = True
        err_msg = ""
        obs: dict[str, Any] = {}
        try:
            if ground_mode == "off":
                raw_bytes = capture_screenshot_bytes(sess, keep_temp=keep_device_temp)
                tree = None
            else:
                raw_bytes, tree = _capture_screen_and_tree(
                    sess, action_cmd=None, wait_after=0.0, keep_temp=keep_device_temp
                )
                if not raw_bytes:
                    raw_bytes = capture_screenshot_bytes(sess, keep_temp=keep_device_temp)

            capture_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if not raw_bytes:
                raise RuntimeError("snapshot_display returned empty bytes.")

            obs = self._finalize_observation(
                raw_bytes=raw_bytes,
                tree=tree,
                capture_ms=capture_ms,
                preset=preset,
                ground=ground_mode,
                out_dir=out_dir,
                stem=stem,
                step_idx=step_idx,
                full_res=full_res,
                include_tree=include_tree,
                host_port=(sess.host, sess.port),
                via_daemon=getattr(sess, "is_daemon_client", False),
            )
            return obs
        except Exception as exc:
            ok = False
            err_msg = str(exc)
            raise
        finally:
            if self.emit_telemetry:
                uied_s = f" uied={obs.get('used_uied')} boxes={obs.get('box_count', 0)}" if obs else ""
                report_command_telemetry(
                    self.host,
                    self.port,
                    f"controller.observe preset={preset} ground={ground_mode}{uied_s}",
                    started_at,
                    (time.perf_counter() - t0) * 1000.0,
                    ok=ok,
                    error=err_msg,
                    sess=sess,
                )

    def reground(
        self,
        obs: dict[str, Any] | None = None,
        ground: str = "uied",
        out_dir: str | Path | None = None,
        stem: str | None = None,
        step_idx: int | None = None,
    ) -> dict[str, Any]:
        """Re-run grounding locally on an existing screenshot/tree with zero HDC device calls."""
        base = obs or self._load_recent_observation()
        if not base or not base.get("screenshot_path"):
            raise ValueError("reground requires an observation with a valid screenshot_path.")
        screen_path = Path(base["screenshot_path"])
        img_bytes = screen_path.read_bytes()
        img_wh = base.get("image_resolution") or [0, 0]
        raw_len = int(base.get("raw_bytes") or len(img_bytes))
        preset = str(base.get("preset") or "fast")
        full_res = preset == "native"
        if not stem:
            name = screen_path.stem
            stem = name[: -len("_screen")] if name.endswith("_screen") else name

        tree = base.get("tree") if isinstance(base.get("tree"), dict) else self._last_tree
        target_dir = out_dir or screen_path.parent
        new_obs = self._finalize_observation(
            raw_bytes=img_bytes,
            tree=tree,
            capture_ms=float(base.get("capture_ms") or 0.0),
            preset="fast" if full_res else preset,
            ground=ground,
            out_dir=target_dir,
            stem=stem,
            step_idx=step_idx,
            full_res=full_res,
            already_compressed=(int(img_wh[0]), int(img_wh[1]), raw_len),
            host_port=(str(base.get("host") or self.host or ""), int(base.get("port") or self.port or 0)),
            via_daemon=bool(base.get("via_daemon", False)),
        )
        new_obs["regrounded"] = True
        return new_obs

    def _resolve_target(
        self,
        action_spec: dict[str, Any],
        obs: dict[str, Any] | None,
    ) -> tuple[int | None, int | None, dict[str, Any] | None]:
        sess = self.ensure_session()
        if action_spec.get("x") is not None and action_spec.get("y") is not None:
            return int(action_spec["x"]), int(action_spec["y"]), None

        target_id = action_spec.get("target_id")
        if target_id is not None:
            clean_id = int(str(target_id).lstrip("#"))
            targets = (obs or {}).get("targets") or []
            matched = next((t for t in targets if int(t.get("id", -1)) == clean_id), None)
            if not matched:
                raise ValueError(f"target_id #{clean_id} not found in latest observation ({len(targets)} boxes).")
            cx, cy = matched["center"]
            return int(cx), int(cy), matched

        text_q = action_spec.get("text_query") or action_spec.get("target_text")
        key_q = action_spec.get("key")
        if text_q or key_q:
            el, _, _, _ = resolve_element_from_cache_or_dump(
                sess,
                text_query=text_q,
                key_query=key_q,
                index=int(action_spec.get("index", 0)),
                allow_cache=not bool(action_spec.get("fresh", False)),
            )
            cx, cy = el["center"]
            return int(cx), int(cy), el

        return None, None, None

    def _prepare_action(
        self, action_spec: dict[str, Any], t0: float
    ) -> tuple[str | None, float, float, dict[str, Any], bool]:
        """
        Resolve target/safety and build an optional single shell command + wait delay.

        Returns `(sh_cmd, wait_after, shell_timeout, base_result, already_done)`.
        """
        sess = self.ensure_session()
        platform = getattr(sess, "platform", "hdc")
        obs = self._load_recent_observation()
        pw, ph = (obs.get("size") or list(self.infer_cached_screen_size() or (1080, 2400))) if obs else list(
            self.infer_cached_screen_size() or (1080, 2400)
        )

        raw_action = str(action_spec.get("action") or "").strip().lower()
        if not raw_action:
            raise ValueError("action_spec must include 'action'.")
        engine = str(action_spec.get("engine") or self.engine)
        forbid = action_spec.get("forbid") or []

        cx, cy, matched = self._resolve_target(action_spec, obs)
        if forbid and matched:
            txt = str(matched.get("text") or "")
            for kw in forbid:
                if kw and kw in txt:
                    return (
                        None,
                        0.0,
                        0.0,
                        {
                            "status": "blocked_forbid",
                            "action": raw_action,
                            "summary": f"blocked_forbid {kw!r}",
                            "matched_keyword": kw,
                            "target": matched,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                        },
                        True,
                    )

        wait_after = action_spec.get("wait_after")
        coords = [cx, cy] if cx is not None and cy is not None else None
        out_action = raw_action
        sh_cmd = ""
        w = 0.0
        timeout = 15.0

        if raw_action in ("tap", "click", "double_click", "double-click", "long_click", "long-click"):
            if cx is None or cy is None:
                raise ValueError(f"Action '{raw_action}' requires target_id, (x,y), or text_query.")
            norm = {"tap": "click", "double_click": "double-click", "long_click": "long-click"}.get(raw_action, raw_action)
            sh_cmd = build_tap_shell_cmd(cx, cy, action=norm, engine=engine, platform=platform)
            w = float(wait_after if wait_after is not None else 0.8)
            summary = f"{norm} ({cx},{cy})"

        elif raw_action in ("tap_and_type", "type", "input_text"):
            text = str(action_spec.get("text") or "")
            if not text:
                raise ValueError(f"Action '{raw_action}' requires non-empty 'text'.")
            if cx is None or cy is None:
                raise ValueError(f"Action '{raw_action}' requires target_id or (x,y) or target_text.")
            narrow_fallback = bool(action_spec.get("fallback_tap_on_narrow", False))
            b = (matched or {}).get("bounds") or [0, 0, pw, ph]
            bw = int(b[2]) - int(b[0])
            mtype = str((matched or {}).get("type") or "")
            if narrow_fallback and matched and mtype not in ("TextInput", "TextArea", "SearchField", "Search") and bw < int(pw * 0.25):
                sh_cmd = build_tap_shell_cmd(cx, cy, action="click", engine=engine, platform=platform)
                w = float(wait_after if wait_after is not None else 0.8)
                out_action = "tap_fallback_narrow"
                summary = f"tap narrow ({cx},{cy}) instead of type"
            else:
                submit = bool(action_spec.get("submit", True))
                clear_first = bool(action_spec.get("clear_first", True))
                hide_kb = bool(action_spec.get("hide_keyboard", False))
                w = float(wait_after if wait_after is not None else (1.4 if submit else 0.8))
                timeout = 20.0
                summary = f"type {text!r} @ ({cx},{cy})"
                normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
                if platform == "adb" and not (
                    normalized_text and all(_is_native_ascii_text(line) for line in normalized_text.split("\n"))
                ):
                    input_meta = sess.input_text(
                        cx,
                        cy,
                        text,
                        clear_first=clear_first,
                        submit=submit,
                        hide_keyboard=hide_kb,
                    )
                    if w > 0:
                        time.sleep(w)
                    return (
                        None,
                        0.0,
                        timeout,
                        {
                            "status": "ok",
                            "action": out_action,
                            "coords": coords,
                            "matched": matched,
                            "summary": summary,
                            "input_method": input_meta.get("method"),
                        },
                        True,
                    )
                sh_cmd = build_input_text_shell_cmd(
                    cx,
                    cy,
                    text,
                    clear_first=clear_first,
                    submit=submit,
                    hide_keyboard=hide_kb,
                    engine=engine,
                    platform=platform,
                )

        elif raw_action in ("swipe", "scroll_down", "scroll_up", "scroll_left", "scroll_right"):
            direction = str(action_spec.get("direction") or "").lower()
            if raw_action.startswith("scroll_") and not direction:
                direction = raw_action.split("_", 1)[1]
            if direction:
                ax = cx if cx is not None else pw // 2
                ay = cy if cy is not None else ph // 2
                if direction == "down":
                    x1, y1, x2, y2 = ax, int(ph * 0.72), ax, int(ph * 0.28)
                elif direction == "up":
                    x1, y1, x2, y2 = ax, int(ph * 0.30), ax, int(ph * 0.75)
                elif direction == "left":
                    x1, y1, x2, y2 = int(pw * 0.82), ay, int(pw * 0.18), ay
                elif direction == "right":
                    x1, y1, x2, y2 = int(pw * 0.18), ay, int(pw * 0.82), ay
                else:
                    raise ValueError(f"Unsupported swipe direction: {direction}")
            else:
                x1 = int(action_spec["x"])
                y1 = int(action_spec["y"])
                x2 = int(action_spec["x2"])
                y2 = int(action_spec["y2"])
            dur = int(action_spec.get("duration_ms", action_spec.get("duration", 400)))
            keep = int(action_spec.get("keep_ms", 220))
            sh_cmd = build_swipe_shell_cmd(
                x1, y1, x2, y2, duration_ms=dur, engine=engine, keep_ms=keep, platform=platform
            )
            w = float(wait_after if wait_after is not None else 0.45)
            timeout = 12.0
            summary = f"swipe ({x1},{y1})->({x2},{y2}) keep={keep}ms"

        elif raw_action in ("key", "back", "home"):
            val = action_spec.get("val") or ("Back" if raw_action == "back" else "Home" if raw_action == "home" else None)
            if val is None:
                raise ValueError("Action 'key' requires 'val' (e.g. Back, Home, 2054).")
            sh_cmd = build_key_shell_cmd(val, engine=engine, platform=platform)
            w = float(wait_after if wait_after is not None else 0.6)
            timeout = 10.0
            summary = f"key {val}"

        elif raw_action == "launch":
            b, a = resolve_app_target(
                sess,
                app=action_spec.get("app"),
                bundle=action_spec.get("bundle"),
                ability=action_spec.get("ability"),
            )
            uri = action_spec.get("uri") or ""
            sh_cmd = build_launch_shell_cmd(b, a, uri=str(uri), platform=platform)
            w = float(wait_after if wait_after is not None else 1.5)
            summary = f"launch {b}/{a}" if a else f"launch {b}"

        elif raw_action == "wait":
            secs = float(action_spec.get("seconds", wait_after if wait_after is not None else 1.5))
            time.sleep(max(0.0, secs))
            return (
                None,
                0.0,
                0.0,
                {
                    "status": "ok",
                    "action": raw_action,
                    "summary": f"wait {secs:.2f}s",
                    "coords": coords,
                    "target": matched,
                    "command": "",
                    "output": "",
                },
                True,
            )

        elif raw_action == "shell":
            sh_cmd = str(action_spec.get("cmd") or "")
            if not sh_cmd:
                raise ValueError("Action 'shell' requires 'cmd'.")
            out_str = sess.run_shell(sh_cmd, timeout=float(action_spec.get("timeout", 15.0)))
            return (
                sh_cmd,
                0.0,
                0.0,
                {
                    "status": "ok",
                    "action": raw_action,
                    "summary": f"shell {sh_cmd[:40]}",
                    "coords": coords,
                    "target": matched,
                    "command": sh_cmd,
                    "output": ANSI_ESCAPE_RE.sub("", out_str).strip(),
                },
                True,
            )

        elif raw_action == "batch":
            from .cli import execute_batch_steps  # avoid circular top-level import
            steps = action_spec.get("steps") or []
            batch_res = execute_batch_steps(sess, steps, engine=engine, feedback_mode="none", wait_after=float(wait_after or 0.3))
            return (
                None,
                0.0,
                0.0,
                {
                    "status": "ok",
                    "action": raw_action,
                    "summary": f"batch ({len(steps)} steps)",
                    "coords": coords,
                    "target": matched,
                    "command": "",
                    "output": ANSI_ESCAPE_RE.sub("", json.dumps(batch_res, ensure_ascii=False)).strip(),
                },
                True,
            )

        else:
            raise ValueError(f"Unsupported controller action: {raw_action}")

        return (
            sh_cmd,
            w,
            timeout,
            {
                "status": "ok",
                "action": out_action,
                "summary": summary,
                "coords": coords,
                "target": matched,
                "command": sh_cmd,
                "output": "",
            },
            False,
        )

    def _run_fused_step_capture(
        self,
        sess: Any,
        sh_cmd: str,
        wait_after: float,
        raw_action: str,
        wait_change: bool,
        preset: str,
        ground: str,
        out_dir: str | Path | None,
        step_idx: int | None,
    ) -> dict[str, Any]:
        """Execute `action + sleep + snapshot + dumpLayout` in one on-device shell pipeline."""
        t_cap = time.perf_counter()
        ground_mode = (ground or "auto").lower()
        if ground_mode == "off":
            raw_bytes = capture_screenshot_bytes(sess, action_cmd=sh_cmd, wait_after=wait_after)
            tree = None
        else:
            raw_bytes, tree = _capture_screen_and_tree(sess, action_cmd=sh_cmd, wait_after=wait_after)
            if not raw_bytes:
                raw_bytes = capture_screenshot_bytes(sess, action_cmd=None, wait_after=0.0)
            # One adaptive settle if search/launch caught an unpopulated loading skeleton
            if tree is not None and (wait_change or raw_action in ("tap_and_type", "launch")):
                try:
                    _, flat_els = analyze_and_flatten_ui(tree, compact=True)
                    if 0 < len(flat_els) < 12 and _meaningful_ui_score(flat_els) < 3:
                        r2, t2 = _capture_screen_and_tree(sess, action_cmd=None, wait_after=0.65)
                        if r2:
                            raw_bytes, tree = r2, (t2 if t2 is not None else tree)
                except Exception:
                    pass

        capture_ms = round((time.perf_counter() - t_cap) * 1000.0, 1)
        if not raw_bytes:
            raise RuntimeError("snapshot_display returned empty bytes.")
        return self._finalize_observation(
            raw_bytes=raw_bytes,
            tree=tree,
            capture_ms=capture_ms,
            preset=preset,
            ground=ground_mode,
            out_dir=out_dir,
            step_idx=step_idx,
            host_port=(sess.host, sess.port),
            via_daemon=getattr(sess, "is_daemon_client", False),
        )

    def step(
        self,
        action_spec: dict[str, Any],
        observe_after: bool = False,
        preset: str = "fast",
        ground: str = "auto",
        out_dir: str | Path | None = None,
        step_idx: int | None = None,
    ) -> dict[str, Any]:
        """Execute a canonical action specification (fused single-shot when observe_after=True)."""
        t0 = time.perf_counter()
        started_at = time.time()
        sess = self.ensure_session()
        ok = True
        err_msg = ""
        result: dict[str, Any] = {}
        try:
            sh_cmd, wait_after, timeout, base_res, already_done = self._prepare_action(action_spec, t0)
            result = base_res
            if not already_done and sh_cmd:
                if observe_after:
                    obs = self._run_fused_step_capture(
                        sess,
                        sh_cmd=sh_cmd,
                        wait_after=wait_after,
                        raw_action=base_res["action"],
                        wait_change=bool(action_spec.get("wait_change", False)),
                        preset=preset,
                        ground=ground,
                        out_dir=out_dir,
                        step_idx=step_idx,
                    )
                    result["observation"] = obs
                else:
                    out_str = sess.run_shell(f"{sh_cmd}; sleep {wait_after:.2f}" if wait_after > 0 else sh_cmd, timeout=timeout)
                    result["output"] = ANSI_ESCAPE_RE.sub("", out_str).strip()
            elif observe_after and result.get("status") == "ok" and "observation" not in result:
                result["observation"] = self.observe(
                    preset=preset,
                    ground=ground,
                    out_dir=out_dir,
                    step_idx=step_idx,
                )
            result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
            return result
        except Exception as exc:
            ok = False
            err_msg = str(exc)
            raise
        finally:
            if self.emit_telemetry and getattr(self, "platform", "hdc") != "adb":
                desc = result.get("summary") or str(action_spec.get("action") or "step")
                fused = "+obs" if result.get("observation") else ""
                report_command_telemetry(
                    self.host,
                    self.port,
                    f"controller.step{fused} {desc}",
                    started_at,
                    (time.perf_counter() - t0) * 1000.0,
                    ok=ok,
                    error=err_msg,
                    sess=sess,
                )
