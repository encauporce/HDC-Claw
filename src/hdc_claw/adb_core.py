"""Pure-Python ADB wire protocol driver and Android UI/input helpers."""

from __future__ import annotations

import base64
import os
import re
import shlex
import shutil
import socket
import subprocess
import time
import xml.etree.ElementTree as ET
from typing import Any

from .config import DEVICE_TMP_FILES, load_hdc_config

DEFAULT_ADB_HOST = "127.0.0.1"
DEFAULT_ADB_PORT = 5037

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

ADB_KEYCODE_MAP: dict[str, int] = {
    "Home": 3,
    "home": 3,
    "Back": 4,
    "back": 4,
    "Call": 5,
    "call": 5,
    "EndCall": 6,
    "endcall": 6,
    "Up": 19,
    "up": 19,
    "Down": 20,
    "down": 20,
    "Left": 21,
    "left": 21,
    "Right": 22,
    "right": 22,
    "Center": 23,
    "center": 23,
    "DpadCenter": 23,
    "VolumeUp": 24,
    "volumeup": 24,
    "VolumeDown": 25,
    "volumedown": 25,
    "Power": 26,
    "power": 26,
    "Camera": 27,
    "camera": 27,
    "Clear": 28,
    "clear": 28,
    "Tab": 61,
    "tab": 61,
    "Space": 62,
    "space": 62,
    "Enter": 66,
    "enter": 66,
    "Return": 66,
    "return": 66,
    "Backspace": 67,
    "backspace": 67,
    "Delete": 67,
    "delete": 67,
    "Del": 67,
    "del": 67,
    "Menu": 82,
    "menu": 82,
    "Notification": 83,
    "notification": 83,
    "Search": 84,
    "search": 84,
    "MediaPlayPause": 85,
    "mediaplaypause": 85,
    "MediaNext": 87,
    "medianext": 87,
    "MediaPrevious": 88,
    "mediaprevious": 88,
    "PageUp": 92,
    "pageup": 92,
    "PageDown": 93,
    "pagedown": 93,
    "Escape": 111,
    "escape": 111,
    "Esc": 111,
    "esc": 111,
    "ForwardDelete": 112,
    "MoveHome": 122,
    "movehome": 122,
    "MoveEnd": 123,
    "moveend": 123,
    "VolumeMute": 164,
    "volumemute": 164,
    "AppSwitch": 187,
    "appswitch": 187,
    "RecentApps": 187,
    "recentapps": 187,
    "Recents": 187,
    "recents": 187,
    "Sleep": 223,
    "sleep": 223,
    "WakeUp": 224,
    "wakeup": 224,
    "Cut": 277,
    "cut": 277,
    "Copy": 278,
    "copy": 278,
    "Paste": 279,
    "paste": 279,
}

_ADB_KEYCODE_LOWER: dict[str, int] = {k.lower(): v for k, v in ADB_KEYCODE_MAP.items()}

KNOWN_APPS_ANDROID: dict[str, tuple[str, str]] = {
    "微信": ("com.tencent.mm", ".ui.LauncherUI"),
    "wechat": ("com.tencent.mm", ".ui.LauncherUI"),
    "支付宝": ("com.eg.android.AlipayGphone", ".AlipayLogin"),
    "alipay": ("com.eg.android.AlipayGphone", ".AlipayLogin"),
    "淘宝": ("com.taobao.taobao", "com.taobao.tao.TBMainActivity"),
    "taobao": ("com.taobao.taobao", "com.taobao.tao.TBMainActivity"),
    "京东": ("com.jingdong.app.mall", ".main.MainActivity"),
    "jd": ("com.jingdong.app.mall", ".main.MainActivity"),
    "美团": ("com.sankuai.meituan", ""),
    "meituan": ("com.sankuai.meituan", ""),
    "抖音": ("com.ss.android.ugc.aweme", ".main.MainActivity"),
    "douyin": ("com.ss.android.ugc.aweme", ".main.MainActivity"),
    "小红书": ("com.xingin.xhs", ""),
    "xiaohongshu": ("com.xingin.xhs", ""),
    "xhs": ("com.xingin.xhs", ""),
    "bilibili": ("tv.danmaku.bili", ".MainActivityV2"),
    "b站": ("tv.danmaku.bili", ".MainActivityV2"),
    "高德地图": ("com.autonavi.minimap", ""),
    "amap": ("com.autonavi.minimap", ""),
    "百度地图": ("com.baidu.BaiduMap", ""),
    "baidumap": ("com.baidu.BaiduMap", ""),
    "设置": ("com.android.settings", ".Settings"),
    "settings": ("com.android.settings", ".Settings"),
    "相机": ("com.android.camera", ""),
    "camera": ("com.android.camera", ""),
    "浏览器": ("com.android.chrome", "com.google.android.apps.chrome.Main"),
    "chrome": ("com.android.chrome", "com.google.android.apps.chrome.Main"),
    "日历": ("com.android.calendar", ""),
    "calendar": ("com.android.calendar", ""),
    "相册": ("com.google.android.apps.photos", ""),
    "gallery": ("com.google.android.apps.photos", ""),
    "photos": ("com.google.android.apps.photos", ""),
    "网易云音乐": ("com.netease.cloudmusic", ""),
    "qq音乐": ("com.tencent.qqmusic", ""),
    "qq": ("com.tencent.mobileqq", ""),
    "飞书": ("com.ss.android.lark", ""),
    "feishu": ("com.ss.android.lark", ""),
    "lark": ("com.ss.android.lark", ""),
    "钉钉": ("com.alibaba.android.rimet", ""),
    "dingtalk": ("com.alibaba.android.rimet", ""),
    "wps": ("cn.wps.moffice_eng", ""),
    "知乎": ("com.zhihu.android", ""),
    "zhihu": ("com.zhihu.android", ""),
    "携程": ("ctrip.android.view", ""),
    "ctrip": ("ctrip.android.view", ""),
    "饿了么": ("me.ele", ""),
    "eleme": ("me.ele", ""),
    "拼多多": ("com.xunmeng.pinduoduo", ""),
    "pinduoduo": ("com.xunmeng.pinduoduo", ""),
    "pdd": ("com.xunmeng.pinduoduo", ""),
    "滴滴出行": ("com.sdu.didi.psnger", ""),
    "didi": ("com.sdu.didi.psnger", ""),
    "天气": ("com.android.weather", ""),
    "weather": ("com.android.weather", ""),
}

