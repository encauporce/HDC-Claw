#!/usr/bin/env python3
"""Controlled latency ablation for Gemini Decisions API (`gemini-decision-2` / `gemini-decision-1`)."""

from __future__ import annotations

import argparse
import base64
import io
import time
from pathlib import Path
from PIL import Image
from google import genai


def encode_jpeg(img: Image.Image, quality: int = 85) -> tuple[str, int]:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    raw = buf.getvalue()
    return base64.b64encode(raw).decode("ascii"), len(raw)


def fmt_modalities(usage) -> str:
    items = getattr(usage, "input_tokens_by_modality", None) or []
    return ",".join(f"{getattr(x, 'modality', '?')}:{getattr(x, 'tokens', '?')}" for x in items)


def run_probe(client: genai.Client, model: str, label: str, inp, qs: dict, repeats: int = 2) -> None:
    times = []
    in_tok = 0
    mod_s = ""
    for _ in range(repeats):
        t0 = time.perf_counter()
        res = client.decisions.create(model=model, input=inp, questions=qs)
        times.append((time.perf_counter() - t0) * 1000.0)
        usage = getattr(res, "usage", None)
        in_tok = int(getattr(usage, "total_input_tokens", 0) or 0)
        mod_s = fmt_modalities(usage)
    avg = sum(times) / len(times)
    ts = "/".join(f"{t:.0f}" for t in times)
    print(f"[{label:34s}] avg={avg:6.1f}ms ({ts}) | in={in_tok:5d} | {mod_s}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="Profile Gemini Decision API latency breakdown.")
    ap.add_argument("--model", default="gemini-decision-2", help="Gemini decision model ID")
    ap.add_argument("--image", required=True, help="Path to sample UI screenshot")
    ap.add_argument("--repeats", type=int, default=2, help="Repeats per probe")
    args = ap.parse_args()

    raw_bytes = Path(args.image).read_bytes()
    im = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    im_tiny_b64, sz_tiny = encode_jpeg(im.resize((32, 32)), 70)
    im_half_b64, sz_half = encode_jpeg(im.resize((max(64, im.width // 2), max(64, im.height // 2)), Image.Resampling.LANCZOS), 75)
    im_orig_b64, sz_orig = base64.b64encode(raw_bytes).decode("ascii"), len(raw_bytes)

    y_crit = {f"y_{i:02d}": f"Y in [{int(i * 1000 / 26):03d}..{int((i + 1) * 1000 / 26):03d}]/1000 from top" for i in range(26)}
    x_crit = {f"x_{i:02d}": f"X in [{int(i * 1000 / 26):03d}..{int((i + 1) * 1000 / 26):03d}]/1000 from left" for i in range(26)}
    q1 = {
        "action": {
            "type": "choice",
            "instructions": "Choose best next action.",
            "criteria": {"tap": "Tap", "scroll_up": "Scroll up", "back": "Back", "done": "Done"},
        }
    }
    q3 = {
        **q1,
        "y": {"type": "choice", "instructions": "Locate Y of target element", "criteria": y_crit},
        "x": {"type": "choice", "instructions": "Locate X of target element", "criteria": x_crit},
    }

    client = genai.Client(http_options={"api_version": "v1beta", "timeout": 30000})
    client.decisions.create(model=args.model, input="warmup", questions=q1)

    print(f"Model: {args.model} | Image: {im.width}x{im.height} | Bytes: tiny32={sz_tiny}, half={sz_half}, orig={sz_orig}\n")
    run_probe(client, args.model, "1. Text-only (1Q, 4 opts)", "Goal: tap search icon", q1, repeats=max(2, args.repeats))
    run_probe(client, args.model, "2. Text-only (3Q, 4+26+26 opts)", "Goal: tap search icon", q3, repeats=args.repeats)
    run_probe(client, args.model, "3. 32x32 tiny img (1Q)", [{"type": "text", "text": "Goal: tap search"}, {"type": "image", "data": im_tiny_b64, "mime_type": "image/jpeg"}], q1, repeats=args.repeats)
    run_probe(client, args.model, "4. Half-res q75 img (1Q)", [{"type": "text", "text": "Goal: tap search"}, {"type": "image", "data": im_half_b64, "mime_type": "image/jpeg"}], q1, repeats=args.repeats)
    run_probe(client, args.model, "5. Original img (1Q)", [{"type": "text", "text": "Goal: tap search"}, {"type": "image", "data": im_orig_b64, "mime_type": "image/jpeg"}], q1, repeats=args.repeats)
    run_probe(client, args.model, "6. Original img (3Q:Act+Y+X)", [{"type": "text", "text": "Goal: tap search"}, {"type": "image", "data": im_orig_b64, "mime_type": "image/jpeg"}], q3, repeats=args.repeats)
    run_probe(client, args.model, "7. 3x Original imgs (1Q)", [{"type": "image", "data": im_orig_b64, "mime_type": "image/jpeg"}] * 3, q1, repeats=args.repeats)


if __name__ == "__main__":
    main()
