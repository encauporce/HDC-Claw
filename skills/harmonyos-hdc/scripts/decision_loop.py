#!/usr/bin/env python3
"""
External Multi-Backend Closed-Loop Driver for HDC-Claw.

Lives outside the core `hdc-claw` package (which stays 100% model-agnostic)
and connects via `HdcController` over the shared daemon session.

Supported decision backends (`--backend auto|systemone|systemone-kv|lmstudio|gemini`):
  1. `systemone`: Local llama.cpp `/v1/systemone` endpoint (e.g. LM Studio's
     `ggml-org/vllm-d3-flash-GGUF` decision model; zero cloud keys needed).
  2. `systemone-kv`: Local ctypes CUDA stateful KV-cache daemon (`d3_stateful_server.py`)
     keeping pure-data clean history (`seq 0`) + current SoM scoring (`seq 1`).
  3. `lmstudio`: OpenAI-compatible `/v1/chat/completions` VLM endpoint
     (default `http://127.0.0.1:1234/v1`).
  4. `gemini`: Google `gemini-decision-1` (`pip install google-genai`, `GEMINI_API_KEY`).
"""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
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
from hdc_claw.ui import analyze_and_flatten_ui, parse_bounds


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


def _parse_systemone_answers(raw_answers: dict[str, Any]) -> dict[str, Any]:
    answers = {}
    for k, v in (raw_answers or {}).items():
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
    return answers


class SystemOneDecisionClient:
    """Adapter exposing `.decisions.create(...)` over a local llama.cpp `/v1/systemone` endpoint."""

    supports_resolution = False
    supports_stateful_kv = False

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
        return SimpleNamespace(answers=_parse_systemone_answers(raw.get("answers") or {}), usage=raw.get("usage"))


Q_NEW_USEFUL_TMPL = (
    "[CURATION_REVIEW] Considering both [HISTORY_CONTEXT] and [CURRENT_STEP]: does [CURRENT_STEP] "
    "show NEW concrete content relevant to [TASK_GOAL] (such as target results, item/detail lists, "
    "status pages, or an explicit login/error wall) that was NOT already shown in [HISTORY_CONTEXT]?"
)


class StatefulSystemOneClient:
    """Adapter for `d3_stateful_server.py` maintaining `seq 0` history + `seq 1` candidate scoring."""

    supports_resolution = False
    supports_stateful_kv = True

    def __init__(self, base_url: str = "http://127.0.0.1:8898", model: str = "vllm-d3-flash", timeout_ms: int = 90000):
        root = base_url.rstrip("/")
        for suffix in ("/v1/systemone", "/v1", "/health"):
            if root.endswith(suffix):
                root = root[: -len(suffix)]
        self.base_url = root or "http://127.0.0.1:8898"
        self.model = model
        self.timeout_sec = max(2.0, timeout_ms / 1000.0)
        self.session_id: str | None = None
        self._health_cache: dict[str, Any] | None = None
        self.decisions = self

    def health(self, force: bool = False) -> dict[str, Any]:
        if force or self._health_cache is None:
            res = _probe_http_json(f"{self.base_url}/health", timeout_sec=1.5)
            if isinstance(res, dict):
                self._health_cache = res
                return res
            return {}
        return self._health_cache

    def get_backend_kind(self) -> str:
        return str((self.health() or {}).get("backend_kind") or "").strip().lower()

    def create(self, model: str | None = None, input: Any = "", questions: dict[str, Any] | None = None) -> Any:
        images, state_text = _extract_images_and_state(input)
        payload: dict[str, Any] = {
            "model": model or self.model,
            "state": state_text or "state",
            "questions": dict(questions or {}),
        }
        if images:
            payload["images"] = images
        raw = _http_json(f"{self.base_url}/v1/systemone", payload=payload, timeout_sec=self.timeout_sec)
        if "error" in raw:
            raise RuntimeError(f"StatefulSystemOne error: {raw['error']}")
        return SimpleNamespace(answers=_parse_systemone_answers(raw.get("answers") or {}), usage=raw.get("usage"))

    def start_session(
        self,
        goal: str,
        input_text: str = "",
        forbid_terms: list[str] | None = None,
        rules: list[str] | None = None,
        max_history_frames: int = 16,
    ) -> dict[str, Any]:
        raw = _http_json(
            f"{self.base_url}/v1/session/start",
            payload={
                "goal": goal,
                "input_text": input_text,
                "forbid_terms": list(forbid_terms or []),
                "rules": rules,
                "max_history_frames": int(max_history_frames),
            },
            timeout_sec=self.timeout_sec,
        )
        self.session_id = raw.get("session_id")
        return raw

    def score_step(
        self,
        step_idx: int,
        app_bundle: str,
        app_page: str,
        images_b64: list[str],
        questions: dict[str, Any],
    ) -> tuple[Any, float]:
        t0 = time.perf_counter()
        raw = _http_json(
            f"{self.base_url}/v1/session/score",
            payload={
                "session_id": self.session_id,
                "step_idx": int(step_idx),
                "app_bundle": app_bundle or "unknown",
                "app_page": app_page or "",
                "images": list(images_b64),
                "questions": dict(questions or {}),
            },
            timeout_sec=self.timeout_sec,
        )
        if "error" in raw:
            raise RuntimeError(f"Stateful score error: {raw['error']}")
        dt_ms = (time.perf_counter() - t0) * 1000.0
        res = SimpleNamespace(
            answers=_parse_systemone_answers(raw.get("answers") or {}),
            usage=raw.get("usage") or {},
            timings=raw.get("timings") or {},
        )
        return res, dt_ms

    def score_xy_step(
        self,
        step_idx: int,
        app_bundle: str,
        app_page: str,
        image_b64: str,
        input_text: str = "",
        safe_handoff: bool = True,
        include_curation: bool = True,
        n_bins: int = 26,
    ) -> tuple[dict[str, Any], float]:
        t0 = time.perf_counter()
        raw = _http_json(
            f"{self.base_url}/v1/session/score_xy",
            payload={
                "session_id": self.session_id,
                "step_idx": int(step_idx),
                "app_bundle": app_bundle or "unknown",
                "app_page": app_page or "",
                "image": image_b64,
                "input_text": input_text or "",
                "safe_handoff": bool(safe_handoff),
                "include_curation": bool(include_curation),
                "n_bins": int(n_bins),
            },
            timeout_sec=self.timeout_sec,
        )
        if "error" in raw:
            raise RuntimeError(f"Stateful score_xy error: {raw['error']}")
        dt_ms = (time.perf_counter() - t0) * 1000.0
        return raw, dt_ms

    def commit_step(
        self,
        step_idx: int,
        app_bundle: str,
        app_page: str,
        action_text: str,
        action_kind: str = "tap",
        orig_b64: str = "",
        bounds: list[int] | None = None,
        image_size: tuple[int, int] | None = None,
        history_mode: str = "compact",
        skip_image: bool = False,
        async_commit: bool = True,
        point: tuple[int, int] | list[int] | None = None,
        swipe_vec: tuple[int, int, int, int] | list[int] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "session_id": self.session_id,
            "step_idx": int(step_idx),
            "app_bundle": app_bundle or "unknown",
            "app_page": app_page or "",
            "action_text": action_text,
            "action_kind": action_kind,
            "history_mode": history_mode,
            "skip_image": bool(skip_image),
            "async": bool(async_commit),
        }
        if orig_b64 and not skip_image:
            payload["orig_image"] = orig_b64
        if bounds:
            payload["bounds"] = list(bounds)
        if point and len(point) >= 2:
            payload["point"] = [int(point[0]), int(point[1])]
        if swipe_vec and len(swipe_vec) >= 4:
            payload["swipe_vec"] = [int(x) for x in swipe_vec[:4]]
        if image_size:
            payload["image_size"] = list(image_size)
        return _http_json(
            f"{self.base_url}/v1/session/commit",
            payload=payload,
            timeout_sec=self.timeout_sec,
        )

    def curate_frames(
        self,
        candidate_steps: list[int],
        final_step: int,
    ) -> dict[str, Any]:
        return _http_json(
            f"{self.base_url}/v1/session/curate",
            payload={
                "session_id": self.session_id,
                "candidate_steps": [int(x) for x in (candidate_steps or [])],
                "final_step": int(final_step),
            },
            timeout_sec=self.timeout_sec,
        )

    def reset_session(self) -> dict[str, Any]:
        sid = self.session_id
        self.session_id = None
        try:
            return _http_json(
                f"{self.base_url}/v1/session/reset",
                payload={"session_id": sid},
                timeout_sec=self.timeout_sec,
            )
        except Exception:
            return {"ok": False}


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

    def _backend_rank(d: Path) -> tuple[int, tuple[int, ...], int, str]:
        name = d.name.lower()
        ver_m = re.search(r"(\d+(?:\.\d+)+)$", name)
        ver = tuple(int(x) for x in ver_m.group(1).split(".")) if ver_m else (0,)
        # Prefer builds compiled with `/v1/systemone` support, then higher version, then CUDA12/CUDA.
        has_sys1 = 0
        for bin_p in d.glob("llama-server*"):
            if bin_p.is_file() and bin_p.suffix.lower() in (".exe", ".dll", ".so", ".dylib", ""):
                try:
                    if b"/v1/systemone" in bin_p.read_bytes():
                        has_sys1 = 1
                        break
                except OSError:
                    pass
        hw = 2 if "cuda12" in name else (1 if "cuda" in name else 0)
        return (has_sys1, ver, hw, name)

    server_exe: Path | None = None
    for d in sorted(backends_root.glob("llama.cpp-*"), key=_backend_rank, reverse=True):
        cand = d / ("llama-server.exe" if os.name == "nt" else "llama-server")
        if cand.exists():
            server_exe = cand
            break
    if not server_exe:
        return None

    vendor_root = backends_root / "vendor"
    vendor_dirs = (
        sorted((str(d) for d in vendor_root.glob("*cuda*")), key=lambda s: ("cuda12" not in s.lower(), s))
        if vendor_root.exists()
        else []
    )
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