_ANDROID_CLASS_TO_OHOS: dict[str, str] = {
    "Button": "Button",
    "ImageButton": "Button",
    "MaterialButton": "Button",
    "AppCompatButton": "Button",
    "FloatingActionButton": "Button",
    "ExtendedFloatingActionButton": "Button",
    "EditText": "TextInput",
    "AppCompatEditText": "TextInput",
    "AutoCompleteTextView": "TextInput",
    "MultiAutoCompleteTextView": "TextInput",
    "TextInputEditText": "TextInput",
    "TextView": "Text",
    "AppCompatTextView": "Text",
    "ImageView": "Image",
    "AppCompatImageView": "Image",
    "CheckBox": "Checkbox",
    "AppCompatCheckBox": "Checkbox",
    "CheckedTextView": "Checkbox",
    "Switch": "Toggle",
    "SwitchCompat": "Toggle",
    "SwitchMaterial": "Toggle",
    "ToggleButton": "Toggle",
    "RadioButton": "Radio",
    "AppCompatRadioButton": "Radio",
    "RecyclerView": "List",
    "ListView": "List",
    "ExpandableListView": "List",
    "ScrollView": "Scroll",
    "NestedScrollView": "Scroll",
    "HorizontalScrollView": "Scroll",
    "GridView": "Grid",
    "GridLayout": "Grid",
    "ViewPager": "Swiper",
    "ViewPager2": "Swiper",
    "TabLayout": "Tabs",
    "TabWidget": "Tabs",
    "LinearLayout": "Column",
    "FrameLayout": "Stack",
    "RelativeLayout": "RelativeContainer",
    "ConstraintLayout": "RelativeContainer",
    "CoordinatorLayout": "Stack",
    "ViewGroup": "Column",
    "View": "Column",
    "WebView": "Web",
}


class AdbError(RuntimeError):
    """Base error raised by the ADB driver."""


class AdbServiceError(AdbError):
    """Error returned by adbd when opening a specific device service."""


def _find_adb_exe(adb_path: str | None = None) -> str:
    """Locate the adb executable across explicit config, env vars, PATH, and standard SDK paths."""
    candidates: list[str] = []
    if adb_path:
        candidates.append(adb_path)
    env_adb = os.environ.get("ADB_PATH")
    if env_adb:
        candidates.append(env_adb)
    cfg_adb = load_hdc_config().get("adb_path")
    if isinstance(cfg_adb, str) and cfg_adb.strip():
        candidates.append(cfg_adb.strip())

    which_adb = shutil.which("adb")
    if which_adb:
        candidates.append(which_adb)

    exe_name = "adb.exe" if os.name == "nt" else "adb"
    home = os.path.expanduser("~")
    candidates.append(os.path.join(home, "platform-tools", exe_name))

    for env_var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        sdk_root = os.environ.get(env_var)
        if sdk_root:
            candidates.append(os.path.join(sdk_root, "platform-tools", exe_name))

    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidates.append(os.path.join(local_app, "Android", "Sdk", "platform-tools", exe_name))
        candidates.extend([
            r"C:\platform-tools\adb.exe",
            r"C:\Android\platform-tools\adb.exe",
        ])
    else:
        candidates.extend([
            "/usr/bin/adb",
            "/usr/local/bin/adb",
            "/opt/homebrew/bin/adb",
            os.path.join(home, "Android", "Sdk", "platform-tools", "adb"),
            os.path.join(home, "Library", "Android", "sdk", "platform-tools", "adb"),
        ])

    seen: set[str] = set()
    for cand in candidates:
        norm = os.path.abspath(os.path.expanduser(cand))
        if norm in seen:
            continue
        seen.add(norm)
        if os.path.isfile(norm):
            return norm

    raise FileNotFoundError(
        "adb executable not found. Install Android platform-tools and add adb to PATH, "
        "set ADB_PATH, or configure 'hdc-claw config --adb-path <path>'."
    )


