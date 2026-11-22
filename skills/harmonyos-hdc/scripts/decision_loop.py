#!/usr/bin/env python3
"""
External Multi-Backend Closed-Loop Driver for HDC-Claw.

Lives outside the core `hdc-claw` package (which stays 100% model-agnostic)
and connects via `HdcController` over the shared daemon session.

Supported decision backends (`--backend auto|systemone|lmstudio|gemini`):
  1. `systemone`: Local llama.cpp `/v1/systemone` endpoint (e.g. LM Studio's
     `ggml-org/vllm-d3-flash-GGUF` decision model; zero cloud keys needed).
  2. `lmstudio`: OpenAI-compatible `/v1/chat/completions` VLM endpoint
     (default `http://127.0.0.1:1234/v1`).
  3. `gemini`: Google `gemini-decision-1` (`pip install google-genai`, `GEMINI_API_KEY`).
"""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse
import urllib.error
import urllib.request

import numpy as np
from PIL import Image

from hdc_claw import HdcController


def _load_extra_actions(raw: str | list | None) -> list[dict[str, Any]]:
    if not raw:
        return []
    if isinstance(raw, list):
        data = raw
    else:
        p = Path(raw)
        text = p.read_text(encoding="utf-8") if p.exists() and p.is_file() else raw
        data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError("--extra-actions must be a JSON list of {name, when, step} objects.")
    out = []
    for item in data:
        if not isinstance(item, dict) or not item.get("name") or not item.get("step"):
            raise ValueError(f"Invalid extra action entry: {item!r}")
        out.append(
            {
                "name": str(item["name"]).strip(),
                "when": str(item.get("when") or f"Trigger custom action {item['name']}").strip(),
                "step": item["step"],
            }
        )
    return out


def _render_template(obj: Any, variables: dict[str, Any]) -> Any:
    if isinstance(obj, str):
        # Support exact numeric expression placeholders like "{int(pw * 0.82)}" or "{box_id}"
        if obj.startswith("{") and obj.endswith("}") and obj.count("{") == 1:
            expr = obj[1:-1].strip()
            if "__" in expr or "." in expr:
                raise ValueError(f"Unsafe template expression: {obj!r}")
            safe_ns = {**variables, "int": int, "round": round}
            return eval(expr, {"__builtins__": {}}, safe_ns)
        return obj.format(**variables)
    if isinstance(obj, list):
        return [_render_template(x, variables) for x in obj]
    if isinstance(obj, dict):
        return {k: _render_template(v, variables) for k, v in obj.items()}
    return obj


def _image_mad(path_a: str, path_b: str) -> float:
    a = np.asarray(Image.open(path_a).convert("L").resize((120, 260)), dtype=np.int16)
    b = np.asarray(Image.open(path_b).convert("L").resize((120, 260)), dtype=np.int16)
    return float(np.abs(a - b).mean())


def _prioritize_targets(targets: list[dict[str, Any]], limit: int = 120) -> list[dict[str, Any]]:
    """Keep labeled/editable targets and a bounded number of UIED boxes."""
    if len(targets) <= limit:
        return targets
    labeled = [
        t for t in targets
        if t.get("text") or str(t.get("type") or "") in ("TextInput", "TextArea", "SearchField", "Search", "Button")
    ]
    seen_ids = {t["id"] for t in labeled}
    rest = [t for t in targets if t["id"] not in seen_ids]
    selected = labeled[:limit] + rest[: max(0, limit - len(labeled))]
    return sorted(selected, key=lambda item: int(item.get("id", 0)))