def _unload_lmstudio_d3_models() -> None:
    lms_models = _probe_http_json("http://127.0.0.1:1234/api/v0/models", timeout_sec=1.5)
    if lms_models and any(
        "d3" in str(m.get("id", "")).lower() and m.get("state") == "loaded"
        for m in (lms_models.get("data") or [])
    ):
        lms_exe = Path.home() / ".lmstudio" / "bin" / ("lms.exe" if os.name == "nt" else "lms")
        if lms_exe.exists():
            subprocess.run([str(lms_exe), "unload", "--all"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)


def _spawn_detached_background(cmd: list[str], env: dict[str, str] | None = None) -> None:
    """Spawn a background daemon outside parent Windows Job Objects so it stays warm across commands."""
    if os.name == "nt" and env is None:
        cmd_line = subprocess.list2cmdline(cmd).replace("'", "''")
        try:
            res = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    (
                        "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
                        f"-Arguments @{{CommandLine='{cmd_line}'}}; "
                        "if (-not $r -or $r.ReturnValue -ne 0) { exit 1 }"
                    ),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
            )
            if res.returncode == 0:
                return
        except Exception:
            pass

    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if env is not None:
        kwargs["env"] = env
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)


def _ensure_local_stateful_server(
    stateful_url: str,
    d3_model: str = "flash",
    auto_start: bool = True,
) -> str:
    """Verify or auto-launch `d3_stateful_server.py` for local stateful KV inference."""
    root = stateful_url.rstrip("/")
    parsed = urlparse(root)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8898
    health_url = f"{parsed.scheme or 'http'}://{host}:{port}/health"
    want_model = (d3_model or "flash").strip().lower()
    existing = _probe_http_json(health_url, timeout_sec=1.5)
    if existing and existing.get("status") == "ok":
        existing_model = str(existing.get("model_key") or "").strip().lower()
        if not existing_model or existing_model == "mock" or existing_model == want_model:
            return root
        if auto_start and _is_loopback_url(root):
            print(
                f"[INIT] Restarting stateful SystemOne daemon on {host}:{port} "
                f"(model {existing_model} -> {want_model})..."
            )
            try:
                _http_json(f"{root}/v1/shutdown", payload={}, timeout_sec=3.0)
            except Exception:
                pass
            stop_deadline = time.monotonic() + 5.0
            while time.monotonic() < stop_deadline:
                if not _probe_http_json(health_url, timeout_sec=0.5):
                    break
                time.sleep(0.15)
        else:
            return root

    if not auto_start or not _is_loopback_url(root):
        raise SystemExit(
            f"Stateful SystemOne endpoint {health_url} is not reachable. Start d3_stateful_server.py first."
        )

    server_script = Path(__file__).resolve().with_name("d3_stateful_server.py")
    if not server_script.exists():
        raise SystemExit(f"Missing stateful server script: {server_script}")

    _unload_lmstudio_d3_models()
    cmd = [
        sys.executable,
        str(server_script),
        "--host", host,
        "--port", str(port),
        "--model", want_model,
        "--idle-timeout-sec", "1800",
    ]
    print(f"[INIT] Launching stateful SystemOne daemon on {host}:{port} (model={want_model})...")
    _spawn_detached_background(cmd)

    deadline = time.monotonic() + 100.0
    while time.monotonic() < deadline:
        info = _probe_http_json(health_url, timeout_sec=1.5)
        if info and info.get("status") == "ok":
            return root
        time.sleep(0.75)
    raise SystemExit(f"Timed out waiting for stateful SystemOne server on {health_url}.")


def _create_decision_client(
    backend: str,
    model: str,
    base_url: str,
    systemone_url: str,
    timeout_ms: int,
    auto_start: bool = True,
    stateful_url: str = "",
    d3_model: str = "flash",
) -> tuple[str, Any, str]:
    """Resolve and warm up the selected decision backend (`gemini`, `systemone`, `systemone-kv`, or `lmstudio`)."""
    req_backend = (backend or "auto").lower()
    sys_url = systemone_url or os.environ.get("SYSTEMONE_URL") or "http://127.0.0.1:8899/v1/systemone"
    kv_url = stateful_url or os.environ.get("STATEFUL_SYSTEMONE_URL") or "http://127.0.0.1:8898"
    lms_url = base_url or os.environ.get("LMSTUDIO_URL") or "http://127.0.0.1:1234/v1"

    chosen = req_backend
    if req_backend == "auto":
        kv_root = kv_url.rstrip("/")
        for suffix in ("/v1/systemone", "/v1", "/health"):
            if kv_root.endswith(suffix):
                kv_root = kv_root[: -len(suffix)]
        kv_root = kv_root or "http://127.0.0.1:8898"
        kv_health = f"{kv_root}/health"

        parsed_sys = urlparse(sys_url)
        sys_health = f"{parsed_sys.scheme or 'http'}://{parsed_sys.hostname or '127.0.0.1'}:{parsed_sys.port or 8899}/health"

        if stateful_url or os.environ.get("STATEFUL_SYSTEMONE_URL") or (_probe_http_json(kv_health, timeout_sec=1.0) or {}).get("status") == "ok":
            chosen = "systemone-kv"
        elif systemone_url or os.environ.get("SYSTEMONE_URL") or _probe_http_json(sys_health, timeout_sec=1.0):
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
                stateful_srv = Path(__file__).resolve().with_name("d3_stateful_server.py")
                chosen = "systemone-kv" if stateful_srv.exists() else "systemone"
            elif lms_v0:
                chosen = "lmstudio"
            else:
                chosen = "gemini"

    if chosen == "systemone-kv":
        resolved_url = _ensure_local_stateful_server(kv_url, d3_model=d3_model, auto_start=auto_start)
        eff_timeout = timeout_ms if timeout_ms > 0 else 90000
        use_model = model or os.environ.get("HDC_DECISION_MODEL") or f"vllm-d3-{d3_model}"
        client = StatefulSystemOneClient(base_url=resolved_url, model=use_model, timeout_ms=eff_timeout)
        return "systemone-kv", client, use_model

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


def _build_action_criteria(
    obs: dict[str, Any],
    input_text: str,
    extra_actions: list[dict[str, Any]],
    safe_handoff: bool,
) -> dict[str, str]:
    targets = _prioritize_targets(obs.get("targets") or [], limit=120)
    action_criteria: dict[str, str] = {
        "goal_reached": "[GOAL] is ALREADY achieved and clearly visible on this screen",
        "wait_loading": "Splash logo, spinner, skeleton, or blank transition page is still loading",
        "scroll_down": "No visible box advances [GOAL] and target is further down",
        "scroll_up": "Scroll up to view earlier/upper content",
        "go_back": "Dead-end subpage with NO top search bar or useful nav; press Back",
        "need_brain_help": (
            "Blocked (lockscreen/login/captcha/stuck) OR the next step would trigger an "
            "irreversible commit (payment, checkout, confirm receipt, delete, unbind)"
            if safe_handoff
            else "Blocked by lockscreen, login, captcha, or completely stuck"
        ),
    }
    for ea in extra_actions:
        action_criteria[ea["name"]] = ea["when"]

    pw, ph = obs.get("size") or (1080, 2400)
    max_bar_h = max(160, int(ph * 0.13))
    min_bar_w = int(pw * 0.25)
    for t in targets:
        lbl = (t.get("text") or "").strip()[:36]
        tid = t["id"]
        action_criteria[f"#{tid}"] = f"Tap: {lbl}" if lbl else f"Tap #{tid}"
        if input_text:
            mtype = str(t.get("type") or "")
            b = t.get("bounds") or [0, 0, 0, 0]
            bw = max(0, int(b[2]) - int(b[0])) if len(b) >= 4 else 0
            bh = max(0, int(b[3]) - int(b[1])) if len(b) >= 4 else 0
            if mtype in ("TextInput", "TextArea", "SearchField", "Search") or (
                bw >= min_bar_w and 0 < bh <= max_bar_h
            ):
                action_criteria[f"type_#{tid}"] = (
                    f"Type {input_text!r} into #{tid}" + (f" ({lbl})" if lbl else "")
                )
    return action_criteria


def _build_stateful_rules(input_text: str, include_orig: bool = True) -> list[str]:
    step_img_rule = (
        "In [CURRENT_STEP], Image 1 is the clean original screen (read tiny or badge-occluded labels without boxes) and Image 2 overlays #1..#N multi-color candidate boxes. Always choose box #i strictly from [CURRENT_STEP]."
        if include_orig
        else "ONLY the final image under [CURRENT_STEP] overlays #1..#N multi-color candidate boxes. Always choose box #i strictly from [CURRENT_STEP]."
    )
    rules = [
        "[HISTORY_CONTEXT] lists prior screens in chronological order; each image marks ONLY the single action executed on that screen (one red highlight box, crosshair, or swipe arrow; no #1..#N labels).",
        "Compare prior screens with [CURRENT_STEP] directly to observe UI changes and progress.",
        step_img_rule,
        "Pick the tightest box #i directly on the interactive control rather than an enclosing row/card.",
        "Pick goal_reached ONLY when [TASK_GOAL] is ALREADY clearly visible on [CURRENT_STEP].",
        "Pick wait_loading if a spinner, skeleton, splash, or blank transition is loading; do NOT re-tap search bar while loading.",
        "If top search pill shows unrelated stale text, pick its clear (x) or back (<) box instead of scrolling down.",
        "If a modal/ad/permission/promo popup blocks the flow, directly pick its close box #i.",
        "If tapping an element led to a wrong subpage and go_back was used previously, do NOT repeat that same tap; pick another visible control or need_brain_help.",
        "Pick a visible box #i whenever any visible control advances [TASK_GOAL]; pick scroll_down/scroll_up/go_back ONLY when nothing visible helps.",
    ]
    if input_text:
        rules.append(
            "Pick type_#i ONLY to type [INPUT_PARAMS] into an editable input/search bar; pick #i for regular tap."
        )
    return rules


