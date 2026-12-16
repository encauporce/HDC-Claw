#!/usr/bin/env python3
"""26-bin Zero-Box XY grounding benchmark for `/v1/systemone` and Gemini Decisions API."""

from __future__ import annotations

import argparse
import base64
import json
import math
import time
import urllib.error
import urllib.request
from pathlib import Path
from PIL import Image


def build_axis_criteria(axis: str, n_bins: int) -> dict[str, str]:
    prefix = axis.lower()
    direction = "from top" if prefix == "y" else "from left"
    return {
        f"{prefix}_{i:02d}": (
            f"{axis.upper()} in [{int(i * 1000 / n_bins):03d}..{int((i + 1) * 1000 / n_bins):03d}]/1000 {direction}"
        )
        for i in range(n_bins)
    }


def nbr3_coord(probs: list[float], n_bins: int) -> tuple[float, float, int, float]:
    best_i = max(range(n_bins), key=lambda i: probs[i])
    centers = [(i + 0.5) / n_bins for i in range(n_bins)]
    lo, hi = max(0, best_i - 1), min(n_bins - 1, best_i + 1)
    wsum = sum(probs[i] for i in range(lo, hi + 1))
    nbr = sum(probs[i] * centers[i] for i in range(lo, hi + 1)) / max(wsum, 1e-12)
    return nbr, centers[best_i], best_i, probs[best_i]


def extract_bin_probs(pmap: dict | None, prefix: str, n_bins: int) -> list[float]:
    pmap = pmap or {}
    return [float(pmap.get(f"{prefix}_{i:02d}", 0.0) or 0.0) for i in range(n_bins)]


def call_systemone(endpoint: str, model: str, img_b64: str, goal: str, questions: dict) -> tuple[dict, float]:
    payload = {
        "model": model,
        "images": [f"data:image/jpeg;base64,{img_b64}"],
        "state": f"Goal: {goal}",
        "questions": questions,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(endpoint, data=data, headers={"Content-Type": "application/json"}, method="POST")
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=60) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    return res, (time.perf_counter() - t0) * 1000.0


def call_gemini_decision(model: str, img_b64: str, goal: str, questions: dict) -> tuple[dict, float]:
    from google import genai

    client = genai.Client(http_options={"api_version": "v1beta", "timeout": 30000})
    t0 = time.perf_counter()
    res = client.decisions.create(
        model=model,
        input=[
            {"type": "text", "text": f"Goal: {goal}\n"},
            {"type": "image", "data": img_b64, "mime_type": "image/jpeg"},
        ],
        questions=questions,
    )
    dt_ms = (time.perf_counter() - t0) * 1000.0
    answers = {}
    for k, ans in res.answers.items():
        answers[k] = {
            "choice": str(getattr(ans, "choice", "")),
            "confidence": float(getattr(ans, "confidence", 0.0) or 0.0),
            "probabilities": dict(getattr(ans, "probabilities", None) or {}),
        }
    return {"answers": answers}, dt_ms


def main() -> None:
    ap = argparse.ArgumentParser(description="Benchmark 26-bin Zero-Box XY grounding accuracy & latency.")
    ap.add_argument("--backend", choices=["systemone", "gemini-decision-2", "gemini-decision-1"], required=True)
    ap.add_argument("--endpoint", default="http://127.0.0.1:18923/v1/systemone", help="SystemOne HTTP endpoint")
    ap.add_argument("--model", default="d1-2b", help="Model name for systemone backend")
    ap.add_argument("--image", required=True, help="Path to UI screenshot")
    ap.add_argument("--goal", required=True, help="Target element description / user goal")
    ap.add_argument("--gt", default="", help="Optional ground-truth pixel coordinates 'X,Y'")
    ap.add_argument("--n-bins", type=int, default=26, help="Number of discrete bins (default: 26)")
    args = ap.parse_args()

    img_path = Path(args.image)
    raw = img_path.read_bytes()
    with Image.open(img_path) as im:
        w, h = im.size
    img_b64 = base64.b64encode(raw).decode("ascii")

    questions = {
        "action": {
            "type": "choice",
            "instructions": "Choose the best next UI action to achieve the Goal.",
            "criteria": {
                "tap": "Tap a specific UI element visible on screen",
                "scroll_up": "Swipe up to scroll down the page",
                "scroll_down": "Swipe down to scroll up the page",
                "back": "Go back to previous page",
                "done": "Goal is already completed",
            },
        },
        "y": {
            "type": "choice",
            "instructions": f"Locate vertical Y (000=top, 1000=bottom) of target to tap for: {args.goal}",
            "criteria": build_axis_criteria("y", args.n_bins),
        },
        "x": {
            "type": "choice",
            "instructions": f"Locate horizontal X (000=left, 1000=right) of target to tap for: {args.goal}",
            "criteria": build_axis_criteria("x", args.n_bins),
        },
    }

    if args.backend == "systemone":
        res, ms = call_systemone(args.endpoint, args.model, img_b64, args.goal, questions)
    else:
        res, ms = call_gemini_decision(args.backend, img_b64, args.goal, questions)

    act = res["answers"]["action"]
    yp = extract_bin_probs(res["answers"]["y"].get("probabilities"), "y", args.n_bins)
    xp = extract_bin_probs(res["answers"]["x"].get("probabilities"), "x", args.n_bins)
    yn, ya, yb, yc = nbr3_coord(yp, args.n_bins)
    xn, xa, xb, xc = nbr3_coord(xp, args.n_bins)

    arg_px = (round(xa * w), round(ya * h))
    nbr_px = (round(xn * w), round(yn * h))

    out = {
        "backend": args.backend,
        "image_size": [w, h],
        "latency_ms": round(ms, 1),
        "action": act.get("choice"),
        "action_conf": round(float(act.get("confidence", 0.0)), 4),
        "bins": [xb, yb],
        "axis_conf": [round(xc, 4), round(yc, 4)],
        "argmax_px": list(arg_px),
        "nbr3_px": list(nbr_px),
    }

    if args.gt:
        gx, gy = (int(v.strip()) for v in args.gt.split(",", 1))
        out["gt_px"] = [gx, gy]
        out["err_argmax_px"] = round(math.hypot(arg_px[0] - gx, arg_px[1] - gy), 1)
        out["err_nbr3_px"] = round(math.hypot(nbr_px[0] - gx, nbr_px[1] - gy), 1)

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