def _is_local_adb_host(adb_host: str) -> bool:
    return adb_host in ("127.0.0.1", "localhost", "::1", "")


def _ensure_adb_server(
    adb_host: str = DEFAULT_ADB_HOST,
    adb_port: int = DEFAULT_ADB_PORT,
    adb_path: str | None = None,
) -> None:
    """Start local adb server daemon if adb_host refers to localhost."""
    if not _is_local_adb_host(adb_host):
        raise AdbError(
            f"Cannot connect to remote ADB server {adb_host}:{adb_port} "
            "(remote adb daemon is not started automatically)."
        )
    exe = _find_adb_exe(adb_path)
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 15.0,
    }
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.run([exe, "-P", str(adb_port), "start-server"], **kwargs)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise AdbError(f"Failed to start adb server ({exe}): {detail}")


def _send_adb_packet(sock: socket.socket, payload: str | bytes) -> None:
    raw = payload.encode("utf-8") if isinstance(payload, str) else payload
    header = f"{len(raw):04x}".encode("ascii")
    sock.sendall(header + raw)


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    if n <= 0:
        return b""
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError(f"ADB server closed connection (expected {remaining} more bytes)")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_hex_framed(sock: socket.socket) -> bytes:
    len_bytes = _recv_exact(sock, 4)
    try:
        length = int(len_bytes.decode("ascii"), 16)
    except ValueError as exc:
        raise AdbError(f"Invalid ADB length header: {len_bytes!r}") from exc
    return _recv_exact(sock, length)


def _read_adb_status(sock: socket.socket) -> tuple[bool, str]:
    status = _recv_exact(sock, 4)
    if status == b"OKAY":
        return True, ""
    if status == b"FAIL":
        try:
            msg = _read_hex_framed(sock).decode("utf-8", errors="replace")
        except Exception:
            msg = "Unknown ADB server FAIL"
        return False, msg
    raise AdbError(f"Unexpected ADB status bytes: {status!r}")


def _read_all_bytes(sock: socket.socket) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _connect_adb_socket(
    adb_host: str = DEFAULT_ADB_HOST,
    adb_port: int = DEFAULT_ADB_PORT,
    timeout: float = 10.0,
    adb_path: str | None = None,
) -> socket.socket:
    host = adb_host or DEFAULT_ADB_HOST
    port = int(adb_port or DEFAULT_ADB_PORT)
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.settimeout(timeout)
        return sock
    except OSError:
        if not _is_local_adb_host(host):
            raise
        _ensure_adb_server(adb_host=host, adb_port=port, adb_path=adb_path)
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.settimeout(timeout)
        return sock


def _adb_host_query(
    service: str,
    adb_host: str = DEFAULT_ADB_HOST,
    adb_port: int = DEFAULT_ADB_PORT,
    timeout: float = 10.0,
    adb_path: str | None = None,
) -> str:
    sock = _connect_adb_socket(adb_host=adb_host, adb_port=adb_port, timeout=timeout, adb_path=adb_path)
    try:
        _send_adb_packet(sock, service)
        ok, msg = _read_adb_status(sock)
        if not ok:
            raise AdbError(f"ADB {service} failed: {msg}")
        return _read_hex_framed(sock).decode("utf-8", errors="replace")
    finally:
        sock.close()


def _open_adb_service(
    service: str,
    serial: str | None = None,
    adb_host: str = DEFAULT_ADB_HOST,
    adb_port: int = DEFAULT_ADB_PORT,
    timeout: float = 15.0,
    adb_path: str | None = None,
) -> socket.socket:
    sock = _connect_adb_socket(adb_host=adb_host, adb_port=adb_port, timeout=timeout, adb_path=adb_path)
    try:
        transport_cmd = f"host:transport:{serial}" if serial else "host:transport-any"
        _send_adb_packet(sock, transport_cmd)
        ok, msg = _read_adb_status(sock)
        if not ok:
            raise AdbError(f"ADB transport error ({serial or 'any'}): {msg}")
        _send_adb_packet(sock, service)
        ok, msg = _read_adb_status(sock)
        if not ok:
            raise AdbServiceError(f"ADB service '{service}' failed: {msg}")
        return sock
    except Exception:
        sock.close()
        raise


