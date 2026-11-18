"""
Pure-OpenCV UIED Visual Component Detector (zero OCR / zero deep-learning weights).

Extracts fine-grained clickable / readable UI region boxes (~250-350ms on CPU)
when HarmonyOS `dumpLayout` hits blind custom/XComponent/Web containers.
Requires optional dependencies: `pip install "hdc-claw[uied]"`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

_REC_MIN_EVENNESS = 0.7
_REC_MAX_DENT_RATIO = 0.25
_LINE_THICKNESS = 8


def _import_cv():
    try:
        import cv2
        import numpy as np
        return cv2, np
    except ImportError as exc:
        raise RuntimeError(
            "UIED visual grounding requires optional dependencies: "
            'pip install "hdc-claw[uied]" (opencv-python-headless and numpy).'
        ) from exc


def has_uied_deps() -> bool:
    """Return True if opencv-python-headless and numpy are importable."""
    try:
        _import_cv()
        return True
    except RuntimeError:
        return False


@dataclass
class _Bbox:
    col_min: int
    row_min: int
    col_max: int
    row_max: int

    @property
    def width(self) -> int:
        return self.col_max - self.col_min

    @property
    def height(self) -> int:
        return self.row_max - self.row_min

    @property
    def box_area(self) -> int:
        return self.width * self.height

    def put_bbox(self) -> tuple[int, int, int, int]:
        return self.col_min, self.row_min, self.col_max, self.row_max

    def relation_nms(self, other: "_Bbox") -> int:
        ix1 = max(self.col_min, other.col_min)
        iy1 = max(self.row_min, other.row_min)
        ix2 = min(self.col_max, other.col_max)
        iy2 = min(self.row_max, other.row_max)
        inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
        union = self.box_area + other.box_area - inter
        if inter == 0 or union <= 0:
            return 0
        iou = inter / union
        ioa = inter / max(1, self.box_area)
        iob = inter / max(1, other.box_area)
        if ioa >= 1:
            return -1
        if iob >= 1:
            return 1
        if iou >= 0.02 or iob > 0.2 or ioa > 0.2:
            return 2
        return 0

    def shift(self, col_base: int, row_base: int) -> None:
        self.col_min += col_base
        self.col_max += col_base
        self.row_min += row_base
        self.row_max += row_base

    def merge(self, other: "_Bbox") -> "_Bbox":
        return _Bbox(
            min(self.col_min, other.col_min),
            min(self.row_min, other.row_min),
            max(self.col_max, other.col_max),
            max(self.row_max, other.row_max),
        )


class _Component:
    def __init__(self, region: list[tuple[int, int]], image_shape: tuple[int, ...]):
        self.id: int | None = None
        self.region = region
        self.boundary = self._get_boundary()
        self.bbox = self._get_bbox()
        self.image_shape = image_shape
        self.width = self.bbox.width
        self.height = self.bbox.height
        self.area = self.width * self.height
        self.category = "Compo"
        self.contain: list[int] = []
        self.redundant = False

    def update(self, cid: int, org_shape: tuple[int, ...]) -> None:
        self.id = cid
        self.image_shape = org_shape
        self.width = self.bbox.width
        self.height = self.bbox.height
        self.area = self.width * self.height

    def put_bbox(self) -> tuple[int, int, int, int]:
        return self.bbox.put_bbox()

    def _get_boundary(self):
        up, bot, left, right = {}, {}, {}, {}
        for r, c in self.region:
            if c not in up or up[c] > r:
                up[c] = r
            if c not in bot or bot[c] < r:
                bot[c] = r
            if r not in left or left[r] > c:
                left[r] = c
            if r not in right or right[r] < c:
                right[r] = c
        return [
            sorted([[k, v] for k, v in d.items()], key=lambda x: x[0])
            for d in (up, bot, left, right)
        ]

    def _get_bbox(self) -> _Bbox:
        col_min = int(min(self.boundary[0][0][0], self.boundary[1][-1][0]))
        row_min = int(min(self.boundary[2][0][0], self.boundary[3][-1][0]))
        col_max = int(max(self.boundary[0][0][0], self.boundary[1][-1][0]))
        row_max = int(max(self.boundary[2][0][0], self.boundary[3][-1][0]))
        return _Bbox(col_min, row_min, col_max, row_max)

    def is_rectangle(self, min_rec_evenness: float, max_dent_ratio: float) -> bool:
        dent_dir = (1, -1, 1, -1)
        flat = 0
        param = 0
        for n, border in enumerate(self.boundary):
            param += len(border)
            pit = 0
            depth = 0
            adj_side = (
                max(len(self.boundary[2]), len(self.boundary[3]))
                if n <= 1
                else max(len(self.boundary[0]), len(self.boundary[1]))
            )
            adj_side = max(1, adj_side)
            abnm = 0
            for i in range(int(3 + len(border) * 0.02), len(border) - 1):
                diff = border[i][1] - border[i + 1][1]
                depth += diff
                if i / len(border) < 0.08 and (dent_dir[n] * diff) / adj_side > 0.5:
                    depth = 0
                if abs(depth) / adj_side > 0.3:
                    abnm += 1
                    if abnm / len(border) > 0.1:
                        return False
                    continue
                abnm = 0
                if dent_dir[n] * depth < 0 and abs(depth) / adj_side > 0.15:
                    pit += 1
                    continue
                if abs(depth) < 1 + adj_side * 0.015:
                    flat += 1
            if border and pit / len(border) > max_dent_ratio:
                return False
        if self.height / max(1, self.image_shape[0]) > 0.3:
            min_rec_evenness = 0.85
        return param > 0 and (flat / param) >= min_rec_evenness

    def is_line(self, min_line_thickness: int) -> bool:
        if len(self.boundary[0]) > 0 and len(self.boundary[1]) == len(self.boundary[0]):
            slim = sum(
                1 for i in range(min(self.width, len(self.boundary[0])))
                if abs(self.boundary[1][i][1] - self.boundary[0][i][1]) <= min_line_thickness
            )
            if slim / len(self.boundary[0]) > 0.93:
                return True
        if len(self.boundary[2]) > 0 and len(self.boundary[3]) == len(self.boundary[2]):
            slim = sum(
                1 for i in range(min(self.height, len(self.boundary[2])))
                if abs(self.boundary[2][i][1] - self.boundary[3][i][1]) <= min_line_thickness
            )
            if slim / len(self.boundary[2]) > 0.93:
                return True
        return False

    def clip(self, img):
        c1, r1, c2, r2 = self.put_bbox()
        return img[max(r1, 0):min(r2, img.shape[0]), max(c1, 0):min(c2, img.shape[1])]


def _binarize(org, grad_min: int = 4):
    cv2, np = _import_cv()
    grey = cv2.cvtColor(org, cv2.COLOR_BGR2GRAY)
    img_f = grey.astype("float32")
    kh = np.array([[0, 0, 0], [0, -1.0, 1.0], [0, 0, 0]], dtype="float32")
    kv = np.array([[0, 0, 0], [0, -1.0, 0], [0, 1.0, 0]], dtype="float32")
    grad = np.clip(abs(cv2.filter2D(img_f, -1, kh)) + abs(cv2.filter2D(img_f, -1, kv)), 0, 255).astype("uint8")
    _, binary = cv2.threshold(grad, grad_min, 255, cv2.THRESH_BINARY)
    morph = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, np.ones((3, 3), dtype="uint8"))
    return grey, morph


def _rm_line(binary, max_line_thickness: int = _LINE_THICKNESS):
    height, width = binary.shape[:2]

    def is_valid_line(line) -> bool:
        line_length = 0
        line_gap = 0
        for px in line:
            if px > 0:
                if line_gap > 5:
                    return False
                line_length += 1
                line_gap = 0
            elif line_length > 0:
                line_gap += 1
        return (line_length / max(1, width)) > 0.95

    start_row, end_row = -1, -1
    check_line = False
    check_gap = False
    for i, row in enumerate(binary):
        if is_valid_line(row):
            if not check_line:
                start_row = i
                check_line = True
        else:
            if check_line:
                if i - start_row < max_line_thickness:
                    end_row = i
                    check_gap = True
                else:
                    start_row, end_row = -1, -1
                check_line = False
        if check_gap and i - end_row > max_line_thickness:
            binary[start_row:end_row] = 0
            start_row, end_row = -1, -1
            check_line = False
            check_gap = False
    if (check_line and (height - start_row) < max_line_thickness) or check_gap:
        binary[start_row:end_row] = 0


def _detect_components(binary, min_obj_area: int = 35) -> list[_Component]:
    cv2, np = _import_cv()
    mask = np.zeros((binary.shape[0] + 2, binary.shape[1] + 2), dtype=np.uint8)
    compos = []
    row, col = binary.shape[0], binary.shape[1]
    for i in range(0, row, 5):
        for j in range(i % 2, col, 2):
            if binary[i, j] == 255 and mask[i, j] == 0:
                mask_copy = mask.copy()
                ff = cv2.floodFill(binary, mask, (j, i), None, 0, 0, cv2.FLOODFILL_MASK_ONLY)
                if ff[0] < min_obj_area:
                    continue
                delta = mask - mask_copy
                nz = cv2.findNonZero(delta[1:-1, 1:-1])
                if nz is None:
                    continue
                pts = np.reshape(nz, (-1, 2))
                region = [(int(p[1]), int(p[0])) for p in pts]
                comp = _Component(region, binary.shape)
                if comp.width <= 3 or comp.height <= 3:
                    continue
                compos.append(comp)
    return compos


def _is_block(clip, thresh: float = 0.15) -> bool:
    if clip.shape[0] < 12 or clip.shape[1] < 12:
        return False
    # Use int() via ndarray.sum() to avoid numpy uint8 scalar overflow warnings
    for indices, axis_len in (
        (range(1, 5), clip.shape[1]),
        (range(-4 - 1, -4 - 5, -1), clip.shape[1]),
    ):
        if sum(1 for k in indices if int(clip[4 + k if k > 0 else k].sum()) / 255.0 > thresh * axis_len) > 2:
            return False
    for indices, axis_len in (
        (range(1, 5), clip.shape[0]),
        (range(-4 - 1, -4 - 5, -1), clip.shape[0]),
    ):
        if sum(1 for k in indices if int(clip[:, 4 + k if k > 0 else k].sum()) / 255.0 > thresh * axis_len) > 2:
            return False
    return True


def _nesting_inspection(org, grey, compos: list[_Component], ffl_block: int = 3) -> list[_Component]:
    cv2, np = _import_cv()
    nested: list[_Component] = []
    for idx, compo in enumerate(compos):
        if compo.height <= 50:
            continue
        clip_grey = compo.clip(grey)
        row, col = clip_grey.shape[:2]
        if row < 30 or col < 30:
            continue
        mask = np.zeros((row + 2, col + 2), dtype=np.uint8)
        n_compos: list[_Component] = []
        for x in range(0, row, 10):
            for y in range(0, col, 10):
                if mask[x, y] != 0:
                    continue
                mask_copy = mask.copy()
                ff = cv2.floodFill(clip_grey, mask, (y, x), None, ffl_block, ffl_block, cv2.FLOODFILL_MASK_ONLY)
                if ff[0] < 500:
                    continue
                delta = mask - mask_copy
                nz = cv2.findNonZero(delta[1:-1, 1:-1])
                if nz is None:
                    continue
                pts = np.reshape(nz, (-1, 2))
                c = _Component([(int(p[1]), int(p[0])) for p in pts], clip_grey.shape)
                if c.height < 30 or c.area / max(1, row * col) > 0.9:
                    continue
                if c.area / max(1, row * col) > 0.7:
                    c.redundant = True
                if c.is_line(_LINE_THICKNESS) or not c.is_rectangle(_REC_MIN_EVENNESS, _REC_MAX_DENT_RATIO):
                    continue
                c.bbox.shift(compo.bbox.col_min, compo.bbox.row_min)
                n_compos.append(c)
        replaced = False
        for nc in n_compos:
            if nc.redundant:
                compos[idx] = nc
                replaced = True
                break
        if not replaced:
            nested.extend(n_compos)
    return nested


def _merge_text_safe(compos: list[_Component], max_word_gap: int = 8, max_word_height: int = 28) -> list[_Component]:
    """Merge horizontal word fragments on the same line without swallowing them into tall containers."""
    def same_line(a: _Component, b: _Component) -> bool:
        ax1, ay1, ax2, ay2 = a.put_bbox()
        bx1, by1, bx2, by2 = b.put_bbox()
        if max(ay1, by1) < min(ay2, by2):
            if max(ax1, bx1) < min(ax2, bx2) or (0 <= bx1 - ax2 <= max_word_gap) or (0 <= ax1 - bx2 <= max_word_gap):
                return True
        return False

    small = [c for c in compos if c.height <= max_word_height]
    tall = [c for c in compos if c.height > max_word_height]
    changed = True
    while changed:
        changed = False
        merged_small: list[_Component] = []
        for c in small:
            hit = False
            for nc in merged_small:
                if same_line(c, nc):
                    nc.bbox = nc.bbox.merge(c.bbox)
                    nc.update(nc.id or 0, nc.image_shape)
                    hit = True
                    changed = True
                    break
            if not hit:
                merged_small.append(c)
        small = merged_small
    return tall + small


def _load_bgr(image_source: str | bytes, resize_h: int):
    cv2, np = _import_cv()
    if isinstance(image_source, (bytes, bytearray)):
        arr = np.frombuffer(image_source, dtype=np.uint8)
        org = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    else:
        org = cv2.imread(str(image_source))
    if org is None:
        raise ValueError("Failed to decode image for UIED visual grounding.")
    w_h_ratio = org.shape[1] / max(1, org.shape[0])
    org = cv2.resize(org, (int(resize_h * w_h_ratio), int(resize_h)))
    return org


def extract_uied_boxes(
    image_source: str | bytes,
    logical_w: int,
    logical_h: int,
    resize_h: int = 900,
) -> list[dict[str, Any]]:
    """
    Extract pure-OpenCV fine UI target bounding boxes mapped to device logical pixels.
    Accepts either raw JPEG/PNG bytes or an image file path.
    """
    org = _load_bgr(image_source, resize_h)
    oh, ow = org.shape[:2]
    grey, binary = _binarize(org, grad_min=4)

    _rm_line(binary)
    compos = _detect_components(binary, min_obj_area=35)

    # Filter extreme shapes before merging intersections
    max_h = binary.shape[0] * 0.8
    compos = [
        c for c in compos
        if c.area >= 35
        and c.height <= max_h
        and not (
            c.width / max(1, c.height) > 50
            or c.height / max(1, c.width) > 40
            or (min(c.height, c.width) < 8 and max(c.width / max(1, c.height), c.height / max(1, c.width)) > 10)
        )
    ]

    # Merge intersecting components
    changed = True
    while changed:
        changed = False
        temp: list[_Component] = []
        for ca in compos:
            hit = False
            for cb in temp:
                if ca.bbox.relation_nms(cb.bbox) == 2:
                    cb.bbox = cb.bbox.merge(ca.bbox)
                    hit = True
                    changed = True
                    break
            if not hit:
                temp.append(ca)
        compos = temp

    bh, bw_img = binary.shape
    for c in compos:
        if c.height / bh > 0.15 and c.width / bw_img > 0.15 and _is_block(c.clip(binary)):
            c.category = "Block"
        c.update(0, org.shape)

    compos += _nesting_inspection(org, grey, compos, ffl_block=3)
    for idx, c in enumerate(compos, 1):
        c.update(idx, org.shape)

    compos = _merge_text_safe(compos, max_word_gap=8, max_word_height=28)

    sx, sy = logical_w / float(ow), logical_h / float(oh)
    top_cut = int(logical_h * 0.045)
    bot_cut = int(logical_h * 0.975)

    raw_boxes: list[tuple[int, int, int, int]] = []
    for c in compos:
        if c.category == "Block":
            continue
        x1 = int(c.bbox.col_min * sx)
        y1 = int(c.bbox.row_min * sy)
        x2 = int(c.bbox.col_max * sx)
        y2 = int(c.bbox.row_max * sy)
        bw, bh_px = x2 - x1, y2 - y1
        if y1 < top_cut or y2 > bot_cut or bw < 20 or bh_px < 20:
            continue
        if bh_px > int(logical_h * 0.09) or (bw > logical_w * 0.60 and bh_px > int(logical_h * 0.07)):
            continue
        if bh_px < 22 and bw > 5 * bh_px:
            continue
        raw_boxes.append((x1, y1, x2, y2))

    # Drop outer container boxes that strictly enclose >= 2 inner fine targets
    fine: list[tuple[int, int, int, int]] = []
    for i, b in enumerate(raw_boxes):
        bx1, by1, bx2, by2 = b
        b_area = max(1, (bx2 - bx1) * (by2 - by1))
        inner_cnt = 0
        for j, ob in enumerate(raw_boxes):
            if i == j:
                continue
            ix1, iy1 = max(bx1, ob[0]), max(by1, ob[1])
            ix2, iy2 = min(bx2, ob[2]), min(by2, ob[3])
            if ix2 > ix1 and iy2 > iy1:
                o_area = max(1, (ob[2] - ob[0]) * (ob[3] - ob[1]))
                if (ix2 - ix1) * (iy2 - iy1) / o_area >= 0.85 and o_area < b_area * 0.75:
                    inner_cnt += 1
        if inner_cnt >= 2 and (bx2 - bx1) > int(logical_w * 0.09):
            continue
        fine.append(b)

    fine.sort(key=lambda b: (b[1] // 30, b[0]))
    kept: list[tuple[int, int, int, int]] = []
    for b in fine:
        bx1, by1, bx2, by2 = b
        ba = (bx2 - bx1) * (by2 - by1)
        dup = False
        for k in kept:
            ix1, iy1 = max(bx1, k[0]), max(by1, k[1])
            ix2, iy2 = min(bx2, k[2]), min(by2, k[3])
            if ix2 > ix1 and iy2 > iy1:
                inter = (ix2 - ix1) * (iy2 - iy1)
                ka = (k[2] - k[0]) * (k[3] - k[1])
                if inter / max(1, ba + ka - inter) > 0.75:
                    dup = True
                    break
        if not dup:
            kept.append(b)

    return [
        {"bounds": [b[0], b[1], b[2], b[3]], "type": "uied", "text": "", "source": "uied"}
        for b in kept
    ]