def _build_xy_stateful_rules(input_text: str) -> list[str]:
    rules = [
        "[HISTORY_CONTEXT] lists prior screens in chronological order; each image marks ONLY the single action executed on that screen (one red crosshair, swipe/drag arrow, or BACK pill).",
        "Compare prior screens with [CURRENT_STEP] directly to observe UI changes and progress.",
        "Screen coordinates use normalized 000-999 integers: X=000 left to 999 right, Y=000 top to 999 bottom.",
        "Pick goal_reached ONLY when [TASK_GOAL] is ALREADY clearly visible on [CURRENT_STEP].",
        "Pick wait_loading if a spinner, skeleton, splash, or blank transition is loading.",
        "Use tap/type for visible buttons/icons/inputs; use swipe_at for horizontal strips or sub-panels; use drag for sliders/scrubbers; use scroll_down/scroll_up/go_back only when main vertical scrolling or returning is needed.",
        "If tapping a control led to a wrong subpage and go_back was used previously, do NOT repeat that same location; pick another control or need_brain_help.",
    ]
    if input_text:
        rules.append(
            "Pick type ONLY when entering [INPUT_PARAMS] into an editable input/search bar; pick tap for normal clicks."
        )
    return rules


_XY_SWIPE_OFFSETS = {
    "up_short": (0.0, -0.22),
    "up_long": (0.0, -0.45),
    "down_short": (0.0, 0.22),
    "down_long": (0.0, 0.45),
    "left_short": (-0.30, 0.0),
    "left_long": (-0.60, 0.0),
    "right_short": (0.30, 0.0),
    "right_long": (0.60, 0.0),
}


def _resolve_xy_swipe_end(cx: int, cy: int, dir_dist: str, pw: int, ph: int) -> tuple[int, int]:
    dx_f, dy_f = _XY_SWIPE_OFFSETS.get(str(dir_dist or "").strip().lower(), (0.0, -0.25))
    x2 = max(8, min(pw - 8, round(cx + dx_f * pw)))
    y2 = max(8, min(ph - 8, round(cy + dy_f * ph)))
    return int(x2), int(y2)


def _check_forbid_at_point(
    ctrl: HdcController,
    obs: dict[str, Any],
    cx: int,
    cy: int,
    forbid_terms: list[str],
) -> str | None:
    """Block XY actions when a compact native/grounded control at `(cx, cy)` contains any forbidden keyword."""
    terms = [str(kw) for kw in (forbid_terms or []) if str(kw)]
    if not terms:
        return None
    pw, ph = obs.get("size") or (1080, 2400)
    max_area = max(1, int(pw * ph * 0.35))

    candidates: list[tuple[list[int], str]] = []
    for t in obs.get("targets") or []:
        b = t.get("bounds")
        txt = str(t.get("text") or "").strip()
        if txt and isinstance(b, (list, tuple)) and len(b) >= 4:
            candidates.append(([int(b[0]), int(b[1]), int(b[2]), int(b[3])], txt))

    if not candidates and getattr(ctrl, "_last_tree", None):
        try:
            _, els = analyze_and_flatten_ui(ctrl._last_tree, compact=True)
            for el in els:
                txt = str(el.get("text") or "").strip()
                pb = parse_bounds(str(el.get("bounds") or ""))
                if txt and pb:
                    candidates.append(([pb["x1"], pb["y1"], pb["x2"], pb["y2"]], txt))
        except Exception:
            pass

    hits: list[tuple[int, str]] = []
    for b, txt in candidates:
        x1, y1, x2, y2 = b
        area = max(0, x2 - x1) * max(0, y2 - y1)
        if 0 < area <= max_area and x1 <= cx <= x2 and y1 <= cy <= y2:
            hits.append((area, txt))
    hits.sort(key=lambda item: item[0])
    for _, txt in hits[:4]:
        for kw in terms:
            if kw in txt:
                return f"{kw!r} in {txt!r}"
    return None


def _encode_image_b64(path: str, max_side: int = 0, quality: int = 78) -> str:
    if max_side <= 0:
        return base64.b64encode(Path(path).read_bytes()).decode("ascii")
    with Image.open(path) as src:
        im = src.convert("RGB")
        w, h = im.size
        cur_max = max(w, h)
        if cur_max > max_side:
            scale = max_side / float(cur_max)
            im = im.resize(
                (max(1, round(w * scale)), max(1, round(h * scale))),
                Image.LANCZOS,
            )
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=int(quality), optimize=True, subsampling=0)
        return base64.b64encode(buf.getvalue()).decode("ascii")