def list_adb_devices(
    adb_host: str = DEFAULT_ADB_HOST,
    adb_port: int = DEFAULT_ADB_PORT,
    timeout: float = 10.0,
    adb_path: str | None = None,
) -> list[dict[str, str]]:
    """Query `host:devices-l` from the local ADB server."""
    raw = _adb_host_query(
        "host:devices-l",
        adb_host=adb_host,
        adb_port=adb_port,
        timeout=timeout,
        adb_path=adb_path,
    )
    devices: list[dict[str, str]] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) < 2:
            continue
        entry: dict[str, str] = {
            "serial": parts[0],
            "state": parts[1],
        }
        for tok in parts[2:]:
            if ":" in tok:
                k, v = tok.split(":", 1)
                entry[k] = v
        devices.append(entry)
    return devices


def adb_connect_wireless(
    target: str,
    adb_host: str = DEFAULT_ADB_HOST,
    adb_port: int = DEFAULT_ADB_PORT,
    timeout: float = 15.0,
    adb_path: str | None = None,
) -> str:
    """Ask ADB server to connect to a TCP/wireless endpoint such as host:5555."""
    resp = _adb_host_query(
        f"host:connect:{target}",
        adb_host=adb_host,
        adb_port=adb_port,
        timeout=timeout,
        adb_path=adb_path,
    ).strip()
    lower = resp.lower()
    if "cannot" in lower or "failed" in lower or "unable" in lower or "refused" in lower:
        raise AdbError(resp or f"ADB connect to {target} failed")
    return resp


def resolve_adb_keycode(key_val: str | int) -> int | str:
    """Resolve human key names (e.g. 'Back', 'Home', 'Enter') to Android keycodes."""
    if isinstance(key_val, int):
        return key_val
    text = str(key_val).strip()
    if text in ADB_KEYCODE_MAP:
        return ADB_KEYCODE_MAP[text]
    if text.lower() in _ADB_KEYCODE_LOWER:
        return _ADB_KEYCODE_LOWER[text.lower()]
    if text.isdigit():
        return int(text)
    if text.upper().startswith("KEYCODE_"):
        return text.upper()
    return text


def _escape_adb_ascii(text: str) -> str:
    """Encode spaces as %s for Android's `input text` parser; caller must shlex.quote."""
    return text.replace(" ", "%s")


def _is_native_ascii_text(text: str) -> bool:
    if "%s" in text:
        return False
    return all(32 <= ord(ch) < 127 for ch in text)


def build_adb_clear_cmd(max_chars: int = 24) -> str:
    """Move cursor to end and send repeated KEYCODE_DEL without needing an APK."""
    dels = " ".join(["67"] * max(1, int(max_chars)))
    return f"input keyevent 123 {dels}"


def build_adb_tap_cmd(cx: int, cy: int, action: str = "click") -> str:
    ix, iy = int(cx), int(cy)
    norm = (action or "click").replace("-", "_")
    if norm == "double_click":
        return f"input tap {ix} {iy} && sleep 0.08 && input tap {ix} {iy}"
    if norm == "long_press" or norm == "long_click":
        return f"input swipe {ix} {iy} {ix} {iy} 800"
    return f"input tap {ix} {iy}"


def build_adb_swipe_cmd(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    duration_ms: int = 400,
    keep_ms: int = 0,
) -> str:
    eff_dur = max(50, int(duration_ms) + max(0, int(keep_ms)))
    return f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {eff_dur}"


def build_adb_scroll_cmd(
    scroll_x: int = 720,
    start_y: int = 1600,
    end_y: int = 600,
    duration_ms: int = 450,
    keep_ms: int = 0,
) -> str:
    eff_dur = max(50, int(duration_ms) + max(0, int(keep_ms)))
    return f"input swipe {int(scroll_x)} {int(start_y)} {int(scroll_x)} {int(end_y)} {eff_dur}"


def build_adb_key_cmd(key_val: str | int) -> str:
    code = resolve_adb_keycode(key_val)
    return f"input keyevent {code}"


