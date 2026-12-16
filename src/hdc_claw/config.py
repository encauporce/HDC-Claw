"""
Persistent paths, output defaults, and shared runtime metadata for HDC-Claw.

`--output` is optional on every subcommand: JSON results default to
`~/.gemini/hdc_last_output.json`, snapshots to `~/.gemini/hdc_last_screen.jpg`,
and long-screen manifests to `~/.gemini/hdc_last_long.json`. `config --output-dir`
changes the default directory once.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DAEMON_LOG_PATH = Path.home() / ".gemini" / "hdc_daemon.log"
CONFIG_PATH = Path.home() / ".gemini" / "hdc_config.json"
DEFAULT_OUTPUT_NAME = "hdc_last_output.json"
DEFAULT_SCREENSHOT_NAME = "hdc_last_screen.jpg"
DEFAULT_LONG_NAME = "hdc_last_long.json"

# Set by cli.main() so every JSON carries its originating subcommand.
CURRENT_SUBCOMMAND = ""
# Set by cli.main(): suppress compact stdout summary when True.
QUIET_STDOUT = False
# Set by cli.main(): identifies this CLI invocation in daemon telemetry.
CLIENT_META: dict = {}

DEVICE_TMP_FILES = [
    "/data/local/tmp/snap_1.jpeg",
    "/data/local/tmp/hdc_snap.jpeg",
    "/data/local/tmp/hdc_snap.png",
    "/data/local/tmp/hdc_long.jpeg",
    "/data/local/tmp/hdc_ui.json",
    "/data/local/tmp/hdc_ui_i.json",
    "/data/local/tmp/hdc_ui.xml",
]


def load_hdc_config() -> dict:
    try:
        if CONFIG_PATH.exists():
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def save_hdc_config(cfg: dict) -> None:
    """Atomically write persistent HDC-Claw configuration JSON."""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = CONFIG_PATH.with_name(f".{CONFIG_PATH.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, CONFIG_PATH)


def resolve_device_target(
    device: str | None = None,
    driver: str | None = None,
    serial: str | None = None,
    host: str | None = None,
    port: int | None = None,
) -> dict[str, Any]:
    """
    Resolve active driver ('hdc' | 'adb') and connection parameters across:
      explicit CLI args > environment variables > named device profile > global defaults.
    """
    cfg = load_hdc_config()
    devices = cfg.get("devices") if isinstance(cfg.get("devices"), dict) else {}

    env_dev = os.environ.get("HDC_DEVICE", "").strip()
    env_drv = os.environ.get("HDC_DRIVER", "").strip().lower()
    env_serial = os.environ.get("ANDROID_SERIAL", "").strip()
    env_host = os.environ.get("HDC_HOST", "").strip()
    env_port_s = os.environ.get("HDC_PORT", "").strip()
    env_adb_path = os.environ.get("ADB_PATH", "").strip()

    explicit_drv = (driver or env_drv or "auto").strip().lower()
    if explicit_drv not in ("auto", "hdc", "adb", ""):
        raise ValueError(f"Unsupported device driver: {driver or env_drv}")

    explicit_serial = (serial or env_serial or "").strip()
    explicit_host = (host or "").strip()
    explicit_override = bool(
        explicit_serial
        or explicit_host
        or (explicit_drv in ("hdc", "adb"))
    )

    req_dev = (device or env_dev or "").strip()
    profile: dict[str, Any] = {}
    dev_name = ""
    if req_dev:
        if req_dev not in devices:
            raise ValueError(
                f"Unknown device profile {req_dev!r}. Configured profiles: {', '.join(sorted(devices)) or '(none)'}"
            )
        dev_name = req_dev
        profile = dict(devices[req_dev] or {})
    elif not explicit_override:
        def_name = str(cfg.get("default_device") or "").strip()
        if def_name and def_name in devices:
            dev_name = def_name
            profile = dict(devices[def_name] or {})

    prof_drv = str(profile.get("driver") or "").strip().lower()
    resolved_host = (explicit_host or env_host or str(profile.get("host") or "")).strip() or None
    env_port = int(env_port_s) if env_port_s.isdigit() and int(env_port_s) > 0 else None
    resolved_port = port or env_port or (int(profile["port"]) if profile.get("port") else None)

    if explicit_serial:
        resolved_serial: str | None = explicit_serial
    elif profile and prof_drv != "hdc":
        resolved_serial = str(profile.get("serial") or "").strip() or None
    elif not profile and explicit_drv != "hdc" and not resolved_host:
        resolved_serial = str(cfg.get("adb_serial") or "").strip() or None
    else:
        resolved_serial = None

    if explicit_drv in ("hdc", "adb"):
        resolved_driver = explicit_drv
    elif resolved_serial:
        resolved_driver = "adb"
    elif prof_drv in ("hdc", "adb"):
        resolved_driver = prof_drv
    elif str(cfg.get("driver") or "").strip().lower() in ("hdc", "adb"):
        resolved_driver = str(cfg["driver"]).strip().lower()
    else:
        resolved_driver = "hdc"

    adb_path = str(env_adb_path or profile.get("adb_path") or cfg.get("adb_path") or "").strip()
    return {
        "device": dev_name,
        "driver": resolved_driver,
        "serial": resolved_serial,
        "host": resolved_host,
        "port": resolved_port,
        "adb_path": adb_path,
    }


def hdc_output_dir() -> Path:
    configured = load_hdc_config().get("output_dir")
    if configured:
        try:
            path = Path(str(configured)).expanduser()
            path.mkdir(parents=True, exist_ok=True)
            return path
        except Exception:
            pass
    return Path.home() / ".gemini"


def resolve_output_path(
    path: str | Path | None, default_name: str = DEFAULT_OUTPUT_NAME
) -> Path:
    if path:
        return Path(path)
    return hdc_output_dir() / default_name


def write_json_output(
    path: str | Path | None,
    payload: dict,
    default_name: str = DEFAULT_OUTPUT_NAME,
):
    if CURRENT_SUBCOMMAND:
        payload.setdefault("subcommand", CURRENT_SUBCOMMAND)
    out_path = resolve_output_path(path, default_name)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if QUIET_STDOUT:
        print(f"Success! Output written to: {out_path}")
    else:
        from .ui import format_compact_stdout
        print(format_compact_stdout(CURRENT_SUBCOMMAND, payload, out_path))


def fmt_ms(ms: float) -> str:
    return f"{ms:.0f}ms" if ms < 1000 else f"{ms / 1000:.2f}s"


def cleanup_device_temp_shell(include_b64: bool = False) -> str:
    cmd = "rm -f " + " ".join(DEVICE_TMP_FILES)
    if include_b64:
        cmd += " /data/local/tmp/*.b64"
    return cmd
