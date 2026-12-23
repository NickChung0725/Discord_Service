"""Dual-provider Gemini AI service:
- Google AI Studio (free tier via GEMINI_API_KEY / AI_MODEL_BASE): used for general /ai, /stock_ai,
  and per-stock fundamental diagnosis.
- Google Cloud Vertex AI (paid tier via GOOGLE_CLOUD_PROJECT_ID / VERTEX_LOCATION / VERTEX_API_KEY
  / AI_MODEL_MID / AI_MODEL_HIGH): used for Stage 1/2/3 cross-stock selection, strategic layout, and morning brief.

SASD v3.5.1:
- Migrate Google AI Studio calls from `client.interactions.create` to `client.models.generate_content`.
- Add per-day consolidated AI call log: finmind_reports/logs/YYYY-MM-DD_ai_calls.log.
"""

from __future__ import annotations

import asyncio
import atexit
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any
import uuid

import discord
from discord import app_commands
from google import genai
from google.genai import types

logger = logging.getLogger(__name__)


class MissingGeminiApiKeyError(RuntimeError):
    """Raised when Google AI Studio is called without GEMINI_API_KEY."""


class MissingVertexConfigError(RuntimeError):
    """Raised when Vertex AI is called without required GCP project/credential settings."""


@dataclass(frozen=True, slots=True)
class AIResponse:
    provider: str
    requested_model: str
    model_version: str
    text: str
    prompt_tokens: int | None
    output_tokens: int | None
    thought_tokens: int | None = None
    total_tokens: int | None = None


DEFAULT_GEMINI_MODEL = "gemini-flash-lite-latest"
DEFAULT_VERTEX_MODEL = "gemini-3.8-flash"
DEFAULT_VERTEX_HIGH_MODEL = "gemini-4-argon"
DEFAULT_VERTEX_LOCATION = "global"
DEFAULT_BQ_LOCATION = "us-central1"
DEFAULT_VERTEX_BATCH_TIMEOUT_SECONDS = 7200.0  # 2 小時（避免 Vertex Batch 排隊超過 30 分鐘逾時）

GOOGLE_AI_THINKING_BUDGET = 128
DEFAULT_VERTEX_MID_THINKING_LEVEL = "LOW"
DEFAULT_VERTEX_HIGH_THINKING_LEVEL = "MEDIUM"
VALID_VERTEX_THINKING_LEVELS = frozenset({"MINIMAL", "LOW", "MEDIUM", "HIGH", "XHIGH"})
DEFAULT_VERTEX_MID_THINKING_BUDGET = 512
DEFAULT_VERTEX_HIGH_THINKING_BUDGET = 1536
GOOGLE_AI_HTTP_TIMEOUT_MS = 300_000

# SASD v4.0 Stage 1 單股基本面診斷：改用付費版 gemini-3.8-flash（可由 .env AI_MODEL_MID 覆寫）。
# 停用 flash-lite 降級（避免財報推論 JSON 欄位違規與期別錯亂）；如需降級可設定 STAGE1_FALLBACK_MODEL。
DEFAULT_STAGE1_MODEL = "gemini-3.8-flash"
DIAG_PRIMARY_RETRY_DELAYS_SECONDS = (15.0, 30.0, 45.0)
DIAG_FALLBACK_MODEL: str | None = None


def get_stage1_model() -> str:
    """Mid-tier model for Stage 1 /stock_ai / sync-memory (reads AI_MODEL_MID)."""
    return (os.getenv("AI_MODEL_MID") or DEFAULT_STAGE1_MODEL).strip()


def get_stage1_fallback_model() -> str | None:
    return (os.getenv("STAGE1_FALLBACK_MODEL") or "").strip() or None
DIAG_FALLBACK_RETRY_DELAYS_SECONDS = (5.0, 10.0, 20.0)

_RETRYABLE_ERROR_MARKERS = (
    "429",
    "500",
    "502",
    "503",
    "504",
    "resource_exhausted",
    "unavailable",
    "overloaded",
    "quota",
    "rate limit",
    "deadline_exceeded",
    "deadline expired",
    "timed out",
    "timeout",
    "internalservererror",
)
_TRANSIENT_RETRY_DELAYS_SECONDS = (3.0, 6.0, 12.0)


def _is_retryable_gemini_error(error: BaseException) -> bool:
    text = f"{type(error).__name__} {error}".lower()
    return any(marker in text for marker in _RETRYABLE_ERROR_MARKERS)


def _is_diag_retryable_error(error: BaseException) -> bool:
    """Stage 1 單股診斷專用：只針對 free-tier 常見 429/503 類問題做長等待重試。"""
    text = f"{type(error).__name__} {error}".lower()
    return any(marker in text for marker in ("429", "503", "resource_exhausted", "quota", "unavailable"))


# --------------------------------------------------------------------------- #
# Daily consolidated AI call log
# --------------------------------------------------------------------------- #
_LOG_LOCK = threading.Lock()

try:  # pragma: no cover
    import fcntl  # type: ignore
except Exception:  # pragma: no cover
    fcntl = None  # type: ignore


def _finmind_reports_dir() -> Path:
    env_reports_dir = os.getenv("FINMIND_REPORTS_DIR", "").strip()
    if env_reports_dir:
        return Path(env_reports_dir)
    return Path(__file__).resolve().parent.parent / "finmind_reports"


def _ai_logs_dir() -> Path:
    return _finmind_reports_dir() / "logs"


TAIPEI_TIMEZONE = timezone(timedelta(hours=8))


def _ai_log_path(now: datetime | None = None) -> Path:
    stamp = (now or datetime.now(TAIPEI_TIMEZONE)).astimezone(TAIPEI_TIMEZONE).strftime("%Y-%m-%d")
    return _ai_logs_dir() / f"{stamp}_ai_calls.log"


def _atomic_append(path: Path, block: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = block.encode("utf-8", errors="replace")

    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    fd = os.open(str(path), flags, 0o600)
    try:
        if fcntl is not None:  # pragma: no cover (Linux only)
            fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, data)
    finally:
        try:
            if fcntl is not None:  # pragma: no cover
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _append_ai_log(block: str) -> None:
    # Ensure each call is appended as one non-interleaving block.
    if not block.endswith("\n"):
        block += "\n"
    with _LOG_LOCK:
        _atomic_append(_ai_log_path(), block)


def _fmt_ai_log_block(
    *,
    provider: str,
    requested_model: str,
    model_version: str,
    tag: str | None,
    prompt: str,
    output_text: str,
    prompt_tokens: int | None,
    output_tokens: int | None,
    elapsed_ms: int | None,
    attempt_notes: list[str],
    error: BaseException | None,
    thought_tokens: int | None = None,
    total_tokens: int | None = None,
) -> str:
    now = datetime.now(TAIPEI_TIMEZONE).isoformat(timespec="seconds")
    lines: list[str] = []
    lines.append(f"@@AI_CALL_START@@ {now}")
    lines.append(
        "@@AI_META@@ "
        + " ".join(
            p
            for p in (
                f"provider={provider}",
                f"tag={tag or '-'}",
                f"requested_model={requested_model}",
                f"model_version={model_version or '-'}",
                f"prompt_tokens={prompt_tokens if prompt_tokens is not None else '-'}",
                f"output_tokens={output_tokens if output_tokens is not None else '-'}",
                f"thought_tokens={thought_tokens if thought_tokens is not None else '-'}",
                f"total_tokens={total_tokens if total_tokens is not None else '-'}",
                f"elapsed_ms={elapsed_ms if elapsed_ms is not None else '-'}",
            )
            if p
        )
    )
    lines.append("@@INPUT_PROMPT_BEGIN@@")
    lines.append(prompt)
    lines.append("@@INPUT_PROMPT_END@@")

    lines.extend(attempt_notes)

    if error is not None:
        lines.append(f"@@AI_ERROR@@ {type(error).__name__}: {error}")

    lines.append("@@OUTPUT_TEXT_BEGIN@@")
    lines.append(output_text)
    lines.append("@@OUTPUT_TEXT_END@@")
    lines.append("@@AI_CALL_END@@")
    return "\n".join(lines) + "\n"


def _print_ai_telemetry(
    *,
    provider: str,
    tag: str | None,
    requested_model: str,
    model_version: str,
    prompt_tokens: int | None,
    output_tokens: int | None,
    elapsed_ms: int,
    status: str,
    thought_tokens: int | None = None,
) -> None:
    # NOTE: Only emit one-line telemetry to stdout (serial console), never dump prompts.
    thought_part = f" thought={thought_tokens}" if thought_tokens is not None else ""
    print(
        "[ai] "
        f"provider={provider} status={status} tag={tag or '-'} "
        f"model={requested_model} version={model_version or '-'} "
        f"tokens={prompt_tokens if prompt_tokens is not None else '-'}"
        f"/{output_tokens if output_tokens is not None else '-'}{thought_part} "
        f"latency_ms={elapsed_ms}"
    )


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except Exception:
        return None


def _usage_details(response: Any) -> tuple[int | None, int | None, int | None, int | None]:
    """Extract (prompt_tokens, output_tokens, thought_tokens, total_tokens) from a GenAI response."""
    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        return None, None, None, None
    prompt_int = _safe_int(getattr(usage, "prompt_token_count", None))
    out_int = _safe_int(getattr(usage, "candidates_token_count", None))
    thought_int = _safe_int(getattr(usage, "thoughts_token_count", None))
    total_int = _safe_int(getattr(usage, "total_token_count", None))
    if thought_int is None and total_int is not None and prompt_int is not None and out_int is not None:
        diff = total_int - prompt_int - out_int
        if diff >= 0:
            thought_int = diff
    if total_int is None and prompt_int is not None and out_int is not None:
        total_int = prompt_int + out_int + (thought_int or 0)
    return prompt_int, out_int, thought_int, total_int


def _usage_counts(response: Any) -> tuple[int | None, int | None]:
    prompt_int, out_int, _, _ = _usage_details(response)
    return prompt_int, out_int


# --------------------------------------------------------------------------- #
# 1. Google AI Studio (Free Tier)
# --------------------------------------------------------------------------- #
def get_gemini_model() -> str:
    """Base-tier model for /ai and TAXONOMY (reads AI_MODEL_BASE)."""
    return (os.getenv("AI_MODEL_BASE") or DEFAULT_GEMINI_MODEL).strip()