def build_adb_input_text_cmd(
    x: int | None,
    y: int | None,
    text: str,
    clear_first: bool = False,
    submit: bool = False,
    hide_keyboard: bool = False,
) -> str:
    """Build an ASCII ADB shell input command. Non-ASCII is handled by AdbSession.input_text."""
    if not _is_native_ascii_text(text) and "\n" not in text and "\r" not in text:
        raise ValueError(
            "build_adb_input_text_cmd requires printable ASCII without literal '%s'; "
            "use AdbSession.input_text() for zero-APK Unicode/clipboard handling."
        )
    parts: list[str] = []
    if x is not None and y is not None:
        parts.append(f"input tap {int(x)} {int(y)}")
        parts.append("sleep 0.35")
    if clear_first:
        parts.append(build_adb_clear_cmd())
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    for idx, line in enumerate(lines):
        if not _is_native_ascii_text(line):
            raise ValueError(
                "build_adb_input_text_cmd requires printable ASCII without literal '%s'; "
                "use AdbSession.input_text() for zero-APK Unicode/clipboard handling."
            )
        if line:
            parts.append(f"input text {shlex.quote(_escape_adb_ascii(line))}")
        if idx < len(lines) - 1:
            parts.append("input keyevent 66")
    if submit:
        parts.append("input keyevent 66")
    if hide_keyboard:
        parts.append("input keyevent 111")
    return " && ".join(parts) if parts else "true"


def build_adb_launch_cmd(bundle: str, ability: str = "", uri: str = "") -> str:
    pkg = (bundle or "").strip()
    act = (ability or "").strip()
    if uri:
        pkg_arg = f" {shlex.quote(pkg)}" if pkg else ""
        return f"am start -a android.intent.action.VIEW -d {shlex.quote(uri)}{pkg_arg}"
    if act:
        comp = f"{pkg}/{act}" if "/" not in act and pkg else act
        return f"am start -n {shlex.quote(comp)}"
    if pkg:
        return f"monkey -p {shlex.quote(pkg)} -c android.intent.category.LAUNCHER 1"
    raise ValueError("Cannot build ADB launch command without package/bundle or uri")


def _map_android_class(class_name: str) -> str:
    if not class_name:
        return "Column"
    leaf = class_name.rsplit(".", 1)[-1]
    return _ANDROID_CLASS_TO_OHOS.get(leaf, leaf)


def _xml_node_to_ohos(elem: ET.Element) -> dict[str, Any]:
    attrib = elem.attrib
    raw_class = attrib.get("class", "")
    ohos_type = _map_android_class(raw_class)
    pkg = attrib.get("package", "")
    bundle_name = pkg if pkg and pkg != "com.android.systemui" else ""
    attrs: dict[str, Any] = {
        "type": ohos_type,
        "android_class": raw_class,
        "text": attrib.get("text", ""),
        "key": attrib.get("resource-id", ""),
        "description": attrib.get("content-desc", ""),
        "bounds": attrib.get("bounds", ""),
        "clickable": attrib.get("clickable", "false"),
        "enabled": attrib.get("enabled", "true"),
        "focused": attrib.get("focused", "false"),
        "scrollable": attrib.get("scrollable", "false"),
        "checked": attrib.get("checked", "false"),
        "selected": attrib.get("selected", "false"),
        "long_clickable": attrib.get("long-clickable", "false"),
        "package": pkg,
        "bundleName": bundle_name,
    }
    children = [_xml_node_to_ohos(child) for child in elem if child.tag == "node"]
    return {"attributes": attrs, "children": children}


