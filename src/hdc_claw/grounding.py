"""
Model-Agnostic UI + Visual Grounding Engine for HDC-Claw.

Fuses HarmonyOS `dumpLayout` native clickable trees with pure-OpenCV UIED
region extraction (`ground="auto" | "native" | "uied" | "off"`) and renders
numbered `#1..#N` annotated JPEGs ready for any external VLM, Decision API, or Agent.
"""

from __future__ import annotations

import io
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .ui import parse_bounds
from .uied_core import extract_uied_boxes, has_uied_deps
from .yolo_core import extract_yolo_boxes

_SKIP_CONTAINER_TYPES = frozenset({"Web", "__Common__", "NodeContainer", "metaballNode"})

# High-contrast 6-color cycle (outline, badge_fill) to distinguish adjacent/nested boxes
_ANNOTATION_PALETTE: tuple[tuple[str, str], ...] = (
    ("#D92D20", "#B42318"),  # red
    ("#1570EF", "#175CD3"),  # blue
    ("#039855", "#027A48"),  # green
    ("#7F56D9", "#6941C6"),  # purple
    ("#DD6B20", "#C05621"),  # orange
    ("#0E9384", "#107569"),  # teal
)


def _bounds_tuple(raw_bounds: str) -> tuple[int, int, int, int] | None:
    b = parse_bounds(raw_bounds)
    if not b:
        return None
    return int(b["x1"]), int(b["y1"]), int(b["x2"]), int(b["y2"])


def infer_logical_screen_size(
    tree: dict | None,
    image_source: bytes | str | Path | None = None,
) -> tuple[int, int]:
    """Infer logical device screen dimensions from UI tree root bounds or image dimensions."""
    if isinstance(tree, dict):
        root_b = _bounds_tuple(tree.get("attributes", {}).get("bounds", ""))
        if not root_b:
            for ch in tree.get("children", []) or []:
                rb = _bounds_tuple(ch.get("attributes", {}).get("bounds", ""))
                if rb and rb[2] >= 720:
                    root_b = rb
                    break
        if root_b and root_b[2] > 0 and root_b[3] > 0:
            return root_b[2], root_b[3]

    if image_source is not None:
        if isinstance(image_source, (bytes, bytearray)):
            with Image.open(io.BytesIO(image_source)) as im:
                return im.size
        with Image.open(image_source) as im:
            return im.size
    return 1080, 2400


def _collect_node_texts(node: dict, depth: int = 0, max_depth: int = 8) -> list[str]:
    out: list[str] = []
    if depth > max_depth:
        return out
    attrs = node.get("attributes", {})
    for key in ("text", "accessibilityText", "description", "hint"):
        val = str(attrs.get(key, "") or "").strip().replace("\xa0", " ")
        if val and val not in out:
            out.append(val)
    for ch in node.get("children", []) or []:
        for t in _collect_node_texts(ch, depth + 1, max_depth):
            if t not in out:
                out.append(t)
    return out