def get_news_intel_model() -> str:
    """Free-tier lightweight model for news fact distillation (NEWS_INTEL_MODEL -> AI_MODEL_BASE)."""
    return (os.getenv("NEWS_INTEL_MODEL") or get_gemini_model()).strip()


def is_news_intel_prompt_logging_enabled(override: bool | None = None) -> bool:
    """Control whether NEWS_INTEL free-tier calls are logged to local ai_calls.log & BigQuery ai_prompt_logs.

    Defaults to True (env NEWS_INTEL_LOG_PROMPTS) so initial verification is fully observable via parser_ai_prompt.py.
    """
    if override is not None:
        return bool(override)
    raw = (os.getenv("NEWS_INTEL_LOG_PROMPTS") or "true").strip().lower()
    return raw not in ("0", "false", "no", "off", "")


def _call_google_ai_once(
    prompt: str,
    *,
    model: str | None,
    response_schema: Any | None = None,
    temperature: float | None = None,
    system_instruction: str | None = None,
    thinking_budget: int | None = None,
) -> AIResponse:
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        raise MissingGeminiApiKeyError("GEMINI_API_KEY is not configured.")

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=GOOGLE_AI_HTTP_TIMEOUT_MS),  # 300 秒超時 (毫秒)
    )
    resolved_model = (model or get_gemini_model()).strip()
    resolved_budget = GOOGLE_AI_THINKING_BUDGET if thinking_budget is None else int(thinking_budget)
    cfg_kwargs: dict[str, Any] = {}
    if resolved_budget >= 0:
        cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=resolved_budget)
    if response_schema is not None:
        cfg_kwargs["response_mime_type"] = "application/json"
        cfg_kwargs["response_schema"] = response_schema
    if temperature is not None:
        cfg_kwargs["temperature"] = temperature
    if system_instruction is not None:
        cfg_kwargs["system_instruction"] = system_instruction

    config = types.GenerateContentConfig(**cfg_kwargs)
    response = client.models.generate_content(
        model=resolved_model,
        contents=prompt,
        config=config,
    )

    answer = getattr(response, "text", "")
    if not answer:
        raise RuntimeError("Google AI Studio returned an empty response.")

    model_version = str(getattr(response, "model_version", "") or resolved_model)
    prompt_tokens, output_tokens, thought_tokens, total_tokens = _usage_details(response)
    return AIResponse(
        provider="google_ai_studio",
        requested_model=resolved_model,
        model_version=model_version,
        text=answer,
        prompt_tokens=prompt_tokens,
        output_tokens=output_tokens,
        thought_tokens=thought_tokens,
        total_tokens=total_tokens,
    )


def call_google_ai_structured(
    prompt: str,
    *,
    response_schema: Any | None = None,
    model: str | None = None,
    temperature: float | None = 0.1,
    system_instruction: str | None = None,
    tag: str | None = None,
    task_type: str = "NEWS_INTEL",
    stock_id: str | None = None,
    custom_id: str | None = None,
    blocking_bq_log: bool = False,
    thinking_budget: int | None = None,
    log_prompts: bool | None = None,
    retry_delays: tuple[float, ...] = (8.0, 16.0),
) -> AIResponse:
    """Call Google AI Studio FREE tier ONLY with optional JSON structured output & retry/backoff.

    Strict cost guardrail: NEVER falls back to paid Vertex AI.
    Prompt/output logging to local ai_calls.log and BigQuery ai_prompt_logs is controlled by
    ``log_prompts`` (or env ``NEWS_INTEL_LOG_PROMPTS``, default True).
    """
    resolved_model = (model or get_news_intel_model()).strip()
    should_log = is_news_intel_prompt_logging_enabled(log_prompts)
    started = time.perf_counter()
    attempt_notes: list[str] = []
    last_error: BaseException | None = None
    last_meta: AIResponse | None = None

    total_attempts = 1 + len(retry_delays)
    for attempt_idx in range(total_attempts):
        try:
            meta = _call_google_ai_once(
                prompt,
                model=resolved_model,
                response_schema=response_schema,
                temperature=temperature,
                system_instruction=system_instruction,
                thinking_budget=thinking_budget,
            )
            last_meta = meta
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            _print_ai_telemetry(
                provider=meta.provider,
                tag=tag or task_type,
                requested_model=meta.requested_model,
                model_version=meta.model_version,
                prompt_tokens=meta.prompt_tokens,
                output_tokens=meta.output_tokens,
                elapsed_ms=elapsed_ms,
                status="ok",
            )
            if should_log:
                _append_ai_log(
                    _fmt_ai_log_block(
                        provider=meta.provider,
                        requested_model=meta.requested_model,
                        model_version=meta.model_version,
                        tag=tag or task_type,
                        prompt=prompt,
                        output_text=meta.text,
                        prompt_tokens=meta.prompt_tokens,
                        output_tokens=meta.output_tokens,
                        elapsed_ms=elapsed_ms,
                        attempt_notes=attempt_notes,
                        error=None,
                    )
                )
                _archive_online_call(
                    prompt=prompt,
                    meta=meta,
                    elapsed_ms=elapsed_ms,
                    tag=tag or task_type,
                    task_type=task_type,
                    stock_id=stock_id or "GENERAL",
                    custom_id=custom_id,
                    system_instruction=system_instruction,
                    blocking=blocking_bq_log,
                )
            return meta
        except MissingGeminiApiKeyError:
            raise
        except Exception as err:  # noqa: BLE001
            last_error = err
            if attempt_idx < len(retry_delays) and _is_retryable_gemini_error(err):
                delay = retry_delays[attempt_idx]
                attempt_notes.append(
                    f"@@AI_RETRY@@ attempt={attempt_idx + 1} delay={delay}s error={type(err).__name__}: {err}"
                )
                time.sleep(delay)
                continue
            break

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    _print_ai_telemetry(
        provider="google_ai_studio",
        tag=tag or task_type,
        requested_model=resolved_model,
        model_version=(last_meta.model_version if last_meta else ""),
        prompt_tokens=None,
        output_tokens=None,
        elapsed_ms=elapsed_ms,
        status="error",
    )
    if should_log and last_error is not None:
        _append_ai_log(
            _fmt_ai_log_block(
                provider="google_ai_studio",
                requested_model=resolved_model,
                model_version="",
                tag=tag or task_type,
                prompt=prompt,
                output_text="",
                prompt_tokens=None,
                output_tokens=None,
                elapsed_ms=elapsed_ms,
                attempt_notes=attempt_notes,
                error=last_error,
            )
        )
    assert last_error is not None
    raise last_error


_THREAD_LOCAL = threading.local()


def _set_last_ai_meta(meta: AIResponse) -> None:
    _THREAD_LOCAL.last_ai_meta = meta


def _pop_last_ai_meta() -> AIResponse | None:
    meta = getattr(_THREAD_LOCAL, "last_ai_meta", None)
    if meta is not None:
        try:
            delattr(_THREAD_LOCAL, "last_ai_meta")
        except Exception:
            pass
    return meta


def _call_google_ai(prompt: str, model: str | None) -> str:
    return _call_google_ai_once(prompt, model=model).text


def _generate_ai_response(prompt: str, model: str | None = None) -> str:
    """Legacy helper for tests/backward compatibility.

    It still returns text-only, but stores the last response metadata in a thread-local
    so higher-level callers (retry/fallback wrapper) can log model_version/tokens.
    """

    meta = _call_google_ai_once(prompt, model=model)
    _set_last_ai_meta(meta)
    return meta.text


