from collections import deque
from dataclasses import dataclass
import json
from threading import Lock
from time import monotonic, sleep
from typing import Protocol

from google import genai
from google.genai import errors, types
from httpx2 import TransportError

from agent.prompts import SYSTEM_PROMPT
from agent.tools import TOOLS

DEFAULT_MODEL = "gemini-3.5-flash-lite"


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
    def __init__(self, kind: str, retryable: bool = False):
        super().__init__(kind)
        self.kind = kind
        self.retryable = retryable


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
                    raise ModelError("daily_budget")
                if len(self.calls) < self.per_minute or self.calls[-self.per_minute] <= now - 60:
                    self.calls.append(now)
                    return
                delay = self.calls[-self.per_minute] + 60 - now
            if now + delay >= deadline:
                raise ModelError("quota_wait")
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

    def __init__(self, api_key: str, model: str = DEFAULT_MODEL, limiter: RequestLimiter = PROCESS_LIMITER):
        if not api_key or api_key == "your_api_key":
            raise ValueError("Configure GEMINI_API_KEY in the environment or Streamlit secrets.")
        self.name = model
        self.client = genai.Client(api_key=api_key)
        self.limiter = limiter

    def start(self, context: dict) -> "GeminiTurn":
        return GeminiTurn(self, context)


class GeminiTurn:
    def __init__(self, provider: Gemini, context: dict):
        self.provider = provider
        self.contents = [types.Content(
            role="user", parts=[types.Part.from_text(text=json.dumps(context, ensure_ascii=False))],
        )]

    def generate(self, timeout: float) -> ModelTurn:
        deadline = monotonic() + timeout
        self.provider.limiter.acquire(deadline)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ModelError("turn_timeout")
        try:
            response = self.provider.client.models.generate_content(
                model=self.provider.name,
                contents=self.contents,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    tools=[types.Tool(function_declarations=DECLARATIONS)],
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                    max_output_tokens=700,
                    http_options=types.HttpOptions(
                        timeout=max(1, int(min(remaining, 12) * 1000)),
                        retry_options=types.HttpRetryOptions(attempts=1),
                    ),
                ),
            )
        except errors.APIError as exc:
            if exc.code == 429:
                raise ModelError("provider_quota", retryable=True) from None
            if exc.code in {408, 500, 502, 503, 504}:
                raise ModelError("provider_unavailable", retryable=True) from None
            raise ModelError("provider_configuration" if exc.code in {400, 401, 403, 404} else "provider_error") from None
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