def extract_tree_grounding(
    tree: dict | None,
    logical_w: int,
    logical_h: int,
) -> tuple[dict[str, str], list[tuple[int, int, int, int]], list[dict[str, Any]], list[str]]:
    """Extract app metadata, blind XComponent ROIs, clickable targets, and readable texts."""
    app_info = {"bundle": "", "ability": "", "page": ""}
    clickable: list[dict[str, Any]] = []
    blind_rois: list[tuple[int, int, int, int]] = []
    raw_texts: list[tuple[int, int, str]] = []

    if not isinstance(tree, dict):
        return app_info, blind_rois, clickable, []

    def walk(node: dict) -> None:
        attrs = node.get("attributes", {})
        if not app_info["bundle"] and attrs.get("bundleName"):
            app_info["bundle"] = str(attrs.get("bundleName", ""))
            app_info["ability"] = str(attrs.get("abilityName", ""))
            app_info["page"] = str(attrs.get("pagePath", ""))

        ntype = str(attrs.get("type", ""))
        bounds = _bounds_tuple(attrs.get("bounds", ""))
        own_txt = str(attrs.get("text", "") or "").strip().replace("\xa0", " ")
        if own_txt and bounds:
            raw_texts.append((bounds[1], bounds[0], own_txt))

        if ntype == "XComponent" and bounds:
            bw, bh = bounds[2] - bounds[0], bounds[3] - bounds[1]
            if bw > logical_w * 0.5 and bh > logical_h * 0.3:
                blind_rois.append(bounds)

        is_click = str(attrs.get("clickable", "")).lower() == "true"
        is_enabled = str(attrs.get("enabled", "true")).lower() != "false"
        status_bar_cut = int(logical_h * 0.05)
        if is_click and is_enabled and bounds and ntype not in _SKIP_CONTAINER_TYPES:
            bw, bh = bounds[2] - bounds[0], bounds[3] - bounds[1]
            # Exclude OS status-bar capsules (e.g. `< App` return pill at top edge)
            if bounds[3] <= status_bar_cut:
                pass
            elif bw > 8 and bh > 8 and not (bw > logical_w * 0.92 and bh > logical_h * 0.55):
                texts = _collect_node_texts(node)
                clickable.append(
                    {
                        "bounds": [bounds[0], bounds[1], bounds[2], bounds[3]],
                        "type": ntype,
                        "text": " | ".join(texts[:3])[:80],
                        "source": "native",
                    }
                )

        for ch in node.get("children", []) or []:
            if isinstance(ch, dict):
                walk(ch)

    walk(tree)
    raw_texts.sort(key=lambda x: (x[0] // 25, x[1]))
    dedup_texts: list[str] = []
    for _, _, txt in raw_texts:
        if txt not in dedup_texts:
            dedup_texts.append(txt)
    return app_info, blind_rois, clickable, dedup_texts


def _box_iou(a: list[int] | tuple[int, ...], b: list[int] | tuple[int, ...]) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    aa = max(1, (a[2] - a[0]) * (a[3] - a[1]))
    ab = max(1, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / max(1, aa + ab - inter)


def _merge_visual_boxes(
    targets: list[dict[str, Any]],
    visual_targets: list[dict[str, Any]],
    native_targets: list[dict[str, Any]],
) -> None:
    """Append visual boxes not already covered by native accessibility bounds."""
    for vt in visual_targets:
        vb = vt["bounds"]
        if any(_box_iou(vb, nt["bounds"]) > 0.50 for nt in native_targets):
            continue
        v_area = max(1, (vb[2] - vb[0]) * (vb[3] - vb[1]))
        covered_small = any(
            (
                max(0, min(vb[2], nt["bounds"][2]) - max(vb[0], nt["bounds"][0]))
                * max(0, min(vb[3], nt["bounds"][3]) - max(vb[1], nt["bounds"][1]))
                / v_area
                >= 0.80
            )
            and (nt["bounds"][3] - nt["bounds"][1]) < 240
            for nt in native_targets
        )
        if not covered_small:
            targets.append(vt)


def _merge_uied_after_yolo(
    targets: list[dict[str, Any]],
    uied_targets: list[dict[str, Any]],
    dedup_iou: float = 0.45,
    contain_thr: float = 0.60,
    max_boxes: int = 96,
) -> None:
    """Append pure-OpenCV UIED boxes not already covered by native or YOLO targets."""
    for ut in uied_targets:
        if len(targets) >= max_boxes:
            break
        ub = ut["bounds"]
        if any(_box_iou(ub, t["bounds"]) > dedup_iou for t in targets):
            continue
        u_area = max(1, (ub[2] - ub[0]) * (ub[3] - ub[1]))
        contained = any(
            (
                max(0, min(ub[2], t["bounds"][2]) - max(ub[0], t["bounds"][0]))
                * max(0, min(ub[3], t["bounds"][3]) - max(ub[1], t["bounds"][1]))
                / u_area
            )
            > contain_thr
            for t in targets
        )
        if not contained:
            targets.append(ut)


def build_grounding(
    tree: dict | None,
    image_source: bytes | str | Path | None = None,
    logical_w: int | None = None,
    logical_h: int | None = None,
    ground_mode: str = "auto",
) -> dict[str, Any]:
    """
    Build grounded candidate targets and readable texts from a UI tree and/or screenshot.

    ground_mode:
      - "off": return app metadata & readable_texts only (0 targets)
      - "native": extract clickable targets strictly from `dumpLayout`
      - "uied": force pure-OpenCV UIED fusion (raises if `hdc-claw[uied]` missing)
      - "yolo": fuse `dumpLayout` native targets with YOLO icon detection (`hdc-claw[yolo]`)
      - "yolo_only": pure YOLO icon detection without `dumpLayout` tree targets
      - "yolo_uied": fuse `dumpLayout` native targets + YOLO (`conf=0.03`) + OpenCV UIED with >60% containment dedup
      - "auto": default dual fusion — run BOTH `dumpLayout` native targets and OpenCV UIED together (if `[uied]` installed)
    """
    t0 = time.perf_counter()
    pw, ph = (
        (logical_w, logical_h)
        if logical_w and logical_h
        else infer_logical_screen_size(tree, image_source)
    )
    app_info, blind_rois, native_targets, readable_texts = extract_tree_grounding(tree, pw, ph)

    mode = (ground_mode or "auto").lower()
    if mode not in ("off", "native", "uied", "yolo", "yolo_only", "yolo_uied", "auto"):
        raise ValueError(f"Unsupported ground_mode: {ground_mode}")

    used_uied = False
    used_yolo = False
    uied_skipped_missing_deps = False
    targets: list[dict[str, Any]] = [] if mode in ("off", "yolo_only") else list(native_targets)

    if mode != "off":
        raw_src: str | bytes | None = (
            bytes(image_source) if isinstance(image_source, (bytes, bytearray)) else (str(image_source) if image_source is not None else None)
        )
        need_yolo = mode in ("yolo", "yolo_only", "yolo_uied")
        if need_yolo and raw_src is not None:
            used_yolo = True
            yolo_targets = extract_yolo_boxes(raw_src, pw, ph)
            if mode == "yolo_only":
                targets.extend(yolo_targets)
            else:
                _merge_visual_boxes(targets, yolo_targets, native_targets)

        need_uied = mode in ("auto", "uied", "yolo_uied")
        if need_uied and raw_src is not None:
            if not has_uied_deps():
                if mode == "uied":
                    # Let extract_uied_boxes raise its explicit install message
                    extract_uied_boxes(raw_src, pw, ph)
                uied_skipped_missing_deps = True
            else:
                used_uied = True
                uied_targets = extract_uied_boxes(raw_src, pw, ph)
                if mode == "yolo_uied":
                    _merge_uied_after_yolo(targets, uied_targets)
                else:
                    _merge_visual_boxes(targets, uied_targets, native_targets)

        targets.sort(key=lambda t: (t["bounds"][1] // 30, t["bounds"][0], 0 if t["text"] else 1))
        dedup_targets: list[dict[str, Any]] = []
        for t in targets:
            if not any(_box_iou(t["bounds"], kept["bounds"]) > 0.90 for kept in dedup_targets):
                dedup_targets.append(t)
        targets = dedup_targets
        for idx, t in enumerate(targets, 1):
            b = t["bounds"]
            t["id"] = idx
            t["center"] = [(b[0] + b[2]) // 2, (b[1] + b[3]) // 2]

    return {
        "app": app_info,
        "size": [pw, ph],
        "ground_mode": mode,
        "used_uied": used_uied,
        "used_yolo": used_yolo,
        "uied_missing_deps": uied_skipped_missing_deps,
        "box_count": len(targets),
        "targets": targets,
        "readable_texts": readable_texts,
        "grounding_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def _load_tag_font(canvas_w: int = 720) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    size = max(16, min(28, int(round(canvas_w * 0.023))))
    for candidate in (
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/consolab.ttf",
        "C:/Windows/Fonts/msyhbd.ttc",
    ):
        try:
            return ImageFont.truetype(candidate, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


def _rect_inter_area(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> int:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    return max(0, ix2 - ix1) * max(0, iy2 - iy1)


def _place_non_overlapping_badge(
    px1: int,
    py1: int,
    px2: int,
    py2: int,
    bw: int,
    bh: int,
    canvas_w: int,
    canvas_h: int,
    placed: list[tuple[int, int, int, int]],
) -> tuple[int, int, int, int]:
    """
    Place badge adaptively (`G_adaptive_clean`):
      - Large spacious boxes (`box_w >= bw * 2.2` and `box_h >= bh * 1.6`): center on diagonal intersection, sliding on overlap.
      - Compact/small icons: place cleanly outside corners so internal glyphs remain unobscured.
    """
    box_w = max(1, px2 - px1)
    box_h = max(1, py2 - py1)
    raw_candidates: list[tuple[int, int]] = []

    if box_w >= bw * 2.2 and box_h >= bh * 1.6:
        cx = (px1 + px2) // 2
        cy = (py1 + py2) // 2
        bx = cx - bw // 2
        by = cy - bh // 2
        raw_candidates.append((bx, by))
        for step in (1, 2, 3, 4):
            dx = max(4, int(step * max(bw * 0.65, box_w * 0.14)))
            dy = max(4, int(step * max(bh * 0.75, box_h * 0.14)))
            for sx in (1, -1):
                raw_candidates.append((bx + sx * dx, by))
            for sy in (1, -1):
                raw_candidates.append((bx, by + sy * dy))
            for sx in (1, -1):
                for sy in (1, -1):
                    raw_candidates.append((bx + sx * dx, by + sy * dy))
        raw_candidates.extend([(px1 + 2, py1 + 2), (px1, py1 - bh), (px1, py2)])
    else:
        raw_candidates.extend(
            [
                (px1, py1 - bh - 1),
                (px1 + 1, py1 + 1),
                (px2 - bw - 1, py1 - bh - 1),
                (px1, py2 + 1),
                (px2 + 2, (py1 + py2 - bh) // 2),
                (px1 - bw - 2, (py1 + py2 - bh) // 2),
                (px2 - bw - 1, py2 - bh - 1),
            ]
        )
        for step in (1, 2, 3):
            raw_candidates.append((px1 + step * (bw + 3), py1 - bh - 1))
            raw_candidates.append((px1 - step * (bw + 3), py1 - bh - 1))

    best_rect: tuple[int, int, int, int] | None = None
    best_overlap = 1 << 60
    max_x = max(0, canvas_w - bw)
    max_y = max(0, canvas_h - bh)

    for cand_x, cand_y in raw_candidates:
        rx1 = max(0, min(max_x, cand_x))
        ry1 = max(0, min(max_y, cand_y))
        rect = (rx1, ry1, rx1 + bw, ry1 + bh)
        overlap = sum(_rect_inter_area(rect, prev) for prev in placed)
        if overlap == 0:
            return rect
        if overlap < best_overlap:
            best_overlap = overlap
            best_rect = rect
    return best_rect if best_rect is not None else (0, 0, bw, bh)


def annotate_grounding_bytes(
    image_bytes: bytes,
    targets: list[dict[str, Any]],
    logical_w: int,
    logical_h: int,
    quality: int = 85,
) -> bytes:
    """Draw `#id` boxes using `G_adaptive_clean`: 6-color palette, wide-bar diagonals, and adaptive badges."""
    im = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    w, h = im.size
    sx, sy = w / max(1.0, float(logical_w)), h / max(1.0, float(logical_h))
    draw = ImageDraw.Draw(im)
    font = _load_tag_font(w)

    scaled_items: list[tuple[int, int, int, int, str, str, str]] = []
    for idx, t in enumerate(targets):
        x1, y1, x2, y2 = t["bounds"]
        px1, py1 = max(0, min(w - 1, int(x1 * sx))), max(0, min(h - 1, int(y1 * sy)))
        px2, py2 = max(0, min(w - 1, int(x2 * sx))), max(0, min(h - 1, int(y2 * sy)))
        if px2 <= px1 or py2 <= py1:
            continue
        line_col, fill_col = _ANNOTATION_PALETTE[idx % len(_ANNOTATION_PALETTE)]
        draw.rectangle([px1, py1, px2, py2], outline=line_col, width=2)
        if (px2 - px1) >= 180 and (py2 - py1) <= 95:
            draw.line([(px1, py1), (px2, py2)], fill=line_col, width=1)
            draw.line([(px1, py2), (px2, py1)], fill=line_col, width=1)
        scaled_items.append((px1, py1, px2, py2, f"#{t['id']}", line_col, fill_col))

    placed_badges: list[tuple[int, int, int, int]] = []
    pad_x, pad_y = 5, 4
    for px1, py1, px2, py2, tag, _line_col, fill_col in scaled_items:
        tb = draw.textbbox((0, 0), tag, font=font)
        tw, th = max(1, tb[2] - tb[0]), max(1, tb[3] - tb[1])
        bw, bh = tw + pad_x * 2, th + pad_y * 2
        rx1, ry1, rx2, ry2 = _place_non_overlapping_badge(
            px1, py1, px2, py2, bw, bh, w, h, placed_badges
        )
        placed_badges.append((rx1, ry1, rx2, ry2))
        draw.rounded_rectangle([rx1, ry1, rx2, ry2], radius=3, fill=fill_col, outline="white", width=1)
        tx = rx1 + (bw - tw) // 2 - tb[0]
        ty = ry1 + (bh - th) // 2 - tb[1]
        draw.text((tx, ty), tag, fill="white", font=font)

    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=max(85, quality), optimize=True, progressive=True, subsampling=0)
    return buf.getvalue()