def _generate_with_fallback(prompt: str, model: str | None, fallback_model: str | None) -> str:
    """Call `model` on Google AI Studio; on transient/quota/timeout errors retry or degrade to `fallback_model`.

    This keeps the legacy public behaviour for /ai and generic callers.
    """

    attempt_notes: list[str] = []
    started = time.perf_counter()
    last_meta: AIResponse | None = None
    last_error: BaseException | None = None

    def log_and_return(value: str) -> str:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if last_meta is None:
            return value
        _print_ai_telemetry(
            provider=last_meta.provider,
            tag=None,
            requested_model=last_meta.requested_model,
            model_version=last_meta.model_version,
            prompt_tokens=last_meta.prompt_tokens,
            output_tokens=last_meta.output_tokens,
            thought_tokens=last_meta.thought_tokens,
            elapsed_ms=elapsed_ms,
            status="ok",
        )
        _append_ai_log(
            _fmt_ai_log_block(
                provider=last_meta.provider,
                requested_model=last_meta.requested_model,
                model_version=last_meta.model_version,
                tag=None,
                prompt=prompt,
                output_text=value,
                prompt_tokens=last_meta.prompt_tokens,
                output_tokens=last_meta.output_tokens,
                thought_tokens=last_meta.thought_tokens,
                total_tokens=last_meta.total_tokens,
                elapsed_ms=elapsed_ms,
                attempt_notes=attempt_notes,
                error=None,
            )
        )
        _archive_online_call(
            prompt=prompt,
            meta=last_meta,
            elapsed_ms=elapsed_ms,
            tag="ask_gemini",
            task_type="GENERAL_QA",
            stock_id="GENERAL",
            blocking=False,
        )
        return value

    def log_and_raise(error: BaseException) -> None:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        _print_ai_telemetry(
            provider=(last_meta.provider if last_meta else "google_ai_studio"),
            tag=None,
            requested_model=(last_meta.requested_model if last_meta else (model or get_gemini_model())),
            model_version=(last_meta.model_version if last_meta else ""),
            prompt_tokens=(last_meta.prompt_tokens if last_meta else None),
            output_tokens=(last_meta.output_tokens if last_meta else None),
            elapsed_ms=elapsed_ms,
            status="error",
        )
        _append_ai_log(
            _fmt_ai_log_block(
                provider=(last_meta.provider if last_meta else "google_ai_studio"),
                requested_model=(last_meta.requested_model if last_meta else (model or get_gemini_model())),
                model_version=(last_meta.model_version if last_meta else ""),
                tag=None,
                prompt=prompt,
                output_text="",
                prompt_tokens=(last_meta.prompt_tokens if last_meta else None),
                output_tokens=(last_meta.output_tokens if last_meta else None),
                elapsed_ms=elapsed_ms,
                attempt_notes=attempt_notes,
                error=error,
            )
        )
        raise error

    try:
        answer = _generate_ai_response(prompt, model)
        last_meta = _pop_last_ai_meta()
        return log_and_return(answer)
    except MissingGeminiApiKeyError as error:
        # Legacy behaviour for tests: allow retry wrapper to run even if GEMINI_API_KEY isn't set.
        # When the generator is mocked, it should not depend on env vars.
        if model is None and fallback_model is None:
            try:
                answer = _generate_ai_response(prompt, model)
                last_meta = _pop_last_ai_meta()
                return log_and_return(answer)
            except Exception:
                pass
        raise
    except Exception as error:  # noqa: BLE001
        last_error = error
        if not _is_retryable_gemini_error(error):
            log_and_raise(error)
        target_model = fallback_model if fallback_model is not None else model
        if fallback_model:
            logger.warning(
                "Gemini model %s unavailable (%s); falling back to %s.",
                model,
                error,
                fallback_model,
            )
            attempt_notes.append(
                f"@@AI_FALLBACK@@ from={model or get_gemini_model()} to={fallback_model} reason={type(error).__name__}: {error}"
            )
        else:
            logger.warning(
                "Gemini model %s transient error (%s); retrying with backoff...",
                model or get_gemini_model(),
                error,
            )

    if fallback_model is not None:
        # First attempt on fallback_model immediately, then backoff on further transient errors
        retry_schedule: tuple[float | None, ...] = (*_TRANSIENT_RETRY_DELAYS_SECONDS, None)
    else:
        # Same model: sleep before each retry
        for delay in _TRANSIENT_RETRY_DELAYS_SECONDS:
            attempt_notes.append(
                f"@@AI_RETRY@@ model={target_model or get_gemini_model()} sleep={delay} reason={type(last_error).__name__}: {last_error}"
            )
            time.sleep(delay)
            try:
                answer = _generate_ai_response(prompt, target_model)
                last_meta = _pop_last_ai_meta()
                return log_and_return(answer)
            except MissingGeminiApiKeyError:
                raise
            except Exception as error:  # noqa: BLE001
                last_error = error
                if not _is_retryable_gemini_error(error):
                    log_and_raise(error)
        try:
            answer = _generate_ai_response(prompt, model=target_model)
            last_meta = _pop_last_ai_meta()
            return log_and_return(answer)
        except Exception as error:  # noqa: BLE001
            log_and_raise(error)

    for delay in retry_schedule:
        try:
            answer = _generate_ai_response(prompt, model=target_model)
            last_meta = _pop_last_ai_meta()
            return log_and_return(answer)
        except MissingGeminiApiKeyError:
            raise
        except Exception as error:  # noqa: BLE001
            last_error = error
            if delay is None or not _is_retryable_gemini_error(error):
                log_and_raise(error)
            attempt_notes.append(
                f"@@AI_RETRY@@ model={target_model or get_gemini_model()} sleep={delay} reason={type(error).__name__}: {error}"
            )
            time.sleep(delay)

    raise RuntimeError("unreachable")  # pragma: no cover


async def ask_gemini(
    prompt: str,
    *,
    model: str | None = None,
    fallback_model: str | None = None,
) -> str:
    """Ask Google AI Studio (free tier). `model` overrides AI_MODEL_BASE; `fallback_model` enables quota fallback."""
    return await asyncio.to_thread(_generate_with_fallback, prompt, model, fallback_model)


async def ask_gemini_with_meta(
    prompt: str,
    *,
    tag: str | None = None,
    model: str | None = None,
    fallback_model: str | None = None,
    retry_delays_seconds: tuple[float, ...] = _TRANSIENT_RETRY_DELAYS_SECONDS,
    fallback_retry_delays_seconds: tuple[float, ...] = _TRANSIENT_RETRY_DELAYS_SECONDS,
    retryable_predicate: Any = _is_retryable_gemini_error,
    task_type: str | None = None,
    stock_id: str | None = None,
    custom_id: str | None = None,
    blocking_bq_log: bool = False,
) -> AIResponse:
    """Ask Google AI Studio and return full response metadata.

    Used by SASD v3.5.1 paths that must show model_version and write consolidated logs.
    """

    def run() -> AIResponse:
        attempt_notes: list[str] = []
        started = time.perf_counter()
        last_error: BaseException | None = None

        resolved_model = (model or get_gemini_model()).strip()
        resolved_fallback = fallback_model.strip() if fallback_model else None

        def finish(meta: AIResponse, *, error: BaseException | None) -> AIResponse:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            _print_ai_telemetry(
                provider=meta.provider,
                tag=tag,
                requested_model=meta.requested_model,
                model_version=meta.model_version,
                prompt_tokens=meta.prompt_tokens,
                output_tokens=meta.output_tokens,
                elapsed_ms=elapsed_ms,
                status="ok" if error is None else "error",
            )
            _append_ai_log(
                _fmt_ai_log_block(
                    provider=meta.provider,
                    requested_model=meta.requested_model,
                    model_version=meta.model_version,
                    tag=tag,
                    prompt=prompt,
                    output_text=(meta.text if error is None else ""),
                    prompt_tokens=meta.prompt_tokens,
                    output_tokens=meta.output_tokens,
                    elapsed_ms=elapsed_ms,
                    attempt_notes=attempt_notes,
                    error=error,
                )
            )
            if error is None:
                _archive_online_call(
                    prompt=prompt,
                    meta=meta,
                    elapsed_ms=elapsed_ms,
                    tag=tag,
                    task_type=task_type,
                    stock_id=stock_id,
                    custom_id=custom_id,
                    system_instruction=system_instruction,
                    blocking=blocking_bq_log,
                )
            if error is not None:
                raise error
            return meta

        # Primary model retries
        meta: AIResponse | None = None
        for delay in (0.0, *retry_delays_seconds):
            if delay:
                attempt_notes.append(
                    f"@@AI_RETRY@@ model={resolved_model} sleep={delay} reason={type(last_error).__name__}: {last_error}"
                )
                time.sleep(delay)
            try:
                meta = _call_google_ai_once(prompt, model=resolved_model)
                return finish(meta, error=None)
            except MissingGeminiApiKeyError:
                raise
            except Exception as error:  # noqa: BLE001
                last_error = error
                if not retryable_predicate(error):
                    # Non-retryable: log and raise
                    base = meta or AIResponse(
                        provider="google_ai_studio",
                        requested_model=resolved_model,
                        model_version="",
                        text="",
                        prompt_tokens=None,
                        output_tokens=None,
                    )
                    return finish(base, error=error)

        # Degrade to fallback model
        if resolved_fallback is None:
            base = meta or AIResponse(
                provider="google_ai_studio",
                requested_model=resolved_model,
                model_version="",
                text="",
                prompt_tokens=None,
                output_tokens=None,
            )
            return finish(base, error=last_error or RuntimeError("Google AI Studio call failed."))

        attempt_notes.append(
            f"@@AI_FALLBACK@@ from={resolved_model} to={resolved_fallback} reason={type(last_error).__name__}: {last_error}"
        )
        for delay in (0.0, *fallback_retry_delays_seconds):
            if delay:
                attempt_notes.append(
                    f"@@AI_RETRY@@ model={resolved_fallback} sleep={delay} reason={type(last_error).__name__}: {last_error}"
                )
                time.sleep(delay)
            try:
                meta = _call_google_ai_once(prompt, model=resolved_fallback)
                return finish(meta, error=None)
            except MissingGeminiApiKeyError:
                raise
            except Exception as error:  # noqa: BLE001
                last_error = error
                if not retryable_predicate(error):
                    base = meta or AIResponse(
                        provider="google_ai_studio",
                        requested_model=resolved_fallback,
                        model_version="",
                        text="",
                        prompt_tokens=None,
                        output_tokens=None,
                    )
                    return finish(base, error=error)

        base = meta or AIResponse(
            provider="google_ai_studio",
            requested_model=resolved_fallback,
            model_version="",
            text="",
            prompt_tokens=None,
            output_tokens=None,
        )
        return finish(base, error=last_error or RuntimeError("Google AI Studio call failed."))

    return await asyncio.to_thread(run)


async def ask_gemini_diagnosis_with_meta(
    prompt: str,
    *,
    tag: str | None = None,
    master: bool = False,
    task_type: str | None = None,
    stock_id: str | None = None,
    custom_id: str | None = None,
    blocking_bq_log: bool = False,
) -> AIResponse:
    """Stage 1 單股診斷。

    Routing (2026-10):
    - master=True（/stock_ai 大師模式）：直接走 Vertex AI（AI_MODEL_MID）。
    - master=False：先走 Google AI Studio（AI_MODEL_MID）做長等待重試；若仍失敗，
      自動升級至 Vertex AI（AI_MODEL_MID）確保排程/手動單股診斷可完成。
    """

    vertex_stage1_model = get_vertex_stage1_model()
    if master:
        return await ask_vertex_ai_with_meta(
            prompt,
            tag=tag,
            model=vertex_stage1_model,
            task_type=task_type,
            stock_id=stock_id,
            custom_id=custom_id,
            blocking_bq_log=blocking_bq_log,
        )

    try:
        return await ask_gemini_with_meta(
            prompt,
            tag=tag,
            model=get_stage1_model(),
            fallback_model=get_stage1_fallback_model(),
            retry_delays_seconds=DIAG_PRIMARY_RETRY_DELAYS_SECONDS,
            fallback_retry_delays_seconds=DIAG_FALLBACK_RETRY_DELAYS_SECONDS,
            retryable_predicate=_is_diag_retryable_error,
            task_type=task_type,
            stock_id=stock_id,
            custom_id=custom_id,
            blocking_bq_log=blocking_bq_log,
        )
    except Exception as error:  # noqa: BLE001
        logger.warning(
            "Stage 1 Google AI Studio failed; escalating to Vertex AI (%s): %s",
            vertex_stage1_model,
            error,
        )
        return await ask_vertex_ai_with_meta(
            prompt,
            tag=tag,
            model=vertex_stage1_model,
            task_type=task_type,
            stock_id=stock_id,
            custom_id=custom_id,
            blocking_bq_log=blocking_bq_log,
        )


