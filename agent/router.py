from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from math import isfinite
from threading import Lock
from time import monotonic
from zoneinfo import ZoneInfo

from agent.provider import (
    Call, DEFAULT_MODEL, FLASH_FALLBACK, GEMMA_FALLBACK, PROCESS_LIMITER, Gemini, Model, ModelError, ModelSession,
    ModelTurn, RequestLimiter,
)
from agent.tools import TOOLS

DEFAULT_COOLDOWN = 120
DEFAULT_MODELS = (DEFAULT_MODEL, FLASH_FALLBACK)
ROUTABLE_ERRORS = {"provider_quota", "provider_connection", "provider_unavailable"}
PACIFIC = ZoneInfo("America/Los_Angeles")


@dataclass(frozen=True)
class RoutingEvent:
    kind: str
    model: str | None = None
    reason: str | None = None
    target_model: str | None = None
    retry_at: str | None = None


@dataclass(frozen=True)
class Cooldown:
    until: float
    reason: str


class ModelRouter:
    """Share breaker state across turns. Start each new turn at the highest eligible priority."""

    def __init__(self, models: Sequence[Model], cooldown_seconds: float = DEFAULT_COOLDOWN, *,
                 clock: Callable[[], float] = monotonic,
                 utc_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.models = tuple(models)
        if not self.models or len({model.name for model in self.models}) != len(self.models):
            raise ValueError("Configure at least one model and use each model only once.")
        if not isfinite(cooldown_seconds) or cooldown_seconds <= 0:
            raise ValueError("Model cooldown must be a positive number of seconds.")
        self.name = self.models[0].name
        self.live = all(getattr(model, "live", False) for model in self.models)
        self.cooldown_seconds = cooldown_seconds
        self.clock = clock
        self.utc_now = utc_now
        self.lock = Lock()
        self.cooldowns: dict[str, Cooldown] = {}
        self.probes: set[str] = set()
        self.project_cooldown: Cooldown | None = None

    def start(self, context: dict) -> "RoutedTurn":
        return RoutedTurn(self, context)

    def _eligible(self, model: Model, excluded: set[str], now: float) -> bool:
        cooldown = self.cooldowns.get(model.name)
        return model.name not in excluded and model.name not in self.probes and (
            cooldown is None or cooldown.until <= now
        )

    def _choose(self, preferred: Model | None, excluded: set[str], *, claim: bool) -> tuple[Model | None, Cooldown | None]:
        with self.lock:
            now = self.clock()
            if self.project_cooldown and self.project_cooldown.until > now:
                return None, None
            model = preferred if preferred and self._eligible(preferred, excluded, now) else next(
                (candidate for candidate in self.models if self._eligible(candidate, excluded, now)), None,
            )
            probe = self.cooldowns.get(model.name) if model else None
            if claim and model and probe:
                self.probes.add(model.name)
            return model, probe

    def _finish_probe(self, model: str, probe: Cooldown | None, *, healthy: bool) -> bool:
        with self.lock:
            if not probe:
                return False
            self.probes.discard(model)
            if healthy and self.cooldowns.get(model) is probe:
                del self.cooldowns[model]
                return True
            return False

    def _retry_at(self, seconds: float) -> str | None:
        try:
            return (self.utc_now() + timedelta(seconds=seconds)).isoformat(timespec="seconds")
        except OverflowError:
            return None

    def _mark_unavailable(self, model: str, error: ModelError) -> str | None:
        delay = self.cooldown_seconds
        if error.kind == "provider_daily_quota":
            now = self.utc_now()
            pacific_date = now.astimezone(PACIFIC).date()
            reset = datetime.combine(pacific_date + timedelta(days=1), time.min, PACIFIC)
            delay = reset.timestamp() - now.timestamp()
        delay = max(delay, error.retry_after or 0)
        with self.lock:
            now = self.clock()
            previous = self.project_cooldown if error.project_wide else self.cooldowns.get(model)
            candidate = Cooldown(now + delay, error.kind)
            chosen = previous if previous and previous.until > candidate.until else candidate
            if error.project_wide:
                self.project_cooldown = chosen
            else:
                self.cooldowns[model] = chosen
            return self._retry_at(chosen.until - now)

    def _next_retry(self) -> tuple[float | None, str | None]:
        with self.lock:
            now = self.clock()
            if self.project_cooldown and self.project_cooldown.until > now:
                return self.project_cooldown.until - now, self.project_cooldown.reason
            earliest = min((item for item in self.cooldowns.values() if item.until > now),
                           key=lambda item: item.until, default=None)
            return (earliest.until - now, earliest.reason) if earliest else (None, None)


class RoutedTurn:
    def __init__(self, router: ModelRouter, context: dict):
        self.router = router
        self.context = deepcopy(context)
        self.verified_results: list[dict] = []
        self.provider: Model | None = None
        self.session: ModelSession | None = None
        self.failed: set[str] = set()
        self.active_model: str | None = None
        self.events: list[RoutingEvent] = []
        self.last_failure: str | None = None

    def _unavailable(self, *, attempted: bool = False) -> ModelError:
        delay, reason = self.router._next_retry()
        self.events.append(RoutingEvent(
            "exhausted", self.active_model, self.last_failure or reason,
            retry_at=self.router._retry_at(delay) if delay is not None else None,
        ))
        return ModelError("models_unavailable", retry_after=delay, attempted=attempted)

    def generate(self, timeout: float) -> ModelTurn:
        provider, probe = self.router._choose(self.provider, self.failed, claim=True)
        if provider is None:
            raise self._unavailable()
        restored = False
        try:
            if provider is not self.provider:
                from_model = self.provider.name if self.provider else self.router.name
                if provider.name != from_model:
                    self.events.append(RoutingEvent(
                        "fallback", from_model, self.last_failure or "model_cooling_down", target_model=provider.name,
                    ))
                context = dict(self.context)
                if self.verified_results:
                    context["verified_tool_results"] = deepcopy(self.verified_results)
                self.provider = provider
                self.session = provider.start(context)
            assert self.session is not None
            turn = self.session.generate(timeout)
        except ModelError as error:
            if error.attempted:
                self.active_model = provider.name
            if error.kind != "provider_daily_quota" and not (error.retryable and error.kind in ROUTABLE_ERRORS):
                raise
            self.failed.add(provider.name)
            self.last_failure = error.kind
            retry_at = self.router._mark_unavailable(provider.name, error)
            self.events.append(RoutingEvent(
                "project_cooldown" if error.project_wide else "cooldown", provider.name, error.kind, retry_at=retry_at,
            ))
            if self.router._choose(None, self.failed, claim=False)[0] is None:
                raise self._unavailable(attempted=error.attempted) from None
            raise ModelError(error.kind, attempted=error.attempted, fallback_pending=True) from None
        else:
            self.active_model = provider.name
            restored = True
            return turn
        finally:
            if self.router._finish_probe(provider.name, probe, healthy=restored):
                self.events.append(RoutingEvent("recovered", provider.name))

    def respond(self, calls: tuple[Call, ...], results: list[dict]) -> None:
        assert self.session is not None
        self.session.respond(calls, results)
        # New models receive application data in fresh user content, never another model's signed protocol messages.
        self.verified_results.extend(
            {"tool": call.name if call.name in TOOLS else "unknown_tool", "result": deepcopy(result)}
            for call, result in zip(calls, results, strict=True)
        )


def gemini_router(api_key: str, primary: str = DEFAULT_MODEL, fallbacks: str | None = None,
                  cooldown_seconds: float = DEFAULT_COOLDOWN, *, gemma_verified: bool = False,
                  limiter: RequestLimiter = PROCESS_LIMITER) -> ModelRouter:
    allowed = (*DEFAULT_MODELS, GEMMA_FALLBACK) if gemma_verified else DEFAULT_MODELS
    if fallbacks is not None and not isinstance(fallbacks, str):
        raise ValueError("LLM_FALLBACK_MODELS must be a comma-separated string.")
    if fallbacks is None:
        fallback_ids = tuple(model for model in allowed if model != primary)
    else:
        fallback_ids = () if fallbacks.strip().lower() in {"", "none"} else tuple(
            part.strip() for part in fallbacks.split(",")
        )
    names = (primary, *fallback_ids)
    if GEMMA_FALLBACK in names and not gemma_verified:
        raise ValueError("Verify Gemma tool calling before enabling it for this project.")
    if any(name not in allowed for name in names):
        raise ValueError("A configured model is outside the verified free-tier routing list.")
    first = Gemini(api_key, primary, limiter)
    models = (first, *(Gemini(api_key, name, limiter, client=first.client) for name in fallback_ids))
    return ModelRouter(models, cooldown_seconds)
