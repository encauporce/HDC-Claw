"""Unit tests for HDC-Claw v4.0 Compact Stdout and VLM Preset features."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from PIL import Image, ImageDraw

from hdc_claw import config, __version__
from hdc_claw.ui import format_compact_stdout
from hdc_claw.vision import VLM_PRESETS, compress_image_bytes, resolve_vlm_preset


def _make_sample_jpeg(width: int = 1260, height: int = 2720) -> bytes:
    im = Image.new("RGB", (width, height), color=(245, 245, 248))
    draw = ImageDraw.Draw(im)
    for y in range(100, height - 100, 120):
        draw.rectangle([40, y, width - 40, y + 90], fill=(255, 255, 255), outline=(60, 110, 220), width=3)
        draw.line([80, y + 45, width - 120, y + 45], fill=(30, 30, 30), width=4)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


class TestV4Features(unittest.TestCase):
    def test_version_is_5_0_0(self):
        self.assertEqual(__version__, "5.0.0")

    def test_resolve_vlm_preset(self):
        self.assertEqual(resolve_vlm_preset("fast"), (720, 58))
        self.assertEqual(resolve_vlm_preset("hd"), (1000, 68))
        self.assertEqual(resolve_vlm_preset("fast", full_res=True), (None, 58))
        self.assertEqual(resolve_vlm_preset("fast", quality=82), (720, 82))
        self.assertEqual(VLM_PRESETS["fast"]["max_width"], 720)

    def test_fast_preset_shrinks_image_significantly(self):
        raw_jpg = _make_sample_jpeg(1260, 2720)
        fast_bytes, fw, fh, _ = compress_image_bytes(raw_jpg, quality=58, max_width=720)
        hd_bytes, hw, hh, _ = compress_image_bytes(raw_jpg, quality=68, max_width=1000)

        self.assertEqual(fw, 720)
        self.assertEqual(hw, 1000)
        self.assertLess(len(fast_bytes), len(hd_bytes) * 0.75)

    def test_compact_stdout_tap_diff_bounds_and_lines(self):
        payload = {
            "elapsed_ms": 284.5,
            "locator_used_cache": True,
            "action": "click",
            "tapped_coords": [540, 1200],
            "matched_element": {"text": "确认提交按钮", "type": "Button"},
            "feedback": {
                "mode": "both",
                "scene_changed": True,
                "after_element_count": 24,
                "after_scene": {"has_system_dialog": True, "has_sheet": False, "keyboard_visible": False},
                "added_count": 12,
                "added_elements": [
                    {
                        "id": i,
                        "type": "Button",
                        "text": f"这是一个非常长的测试选项文本标题第{i}项内容超出截断长度",
                        "center": [100 + i * 20, 400 + i * 30],
                    }
                    for i in range(1, 13)
                ],
                "removed_texts": [f"旧项{i}" for i in range(1, 9)],
                "screenshot_path": "C:/Users/chuan/.gemini/hdc_last_feedback.jpeg",
                "image_resolution": [720, 1554],
                "compressed_bytes": 32768,
                "preset": "fast",
            },
        }
        out = format_compact_stdout("tap", payload, Path("C:/tmp/out.json"))
        lines = out.splitlines()
        self.assertLessEqual(len(lines), 15)
        self.assertIn("[OK] tap | 284.5ms | cache=True", lines[0])
        self.assertIn("flags=DIALOG", out)
        self.assertIn("+ added(12):", out)
        self.assertIn("preset=fast", out)
        # Only top 8 added elements are included
        self.assertIn("[8|Button|", out)
        self.assertNotIn("[9|Button|", out)

    def test_write_json_output_respects_quiet_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "test_out.json"
            payload = {"elapsed_ms": 42.0, "action": "click", "tapped_coords": [10, 20]}

            prev_cmd = config.CURRENT_SUBCOMMAND
            prev_quiet = config.QUIET_STDOUT
            try:
                config.CURRENT_SUBCOMMAND = "tap"
                config.QUIET_STDOUT = False
                buf1 = io.StringIO()
                with redirect_stdout(buf1):
                    config.write_json_output(out_file, dict(payload))
                self.assertIn("[OK] tap | 42.0ms", buf1.getvalue())

                config.QUIET_STDOUT = True
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    config.write_json_output(out_file, dict(payload))
                self.assertTrue(buf2.getvalue().strip().startswith("Success! Output written to:"))
                loaded = json.loads(out_file.read_text(encoding="utf-8"))
                self.assertEqual(loaded["subcommand"], "tap")
            finally:
                config.CURRENT_SUBCOMMAND = prev_cmd
                config.QUIET_STDOUT = prev_quiet


if __name__ == "__main__":
    unittest.main()