# --------------------------------------------------------------------------- #
# 2. Google Cloud Vertex AI (Paid Tier - for Stage 2 Portfolio Decision)
# --------------------------------------------------------------------------- #
def get_vertex_model() -> str:
    """Return configured mid-tier Vertex AI model (reads AI_MODEL_MID)."""
    return (os.getenv("AI_MODEL_MID") or DEFAULT_VERTEX_MODEL).strip()


def get_vertex_stage1_model() -> str:
    """Mid-tier Vertex AI model for Stage 1 /stock_ai QA and fallback (reads AI_MODEL_MID)."""
    return (os.getenv("AI_MODEL_MID") or DEFAULT_VERTEX_MODEL).strip()


def get_vertex_stage2_model() -> str:
    """High-tier Vertex AI model for AI #2, AI #3, and 07:30 Morning Brief (reads AI_MODEL_HIGH)."""
    return (os.getenv("AI_MODEL_HIGH") or DEFAULT_VERTEX_HIGH_MODEL).strip()


def get_vertex_location() -> str:
    """Return Vertex AI endpoint location (defaults to 'global' for full model availability)."""
    return (
        os.getenv("VERTEX_LOCATION")
        or DEFAULT_VERTEX_LOCATION
    ).strip()


def get_bq_location() -> str:
    """Return BigQuery location for dataset creation and queries."""
    return (
        os.getenv("BQ_LOCATION")
        or os.getenv("GOOGLE_CLOUD_LOCATION")
        or DEFAULT_BQ_LOCATION
    ).strip()


def _model_uses_thinking_level(model: str) -> bool:
    """Return True for Gemini 3+ / 4+ / Helium-series models that use thinkingLevel instead of thinkingBudget."""
    normalized = (model or "").strip().lower()
    return bool(
        re.search(
            r"(?:^|/)gemini-(?:[3-9]|\d{2,}|helium|hydrogen|neon|carbon|argon)(?:[.\-]|$)",
            normalized,
        )
    )


def _is_vertex_high_model(model: str | None) -> bool:
    resolved = (model or get_vertex_model()).strip().lower()
    high_models = {
        get_vertex_stage2_model().strip().lower(),
        DEFAULT_VERTEX_HIGH_MODEL.strip().lower(),
    }
    return resolved in high_models


def get_vertex_thinking_level(
    model: str | None = None,
    override: str | None = None,
) -> str | None:
    """Resolve Vertex AI thinkingLevel (LOW/MEDIUM/HIGH/MINIMAL) for Gemini 3+/4+ models.

    - Explicit ``override`` wins (``auto``/``unlimited``/``none``/``default``/``off`` returns None).
    - Otherwise reads ``VERTEX_HIGH_THINKING_LEVEL`` (default ``MEDIUM``) for high-tier models
      and ``VERTEX_MID_THINKING_LEVEL`` (default ``LOW``) for mid-tier models.
    """
    if override is not None:
        norm = str(override).strip().upper()
        if norm in ("", "AUTO", "UNLIMITED", "NONE", "DEFAULT", "OFF"):
            return None
        if norm in VALID_VERTEX_THINKING_LEVELS:
            return norm
        logger.warning("不支援的 Vertex thinking_level=%r，將改用預設值。", override)

    if _is_vertex_high_model(model):
        env_key = "VERTEX_HIGH_THINKING_LEVEL"
        default_val = DEFAULT_VERTEX_HIGH_THINKING_LEVEL
    else:
        env_key = "VERTEX_MID_THINKING_LEVEL"
        default_val = DEFAULT_VERTEX_MID_THINKING_LEVEL

    raw = (os.getenv(env_key) or "").strip().upper()
    if not raw:
        return default_val
    if raw in ("AUTO", "UNLIMITED", "NONE", "DEFAULT", "OFF"):
        return None
    if raw in VALID_VERTEX_THINKING_LEVELS:
        return raw
    logger.warning("環境變數 %s=%r 無效，退回預設 %s。", env_key, raw, default_val)
    return default_val


def get_vertex_thinking_budget(
    model: str | None = None,
    override: int | None = None,
) -> int | None:
    """Resolve Vertex AI thinkingBudget for legacy Gemini 2.5 models.

    - Explicit ``override`` wins (>= 0 sets thinkingBudget; < 0 omits thinkingConfig / dynamic).
    - Otherwise reads ``VERTEX_HIGH_THINKING_BUDGET`` (default 1536) when ``model`` matches
      ``AI_MODEL_HIGH`` / ``DEFAULT_VERTEX_HIGH_MODEL``, else ``VERTEX_MID_THINKING_BUDGET``
      (default 512).
    - Setting the env var to a negative integer (e.g. ``-1``) or ``auto``/``unlimited``/``none``
      omits ``thinkingConfig`` so the model falls back to its default dynamic thinking.
    """
    if override is not None:
        val = int(override)
        return val if val >= 0 else None

    if _is_vertex_high_model(model):
        env_key = "VERTEX_HIGH_THINKING_BUDGET"
        default_val = DEFAULT_VERTEX_HIGH_THINKING_BUDGET
    else:
        env_key = "VERTEX_MID_THINKING_BUDGET"
        default_val = DEFAULT_VERTEX_MID_THINKING_BUDGET

    raw = (os.getenv(env_key) or "").strip().lower()
    if not raw:
        return default_val
    if raw in ("auto", "unlimited", "none", "default", "off"):
        return None
    try:
        parsed = int(raw)
    except ValueError:
        return default_val
    return parsed if parsed >= 0 else None


def resolve_vertex_thinking_config(
    model: str | None = None,
    *,
    thinking_level: str | None = None,
    thinking_budget: int | None = None,
) -> dict[str, Any] | None:
    """Resolve Vertex AI thinkingConfig dict (``thinkingLevel`` or ``thinkingBudget``) for Online & Batch.

    - Gemini 3+/4+ models reject ``thinkingBudget`` and require ``thinkingLevel``.
    - Legacy Gemini 2.5 models use ``thinkingBudget`` unless ``VERTEX_*_THINKING_LEVEL`` or
      ``thinking_level`` is explicitly set.
    """
    resolved_model = (model or get_vertex_model()).strip()

    if thinking_level is not None:
        lvl = get_vertex_thinking_level(resolved_model, override=thinking_level)
        return {"thinkingLevel": lvl} if lvl else None

    if thinking_budget is not None:
        val = int(thinking_budget)
        if val < 0:
            return None
        if _model_uses_thinking_level(resolved_model):
            # Gemini 4 (e.g. gemini-4-hydrogen) does not support thinkingBudget or MINIMAL;
            # safely map legacy numeric budget overrides to valid thinkingLevel tiers.
            if val <= 512:
                mapped = "LOW"
            elif val <= 2048:
                mapped = "MEDIUM"
            else:
                mapped = "HIGH"
            return {"thinkingLevel": mapped}
        return {"thinkingBudget": val}

    is_high = _is_vertex_high_model(resolved_model)
    level_env_key = "VERTEX_HIGH_THINKING_LEVEL" if is_high else "VERTEX_MID_THINKING_LEVEL"
    budget_env_key = "VERTEX_HIGH_THINKING_BUDGET" if is_high else "VERTEX_MID_THINKING_BUDGET"
    has_level_env = bool((os.getenv(level_env_key) or "").strip())

    if has_level_env or _model_uses_thinking_level(resolved_model):
        if not has_level_env:
            raw_budget = (os.getenv(budget_env_key) or "").strip().lower()
            if raw_budget in ("auto", "unlimited", "none", "default", "off", "-1"):
                return None
        lvl = get_vertex_thinking_level(resolved_model)
        return {"thinkingLevel": lvl} if lvl else None

    budget = get_vertex_thinking_budget(resolved_model)
    return {"thinkingBudget": budget} if budget is not None else None


def _call_vertex_ai_once(
    prompt: str,
    *,
    model: str | None = None,
    response_schema: Any | None = None,
    system_instruction: str | None = None,
    temperature: float | None = None,
    thinking_level: str | None = None,
    thinking_budget: int | None = None,
) -> AIResponse:
    project_id = (os.getenv("GOOGLE_CLOUD_PROJECT_ID") or "").strip()
    location = get_vertex_location()
    vertex_api_key = (os.getenv("VERTEX_API_KEY") or "").strip() or None

    if not project_id:
        raise MissingVertexConfigError("GOOGLE_CLOUD_PROJECT_ID is not configured.")

    resolved_model = (model or get_vertex_model()).strip()
    client_kwargs: dict[str, Any] = {
        "vertexai": True,
        "project": project_id,
        "location": location,
    }
    if vertex_api_key:
        client_kwargs["api_key"] = vertex_api_key

    client = genai.Client(**client_kwargs)
    gen_kwargs: dict[str, Any] = {
        "model": resolved_model,
        "contents": prompt,
    }
    thinking_cfg = resolve_vertex_thinking_config(
        resolved_model,
        thinking_level=thinking_level,
        thinking_budget=thinking_budget,
    )
    cfg_kwargs: dict[str, Any] = {}
    if thinking_cfg is not None:
        if "thinkingLevel" in thinking_cfg:
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level=thinking_cfg["thinkingLevel"]
            )
        elif "thinkingBudget" in thinking_cfg:
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_budget=thinking_cfg["thinkingBudget"]
            )
    if response_schema is not None:
        cfg_kwargs["response_mime_type"] = "application/json"
        cfg_kwargs["response_schema"] = response_schema
    if system_instruction is not None:
        cfg_kwargs["system_instruction"] = system_instruction
    if temperature is not None:
        cfg_kwargs["temperature"] = temperature
    if cfg_kwargs:
        gen_kwargs["config"] = types.GenerateContentConfig(**cfg_kwargs)

    response = client.models.generate_content(**gen_kwargs)
    answer = getattr(response, "text", "")
    if not answer:
        raise RuntimeError("Vertex AI returned an empty response.")

    model_version = str(getattr(response, "model_version", "") or resolved_model)
    prompt_tokens, output_tokens, thought_tokens, total_tokens = _usage_details(response)
    return AIResponse(
        provider="vertex_ai",
        requested_model=resolved_model,
        model_version=model_version,
        text=answer,
        prompt_tokens=prompt_tokens,
        output_tokens=output_tokens,
        thought_tokens=thought_tokens,
        total_tokens=total_tokens,
    )