def _format_semantic_action(
    choice: str,
    obs: dict[str, Any],
    input_text: str = "",
) -> tuple[str, str, list[int] | None]:
    """
    Convert a step choice into a pure-data `(action_kind, action_text, bounds)` tuple.

    Strictly omits `#id` numbers so historical entries never collide with future
    SoM candidate numbering.
    """
    c = (choice or "").strip()
    if c in ("goal_reached", "wait_loading", "scroll_down", "scroll_up", "go_back", "need_brain_help"):
        return c, c, None

    is_type = False
    box_id: int | None = None
    if c.startswith("type_#") and c[len("type_#") :].isdigit():
        is_type = bool(input_text)
        box_id = int(c[len("type_#") :])
    elif c.startswith("#") and c[1:].isdigit():
        box_id = int(c[1:])

    if box_id is not None:
        target = next((t for t in (obs.get("targets") or []) if int(t.get("id", -1)) == box_id), None)
        bounds = list(target["bounds"]) if target and target.get("bounds") else None
        lbl = ((target.get("text") or "") if target else "").strip()[:36]
        mtype = ((target.get("type") or "") if target else "").strip() or "control"
        if is_type:
            desc = f'type {input_text!r} into {mtype}' + (f' "{lbl}"' if lbl else "")
            return "type", desc, bounds
        desc = f"tap {mtype}" + (f' "{lbl}"' if lbl else "")
        return "tap", desc, bounds

    return "tap", f"action {c}", None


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
            "  - Pick ONE immediate next action in `next_action` relative to [GOAL].",
            "  - Pick the tightest box #i directly on the interactive control (e.g., toggle switch, checkbox, small icon, or button) rather than an enclosing row/card container.",
            "  - Pick goal_reached ONLY when the requested target answer/view is ALREADY clearly visible.",
            "  - Pick wait_loading if a skeleton/spinner is loading (especially when top search bar already shows [INPUT_PARAMS]); do NOT re-tap the search bar while results load.",
            "  - If top search pill contains unrelated stale text and results do NOT match [GOAL], pick its clear (×) or back (<) box instead of scrolling down.",
            "  - If a modal/ad/permission/promo popup blocks the flow, directly pick its close/dismiss box #i.",
            "  - Pick a visible box #i whenever ANY visible button/tab/card on THIS screen advances [GOAL]; do NOT pick scroll_down past an actionable card.",
            "  - Pick scroll_down / scroll_up / go_back ONLY when no visible box on THIS screen advances [GOAL].",
        ]
    )
    if input_text:
        ctx_lines.append(
            "  - Pick type_#i ONLY to type [INPUT_PARAMS] into an editable input/search bar; pick #i for regular tap."
        )

    action_criteria = _build_action_criteria(obs, input_text, extra_actions, safe_handoff)
    questions: dict[str, Any] = {
        "next_action": {
            "type": "choice",
            "instructions": "Pick the single best immediate next action on THIS screen to advance [GOAL].",
            "criteria": action_criteria,
        }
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


def _ask_decision_stateful(
    client: Any,
    obs: dict[str, Any],
    step_idx: int,
    input_text: str,
    extra_actions: list[dict[str, Any]],
    safe_handoff: bool,
    orig_mode: str = "compact",
) -> tuple[Any, float]:
    orig_path = obs["screenshot_path"]
    ann_path = obs.get("annotated_path") or orig_path
    has_ann = bool(ann_path and Path(ann_path).exists())
    mode = (orig_mode or "compact").strip().lower()
    images_b64: list[str] = []
    if mode != "off" and has_ann and ann_path != orig_path and orig_path and Path(orig_path).exists():
        orig_max = 780 if mode == "compact" else 0
        images_b64.append(_encode_image_b64(orig_path, max_side=orig_max))
    target_path = ann_path if has_ann else orig_path
    images_b64.append(_encode_image_b64(target_path, max_side=0))

    app_info = obs.get("app") or {}
    action_criteria = _build_action_criteria(obs, input_text, extra_actions, safe_handoff)
    questions: dict[str, Any] = {
        "next_action": {
            "type": "choice",
            "instructions": "Pick the single best immediate next action on [CURRENT_STEP] to advance [TASK_GOAL].",
            "criteria": action_criteria,
        }
    }
    if (getattr(client, "model", "") or "").lower() != "mock" and getattr(client, "enable_in_step_curation", True):
        questions["new_useful"] = {
            "type": "noul",
            "instructions": Q_NEW_USEFUL_TMPL,
        }
    return client.score_step(
        step_idx=step_idx,
        app_bundle=str(app_info.get("bundle") or "unknown"),
        app_page=str(app_info.get("page") or ""),
        images_b64=images_b64,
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
    current_orig_mode: str = "compact",
) -> tuple[dict[str, Any], Any, float, int]:
    use_stateful = bool(getattr(client, "supports_stateful_kv", False))
    eff_orig_mode = (current_orig_mode or "compact").strip().lower()
    if use_stateful:
        res, dec_ms = _ask_decision_stateful(
            client, obs, step_idx, input_text, extra_actions, safe_handoff, orig_mode=eff_orig_mode
        )
    else:
        res, dec_ms = _ask_decision(
            client, obs, goal, input_text, completed, failed_notes,
            scene_changed, forbid_terms, extra_actions, safe_handoff, "medium",
        )
    calls = 1
    act = res.answers["next_action"]

    # If native dumpLayout missed the box, re-ground LOCALLY using pure-OpenCV UIED (0 HDC calls)
    if (
        not obs.get("used_uied")
        and not obs.get("used_yolo")
        and (
            act.choice == "need_brain_help"
            or (
                act.choice not in ("goal_reached", "wait_loading")
                and act.confidence < conf_threshold
            )
        )
    ):
        obs = ctrl.reground(obs, ground="uied", out_dir=out_dir, step_idx=step_idx)
        if use_stateful:
            res, dec2_ms = _ask_decision_stateful(
                client, obs, step_idx, input_text, extra_actions, safe_handoff, orig_mode=eff_orig_mode
            )
        else:
            res, dec2_ms = _ask_decision(
                client, obs, goal, input_text, completed, failed_notes,
                scene_changed, forbid_terms, extra_actions, safe_handoff, "medium",
            )
        dec_ms += dec2_ms
        calls += 1
        act = res.answers["next_action"]
        print(f"  [AUTO-UIED local] boxes={obs['box_count']} action={act.choice}({act.confidence:.2f})")

    # For stateful KV local backend with orig disabled on pass 1, allow one dual-image recheck on low confidence
    if (
        use_stateful
        and eff_orig_mode == "off"
        and act.confidence < recheck_threshold
        and act.choice not in ("goal_reached", "wait_loading")
        and obs.get("annotated_path")
        and obs.get("annotated_path") != obs.get("screenshot_path")
    ):
        res, dec_dual_ms = _ask_decision_stateful(
            client, obs, step_idx, input_text, extra_actions, safe_handoff, orig_mode="compact"
        )
        dec_ms += dec_dual_ms
        calls += 1
        act = res.answers["next_action"]
        print(f"  [RECHECK dual-seq1] action={act.choice}({act.confidence:.2f})")

    # Re-check once at high resolution only when backend supports resolution scaling and confidence is truly low
    need_hi = getattr(client, "supports_resolution", True) and (
        ((act.choice.startswith(("#", "type_#")) or act.choice == "need_brain_help") and act.confidence < recheck_threshold)
        or (act.choice == "goal_reached" and act.confidence < 0.50)
    )
    if need_hi:
        res, dec_hi_ms = _ask_decision(
            client, obs, goal, input_text, completed, failed_notes,
            scene_changed, forbid_terms, extra_actions, safe_handoff, "high",
        )
        dec_ms += dec_hi_ms
        calls += 1
        act = res.answers["next_action"]
        print(f"  [RECHECK high] action={act.choice}({act.confidence:.2f})")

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
        shot_p = str(obs.get("screenshot_path") or "")
        return {
            "status": "goal_reached" if res.get("status") == "ok" else str(res.get("status", "stopped")),
            "reason": res.get("summary", "") or str(res.get("status", "ok")),
            "steps_executed": 1,
            "final_screen": shot_p,
            "annotated_path": obs.get("annotated_path", ""),
            "evidence_images": [{"path": shot_p, "step": 1, "role": "final"}] if shot_p else [],
            "trajectory": [f"1. step {step_spec.get('action', '')}"],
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
    max_steps = int(task.get("max_steps") or 12)
    forbid_terms = list(task.get("forbid") or [])
    extra_actions = _load_extra_actions(task.get("extra_actions"))
    extra_map = {ea["name"]: ea for ea in extra_actions}
    safe_handoff = bool(task.get("safe_handoff", True))
    history_mode = str(task.get("history_mode") or "compact").lower()
    history_max_frames = int(task.get("history_max_frames") or 16)
    current_orig_mode = str(task.get("current_orig_mode") or "compact").lower()
    raw_lct = task.get("low_conf_threshold", 0.30)
    low_conf_threshold = float(0.30 if raw_lct is None else raw_lct)
    low_conf_streak = max(1, int(task.get("low_conf_streak") or 2))
    use_stateful = bool(getattr(client, "supports_stateful_kv", False))
    action_mode = str(task.get("action_mode") or "auto").strip().lower()
    backend_kind = client.get_backend_kind() if (use_stateful and hasattr(client, "get_backend_kind")) else ""
    use_xy_mode = bool(
        use_stateful
        and hasattr(client, "score_xy_step")
        and not extra_actions
        and (
            action_mode == "xy"
            or (
                action_mode == "auto"
                and (getattr(client, "model", "") or "").lower() != "mock"
                and backend_kind == "cuda"
                and ground_mode == "auto"
            )
        )
    )
    eff_ground = "off" if use_xy_mode else ground_mode

    completed: list[str] = []
    failed_notes: list[str] = []
    trace: list[dict[str, Any]] = []
    step_records: list[dict[str, Any]] = []
    trajectory: list[str] = []
    evidence_images: list[dict[str, Any]] = []
    recent_transitions: list[tuple[str, str]] = []
    scroll_dir_history: list[str] = []
    prev_screen: str | None = None
    prev_labels: tuple[str, ...] | None = None
    no_change_streak = 0
    wait_loading_streak = 0
    last_action_was_wait = False
    blank_streak = 0
    low_conf_count = 0

    terminal_status = "max_steps"
    terminal_reason = f"Reached max_steps ({max_steps})"
    final_obs: dict[str, Any] = {}

    if use_stateful:
        rules_fn = _build_xy_stateful_rules(input_text) if use_xy_mode else _build_stateful_rules(
            input_text, include_orig=(current_orig_mode != "off")
        )
        client.start_session(
            goal=goal,
            input_text=input_text,
            forbid_terms=forbid_terms,
            rules=rules_fn,
            max_history_frames=history_max_frames,
        )

    try:
        obs: dict[str, Any] | None = None
        if app and not dry_run:
            l_res = ctrl.step(
                {"action": "launch", "app": app, "ability": ability or None, "wait_after": 1.6},
                observe_after=True,
                preset=preset,
                ground=eff_ground,
                out_dir=run_root,
                step_idx=1,
            )
            obs = l_res.get("observation")
            completed.append(f"0. {l_res['summary']} ({l_res['elapsed_ms']:.0f}ms)")
            print(f"[STEP 0] {completed[-1]}")

        for step_idx in range(1, max_steps + 1):
            if obs is None:
                obs = ctrl.observe(preset=preset, ground=eff_ground, out_dir=run_root, step_idx=step_idx)
            final_obs = obs
            screen_path = obs["screenshot_path"]

            cur_labels = tuple(
                str(t.get("text") or "").strip()
                for t in (obs.get("targets") or [])
                if str(t.get("text") or "").strip()
            )
            labels_changed = (
                prev_labels is not None
                and bool(cur_labels or prev_labels)
                and cur_labels != prev_labels
            )
            scene_changed = (
                True
                if prev_screen is None
                else (_image_mad(prev_screen, screen_path) > 2.5 or labels_changed)
            )
            if prev_screen is not None and not scene_changed:
                if not last_action_was_wait:
                    no_change_streak += 1
                    if completed and not use_stateful:
                        failed_notes.append(f"Last step ({completed[-1]}) caused NO screen change!")
            else:
                no_change_streak = 0
            last_action_was_wait = False
            prev_screen = screen_path
            prev_labels = cur_labels

            if no_change_streak >= 2:
                terminal_status = "stopped"
                terminal_reason = "2 consecutive actions produced no screen change"
                print(f"[STOP @ STEP {step_idx}] {terminal_reason}. Last: {screen_path}")
                break

            if (
                len(recent_transitions) >= 3
                and _image_mad(recent_transitions[-1][0], recent_transitions[-3][0]) <= 2.5
                and _image_mad(screen_path, recent_transitions[-2][0]) <= 2.5
                and _image_mad(screen_path, recent_transitions[-1][0]) > 2.5
            ):
                terminal_status = "handoff"
                terminal_reason = "2-cycle UI oscillation detected (A->B->A->B)"
                print(f"\n[HANDOFF OSCILLATION @ STEP {step_idx}] {terminal_reason}. Screen: {obs.get('annotated_path') or screen_path}")
                break

            if not use_xy_mode and obs["box_count"] == 0:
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

            xy_res: dict[str, Any] | None = None
            xy_coords: dict[str, Any] | None = None
            xy_swipe_dir: str | None = None
            if use_xy_mode:
                app_info = obs.get("app") or {}
                include_nu = (getattr(client, "model", "") or "").lower() != "mock" and getattr(
                    client, "enable_in_step_curation", True
                )
                img_b64 = _encode_image_b64(screen_path, max_side=0)
                xy_res, dec_ms = client.score_xy_step(
                    step_idx=step_idx,
                    app_bundle=str(app_info.get("bundle") or "unknown"),
                    app_page=str(app_info.get("page") or ""),
                    image_b64=img_b64,
                    input_text=input_text,
                    safe_handoff=safe_handoff,
                    include_curation=include_nu,
                    n_bins=26,
                )
                dec_calls = 1
                choice = str(xy_res["action_type"])
                conf = float(xy_res["action_conf"])
                xy_coords = xy_res.get("coords")
                xy_swipe_dir = xy_res.get("swipe_dir_dist")
                nu_raw = xy_res.get("new_useful")
                nu_score = float(nu_raw.get("noul", 0.0)) if isinstance(nu_raw, dict) and "noul" in nu_raw else None
                kv_stats = xy_res.get("usage")
                kv_timings = xy_res.get("timings")
            else:
                obs, res, dec_ms, dec_calls = _decide_with_fallback(
                    ctrl, client, obs, goal, input_text, completed, failed_notes,
                    scene_changed, forbid_terms, extra_actions, safe_handoff,
                    preset, run_root, step_idx,
                    current_orig_mode=current_orig_mode,
                )
                final_obs = obs
                act = res.answers["next_action"]
                choice = str(act.choice)
                conf = float(act.confidence)
                nu_ans = res.answers.get("new_useful")
                nu_score = float(getattr(nu_ans, "noul", 0.0) or 0.0) if nu_ans is not None else None
                kv_stats = getattr(res, "usage", None) if use_stateful else None
                kv_timings = getattr(res, "timings", None) if use_stateful else None

            step_records.append(
                {
                    "step": step_idx,
                    "app_page": str((obs.get("app") or {}).get("page") or ""),
                    "choice": choice,
                    "conf": conf,
                    "new_useful": float(nu_score) if nu_score is not None else 0.0,
                    "screen_path": str(obs.get("screenshot_path") or ""),
                }
            )

            next_action_log: dict[str, Any] = {"choice": choice, "conf": round(conf, 3)}
            if xy_coords:
                next_action_log["coords"] = xy_coords
            if xy_swipe_dir:
                next_action_log["swipe_dir_dist"] = xy_swipe_dir

            step_log: dict[str, Any] = {
                "step": step_idx,
                "app": obs.get("app"),
                "cap_ms": obs["capture_ms"],
                "grounding_ms": obs["grounding_ms"],
                "regrounded": bool(obs.get("regrounded", False)),
                "used_uied": obs["used_uied"],
                "boxes": obs["box_count"],
                "action_mode": "xy" if use_xy_mode else "som",
                "decision_calls": dec_calls,
                "decision_ms": round(dec_ms, 1),
                "next_action": next_action_log,
                "annotated": obs["annotated_path"],
            }
            if nu_score is not None:
                step_log["new_useful"] = round(nu_score, 4)
            if kv_stats:
                step_log["kv_stats"] = {**kv_stats, **({"timings": kv_timings} if kv_timings else {})}
            trace.append(step_log)

            kv_suffix = ""
            if isinstance(kv_stats, dict) and "seq0_cached_tokens" in kv_stats:
                kv_suffix = (
                    f" kv={kv_stats['seq0_cached_tokens']}/{kv_stats.get('total_effective_tokens', 0)}"
                    f"({kv_stats.get('kv_hit_ratio', 0):.0%},f={kv_stats.get('seq0_frames', 0)})"
                )
            nu_suffix = f" nu={nu_score:.2f}" if nu_score is not None else ""
            pw, ph = obs.get("size") or (1080, 2400)
            xy_suffix = ""
            if xy_coords and "x" in xy_coords and "y" in xy_coords:
                _px = max(2, min(int(pw) - 3, round(float(xy_coords["x"]) * int(pw))))
                _py = max(2, min(int(ph) - 3, round(float(xy_coords["y"]) * int(ph))))
                xy_suffix = f"@({_px},{_py})" + (f"[{xy_swipe_dir}]" if xy_swipe_dir else "")
            g_tag = "xy,26b" if use_xy_mode else f"uied={obs['used_uied']},{obs['box_count']}b"
            print(
                f"[STEP {step_idx}] cap={obs['capture_ms']:.0f}ms ground={obs['grounding_ms']:.0f}ms"
                f"({g_tag}) dec={dec_ms:.0f}ms/{dec_calls}c"
                f"{kv_suffix}{nu_suffix} -> action={choice}({conf:.2f}){xy_suffix}"
            )

            if choice == "goal_reached":
                low_conf_count = 0
                terminal_status = "goal_reached"
                terminal_reason = f"Goal reached at step {step_idx} (conf={conf:.2f})"
                print("\n=== GOAL REACHED ===")
                print(f"Final screen: {obs['screenshot_path']}")
                texts = obs.get("readable_texts") or []
                print(f"Readable UI texts ({len(texts)}):")
                for ln in texts[:30]:
                    print(f"  - {ln}")
                break

            if choice == "wait_loading":
                wait_loading_streak += 1
                last_action_was_wait = True
                low_conf_count = 0
                recent_transitions.clear()
                if wait_loading_streak >= 4:
                    terminal_status = "stopped"
                    terminal_reason = "4 consecutive wait_loading steps"
                    print(f"[STOP @ STEP {step_idx}] {terminal_reason}. Last: {screen_path}")
                    break
                if use_stateful:
                    app_info = obs.get("app") or {}
                    client.commit_step(
                        step_idx=step_idx,
                        app_bundle=str(app_info.get("bundle") or "unknown"),
                        app_page=str(app_info.get("page") or ""),
                        action_text="wait_loading",
                        action_kind="wait_loading",
                        skip_image=True,
                        history_mode=history_mode,
                        async_commit=True,
                    )
                time.sleep(1.5)
                obs = None
                completed.append(f"{step_idx}. wait_loading")
                continue
            wait_loading_streak = 0

            if choice == "need_brain_help":
                terminal_status = "handoff"
                terminal_reason = f"Brain handoff: action={choice}"
                print(f"\n[HANDOFF TO BRAIN @ STEP {step_idx}] action={choice}. Screen: {obs['annotated_path']}")
                break

            coord_flat = bool(
                use_xy_mode
                and choice in ("tap", "type", "swipe_at", "drag")
                and isinstance(xy_coords, dict)
                and "x_conf" in xy_coords
                and "y_conf" in xy_coords
                and float(xy_coords["x_conf"]) < 0.25
                and float(xy_coords["y_conf"]) < 0.29
            )
            if choice == "go_back":
                pass  # Preserve low_conf_count so alternating low-conf tap <-> go_back cannot defeat handoff
            elif low_conf_threshold > 0 and (conf < low_conf_threshold or coord_flat):
                low_conf_count += 1
            else:
                low_conf_count = 0

            if low_conf_threshold > 0 and low_conf_count >= low_conf_streak:
                terminal_status = "handoff"
                if coord_flat and isinstance(xy_coords, dict):
                    terminal_reason = (
                        f"{low_conf_count} consecutive low-confidence decisions "
                        f"(flat XY x_conf={float(xy_coords['x_conf']):.2f}, y_conf={float(xy_coords['y_conf']):.2f}); "
                        f"last={choice}({conf:.2f})"
                    )
                else:
                    terminal_reason = (
                        f"{low_conf_count} consecutive low-confidence decisions "
                        f"(< {low_conf_threshold:.2f}); last={choice}({conf:.2f})"
                    )
                print(
                    f"\n[HANDOFF LOW-CONF @ STEP {step_idx}] {terminal_reason}. "
                    f"Screen: {obs.get('annotated_path') or screen_path}"
                )
                break

            if choice in ("scroll_down", "scroll_up"):
                scroll_dir_history.append(choice)
                if len(scroll_dir_history) > 8:
                    scroll_dir_history = scroll_dir_history[-8:]
                reversals = sum(
                    1
                    for i in range(1, len(scroll_dir_history))
                    if scroll_dir_history[i] != scroll_dir_history[i - 1]
                )
                if reversals >= 3:
                    terminal_status = "handoff"
                    terminal_reason = f"Scroll oscillation detected ({' -> '.join(scroll_dir_history[-4:])})"
                    print(
                        f"\n[HANDOFF SCROLL-OSC @ STEP {step_idx}] {terminal_reason}. "
                        f"Screen: {obs.get('annotated_path') or screen_path}"
                    )
                    break
            else:
                scroll_dir_history.clear()

            if dry_run:
                terminal_status = "dry_run"
                terminal_reason = f"Dry-run stopped at step {step_idx}"
                print(f"[DRY-RUN] Stopping after step {step_idx}. Inspect {obs['annotated_path']}")
                break

            commit_point: list[int] | None = None
            commit_swipe_vec: list[int] | None = None
            if use_xy_mode and choice in ("tap", "type", "swipe_at", "drag"):
                if not xy_coords or "x" not in xy_coords or "y" not in xy_coords:
                    terminal_status = "handoff"
                    terminal_reason = f"XY action {choice} missing coordinates"
                    print(f"\n[HANDOFF TO BRAIN @ STEP {step_idx}] {terminal_reason}")
                    break
                cx = max(2, min(int(pw) - 3, round(float(xy_coords["x"]) * int(pw))))
                cy = max(2, min(int(ph) - 3, round(float(xy_coords["y"]) * int(ph))))
                forbid_hit = _check_forbid_at_point(ctrl, obs, cx, cy, forbid_terms)
                if forbid_hit:
                    terminal_status = "handoff"
                    terminal_reason = f"Blocked forbid keyword on {choice} @ ({cx},{cy}): {forbid_hit}"
                    print(f"[HANDOFF FORBID @ STEP {step_idx}] {terminal_reason}")
                    break
                xn = int(round(float(xy_coords["x"]) * 1000))
                yn = int(round(float(xy_coords["y"]) * 1000))
                xlb = chr(ord("A") + max(0, min(25, int(xy_coords.get("x_bin", 0)))))
                ylb = chr(ord("A") + max(0, min(25, int(xy_coords.get("y_bin", 0)))))
                xy_tag = f"(X={xn:03d}/{xlb}, Y={yn:03d}/{ylb})"
                if choice == "tap" or (choice == "type" and not input_text):
                    spec = {"action": "tap", "x": cx, "y": cy}
                    commit_akind, commit_atext, commit_bounds = "tap", f"tap @ {xy_tag}", None
                    commit_point = [cx, cy]
                elif choice == "type":
                    spec = {"action": "tap_and_type", "x": cx, "y": cy, "text": input_text}
                    commit_akind, commit_atext, commit_bounds = "type", f"type {input_text!r} @ {xy_tag}", None
                    commit_point = [cx, cy]
                elif choice == "swipe_at":
                    x2, y2 = _resolve_xy_swipe_end(cx, cy, xy_swipe_dir or "up_short", int(pw), int(ph))
                    spec = {"action": "swipe", "x": cx, "y": cy, "x2": x2, "y2": y2}
                    commit_akind = "swipe_at"
                    commit_atext = f"swipe_at {xy_tag} [{xy_swipe_dir or 'up_short'}]"
                    commit_bounds = None
                    commit_swipe_vec = [cx, cy, x2, y2]
                else:  # drag
                    rx2 = float(xy_coords.get("x2", xy_coords["x"]))
                    ry2 = float(xy_coords.get("y2", xy_coords["y"]))
                    x2 = max(2, min(int(pw) - 3, round(rx2 * int(pw))))
                    y2 = max(2, min(int(ph) - 3, round(ry2 * int(ph))))
                    x2n = int(round(rx2 * 1000))
                    y2n = int(round(ry2 * 1000))
                    x2lb = chr(ord("A") + max(0, min(25, int(xy_coords.get("x2_bin", 0)))))
                    y2lb = chr(ord("A") + max(0, min(25, int(xy_coords.get("y2_bin", 0)))))
                    spec = {"action": "swipe", "x": cx, "y": cy, "x2": x2, "y2": y2, "duration_ms": 550, "keep_ms": 180}
                    commit_akind = "drag"
                    commit_atext = f"drag {xy_tag}->(X2={x2n:03d}/{x2lb}, Y2={y2n:03d}/{y2lb})"
                    commit_bounds = None
                    commit_swipe_vec = [cx, cy, x2, y2]
            elif choice in extra_map:
                spec = _render_template(
                    extra_map[choice]["step"],
                    {"box_id": 0, "cx": pw // 2, "cy": ph // 2, "pw": pw, "ph": ph},
                )
                if forbid_terms:
                    spec.setdefault("forbid", forbid_terms)
                commit_akind, commit_atext, commit_bounds = _format_semantic_action(choice, obs, input_text)
            elif choice in ("scroll_down", "scroll_up"):
                spec = {"action": choice}
                commit_akind, commit_atext, commit_bounds = choice, choice, None
            elif choice == "go_back":
                spec = {"action": "back"}
                commit_akind, commit_atext, commit_bounds = "go_back", "go_back", None
            elif choice.startswith("type_#") and choice[len("type_#") :].isdigit():
                box_id = int(choice[len("type_#") :])
                if input_text:
                    spec = {
                        "action": "tap_and_type",
                        "target_id": box_id,
                        "text": input_text,
                        "forbid": forbid_terms,
                        "fallback_tap_on_narrow": True,
                    }
                else:
                    spec = {
                        "action": "tap",
                        "target_id": box_id,
                        "forbid": forbid_terms,
                    }
                commit_akind, commit_atext, commit_bounds = _format_semantic_action(choice, obs, input_text)
            elif choice.startswith("#") and choice[1:].isdigit():
                box_id = int(choice[1:])
                spec = {
                    "action": "tap",
                    "target_id": box_id,
                    "forbid": forbid_terms,
                }
                commit_akind, commit_atext, commit_bounds = _format_semantic_action(choice, obs, input_text)
            else:
                terminal_status = "handoff"
                terminal_reason = f"Unrecognized action choice: {choice}"
                print(f"\n[HANDOFF TO BRAIN @ STEP {step_idx}] action={choice}. Screen: {obs['annotated_path']}")
                break

            # Pipeline overlap: queue clean orig + single-action red marker compositing to GPU BEFORE ctrl.step()
            if use_stateful:
                app_info = obs.get("app") or {}
                orig_b64 = ""
                skip_img = (history_mode == "off")
                if not skip_img and Path(screen_path).exists():
                    orig_b64 = base64.b64encode(Path(screen_path).read_bytes()).decode("ascii")
                sz = obs.get("size")
                im_sz = (int(sz[0]), int(sz[1])) if sz and len(sz) >= 2 else None
                client.commit_step(
                    step_idx=step_idx,
                    app_bundle=str(app_info.get("bundle") or "unknown"),
                    app_page=str(app_info.get("page") or ""),
                    action_text=commit_atext,
                    action_kind=commit_akind,
                    orig_b64=orig_b64,
                    bounds=commit_bounds,
                    image_size=im_sz,
                    history_mode=history_mode,
                    skip_image=skip_img,
                    async_commit=True,
                    point=commit_point,
                    swipe_vec=commit_swipe_vec,
                )

            recent_transitions.append((screen_path, choice))
            if len(recent_transitions) > 4:
                recent_transitions = recent_transitions[-4:]

            exec_res = ctrl.step(
                spec,
                observe_after=True,
                preset=preset,
                ground=eff_ground,
                out_dir=run_root,
                step_idx=step_idx + 1,
            )
            step_log["step_elapsed_ms"] = exec_res.get("elapsed_ms")

            if exec_res.get("status") == "blocked_forbid":
                terminal_status = "handoff"
                terminal_reason = f"Blocked forbid keyword on {choice}"
                print(f"[HANDOFF FORBID @ STEP {step_idx}] {exec_res}")
                break
            completed.append(f"{step_idx}. {exec_res.get('summary', exec_res['action'])}")
            obs = exec_res.get("observation")
            if obs is not None:
                final_obs = obs

        # Stage 2 cerebellum frame curation (while seq 0 is still warm)
        trajectory = [
            f"{r['step']}. {r['app_page'] or '?'} -> {r['choice']} ({r['conf']:.2f})"
            for r in step_records
        ]
        final_screen_path = str(final_obs.get("screenshot_path") or "")
        cand_records = [
            r
            for r in step_records[:-1]
            if r["choice"] != "wait_loading"
            and r["new_useful"] >= 0.50
            and r["screen_path"]
            and r["screen_path"] != final_screen_path
        ][-5:]
        extra_selected: list[dict[str, Any]] = []
        if (
            use_stateful
            and cand_records
            and step_records
            and hasattr(client, "curate_frames")
            and (getattr(client, "model", "") or "").lower() != "mock"
        ):
            try:
                last_rec = step_records[-1]
                cur_final_step = max(len(trace), int(last_rec["step"]))
                if final_screen_path and Path(final_screen_path).exists():
                    f_app = final_obs.get("app") or {}
                    f_sz = final_obs.get("size")
                    f_im_sz = (int(f_sz[0]), int(f_sz[1])) if f_sz and len(f_sz) >= 2 else None
                    client.commit_step(
                        step_idx=cur_final_step,
                        app_bundle=str(f_app.get("bundle") or "unknown"),
                        app_page=str(f_app.get("page") or ""),
                        action_text=f"final screen when task ended ({terminal_status}: {last_rec['choice']})",
                        action_kind="final",
                        orig_b64=base64.b64encode(Path(final_screen_path).read_bytes()).decode("ascii"),
                        bounds=None,
                        image_size=f_im_sz,
                        history_mode=history_mode,
                        skip_image=(history_mode == "off"),
                        async_commit=False,
                    )
                curate_res = client.curate_frames(
                    candidate_steps=[int(r["step"]) for r in cand_records],
                    final_step=cur_final_step,
                )
                scores = curate_res.get("scores") or {}
                for r in cand_records:
                    r["keep_extra"] = float(scores.get(str(r["step"]), 0.0))
                strong = [r for r in cand_records if r.get("keep_extra", 0.0) >= 0.45]
                if not strong and terminal_status != "goal_reached":
                    best_r = max(cand_records, key=lambda x: x.get("keep_extra", 0.0))
                    if best_r.get("keep_extra", 0.0) >= 0.35:
                        strong = [best_r]
                extra_selected = strong[-2:]
                print(
                    f"[CURATE] cands={[(r['step'], round(r.get('keep_extra', 0.0), 3)) for r in cand_records]} "
                    f"-> extra={[r['step'] for r in extra_selected]}"
                )
            except Exception as exc:
                print(f"[CURATE WARN] skipped terminal pruning: {exc}")
                extra_selected = []

        seen_paths: set[str] = set()
        for r in extra_selected:
            sp = r["screen_path"]
            if sp and sp not in seen_paths:
                seen_paths.add(sp)
                ev_item: dict[str, Any] = {
                    "path": sp,
                    "step": r["step"],
                    "role": "evidence",
                    "new_useful": round(r["new_useful"], 3),
                }
                if "keep_extra" in r:
                    ev_item["keep_extra"] = round(r["keep_extra"], 3)
                evidence_images.append(ev_item)
        if final_screen_path and final_screen_path not in seen_paths:
            final_step_num = step_records[-1]["step"] if step_records else len(trace)
            evidence_images.append({"path": final_screen_path, "step": final_step_num, "role": "final"})
    finally:
        if use_stateful:
            client.reset_session()

    trace_path = run_root / "trace.json"
    trace_path.write_text(json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Trace saved: {trace_path}")

    return {
        "status": terminal_status,
        "reason": terminal_reason,
        "steps_executed": len(trace),
        "final_screen": final_obs.get("screenshot_path", ""),
        "annotated_path": final_obs.get("annotated_path", ""),
        "evidence_images": evidence_images,
        "trajectory": trajectory,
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


def _parse_task_json_arg(raw: str) -> list[dict[str, Any]]:
    text = (raw or "").strip()
    if not text:
        raise ValueError("Task JSON argument cannot be empty.")
    if text.startswith("@"):
        text = Path(text[1:].strip()).expanduser().read_text(encoding="utf-8")
    elif not (text.startswith("{") or text.startswith("[")):
        p = Path(text).expanduser()
        if p.exists() and p.is_file():
            text = p.read_text(encoding="utf-8")
    data = json.loads(text)
    items = [data] if isinstance(data, dict) else (list(data) if isinstance(data, list) else None)
    if not items or not all(isinstance(x, dict) for x in items):
        raise ValueError("Task JSON must be an object or non-empty list of objects.")
    return [dict(x) for x in items]


def _normalize_new_queue_task(item: dict[str, Any], next_num: int) -> dict[str, Any]:
    t = dict(item)
    t.setdefault("id", f"task_{next_num}")
    t.setdefault("status", "pending")
    t.setdefault("on_fail", "pause")
    return t


def append_queue_tasks(queue_path: Path, new_tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Atomically append pending tasks into an active or idle queue file."""
    with _queue_lock(queue_path):
        doc = _load_queue_doc(queue_path)
        for item in new_tasks:
            doc["tasks"].append(_normalize_new_queue_task(item, len(doc["tasks"]) + 1))
        doc["stop_requested"] = False
        _save_queue_doc(queue_path, doc)
        return doc


def insert_next_queue_tasks(queue_path: Path, new_tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Atomically insert tasks immediately ahead of remaining pending tasks."""
    with _queue_lock(queue_path):
        doc = _load_queue_doc(queue_path)
        insert_at = next(
            (i for i, t in enumerate(doc["tasks"]) if t.get("status") == "pending"),
            len(doc["tasks"]),
        )
        normalized = [
            _normalize_new_queue_task(item, len(doc["tasks"]) + idx + 1)
            for idx, item in enumerate(new_tasks)
        ]
        doc["tasks"] = doc["tasks"][:insert_at] + normalized + doc["tasks"][insert_at:]
        doc["stop_requested"] = False
        _save_queue_doc(queue_path, doc)
        return doc


def cancel_queue_tasks(queue_path: Path, task_ids: list[str]) -> tuple[dict[str, Any], list[str]]:
    """Atomically mark matching pending tasks (or 'all'/'*') as cancelled."""
    with _queue_lock(queue_path):
        doc = _load_queue_doc(queue_path)
        want = {str(x).strip() for x in (task_ids or []) if str(x).strip()}
        cancel_all = ("*" in want) or ("all" in want)
        cancelled: list[str] = []
        now_ts = time.strftime("%Y-%m-%dT%H:%M:%S")
        for t in doc["tasks"]:
            tid = str(t.get("id") or "")
            if t.get("status") == "pending" and (cancel_all or tid in want):
                t["status"] = "cancelled"
                t["reason"] = "Cancelled by Brain"
                t["finished_at"] = now_ts
                cancelled.append(tid)
        _save_queue_doc(queue_path, doc)
        return doc, cancelled


def request_stop_queue(queue_path: Path) -> tuple[dict[str, Any], list[str]]:
    """Atomically request clean queue stop after current running task and cancel remaining pending tasks."""
    with _queue_lock(queue_path):
        doc = _load_queue_doc(queue_path)
        doc["stop_requested"] = True
        cancelled: list[str] = []
        now_ts = time.strftime("%Y-%m-%dT%H:%M:%S")
        for t in doc["tasks"]:
            if t.get("status") == "pending":
                t["status"] = "cancelled"
                t["reason"] = "Stopped by Brain"
                t["finished_at"] = now_ts
                cancelled.append(str(t.get("id") or ""))
        _save_queue_doc(queue_path, doc)
        return doc, cancelled


def get_queue_summary(queue_path: Path) -> dict[str, Any]:
    """Return a compact, lock-safe summary of queue progress and per-task final screens."""
    with _queue_lock(queue_path):
        doc = _load_queue_doc(queue_path)
        return {
            "queue_status": doc.get("queue_status", "idle"),
            "event_seq": int(doc.get("event_seq") or 0),
            "stop_requested": bool(doc.get("stop_requested", False)),
            "tasks": [
                {
                    "id": t.get("id"),
                    "status": t.get("status"),
                    "steps_executed": int(t.get("steps_executed") or 0),
                    "reason": t.get("reason", ""),
                    "final_screen": t.get("final_screen", ""),
                    "evidence_images": t.get("evidence_images") or [],
                }
                for t in doc.get("tasks") or []
            ],
        }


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


def _ensure_screen_awake(ctrl: HdcController) -> None:
    try:
        ensure_fn = getattr(ctrl, "ensure_session", None)
        if not callable(ensure_fn):
            return
        sess = ensure_fn()
        if not callable(getattr(sess, "run_shell", None)):
            return
        if getattr(ctrl, "platform", "hdc") == "adb":
            sess.run_shell("input keyevent 224; svc power stayon usb; settings put system screen_off_timeout 1800000", timeout=6.0)
        else:
            sess.run_shell("power-shell wakeup; power-shell timeout -o 1800000", timeout=5.0)
    except Exception:
        pass


def _restore_normal_screen(ctrl: HdcController) -> None:
    try:
        if getattr(ctrl, "platform", "hdc") == "adb":
            ctrl.step({"action": "shell", "cmd": "svc power stayon false; settings put system screen_off_timeout 60000"})
        else:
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
    keep_alive_sec: float = 0.0,
    quiet_log: bool = False,
    default_action_mode: str = "auto",
) -> dict[str, Any]:
    """
    Execute pending tasks sequentially while reloading the queue file between tasks
    so an external Brain can append, prioritize, cancel, or stop intents cleanly.
    When `quiet_log=True`, verbose per-step `[STEP]`/`[CURATE]` logs go to `<run_root>/queue.log`
    so background task completion output stays compact in Brain context.
    """
    paused_on_fail = False
    if not dry_run:
        _ensure_screen_awake(ctrl)
    run_root.mkdir(parents=True, exist_ok=True)
    log_fh = (run_root / "queue.log").open("a", encoding="utf-8", buffering=1) if quiet_log else None
    with _queue_lock(queue_path):
        init_doc = _load_queue_doc(queue_path)
        init_doc["queue_status"] = "running"
        init_doc["stop_requested"] = False
        _save_queue_doc(queue_path, init_doc)

    try:
        while True:
            task: dict[str, Any] | None = None
            tid = ""
            stop_now = False
            with _queue_lock(queue_path):
                doc = _load_queue_doc(queue_path)
                if doc.get("stop_requested"):
                    stop_now = True
                else:
                    next_idx = next((i for i, t in enumerate(doc["tasks"]) if t.get("status") == "pending"), None)
                    if next_idx is not None:
                        task = dict(doc["tasks"][next_idx])
                        task.setdefault("action_mode", default_action_mode)
                        tid = str(task.get("id") or f"task_{next_idx + 1}")
                        doc["tasks"][next_idx]["status"] = "running"
                        doc["tasks"][next_idx]["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                        _save_queue_doc(queue_path, doc)

            if stop_now:
                break

            if task is None:
                if keep_alive_sec > 0 and not paused_on_fail:
                    idle_deadline = time.monotonic() + float(keep_alive_sec)
                    found_new = False
                    while time.monotonic() < idle_deadline:
                        time.sleep(0.2)
                        with _queue_lock(queue_path):
                            probe_doc = _load_queue_doc(queue_path)
                            if probe_doc.get("stop_requested"):
                                stop_now = True
                                break
                            if any(t.get("status") == "pending" for t in probe_doc["tasks"]):
                                found_new = True
                                break
                    if stop_now:
                        break
                    if found_new:
                        continue
                break

            start_msg = f"\n[QUEUE >> {tid}] app={task.get('app') or '(current)'} goal={str(task.get('goal') or task.get('kind', 'step'))[:80]}"
            if log_fh is not None:
                log_fh.write(start_msg + "\n")
            else:
                print(start_msg)

            task_dir = run_root / tid
            try:
                task_has_target = any(task.get(k) for k in ("device", "driver", "serial", "host", "port"))

                def _run_one():
                    if task_has_target:
                        with HdcController(
                            host=task.get("host") or None,
                            port=int(task["port"]) if task.get("port") else None,
                            device=task.get("device") or None,
                            driver=task.get("driver") or None,
                            serial=task.get("serial") or None,
                        ) as task_ctrl:
                            return _execute_decision_task(task_ctrl, client, task, task_dir, dry_run=dry_run)
                    return _execute_decision_task(ctrl, client, task, task_dir, dry_run=dry_run)

                if log_fh is not None:
                    with redirect_stdout(log_fh):
                        outcome = _run_one()
                else:
                    outcome = _run_one()
            except Exception as exc:
                outcome = {
                    "status": "error",
                    "reason": str(exc),
                    "steps_executed": 0,
                    "final_screen": "",
                    "annotated_path": "",
                    "evidence_images": [],
                    "trajectory": [],
                    "readable_texts": [],
                    "trace_path": "",
                }

            # Re-read latest queue under lock before committing outcome so concurrent appends/inserts are preserved
            with _queue_lock(queue_path):
                latest_doc = _load_queue_doc(queue_path)
                target_task = next(
                    (t for t in latest_doc["tasks"] if t.get("id") == tid and t.get("status") == "running"),
                    None,
                )
                if target_task is None:
                    target_task = next((t for t in latest_doc["tasks"] if t.get("id") == tid), None)
                if target_task is None and latest_doc["tasks"]:
                    target_task = latest_doc["tasks"][0]
                target_task["status"] = outcome.get("status", "stopped")
                target_task["reason"] = outcome.get("reason", "")
                target_task["steps_executed"] = outcome.get("steps_executed", 0)
                target_task["final_screen"] = outcome.get("final_screen", "")
                target_task["annotated_path"] = outcome.get("annotated_path", "")
                target_task["evidence_images"] = outcome.get("evidence_images", [])
                target_task["trajectory"] = outcome.get("trajectory", [])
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
                    evidence_images=target_task["evidence_images"],
                    trajectory=target_task["trajectory"],
                    readable_texts=target_task["readable_texts"],
                )
                _save_queue_doc(queue_path, latest_doc)

            done_line = f"[QUEUE << {tid}] seq={ev['seq']} status={outcome['status']} | {outcome['reason']}"
            if log_fh is not None:
                log_fh.write(f"{done_line} | screen={outcome['final_screen']}\n")
            print(done_line if log_fh is not None else f"{done_line} | screen={outcome['final_screen']}")
            if outcome["status"] != "goal_reached" and str(target_task.get("on_fail", "pause")).lower() != "continue":
                paused_on_fail = True
                pause_msg = f"[QUEUE PAUSED @ {tid}] Inspect {queue_path} and edit/append tasks before resuming."
                if log_fh is not None:
                    log_fh.write(pause_msg + "\n")
                else:
                    print(pause_msg)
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
        sum_hdr = f"\n=== QUEUE SUMMARY ({queue_path}) === {counts}"
        print(sum_hdr)
        if log_fh is not None:
            log_fh.write(sum_hdr + "\n")
        for t in final_doc["tasks"]:
            t_line = f"  - {t.get('id')}: status={t.get('status')} steps={t.get('steps_executed', 0)} screen={t.get('final_screen', '')}"
            if log_fh is not None:
                log_fh.write(t_line + "\n")
            else:
                print(t_line)
        return final_doc
    finally:
        if log_fh is not None:
            log_fh.close()


def main():
    ap = argparse.ArgumentParser(description="External multi-backend decision loop & task-queue runner over HDC-Claw HdcController")
    ap.add_argument("--goal", default="", help="Unconditional sequential stage goal (single-task mode)")
    ap.add_argument("--queue", default="", help="Path to JSON task queue file (multi-task background queue mode)")
    ap.add_argument("--keep-alive-sec", type=float, default=0.0, help="Keep --queue running N seconds after pending tasks drain for hot-appends/--stop-queue")
    ap.add_argument("--append-task", default="", help="Lock-safe control: append inline JSON object/list or .json file to --queue and exit")
    ap.add_argument("--insert-next", default="", help="Lock-safe control: insert inline JSON object/list or .json file immediately ahead of pending tasks in --queue and exit")
    ap.add_argument("--cancel-task", nargs="+", default=None, help="Lock-safe control: cancel pending task ID(s) (or 'all'/'*') in --queue and exit")
    ap.add_argument("--stop-queue", action="store_true", help="Lock-safe control: stop --queue cleanly after current running task and cancel remaining pending tasks")
    ap.add_argument("--queue-status", action="store_true", help="Lock-safe control: print compact JSON summary of --queue and exit")
    ap.add_argument("--wait-event", default="", help="Zero-LLM queue watcher path: exit immediately when a matching queue event occurs")
    ap.add_argument("--on", choices=["fail", "any"], default="fail", help="Event filter for --wait-event (default: fail)")
    ap.add_argument("--after-seq", type=int, default=0, help="Only match queue events with seq > after_seq")
    ap.add_argument("--poll-ms", type=int, default=250, help="Poll interval in ms for --wait-event (default: 250)")
    ap.add_argument("--wait-timeout-sec", type=float, default=0.0, help="Optional timeout in seconds for --wait-event (0=wait indefinitely)")
    ap.add_argument("--input-text", default="", help="Text to inject when tapping an editable field")
    ap.add_argument("--app", default="", help="Optional app alias/bundle to launch at step 0")
    ap.add_argument("--ability", default="", help="Optional abilityName when launching a bundle")
    ap.add_argument("--device", default=os.environ.get("HDC_DEVICE", ""), help="Named device profile from ~/.gemini/hdc_config.json")
    ap.add_argument("--driver", choices=["auto", "hdc", "adb"], default=os.environ.get("HDC_DRIVER", "auto"), help="Device transport driver: auto, hdc, or adb")
    ap.add_argument("--serial", default=os.environ.get("ANDROID_SERIAL", ""), help="Android ADB serial or ip:port")
    ap.add_argument("--host", default=os.environ.get("HDC_HOST", ""))
    ap.add_argument("--port", type=int, default=int(os.environ.get("HDC_PORT", "0")))
    ap.add_argument("--preset", choices=["fast", "hd"], default="fast")
    ap.add_argument("--ground", choices=["auto", "native", "uied", "yolo", "yolo_only", "yolo_uied", "off"], default="auto")
    ap.add_argument("--max-steps", type=int, default=12)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--forbid", nargs="*", default=[], help="Disallow tapping targets containing these substrings")
    ap.add_argument("--extra-actions", default="", help="Inline JSON list or .json path of Brain macro actions")
    ap.add_argument("--safe-handoff", dest="safe_handoff", action="store_true", default=True, help="Default ON: block irreversible commits")
    ap.add_argument("--no-safe-handoff", dest="safe_handoff", action="store_false", help="Allow executing irreversible actions")
    ap.add_argument("--restore-normal", action="store_true", help="Restore power mode 600 / default timeout when queue finishes")
    ap.add_argument(
        "--backend",
        choices=["auto", "systemone", "systemone-kv", "lmstudio", "gemini"],
        default=os.environ.get("HDC_DECISION_BACKEND", "auto"),
        help="Decision backend: local `/v1/systemone` (`vllm-d3-flash`), stateful KV (`systemone-kv`), LM Studio VLM, Gemini, or `auto`",
    )
    ap.add_argument("--model", default=os.environ.get("HDC_DECISION_MODEL", ""), help="Override decision model id (e.g. vllm-d3-flash, gemini-decision-1)")
    ap.add_argument("--base-url", default="", help="OpenAI-compatible VLM base URL (default: http://127.0.0.1:1234/v1)")
    ap.add_argument("--systemone-url", default="", help="Local `/v1/systemone` endpoint URL (default: http://127.0.0.1:8899/v1/systemone)")
    ap.add_argument("--stateful-url", default="", help="Local stateful KV server base URL (default: http://127.0.0.1:8898)")
    ap.add_argument("--history-mode", choices=["compact", "full", "off"], default="compact", help="Stateful KV history image mode: compact (red-box 780px), full, or off")
    ap.add_argument("--history-max-frames", type=int, default=16, help="Soft frame limit in seq 0 before SSM-safe checkpoint compaction")
    ap.add_argument("--current-orig-mode", choices=["compact", "full", "off"], default="compact", help="Clean unannotated current image alongside annotated frame for systemone-kv pass 1")
    ap.add_argument(
        "--action-mode",
        choices=["auto", "xy", "som"],
        default=os.environ.get("HDC_ACTION_MODE", "auto"),
        help="Grounding/action selection mode for systemone-kv: auto (26-bin zero-box XY on CUDA, SoM elsewhere), xy, or som",
    )
    ap.add_argument("--low-conf-threshold", type=float, default=0.30, help="Confidence threshold triggering fast low-conf handoff (<=0 disables)")
    ap.add_argument("--low-conf-streak", type=int, default=2, help="Consecutive low-confidence decisions before handing off to Brain")
    ap.add_argument("--d3-model", choices=["flash", "mini"], default=os.environ.get("HDC_D3_MODEL", "flash"), help="Local GGUF variant for d3_stateful_server.py")
    ap.add_argument("--no-auto-start", action="store_true", help="Do not auto-start bundled local server")
    ap.add_argument("--quiet-log", dest="quiet_log", action="store_true", default=True, help="Default ON for --queue: write per-step logs to <run_root>/queue.log so stdout stays compact")
    ap.add_argument("--verbose-log", dest="quiet_log", action="store_false", help="Print per-step [STEP] logs directly to stdout in --queue mode")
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

    has_queue_ctrl = bool(
        args.append_task or args.insert_next or args.cancel_task or args.stop_queue or args.queue_status
    )
    if has_queue_ctrl:
        if not args.queue:
            ap.error("--append-task / --insert-next / --cancel-task / --stop-queue / --queue-status require --queue <tasks.json>.")
        q_path = Path(args.queue).expanduser().resolve()
        ctrl_out: dict[str, Any] = {}
        if args.append_task:
            items = _parse_task_json_arg(args.append_task)
            append_queue_tasks(q_path, items)
            ctrl_out["appended"] = len(items)
        if args.insert_next:
            items = _parse_task_json_arg(args.insert_next)
            insert_next_queue_tasks(q_path, items)
            ctrl_out["inserted"] = len(items)
        if args.cancel_task:
            _, cancelled = cancel_queue_tasks(q_path, args.cancel_task)
            ctrl_out["cancelled"] = cancelled
        if args.stop_queue:
            _, stopped_cancelled = request_stop_queue(q_path)
            ctrl_out["stop_requested"] = True
            ctrl_out["cancelled"] = stopped_cancelled
        ctrl_out["summary"] = get_queue_summary(q_path)
        print(json.dumps(ctrl_out, ensure_ascii=False, indent=2))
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
        stateful_url=args.stateful_url,
        d3_model=args.d3_model,
    )
    t_w = time.perf_counter()
    client.decisions.create(model=model_name, input="warmup", questions={"q": {"type": "noul", "instructions": "ok?"}})
    print(f"[INIT] backend={active_backend} model={model_name} warmup={(time.perf_counter()-t_w)*1000:.1f}ms | log_dir={run_root}")

    with HdcController(
        host=args.host or None,
        port=args.port or None,
        device=args.device or None,
        driver=args.driver or None,
        serial=args.serial or None,
    ) as ctrl:
        if args.queue:
            _run_task_queue(
                ctrl,
                client,
                Path(args.queue).expanduser().resolve(),
                run_root,
                dry_run=args.dry_run,
                restore_normal=args.restore_normal,
                keep_alive_sec=args.keep_alive_sec,
                quiet_log=bool(args.quiet_log),
                default_action_mode=args.action_mode,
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
            "action_mode": args.action_mode,
            "forbid": args.forbid,
            "extra_actions": args.extra_actions,
            "safe_handoff": args.safe_handoff,
            "history_mode": args.history_mode,
            "history_max_frames": args.history_max_frames,
            "current_orig_mode": args.current_orig_mode,
            "low_conf_threshold": args.low_conf_threshold,
            "low_conf_streak": args.low_conf_streak,
        }
        try:
            if not args.dry_run:
                _ensure_screen_awake(ctrl)
            _execute_decision_task(ctrl, client, single_task, run_root, dry_run=args.dry_run)
        finally:
            if args.restore_normal:
                _restore_normal_screen(ctrl)


if __name__ == "__main__":
    main()
