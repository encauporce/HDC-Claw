"""
Optional YOLO-based Visual UI Grounding Core for HDC-Claw.

Provides lazy-loaded object detection (e.g. OmniParser v2 `icon_detect/model.pt`)
as a drop-in visual grounding alternative (`ground="yolo" | "yolo_only" | "yolo_uied"`) to `uied_core.py`,
with zero impact on base `hdc-claw` or `[uied]` installs when `ultralytics` is absent.
"""

from __future__ import annotations

import io
import os
from pathlib import Path
from typing import Any

from PIL import Image

_YOLO_CACHE: dict[str, Any] = {}
_DEFAULT_MODEL_PATH = Path.home() / ".hdc_claw" / "models" / "omniparser_v2_icon.pt"


def has_yolo_deps() -> bool:
    """Return True if `ultralytics` is importable in the current environment."""
    try:
        import ultralytics  # noqa: F401
        return True
    except ImportError:
        return False


def resolve_yolo_model_path(model_path: str | Path | None = None) -> Path:
    """Resolve YOLO UI icon-detection weights from arg, `HDC_YOLO_MODEL`, or `~/.hdc_claw/models/`."""
    candidates: list[Path] = []
    if model_path:
        candidates.append(Path(model_path))
    env_p = os.environ.get("HDC_YOLO_MODEL", "").strip()
    if env_p:
        candidates.append(Path(env_p))
    candidates.append(_DEFAULT_MODEL_PATH)

    for cand in candidates:
        if cand.is_file():
            return cand
    raise RuntimeError(
        f"YOLO UI weights not found (checked: {', '.join(str(c) for c in candidates)}). "
        "Download `icon_detect/model.pt` from `microsoft/OmniParser-v2.0` to "
        f"`{_DEFAULT_MODEL_PATH}` or set `HDC_YOLO_MODEL`."
    )


def _get_yolo_model(weights_path: Path) -> tuple[Any, str]:
    key = str(weights_path.resolve())
    if key not in _YOLO_CACHE:
        try:
            from ultralytics import YOLO
        except ImportError as exc:
            raise RuntimeError(
                'YOLO grounding requires optional deps. Install with: pip install "hdc-claw[yolo]"'
            ) from exc
        device = "cpu"
        try:
            import torch
            if torch.cuda.is_available():
                device = "cuda:0"
        except Exception:
            pass
        _YOLO_CACHE[key] = (YOLO(key), device)
    return _YOLO_CACHE[key]


def extract_yolo_boxes(
    image_source: str | bytes,
    logical_w: int,
    logical_h: int,
    conf: float = 0.03,
    iou: float = 0.15,
    imgsz: int = 1280,
    max_boxes: int = 120,
    model_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """
    Detect UI icons/controls using YOLO and map bounding boxes to device logical pixels.
    Accepts either raw JPEG/PNG bytes or an image file path.
    """
    weights = resolve_yolo_model_path(model_path)
    model, device = _get_yolo_model(weights)

    if isinstance(image_source, (bytes, bytearray)):
        im = Image.open(io.BytesIO(image_source)).convert("RGB")
    else:
        im = Image.open(image_source).convert("RGB")

    iw, ih = im.size
    sx = logical_w / max(1.0, float(iw))
    sy = logical_h / max(1.0, float(ih))

    res = model.predict(im, conf=conf, iou=iou, imgsz=imgsz, device=device, verbose=False)[0]
    xyxy = res.boxes.xyxy.cpu().tolist() if res.boxes is not None else []
    confs = res.boxes.conf.cpu().tolist() if res.boxes is not None else []

    out: list[dict[str, Any]] = []
    for box, score in zip(xyxy, confs):
        x1 = max(0, min(logical_w - 1, int(round(box[0] * sx))))
        y1 = max(0, min(logical_h - 1, int(round(box[1] * sy))))
        x2 = max(0, min(logical_w, int(round(box[2] * sx))))
        y2 = max(0, min(logical_h, int(round(box[3] * sy))))
        if x2 - x1 < 4 or y2 - y1 < 4:
            continue
        out.append(
            {
                "bounds": [x1, y1, x2, y2],
                "type": "yolo",
                "text": "",
                "source": "yolo",
                "confidence": round(float(score), 3),
            }
        )

    out.sort(key=lambda t: (t["bounds"][1] // 30, t["bounds"][0], -t["confidence"]))
    if max_boxes > 0 and len(out) > max_boxes:
        out = out[:max_boxes]
    return out