def _generate_vertex_ai_response(prompt: str, model: str | None = None) -> str:
    """Legacy helper for tests/backward compatibility.

    It still returns text-only, but stores the last response metadata in a thread-local
    so higher-level callers (retry wrapper) can log model_version/tokens.
    """

    meta = _call_vertex_ai_once(prompt, model=model)
    _set_last_ai_meta(meta)
    return meta.text


def _generate_vertex_with_retry(prompt: str, model: str | None = None) -> str:
    """Call Vertex AI with transient-error retries ONLY within Vertex AI.

    Never degrades to free-tier Google AI Studio so portfolio decision quality stays guaranteed.
    """

    attempt_notes: list[str] = []
    started = time.perf_counter()
    last_meta: AIResponse | None = None
    last_error: BaseException | None = None

    resolved_model = (model or get_vertex_model()).strip()

    def log_and_return(value: str) -> str:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if last_meta is None:
            return value
        _print_ai_telemetry(
            provider=last_meta.provider,
            tag=None,
            requested_model=last_meta.requested_model,
            model_version=last_meta.model_version,
            prompt_tokens=last_meta.prompt_tokens,
            output_tokens=last_meta.output_tokens,
            thought_tokens=last_meta.thought_tokens,
            elapsed_ms=elapsed_ms,
            status="ok",
        )
        _append_ai_log(
            _fmt_ai_log_block(
                provider=last_meta.provider,
                requested_model=last_meta.requested_model,
                model_version=last_meta.model_version,
                tag=None,
                prompt=prompt,
                output_text=value,
                prompt_tokens=last_meta.prompt_tokens,
                output_tokens=last_meta.output_tokens,
                thought_tokens=last_meta.thought_tokens,
                total_tokens=last_meta.total_tokens,
                elapsed_ms=elapsed_ms,
                attempt_notes=attempt_notes,
                error=None,
            )
        )
        _archive_online_call(
            prompt=prompt,
            meta=last_meta,
            elapsed_ms=elapsed_ms,
            tag="ask_vertex_ai",
            task_type="GENERAL_QA",
            stock_id="GENERAL",
            blocking=False,
        )
        return value

    def log_and_raise(error: BaseException) -> None:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        _print_ai_telemetry(
            provider=(last_meta.provider if last_meta else "vertex_ai"),
            tag=None,
            requested_model=(last_meta.requested_model if last_meta else resolved_model),
            model_version=(last_meta.model_version if last_meta else ""),
            prompt_tokens=(last_meta.prompt_tokens if last_meta else None),
            output_tokens=(last_meta.output_tokens if last_meta else None),
            elapsed_ms=elapsed_ms,
            status="error",
        )
        _append_ai_log(
            _fmt_ai_log_block(
                provider=(last_meta.provider if last_meta else "vertex_ai"),
                requested_model=(last_meta.requested_model if last_meta else resolved_model),
                model_version=(last_meta.model_version if last_meta else ""),
                tag=None,
                prompt=prompt,
                output_text="",
                prompt_tokens=(last_meta.prompt_tokens if last_meta else None),
                output_tokens=(last_meta.output_tokens if last_meta else None),
                elapsed_ms=elapsed_ms,
                attempt_notes=attempt_notes,
                error=error,
            )
        )
        raise error

    for delay in (*_TRANSIENT_RETRY_DELAYS_SECONDS, None):
        try:
            answer = _generate_vertex_ai_response(prompt, model=resolved_model)
            last_meta = _pop_last_ai_meta()
            return log_and_return(answer)
        except MissingVertexConfigError:
            raise
        except Exception as error:  # noqa: BLE001
            last_error = error
            if delay is None or not _is_retryable_gemini_error(error):
                log_and_raise(error)
            logger.warning(
                "Vertex AI model %s transient error (%s); retrying in %.1fs...",
                resolved_model,
                error,
                delay,
            )
            attempt_notes.append(
                f"@@AI_RETRY@@ model={resolved_model} sleep={delay} reason={type(error).__name__}: {error}"
            )
            time.sleep(delay)

    raise RuntimeError("unreachable")  # pragma: no cover


async def ask_vertex_ai(
    prompt: str,
    *,
    model: str | None = None,
) -> str:
    """Ask Google Cloud Vertex AI (paid tier) for high-reliability decision tasks."""
    return await asyncio.to_thread(_generate_vertex_with_retry, prompt, model)


async def ask_vertex_ai_with_meta(
    prompt: str,
    *,
    tag: str | None = None,
    model: str | None = None,
    task_type: str | None = None,
    stock_id: str | None = None,
    custom_id: str | None = None,
    response_schema: Any | None = None,
    system_instruction: str | None = None,
    temperature: float | None = None,
    thinking_level: str | None = None,
    thinking_budget: int | None = None,
    blocking_bq_log: bool = False,
) -> AIResponse:
    """Ask Vertex AI and return response metadata; never falls back to Google AI Studio."""

    def run() -> AIResponse:
        attempt_notes: list[str] = []
        started = time.perf_counter()
        last_error: BaseException | None = None
        resolved_model = (model or get_vertex_model()).strip()

        for delay in (0.0, *_TRANSIENT_RETRY_DELAYS_SECONDS):
            if delay:
                attempt_notes.append(
                    f"@@AI_RETRY@@ model={resolved_model} sleep={delay} reason={type(last_error).__name__}: {last_error}"
                )
                time.sleep(delay)
            try:
                meta = _call_vertex_ai_once(
                    prompt,
                    model=resolved_model,
                    response_schema=response_schema,
                    system_instruction=system_instruction,
                    temperature=temperature,
                    thinking_level=thinking_level,
                    thinking_budget=thinking_budget,
                )
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                _print_ai_telemetry(
                    provider=meta.provider,
                    tag=tag,
                    requested_model=meta.requested_model,
                    model_version=meta.model_version,
                    prompt_tokens=meta.prompt_tokens,
                    output_tokens=meta.output_tokens,
                    thought_tokens=meta.thought_tokens,
                    elapsed_ms=elapsed_ms,
                    status="ok",
                )
                _append_ai_log(
                    _fmt_ai_log_block(
                        provider=meta.provider,
                        requested_model=meta.requested_model,
                        model_version=meta.model_version,
                        tag=tag,
                        prompt=prompt,
                        output_text=meta.text,
                        prompt_tokens=meta.prompt_tokens,
                        output_tokens=meta.output_tokens,
                        thought_tokens=meta.thought_tokens,
                        total_tokens=meta.total_tokens,
                        elapsed_ms=elapsed_ms,
                        attempt_notes=attempt_notes,
                        error=None,
                    )
                )
                _archive_online_call(
                    prompt=prompt,
                    meta=meta,
                    elapsed_ms=elapsed_ms,
                    tag=tag,
                    task_type=task_type,
                    stock_id=stock_id,
                    custom_id=custom_id,
                    system_instruction=system_instruction,
                    blocking=blocking_bq_log,
                )
                return meta
            except MissingVertexConfigError:
                raise
            except Exception as error:  # noqa: BLE001
                last_error = error
                if not _is_retryable_gemini_error(error):
                    break

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        _print_ai_telemetry(
            provider="vertex_ai",
            tag=tag,
            requested_model=resolved_model,
            model_version="",
            prompt_tokens=None,
            output_tokens=None,
            elapsed_ms=elapsed_ms,
            status="error",
        )
        _append_ai_log(
            _fmt_ai_log_block(
                provider="vertex_ai",
                requested_model=resolved_model,
                model_version="",
                tag=tag,
                prompt=prompt,
                output_text="",
                prompt_tokens=None,
                output_tokens=None,
                elapsed_ms=elapsed_ms,
                attempt_notes=attempt_notes,
                error=last_error,
            )
        )
        raise last_error or RuntimeError("Vertex AI call failed.")

    return await asyncio.to_thread(run)


# --------------------------------------------------------------------------- #
# 2b. Vertex AI Batch Prediction (SASD v5.4.0: BigQuery staging, 50% discount)
#     + centralized BigQuery AI prompt log (ai_prompt_logs)
# --------------------------------------------------------------------------- #
AiCallResult = AIResponse

DEFAULT_BQ_STAGING_DATASET = "vertex_batch_staging"
DEFAULT_BQ_PERM_DATASET = "discord_service"
DEFAULT_BQ_PERM_TABLE = "ai_prompt_logs"
STAGING_TABLE_EXPIRATION_DAYS = 5
STAGING_TABLE_EXPIRATION_MS = STAGING_TABLE_EXPIRATION_DAYS * 24 * 60 * 60 * 1000  # 432,000,000
_BATCH_FAILED_STATES = ("JOB_STATE_FAILED", "JOB_STATE_CANCELLED", "JOB_STATE_EXPIRED")