def android_xml_to_ohos_tree(xml_data: str | bytes) -> dict[str, Any] | None:
    """Convert Android `uiautomator dump` XML into the nested HarmonyOS tree schema."""
    text = xml_data.decode("utf-8", errors="replace") if isinstance(xml_data, bytes) else xml_data
    if not text:
        return None
    idx_xml = text.find("<?xml")
    idx_hier = text.find("<hierarchy")
    start = idx_xml if idx_xml >= 0 else idx_hier
    if start < 0:
        return None
    snippet = text[start:]
    end_idx = snippet.rfind("</hierarchy>")
    if end_idx >= 0:
        snippet = snippet[: end_idx + len("</hierarchy>")]
    try:
        root_elem = ET.fromstring(snippet)
    except ET.ParseError:
        return None

    if root_elem.tag == "hierarchy":
        children = [_xml_node_to_ohos(child) for child in root_elem if child.tag == "node"]
        root_bounds = ""
        best_area = -1
        for ch in children:
            b = ch.get("attributes", {}).get("bounds", "")
            if not b:
                continue
            m = re.search(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", b)
            if m:
                x1, y1, x2, y2 = map(int, m.groups())
                area = max(0, x2 - x1) * max(0, y2 - y1)
                if area > best_area:
                    best_area = area
                    root_bounds = b
            elif not root_bounds:
                root_bounds = b
        return {
            "attributes": {
                "type": "root",
                "rotation": root_elem.attrib.get("rotation", "0"),
                "bounds": root_bounds,
                "text": "",
                "key": "",
                "description": "",
                "clickable": "false",
            },
            "children": children,
        }
    if root_elem.tag == "node":
        return _xml_node_to_ohos(root_elem)
    return None


class AdbSession:
    """Session compatible with HdcSession / DaemonClientSession for Android ADB devices."""

    platform: str = "adb"
    session_mode: str = "adb"
    is_daemon_client: bool = False

    def __init__(
        self,
        serial: str | None = None,
        adb_host: str = DEFAULT_ADB_HOST,
        adb_port: int = DEFAULT_ADB_PORT,
        adb_path: str | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.serial = serial.strip() if isinstance(serial, str) and serial.strip() else None
        self.host = adb_host or DEFAULT_ADB_HOST
        self.port = int(adb_port or DEFAULT_ADB_PORT)
        self.adb_path = adb_path
        self.timeout = timeout
        self._sdk_int: int | None = None
        self._wm_size: tuple[int, int] | None = None
        self.last_connect_latency_ms: float = 0.0

    def get_wm_size(self, force_refresh: bool = False) -> tuple[int, int] | None:
        """Return device `(w, h)` from `wm size`, preferring `Override size` over `Physical size`."""
        if self._wm_size is not None and not force_refresh:
            return self._wm_size
        try:
            out = self.run_shell("wm size", timeout=4.0)
        except Exception:
            return None
        for pattern in (r"Override size:\s*(\d+)\s*x\s*(\d+)", r"Physical size:\s*(\d+)\s*x\s*(\d+)"):
            m = re.search(pattern, out or "", flags=re.IGNORECASE)
            if m:
                w, h = int(m.group(1)), int(m.group(2))
                if w > 0 and h > 0:
                    self._wm_size = (w, h)
                    return self._wm_size
        return None

    @property
    def target_label(self) -> str:
        return self.serial or f"{self.host}:{self.port}"

    def connect(self) -> str:
        t0 = time.perf_counter()
        devices = list_adb_devices(
            adb_host=self.host,
            adb_port=self.port,
            timeout=self.timeout,
            adb_path=self.adb_path,
        )
        if self.serial:
            matched = [d for d in devices if d["serial"] == self.serial]
            if not matched:
                # If serial looks like host:port, try wireless adb connect once
                if ":" in self.serial:
                    adb_connect_wireless(
                        self.serial,
                        adb_host=self.host,
                        adb_port=self.port,
                        timeout=self.timeout,
                        adb_path=self.adb_path,
                    )
                    devices = list_adb_devices(
                        adb_host=self.host,
                        adb_port=self.port,
                        timeout=self.timeout,
                        adb_path=self.adb_path,
                    )
                    matched = [d for d in devices if d["serial"] == self.serial]
            if not matched:
                online = [d["serial"] for d in devices]
                raise AdbError(
                    f"ADB device '{self.serial}' not found. Connected ADB devices: {online}"
                )
            state = matched[0].get("state", "unknown")
            if state != "device":
                raise AdbError(
                    f"ADB device '{self.serial}' is not online (state={state}). "
                    "Check USB debugging authorization prompt on the Android device."
                )
        else:
            online = [d for d in devices if d.get("state") == "device"]
            if not online:
                if devices:
                    states = ", ".join(f"{d['serial']}({d['state']})" for d in devices)
                    raise AdbError(f"No online ADB devices available (found: {states}).")
                raise AdbError("No ADB devices connected.")
            if len(online) > 1:
                serials = ", ".join(d["serial"] for d in online)
                raise AdbError(
                    f"Multiple ADB devices connected ({serials}). "
                    "Specify --serial <id> or --device <profile>."
                )
            self.serial = online[0]["serial"]

        self.last_connect_latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return self.serial

    def close(self) -> None:
        return None

    def run_shell_bytes(self, cmd: str, timeout: float | None = None) -> bytes:
        eff_timeout = self.timeout if timeout is None else timeout
        try:
            sock = _open_adb_service(
                f"exec:{cmd}",
                serial=self.serial,
                adb_host=self.host,
                adb_port=self.port,
                timeout=eff_timeout,
                adb_path=self.adb_path,
            )
        except AdbServiceError:
            sock = _open_adb_service(
                f"shell:{cmd}",
                serial=self.serial,
                adb_host=self.host,
                adb_port=self.port,
                timeout=eff_timeout,
                adb_path=self.adb_path,
            )
        try:
            return _read_all_bytes(sock)
        finally:
            sock.close()

    def run_shell(self, cmd: str, timeout: float | None = None, use_pty: bool = False) -> str:
        _ = use_pty
        eff_timeout = self.timeout if timeout is None else timeout
        sock = _open_adb_service(
            f"shell:{cmd}",
            serial=self.serial,
            adb_host=self.host,
            adb_port=self.port,
            timeout=eff_timeout,
            adb_path=self.adb_path,
        )
        try:
            raw = _read_all_bytes(sock)
        finally:
            sock.close()
        return raw.decode("utf-8", errors="replace").replace("\r\n", "\n")

    def get_sdk_int(self) -> int | None:
        if self._sdk_int is not None:
            return self._sdk_int
        try:
            out = self.run_shell("getprop ro.build.version.sdk", timeout=5.0).strip()
            if out.isdigit():
                self._sdk_int = int(out)
        except Exception:
            pass
        return self._sdk_int

    def get_screen_size(self) -> tuple[int, int] | None:
        try:
            out = self.run_shell("wm size", timeout=5.0)
        except Exception:
            return None
        override_m = re.search(r"Override size:\s*(\d+)x(\d+)", out)
        if override_m:
            return int(override_m.group(1)), int(override_m.group(2))
        phys_m = re.search(r"Physical size:\s*(\d+)x(\d+)", out)
        if phys_m:
            return int(phys_m.group(1)), int(phys_m.group(2))
        return None

    def capture_screenshot_bytes(
        self,
        action_cmd: str | None = None,
        wait_after: float = 0.0,
        keep_temp: bool = False,
        temp_path: str = "/data/local/tmp/hdc_snap.png",
    ) -> bytes:
        if action_cmd:
            self.run_shell(action_cmd, timeout=max(self.timeout, 15.0))
        if wait_after > 0:
            time.sleep(wait_after)

        raw = self.run_shell_bytes("screencap -p", timeout=max(self.timeout, 15.0))
        if PNG_MAGIC in raw:
            return raw[raw.find(PNG_MAGIC) :]

        # Fallback to temp file + exec:cat if streaming stdout was mangled or empty
        quoted_tmp = shlex.quote(temp_path)
        cleanup = "" if keep_temp else f"; rm -f {quoted_tmp}"
        fb = self.run_shell_bytes(
            f"screencap -p {quoted_tmp} && cat {quoted_tmp}{cleanup}",
            timeout=max(self.timeout, 15.0),
        )
        if PNG_MAGIC in fb:
            return fb[fb.find(PNG_MAGIC) :]
        raise AdbError(
            f"ADB screenshot capture did not return valid PNG data (got {len(raw)} bytes)"
        )

    def dump_ui_tree(
        self,
        remote_path: str = "/data/local/tmp/hdc_ui.xml",
        prefix_cmd: str | None = None,
        settle_sec: float = 0.0,
        keep_temp: bool = False,
        retries: int = 2,
    ) -> dict[str, Any] | None:
        if prefix_cmd:
            self.run_shell(prefix_cmd, timeout=max(self.timeout, 15.0))
        if settle_sec and settle_sec > 0:
            time.sleep(settle_sec)
        quoted_rp = shlex.quote(remote_path)
        rm_after = "" if keep_temp else f"; rm -f {quoted_rp}"
        attempts = max(1, int(retries))
        for idx in range(attempts):
            flags = " --compressed" if idx > 0 else ""
            cmd = (
                f"rm -f {quoted_rp}; "
                f"uiautomator dump{flags} {quoted_rp} >/dev/null 2>&1 "
                f"&& cat {quoted_rp}{rm_after}"
            )
            raw = self.run_shell_bytes(cmd, timeout=max(self.timeout, 15.0))
            tree = android_xml_to_ohos_tree(raw)
            if tree is not None:
                return tree
        return None

    def capture_screen_and_tree(
        self,
        action_cmd: str | None = None,
        wait_after: float = 0.35,
        keep_temp: bool = False,
    ) -> tuple[bytes, dict[str, Any] | None]:
        img_bytes = self.capture_screenshot_bytes(
            action_cmd=action_cmd,
            wait_after=wait_after,
            keep_temp=keep_temp,
        )
        try:
            tree = self.dump_ui_tree()
        except Exception:
            tree = None
        return img_bytes, tree

    def input_text(
        self,
        x: int | None,
        y: int | None,
        text: str,
        clear_first: bool = False,
        submit: bool = False,
        hide_keyboard: bool = False,
    ) -> dict[str, Any]:
        """Inject text into Android without installing an APK."""
        pre_cmds: list[str] = []
        if x is not None and y is not None:
            pre_cmds.append(f"input tap {int(x)} {int(y)}")
            pre_cmds.append("sleep 0.35")
        if clear_first:
            pre_cmds.append(build_adb_clear_cmd())
        if pre_cmds:
            self.run_shell(" && ".join(pre_cmds))

        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        lines = normalized.split("\n")
        method = "native_ascii"

        if normalized and all(_is_native_ascii_text(line) for line in lines):
            text_cmds: list[str] = []
            for idx, line in enumerate(lines):
                if line:
                    text_cmds.append(f"input text {shlex.quote(_escape_adb_ascii(line))}")
                if idx < len(lines) - 1:
                    text_cmds.append("input keyevent 66")
            if text_cmds:
                self.run_shell(" && ".join(text_cmds))
        elif normalized:
            method = self._input_unicode_zero_apk(normalized)

        post_cmds: list[str] = []
        if submit:
            post_cmds.append("input keyevent 66")
        if hide_keyboard:
            post_cmds.append("input keyevent 111")
        if post_cmds:
            self.run_shell(" && ".join(post_cmds))

        return {"ok": True, "platform": "adb", "method": method}

    def _input_unicode_zero_apk(self, text: str) -> str:
        """Best-effort zero-APK Unicode/Chinese input chain."""
        b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        # Tier 1: `cmd clipboard set-text` if supported on device ROM / rooted shell
        clip_probe = (
            f"cmd clipboard set-text {shlex.quote(text)} 2>&1; echo __RC:$?"
        )
        out = self.run_shell(clip_probe, timeout=8.0)
        low = out.lower()
        rc_ok = "__rc:0" in low
        err_markers = (
            "unknown command",
            "bad command",
            "no shell command",
            "not implemented",
            "not supported",
            "unsupported",
            "inaccessible",
            "not found",
            "usage:",
            "service not found",
            "can't find service",
            "exception",
            "permission denial",
            "denied",
            "error",
        )
        if rc_ok and not any(m in low for m in err_markers):
            self.run_shell("input keyevent 279")
            return "clipboard_cmd_paste"

        # Tier 1b: Root fallback (`su -c`) when `cmd clipboard` exists but shell UID lacks permission
        if "permission denial" in low or "denied" in low:
            su_cmd = f"cmd clipboard set-text {shlex.quote(text)}"
            su_probe = (
                "if command -v su >/dev/null 2>&1; then "
                f"su -c {shlex.quote(su_cmd)} 2>&1; echo __SURC:$?; "
                "fi"
            )
            su_out = self.run_shell(su_probe, timeout=8.0)
            su_low = su_out.lower()
            if "__surc:0" in su_low and not any(m in su_low for m in err_markers):
                self.run_shell("input keyevent 279")
                return "su_clipboard_paste"

        # Tier 2: Pre-existing Termux:API clipboard helper (if already installed on device)
        termux_probe = (
            "if command -v termux-clipboard-set >/dev/null 2>&1; then "
            f"printf '%s' {shlex.quote(b64)} | base64 -d | termux-clipboard-set && echo __TERMUX_OK__; "
            "fi"
        )
        t_out = self.run_shell(termux_probe, timeout=8.0)
        if "__TERMUX_OK__" in t_out:
            self.run_shell("input keyevent 279")
            return "termux_clipboard_paste"

        # Tier 3: Pre-existing ADBKeyboard IME already enabled/installed on device
        imes = self.run_shell("ime list -s", timeout=5.0)
        if "com.android.adbkeyboard" in imes:
            self.run_shell(
                f"am broadcast -a ADB_INPUT_B64 --es msg {shlex.quote(b64)}",
                timeout=8.0,
            )
            return "existing_adb_keyboard"

        raise AdbError(
            "Zero-APK Unicode/Chinese text input is blocked by Android OS security restrictions "
            "on this non-root device ('adb shell input text' only accepts ASCII and shell "
            "clipboard injection is restricted by Android). Options: (1) use ASCII text; "
            "(2) paste on the device manually; or (3) enable a compatible IME if already installed."
        )

    def _run_adb_cli(self, args: list[str], timeout: float = 60.0) -> str:
        exe = _find_adb_exe(self.adb_path)
        cmd = [exe, "-H", self.host, "-P", str(self.port)]
        if self.serial:
            cmd.extend(["-s", self.serial])
        cmd.extend(args)
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
        }
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.run(cmd, **kwargs)
        combined = "\n".join(p for p in (proc.stdout.strip(), proc.stderr.strip()) if p)
        if proc.returncode != 0:
            raise AdbError(f"adb {' '.join(args)} failed (rc={proc.returncode}): {combined}")
        return combined

    def push_file(self, local_path: str, remote_path: str, timeout: float = 60.0) -> str:
        return self._run_adb_cli(["push", local_path, remote_path], timeout=timeout)

    def pull_file(self, remote_path: str, local_path: str, timeout: float = 60.0) -> str:
        return self._run_adb_cli(["pull", remote_path, local_path], timeout=timeout)

    def install_pkg(
        self,
        apk_path: str,
        replace: bool = True,
        grant_permissions: bool = False,
        timeout: float = 120.0,
    ) -> str:
        args = ["install"]
        if replace:
            args.append("-r")
        if grant_permissions:
            args.append("-g")
        args.append(apk_path)
        return self._run_adb_cli(args, timeout=timeout)

    def clean_temp_files(self) -> str:
        targets = " ".join(shlex.quote(p) for p in DEVICE_TMP_FILES)
        return self.run_shell(f"rm -f {targets}; echo cleaned", timeout=10.0).strip()
