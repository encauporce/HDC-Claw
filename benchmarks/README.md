# HDC-Claw Benchmarks

Reproducible evaluation scripts for **26-bin Zero-Box XY Grounding** and **Gemini Decision API Latency Profiling**.

## 1. 26-Bin Zero-Box XY Grounding Benchmark (`bench_xy_26bin.py`)

Measures pixel localization error (`argmax` and `nbr3` 3-bin neighborhood interpolation) and end-to-end latency on any mobile UI screenshot.

### Usage

```bash
# Local llama-server /v1/systemone (e.g., LiquidAI/d1-2B-Q8_0 or vllm-d3)
python benchmarks/bench_xy_26bin.py \
  --backend systemone \
  --endpoint http://127.0.0.1:18923/v1/systemone \
  --model d1-2b \
  --image path/to/screen.jpg \
  --goal "Tap the top-right search icon" \
  --gt 599,137

# Cloud Gemini Decisions API (requires GEMINI_API_KEY)
python benchmarks/bench_xy_26bin.py \
  --backend gemini-decision-2 \
  --image path/to/screen.jpg \
  --goal "Tap the top-right search icon" \
  --gt 599,137
```

## 2. Gemini Decision Latency Profiler (`profile_gemini_decision_latency.py`)

Runs a controlled ablation separating network/RTT baseline, multi-question overhead (`1Q` vs `3Q`), image resolution (`32x32` vs `360px` vs original), and multi-frame stacking (`1` vs `3` images).

```bash
# Requires: pip install google-genai Pillow && export GEMINI_API_KEY=...
python benchmarks/profile_gemini_decision_latency.py \
  --model gemini-decision-2 \
  --image path/to/screen.jpg
```