def _ensure_gcp_credentials_env() -> None:
    """Auto-mount service account key for ADC when GOOGLE_APPLICATION_CREDENTIALS is unset/invalid."""
    current = (os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
    if current and Path(current).is_file():
        return
    root = Path(__file__).resolve().parent.parent
    for candidate in (root / "certs" / "sheetbot.json", Path("./sheetbot.json"), root / "sheetbot.json"):
        if candidate.is_file():
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(candidate.resolve())
            return
    # On a GCP VM the metadata-service account may be used; do not raise here.


def is_vertex_batch_enabled(config_override: bool | None = None) -> bool:
    """Combine an explicit override (CLI / scanner config) with env VERTEX_BATCH_ENABLED (default True)."""
    if config_override is not None:
        return bool(config_override)
    raw = (os.getenv("VERTEX_BATCH_ENABLED") or "true").strip().lower()
    return raw not in ("0", "false", "no", "off", "")


def get_vertex_batch_location() -> str:
    """Return Vertex AI Batch endpoint location (defaults to 'global' for full model availability)."""
    return (
        os.getenv("VERTEX_BATCH_LOCATION")
        or os.getenv("VERTEX_LOCATION")
        or DEFAULT_VERTEX_LOCATION
    ).strip()


def get_vertex_batch_stage1_model() -> str:
    """Mid-tier Vertex AI Batch model for Stage 1 diagnosis (reads AI_MODEL_MID)."""
    return (os.getenv("AI_MODEL_MID") or DEFAULT_VERTEX_MODEL).strip()


def get_vertex_batch_stage2_model() -> str:
    """High-tier Vertex AI Batch model for AI #2 / AI #3 / 07:30 Morning Brief (reads AI_MODEL_HIGH)."""
    return (os.getenv("AI_MODEL_HIGH") or DEFAULT_VERTEX_HIGH_MODEL).strip()


DEFAULT_VERTEX_BATCH_POLL_SECONDS = 60.0


def get_vertex_batch_poll_seconds(config_override: float | None = None) -> float:
    """Return Vertex AI Batch polling interval in seconds (default 60s)."""
    if config_override is not None and float(config_override) >= 0:
        return float(config_override)
    raw = (os.getenv("VERTEX_BATCH_POLL_SECONDS") or "").strip()
    if raw:
        try:
            val = float(raw)
            if val >= 0:
                return val
        except ValueError:
            pass
    return DEFAULT_VERTEX_BATCH_POLL_SECONDS


def get_vertex_batch_timeout_seconds(config_override: float | None = None) -> float:
    """Return Vertex AI Batch polling timeout in seconds (default 7200s / 2 hours)."""
    if config_override is not None and float(config_override) > 0:
        return float(config_override)
    raw = (os.getenv("VERTEX_BATCH_TIMEOUT_SECONDS") or "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_VERTEX_BATCH_TIMEOUT_SECONDS


def get_bq_staging_dataset() -> str:
    return (os.getenv("BQ_STAGING_DATASET") or DEFAULT_BQ_STAGING_DATASET).strip()


def get_bq_perm_dataset() -> str:
    return (os.getenv("BQ_PERM_DATASET") or DEFAULT_BQ_PERM_DATASET).strip()


def get_bq_perm_table() -> str:
    return (os.getenv("BQ_PERM_TABLE") or DEFAULT_BQ_PERM_TABLE).strip()


def _batch_extract_text(response: Any) -> str:
    if not isinstance(response, dict):
        return ""
    candidates = response.get("candidates") or []
    if not candidates:
        return ""
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))


def ensure_staging_dataset(bq_client: Any, project_id: str, dataset_id: str, location: str) -> Any:
    """確保 vertex_batch_staging 資料集存在，並鎖定 5 天自動銷毀屬性。"""
    from google.cloud import bigquery

    dataset_ref = bigquery.DatasetReference(project_id, dataset_id)
    try:
        dataset = bq_client.get_dataset(dataset_ref)
        if dataset.default_table_expiration_ms != STAGING_TABLE_EXPIRATION_MS:
            dataset.default_table_expiration_ms = STAGING_TABLE_EXPIRATION_MS
            dataset = bq_client.update_dataset(dataset, ["default_table_expiration_ms"])
    except Exception:  # noqa: BLE001  (NotFound or transient → try to create)
        dataset = bigquery.Dataset(dataset_ref)
        dataset.location = location
        dataset.default_table_expiration_ms = STAGING_TABLE_EXPIRATION_MS
        dataset = bq_client.create_dataset(dataset, exists_ok=True)
    return dataset


def extract_prompt_log_record(
    row: dict,
    duration_sec: float,
    created_at: datetime,
    default_model: str,
    call_mode: str = "VERTEX_BATCH",
) -> dict:
    """精準對齊 discord_service.ai_prompt_logs 15 個欄位結構（含 thought_tokens 與 system_instruction）。"""
    request_raw = row.get("request", {})
    if isinstance(request_raw, str):
        try:
            request_obj = json.loads(request_raw)
        except Exception:  # noqa: BLE001
            request_obj = {}
    else:
        request_obj = request_raw or {}
    if not isinstance(request_obj, dict):
        request_obj = {}

    if row.get("system_instruction"):
        system_instruction: str | None = str(row["system_instruction"])
    else:
        sys_obj = request_obj.get("systemInstruction") or request_obj.get("system_instruction")
        if isinstance(sys_obj, str):
            system_instruction = sys_obj or None
        elif isinstance(sys_obj, dict):
            sys_parts = [
                str(p["text"])
                for p in (sys_obj.get("parts") or [])
                if isinstance(p, dict) and p.get("text")
            ]
            system_instruction = "\n".join(sys_parts) if sys_parts else None
        else:
            system_instruction = None

    if row.get("prompt_text"):
        prompt_text = str(row["prompt_text"])
    else:
        prompt_text_parts: list[str] = []
        for content in request_obj.get("contents", []) or []:
            for part in (content or {}).get("parts", []) or []:
                if isinstance(part, dict) and "text" in part:
                    prompt_text_parts.append(part["text"])
        prompt_text = "\n".join(prompt_text_parts)

    response_raw_val = row.get("response", {})
    if isinstance(response_raw_val, str):
        try:
            response_obj = json.loads(response_raw_val)
        except Exception:  # noqa: BLE001
            response_obj = {}
        response_raw_str = response_raw_val
    else:
        response_obj = response_raw_val or {}
        response_raw_str = json.dumps(response_obj, ensure_ascii=False, default=str)
    if not isinstance(response_obj, dict):
        response_obj = {}

    candidates = response_obj.get("candidates") or []
    resp_text_parts: list[str] = []
    if candidates and isinstance(candidates, list):
        first_candidate = candidates[0]
        content_obj = first_candidate.get("content") or {}
        for p in content_obj.get("parts") or []:
            if isinstance(p, dict) and "text" in p:
                resp_text_parts.append(p["text"])
    response_text = "\n".join(resp_text_parts)
    if not response_text and row.get("response_text"):
        response_text = str(row["response_text"])

    usage = response_obj.get("usageMetadata") or {}
    prompt_tokens = int(usage.get("promptTokenCount") or row.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("candidatesTokenCount") or row.get("completion_tokens") or 0)
    raw_thoughts = usage.get("thoughtsTokenCount")
    if raw_thoughts is None:
        raw_thoughts = row.get("thought_tokens")
    raw_total = usage.get("totalTokenCount")
    if raw_thoughts is not None:
        thought_tokens = int(raw_thoughts)
        total_tokens = int(raw_total) if raw_total is not None else (prompt_tokens + completion_tokens + thought_tokens)
    else:
        total_tokens = int(raw_total) if raw_total is not None else (prompt_tokens + completion_tokens)
        thought_tokens = max(0, total_tokens - prompt_tokens - completion_tokens)
    model_name = str(response_obj.get("modelVersion") or row.get("model_name") or default_model)

    return {
        "custom_id": str(row.get("custom_id") or "UNKNOWN"),
        "created_at": created_at.isoformat(),
        "call_mode": call_mode,
        "task_type": str(row.get("task_type") or "STAGE2_DIAGNOSIS"),
        "stock_id": str(row.get("stock_id") or "UNKNOWN"),
        "model_name": model_name,
        "duration_sec": round(float(duration_sec), 2),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "thought_tokens": thought_tokens,
        "total_tokens": total_tokens,
        "prompt_text": prompt_text,
        "response_text": response_text,
        "response_raw": response_raw_str,
        "system_instruction": system_instruction,
    }


def save_to_permanent_logs(bq_client: Any, project_id: str, records: list[dict]) -> float:
    """透過免費 Batch Load Job（嚴禁 insert_rows_json）將紀錄追加至永久日誌表；失敗只記 Warning。"""
    if not records:
        return 0.0
    from google.cloud import bigquery

    t_start = time.perf_counter()
    full_table_id = f"{project_id}.{get_bq_perm_dataset()}.{get_bq_perm_table()}"
    try:
        job_config = bigquery.LoadJobConfig(
            schema=[
                bigquery.SchemaField("custom_id", "STRING", mode="NULLABLE"),
                bigquery.SchemaField("created_at", "TIMESTAMP", mode="NULLABLE"),
                bigquery.SchemaField("call_mode", "STRING", mode="NULLABLE"),
                bigquery.SchemaField("task_type", "STRING", mode="NULLABLE"),
                bigquery.SchemaField("stock_id", "STRING", mode="NULLABLE"),
                bigquery.SchemaField("model_name", "STRING", mode="NULLABLE"),
                bigquery.SchemaField("duration_sec", "FLOAT", mode="NULLABLE"),
                bigquery.SchemaField("prompt_tokens", "INTEGER", mode="NULLABLE"),
                bigquery.SchemaField("completion_tokens", "INTEGER", mode="NULLABLE"),
                bigquery.SchemaField("thought_tokens", "INTEGER", mode="NULLABLE"),
                bigquery.SchemaField("total_tokens", "INTEGER", mode="NULLABLE"),
                bigquery.SchemaField("prompt_text", "STRING", mode="NULLABLE"),
                bigquery.SchemaField("response_text", "STRING", mode="NULLABLE"),
                bigquery.SchemaField("response_raw", "STRING", mode="NULLABLE"),
                bigquery.SchemaField("system_instruction", "STRING", mode="NULLABLE"),
            ],
            write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
            schema_update_options=[bigquery.SchemaUpdateOption.ALLOW_FIELD_ADDITION],
        )
        load_job = bq_client.load_table_from_json(records, full_table_id, job_config=job_config)
        load_job.result()
        logger.info("已成功歸檔 %d 筆 AI 日誌至 BigQuery %s (耗時 %.2fs)", len(records), full_table_id, time.perf_counter() - t_start)
    except Exception as exc:  # noqa: BLE001  (non-blocking telemetry)
        logger.warning("寫入 BigQuery 永久日誌表失敗: %s", exc)
        print(f"[warn] 寫入 BigQuery 永久日誌表失敗: {exc}", file=sys.stderr, flush=True)
    return time.perf_counter() - t_start


def _bq_logging_enabled() -> bool:
    raw = (os.getenv("BQ_LOG_ENABLED") or "true").strip().lower()
    return raw not in ("0", "false", "no", "off", "")


def _infer_stock_id_from_tag(tag: str | None) -> str:
    if tag and ":" in tag:
        tail = tag.rsplit(":", 1)[-1].strip()
        if tail:
            return tail
    return "UNKNOWN"