def _is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _http_opener_for(url: str) -> urllib.request.OpenerDirector:
    if _is_loopback_url(url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _http_json(
    url: str,
    payload: dict[str, Any] | None = None,
    timeout_sec: float = 30.0,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    opener = _http_opener_for(url)
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST" if data is not None else "GET")
    try:
        with opener.open(req, timeout=max(1.0, timeout_sec)) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"HTTP {err.code} from {url}: {body[:400]}") from err


def _extract_images_and_state(input_val: Any) -> tuple[list[str], str]:
    """Convert Gemini-style `input` blocks into `(image_data_urls, state_text)`."""
    if isinstance(input_val, str):
        return [], input_val
    images: list[str] = []
    texts: list[str] = []
    if isinstance(input_val, list):
        for blk in input_val:
            if not isinstance(blk, dict):
                texts.append(str(blk))
                continue
            btype = blk.get("type")
            if btype == "image" and blk.get("data"):
                mime = blk.get("mime_type") or "image/jpeg"
                images.append(f"data:{mime};base64,{blk['data']}")
            elif btype == "text" and blk.get("text"):
                texts.append(str(blk["text"]))
    return images, "\n".join(texts)


class SystemOneDecisionClient:
    """Adapter exposing `.decisions.create(...)` over a local llama.cpp `/v1/systemone` endpoint."""

    supports_resolution = False

    def __init__(self, endpoint_url: str = "http://127.0.0.1:8899/v1/systemone", model: str = "vllm-d3-flash", timeout_ms: int = 45000):
        base = endpoint_url.rstrip("/")
        if not base.endswith("/v1/systemone"):
            base = base[:-3] + "/v1/systemone" if base.endswith("/v1") else base + "/v1/systemone"
        self.endpoint_url = base
        self.model = model
        self.timeout_sec = max(2.0, timeout_ms / 1000.0)
        self.decisions = self

    def create(self, model: str | None = None, input: Any = "", questions: dict[str, Any] | None = None) -> Any:
        images, state_text = _extract_images_and_state(input)
        q_dict = dict(questions or {})
        use_model = model if (model and model != "gemini-decision-1") else self.model
        payload: dict[str, Any] = {
            "model": use_model,
            "state": state_text or "state",
            "questions": q_dict,
        }
        if images:
            payload["images"] = images
        raw = _http_json(self.endpoint_url, payload=payload, timeout_sec=self.timeout_sec)
        if "error" in raw:
            raise RuntimeError(f"SystemOne error from {self.endpoint_url}: {raw['error']}")
        raw_answers = raw.get("answers") or {}
        answers = {}
        for k, v in raw_answers.items():
            if not isinstance(v, dict):
                answers[k] = SimpleNamespace(type="choice", choice=str(v), confidence=1.0, probabilities={})
                continue
            item = dict(v)
            if "confidence" not in item:
                if "noul" in item:
                    p = float(item["noul"])
                    item["confidence"] = max(p, 1.0 - p)
                elif isinstance(item.get("probabilities"), dict) and item["probabilities"]:
                    item["confidence"] = max(float(x) for x in item["probabilities"].values())
                else:
                    item["confidence"] = 1.0
            answers[k] = SimpleNamespace(**item)
        return SimpleNamespace(answers=answers, usage=raw.get("usage"))


class OpenAICompatDecisionClient:
    """Adapter exposing `.decisions.create(...)` over OpenAI-compatible `/v1/chat/completions` VLMs (LM Studio, etc.)."""

    supports_resolution = False

    def __init__(self, base_url: str = "http://127.0.0.1:1234/v1", model: str = "", timeout_ms: int = 45000, api_key: str = ""):
        base = base_url.rstrip("/")
        self.endpoint_url = base if base.endswith("/chat/completions") else (
            f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        )
        self.model = model
        self.timeout_sec = max(2.0, timeout_ms / 1000.0)
        self.api_key = api_key
        self.decisions = self

    def create(self, model: str | None = None, input: Any = "", questions: dict[str, Any] | None = None) -> Any:
        images, state_text = _extract_images_and_state(input)
        q_dict = dict(questions or {})
        use_model = model if (model and model != "gemini-decision-1") else self.model

        # Build concise schema instructions + JSON schema for structured choice outputs
        q_lines: list[str] = []
        props: dict[str, Any] = {}
        required: list[str] = []
        for qk, qspec in q_dict.items():
            qtype = qspec.get("type", "choice")
            instr = qspec.get("instructions", "")
            crit = qspec.get("criteria") or {}
            if qtype == "choice" and isinstance(crit, dict) and crit:
                opts = list(crit.keys())
                props[qk] = {"type": "string", "enum": opts}
                crit_preview = ", ".join(f"{k}={v}" for k, v in list(crit.items())[:20])
                if len(crit) > 20:
                    crit_preview += f", ... ({len(crit)} total options matching image boxes)"
                q_lines.append(f"- {qk} (one of {opts[0]}..{opts[-1]}): {instr} | {crit_preview}")
            elif qtype == "noul":
                props[qk] = {"type": "number"}
                q_lines.append(f"- {qk} (0.0..1.0): {instr}")
            else:
                props[qk] = {"type": "string"}
                q_lines.append(f"- {qk}: {instr}")
            required.append(qk)
        props["confidence"] = {"type": "number"}
        required.append("confidence")

        full_text = (
            f"{state_text}\n\n[OUTPUT_QUESTIONS]\nAnswer EVERY key strictly as valid JSON matching the schema:\n"
            + "\n".join(q_lines)
        )
        content: list[dict[str, Any]] = [{"type": "image_url", "image_url": {"url": u}} for u in images]
        content.append({"type": "text", "text": full_text})

        payload: dict[str, Any] = {
            "model": use_model,
            "temperature": 0.0,
            "max_tokens": 512,
            "messages": [{"role": "user", "content": content}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "hdc_decision",
                    "strict": True,
                    "schema": {"type": "object", "properties": props, "required": required, "additionalProperties": False},
                },
            },
        }
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
        raw = _http_json(self.endpoint_url, payload=payload, timeout_sec=self.timeout_sec, headers=headers)
        msg_text = str(((raw.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        msg_text = re.sub(r"<think>.*?</think>", "", msg_text, flags=re.DOTALL).strip()
        m = re.search(r"\{.*\}", msg_text, flags=re.DOTALL)
        parsed = json.loads(m.group(0) if m else msg_text)
        conf = float(parsed.get("confidence", 0.85) or 0.85)
        answers = {}
        for qk, qspec in q_dict.items():
            qtype = qspec.get("type", "choice")
            val = parsed.get(qk)
            if qtype == "noul":
                p = float(val if val is not None else 0.5)
                answers[qk] = SimpleNamespace(type="noul", noul=p, confidence=max(p, 1.0 - p))
            else:
                crit = qspec.get("criteria") or {}
                choice = str(val or (next(iter(crit), "none") if isinstance(crit, dict) else ""))
                answers[qk] = SimpleNamespace(type="choice", choice=choice, confidence=conf, probabilities={choice: conf})
        return SimpleNamespace(answers=answers, usage=raw.get("usage"))


def _probe_http_json(url: str, timeout_sec: float = 1.5) -> dict[str, Any] | None:
    try:
        return _http_json(url, payload=None, timeout_sec=timeout_sec)
    except Exception:
        return None


def _find_lmstudio_d3_assets() -> dict[str, Path] | None:
    """Locate LM Studio's downloaded `vllm-d3-flash` GGUF + mmproj + bundled `llama-server.exe`."""
    home = Path.home()
    models_root = home / ".lmstudio" / "models"
    backends_root = home / ".lmstudio" / "extensions" / "backends"
    if not models_root.exists() or not backends_root.exists():
        return None

    model_gguf: Path | None = None
    mmproj_gguf: Path | None = None
    for p in sorted(models_root.rglob("*.gguf")):
        low = p.name.lower()
        if "d3" in low and "flash" in low:
            if "mmproj" in low:
                mmproj_gguf = p
            else:
                model_gguf = p
    if not model_gguf:
        return None

    if not mmproj_gguf:
        for p in sorted(model_gguf.parent.glob("*mmproj*.gguf")):
            mmproj_gguf = p
            break

    server_exe: Path | None = None
    for d in sorted(backends_root.glob("llama.cpp-*"), reverse=True):
        cand = d / ("llama-server.exe" if os.name == "nt" else "llama-server")
        if cand.exists():
            server_exe = cand
            break
    if not server_exe:
        return None

    vendor_dirs = [str(d) for d in sorted((backends_root / "vendor").glob("*cuda*"))] if (backends_root / "vendor").exists() else []
    return {
        "model": model_gguf,
        "mmproj": mmproj_gguf or Path(),
        "server_exe": server_exe,
        "vendor_dirs": Path(os.pathsep.join(vendor_dirs)) if vendor_dirs else Path(),
    }


def _ensure_local_systemone_server(systemone_url: str, auto_start: bool = True) -> str:
    """Verify or auto-launch `llama-server` for LM Studio's `vllm-d3-flash` `/v1/systemone`."""
    parsed = urlparse(systemone_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8899
    health_url = f"{parsed.scheme or 'http'}://{host}:{port}/health"
    if _probe_http_json(health_url, timeout_sec=1.5):
        return systemone_url

    if not auto_start or not _is_loopback_url(systemone_url):
        raise SystemExit(
            f"SystemOne endpoint {health_url} is not reachable. Start llama-server for vllm-d3-flash or pass --backend lmstudio / gemini."
        )

    assets = _find_lmstudio_d3_assets()
    if not assets:
        raise SystemExit(
            f"SystemOne endpoint {health_url} is not running and no local vllm-d3-flash GGUF was found under ~/.lmstudio/models."
        )

    # Free VRAM first if LM Studio GUI currently holds vllm-d3-flash on port 1234
    lms_models = _probe_http_json("http://127.0.0.1:1234/api/v0/models", timeout_sec=1.5)
    if lms_models and any(
        "d3" in str(m.get("id", "")).lower() and m.get("state") == "loaded"
        for m in (lms_models.get("data") or [])
    ):
        lms_exe = Path.home() / ".lmstudio" / "bin" / ("lms.exe" if os.name == "nt" else "lms")
        if lms_exe.exists():
            subprocess.run([str(lms_exe), "unload", "--all"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)

    cmd = [
        str(assets["server_exe"]),
        "-m", str(assets["model"]),
        "--host", host,
        "--port", str(port),
        "-np", "1",
        "-c", "8192",
        "-b", "6144",
        "-ub", "6144",
        "--image-min-tokens", "1024",
        "-ngl", "99",
    ]
    if str(assets["mmproj"]):
        cmd.extend(["--mmproj", str(assets["mmproj"])])

    env = os.environ.copy()
    extra_paths = [str(assets["server_exe"].parent)]
    if str(assets["vendor_dirs"]):
        extra_paths.insert(0, str(assets["vendor_dirs"]))
    env["PATH"] = os.pathsep.join(extra_paths) + os.pathsep + env.get("PATH", "")

    print(f"[INIT] Launching local SystemOne server on {host}:{port} for {assets['model'].name}...")
    popen_kw: dict[str, Any] = {
        "env": env,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kw["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(cmd, **popen_kw)

    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline:
        if _probe_http_json(health_url, timeout_sec=1.5):
            return systemone_url
        time.sleep(0.75)
    raise SystemExit(f"Timed out waiting for local SystemOne server on {health_url}.")


def _create_decision_client(
    backend: str,
    model: str,
    base_url: str,
    systemone_url: str,
    timeout_ms: int,
    auto_start: bool = True,
) -> tuple[str, Any, str]:
    """Resolve and warm up the selected decision backend (`gemini`, `systemone`, or `lmstudio`)."""
    req_backend = (backend or "auto").lower()
    sys_url = systemone_url or os.environ.get("SYSTEMONE_URL") or "http://127.0.0.1:8899/v1/systemone"
    lms_url = base_url or os.environ.get("LMSTUDIO_URL") or "http://127.0.0.1:1234/v1"

    chosen = req_backend
    if req_backend == "auto":
        parsed_sys = urlparse(sys_url)
        sys_health = f"{parsed_sys.scheme or 'http'}://{parsed_sys.hostname or '127.0.0.1'}:{parsed_sys.port or 8899}/health"
        if os.environ.get("SYSTEMONE_URL") or _probe_http_json(sys_health, timeout_sec=1.0):
            chosen = "systemone"
        elif base_url or os.environ.get("LMSTUDIO_URL"):
            chosen = "lmstudio"
        elif os.environ.get("GEMINI_API_KEY"):
            chosen = "gemini"
        else:
            lms_v0 = _probe_http_json("http://127.0.0.1:1234/api/v0/models", timeout_sec=1.5)
            loaded_vlms = [
                m for m in ((lms_v0 or {}).get("data") or [])
                if m.get("type") == "vlm" and m.get("state") == "loaded"
            ]
            if loaded_vlms and not any("d3" in str(m.get("id", "")).lower() for m in loaded_vlms):
                chosen = "lmstudio"
            elif _find_lmstudio_d3_assets():
                chosen = "systemone"
            elif lms_v0:
                chosen = "lmstudio"
            else:
                chosen = "gemini"

    if chosen == "systemone":
        _ensure_local_systemone_server(sys_url, auto_start=auto_start)
        eff_timeout = timeout_ms if timeout_ms > 0 else 45000
        use_model = model or os.environ.get("HDC_DECISION_MODEL") or "vllm-d3-flash"
        client = SystemOneDecisionClient(endpoint_url=sys_url, model=use_model, timeout_ms=eff_timeout)
        return "systemone", client, use_model

    if chosen == "lmstudio":
        eff_timeout = timeout_ms if timeout_ms > 0 else 45000
        use_model = model or os.environ.get("HDC_DECISION_MODEL")
        if not use_model:
            v0 = _probe_http_json(lms_url.rstrip("/").replace("/v1", "") + "/api/v0/models", timeout_sec=1.5)
            models = (v0 or {}).get("data") or []
            # If LM Studio only has a vllm-d3 decision model (no /v1/chat/completions support), promote to systemone
            if models and all("d3" in str(m.get("id", "")).lower() for m in models if m.get("type") == "vlm"):
                if _find_lmstudio_d3_assets():
                    _ensure_local_systemone_server(sys_url, auto_start=auto_start)
                    return "systemone", SystemOneDecisionClient(endpoint_url=sys_url, model="vllm-d3-flash", timeout_ms=eff_timeout), "vllm-d3-flash"
            loaded = next((m["id"] for m in models if m.get("type") == "vlm" and m.get("state") == "loaded"), None)
            any_vlm = next((m["id"] for m in models if m.get("type") == "vlm"), None)
            use_model = loaded or any_vlm or "default"
        client = OpenAICompatDecisionClient(
            base_url=lms_url, model=use_model, timeout_ms=eff_timeout, api_key=os.environ.get("OPENAI_API_KEY", "")
        )
        return "lmstudio", client, use_model

    try:
        from google import genai
    except ImportError as exc:
        raise SystemExit("Install google-genai to use Gemini backend: pip install google-genai (or use --backend systemone/lmstudio)") from exc
    eff_timeout = timeout_ms if timeout_ms > 0 else 12000
    use_model = model or os.environ.get("HDC_DECISION_MODEL") or "gemini-decision-1"
    client = genai.Client(http_options={"api_version": "v1beta", "timeout": max(1000, int(eff_timeout))})
    return "gemini", client, use_model


def _decisions_create_with_retry(client: Any, **kwargs: Any) -> tuple[Any, float]:
    """Call `client.decisions.create` with 1 fast retry on timeout or transient network reset."""
    t0 = time.perf_counter()
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            res = client.decisions.create(**kwargs)
            return res, (time.perf_counter() - t0) * 1000.0
        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            transient = isinstance(exc, TimeoutError) or any(
                k in msg for k in ("timeout", "timed out", "unexpected_eof", "connect", "reset", "temporarily")
            )
            if attempt == 0 and transient:
                time.sleep(0.25)
                continue
            raise
    raise last_exc  # pragma: no cover


def _ask_decision(
    client: Any,
    obs: dict[str, Any],
    goal: str,
    input_text: str,
    completed: list[str],
    failed_notes: list[str],
    scene_changed: bool,
    forbid_terms: list[str],
    extra_actions: list[dict[str, Any]],
    safe_handoff: bool,
    resolution: str = "medium",
) -> tuple[Any, float]:
    orig_path = obs["screenshot_path"]
    ann_path = obs.get("annotated_path") or orig_path
    with open(orig_path, "rb") as f:
        b64_orig = base64.b64encode(f.read()).decode("utf-8")
    has_dual_img = bool(ann_path and ann_path != orig_path and Path(ann_path).exists())
    b64_ann = ""
    if has_dual_img:
        with open(ann_path, "rb") as f:
            b64_ann = base64.b64encode(f.read()).decode("utf-8")

    app_info = obs.get("app") or {}
    targets = _prioritize_targets(obs.get("targets") or [], limit=120)

    ctx_lines = [
        f"[GOAL] {goal}",
        f"[CURRENT_APP] {app_info.get('bundle') or 'unknown'} {app_info.get('page') or ''}",
        f"[SCENE_CHANGED] {scene_changed}",
        f"[INPUT_PARAMS] {input_text if input_text else '(none)'}",
        f"[FORBID_TARGETS] {', '.join(forbid_terms) if forbid_terms else '(none)'}",
        "[COMPLETED_STEPS]",
    ]
    ctx_lines.extend([f"  {s}" for s in completed[-5:]] if completed else ["  (none yet)"])
    if failed_notes:
        ctx_lines.append("[AVOID_FAILED]")
        ctx_lines.extend([f"  - {n}" for n in failed_notes[-4:]])
    img_rule = (
        "  - Image 1 is the clean original screen (read tiny prices/icons/text without box occlusion); "
        "Image 2 overlays non-overlapping #1..#N multi-color candidate boxes (`G_adaptive_clean`)."
        if has_dual_img
        else "  - Image shows numbered #1..#N multi-color candidate boxes (`G_adaptive_clean`)."
    )
    ctx_lines.extend(
        [
            "[RULES]",
            img_rule,
            "  - Pick the tightest box directly on the interactive control (e.g., the specific toggle switch, checkbox, small icon, or button) rather than an enclosing row/card container.",
            "  - Judge ONLY the immediate next single action visible on THIS screen.",
            "  - Choose goal_reached ONLY when the requested target answer/view is ALREADY clearly visible.",
            "  - Choose wait_loading if a skeleton/spinner is loading (especially when top search bar already shows [INPUT_PARAMS]); do NOT re-tap the search bar while results load.",
            "  - If top search pill contains unrelated stale text and results do NOT match [GOAL], tap its clear (×) or back (<) box instead of scrolling down.",
            "  - Choose blocked_by_popup and target its close button if an overlay blocks the task.",
            "  - Prefer ready_to_act whenever ANY visible button/tab/card on THIS screen advances [GOAL]; do NOT scroll past an actionable card.",
            "  - Choose need_scroll_down / need_scroll_up / need_go_back ONLY when no visible box on THIS screen advances [GOAL].",
        ]
    )

    box_criteria: dict[str, str] = {}
    for t in targets:
        lbl = f" ({t['text']})" if t.get("text") else ""
        box_criteria[f"#{t['id']}"] = f"Numbered box #{t['id']}{lbl}"
    box_criteria["none"] = "No box on this screen matches the next step"
    if len(box_criteria) < 2:
        box_criteria["wait"] = "Screen is blank/loading; wait before acting"

    state_criteria = {
        "ready_to_act": "Page rendered and a visible box (or custom action) on THIS screen advances [GOAL]",
        "wait_loading": "Splash logo, spinner, skeleton, or blank transition page is still loading",
        "blocked_by_popup": "A modal/ad/permission/promo popup blocks the flow and must be closed",
        "need_scroll_down": "No visible box advances [GOAL] and target is further down in this scrollable view",
        "need_scroll_up": "Need to scroll up to return above recommendations or find earlier content",
        "need_go_back": "On an unintended dead-end subpage with NO top search bar or useful nav; press Back (if a top search bar IS visible and you want to search, act on the search bar instead of going back)",
        "goal_reached": "[GOAL] is ALREADY achieved and clearly visible on this screen",
        "need_brain_help": "Blocked by lockscreen/login/captcha/payment wall or completely stuck",
    }
    for ea in extra_actions:
        state_criteria[ea["name"]] = ea["when"]

    questions: dict[str, Any] = {
        "screen_state": {
            "type": "choice",
            "instructions": "Immediate next state/action relative to [GOAL]?",
            "criteria": state_criteria,
        },
        "target_box": {
            "type": "choice",
            "instructions": "Which tightest numbered box #i directly activates the next step (if tapping/typing/custom action)?",
            "criteria": box_criteria,
        },
    }
    if input_text:
        questions["interaction_mode"] = {
            "type": "choice",
            "instructions": "If tapping target_box, is text injection of [INPUT_PARAMS] needed?",
            "criteria": {
                "tap": "Regular single tap (icons, × clear buttons, back arrows, tabs, buttons, cards, search trigger if results already loading)",
                "tap_and_type": "ONLY when target_box itself is a wide editable text/search bar ready to receive [INPUT_PARAMS]",
            },
        }
    if safe_handoff:
        questions["action_risk"] = {
            "type": "choice",
            "instructions": "Does tapping target_box trigger an irreversible external commit (payment, checkout, confirm receipt, delete, unbind)?",
            "criteria": {
                "safe": "Read-only navigation, search, expand, close popup, or benign intermediate step",
                "irreversible_commit": "Money payment, checkout, confirm receipt, delete data, permission/unbind, or final irreversible submit",
            },
        }

    input_blocks: list[dict[str, Any]] = [
        {"type": "image", "data": b64_orig, "mime_type": "image/jpeg", "resolution": resolution},
    ]
    if has_dual_img:
        input_blocks.append(
            {"type": "image", "data": b64_ann, "mime_type": "image/jpeg", "resolution": resolution}
        )
    input_blocks.append({"type": "text", "text": "\n".join(ctx_lines)})

    return _decisions_create_with_retry(
        client,
        model=getattr(client, "model", "gemini-decision-1"),
        input=input_blocks,
        questions=questions,
    )


def _decide_with_fallback(
    ctrl: HdcController,
    client: Any,
    obs: dict[str, Any],
    goal: str,
    input_text: str,
    completed: list[str],
    failed_notes: list[str],
    scene_changed: bool,
    forbid_terms: list[str],
    extra_actions: list[dict[str, Any]],
    safe_handoff: bool,
    preset: str,
    out_dir: Path,
    step_idx: int,
    conf_threshold: float = 0.45,
    recheck_threshold: float = 0.35,
) -> tuple[dict[str, Any], Any, float, int]:
    res, dec_ms = _ask_decision(
        client, obs, goal, input_text, completed, failed_notes,
        scene_changed, forbid_terms, extra_actions, safe_handoff, "medium",
    )
    calls = 1
    st, tb = res.answers["screen_state"], res.answers["target_box"]
    extra_names = {ea["name"] for ea in extra_actions}

    # If native dumpLayout missed the box, re-ground LOCALLY using pure-OpenCV UIED (0 HDC calls)
    if (
        not obs.get("used_uied")
        and not obs.get("used_yolo")
        and (st.choice in ("ready_to_act", "blocked_by_popup") or st.choice in extra_names)
        and (tb.choice == "none" or tb.confidence < conf_threshold)
    ):
        obs = ctrl.reground(obs, ground="uied", out_dir=out_dir, step_idx=step_idx)
        res, dec2_ms = _ask_decision(
            client, obs, goal, input_text, completed, failed_notes,
            scene_changed, forbid_terms, extra_actions, safe_handoff, "medium",
        )
        dec_ms += dec2_ms
        calls += 1
        st, tb = res.answers["screen_state"], res.answers["target_box"]
        print(f"  [AUTO-UIED local] boxes={obs['box_count']} state={st.choice}({st.confidence:.2f}) box={tb.choice}({tb.confidence:.2f})")

    # Re-check once at high resolution only when backend supports resolution scaling and confidence is truly low
    need_hi = getattr(client, "supports_resolution", True) and (
        ((st.choice in ("ready_to_act", "blocked_by_popup") or st.choice in extra_names) and tb.confidence < recheck_threshold)
        or (st.choice == "goal_reached" and st.confidence < 0.50)
    )
    if need_hi:
        res, dec_hi_ms = _ask_decision(
            client, obs, goal, input_text, completed, failed_notes,
            scene_changed, forbid_terms, extra_actions, safe_handoff, "high",
        )
        dec_ms += dec_hi_ms
        calls += 1
        st, tb = res.answers["screen_state"], res.answers["target_box"]
        print(f"  [RECHECK high] state={st.choice}({st.confidence:.2f}) box={tb.choice}({tb.confidence:.2f})")

    return obs, res, dec_ms, calls


def _execute_decision_task(
    ctrl: HdcController,
    client: Any,
    task: dict[str, Any],
    run_root: Path,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run one stage intent to terminal status (`goal_reached`, `handoff`, `stopped`, or `max_steps`)."""
    run_root.mkdir(parents=True, exist_ok=True)
    kind = str(task.get("kind") or "decision").lower()

    if kind == "step":
        step_spec = dict(task.get("step") or {})
        observe_after = bool(task.get("observe_after", True))
        res = ctrl.step(
            step_spec,
            observe_after=observe_after,
            preset=str(task.get("preset") or "fast"),
            ground=str(task.get("ground") or "auto"),
            out_dir=run_root,
            step_idx=1,
        )
        obs = res.get("observation") or {}
        return {
            "status": "goal_reached" if res.get("status") == "ok" else str(res.get("status", "stopped")),
            "reason": res.get("summary", "") or str(res.get("status", "ok")),
            "steps_executed": 1,
            "final_screen": obs.get("screenshot_path", ""),
            "annotated_path": obs.get("annotated_path", ""),
            "readable_texts": (obs.get("readable_texts") or [])[:30],
            "trace_path": "",
        }

    goal = str(task.get("goal") or "").strip()
    if not goal:
        raise ValueError("Decision task must provide non-empty 'goal'.")
    input_text = str(task.get("input_text") or "")
    app = str(task.get("app") or "")
    ability = str(task.get("ability") or "")
    preset = str(task.get("preset") or "fast")
    ground_mode = str(task.get("ground") or "auto")
    max_steps = int(task.get("max_steps") or 8)
    forbid_terms = list(task.get("forbid") or [])
    extra_actions = _load_extra_actions(task.get("extra_actions"))
    extra_map = {ea["name"]: ea for ea in extra_actions}
    safe_handoff = bool(task.get("safe_handoff", True))

    completed: list[str] = []
    failed_notes: list[str] = []
    trace: list[dict[str, Any]] = []
    prev_screen: str | None = None
    no_change_streak = 0
    blank_streak = 0

    terminal_status = "max_steps"
    terminal_reason = f"Reached max_steps ({max_steps})"
    final_obs: dict[str, Any] = {}

    obs: dict[str, Any] | None = None
    if app and not dry_run:
        l_res = ctrl.step(
            {"action": "launch", "app": app, "ability": ability or None, "wait_after": 1.6},
            observe_after=True,
            preset=preset,
            ground=ground_mode,
            out_dir=run_root,
            step_idx=1,
        )
        obs = l_res.get("observation")
        completed.append(f"0. {l_res['summary']} ({l_res['elapsed_ms']:.0f}ms)")
        print(f"[STEP 0] {completed[-1]}")

    for step_idx in range(1, max_steps + 1):
        if obs is None:
            obs = ctrl.observe(preset=preset, ground=ground_mode, out_dir=run_root, step_idx=step_idx)
        final_obs = obs
        screen_path = obs["screenshot_path"]

        scene_changed = True if prev_screen is None else (_image_mad(prev_screen, screen_path) > 2.5)
        if prev_screen is not None and not scene_changed:
            no_change_streak += 1
            if completed:
                failed_notes.append(f"Last step ({completed[-1]}) caused NO screen change!")
        else:
            no_change_streak = 0
        prev_screen = screen_path

        if no_change_streak >= 2:
            terminal_status = "stopped"
            terminal_reason = "2 consecutive actions produced no screen change"
            print(f"[STOP @ STEP {step_idx}] {terminal_reason}. Last: {screen_path}")
            break

        if obs["box_count"] == 0:
            blank_streak += 1
            print(f"[STEP {step_idx}] 0 targets; waiting 1.5s ({blank_streak}/3)...")
            if blank_streak >= 3:
                terminal_status = "stopped"
                terminal_reason = "Screen remained blank after 3 waits"
                print(f"[STOP @ STEP {step_idx}] {terminal_reason}: {screen_path}")
                break
            time.sleep(1.5)
            obs = None
            continue
        blank_streak = 0

        obs, res, dec_ms, dec_calls = _decide_with_fallback(
            ctrl, client, obs, goal, input_text, completed, failed_notes,
            scene_changed, forbid_terms, extra_actions, safe_handoff,
            preset, run_root, step_idx,
        )
        final_obs = obs
        st = res.answers["screen_state"]
        tb = res.answers["target_box"]
        im = res.answers.get("interaction_mode")
        im_choice = im.choice if im is not None else "tap"
        im_conf = float(im.confidence) if im is not None else 1.0
        ar = res.answers.get("action_risk")

        step_log: dict[str, Any] = {
            "step": step_idx,
            "app": obs.get("app"),
            "cap_ms": obs["capture_ms"],
            "grounding_ms": obs["grounding_ms"],
            "regrounded": bool(obs.get("regrounded", False)),
            "used_uied": obs["used_uied"],
            "boxes": obs["box_count"],
            "decision_calls": dec_calls,
            "decision_ms": round(dec_ms, 1),
            "screen_state": {"choice": st.choice, "conf": round(st.confidence, 3)},
            "target_box": {"choice": tb.choice, "conf": round(tb.confidence, 3)},
            "interaction_mode": {"choice": im_choice, "conf": round(im_conf, 3)},
            "annotated": obs["annotated_path"],
        }
        if ar is not None:
            step_log["action_risk"] = {"choice": ar.choice, "conf": round(ar.confidence, 3)}
        trace.append(step_log)

        risk_s = f" risk={ar.choice}({ar.confidence:.2f})" if ar is not None else ""
        print(
            f"[STEP {step_idx}] cap={obs['capture_ms']:.0f}ms ground={obs['grounding_ms']:.0f}ms"
            f"(uied={obs['used_uied']},{obs['box_count']}b) dec={dec_ms:.0f}ms/{dec_calls}c "
            f"-> state={st.choice}({st.confidence:.2f}) box={tb.choice}({tb.confidence:.2f}) mode={im_choice}{risk_s}"
        )

        if st.choice == "goal_reached":
            terminal_status = "goal_reached"
            terminal_reason = f"Goal reached at step {step_idx} (conf={st.confidence:.2f})"
            print("\n=== GOAL REACHED ===")
            print(f"Final screen: {obs['screenshot_path']}")
            texts = obs.get("readable_texts") or []
            print(f"Readable UI texts ({len(texts)}):")
            for ln in texts[:30]:
                print(f"  - {ln}")
            break

        if st.choice == "wait_loading" or im_choice == "wait":
            time.sleep(1.5)
            obs = None
            completed.append(f"{step_idx}. wait_loading")
            continue

        if st.choice == "need_brain_help" or (st.choice in ("ready_to_act", "blocked_by_popup") and tb.choice in ("none", "wait")):
            terminal_status = "handoff"
            terminal_reason = f"Brain handoff: state={st.choice} box={tb.choice}"
            print(f"\n[HANDOFF TO BRAIN @ STEP {step_idx}] state={st.choice} box={tb.choice}. Screen: {obs['annotated_path']}")
            break

        if ar is not None and ar.choice == "irreversible_commit" and tb.choice not in ("none", "wait"):
            terminal_status = "handoff"
            terminal_reason = f"Safety handoff: irreversible commit on {tb.choice}"
            print(f"\n[HANDOFF SAFETY @ STEP {step_idx}] Blocked irreversible commit on {tb.choice}. Screen: {obs['annotated_path']}")
            break

        if dry_run:
            terminal_status = "dry_run"
            terminal_reason = f"Dry-run stopped at step {step_idx}"
            print(f"[DRY-RUN] Stopping after step {step_idx}. Inspect {obs['annotated_path']}")
            break

        if st.choice in extra_map:
            pw, ph = obs["size"]
            box_id = int(tb.choice.lstrip("#")) if tb.choice.startswith("#") else None
            tgt = next((t for t in obs["targets"] if t["id"] == box_id), None) if box_id else None
            cx, cy = tgt["center"] if tgt else (pw // 2, ph // 2)
            spec = _render_template(
                extra_map[st.choice]["step"],
                {"box_id": box_id or 0, "cx": cx, "cy": cy, "pw": pw, "ph": ph},
            )
            if forbid_terms:
                spec.setdefault("forbid", forbid_terms)
        elif st.choice in ("need_scroll_down", "need_scroll_up"):
            act = "scroll_down" if st.choice == "need_scroll_down" else "scroll_up"
            spec = {"action": act}
        elif st.choice == "need_go_back":
            stalled_back = any("key Back" in n and "NO screen change" in n for n in failed_notes[-2:])
            if stalled_back and tb.choice.startswith("#"):
                spec = {"action": "tap", "target_id": int(tb.choice.lstrip("#")), "forbid": forbid_terms}
            else:
                spec = {"action": "back"}
        else:
            box_id = int(tb.choice.lstrip("#"))
            spec = {
                "action": "tap_and_type" if (im_choice == "tap_and_type" and input_text) else "tap",
                "target_id": box_id,
                "forbid": forbid_terms,
                "fallback_tap_on_narrow": True,
            }
            if spec["action"] == "tap_and_type":
                spec["text"] = input_text

        exec_res = ctrl.step(
            spec,
            observe_after=True,
            preset=preset,
            ground=ground_mode,
            out_dir=run_root,
            step_idx=step_idx + 1,
        )
        step_log["step_elapsed_ms"] = exec_res.get("elapsed_ms")

        if exec_res.get("status") == "blocked_forbid":
            terminal_status = "handoff"
            terminal_reason = f"Blocked forbid keyword on {tb.choice}"
            print(f"[HANDOFF FORBID @ STEP {step_idx}] {exec_res}")
            break
        completed.append(f"{step_idx}. {exec_res.get('summary', exec_res['action'])}")
        obs = exec_res.get("observation")
        if obs is not None:
            final_obs = obs

    trace_path = run_root / "trace.json"
    trace_path.write_text(json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Trace saved: {trace_path}")

    return {
        "status": terminal_status,
        "reason": terminal_reason,
        "steps_executed": len(trace),
        "final_screen": final_obs.get("screenshot_path", ""),
        "annotated_path": final_obs.get("annotated_path", ""),
        "readable_texts": (final_obs.get("readable_texts") or [])[:30],
        "trace_path": str(trace_path),
    }


_QUEUE_LOCKS_GUARD = threading.Lock()
_QUEUE_THREAD_LOCKS: dict[str, threading.Lock] = {}


@contextmanager
def _queue_lock(queue_path: Path, timeout_sec: float = 5.0):
    """Serialize read-modify-write access to `queue_path` across threads and processes."""
    key = str(queue_path.resolve())
    with _QUEUE_LOCKS_GUARD:
        tlock = _QUEUE_THREAD_LOCKS.setdefault(key, threading.Lock())
    lock_file = queue_path.with_name(f".{queue_path.name}.lock")
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with tlock:
        deadline = time.monotonic() + timeout_sec
        fd: int | None = None
        while True:
            try:
                fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode("ascii", errors="ignore"))
                os.close(fd)
                fd = None
                break
            except FileExistsError:
                try:
                    if time.time() - lock_file.stat().st_mtime > 10.0:
                        lock_file.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    lock_file.unlink(missing_ok=True)
                    continue
                time.sleep(0.01)
        try:
            yield
        finally:
            try:
                lock_file.unlink(missing_ok=True)
            except OSError:
                pass


def append_queue_tasks(queue_path: Path, new_tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Atomically append pending tasks into an active or idle queue file."""
    with _queue_lock(queue_path):
        doc = _load_queue_doc(queue_path)
        for item in new_tasks:
            t = dict(item)
            t.setdefault("status", "pending")
            t.setdefault("on_fail", "pause")
            doc["tasks"].append(t)
        _save_queue_doc(queue_path, doc)
        return doc


def _load_queue_doc(queue_path: Path) -> dict[str, Any]:
    last_exc: Exception | None = None
    for _ in range(10):
        try:
            raw = json.loads(queue_path.read_text(encoding="utf-8"))
            break
        except (PermissionError, json.JSONDecodeError) as exc:
            last_exc = exc
            time.sleep(0.04)
    else:
        raise last_exc  # type: ignore[misc]

    if isinstance(raw, list):
        doc: dict[str, Any] = {"tasks": raw}
    elif isinstance(raw, dict) and isinstance(raw.get("tasks"), list):
        doc = raw
    else:
        raise ValueError("Queue file must be a JSON object with a 'tasks' list or a JSON list of tasks.")
    doc.setdefault("event_seq", 0)
    doc.setdefault("events", [])
    doc.setdefault("queue_status", "idle")
    for idx, item in enumerate(doc["tasks"], 1):
        item.setdefault("id", f"task_{idx}")
        item.setdefault("status", "pending")
        item.setdefault("on_fail", "pause")
    return doc


def _save_queue_doc(queue_path: Path, doc: dict[str, Any]) -> None:
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = queue_path.with_name(f".{queue_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    for attempt in range(12):
        try:
            os.replace(tmp_path, queue_path)
            return
        except PermissionError:
            if attempt == 11:
                raise
            time.sleep(0.04)


def _append_queue_event(doc: dict[str, Any], ev_type: str, **payload: Any) -> dict[str, Any]:
    seq = int(doc.get("event_seq") or 0) + 1
    doc["event_seq"] = seq
    ev = {"seq": seq, "type": ev_type, "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **payload}
    events = list(doc.get("events") or [])
    events.append(ev)
    doc["events"] = events[-200:]
    return ev


def _wait_for_queue_event(
    queue_path: Path,
    on: str = "fail",
    after_seq: int = 0,
    poll_ms: int = 250,
    timeout_sec: float = 0.0,
) -> dict[str, Any]:
    """
    Block until an unconsumed matching event (`seq > after_seq`) or `queue_finished`
    is recorded in `queue_path`, enabling Brain/Cerebellum parallel wakeups.
    """
    mode = (on or "fail").lower()
    deadline = (time.monotonic() + timeout_sec) if timeout_sec > 0 else None
    sleep_s = max(0.02, poll_ms / 1000.0)

    while True:
        if queue_path.exists():
            try:
                doc = _load_queue_doc(queue_path)
            except FileNotFoundError:
                doc = None
            if doc is not None:
                for ev in doc.get("events") or []:
                    seq = int(ev.get("seq") or 0)
                    if seq <= after_seq:
                        continue
                    etype = ev.get("type")
                    matched = (
                        etype == "queue_finished"
                        or (mode == "any" and etype == "task_done")
                        or (mode == "fail" and etype == "task_done" and ev.get("status") != "goal_reached")
                    )
                    if matched:
                        return {
                            "event": ev,
                            "next_seq": seq,
                            "queue_status": doc.get("queue_status", "unknown"),
                            "tasks": [
                                {"id": t.get("id"), "status": t.get("status"), "final_screen": t.get("final_screen", "")}
                                for t in doc.get("tasks") or []
                            ],
                        }
        if deadline is not None and time.monotonic() >= deadline:
            return {"event": {"type": "timeout", "seq": after_seq}, "next_seq": after_seq, "queue_status": "timeout", "tasks": []}
        time.sleep(sleep_s)


def _restore_normal_screen(ctrl: HdcController) -> None:
    try:
        ctrl.step({"action": "shell", "cmd": "power-shell setmode 600; power-shell timeout -r"})
    except Exception:
        pass


def _run_task_queue(
    ctrl: HdcController,
    client: Any,
    queue_path: Path,
    run_root: Path,
    dry_run: bool = False,
    restore_normal: bool = False,
) -> dict[str, Any]:
    """
    Execute pending tasks sequentially while reloading the queue file between tasks
    so an external Brain can append or edit upcoming pending intents cleanly.
    """
    paused_on_fail = False
    with _queue_lock(queue_path):
        init_doc = _load_queue_doc(queue_path)
        init_doc["queue_status"] = "running"
        _save_queue_doc(queue_path, init_doc)

    while True:
        with _queue_lock(queue_path):
            doc = _load_queue_doc(queue_path)
            next_idx = next((i for i, t in enumerate(doc["tasks"]) if t.get("status") == "pending"), None)
            if next_idx is None:
                break

            task = dict(doc["tasks"][next_idx])
            tid = str(task.get("id") or f"task_{next_idx + 1}")
            doc["tasks"][next_idx]["status"] = "running"
            doc["tasks"][next_idx]["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            _save_queue_doc(queue_path, doc)

        print(f"\n[QUEUE >> {tid}] app={task.get('app') or '(current)'} goal={str(task.get('goal') or task.get('kind', 'step'))[:80]}")

        task_dir = run_root / tid
        try:
            outcome = _execute_decision_task(ctrl, client, task, task_dir, dry_run=dry_run)
        except Exception as exc:
            outcome = {
                "status": "error",
                "reason": str(exc),
                "steps_executed": 0,
                "final_screen": "",
                "annotated_path": "",
                "readable_texts": [],
                "trace_path": "",
            }

        # Re-read latest queue under lock before committing outcome so concurrent appends are preserved
        with _queue_lock(queue_path):
            latest_doc = _load_queue_doc(queue_path)
            target_task = next((t for t in latest_doc["tasks"] if t.get("id") == tid), None)
            if target_task is None:
                target_task = latest_doc["tasks"][next_idx]
            target_task["status"] = outcome.get("status", "stopped")
            target_task["reason"] = outcome.get("reason", "")
            target_task["steps_executed"] = outcome.get("steps_executed", 0)
            target_task["final_screen"] = outcome.get("final_screen", "")
            target_task["annotated_path"] = outcome.get("annotated_path", "")
            target_task["readable_texts"] = outcome.get("readable_texts", [])
            target_task["trace_path"] = outcome.get("trace_path", "")
            target_task["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            ev = _append_queue_event(
                latest_doc,
                "task_done",
                id=tid,
                status=target_task["status"],
                reason=target_task["reason"],
                steps_executed=target_task["steps_executed"],
                final_screen=target_task["final_screen"],
                annotated_path=target_task["annotated_path"],
                trace_path=target_task["trace_path"],
            )
            _save_queue_doc(queue_path, latest_doc)

        print(f"[QUEUE << {tid}] seq={ev['seq']} status={outcome['status']} | {outcome['reason']} | screen={outcome['final_screen']}")
        if outcome["status"] != "goal_reached" and str(target_task.get("on_fail", "pause")).lower() != "continue":
            paused_on_fail = True
            print(f"[QUEUE PAUSED @ {tid}] Inspect {queue_path} and edit/append tasks before resuming.")
            break

    with _queue_lock(queue_path):
        final_doc = _load_queue_doc(queue_path)
        if restore_normal or final_doc.get("auto_normal_screen"):
            _restore_normal_screen(ctrl)

        final_doc["queue_status"] = "paused" if paused_on_fail else "idle"
        _append_queue_event(final_doc, "queue_finished", queue_status=final_doc["queue_status"])
        _save_queue_doc(queue_path, final_doc)

    counts: dict[str, int] = {}
    for t in final_doc["tasks"]:
        s = str(t.get("status", "?"))
        counts[s] = counts.get(s, 0) + 1
    print(f"\n=== QUEUE SUMMARY ({queue_path}) === {counts}")
    for t in final_doc["tasks"]:
        print(f"  - {t.get('id')}: status={t.get('status')} steps={t.get('steps_executed', 0)} screen={t.get('final_screen', '')}")
    return final_doc


def main():
    ap = argparse.ArgumentParser(description="External multi-backend decision loop & task-queue runner over HDC-Claw HdcController")
    ap.add_argument("--goal", default="", help="Unconditional sequential stage goal (single-task mode)")
    ap.add_argument("--queue", default="", help="Path to JSON task queue file (multi-task background queue mode)")
    ap.add_argument("--wait-event", default="", help="Zero-LLM queue watcher path: exit immediately when a matching queue event occurs")
    ap.add_argument("--on", choices=["fail", "any"], default="fail", help="Event filter for --wait-event (default: fail)")
    ap.add_argument("--after-seq", type=int, default=0, help="Only match queue events with seq > after_seq")
    ap.add_argument("--poll-ms", type=int, default=250, help="Poll interval in ms for --wait-event (default: 250)")
    ap.add_argument("--wait-timeout-sec", type=float, default=0.0, help="Optional timeout in seconds for --wait-event (0=wait indefinitely)")
    ap.add_argument("--input-text", default="", help="Text to inject when tapping an editable field")
    ap.add_argument("--app", default="", help="Optional app alias/bundle to launch at step 0")
    ap.add_argument("--ability", default="", help="Optional abilityName when launching a bundle")
    ap.add_argument("--host", default=os.environ.get("HDC_HOST", ""))
    ap.add_argument("--port", type=int, default=int(os.environ.get("HDC_PORT", "0")))
    ap.add_argument("--preset", choices=["fast", "hd"], default="fast")
    ap.add_argument("--ground", choices=["auto", "native", "uied", "yolo", "yolo_only", "yolo_uied", "off"], default="auto")
    ap.add_argument("--max-steps", type=int, default=8)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--forbid", nargs="*", default=[], help="Disallow tapping targets containing these substrings")
    ap.add_argument("--extra-actions", default="", help="Inline JSON list or .json path of Brain macro actions")
    ap.add_argument("--safe-handoff", dest="safe_handoff", action="store_true", default=True, help="Default ON: block irreversible commits")
    ap.add_argument("--no-safe-handoff", dest="safe_handoff", action="store_false", help="Allow executing irreversible actions")
    ap.add_argument("--restore-normal", action="store_true", help="Restore power mode 600 / default timeout when queue finishes")
    ap.add_argument(
        "--backend",
        choices=["auto", "systemone", "lmstudio", "gemini"],
        default=os.environ.get("HDC_DECISION_BACKEND", "auto"),
        help="Decision backend: local `/v1/systemone` (`vllm-d3-flash`), LM Studio VLM (`/v1/chat/completions`), Gemini (`gemini-decision-1`), or `auto`",
    )
    ap.add_argument("--model", default=os.environ.get("HDC_DECISION_MODEL", ""), help="Override decision model id (e.g. vllm-d3-flash, gemini-decision-1)")
    ap.add_argument("--base-url", default="", help="OpenAI-compatible VLM base URL (default: http://127.0.0.1:1234/v1)")
    ap.add_argument("--systemone-url", default="", help="Local `/v1/systemone` endpoint URL (default: http://127.0.0.1:8899/v1/systemone)")
    ap.add_argument("--no-auto-start", action="store_true", help="Do not auto-start bundled llama-server for LM Studio vllm-d3-flash GGUF")
    ap.add_argument("--timeout-ms", type=int, default=int(os.environ.get("GEMINI_DECISION_TIMEOUT_MS", "0")), help="Per-request HTTP timeout in ms (0 = 12000ms Gemini / 45000ms local)")
    ap.add_argument("--log-dir", default="", help="Directory for step screenshots and trace.json")
    args = ap.parse_args()

    if args.wait_event:
        res = _wait_for_queue_event(
            Path(args.wait_event).expanduser().resolve(),
            on=args.on,
            after_seq=args.after_seq,
            poll_ms=args.poll_ms,
            timeout_sec=args.wait_timeout_sec,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if not args.queue and not args.goal:
        ap.error("Specify --goal, --queue <tasks.json>, or --wait-event <tasks.json>.")

    run_root = Path(args.log_dir) if args.log_dir else (Path.home() / ".gemini" / f"hdc_decision_{time.strftime('%Y%m%d_%H%M%S')}")
    run_root.mkdir(parents=True, exist_ok=True)

    active_backend, client, model_name = _create_decision_client(
        backend=args.backend,
        model=args.model,
        base_url=args.base_url,
        systemone_url=args.systemone_url,
        timeout_ms=args.timeout_ms,
        auto_start=not args.no_auto_start,
    )
    t_w = time.perf_counter()
    client.decisions.create(model=model_name, input="warmup", questions={"q": {"type": "noul", "instructions": "ok?"}})
    print(f"[INIT] backend={active_backend} model={model_name} warmup={(time.perf_counter()-t_w)*1000:.1f}ms | log_dir={run_root}")

    with HdcController(host=args.host or None, port=args.port or None) as ctrl:
        if args.queue:
            _run_task_queue(
                ctrl,
                client,
                Path(args.queue).expanduser().resolve(),
                run_root,
                dry_run=args.dry_run,
                restore_normal=args.restore_normal,
            )
            return

        single_task = {
            "id": "single",
            "app": args.app,
            "ability": args.ability,
            "goal": args.goal,
            "input_text": args.input_text,
            "max_steps": args.max_steps,
            "preset": args.preset,
            "ground": args.ground,
            "forbid": args.forbid,
            "extra_actions": args.extra_actions,
            "safe_handoff": args.safe_handoff,
        }
        try:
            _execute_decision_task(ctrl, client, single_task, run_root, dry_run=args.dry_run)
        finally:
            if args.restore_normal:
                _restore_normal_screen(ctrl)


if __name__ == "__main__":
    main()
