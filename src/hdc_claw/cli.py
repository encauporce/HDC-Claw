"""
Command Line Interface for HDC-Claw.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shlex
import shutil
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config
from .adb_core import _is_native_ascii_text, list_adb_devices
from .config import (
    CONFIG_PATH,
    DEVICE_TMP_FILES,
    DEFAULT_LONG_NAME,
    DEFAULT_SCREENSHOT_NAME,
    cleanup_device_temp_shell,
    hdc_output_dir,
    load_hdc_config,
    resolve_device_target,
    resolve_output_path,
    save_hdc_config,
    write_json_output,
)
from .controller import HdcController, build_launch_shell_cmd, resolve_app_target
from .daemon import (
    DAEMON_HOST,
    DAEMON_PORT,
    LocalHdcDaemonServer,
    report_command_telemetry,
    resolve_session,
    spawn_background_daemon,
    try_connect_daemon,
)
from .protocol import (
    ANSI_ESCAPE_RE,
    load_saved_target,
    pull_file_over_shell,
    push_file_over_shell,
)
from .ui import (
    analyze_and_flatten_ui,
    build_base64_input_cmd,
    build_input_text_shell_cmd,
    build_key_shell_cmd,
    build_swipe_shell_cmd,
    build_tap_shell_cmd,
    capture_screenshot_bytes,
    compute_ui_diff,
    execute_action_with_feedback,
    find_matching_elements,
    get_local_lan_ip,
    invalidate_ui_cache,
    load_ui_cache,
    resolve_element_from_cache_or_dump,
    save_ui_cache,
)
from .vision import (
    compress_image_bytes,
    resolve_vlm_preset,
    run_long_screen,
)


def cmd_daemon(args):
    saved = load_saved_target()
    target_host = args.host or saved.get("host", "192.168.1.115")
    target_port = args.port or saved.get("port", 35429)

    if args.action == "serve":
        verbose = bool(getattr(args, "verbose", False)) or os.environ.get(
            "HDC_DAEMON_VERBOSE", ""
        ) == "1"
        srv = LocalHdcDaemonServer(target_host, target_port, verbose=verbose)
        srv.serve_forever()
        return

    if args.action == "status":
        client = try_connect_daemon(target_host, target_port, timeout=0.3)
        if client is None:
            res = {
                "running": False,
                "daemon_addr": f"{DAEMON_HOST}:{DAEMON_PORT}",
                "log_path": str(config.DAEMON_LOG_PATH),
            }
        else:
            try:
                info = client._call({"op": "ping"})
                res = {
                    "running": True,
                    "daemon_addr": f"{DAEMON_HOST}:{DAEMON_PORT}",
                    "log_path": str(config.DAEMON_LOG_PATH),
                    **info,
                }
            finally:
                client.close()
        if args.output:
            write_json_output(args.output, res)
        else:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.action == "stop":
        client = try_connect_daemon(target_host, target_port, timeout=0.3)
        if client is not None:
            try:
                client._call({"op": "stop"})
            except Exception:
                pass
            finally:
                client.close()
        res = {"status": "stopped"}
        if args.output:
            write_json_output(args.output, res)
        else:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.action == "start":
        client = try_connect_daemon(target_host, target_port, timeout=0.2)
        if client is None:
            spawn_background_daemon(
                target_host, target_port, verbose=bool(getattr(args, "verbose", False))
            )
            for _ in range(25):
                time.sleep(0.06)
                client = try_connect_daemon(target_host, target_port, timeout=0.1)
                if client is not None:
                    break
        if client is None:
            raise RuntimeError("Failed to start background HDC daemon")
        try:
            info = client._call({"op": "ping"})
        finally:
            client.close()
        res = {"status": "started", "daemon_addr": f"{DAEMON_HOST}:{DAEMON_PORT}", **info}
        if args.output:
            write_json_output(args.output, res)
        else:
            print(json.dumps(res, ensure_ascii=False, indent=2))


def _cli_session(args, auto_scan: bool = True):
    return resolve_session(
        getattr(args, "host", None),
        getattr(args, "port", None),
        auto_scan=auto_scan,
        force_scan=getattr(args, "scan", False),
        use_daemon=not getattr(args, "no_daemon", False),
        device=getattr(args, "device", None),
        driver=getattr(args, "driver", None),
        serial=getattr(args, "serial", None),
    )


def _cli_controller(args, engine: str = "uinput", emit_telemetry: bool = False) -> HdcController:
    return HdcController(
        host=getattr(args, "host", None),
        port=getattr(args, "port", None),
        force_scan=getattr(args, "scan", False),
        use_daemon=not getattr(args, "no_daemon", False),
        engine=engine,
        emit_telemetry=emit_telemetry,
        device=getattr(args, "device", None),
        driver=getattr(args, "driver", None),
        serial=getattr(args, "serial", None),
    )


def cmd_config(args):
    cfg = load_hdc_config()
    devices = cfg.get("devices") if isinstance(cfg.get("devices"), dict) else {}
    cfg["devices"] = devices
    changed = False

    if getattr(args, "output_dir", None):
        path = Path(args.output_dir).expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        cfg["output_dir"] = str(path)
        changed = True

    if getattr(args, "adb_path", None) is not None:
        cfg["adb_path"] = str(args.adb_path).strip()
        changed = True

    if getattr(args, "default_driver", None):
        cfg["driver"] = str(args.default_driver).strip().lower()
        changed = True

    add_name = getattr(args, "add_device", None)
    if add_name:
        prof = dict(devices.get(add_name) or {})
        raw_drv = getattr(args, "device_driver", None)
        if not raw_drv:
            top_drv = getattr(args, "driver", None)
            if top_drv in ("hdc", "adb"):
                raw_drv = top_drv
        if not raw_drv:
            raw_drv = "adb" if (getattr(args, "device_serial", None) or getattr(args, "serial", None)) else prof.get("driver", "hdc")
        prof["driver"] = str(raw_drv).strip().lower()

        d_host = getattr(args, "device_host", None) or getattr(args, "host", None)
        d_port = getattr(args, "device_port", None) or getattr(args, "port", None)
        d_serial = getattr(args, "device_serial", None) or getattr(args, "serial", None)
        d_adb = getattr(args, "device_adb_path", None)
        if d_host:
            prof["host"] = str(d_host).strip()
        if d_port:
            prof["port"] = int(d_port)
        if d_serial:
            prof["serial"] = str(d_serial).strip()
        if d_adb:
            prof["adb_path"] = str(d_adb).strip()
        devices[add_name] = prof
        changed = True

    rem_name = getattr(args, "remove_device", None)
    if rem_name and rem_name in devices:
        del devices[rem_name]
        if cfg.get("default_device") == rem_name:
            cfg["default_device"] = ""
        changed = True

    def_dev = getattr(args, "default_device", None)
    if def_dev is not None:
        if def_dev and def_dev not in devices:
            raise ValueError(
                f"Cannot set --default-device to unknown profile {def_dev!r}. Configured: {', '.join(sorted(devices)) or '(none)'}"
            )
        cfg["default_device"] = def_dev
        changed = True

    if changed:
        save_hdc_config(cfg)

    payload = {
        "changed": changed,
        "config_path": str(CONFIG_PATH),
        "output_dir": str(hdc_output_dir()),
        "default_driver": cfg.get("driver", "hdc"),
        "default_device": cfg.get("default_device", ""),
        "devices": devices,
        "config": cfg,
    }
    if getattr(args, "list_devices", False):
        try:
            payload["adb_devices"] = list_adb_devices(
                adb_host=getattr(args, "host", None) or "127.0.0.1",
                adb_port=getattr(args, "port", None) or 5037,
                adb_path=cfg.get("adb_path") or None,
            )
        except Exception as exc:
            payload["adb_devices"] = []
            payload["adb_error"] = str(exc)

    write_json_output(getattr(args, "output", None), payload)


def cmd_clean_temp(args):
    sess = _cli_session(args)
    include_b64 = not args.keep_b64
    try:
        raw = sess.run_shell(cleanup_device_temp_shell(include_b64=include_b64), timeout=8.0)
    finally:
        sess.close()
    write_json_output(
        args.output,
        {
            "status": "cleaned",
            "platform": getattr(sess, "platform", "hdc"),
            "paths": DEVICE_TMP_FILES,
            "included_b64": include_b64,
            "output": ANSI_ESCAPE_RE.sub("", raw).strip(),
        },
    )


def cmd_connect(args):
    t0 = time.perf_counter()
    sess = _cli_session(args, auto_scan=True)
    platform = getattr(sess, "platform", "hdc")
    try:
        if platform == "adb":
            raw = sess.run_shell(
                "getprop ro.product.model; getprop ro.build.version.release; wm size",
                timeout=6.0,
            )
        else:
            raw = sess.run_shell(
                "param get const.product.name; param get const.ohos.fullname; aa dump -l | head -n 20",
                timeout=6.0,
            )
    finally:
        sess.close()
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    payload = {
        "status": "connected",
        "platform": platform,
        "host": sess.host,
        "port": sess.port,
        "via_daemon": getattr(sess, "is_daemon_client", False),
        "elapsed_ms": elapsed_ms,
        "device_info": ANSI_ESCAPE_RE.sub("", raw).strip(),
    }
    if getattr(sess, "serial", None):
        payload["serial"] = sess.serial
    write_json_output(args.output, payload)


def cmd_shell(args):
    t0 = time.perf_counter()
    sess = _cli_session(args)
    try:
        raw = sess.run_shell(args.cmd, timeout=args.timeout, use_pty=args.pty)
    finally:
        sess.close()
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    cleaned = ANSI_ESCAPE_RE.sub("", raw)
    write_json_output(
        args.output,
        {
            "host": sess.host,
            "port": sess.port,
            "via_daemon": getattr(sess, "is_daemon_client", False),
            "elapsed_ms": elapsed_ms,
            "command": args.cmd,
            "output": cleaned,
        },
    )


def cmd_dump_ui(args):
    t0 = time.perf_counter()
    sess = _cli_session(args)
    used_cache = False
    try:
        if args.use_cache:
            cache = load_ui_cache()
            if (
                cache
                and cache.get("valid")
                and cache.get("tree")
                and cache.get("host") == sess.host
                and cache.get("serial") == getattr(sess, "serial", None)
                and (time.time() - cache.get("timestamp", 0)) <= args.cache_ttl
            ):
                tree = cache["tree"]
                used_cache = True
            else:
                tree = sess.dump_ui_tree(keep_temp=args.keep_device_temp) or {"attributes": {}, "children": []}
        else:
            tree = sess.dump_ui_tree(keep_temp=args.keep_device_temp) or {"attributes": {}, "children": []}
    finally:
        sess.close()

    filter_re = re.compile(args.filter, re.I) if args.filter else None
    compact = not args.raw
    scene, elements = analyze_and_flatten_ui(
        tree, filter_re=filter_re, compact=compact, include_statusbar=args.include_statusbar
    )
    if not used_cache and filter_re is None and compact:
        save_ui_cache(sess.host, sess.port, tree, scene, elements, serial=getattr(sess, "serial", None))

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    write_json_output(
        args.output,
        {
            "platform": getattr(sess, "platform", "hdc"),
            "serial": getattr(sess, "serial", None),
            "host": sess.host,
            "port": sess.port,
            "via_daemon": getattr(sess, "is_daemon_client", False),
            "used_cache": used_cache,
            "elapsed_ms": elapsed_ms,
            "mode": "raw" if args.raw else "compact",
            "filter": args.filter,
            "scene": scene,
            "element_count": len(elements),
            "elements": elements,
        },
    )


def cmd_tap(args):
    t0 = time.perf_counter()
    sess = _cli_session(args)
    platform = getattr(sess, "platform", "hdc")
    try:
        target_el = None
        before_scene = None
        before_elements = None
        used_cache = False

        if args.x is not None and args.y is not None:
            cx, cy = args.x, args.y
        else:
            if not args.text and not args.key:
                raise ValueError("Must specify --text, --key, or both --x and --y for tap.")
            target_el, before_elements, before_scene, used_cache = (
                resolve_element_from_cache_or_dump(
                    sess,
                    text_query=args.text,
                    key_query=args.key,
                    index=args.index,
                    allow_cache=not args.fresh,
                )
            )
            cx, cy = target_el["center"]

        sh_cmd = build_tap_shell_cmd(cx, cy, action=args.action, engine=args.engine, platform=platform)
        fb_mode = args.feedback
        if fb_mode == "none" and args.dump_after:
            fb_mode = "summary"

        out_str, fb_data = execute_action_with_feedback(
            sess,
            sh_cmd,
            feedback_mode=fb_mode,
            wait_after=args.wait_after,
            before_scene=before_scene,
            before_elements=before_elements,
            wait_change=args.wait_change,
            annotate=getattr(args, "annotate", False),
            crop_target=target_el,
            keep_device_temp=getattr(args, "keep_device_temp", False),
            preset=getattr(args, "preset", "fast"),
        )
    finally:
        sess.close()

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    res = {
        "platform": platform,
        "action": args.action,
        "engine": args.engine,
        "via_daemon": getattr(sess, "is_daemon_client", False),
        "locator_used_cache": used_cache,
        "elapsed_ms": elapsed_ms,
        "tapped_coords": [cx, cy],
        "matched_element": target_el,
        "command": sh_cmd,
        "output": out_str,
    }
    if fb_data:
        res["feedback"] = fb_data
        if args.dump_after and "after_elements" in fb_data:
            res["after_scene"] = fb_data.get("after_scene")
            res["after_element_count"] = fb_data.get("after_element_count")
            res["after_elements"] = fb_data.get("after_elements")
    write_json_output(args.output, res)


def cmd_input_text(args):
    t0 = time.perf_counter()
    sess = _cli_session(args)
    platform = getattr(sess, "platform", "hdc")
    try:
        target_el = None
        before_scene = None
        before_elements = None
        used_cache = False

        if args.x is not None and args.y is not None:
            cx, cy = args.x, args.y
        else:
            target_el, before_elements, before_scene, used_cache = (
                resolve_element_from_cache_or_dump(
                    sess,
                    text_query=args.target_text,
                    key_query=args.key,
                    elem_types=("TextInput", "TextArea", "SearchField")
                    if not (args.target_text or args.key)
                    else None,
                    allow_cache=not args.fresh,
                )
            )
            cx, cy = target_el["center"]

        submit = bool(args.press_enter or args.submit)
        norm_text = args.text.replace("\r\n", "\n").replace("\r", "\n")
        if platform == "adb" and not (
            norm_text and all(_is_native_ascii_text(line) for line in norm_text.split("\n"))
        ):
            meta = sess.input_text(
                cx,
                cy,
                args.text,
                clear_first=args.clear_first,
                submit=submit,
                hide_keyboard=args.hide_keyboard,
            )
            out_str = json.dumps(meta, ensure_ascii=False)
            fb_data = None
            if args.feedback and args.feedback != "none":
                _, fb_data = execute_action_with_feedback(
                    sess,
                    "true",
                    feedback_mode=args.feedback,
                    wait_after=args.wait_after,
                    before_scene=before_scene,
                    before_elements=before_elements,
                    wait_change=args.wait_change,
                    annotate=getattr(args, "annotate", False),
                    crop_target=target_el,
                    keep_device_temp=getattr(args, "keep_device_temp", False),
                    preset=getattr(args, "preset", "fast"),
                )
        else:
            full_cmd = build_input_text_shell_cmd(
                cx,
                cy,
                args.text,
                clear_first=args.clear_first,
                submit=submit,
                hide_keyboard=args.hide_keyboard,
                engine=args.engine,
                platform=platform,
            )
            out_str, fb_data = execute_action_with_feedback(
                sess,
                full_cmd,
                feedback_mode=args.feedback,
                wait_after=args.wait_after,
                before_scene=before_scene,
                before_elements=before_elements,
                wait_change=args.wait_change,
                annotate=getattr(args, "annotate", False),
                crop_target=target_el,
                keep_device_temp=getattr(args, "keep_device_temp", False),
                preset=getattr(args, "preset", "fast"),
            )
    finally:
        sess.close()

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    res = {
        "platform": platform,
        "status": "input_sent",
        "via_daemon": getattr(sess, "is_daemon_client", False),
        "locator_used_cache": used_cache,
        "elapsed_ms": elapsed_ms,
        "coords": [cx, cy],
        "matched_element": target_el,
        "text": args.text,
        "submitted": submit,
        "output": out_str,
    }
    if fb_data:
        res["feedback"] = fb_data
    write_json_output(args.output, res)


def execute_batch_steps(
    sess,
    steps: list[str],
    engine: str = "uinput",
    feedback_mode: str = "none",
    wait_after: float = 0.35,
    annotate: bool = False,
    keep_device_temp: bool = False,
    preset: str = "fast",
) -> tuple[list[dict], dict | None]:
    """Execute batch step directives within one open HDC / ADB session."""
    platform = getattr(sess, "platform", "hdc")
    serial = getattr(sess, "serial", None)
    results = []
    last_scene = None
    last_elements = None

    for step in steps:
        step_str = step.strip()
        parts = step_str.split(maxsplit=1)
        verb = parts[0].lower()
        rest = parts[1] if len(parts) > 1 else ""

        if verb == "sleep":
            dur = float(rest)
            time.sleep(dur)
            results.append({"step": step_str, "status": f"slept {dur}s"})
        elif verb in ("click", "double-click", "long-click"):
            x_s, y_s = rest.split()
            sh_cmd = build_tap_shell_cmd(
                int(x_s), int(y_s), action=verb, engine=engine, platform=platform
            )
            invalidate_ui_cache()
            out = sess.run_shell(sh_cmd, timeout=8.0)
            results.append({"step": step_str, "command": sh_cmd, "output": out.strip()})
        elif verb == "swipe":
            coords = rest.split()
            x1, y1, x2, y2 = map(int, coords[:4])
            dur = int(coords[4]) if len(coords) > 4 else 400
            keep_ms = int(coords[5]) if len(coords) > 5 else 220
            sh_cmd = build_swipe_shell_cmd(
                x1, y1, x2, y2, duration_ms=dur, engine=engine, keep_ms=keep_ms, platform=platform
            )
            invalidate_ui_cache()
            out = sess.run_shell(sh_cmd, timeout=8.0)
            results.append({"step": step_str, "command": sh_cmd, "output": out.strip()})
        elif verb in ("key", "back", "home", "submit"):
            k_val = {"back": "Back", "home": "Home", "submit": "Enter"}.get(verb, rest)
            sh_cmd = build_key_shell_cmd(k_val, engine=engine, platform=platform)
            invalidate_ui_cache()
            out = sess.run_shell(sh_cmd, timeout=6.0)
            results.append({"step": step_str, "command": sh_cmd, "output": out.strip()})
        elif verb == "text":
            t_parts = rest.split(maxsplit=2)
            x, y, txt = int(t_parts[0]), int(t_parts[1]), t_parts[2]
            invalidate_ui_cache()
            if platform == "adb":
                meta = sess.input_text(x, y, txt)
                results.append({"step": step_str, "output": f"ok ({meta.get('method', 'adb')})"})
            else:
                out = sess.run_shell(build_base64_input_cmd(x, y, txt), timeout=8.0)
                results.append({"step": step_str, "output": out.strip()})
        elif verb in ("tap-text", "tap-key"):
            el, last_elements, last_scene, used_cache = resolve_element_from_cache_or_dump(
                sess,
                text_query=rest if verb == "tap-text" else None,
                key_query=rest if verb == "tap-key" else None,
                allow_cache=True,
            )
            cx, cy = el["center"]
            sh_cmd = build_tap_shell_cmd(
                cx, cy, action="click", engine=engine, platform=platform
            )
            invalidate_ui_cache()
            out = sess.run_shell(sh_cmd, timeout=8.0)
            results.append(
                {
                    "step": step_str,
                    "tapped_coords": [cx, cy],
                    "used_cache": used_cache,
                    "matched": el,
                    "output": out.strip(),
                }
            )
        elif verb == "wait-text":
            w_parts = rest.rsplit(maxsplit=1)
            if len(w_parts) == 2 and re.fullmatch(r"\d+(\.\d+)?", w_parts[1]):
                query, timeout_s = w_parts[0], float(w_parts[1])
            else:
                query, timeout_s = rest, 6.0
            deadline = time.time() + timeout_s
            found_el = None
            while time.time() < deadline:
                tree = sess.dump_ui_tree() or {"attributes": {}, "children": []}
                last_scene, last_elements = analyze_and_flatten_ui(tree, compact=True)
                save_ui_cache(sess.host, sess.port, tree, last_scene, last_elements, serial=serial)
                _, all_els = analyze_and_flatten_ui(tree, compact=False, include_statusbar=True)
                matches = find_matching_elements(all_els, text_query=query)
                if matches:
                    found_el = matches[0]
                    break
                time.sleep(0.25)
            if not found_el:
                raise RuntimeError(f"wait-text '{query}' timed out after {timeout_s}s")
            results.append({"step": step_str, "status": "found", "matched": found_el})
        elif verb == "shell":
            out = sess.run_shell(rest, timeout=15.0)
            results.append({"step": step_str, "output": ANSI_ESCAPE_RE.sub("", out).strip()})
        elif verb in ("dump-ui", "dump-summary", "dump-diff"):
            prev_sc, prev_els = last_scene, last_elements
            tree = sess.dump_ui_tree() or {"attributes": {}, "children": []}
            f_re = re.compile(rest, re.I) if (verb == "dump-ui" and rest) else None
            sc, els = analyze_and_flatten_ui(tree, filter_re=f_re, compact=True)
            if f_re is None:
                save_ui_cache(sess.host, sess.port, tree, sc, els, serial=serial)
            last_scene, last_elements = sc, els
            if verb == "dump-diff":
                results.append(
                    {"step": step_str, "diff": compute_ui_diff(prev_sc, prev_els, sc, els)}
                )
            else:
                results.append(
                    {"step": step_str, "scene": sc, "element_count": len(els), "elements": els}
                )
        else:
            raise ValueError(f"Unknown batch verb: {verb}")

    fb_data = None
    if feedback_mode and feedback_mode != "none":
        _, fb_data = execute_action_with_feedback(
            sess,
            "true",
            feedback_mode=feedback_mode,
            wait_after=wait_after,
            before_scene=last_scene,
            before_elements=last_elements,
            annotate=annotate,
            keep_device_temp=keep_device_temp,
            preset=preset,
        )
    return results, fb_data


def cmd_batch(args):
    t0 = time.perf_counter()
    steps = json.loads(args.steps)
    if not isinstance(steps, list):
        raise ValueError("--steps must be a JSON array of step strings")

    sess = _cli_session(args)
    try:
        results, fb_data = execute_batch_steps(
            sess,
            steps,
            engine=args.engine,
            feedback_mode=args.feedback,
            wait_after=args.wait_after,
            annotate=getattr(args, "annotate", False),
            keep_device_temp=getattr(args, "keep_device_temp", False),
            preset=getattr(args, "preset", "fast"),
        )
    finally:
        sess.close()

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    res = {
        "via_daemon": getattr(sess, "is_daemon_client", False),
        "elapsed_ms": elapsed_ms,
        "step_count": len(results),
        "results": results,
    }
    if fb_data:
        res["feedback"] = fb_data
    write_json_output(args.output, res)


def cmd_launch(args):
    t0 = time.perf_counter()
    sess = _cli_session(args)
    platform = getattr(sess, "platform", "hdc")
    try:
        if args.list_apps:
            if platform == "adb":
                raw = sess.run_shell("pm list packages", timeout=10.0)
                bundles = [
                    line.strip()[len("package:") :].strip()
                    for line in ANSI_ESCAPE_RE.sub("", raw).splitlines()
                    if line.strip().startswith("package:")
                ]
            else:
                raw = sess.run_shell("bm dump -a", timeout=10.0)
                bundles = [
                    line.strip()
                    for line in ANSI_ESCAPE_RE.sub("", raw).splitlines()
                    if line.strip().startswith(("com.", "ohos.", "cn.", "org."))
                ]
            write_json_output(
                args.output,
                {"platform": platform, "bundle_count": len(bundles), "bundles": bundles},
            )
            return

        bundle, ability = resolve_app_target(
            sess,
            app=args.app,
            bundle=args.bundle,
            ability=args.ability,
        )

        sh_cmd = build_launch_shell_cmd(
            bundle, ability, uri=args.uri or "", platform=platform
        )
        out_str, fb_data = execute_action_with_feedback(
            sess,
            sh_cmd,
            feedback_mode=args.feedback,
            wait_after=args.wait_after,
            annotate=getattr(args, "annotate", False),
            keep_device_temp=getattr(args, "keep_device_temp", False),
            preset=getattr(args, "preset", "fast"),
        )
    finally:
        sess.close()

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    res = {
        "platform": platform,
        "via_daemon": getattr(sess, "is_daemon_client", False),
        "elapsed_ms": elapsed_ms,
        "bundle": bundle,
        "ability": ability,
        "command": sh_cmd,
        "output": out_str,
    }
    if fb_data:
        res["feedback"] = fb_data
    write_json_output(args.output, res)


def cmd_push(args):
    local_path = Path(args.local).resolve()
    if not local_path.exists():
        raise FileNotFoundError(f"Local file not found: {local_path}")
    sess = _cli_session(args)
    platform = getattr(sess, "platform", "hdc")
    try:
        if platform == "adb":
            out = sess.push_file(str(local_path), args.remote)
            info = {
                "platform": "adb",
                "local": str(local_path),
                "remote": args.remote,
                "output": out,
            }
        else:
            info = push_file_over_shell(sess, local_path, args.remote)
    finally:
        sess.close()
    write_json_output(args.output, {"status": "pushed", **info})


def cmd_pull(args):
    sess = _cli_session(args)
    platform = getattr(sess, "platform", "hdc")
    local_dest = Path(args.local).resolve()
    try:
        if platform == "adb":
            sess.pull_file(args.remote, str(local_dest))
            bytes_len = local_dest.stat().st_size if local_dest.exists() else 0
        else:
            bytes_len = pull_file_over_shell(sess, args.remote, local_dest)
    finally:
        sess.close()
    print(f"Success! Pulled {bytes_len} bytes to: {args.local}")


def cmd_install(args):
    raw_pkg = getattr(args, "apk", None) or getattr(args, "hap", None) or getattr(args, "pkg", None)
    if not raw_pkg:
        raise ValueError("Specify --hap <.hap> (HarmonyOS) or --apk <.apk> / --pkg <path> (Android).")
    pkg_path = Path(raw_pkg).resolve()
    if not pkg_path.exists():
        raise FileNotFoundError(f"Package file not found: {pkg_path}")
    sess = _cli_session(args)
    platform = getattr(sess, "platform", "hdc")
    try:
        if platform == "adb":
            raw = sess.install_pkg(str(pkg_path))
            push_info = None
        else:
            remote_tmp = f"/data/local/tmp/{pkg_path.name}"
            push_info = push_file_over_shell(sess, pkg_path, remote_tmp)
            raw = sess.run_shell(f"bm install -p '{remote_tmp}'; rm -f '{remote_tmp}'", timeout=30.0)
    finally:
        sess.close()
    payload = {
        "status": "install_executed",
        "platform": platform,
        "package": str(pkg_path),
        "install_output": ANSI_ESCAPE_RE.sub("", raw).strip(),
    }
    if push_info is not None:
        payload["push_info"] = push_info
    write_json_output(args.output, payload)


def cmd_screen(args):
    t0 = time.perf_counter()
    sess = _cli_session(args)
    platform = getattr(sess, "platform", "hdc")
    try:
        if args.mode == "keep-awake":
            timeout_ms = getattr(args, "timeout_ms", 1800000)
            if platform == "adb":
                raw = sess.run_shell(
                    f"input keyevent 224; svc power stayon usb; settings put system screen_off_timeout {int(timeout_ms)}",
                    timeout=8.0,
                )
            else:
                raw = sess.run_shell(
                    f"power-shell wakeup; power-shell timeout -o {timeout_ms}", timeout=5.0
                )
            write_json_output(
                args.output,
                {
                    "platform": platform,
                    "mode": "keep-awake",
                    "timeout_ms": timeout_ms,
                    "note": "screen timeout extended; performance mode is NOT enabled",
                    "output": ANSI_ESCAPE_RE.sub("", raw),
                },
            )
        elif args.mode == "performance":
            if platform == "adb":
                raw = sess.run_shell("svc power stayon usb", timeout=5.0)
                write_json_output(
                    args.output,
                    {
                        "platform": "adb",
                        "mode": "performance",
                        "note": "Android USB stayon enabled (no HarmonyOS performance mode 602 equivalent)",
                        "output": ANSI_ESCAPE_RE.sub("", raw),
                    },
                )
            else:
                raw = sess.run_shell("power-shell setmode 602", timeout=5.0)
                write_json_output(
                    args.output,
                    {
                        "platform": "hdc",
                        "mode": "performance",
                        "power_mode": 602,
                        "note": "performance mode enabled; run screen --mode normal to restore mode 600",
                        "output": ANSI_ESCAPE_RE.sub("", raw),
                    },
                )
        elif args.mode == "normal":
            if platform == "adb":
                raw = sess.run_shell(
                    "svc power stayon false; settings put system screen_off_timeout 60000",
                    timeout=5.0,
                )
                write_json_output(
                    args.output,
                    {
                        "platform": "adb",
                        "mode": "normal",
                        "note": "Android stayon disabled and screen_off_timeout restored to 60000ms",
                        "output": ANSI_ESCAPE_RE.sub("", raw),
                    },
                )
            else:
                raw = sess.run_shell("power-shell setmode 600; power-shell timeout -r", timeout=5.0)
                write_json_output(
                    args.output,
                    {
                        "platform": "hdc",
                        "mode": "normal",
                        "power_mode": 600,
                        "note": "normal power mode and default screen timeout restored",
                        "output": ANSI_ESCAPE_RE.sub("", raw),
                    },
                )
        elif args.mode == "snapshot":
            full_res = getattr(args, "full_res", False)
            preset = getattr(args, "preset", "fast")
            raw_bytes = capture_screenshot_bytes(
                sess,
                temp_path="/data/local/tmp/snap_1.jpeg",
                keep_temp=getattr(args, "keep_device_temp", False),
            )
            out_path = resolve_output_path(args.output, DEFAULT_SCREENSHOT_NAME)
            fmt = "WEBP" if out_path.suffix.lower() == ".webp" else "JPEG"
            max_w, quality = resolve_vlm_preset(
                preset, quality=getattr(args, "quality", None), full_res=full_res
            )
            comp_bytes, img_w, img_h, raw_len = compress_image_bytes(
                raw_bytes, quality=quality, max_width=max_w, fmt=fmt
            )
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(comp_bytes)
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            kb = round(len(comp_bytes) / 1024, 1)
            if config.QUIET_STDOUT:
                print(
                    f"Success! Compressed screenshot saved to: {out_path} "
                    f"({img_w}x{img_h}, {len(comp_bytes)} bytes [raw {raw_len}B], {elapsed_ms}ms)"
                )
            else:
                print(
                    f"[OK] screen/snapshot | {elapsed_ms}ms | preset={'native' if full_res else preset}\n"
                    f"screen: {out_path} ({img_w}x{img_h}, {kb}KB, raw={raw_len}B)"
                )
        elif args.mode == "long-snapshot":
            return _run_long_screen_cli(sess, args, t0)
        elif args.mode == "ground":
            ctrl = _cli_controller(args, emit_telemetry=False)
            ctrl._sess = sess
            ctrl.platform = platform
            ctrl.serial = getattr(sess, "serial", None)
            obs = ctrl.observe(
                preset=getattr(args, "preset", "fast"),
                ground="auto",
                full_res=getattr(args, "full_res", False),
                keep_device_temp=getattr(args, "keep_device_temp", False),
            )
            write_json_output(args.output, obs)
    finally:
        sess.close()


def _run_long_screen_cli(sess, args, t0: float):
    out_path = resolve_output_path(
        getattr(args, "output", None), DEFAULT_LONG_NAME
    ).resolve()
    if out_path.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
        out_dir = out_path.parent
        stem = out_path.stem
        json_out = out_dir / f"{stem}_manifest.json"
    else:
        out_dir = out_path.parent
        stem = out_path.stem
        json_out = out_path

    res = run_long_screen(
        sess,
        max_pages=getattr(args, "pages", 4),
        quality=getattr(args, "quality", None),
        scroll_x=getattr(args, "scroll_x", 1400),
        start_y=getattr(args, "start_y", 1420),
        end_y=getattr(args, "end_y", 480),
        duration_ms=getattr(args, "duration", 450),
        keep_ms=getattr(args, "keep_ms", 220),
        scroll_engine=getattr(args, "scroll_engine", "touch-hold"),
        settle_sec=getattr(args, "settle", 0.35),
        out_dir=out_dir,
        stem=stem,
        keep_device_temp=getattr(args, "keep_device_temp", False),
        preset=getattr(args, "preset", "fast"),
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    res["elapsed_ms"] = elapsed_ms
    res["via_daemon"] = getattr(sess, "is_daemon_client", False)
    write_json_output(str(json_out), res)


def cmd_observe(args):
    """Capture screenshot + UI tree + optional UIED grounding via HdcController."""
    with _cli_controller(args, emit_telemetry=False) as ctrl:
        obs = ctrl.observe(
            preset=args.preset,
            ground=args.ground,
            out_dir=args.out_dir,
            stem=args.stem,
            step_idx=args.step_idx,
            full_res=args.full_res,
            keep_device_temp=args.keep_device_temp,
            include_tree=args.include_tree,
        )
    write_json_output(args.output, obs)


def cmd_step(args):
    """Execute a standard JSON/CLI action spec via HdcController."""
    if args.stdin:
        spec = json.loads(sys.stdin.read())
    elif args.json:
        spec = json.loads(args.json)
    else:
        spec = {"action": args.action}
        if args.target_id is not None:
            spec["target_id"] = args.target_id
        if args.x is not None:
            spec["x"] = args.x
        if args.y is not None:
            spec["y"] = args.y
        if args.x2 is not None:
            spec["x2"] = args.x2
        if args.y2 is not None:
            spec["y2"] = args.y2
        if args.direction:
            spec["direction"] = args.direction
        if args.text is not None:
            spec["text"] = args.text
        if args.val is not None:
            spec["val"] = args.val
        if args.app:
            spec["app"] = args.app
        if args.bundle:
            spec["bundle"] = args.bundle
        if args.ability:
            spec["ability"] = args.ability
        if args.forbid:
            spec["forbid"] = args.forbid
        spec["clear_first"] = not args.no_clear
        spec["submit"] = not args.no_submit
        spec["keep_ms"] = args.keep_ms
        if args.wait_after is not None:
            spec["wait_after"] = args.wait_after

    with _cli_controller(args, engine=args.engine, emit_telemetry=False) as ctrl:
        res = ctrl.step(
            spec,
            observe_after=args.observe_after,
            preset=args.preset,
            ground=args.ground,
            out_dir=args.out_dir,
        )
    write_json_output(args.output, res)


def cmd_swipe(args):
    """Execute directional or coordinate swipe (dead-stop -k 220ms by default)."""
    t0 = time.perf_counter()
    with _cli_controller(args, engine=args.engine, emit_telemetry=False) as ctrl:
        spec: dict = {
            "action": "swipe",
            "duration_ms": args.duration,
            "keep_ms": args.keep_ms,
            "wait_after": args.wait_after if args.feedback == "none" else 0.0,
        }
        if args.direction:
            cached_wh = ctrl.infer_cached_screen_size()
            if cached_wh is None:
                obs = ctrl.observe(preset="fast", ground="off")
                ctrl.last_observation = obs
                cached_wh = tuple(obs["size"])
            spec["direction"] = args.direction
        else:
            if None in (args.x, args.y, args.x2, args.y2):
                raise ValueError("Specify --direction or all of --x --y --x2 --y2 for swipe.")
            spec.update({"x": args.x, "y": args.y, "x2": args.x2, "y2": args.y2})
            cached_wh = None

        if args.feedback != "none":
            sess = ctrl.ensure_session()
            platform = getattr(sess, "platform", "hdc")
            pw, ph = cached_wh if cached_wh else (ctrl.infer_cached_screen_size() or (1080, 2400))
            if args.direction:
                dirs = {
                    "down": (pw // 2, int(ph * 0.72), pw // 2, int(ph * 0.28)),
                    "up": (pw // 2, int(ph * 0.30), pw // 2, int(ph * 0.75)),
                    "left": (int(pw * 0.82), ph // 2, int(pw * 0.18), ph // 2),
                    "right": (int(pw * 0.18), ph // 2, int(pw * 0.82), ph // 2),
                }
                x1, y1, x2, y2 = dirs[args.direction]
            else:
                x1, y1, x2, y2 = args.x, args.y, args.x2, args.y2
            sh_cmd = build_swipe_shell_cmd(
                x1,
                y1,
                x2,
                y2,
                duration_ms=args.duration,
                engine=args.engine,
                keep_ms=args.keep_ms,
                platform=platform,
            )
            out_str, fb_data = execute_action_with_feedback(
                sess,
                sh_cmd,
                feedback_mode=args.feedback,
                wait_after=args.wait_after,
                annotate=args.annotate,
                keep_device_temp=args.keep_device_temp,
                preset=args.preset,
            )
            res = {
                "platform": platform,
                "action": "swipe",
                "engine": args.engine,
                "via_daemon": getattr(sess, "is_daemon_client", False),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "command": sh_cmd,
                "output": out_str,
                "feedback": fb_data,
            }
        else:
            res = ctrl.step(spec)
    write_json_output(args.output, res)


def cmd_key(args):
    """Send a hardware/system key event (Back, Home, 2054, etc.)."""
    t0 = time.perf_counter()
    sess = _cli_session(args)
    platform = getattr(sess, "platform", "hdc")
    sh_cmd = build_key_shell_cmd(args.val, engine=args.engine, platform=platform)
    try:
        out_str, fb_data = execute_action_with_feedback(
            sess,
            sh_cmd,
            feedback_mode=args.feedback,
            wait_after=args.wait_after,
            annotate=args.annotate,
            keep_device_temp=args.keep_device_temp,
            preset=args.preset,
        )
    finally:
        sess.close()
    res = {
        "platform": platform,
        "action": "key",
        "val": args.val,
        "engine": args.engine,
        "via_daemon": getattr(sess, "is_daemon_client", False),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "command": sh_cmd,
        "output": out_str,
    }
    if fb_data:
        res["feedback"] = fb_data
    write_json_output(args.output, res)


def _find_packaged_skill_dir() -> Path | None:
    """Locate the canonical `skills/harmonyos-hdc` source folder."""
    here = Path(__file__).resolve()
    for parent in (here.parents[2], here.parents[3] if len(here.parents) > 3 else here.parents[2]):
        cand = parent / "skills" / "harmonyos-hdc"
        if (cand / "SKILL.md").exists():
            return cand
    return None


def cmd_skill(args):
    """Sync or inspect the canonical `harmonyos-hdc` skill installation."""
    target = Path(args.target).expanduser().resolve()
    source = Path(args.source).expanduser().resolve() if getattr(args, "source", None) else _find_packaged_skill_dir()

    if args.action == "status":
        write_json_output(
            args.output,
            {
                "status": "ok",
                "source_dir": str(source) if source else None,
                "target_dir": str(target),
                "installed": (target / "SKILL.md").exists(),
                "legacy_hdc_tool_present": (target / "scripts" / "hdc_tool.py").exists(),
            },
        )
        return

    if not source or not (source / "SKILL.md").exists():
        raise FileNotFoundError("Could not locate source skills/harmonyos-hdc directory; pass --source.")

    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        # Clean legacy monolithic copy and stale caches cleanly before syncing
        legacy_tool = target / "scripts" / "hdc_tool.py"
        if legacy_tool.exists():
            legacy_tool.unlink()
        shutil.rmtree(target / "scripts" / "__pycache__", ignore_errors=True)

    shutil.copytree(source, target, dirs_exist_ok=True)
    write_json_output(
        args.output,
        {
            "status": "installed",
            "source_dir": str(source),
            "target_dir": str(target),
        },
    )


def cmd_deliver_file(args):
    file_path = Path(args.file).resolve()
    if not file_path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")

    sess = _cli_session(args)
    platform = getattr(sess, "platform", "hdc")
    filename = file_path.name
    if platform == "adb":
        remote_dl = f"/sdcard/Download/{filename}"
        try:
            push_out = sess.push_file(str(file_path), remote_dl)
            scan_out = sess.run_shell(
                f"am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d {shlex.quote('file://' + remote_dl)}",
                timeout=8.0,
            )
        finally:
            sess.close()
        write_json_output(
            args.output,
            {
                "status": "delivered",
                "platform": "adb",
                "local_file": str(file_path),
                "android_download_path": remote_dl,
                "push_output": push_out,
                "media_scan_output": ANSI_ESCAPE_RE.sub("", scan_out).strip(),
                "open_with_result": None,
            },
        )
        return

    lan_ip = get_local_lan_ip(sess.host)
    serve_dir = str(file_path.parent)

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=serve_dir, **kw)

        def log_message(self, fmt, *a):
            pass

    httpd = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    http_port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    url = f"http://{lan_ip}:{http_port}/{filename}"
    open_with_result = None
    try:
        sh_cmd = f"aa start -A ohos.want.action.viewData -e entity.system.browsable -U '{url}'"
        raw = sess.run_shell(sh_cmd, timeout=8.0)
        time.sleep(args.wait_seconds)

        if args.open_files_app or args.open_with:
            sess.run_shell("aa start -b com.huawei.hmos.files -a EntryAbility; sleep 0.8", timeout=6.0)

        if args.open_with:
            tree = sess.dump_ui_tree()
            _, els = analyze_and_flatten_ui(tree, compact=False)
            cancel_btns = find_matching_elements(els, key_query="cancel_and_search_xmark")
            if cancel_btns:
                cx, cy = cancel_btns[0]["center"]
                tree = sess.dump_ui_tree(
                    prefix_cmd=build_tap_shell_cmd(cx, cy, "click", "uinput"), settle_sec=0.45
                )
                _, els = analyze_and_flatten_ui(tree, compact=False)

            search_inputs = find_matching_elements(els, key_query="SearchBarComp_Input")
            if search_inputs:
                sx, sy = search_inputs[0]["center"]
                in_cmd = (
                    f"{build_base64_input_cmd(sx, sy, filename)}; "
                    f"sleep 0.3; {build_key_shell_cmd(2054, 'uinput')}"
                )
                tree = sess.dump_ui_tree(prefix_cmd=in_cmd, settle_sec=0.9)
            else:
                tree = sess.dump_ui_tree()

            _, els = analyze_and_flatten_ui(tree, compact=False)
            file_rows = find_matching_elements(els, text_query=re.escape(filename))
            if not file_rows:
                raise RuntimeError(
                    f"Could not find downloaded file '{filename}' in File Manager search results"
                )
            fx, fy = file_rows[0]["center"]
            tree = sess.dump_ui_tree(
                prefix_cmd=build_tap_shell_cmd(fx, fy, "long-click", "uinput"), settle_sec=0.7
            )

            _, els = analyze_and_flatten_ui(tree, compact=False)
            open_mode_items = find_matching_elements(els, key_query="RightClickMenuComp_openMode")
            if not open_mode_items:
                open_mode_items = find_matching_elements(els, text_query="打开方式")
            if not open_mode_items:
                raise RuntimeError("Could not find '打开方式' in context menu")
            ox, oy = open_mode_items[0]["center"]
            tree = sess.dump_ui_tree(
                prefix_cmd=build_tap_shell_cmd(ox, oy, "click", "uinput"), settle_sec=0.7
            )

            _, els = analyze_and_flatten_ui(tree, compact=False)
            app_items = find_matching_elements(els, text_query=re.escape(args.open_with))
            if not app_items:
                raise RuntimeError(f"Could not find app '{args.open_with}' in Open With submenu")
            ax, ay = app_items[0]["center"]
            sess.run_shell(
                f"{build_tap_shell_cmd(ax, ay, 'click', 'uinput')}; sleep 1.0", timeout=6.0
            )
            open_with_result = {"opened_with": args.open_with, "app_menu_coords": [ax, ay]}
    finally:
        httpd.shutdown()
        sess.close()

    write_json_output(
        args.output,
        {
            "status": "delivered",
            "local_file": str(file_path),
            "served_url": url,
            "tablet_download_path": f"/storage/media/100/local/files/Docs/Download/com.huawei.hmos.browser/{filename}",
            "tablet_file_uri": f"file://docs/storage/Users/currentUser/Download/com.huawei.hmos.browser/{filename}",
            "browser_launch_output": ANSI_ESCAPE_RE.sub("", raw).strip(),
            "open_with_result": open_with_result,
        },
    )


def _add_feedback_args(parser: argparse.ArgumentParser, default_wait: float = 0.35):
    parser.add_argument(
        "-F",
        "--feedback",
        choices=["none", "diff", "summary", "full", "screen", "both", "auto", "crop"],
        default="none",
        help=(
            "Closed-loop feedback: diff/summary/full (UI), screen (image), both (UI+image), "
            "auto (UI unless canvas-empty, then image), crop (matched element image)"
        ),
    )
    parser.add_argument(
        "-W",
        "--wait-after",
        type=float,
        default=default_wait,
        help=f"Seconds to wait on-device before capturing feedback (default {default_wait}s)",
    )
    parser.add_argument(
        "--wait-change",
        action="store_true",
        help="If UI hasn't changed after --wait-after, wait an extra 0.45s and re-check once",
    )
    parser.add_argument(
        "--annotate",
        action="store_true",
        help="Draw element boxes/IDs on screen/both/auto feedback images",
    )
    parser.add_argument(
        "--preset",
        choices=["fast", "hd"],
        default="fast",
        help="VLM screenshot preset: fast (720px/q=58, recommended default for navigation) or hd (1000px/q=68, recommended for dense/small text)",
    )
    parser.add_argument(
        "--keep-device-temp",
        action="store_true",
        help="Keep /data/local/tmp temp images/UI dumps instead of deleting them after capture",
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="hdc-claw",
        description=(
            "HDC-Claw: Pure-Python HarmonyOS NEXT / 6.0 HDC & Android ADB Wireless Client & "
            "Model-Agnostic AI Agent Automation Toolkit (v5.0)."
        ),
    )
    p.add_argument("--version", action="version", version="hdc-claw 5.0.0")
    p.add_argument("--device", help="Named device profile from ~/.gemini/hdc_config.json (env: HDC_DEVICE)")
    p.add_argument(
        "--driver",
        choices=["auto", "hdc", "adb"],
        default="auto",
        help="Device transport driver: auto (default), hdc (HarmonyOS), or adb (Android)",
    )
    p.add_argument("--serial", help="Android ADB device serial or ip:port (env: ANDROID_SERIAL)")
    p.add_argument("--host", help="Device IP address (HDC) or ADB server host (default 127.0.0.1 for ADB)")
    p.add_argument("--port", type=int, help="HDC wireless debugging port (or ADB server port, default 5037)")
    p.add_argument(
        "--scan", action="store_true", help="Force scan ports 30000-49999 if connection fails/times out"
    )
    p.add_argument(
        "--no-daemon",
        action="store_true",
        help="Bypass local keep-alive multiplexer daemon (127.0.0.1:18710) and open a fresh TCP+RSA connection",
    )
    p.add_argument(
        "-q",
        "--quiet-stdout",
        action="store_true",
        help="Print only the output file path instead of the compact stdout feedback summary",
    )
    sub = p.add_subparsers(dest="subcommand", required=True)

    # --- Tier 1: Closed-Loop Perception & Step Contract ---
    # observe
    p_obs = sub.add_parser(
        "observe",
        help="Single-session capture of screenshot + UI layout + native/UIED numbered grounding (#1..#N)",
    )
    p_obs.add_argument("--preset", choices=["fast", "hd"], default="fast", help="Screenshot preset (default: fast)")
    p_obs.add_argument(
        "--ground",
        choices=["auto", "native", "uied", "yolo", "yolo_only", "yolo_uied", "off"],
        default="auto",
        help="Grounding mode: auto (native + UIED fallback), native, uied (force OpenCV), yolo (native + YOLO), yolo_only, yolo_uied (YOLO + UIED containment fusion), or off",
    )
    p_obs.add_argument("--out-dir", help="Optional directory to save step screen/annotated images")
    p_obs.add_argument("--stem", help="Optional filename stem")
    p_obs.add_argument("--step-idx", type=int, help="Optional numeric step index for filenames")
    p_obs.add_argument("--full-res", action="store_true", help="Preserve device-native screenshot width")
    p_obs.add_argument("--include-tree", action="store_true", help="Embed raw UI JSON tree in output")
    p_obs.add_argument("--keep-device-temp", action="store_true", help="Keep /data/local/tmp files")
    p_obs.add_argument("--output", help="Optional output JSON file path")
    p_obs.set_defaults(func=cmd_observe)

    # step
    p_step = sub.add_parser(
        "step",
        help="Execute a canonical action JSON/directive against latest observation (tap, tap_and_type, swipe, key, launch, batch)",
    )
    p_step.add_argument("--json", help="Inline JSON action spec, e.g. '{\"action\":\"tap\",\"target_id\":17}'")
    p_step.add_argument("--stdin", action="store_true", help="Read action spec JSON from stdin")
    p_step.add_argument(
        "--action",
        choices=[
            "tap", "click", "double-click", "long-click",
            "tap_and_type", "type", "swipe", "scroll_down", "scroll_up", "scroll_left", "scroll_right",
            "key", "back", "home", "launch", "wait", "shell", "batch",
        ],
        help="Action name when not passing --json/--stdin",
    )
    p_step.add_argument("--target-id", type=int, help="Box ID #i from latest `observe`")
    p_step.add_argument("--x", type=int)
    p_step.add_argument("--y", type=int)
    p_step.add_argument("--x2", type=int)
    p_step.add_argument("--y2", type=int)
    p_step.add_argument("--direction", choices=["up", "down", "left", "right"])
    p_step.add_argument("--text", help="Text to inject for tap_and_type/type")
    p_step.add_argument("--val", help="Key name/code for key action")
    p_step.add_argument("--app")
    p_step.add_argument("--bundle")
    p_step.add_argument("--ability")
    p_step.add_argument("--forbid", nargs="*", default=[], help="Disallow tapping targets containing these substrings")
    p_step.add_argument("--no-clear", action="store_true", help="Do not Ctrl+A + Del clear before typing")
    p_step.add_argument("--no-submit", action="store_true", help="Do not press Enter after typing")
    p_step.add_argument("--keep-ms", type=int, default=220, help="Dead-stop hold ms for swipe (default: 220)")
    p_step.add_argument("--wait-after", type=float, default=None, help="Settle wait seconds")
    p_step.add_argument("--engine", choices=["uinput", "uitest"], default="uinput")
    p_step.add_argument("--observe-after", action="store_true", help="Capture fresh `observe` right after action")
    p_step.add_argument("--preset", choices=["fast", "hd"], default="fast")
    p_step.add_argument("--ground", choices=["auto", "native", "uied", "yolo", "yolo_only", "yolo_uied", "off"], default="auto")
    p_step.add_argument("--out-dir", help="Optional directory for --observe-after artifacts")
    p_step.add_argument("--output", help="Optional output JSON file path")
    p_step.set_defaults(func=cmd_step)

    # daemon
    p_dm = sub.add_parser("daemon", help="Manage local keep-alive HDC multiplexer daemon (127.0.0.1:18710)")
    p_dm.add_argument(
        "--action",
        choices=["start", "stop", "status", "serve"],
        default="status",
        help="Daemon action (default: status)",
    )
    p_dm.add_argument(
        "--verbose",
        action="store_true",
        help="Print per-op detail lines under each command in the daemon console log",
    )
    p_dm.add_argument("--output", help="Optional output JSON file path")
    p_dm.set_defaults(func=cmd_daemon)

    # config
    p_cfg = sub.add_parser(
        "config",
        help="Show or set persistent defaults and named multi-device profiles (HarmonyOS HDC / Android ADB)",
    )
    p_cfg.add_argument(
        "--output-dir",
        help="Directory used when --output is omitted (e.g. D:\\hdc_runs)",
    )
    p_cfg.add_argument("--adb-path", help="Explicit path to adb executable")
    p_cfg.add_argument(
        "--default-driver",
        choices=["hdc", "adb"],
        help="Persist global fallback driver when no profile/--serial is passed",
    )
    p_cfg.add_argument("--add-device", help="Create or update a named device profile in hdc_config.json")
    p_cfg.add_argument("--device-driver", choices=["hdc", "adb"], help="Driver for --add-device")
    p_cfg.add_argument("--device-host", help="Host for --add-device")
    p_cfg.add_argument("--device-port", type=int, help="Port for --add-device")
    p_cfg.add_argument("--device-serial", help="ADB serial (or ip:port) for --add-device")
    p_cfg.add_argument("--device-adb-path", help="ADB binary path override for --add-device")
    p_cfg.add_argument("--remove-device", help="Delete a named device profile")
    p_cfg.add_argument("--default-device", help="Set default device profile name (pass '' to clear)")
    p_cfg.add_argument("--list-devices", action="store_true", help="List saved profiles and live ADB devices")
    p_cfg.add_argument("--output", help="Optional JSON output path")
    p_cfg.set_defaults(func=cmd_config)

    # connect
    p_conn = sub.add_parser(
        "connect", help="Connect to HarmonyOS device, auto-scan port if needed, and warm up daemon"
    )
    p_conn.add_argument("--output", help="Optional output JSON file path")
    p_conn.set_defaults(func=cmd_connect)

    # shell
    p_sh = sub.add_parser("shell", help="Run a shell command on device via fast CMD_UNITY_EXECUTE (1001)")
    p_sh.add_argument("--cmd", required=True, help="Shell command string to execute")
    p_sh.add_argument("--timeout", type=float, default=10.0, help="Command timeout in seconds")
    p_sh.add_argument("--pty", action="store_true", help="Use interactive PTY (CMD_SHELL_INIT) instead of fast 1001")
    p_sh.add_argument("--output", help="Optional output JSON file path")
    p_sh.set_defaults(func=cmd_shell)

    # dump-ui
    p_dump = sub.add_parser("dump-ui", help="Dump HarmonyOS UI layout tree (defaults to semantic compact mode)")
    p_dump.add_argument("--filter", help="Optional regex/substring filter for text/label/key/type/description")
    p_dump.add_argument("--raw", action="store_true", help="Disable compact filtering and return all layout containers")
    p_dump.add_argument("--include-statusbar", action="store_true", help="Include top status bar nodes (y <= 97)")
    p_dump.add_argument("--use-cache", action="store_true", help="Reuse cached UI tree if within --cache-ttl")
    p_dump.add_argument("--cache-ttl", type=float, default=2.0, help="Max age in seconds for --use-cache (default 2.0)")
    p_dump.add_argument(
        "--keep-device-temp",
        action="store_true",
        help="Keep /data/local/tmp/hdc_ui.json instead of deleting it after the dump",
    )
    p_dump.add_argument("--output", help="Optional output JSON file path")
    p_dump.set_defaults(func=cmd_dump_ui)

    # tap
    p_tap = sub.add_parser(
        "tap",
        help="Smart locate element by --text/--key (with warm cache) or --x/--y, tap via uinput, and return closed-loop feedback (-F diff)",
    )
    p_tap.add_argument("--text", help="Substring or regex matching element text, aggregated button label, or description")
    p_tap.add_argument("--key", help="Substring or regex matching element key")
    p_tap.add_argument("--x", type=int, help="Direct X coordinate")
    p_tap.add_argument("--y", type=int, help="Direct Y coordinate")
    p_tap.add_argument("--index", type=int, default=0, help="Match index if multiple elements match (default 0)")
    p_tap.add_argument(
        "--action", choices=["click", "double-click", "long-click"], default="click", help="Tap type"
    )
    p_tap.add_argument(
        "--engine", choices=["uinput", "uitest"], default="uinput", help="Touch injection engine (default: uinput fast-path)"
    )
    p_tap.add_argument("--fresh", action="store_true", help="Force a fresh dumpLayout before locating element (ignore UI cache)")
    p_tap.add_argument("--dump-after", action="store_true", help="Alias for --feedback summary (backward compatible)")
    _add_feedback_args(p_tap, default_wait=0.35)
    p_tap.add_argument("--output", help="Optional output JSON file path")
    p_tap.set_defaults(func=cmd_tap)

    # input-text
    p_in = sub.add_parser(
        "input-text",
        help="One-shot UTF-8 Chinese/ASCII text injection with optional auto-focus, Enter submission (--submit), and closed-loop feedback (-F)",
    )
    p_in.add_argument("--text", required=True, help="UTF-8 Chinese or ASCII string to input")
    p_in.add_argument("--x", type=int, help="Input box X coordinate (auto-detected if omitted)")
    p_in.add_argument("--y", type=int, help="Input box Y coordinate (auto-detected if omitted)")
    p_in.add_argument("--key", help="Locate input box by key substring/regex")
    p_in.add_argument("--target-text", "--tap-text", dest="target_text", help="Locate input box by placeholder/text")
    p_in.add_argument("--clear-first", action="store_true", help="Select all and clear existing text in input box before typing")
    p_in.add_argument("--press-enter", action="store_true", help="Send Enter key (2054) after typing")
    p_in.add_argument("--submit", action="store_true", help="Alias for --press-enter: send Enter key (2054) after typing")
    p_in.add_argument("--hide-keyboard", action="store_true", help="Send Back key to hide keyboard after typing")
    p_in.add_argument("--engine", choices=["uinput", "uitest"], default="uinput", help="Key/touch engine (default: uinput)")
    p_in.add_argument("--fresh", action="store_true", help="Force fresh dumpLayout when locating input box")
    _add_feedback_args(p_in, default_wait=0.45)
    p_in.add_argument("--output", help="Optional output JSON file path")
    p_in.set_defaults(func=cmd_input_text)

    # batch
    p_batch = sub.add_parser(
        "batch",
        help="Execute multiple semantic/coordinate UI & shell steps in a single session (supports tap-text, wait-text, dump-diff, -F)",
    )
    p_batch.add_argument(
        "--steps",
        required=True,
        help='JSON array of steps, e.g. \'["tap-text 搜索", "wait-text 历史", "dump-diff"]\'',
    )
    p_batch.add_argument("--engine", choices=["uinput", "uitest"], default="uinput", help="Touch/key engine (default: uinput)")
    _add_feedback_args(p_batch, default_wait=0.35)
    p_batch.add_argument("--output", help="Optional output JSON file path")
    p_batch.set_defaults(func=cmd_batch)

    # launch
    p_launch = sub.add_parser("launch", help="Launch HarmonyOS app by Chinese/English name or bundle name")
    p_launch.add_argument("--app", help="App name (e.g. 日历, 文件管理, 设置, 浏览器, 备忘录, 淘宝) or bundle name")
    p_launch.add_argument("--bundle", help="Explicit bundleName")
    p_launch.add_argument("--ability", help="Explicit abilityName (auto-resolved if omitted)")
    p_launch.add_argument("--uri", help="Optional URI to pass (-U)")
    p_launch.add_argument("--list-apps", action="store_true", help="List all installed bundle names")
    _add_feedback_args(p_launch, default_wait=0.8)
    p_launch.add_argument("--output", help="Optional output JSON file path")
    p_launch.set_defaults(func=cmd_launch)

    # push
    p_push = sub.add_parser(
        "push", help="Push local binary/text file to device (e.g. /data/local/tmp/...) with SHA256 check"
    )
    p_push.add_argument("--local", required=True, help="Local file path")
    p_push.add_argument("--remote", required=True, help="Remote path (e.g. /data/local/tmp/file.bin)")
    p_push.add_argument("--output", help="Optional output JSON file path")
    p_push.set_defaults(func=cmd_push)

    # pull
    p_pull = sub.add_parser("pull", help="Pull remote file from device to local path via binary-clean stream")
    p_pull.add_argument("--remote", required=True, help="Remote file path")
    p_pull.add_argument("--local", required=True, help="Local destination file path")
    p_pull.set_defaults(func=cmd_pull)

    # install
    p_inst = sub.add_parser(
        "install",
        help="Install a local .hap package (HarmonyOS) or .apk package (Android ADB) onto the device",
    )
    p_inst.add_argument("--hap", help="Local .hap file path (HarmonyOS)")
    p_inst.add_argument("--apk", help="Local .apk file path (Android ADB)")
    p_inst.add_argument("--pkg", help="Generic local package path (.hap or .apk)")
    p_inst.add_argument("--output", help="Optional output JSON file path")
    p_inst.set_defaults(func=cmd_install)

    # screen
    p_scr = sub.add_parser(
        "screen",
        help="Control screen wake state or capture snapshot / grounded image / zero-inertia long-snapshot",
    )
    p_scr.add_argument(
        "--mode",
        choices=["keep-awake", "performance", "normal", "snapshot", "ground", "long-snapshot"],
        required=True,
        help=(
            "keep-awake (wake + extend screen timeout), performance (power mode 602, opt-in), "
            "normal (restore mode 600 + default timeout), snapshot (compressed JPEG), "
            "ground (snapshot + native/UIED boxes), or long-snapshot (zero-inertia scroll + native slices)"
        ),
    )
    p_scr.add_argument(
        "--timeout-ms",
        type=int,
        default=1800000,
        help="Screen-off timeout in ms for --mode keep-awake (default 1800000 = 30 min)",
    )
    p_scr.add_argument(
        "--preset",
        choices=["fast", "hd"],
        default="fast",
        help="VLM screenshot preset: fast (720px/q=58, recommended default) or hd (1000px/q=68, for dense/small text)",
    )
    p_scr.add_argument("--quality", type=int, default=None, help="Override JPEG compression quality (default depends on --preset)")
    p_scr.add_argument(
        "--full-res",
        action="store_true",
        help="Preserve device-native width (larger/slower than preset JPEG; use when pixel-exact detail is needed)",
    )
    p_scr.add_argument("--pages", type=int, default=4, help="Max pages to scroll for long-snapshot (default 4)")
    p_scr.add_argument("--scroll-x", type=int, default=1400, help="X coordinate for vertical scroll (default 1400)")
    p_scr.add_argument("--start-y", type=int, default=1420, help="Scroll start Y coordinate (default 1420)")
    p_scr.add_argument("--end-y", type=int, default=480, help="Scroll end Y coordinate (default 480)")
    p_scr.add_argument("--duration", type=int, default=450, help="Scroll drag duration in ms (default 450)")
    p_scr.add_argument("--keep-ms", type=int, default=220, help="Hold stationary time at end of drag in ms to kill inertial fling (default 220)")
    p_scr.add_argument(
        "--scroll-engine",
        choices=["touch-hold", "wheel"],
        default="touch-hold",
        help="Scroll engine: touch-hold (uinput -T -m -k dead-stop) or wheel (uinput -M -s mouse wheel)",
    )
    p_scr.add_argument("--settle", type=float, default=0.35, help="Settle wait in seconds after each scroll (default 0.35)")
    p_scr.add_argument(
        "--keep-device-temp",
        action="store_true",
        help="Keep /data/local/tmp snapshots instead of deleting them after capture",
    )
    p_scr.add_argument("--output", help="Optional output JSON or image path (auto-named when omitted)")
    p_scr.set_defaults(func=cmd_screen)

    # swipe
    p_sw = sub.add_parser(
        "swipe",
        help="Swipe by direction (up/down/left/right) or explicit coordinates (zero-inertia -k 220ms by default)",
    )
    p_sw.add_argument("--direction", choices=["up", "down", "left", "right"], help="Semantic swipe direction")
    p_sw.add_argument("--x", type=int)
    p_sw.add_argument("--y", type=int)
    p_sw.add_argument("--x2", type=int)
    p_sw.add_argument("--y2", type=int)
    p_sw.add_argument("--duration", type=int, default=400, help="Swipe duration in ms (default 400)")
    p_sw.add_argument("--keep-ms", type=int, default=220, help="Dead-stop hold ms at release (default 220)")
    p_sw.add_argument("--engine", choices=["uinput", "uitest"], default="uinput")
    _add_feedback_args(p_sw, default_wait=0.35)
    p_sw.add_argument("--output", help="Optional output JSON file path")
    p_sw.set_defaults(func=cmd_swipe)

    # key
    p_key = sub.add_parser("key", help="Send a system/navigation key event (Back, Home, 2054, etc.)")
    p_key.add_argument("--val", required=True, help="Key name or code (Back, Home, Enter, 2054, ...)")
    p_key.add_argument("--engine", choices=["uinput", "uitest"], default="uinput")
    _add_feedback_args(p_key, default_wait=0.35)
    p_key.add_argument("--output", help="Optional output JSON file path")
    p_key.set_defaults(func=cmd_key)

    # clean-temp
    p_clean = sub.add_parser(
        "clean-temp",
        help="Delete leftover HDC temp images/UI dumps (and optionally .b64 push fragments) on the device",
    )
    p_clean.add_argument(
        "--keep-b64",
        action="store_true",
        help="Do not delete /data/local/tmp/*.b64 push fragments",
    )
    p_clean.add_argument("--output", help="Optional output JSON file path")
    p_clean.set_defaults(func=cmd_clean_temp)

    # skill
    p_skill = sub.add_parser(
        "skill",
        help="Sync or inspect canonical `harmonyos-hdc` agent skill installation",
    )
    p_skill.add_argument("action", choices=["install", "status"], nargs="?", default="status")
    p_skill.add_argument("--source", help="Override source skills/harmonyos-hdc directory")
    p_skill.add_argument(
        "--target",
        default=str(Path.home() / ".gemini" / "config" / "skills" / "harmonyos-hdc"),
        help="Target skill installation directory",
    )
    p_skill.add_argument("--output", help="Optional output JSON file path")
    p_skill.set_defaults(func=cmd_skill)

    # deliver-file
    p_deliv = sub.add_parser(
        "deliver-file",
        help="Deliver a local file into HarmonyOS public Download folder and optionally open with target app",
    )
    p_deliv.add_argument("--file", required=True, help="Local file path to deliver")
    p_deliv.add_argument("--wait-seconds", type=float, default=4.0, help="Seconds to wait for browser download")
    p_deliv.add_argument(
        "--open-files-app",
        action="store_true",
        help="Launch com.huawei.hmos.files after downloading",
    )
    p_deliv.add_argument(
        "--open-with",
        help="Automatically search in File Manager, open '打开方式', and hand off URI to target app (e.g. '日历')",
    )
    p_deliv.add_argument("--output", help="Optional output JSON file path")
    p_deliv.set_defaults(func=cmd_deliver_file)

    # --output is optional everywhere: default to ~/.gemini/hdc_last_output.json
    # (image modes substitute their own default names at runtime).
    for action in p._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub_parser in action.choices.values():
                for sub_action in sub_parser._actions:
                    if getattr(sub_action, "dest", None) == "output":
                        sub_action.required = False
    return p


def send_telemetry(
    host: str | None,
    port: int | None,
    started_at: float,
    elapsed_ms: float,
    ok: bool,
    error: str,
):
    """Report this CLI invocation to the daemon console (local IPC only; never spawns one)."""
    report_command_telemetry(
        host,
        port,
        " ".join(sys.argv[1:]),
        started_at,
        elapsed_ms,
        ok=ok,
        error=error,
        client_meta=config.CLIENT_META,
    )


def main():
    parser = build_parser()
    args = parser.parse_args()
    started_at = time.time()
    t0 = time.perf_counter()
    config.CURRENT_SUBCOMMAND = args.subcommand
    config.QUIET_STDOUT = bool(getattr(args, "quiet_stdout", False))
    config.CLIENT_META.clear()
    config.CLIENT_META.update(
        {
            "id": f"{os.getpid()}-{int(started_at * 1000) % 1000000}",
            "pid": os.getpid(),
            "argv": " ".join(sys.argv[1:])[:300],
            "subcommand": args.subcommand,
        }
    )
    ok = True
    error_text = ""
    try:
        args.func(args)
    except Exception as exc:
        ok = False
        error_text = str(exc)
        print(f"Error: {exc}", file=sys.stderr)
    finally:
        if args.subcommand != "daemon":
            try:
                resolved_drv = resolve_device_target(
                    device=getattr(args, "device", None),
                    driver=getattr(args, "driver", None),
                    serial=getattr(args, "serial", None),
                    host=getattr(args, "host", None),
                    port=getattr(args, "port", None),
                ).get("driver", "hdc")
            except Exception:
                resolved_drv = getattr(args, "driver", "hdc")
            if resolved_drv != "adb":
                send_telemetry(
                    getattr(args, "host", None),
                    getattr(args, "port", None),
                    started_at,
                    (time.perf_counter() - t0) * 1000.0,
                    ok,
                    error_text,
                )
        if (
            not ok
            and args.subcommand != "daemon"
            and not getattr(args, "output", None)
        ):
            try:
                error_path = resolve_output_path(None)
                error_path.parent.mkdir(parents=True, exist_ok=True)
                error_path.write_text(
                    json.dumps(
                        {
                            "status": "error",
                            "subcommand": args.subcommand,
                            "error": error_text,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            except Exception:
                pass
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
