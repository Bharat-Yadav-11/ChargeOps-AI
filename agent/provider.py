from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
from math import isfinite
import re
from threading import Lock
from time import monotonic, sleep
from typing import Protocol

from google import genai
from google.genai import errors, types
from httpx2 import TransportError

from agent.prompts import SYSTEM_PROMPT
from agent.tools import TOOLS

DEFAULT_MODEL = "gemini-3.5-flash-lite"
FLASH_FALLBACK = "gemini-3.1-flash-lite"
GEMMA_FALLBACK = "gemma-4-26b-a4b-it"


@dataclass(frozen=True)
class Call:
    name: str
    arguments: dict
    id: str | None = None


@dataclass(frozen=True)
class ModelTurn:
    calls: tuple[Call, ...] = ()
    text: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    model_version: str | None = None


class ModelError(Exception):
    def __init__(self, kind: str, retryable: bool = False, *, retry_after: float | None = None,
                 project_wide: bool = False, attempted: bool = True, fallback_pending: bool = False):
        super().__init__(kind)
        self.kind = kind
        self.retryable = retryable
        self.retry_after = retry_after
        self.project_wide = project_wide
        self.attempted = attempted
        self.fallback_pending = fallback_pending


DAILY_LIMIT = re.compile(r"per[\s_/-]*day|\bdaily\b|\bRPD\b", re.I)
MODEL_LIMIT = re.compile(r"per[\s_/-]*model", re.I)
PROJECT_LIMIT = re.compile(r"per[\s_/-]*project", re.I)


def _delay_seconds(value) -> float | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, seconds) if isfinite(seconds) else None


