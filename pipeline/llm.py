"""One place for every call to the vision/text model (OpenAI-compatible API).

Models get retired: OpenRouter answered 404 for `google/gemini-2.5-flash`
from 2026-12-08 on and the pipeline silently read nothing for a week. So:

- `VISION_MODEL` may be one model or a comma-separated chain; the fallbacks in
  `VISION_FALLBACK_MODELS` are appended. A model the API reports as missing
  (404, "No endpoints", "not a valid model") is skipped for the rest of the run.
- Auth / credit errors (401, 402) and a long streak of failures stop all model
  calls for the run (`LLMUnavailable`), instead of burning 1500 requests.
- `STATUS` collects counts so the run can raise an alarm at the end.
"""
from __future__ import annotations

import time

import httpx

from . import config

STATUS: dict = {"ok": 0, "failed": 0, "dead_models": [], "unavailable": None, "used_models": []}
MAX_FAILURE_STREAK = 15

_streak = 0


class LLMUnavailable(RuntimeError):
    """No model can be called in this run – stop asking."""


def model_chain() -> list[str]:
    chain: list[str] = []
    for part in (config.VISION_MODEL or "").split(",") + config.VISION_FALLBACK_MODELS.split(","):
        m = part.strip()
        if m and m not in chain:
            chain.append(m)
    return chain


def current_model() -> str:
    for m in model_chain():
        if m not in STATUS["dead_models"]:
            return m
    return ""


def _model_missing(r: httpx.Response) -> bool:
    if r.status_code == 404:
        return True
    if r.status_code == 400:
        t = r.text.lower()
        return "not a valid model" in t or "no endpoints" in t or "model not found" in t
    return False


def _fail(reason: str) -> None:
    global _streak
    STATUS["failed"] += 1
    _streak += 1
    if _streak >= MAX_FAILURE_STREAK and not STATUS["unavailable"]:
        STATUS["unavailable"] = f"{_streak} failed calls in a row, last: {reason}"


def reset() -> None:
    global _streak
    _streak = 0
    STATUS.update(ok=0, failed=0, dead_models=[], unavailable=None, used_models=[])


def chat(messages: list[dict], *, model: str | None = None, json_mode: bool = True, timeout: float = 120) -> str:
    """Send one chat request and return the message content. Raises on errors;
    raises LLMUnavailable when nothing can be called any more in this run."""
    global _streak
    if STATUS["unavailable"]:
        raise LLMUnavailable(STATUS["unavailable"])
    if not config.VISION_API_KEY:
        raise RuntimeError("VISION_API_KEY / OPENROUTER_API_KEY is not set")
    headers = {"Authorization": f"Bearer {config.VISION_API_KEY}",
               "HTTP-Referer": "https://github.com/jipo-web/lovec-slev", "X-Title": "lovec-slev"}
    chain = [model] if model else [m for m in model_chain() if m not in STATUS["dead_models"]]
    for m in chain:
        body = {"model": m, "temperature": 0, "messages": messages}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        try:
            for attempt in range(4):  # 429 = per-minute limit – wait and retry
                r = httpx.post(f"{config.VISION_BASE_URL}/chat/completions", headers=headers, json=body,
                               timeout=timeout)
                if r.status_code == 429 and attempt < 3:
                    time.sleep(min(float(r.headers.get("retry-after") or 20 * (attempt + 1)), 90))
                    continue
                break
        except httpx.HTTPError as e:
            _fail(str(e))
            raise
        if _model_missing(r):
            print(f"[llm] model {m} unavailable ({r.status_code}): {r.text[:200]}")
            if m not in STATUS["dead_models"]:
                STATUS["dead_models"].append(m)
            continue
        if r.status_code in (401, 402, 403):
            STATUS["unavailable"] = f"HTTP {r.status_code} from the model API: {r.text[:200]}"
            STATUS["failed"] += 1
            raise LLMUnavailable(STATUS["unavailable"])
        if r.status_code >= 400:
            _fail(f"HTTP {r.status_code}: {r.text[:200]}")
            r.raise_for_status()
        try:
            content = r.json()["choices"][0]["message"]["content"] or ""
        except (ValueError, KeyError, IndexError, TypeError) as e:
            _fail(f"bad response: {r.text[:200]}")
            raise RuntimeError(f"unexpected model response: {r.text[:200]}") from e
        STATUS["ok"] += 1
        _streak = 0
        if m not in STATUS["used_models"]:
            STATUS["used_models"].append(m)
        return content
    STATUS["unavailable"] = f"no usable model, tried: {', '.join(chain) or '(none)'}"
    raise LLMUnavailable(STATUS["unavailable"])


def strip_fence(content: str) -> str:
    return content.strip().removeprefix("```json").removesuffix("```").strip()