def _archive_online_call_sync(
    *,
    prompt: str,
    meta: AIResponse,
    elapsed_sec: float,
    tag: str | None,
    task_type: str | None,
    stock_id: str | None,
    custom_id: str | None,
    system_instruction: str | None = None,
) -> None:
    try:
        from google.cloud import bigquery

        _ensure_gcp_credentials_env()
        project_id = (os.getenv("GOOGLE_CLOUD_PROJECT_ID") or "").strip()
        if not project_id:
            return
        bq_location = get_bq_location()
        now_utc = datetime.now(timezone.utc)
        prompt_tokens = int(meta.prompt_tokens or 0)
        completion_tokens = int(meta.output_tokens or 0)
        thought_tokens = int(meta.thought_tokens or 0)
        total_tokens = (
            int(meta.total_tokens)
            if meta.total_tokens is not None
            else (prompt_tokens + completion_tokens + thought_tokens)
        )
        usage_meta_payload: dict[str, int] = {
            "promptTokenCount": prompt_tokens,
            "candidatesTokenCount": completion_tokens,
            "totalTokenCount": total_tokens,
        }
        if meta.thought_tokens is not None or thought_tokens > 0:
            usage_meta_payload["thoughtsTokenCount"] = thought_tokens
        record = {
            "custom_id": custom_id or f"ONLINE_{now_utc.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}",
            "created_at": now_utc.isoformat(),
            "call_mode": "ONLINE_GEMINI",
            "task_type": task_type or (tag.split(":", 1)[0] if tag else "ONLINE_QUERY"),
            "stock_id": stock_id or _infer_stock_id_from_tag(tag),
            "model_name": meta.model_version or meta.requested_model,
            "duration_sec": round(float(elapsed_sec), 2),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "thought_tokens": thought_tokens,
            "total_tokens": total_tokens,
            "prompt_text": prompt,
            "response_text": meta.text,
            "response_raw": json.dumps(
                {
                    "provider": meta.provider,
                    "modelVersion": meta.model_version,
                    "text": meta.text,
                    "usageMetadata": usage_meta_payload,
                },
                ensure_ascii=False,
            ),
            "system_instruction": str(system_instruction) if system_instruction else None,
        }
        bq_client = bigquery.Client(project=project_id, location=bq_location)
        save_to_permanent_logs(bq_client, project_id, [record])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Online AI 呼叫歸檔至 BigQuery 失敗: %s", exc)


_ARCHIVE_THREADS_LOCK = threading.Lock()
_ARCHIVE_THREADS: list[threading.Thread] = []


def flush_bq_archives(timeout_seconds: float = 45.0) -> None:
    """Wait for all pending background BigQuery archive threads to complete.

    Registered via ``atexit`` to guarantee that short-lived CLI / systemd oneshot
    scripts (such as taishin-morning-brief) never drop records due to daemon thread kill.
    """
    with _ARCHIVE_THREADS_LOCK:
        active = [t for t in _ARCHIVE_THREADS if t.is_alive()]
    if not active:
        return
    logger.info("正在等待 %d 個 BigQuery 歸檔執行緒完成寫入 (timeout=%.1fs)...", len(active), timeout_seconds)
    deadline = time.perf_counter() + timeout_seconds
    for t in active:
        remain = max(0.1, deadline - time.perf_counter())
        t.join(timeout=remain)
    with _ARCHIVE_THREADS_LOCK:
        remaining = [t for t in _ARCHIVE_THREADS if t.is_alive()]
        _ARCHIVE_THREADS[:] = remaining
    if remaining:
        logger.warning("仍有 %d 個 BigQuery 歸檔執行緒在超時前未完成", len(remaining))


atexit.register(flush_bq_archives)