def classify_api_error(error: errors.APIError, now: datetime | None = None) -> ModelError:
    """Read retry guidance without retaining provider payloads or credential-bearing headers."""
    payload = error.details if isinstance(error.details, dict) else {}
    payload = payload.get("error", payload)
    details = payload.get("details", []) if isinstance(payload, dict) else []
    details = [item for item in details if isinstance(item, dict)] if isinstance(details, list) else []
    retry_delays = []
    headers = getattr(error.response, "headers", {}) or {}
    retry_header = headers.get("retry-after") or headers.get("Retry-After")
    if retry_header:
        delay = _delay_seconds(retry_header)
        if delay is None:
            try:
                retry_date = parsedate_to_datetime(retry_header)
                if retry_date.tzinfo is None:
                    retry_date = retry_date.replace(tzinfo=timezone.utc)
                delay = max(0.0, (retry_date - (now or datetime.now(timezone.utc))).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass
        if delay is not None:
            retry_delays.append(delay)
    for item in details:
        duration = item.get("retryDelay")
        if str(item.get("@type", "")).endswith("google.rpc.RetryInfo") and isinstance(duration, str) and duration.endswith("s"):
            delay = _delay_seconds(duration[:-1])
            if delay is not None:
                retry_delays.append(delay)
    retry_after = max(retry_delays, default=None)

    if error.code == 429:
        daily = False
        project_wide = False
        has_violations = False
        for item in details:
            if not str(item.get("@type", "")).endswith("google.rpc.QuotaFailure"):
                continue
            violations = item.get("violations")
            if not isinstance(violations, list):
                continue
            for violation in violations:
                if not isinstance(violation, dict):
                    continue
                has_violations = True
                labels = " ".join(str(violation.get(key, "")) for key in ("quotaId", "quotaMetric", "description"))
                dimensions = violation.get("quotaDimensions") or {}
                model_specific = bool(MODEL_LIMIT.search(labels) or (isinstance(dimensions, dict) and dimensions.get("model")))
                is_daily = bool(DAILY_LIMIT.search(labels))
                daily |= is_daily
                project_wide |= not model_specific and bool(is_daily or PROJECT_LIMIT.search(labels))
        message = str(error.message or "")
        if not has_violations and DAILY_LIMIT.search(message) and re.search(r"exceed|exhaust", message, re.I):
            daily = True
            project_wide |= not bool(MODEL_LIMIT.search(message))
        if daily:
            return ModelError("provider_daily_quota", retry_after=retry_after, project_wide=project_wide)
        return ModelError("provider_quota", retryable=True, retry_after=retry_after, project_wide=project_wide)
    if error.code == 408 or 500 <= error.code < 600:
        return ModelError("provider_unavailable", retryable=True, retry_after=retry_after)
    return ModelError("provider_configuration" if 400 <= error.code < 500 else "provider_error")


class ModelSession(Protocol):
    def generate(self, timeout: float) -> ModelTurn: ...
    def respond(self, calls: tuple[Call, ...], results: list[dict]) -> None: ...


class Model(Protocol):
    name: str

    def start(self, context: dict) -> ModelSession: ...


class RequestLimiter:
    """Share a conservative call budget among demo sessions within one process."""

    def __init__(self, per_minute: int = 12, per_day: int = 400):
        self.per_minute = per_minute
        self.per_day = per_day
        self.calls: deque[float] = deque()
        self.lock = Lock()

    def acquire(self, deadline: float) -> None:
        while True:
            with self.lock:
                now = monotonic()
                while self.calls and self.calls[0] <= now - 86400:
                    self.calls.popleft()
                if len(self.calls) >= self.per_day:
                    raise ModelError("daily_budget", attempted=False)
                if len(self.calls) < self.per_minute or self.calls[-self.per_minute] <= now - 60:
                    self.calls.append(now)
                    return
                delay = self.calls[-self.per_minute] + 60 - now
            if now + delay >= deadline:
                raise ModelError("quota_wait", attempted=False, retry_after=delay)
            sleep(delay)


PROCESS_LIMITER = RequestLimiter()
DECLARATIONS = [
    types.FunctionDeclaration(
        name=name, description=spec.description, parameters_json_schema=spec.schema.model_json_schema(),
    )
    for name, spec in TOOLS.items()
]


class Gemini:
    live = True

    def __init__(self, api_key: str, model: str = DEFAULT_MODEL, limiter: RequestLimiter = PROCESS_LIMITER,
                 *, client: genai.Client | None = None):
        if not api_key or api_key == "your_api_key":
            raise ValueError("Configure GEMINI_API_KEY in the environment or Streamlit secrets.")
        self.name = model
        self.client = client if client is not None else genai.Client(api_key=api_key, enterprise=False)
        self.limiter = limiter

    def start(self, context: dict) -> "GeminiTurn":
        return GeminiTurn(self, context)


class GeminiTurn:
    def __init__(self, provider: Gemini, context: dict):
        self.provider = provider
        self.active_model: str | None = None
        self.contents = [types.Content(
            role="user", parts=[types.Part.from_text(text=json.dumps(context, ensure_ascii=False))],
        )]

    def generate(self, timeout: float) -> ModelTurn:
        deadline = monotonic() + timeout
        self.provider.limiter.acquire(deadline)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ModelError("turn_timeout", attempted=False)
        self.active_model = self.provider.name
        try:
            response = self.provider.client.models.generate_content(
                model=self.provider.name,
                contents=self.contents,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    tools=[types.Tool(function_declarations=DECLARATIONS)],
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                    max_output_tokens=700,
                    thinking_config=(
                        types.ThinkingConfig(thinking_level="MINIMAL") if self.provider.name == GEMMA_FALLBACK else None
                    ),
                    http_options=types.HttpOptions(
                        timeout=max(1, int(min(remaining, 12) * 1000)),
                        retry_options=types.HttpRetryOptions(attempts=1),
                    ),
                ),
            )
        except errors.APIError as exc:
            raise classify_api_error(exc) from None
        except (TransportError, TimeoutError):
            raise ModelError("provider_connection", retryable=True) from None

        if not response.candidates or response.candidates[0].content is None:
            raise ModelError("empty_response")
        content = response.candidates[0].content
        self.contents.append(content)
        parts = content.parts or []
        calls = tuple(
            Call(part.function_call.name or "", part.function_call.args or {}, part.function_call.id)
            for part in parts if part.function_call is not None
        )
        text = "".join(part.text or "" for part in parts if not part.thought)
        usage = response.usage_metadata
        return ModelTurn(
            calls, text, usage.prompt_token_count if usage else None,
            usage.candidates_token_count if usage else None, response.model_version,
        )

    def respond(self, calls: tuple[Call, ...], results: list[dict]) -> None:
        self.contents.append(types.Content(role="user", parts=[
            types.Part(function_response=types.FunctionResponse(id=call.id, name=call.name, response=result))
            for call, result in zip(calls, results, strict=True)
        ]))
