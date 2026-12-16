"""
HDC-Claw: Pure-Python HarmonyOS NEXT / 6.0 HDC & Android ADB Protocol Client & AI Agent UI Automation Toolkit.
"""

from .adb_core import (
    ADB_KEYCODE_MAP,
    KNOWN_APPS_ANDROID,
    AdbError,
    AdbSession,
    adb_connect_wireless,
    android_xml_to_ohos_tree,
    list_adb_devices,
)
from .config import (
    resolve_device_target,
    save_hdc_config,
)
from .controller import (
    HdcController,
    build_launch_shell_cmd,
    resolve_app_target,
)
from .daemon import (
    DAEMON_HOST,
    DAEMON_PORT,
    DaemonClientSession,
    LocalHdcDaemonServer,
    resolve_session,
    spawn_background_daemon,
    try_connect_daemon,
)
from .grounding import (
    annotate_grounding_bytes,
    build_grounding,
    extract_tree_grounding,
    infer_logical_screen_size,
)
from .protocol import (
    HdcSession,
    ensure_harmony_keys,
    probe_hdc_port,
    pull_file_over_shell,
    push_file_over_shell,
    scan_hdc_ports,
)
from .ui import (
    KNOWN_APPS,
    analyze_and_flatten_ui,
    build_base64_input_cmd,
    build_input_text_shell_cmd,
    build_key_shell_cmd,
    build_scroll_shell_cmd,
    build_swipe_shell_cmd,
    build_tap_shell_cmd,
    cleanup_device_temp,
    compute_ui_diff,
    execute_action_with_feedback,
    find_matching_elements,
    format_compact_stdout,
    get_local_lan_ip,
    invalidate_ui_cache,
    load_ui_cache,
    resolve_element_from_cache_or_dump,
    save_ui_cache,
)
from .uied_core import has_uied_deps
from .vision import (
    VLM_PRESETS,
    compress_image_bytes,
    extract_image_payload,
    resolve_vlm_preset,
    run_long_screen,
    stitch_and_slice_frames,
)

__version__ = "5.0.0"
__all__ = [
    "HdcController",
    "resolve_app_target",
    "build_launch_shell_cmd",
    "build_grounding",
    "extract_tree_grounding",
    "annotate_grounding_bytes",
    "infer_logical_screen_size",
    "has_uied_deps",
    "HdcSession",
    "AdbSession",
    "AdbError",
    "android_xml_to_ohos_tree",
    "list_adb_devices",
    "adb_connect_wireless",
    "KNOWN_APPS_ANDROID",
    "ADB_KEYCODE_MAP",
    "resolve_device_target",
    "save_hdc_config",
    "DaemonClientSession",
    "LocalHdcDaemonServer",
    "resolve_session",
    "try_connect_daemon",
    "spawn_background_daemon",
    "probe_hdc_port",
    "scan_hdc_ports",
    "ensure_harmony_keys",
    "push_file_over_shell",
    "pull_file_over_shell",
    "build_tap_shell_cmd",
    "build_swipe_shell_cmd",
    "build_scroll_shell_cmd",
    "build_key_shell_cmd",
    "build_base64_input_cmd",
    "build_input_text_shell_cmd",
    "analyze_and_flatten_ui",
    "find_matching_elements",
    "compute_ui_diff",
    "execute_action_with_feedback",
    "format_compact_stdout",
    "cleanup_device_temp",
    "resolve_element_from_cache_or_dump",
    "VLM_PRESETS",
    "resolve_vlm_preset",
    "compress_image_bytes",
    "extract_image_payload",
    "run_long_screen",
    "stitch_and_slice_frames",
    "get_local_lan_ip",
    "DAEMON_HOST",
    "DAEMON_PORT",
    "KNOWN_APPS",
]