def _archive_online_call(
    *,
    prompt: str,
    meta: AIResponse,
    elapsed_ms: int,
    tag: str | None = None,
    task_type: str | None = None,
    stock_id: str | None = None,
    custom_id: str | None = None,
    system_instruction: str | None = None,
    blocking: bool = False,
) -> None:
    """Archive one ONLINE_GEMINI call to BigQuery; never raises.

    If ``blocking=True``, synchronously awaits BigQuery load job completion (like Vertex Batch).
    Otherwise spawns a daemon thread tracked by ``_ARCHIVE_THREADS`` and flushed at exit.
    """
    if not _bq_logging_enabled():
        return
    kwargs = {
        "prompt": prompt,
        "meta": meta,
        "elapsed_sec": elapsed_ms / 1000.0,
        "tag": tag,
        "task_type": task_type,
        "stock_id": stock_id,
        "custom_id": custom_id,
        "system_instruction": system_instruction,
    }
    if blocking:
        try:
            _archive_online_call_sync(**kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.warning("同步寫入 BigQuery 永久日誌失敗: %s", exc)
        return

    try:
        t = threading.Thread(
            target=_archive_online_call_sync,
            kwargs=kwargs,
            daemon=True,
        )
        t.start()
        with _ARCHIVE_THREADS_LOCK:
            _ARCHIVE_THREADS.append(t)
    except Exception as exc:  # noqa: BLE001
        logger.warning("無法啟動 BigQuery 歸檔執行緒: %s", exc)


def _extract_batch_row_error(status_val: Any) -> str:
    """Extract a concise human-readable error message from a Vertex Batch output row ``status``."""
    if status_val is None:
        return ""
    raw = str(status_val).strip()
    if not raw or raw in ("{}", "null", "None"):
        return ""
    msg = raw
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                code = obj.get("code")
                parsed_msg = str(obj.get("message") or "").strip()
                if parsed_msg:
                    msg = f"(code={code}) {parsed_msg}" if code is not None else parsed_msg
                elif not obj:
                    return ""
        except Exception:  # noqa: BLE001
            pass
    # Strip internal Google RPC stack trace noise for readable journalctl output.
    for sep in ("; RPC to ", "=== Source Location Trace: ==="):
        if sep in msg:
            msg = msg.split(sep, 1)[0].strip()
    if len(msg) > 300:
        msg = msg[:297] + "..."
    return msg


def _serialize_vertex_batch_response_schema(response_schema: Any | None) -> dict[str, Any] | None:
    """Serialize a Pydantic model / Schema / dict into Vertex Batch ``generationConfig.responseSchema``."""
    if response_schema is None:
        return None
    if isinstance(response_schema, Mapping):
        return dict(response_schema)
    try:
        from google.genai import _transformers as genai_transformers

        schema_obj = genai_transformers.t_schema(None, response_schema)
        if schema_obj is not None:
            return schema_obj.model_dump(by_alias=True, exclude_none=True, mode="json")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Vertex Batch response_schema 透過 google.genai 轉換失敗，改用備援解析: %s", exc)
    if hasattr(response_schema, "model_dump"):
        return response_schema.model_dump(by_alias=True, exclude_none=True, mode="json")
    if hasattr(response_schema, "model_json_schema"):
        return dict(response_schema.model_json_schema())
    raise TypeError(f"Unsupported response_schema type for Vertex Batch: {type(response_schema)!r}")


def _run_vertex_batch_sync(
    requests_map: Mapping[str, str],
    *,
    target_model: str,
    job_prefix: str,
    poll_interval_seconds: float,
    temperature: float | None,
    thinking_level: str | None,
    thinking_budget: int | None,
    response_schema: Any | None,
    task_type: str,
    stock_ids: Mapping[str, str] | None,
    timeout_seconds: float,
) -> dict[str, dict]:
    """Blocking BigQuery-backed Vertex batch run. Returns {custom_id: perm-log record}."""
    from google.cloud import bigquery
    from google.genai.types import CreateBatchJobConfig

    _ensure_gcp_credentials_env()
    project_id = (os.getenv("GOOGLE_CLOUD_PROJECT_ID") or "").strip()
    if not project_id:
        raise MissingVertexConfigError("GOOGLE_CLOUD_PROJECT_ID is not configured.")
    bq_location = get_bq_location()
    batch_location = get_vertex_batch_location()
    staging_dataset = get_bq_staging_dataset()

    job_seq_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}"
    input_table_id = f"input_{job_seq_id}"
    output_table_id = f"predictions_{job_seq_id}"

    bq_client = bigquery.Client(project=project_id, location=bq_location)
    ai_client = genai.Client(vertexai=True, project=project_id, location=batch_location)

    # --- Stage 1: dedicated input table (WRITE_TRUNCATE batch load, free) ---
    ensure_staging_dataset(bq_client, project_id, staging_dataset, bq_location)
    input_table_ref = bigquery.TableReference(
        bigquery.DatasetReference(project_id, staging_dataset), input_table_id
    )
    schema = [
        bigquery.SchemaField("custom_id", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("stock_id", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("task_type", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("request", "STRING", mode="REQUIRED"),
    ]
    thinking_cfg = resolve_vertex_thinking_config(
        target_model,
        thinking_level=thinking_level,
        thinking_budget=thinking_budget,
    )
    serialized_schema = _serialize_vertex_batch_response_schema(response_schema)
    rows_to_load: list[dict] = []
    custom_id_meta: dict[str, dict[str, str]] = {}
    for custom_id, prompt in requests_map.items():
        cid = str(custom_id)
        sid = str((stock_ids or {}).get(cid) or cid)
        req_dict: dict[str, Any] = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        gen_cfg: dict[str, Any] = {}
        if temperature is not None:
            gen_cfg["temperature"] = temperature
        if thinking_cfg is not None:
            gen_cfg["thinkingConfig"] = dict(thinking_cfg)
        if serialized_schema is not None:
            gen_cfg["responseMimeType"] = "application/json"
            gen_cfg["responseSchema"] = serialized_schema
        if gen_cfg:
            req_dict["generationConfig"] = gen_cfg
        custom_id_meta[cid] = {"stock_id": sid, "task_type": task_type}
        rows_to_load.append(
            {
                "custom_id": cid,
                "stock_id": sid,
                "task_type": task_type,
                "request": json.dumps(req_dict, ensure_ascii=False),
            }
        )

    load_cfg = bigquery.LoadJobConfig(
        schema=schema, write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE
    )
    bq_client.load_table_from_json(rows_to_load, input_table_ref, job_config=load_cfg).result()

    # Explicit 5-day expiry (double insurance on top of dataset default).
    tbl = bq_client.get_table(input_table_ref)
    tbl.expires = datetime.now(timezone.utc) + timedelta(days=STAGING_TABLE_EXPIRATION_DAYS)
    bq_client.update_table(tbl, ["expires"])

    bq_input_uri = f"bq://{project_id}.{staging_dataset}.{input_table_id}"
    bq_dest_uri = f"bq://{project_id}.{staging_dataset}.{output_table_id}"

    # --- Stage 2: submit batch job ---
    batch_job = ai_client.batches.create(
        model=target_model,
        src=bq_input_uri,
        config=CreateBatchJobConfig(dest=bq_dest_uri, display_name=f"{job_prefix}_{job_seq_id}"),
    )
    job_name = str(batch_job.name)
    print(f"[vertex-batch] Job 已建立: {job_name} (模型: {target_model}, 筆數: {len(requests_map)}, seq: {job_seq_id})")

    loc_match = re.search(r"/locations/([^/]+)/", job_name)
    job_location = loc_match.group(1) if loc_match else batch_location
    query_client = (
        ai_client
        if job_location == batch_location
        else genai.Client(vertexai=True, project=project_id, location=job_location)
    )

    # --- Stage 3: poll ---
    poll_start = time.perf_counter()
    job: Any = batch_job
    while True:
        time.sleep(poll_interval_seconds)
        job = query_client.batches.get(name=job_name)
        state = job.state.name if hasattr(job.state, "name") else str(job.state)
        elapsed = time.perf_counter() - poll_start
        print(f"[vertex-batch] {job_name} 狀態: {state} (已等待 {elapsed / 60.0:.1f} 分鐘)")
        if state == "JOB_STATE_SUCCEEDED":
            break
        if state in _BATCH_FAILED_STATES:
            raise RuntimeError(f"Vertex AI Batch 任務失敗 ({state}): {getattr(job, 'error', '未知錯誤')}")
        if elapsed > timeout_seconds:
            raise TimeoutError(f"Vertex AI Batch 逾時 ({elapsed:.1f}s > {timeout_seconds}s)")

    total_poll_dur = time.perf_counter() - poll_start
    start_time = getattr(job, "start_time", None)
    end_time = getattr(job, "end_time", None)
    try:
        cloud_exec_dur = (end_time - start_time).total_seconds() if (start_time and end_time) else total_poll_dur
    except Exception:  # noqa: BLE001
        cloud_exec_dur = total_poll_dur

    # --- Stage 4: read dedicated output table ---
    output_table_uri = None
    info = getattr(job, "output_info", None)
    if info:
        uri = getattr(info, "bigquery_output_table", None)
        if isinstance(uri, str) and uri:
            output_table_uri = uri
    if not output_table_uri:
        dest = getattr(job, "dest", None)
        uri = getattr(dest, "bigquery_uri", None) if dest else None
        if isinstance(uri, str) and uri:
            output_table_uri = uri
    clean_table_path = (
        output_table_uri.replace("bq://", "")
        if output_table_uri
        else f"{project_id}.{staging_dataset}.{output_table_id}"
    )
    query_sql = f"""
        SELECT
            custom_id
          , stock_id
          , task_type
          , request
          , response
          , status
        FROM `{clean_table_path}`
    """
    rows = list(bq_client.query(query_sql).result())

    # --- Stage 5: parse + archive to permanent log via free batch load ---
    now_utc = datetime.now(timezone.utc)
    perm_records: list[dict] = []
    out: dict[str, dict] = {}
    row_error_count = 0
    for r in rows:
        cid = str(getattr(r, "custom_id", None) or "UNKNOWN")
        meta = custom_id_meta.get(cid, {})
        sid = getattr(r, "stock_id", None) or meta.get("stock_id", "UNKNOWN")
        row_dict = {
            "custom_id": cid,
            "stock_id": sid,
            "task_type": getattr(r, "task_type", None) or meta.get("task_type", task_type),
            "request": getattr(r, "request", None),
            "response": getattr(r, "response", None),
        }
        rec = extract_prompt_log_record(
            row=row_dict,
            duration_sec=cloud_exec_dur,
            created_at=now_utc,
            default_model=target_model,
            call_mode="VERTEX_BATCH",
        )
        row_err = _extract_batch_row_error(getattr(r, "status", None))
        if row_err:
            row_error_count += 1
            logger.error("[vertex-batch] custom_id=%s stock_id=%s status error: %s", cid, sid, row_err)
            print(f"[vertex-batch] ✗ custom_id={cid} (stock={sid}) 回傳錯誤: {row_err}")
            if not rec["response_text"] and (not rec["response_raw"] or rec["response_raw"].strip() in ("", "{}")):
                rec["response_raw"] = json.dumps({"batch_status_error": row_err}, ensure_ascii=False)
        perm_records.append(rec)
        out[cid] = rec
    if row_error_count:
        print(f"[vertex-batch] ⚠ 共 {row_error_count}/{len(rows)} 筆請求回傳錯誤（輸出表: {clean_table_path}）")
    save_to_permanent_logs(bq_client, project_id, perm_records)
    return out


async def run_vertex_batch_requests(
    requests_map: Mapping[str, str],
    *,
    model: str | None = None,
    job_prefix: str = "ai_pick_stage1",
    poll_interval_seconds: float = 60.0,
    temperature: float | None = None,
    thinking_level: str | None = None,
    thinking_budget: int | None = None,
    response_schema: Any | None = None,
    tag: str = "vertex_batch",
    task_type: str = "STAGE2_DIAGNOSIS",
    stock_ids: Mapping[str, str] | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, AiCallResult]:
    """Run prompts as one Vertex AI Batch job via BigQuery (input_/predictions_ tables per job).

    ``requests_map`` keys are custom_ids (also used as stock_id unless ``stock_ids`` overrides).
    Every row is archived to ``discord_service.ai_prompt_logs`` (call_mode=VERTEX_BATCH).
    """
    if not requests_map:
        return {}

    target_model = (model or get_vertex_batch_stage1_model()).strip()
    resolved_timeout = get_vertex_batch_timeout_seconds(timeout_seconds)
    records = await asyncio.to_thread(
        _run_vertex_batch_sync,
        requests_map,
        target_model=target_model,
        job_prefix=job_prefix,
        poll_interval_seconds=poll_interval_seconds,
        temperature=temperature,
        thinking_level=thinking_level,
        thinking_budget=thinking_budget,
        response_schema=response_schema,
        task_type=task_type,
        stock_ids=stock_ids,
        timeout_seconds=resolved_timeout,
    )

    results: dict[str, AiCallResult] = {}
    for custom_id, rec in records.items():
        if custom_id not in requests_map:
            continue
        full_text = rec["response_text"]
        if not full_text:
            continue
        batch_thought_tokens: int | None = None
        raw_resp_str = str(rec.get("response_raw") or "")
        if raw_resp_str:
            try:
                raw_resp_obj = json.loads(raw_resp_str)
                usage_obj = raw_resp_obj.get("usageMetadata") if isinstance(raw_resp_obj, dict) else None
                if isinstance(usage_obj, dict) and usage_obj.get("thoughtsTokenCount") is not None:
                    batch_thought_tokens = _safe_int(usage_obj.get("thoughtsTokenCount"))
            except Exception:  # noqa: BLE001
                batch_thought_tokens = None
        if batch_thought_tokens is None:
            tot_t = _safe_int(rec.get("total_tokens"))
            in_t = _safe_int(rec.get("prompt_tokens"))
            out_t = _safe_int(rec.get("completion_tokens"))
            if tot_t is not None and in_t is not None and out_t is not None and tot_t > in_t + out_t:
                batch_thought_tokens = tot_t - in_t - out_t

        meta = AIResponse(
            provider="vertex_ai_batch",
            requested_model=target_model,
            model_version=str(rec["model_name"] or f"{target_model} (vertex-batch)"),
            text=full_text,
            prompt_tokens=rec["prompt_tokens"],
            output_tokens=rec["completion_tokens"],
            thought_tokens=batch_thought_tokens,
            total_tokens=rec.get("total_tokens"),
        )
        results[custom_id] = meta
        elapsed_ms = int(rec["duration_sec"] * 1000)
        call_tag = f"{tag}:{custom_id}"
        _print_ai_telemetry(
            provider=meta.provider,
            tag=call_tag,
            requested_model=target_model,
            model_version=meta.model_version,
            prompt_tokens=meta.prompt_tokens,
            output_tokens=meta.output_tokens,
            thought_tokens=meta.thought_tokens,
            elapsed_ms=elapsed_ms,
            status="ok",
        )
        _append_ai_log(
            _fmt_ai_log_block(
                provider=meta.provider,
                requested_model=target_model,
                model_version=meta.model_version,
                tag=call_tag,
                prompt=requests_map[custom_id],
                output_text=full_text,
                prompt_tokens=meta.prompt_tokens,
                output_tokens=meta.output_tokens,
                thought_tokens=meta.thought_tokens,
                total_tokens=meta.total_tokens,
                elapsed_ms=elapsed_ms,
                attempt_notes=[f"@@AI_BATCH@@ bigquery task_type={task_type}"],
                error=None,
            )
        )
    return results


# --------------------------------------------------------------------------- #
# 3. Discord /ai Slash Command
# --------------------------------------------------------------------------- #
def _discord_messages(text: str) -> list[str]:
    return [text[index : index + 2000] for index in range(0, len(text), 2000)]


def register_ai_command(tree: app_commands.CommandTree) -> None:
    """Register /ai, which answers one prompt using Google AI Studio."""

    @tree.command(name="ai", description="使用 Google AI Studio 的 Gemini 回答問題")
    @app_commands.describe(prompt="想詢問 AI 的問題")
    async def ai(interaction: discord.Interaction, prompt: str) -> None:
        if not prompt.strip():
            await interaction.response.send_message("請輸入想詢問 AI 的問題。", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        try:
            user_id = str(getattr(interaction.user, "id", "UNKNOWN"))
            now_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            answer = await ask_gemini(
                prompt.strip(),
                task_type="GENERAL_QA",
                stock_id="GENERAL",
                custom_id=f"SLASH_AI_{now_str}_{user_id}",
            )
        except MissingGeminiApiKeyError:
            await interaction.followup.send(
                "❌ 尚未設定 `GEMINI_API_KEY`，請管理員在環境變數或 `.env` 中設定 Google AI Studio API Key。"
            )
            return
        except RuntimeError:
            logger.exception("Google AI Studio returned no answer.")
            await interaction.followup.send("❌ AI 暫時無法提供回覆，請稍後再試。")
            return
        except Exception:
            logger.exception("Google AI Studio request failed.")
            await interaction.followup.send("❌ AI 服務呼叫失敗，請稍後再試。")
            return

        for message in _discord_messages(answer):
            await interaction.followup.send(
                message,
                allowed_mentions=discord.AllowedMentions.none(),
            )
