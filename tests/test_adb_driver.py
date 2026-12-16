import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from hdc_claw import (
    AdbError,
    AdbSession,
    HdcController,
    adb_connect_wireless,
    android_xml_to_ohos_tree,
    annotate_grounding_bytes,
    build_grounding,
    build_input_text_shell_cmd,
    build_key_shell_cmd,
    build_launch_shell_cmd,
    build_scroll_shell_cmd,
    build_swipe_shell_cmd,
    build_tap_shell_cmd,
    compress_image_bytes,
    list_adb_devices,
    resolve_app_target,
    resolve_device_target,
)
from hdc_claw import cli, config, daemon, ui
from hdc_claw.adb_core import PNG_MAGIC
from hdc_claw.vision import extract_image_payload


def _make_rgba_png_bytes(width: int = 1080, height: int = 2400) -> bytes:
    im = Image.new("RGBA", (width, height), (240, 245, 250, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


SAMPLE_ANDROID_XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.android.systemui" bounds="[0,0][1080,80]" clickable="false" enabled="true">
    <node index="0" text="12:00" resource-id="com.android.systemui:id/clock" class="android.widget.TextView" package="com.android.systemui" bounds="[20,10][120,60]" clickable="false" enabled="true" />
  </node>
  <node index="1" text="" resource-id="" class="android.widget.FrameLayout" package="com.tencent.mm" bounds="[0,0][1080,2400]" clickable="false" enabled="true">
    <node index="0" text="Search" resource-id="com.tencent.mm:id/search_box" class="android.widget.EditText" package="com.tencent.mm" bounds="[40,140][900,240]" clickable="true" enabled="true" focused="false" />
    <node index="1" text="" resource-id="com.tencent.mm:id/row_btn" class="android.widget.LinearLayout" package="com.tencent.mm" bounds="[40,300][1040,440]" clickable="true" enabled="true">
      <node index="0" text="Chats" resource-id="" class="android.widget.TextView" package="com.tencent.mm" bounds="[80,330][300,410]" clickable="false" enabled="true" />
    </node>
    <node index="2" text="Send" resource-id="com.tencent.mm:id/btn_send" class="android.widget.Button" package="com.tencent.mm" content-desc="Send message" bounds="[780,2180][1020,2300]" clickable="true" enabled="true" />
  </node>
</hierarchy>
"""


def _recv_exact(conn: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise EOFError("unexpected EOF")
        buf += chunk
    return buf


def _recv_adb_packet(conn: socket.socket) -> str:
    hdr = _recv_exact(conn, 4)
    length = int(hdr.decode("ascii"), 16)
    return _recv_exact(conn, length).decode("utf-8", errors="replace")


def _send_adb_fail(conn: socket.socket, msg: str) -> None:
    payload = msg.encode("utf-8")
    conn.sendall(b"FAIL" + f"{len(payload):04x}".encode("ascii") + payload)


def _send_adb_ok_framed(conn: socket.socket, text: str) -> None:
    payload = text.encode("utf-8")
    conn.sendall(b"OKAY" + f"{len(payload):04x}".encode("ascii") + payload)


class _MockAdbServer:
    """In-process TCP mock implementing ADB server (5037) wire protocol."""

    def __init__(self, png_bytes: bytes, xml_str: str):
        self.png_bytes = png_bytes
        self.xml_str = xml_str
        self.devices_output = (
            "emulator-5554          device product:sdk_gphone64_x86_64 model:Pixel_8 device:emu64x transport_id:1\n"
        )
        self.connect_replies: dict[str, str] = {}
        self.fail_exec = False
        self.clipboard_mode = "cmd_ok"  # cmd_ok | termux | adbkeyboard | blocked
        self.commands: list[tuple[str, str]] = []  # (service_type, cmd)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.port = self._sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop = True
        try:
            self._sock.close()
        except OSError:
            pass

    def _serve(self) -> None:
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            transport_serial: str | None = None
            while True:
                try:
                    pkt = _recv_adb_packet(conn)
                except EOFError:
                    return
                if pkt == "host:devices-l":
                    _send_adb_ok_framed(conn, self.devices_output)
                    return
                if pkt.startswith("host:connect:"):
                    target = pkt[len("host:connect:") :]
                    msg = self.connect_replies.get(target, f"connected to {target}")
                    _send_adb_ok_framed(conn, msg)
                    return
                if pkt.startswith("host:transport:"):
                    req_serial = pkt[len("host:transport:") :]
                    found = [
                        ln.split()
                        for ln in self.devices_output.splitlines()
                        if ln.strip()
                    ]
                    if not any(parts[0] == req_serial for parts in found):
                        _send_adb_fail(conn, f"device '{req_serial}' not found")
                        return
                    transport_serial = req_serial
                    conn.sendall(b"OKAY")
                    continue
                if pkt == "host:transport-any":
                    lines = [ln for ln in self.devices_output.splitlines() if ln.strip()]
                    if len(lines) == 0:
                        _send_adb_fail(conn, "no devices/emulators found")
                        return
                    if len(lines) > 1:
                        _send_adb_fail(conn, "more than one device/emulator")
                        return
                    transport_serial = lines[0].split()[0]
                    conn.sendall(b"OKAY")
                    continue
                if pkt.startswith("exec:") or pkt.startswith("shell:"):
                    svc, cmd = pkt.split(":", 1)
                    if svc == "exec" and self.fail_exec:
                        _send_adb_fail(conn, "unknown service exec")
                        return
                    if transport_serial is None:
                        _send_adb_fail(conn, "no transport")
                        return
                    self.commands.append((svc, cmd))
                    conn.sendall(b"OKAY")
                    conn.sendall(self._eval_shell(svc, cmd))
                    return
                _send_adb_fail(conn, f"unsupported packet: {pkt}")
                return
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _eval_shell(self, svc: str, cmd: str) -> bytes:
        if "screencap -p" in cmd:
            if svc == "exec":
                return self.png_bytes
            return b"warning: fallback\n" + self.png_bytes
        if "uiautomator dump" in cmd:
            return f"UI hierchary dumped to: /data/local/tmp/hdc_ui.xml\n{self.xml_str}".encode("utf-8")
        if cmd.startswith("getprop ro.build.version.sdk"):
            return b"34\n"
        if cmd.startswith("getprop ro.product.model"):
            return b"Pixel 8\nAndroid 14\nPhysical size: 1080x2400\n"
        if cmd.startswith("wm size"):
            return getattr(self, "wm_size_reply", b"Physical size: 1080x2400\n")
        if cmd.startswith("pm list packages"):
            return b"package:com.android.settings\npackage:com.tencent.mm\n"
        if "resolve-activity" in cmd:
            if "com.android.settings" in cmd:
                return b"priority=0 preferredOrder=0\ncom.android.settings/.Settings\n"
            return b"No activity found\n"
        if "su -c" in cmd and "cmd clipboard set-text" in cmd:
            if self.clipboard_mode == "su_ok":
                return b"__SURC:0\n"
            return b"No shell command implementation.\n__SURC:0\n"
        if "cmd clipboard set-text" in cmd:
            if self.clipboard_mode == "cmd_ok":
                return b"__RC:0\n"
            if self.clipboard_mode == "no_shell_cmd_rc0":
                return b"No shell command implementation.\n__RC:0\n"
            if self.clipboard_mode == "su_ok":
                return b"Permission denial: writing clipboard\n__RC:1\n"
            return b"cmd: Failure calling service clipboard: Bad command\n__RC:1\n"
        if "termux-clipboard-set" in cmd:
            if self.clipboard_mode == "termux":
                return b"__TERMUX_OK__\n"
            return b""
        if cmd == "ime list -s":
            if self.clipboard_mode == "adbkeyboard":
                return b"com.google.android.inputmethod.latin\ncom.android.adbkeyboard/.AdbIME\n"
            return b"com.google.android.inputmethod.latin\n"
        return b"ok\n"


class TestAdbDriver(unittest.TestCase):
    def setUp(self) -> None:
        self._env_backup = os.environ.copy()
        for k in ("HDC_DEVICE", "HDC_DRIVER", "ANDROID_SERIAL", "HDC_HOST", "HDC_PORT", "ADB_PATH"):
            os.environ.pop(k, None)
        self.png_bytes = _make_rgba_png_bytes(1080, 2400)
        self.srv = _MockAdbServer(self.png_bytes, SAMPLE_ANDROID_XML)

    def tearDown(self) -> None:
        self.srv.close()
        os.environ.clear()
        os.environ.update(self._env_backup)

    def test_wire_protocol_list_connect_and_exec_fallback(self):
        devs = list_adb_devices(adb_host="127.0.0.1", adb_port=self.srv.port)
        self.assertEqual(len(devs), 1)
        self.assertEqual(devs[0]["serial"], "emulator-5554")
        self.assertEqual(devs[0]["state"], "device")
        self.assertEqual(devs[0]["model"], "Pixel_8")

        self.srv.connect_replies["192.168.1.99:5555"] = "unable to connect to 192.168.1.99:5555: Connection refused"
        with self.assertRaises(AdbError):
            adb_connect_wireless("192.168.1.99:5555", adb_host="127.0.0.1", adb_port=self.srv.port)
        res = adb_connect_wireless("192.168.1.50:5555", adb_host="127.0.0.1", adb_port=self.srv.port)
        self.assertIn("connected to 192.168.1.50:5555", res)

        # Single device auto-select + use_pty accepted
        sess = AdbSession(serial=None, adb_host="127.0.0.1", adb_port=self.srv.port)
        self.assertEqual(sess.connect(), "emulator-5554")
        self.assertEqual(sess.run_shell("wm size", use_pty=True).strip(), "Physical size: 1080x2400")

        # exec: FAIL falls back cleanly to shell:
        self.srv.fail_exec = True
        cap = sess.capture_screenshot_bytes()
        self.assertTrue(cap.startswith(PNG_MAGIC))
        self.assertTrue(any(svc == "shell" and "screencap -p" in cmd for svc, cmd in self.srv.commands))

        # Offline & multi-device errors
        self.srv.devices_output = "dev1 unauthorized\n"
        with self.assertRaises(AdbError) as ctx_unauth:
            AdbSession(serial="dev1", adb_host="127.0.0.1", adb_port=self.srv.port).connect()
        self.assertIn("unauthorized", str(ctx_unauth.exception))

        self.srv.devices_output = "dev1 device\ndev2 device\n"
        with self.assertRaises(AdbError) as ctx_multi:
            AdbSession(serial=None, adb_host="127.0.0.1", adb_port=self.srv.port).connect()
        self.assertIn("Multiple ADB devices", str(ctx_multi.exception))

    def test_android_xml_to_ohos_tree_grounding_and_rgba_png_compression(self):
        tree = android_xml_to_ohos_tree(SAMPLE_ANDROID_XML)
        self.assertIsNotNone(tree)
        # Largest-area child wins root bounds so SystemUI status bar does not shadow app window
        self.assertEqual(tree["attributes"]["bounds"], "[0,0][1080,2400]")

        scene, els = ui.analyze_and_flatten_ui(tree, compact=True)
        labels = [e.get("label") or e.get("text") for e in els]
        self.assertIn("Search", labels)
        self.assertIn("Chats", labels)
        self.assertIn("Send", labels)

        # Verify RGBA PNG with leading noise compresses cleanly to JPEG without RGBA OSError
        noisy_png = b"DEBUG_NOISE\n" + self.png_bytes
        extracted = extract_image_payload(noisy_png)
        self.assertTrue(extracted.startswith(PNG_MAGIC))
        comp, w, h, _raw_len = compress_image_bytes(noisy_png, quality=65, max_width=720, fmt="JPEG")
        self.assertEqual(w, 720)
        self.assertEqual(h, 1600)
        self.assertTrue(comp.startswith(b"\xff\xd8"))

        # Grounding extracts non-systemui bundleName and native clickable boxes
        g = build_grounding(tree=tree, image_source=comp, logical_w=1080, logical_h=2400, ground_mode="native")
        self.assertEqual(g["app"]["bundle"], "com.tencent.mm")
        self.assertGreaterEqual(g["box_count"], 3)
        ann = annotate_grounding_bytes(comp, g["targets"], 1080, 2400)
        self.assertTrue(ann.startswith(b"\xff\xd8"))

    def test_platform_builders_hdc_vs_adb(self):
        # HDC default preservation (uses "Enter" key lookup rather than raw integer 2054)
        self.assertEqual(build_tap_shell_cmd(100, 200, "click", "uinput", platform="hdc"), "uinput -T -c 100 200 10")
        self.assertIn("uinput -K -d 2054 -u 2054", build_input_text_shell_cmd(10, 20, "hi", submit=True, engine="uinput", platform="hdc"))
        self.assertIn("keyEvent Enter", build_input_text_shell_cmd(10, 20, "hi", submit=True, engine="uitest", platform="hdc"))
        self.assertEqual(build_launch_shell_cmd("com.b", "MainAbility", platform="hdc"), "aa start -b com.b -a MainAbility")

        # ADB builders
        self.assertEqual(build_tap_shell_cmd(100, 200, "click", platform="adb"), "input tap 100 200")
        self.assertEqual(build_tap_shell_cmd(100, 200, "double-click", platform="adb"), "input tap 100 200 && sleep 0.08 && input tap 100 200")
        self.assertEqual(build_tap_shell_cmd(100, 200, "long-click", platform="adb"), "input swipe 100 200 100 200 800")
        self.assertEqual(build_swipe_shell_cmd(1, 2, 3, 4, 350, keep_ms=220, platform="adb"), "input swipe 1 2 3 4 570")
        self.assertEqual(build_scroll_shell_cmd(500, 1600, 600, 450, platform="adb"), "input swipe 500 1600 500 600 670")
        self.assertEqual(build_key_shell_cmd("Back", platform="adb"), "input keyevent 4")
        self.assertEqual(build_key_shell_cmd("Home", platform="adb"), "input keyevent 3")
        self.assertEqual(build_key_shell_cmd("Enter", platform="adb"), "input keyevent 66")
        adb_in = build_input_text_shell_cmd(50, 60, "hello & world", clear_first=True, submit=True, platform="adb")
        self.assertIn("input tap 50 60", adb_in)
        self.assertIn("input keyevent 123 67", adb_in)
        self.assertIn("'hello%s&%sworld'", adb_in)
        self.assertTrue(adb_in.endswith("input keyevent 66"))

        self.assertEqual(
            build_launch_shell_cmd("com.android.settings", ".Settings", platform="adb"),
            "am start -n com.android.settings/.Settings",
        )
        self.assertEqual(
            build_launch_shell_cmd("com.sankuai.meituan", "", platform="adb"),
            "monkey -p com.sankuai.meituan -c android.intent.category.LAUNCHER 1",
        )
        self.assertIn(
            "android.intent.action.VIEW",
            build_launch_shell_cmd("com.example", "", uri="https://example.com", platform="adb"),
        )

    def test_zero_apk_input_text_fallbacks_and_errors(self):
        sess = AdbSession(serial="emulator-5554", adb_host="127.0.0.1", adb_port=self.srv.port)

        # Native ASCII multiline
        meta = sess.input_text(100, 200, "line one\nline two", submit=True)
        self.assertEqual(meta["method"], "native_ascii")
        joined_cmds = "\n".join(cmd for _, cmd in self.srv.commands)
        self.assertIn("line%sone", joined_cmds)
        self.assertIn("input keyevent 66", joined_cmds)

        # Tier 1: cmd clipboard success
        self.srv.clipboard_mode = "cmd_ok"
        meta = sess.input_text(None, None, "你好世界")
        self.assertEqual(meta["method"], "clipboard_cmd_paste")
        self.assertEqual(self.srv.commands[-1][1], "input keyevent 279")

        # Tier 2: Termux clipboard helper
        self.srv.clipboard_mode = "termux"
        meta = sess.input_text(None, None, "你好世界")
        self.assertEqual(meta["method"], "termux_clipboard_paste")

        # Tier 3: Existing ADBKeyboard IME
        self.srv.clipboard_mode = "adbkeyboard"
        meta = sess.input_text(None, None, "你好世界")
        self.assertEqual(meta["method"], "existing_adb_keyboard")

        # Android 10 `No shell command implementation.` with exit code 0 must NOT silently succeed
        self.srv.clipboard_mode = "no_shell_cmd_rc0"
        with self.assertRaises(AdbError):
            sess.input_text(None, None, "你好世界")

        # Permission-denied shell clipboard falls back to `su -c` when available
        self.srv.clipboard_mode = "su_ok"
        meta = sess.input_text(None, None, "你好世界")
        self.assertEqual(meta["method"], "su_clipboard_paste")

        # wm size Override takes precedence over Physical size
        self.srv.wm_size_reply = b"Physical size: 900x1800\nOverride size: 720x1440\n"
        self.assertEqual(sess.get_wm_size(force_refresh=True), (720, 1440))

        # Blocked stock non-root Android raises informative AdbError
        self.srv.clipboard_mode = "blocked"
        with self.assertRaises(AdbError) as ctx:
            sess.input_text(None, None, "你好世界")
        self.assertIn("Zero-APK Unicode/Chinese text input is blocked", str(ctx.exception))

    def test_multi_device_config_profiles_and_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "hdc_config.json"
            with mock.patch.object(config, "CONFIG_PATH", cfg_path), mock.patch.object(
                cli, "CONFIG_PATH", cfg_path
            ):
                # Default untouched: must preserve driver="hdc"
                base = resolve_device_target()
                self.assertEqual(base["driver"], "hdc")

                # Add Android and HarmonyOS named profiles + set default
                out_json = Path(td) / "out.json"
                p = cli.build_parser()
                args_add_adb = p.parse_args([
                    "config",
                    "--add-device", "pixel8",
                    "--device-driver", "adb",
                    "--device-serial", "emulator-5554",
                    "--device-host", "127.0.0.1",
                    "--device-port", str(self.srv.port),
                    "--default-device", "pixel8",
                    "--output", str(out_json),
                ])
                cli.cmd_config(args_add_adb)
                t_def = resolve_device_target()
                self.assertEqual(t_def["device"], "pixel8")
                self.assertEqual(t_def["driver"], "adb")
                self.assertEqual(t_def["serial"], "emulator-5554")

                # Explicit CLI --host overrides default profile and switches to hdc unless --driver adb
                t_hdc = resolve_device_target(host="192.168.1.243", port=33743)
                self.assertEqual(t_hdc["driver"], "hdc")
                self.assertEqual(t_hdc["host"], "192.168.1.243")

                # Env var overrides default profile
                os.environ["ANDROID_SERIAL"] = "env-serial-9"
                t_env = resolve_device_target()
                self.assertEqual(t_env["driver"], "adb")
                self.assertEqual(t_env["serial"], "env-serial-9")
                os.environ.pop("ANDROID_SERIAL", None)

                # List devices includes saved profiles & live ADB mock devices
                args_list = p.parse_args([
                    "--host", "127.0.0.1",
                    "--port", str(self.srv.port),
                    "config", "--list-devices",
                    "--output", str(out_json),
                ])
                cli.cmd_config(args_list)
                listed = json.loads(out_json.read_text(encoding="utf-8"))
                self.assertIn("pixel8", listed["devices"])
                self.assertEqual(listed["adb_devices"][0]["serial"], "emulator-5554")

                # Remove profile clears default_device
                cli.cmd_config(p.parse_args(["config", "--remove-device", "pixel8", "--output", str(out_json)]))
                self.assertEqual(resolve_device_target()["driver"], "hdc")

    def test_controller_and_cli_adb_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            cache_path = out_dir / "ui_cache.json"
            obs_state = out_dir / "observe_state.json"
            with mock.patch.object(ui, "UI_CACHE_PATH", cache_path), mock.patch(
                "hdc_claw.controller.hdc_output_dir", return_value=out_dir
            ), mock.patch.object(config, "CONFIG_PATH", out_dir / "cfg.json"):
                with HdcController(
                    host="127.0.0.1",
                    port=self.srv.port,
                    driver="adb",
                    serial="emulator-5554",
                    emit_telemetry=False,
                ) as ctrl:
                    obs = ctrl.observe(preset="fast", ground="native", out_dir=out_dir, step_idx=1)
                    self.assertEqual(obs["platform"], "adb")
                    self.assertEqual(obs["serial"], "emulator-5554")
                    self.assertEqual(obs["app"]["bundle"], "com.tencent.mm")
                    self.assertTrue(Path(obs["annotated_path"]).exists())

                    res_tap = ctrl.step({"action": "tap", "target_id": 1}, observe_after=True, ground="native", out_dir=out_dir)
                    self.assertIn("input tap", "\n".join(cmd for _, cmd in self.srv.commands))
                    self.assertIn("observation", res_tap)

                    res_type = ctrl.step(
                        {"action": "tap_and_type", "x": 300, "y": 400, "text": "中文测试", "submit": True},
                        observe_after=True,
                        ground="native",
                        out_dir=out_dir,
                    )
                    self.assertEqual(res_type.get("input_method"), "clipboard_cmd_paste")

                    res_launch = ctrl.step({"action": "launch", "app": "设置"}, observe_after=False)
                    self.assertEqual(res_launch["summary"], "launch com.android.settings/.Settings")
                    self.assertIn("am start -n com.android.settings/.Settings", "\n".join(cmd for _, cmd in self.srv.commands))

                # Verify CLI commands route cleanly to ADB without hitting HDC daemon
                parser = cli.build_parser()
                p_out = out_dir / "cli_out.json"
                for argv in (
                    ["--driver", "adb", "--host", "127.0.0.1", "--port", str(self.srv.port), "--serial", "emulator-5554", "connect", "--output", str(p_out)],
                    ["--driver", "adb", "--host", "127.0.0.1", "--port", str(self.srv.port), "--serial", "emulator-5554", "screen", "--mode", "snapshot", "--output", str(out_dir / "snap.jpg")],
                    ["--driver", "adb", "--host", "127.0.0.1", "--port", str(self.srv.port), "--serial", "emulator-5554", "key", "--val", "Back", "--output", str(p_out)],
                    ["--driver", "adb", "--host", "127.0.0.1", "--port", str(self.srv.port), "--serial", "emulator-5554", "launch", "--list-apps", "--output", str(p_out)],
                    ["--driver", "adb", "--host", "127.0.0.1", "--port", str(self.srv.port), "--serial", "emulator-5554", "screen", "--mode", "keep-awake", "--output", str(p_out)],
                    ["--driver", "adb", "--host", "127.0.0.1", "--port", str(self.srv.port), "--serial", "emulator-5554", "batch", "--steps", '["click 100 200", "text 100 200 hi", "submit"]', "--output", str(p_out)],
                ):
                    args = parser.parse_args(argv)
                    args.func(args)
                self.assertTrue((out_dir / "snap.jpg").exists())
                self.assertTrue((out_dir / "snap.jpg").read_bytes().startswith(b"\xff\xd8"))

                batch_res = json.loads(p_out.read_text(encoding="utf-8"))
                self.assertEqual(batch_res["step_count"], 3)
                cmds_str = "\n".join(cmd for _, cmd in self.srv.commands)
                self.assertIn("input keyevent 4", cmds_str)
                self.assertIn("svc power stayon usb", cmds_str)
                self.assertIn("input keyevent 66", cmds_str)

    def test_capture_screenshot_waits_even_without_action_cmd(self):
        events: list[tuple[str, object]] = []
        sess = AdbSession(serial="emulator-5554", adb_host="127.0.0.1", adb_port=self.srv.port)
        orig_run_bytes = sess.run_shell_bytes

        def _fake_sleep(sec: float) -> None:
            events.append(("sleep", sec))

        def _wrapped_run_bytes(cmd: str, timeout: float = 15.0) -> bytes:
            events.append(("shell_bytes", cmd))
            return orig_run_bytes(cmd, timeout=timeout)

        with mock.patch("hdc_claw.adb_core.time.sleep", side_effect=_fake_sleep), mock.patch.object(
            sess, "run_shell_bytes", side_effect=_wrapped_run_bytes
        ):
            raw = sess.capture_screenshot_bytes(action_cmd=None, wait_after=0.25)

        self.assertTrue(raw.startswith(PNG_MAGIC))
        self.assertEqual(events[:2], [("sleep", 0.25), ("shell_bytes", "screencap -p")])


if __name__ == "__main__":
    unittest.main()
