from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from google.genai import errors
import pytest

from agent import provider
from agent.check_gemma import verify_tool_round_trip
from agent.orchestrator import Agent
from agent.provider import Call, DEFAULT_MODEL, FLASH_FALLBACK, GEMMA_FALLBACK, ModelError, ModelTurn, classify_api_error
from agent.router import ModelRouter, gemini_router
from agent.schemas import Outcome
from tests.test_orchestrator import CREATE, NOW, SEARCH, SESSION, USER, calls, decision, sandbox


@dataclass
class FakeClock:
    seconds: float = 0
    start: datetime = datetime(2026, 7, 1, 6, tzinfo=timezone.utc)

    def monotonic(self):
        return self.seconds

    def utc_now(self):
        return self.start + timedelta(seconds=self.seconds)


@dataclass
class StubModel:
    name: str
    steps: list
    live: bool = True
    contexts: list = field(default_factory=list)
    exchanges: list = field(default_factory=list)
    requests: int = 0

    def start(self, context):
        self.contexts.append(context)
        return self

    def generate(self, timeout):
        assert timeout > 0
        self.requests += 1
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    def respond(self, calls, responses):
        self.exchanges.append((calls, responses))


def route(clock, *models):
    return ModelRouter(models, clock=clock.monotonic, utc_now=clock.utc_now)


def overload(delay=None):
    return ModelError("provider_unavailable", retryable=True, retry_after=delay)


def test_cooldown_expiry_restores_priority_without_mid_turn_switching():
    clock = FakeClock()
    first = StubModel("primary", [overload(), ModelTurn()])
    second = StubModel("secondary", [ModelTurn(), ModelTurn(), ModelTurn()])
    router = route(clock, first, second)
    turn = router.start({})
    with pytest.raises(ModelError) as failed:
        turn.generate(10)
    assert failed.value.fallback_pending
    turn.generate(10)
    assert turn.active_model == "secondary"
    assert [event.kind for event in turn.events] == ["cooldown", "fallback"]

    clock.seconds = 119
    cooling_turn = router.start({})
    cooling_turn.generate(10)
    assert cooling_turn.active_model == "secondary"
    clock.seconds = 120
    turn.generate(10)
    assert turn.active_model == "secondary"
    recovered = router.start({})
    recovered.generate(10)
    assert recovered.active_model == "primary"
    assert recovered.events[-1].kind == "recovered"
    assert first.requests == 2


def test_provider_retry_after_extends_the_model_cooldown():
    clock = FakeClock()
    first = StubModel("primary", [overload(180), ModelTurn()])
    second = StubModel("secondary", [ModelTurn(), ModelTurn()])
    router = route(clock, first, second)
    turn = router.start({})
    with pytest.raises(ModelError):
        turn.generate(10)
    assert turn.events[-1].retry_at == "2026-07-01T06:03:00+00:00"
    turn.generate(10)
    clock.seconds = 179
    request = router.start({})
    request.generate(10)
    assert request.active_model == "secondary"
    clock.seconds = 180
    request = router.start({})
    request.generate(10)
    assert request.active_model == "primary"


def test_model_daily_quota_blocks_until_next_pacific_midnight():
    clock = FakeClock()
    first = StubModel("primary", [ModelError("provider_daily_quota", retry_after=20), ModelTurn()])
    second = StubModel("secondary", [ModelTurn(), ModelTurn()])
    router = route(clock, first, second)
    turn = router.start({})
    with pytest.raises(ModelError) as daily:
        turn.generate(10)
    assert daily.value.fallback_pending
    assert turn.events[-1].retry_at == "2026-07-01T07:00:00+00:00"
    turn.generate(10)
    clock.seconds = 3599
    request = router.start({})
    request.generate(10)
    assert first.requests == 1 and request.active_model == "secondary"
    clock.seconds += 1
    request = router.start({})
    request.generate(10)
    assert request.active_model == "primary"


def test_project_daily_quota_halts_all_models_and_honors_longer_provider_delay():
    clock = FakeClock()
    first = StubModel("primary", [ModelError("provider_daily_quota", retry_after=4000, project_wide=True), ModelTurn()])
    second = StubModel("secondary", [])
    router = route(clock, first, second)
    with pytest.raises(ModelError) as failed:
        router.start({}).generate(10)
    assert failed.value.kind == "models_unavailable" and failed.value.attempted
    assert failed.value.retry_after == 4000
    clock.seconds = 3600
    with pytest.raises(ModelError) as unavailable:
        router.start({}).generate(10)
    assert not unavailable.value.attempted and unavailable.value.retry_after == 400
    assert second.requests == 0
    clock.seconds = 4000
    turn = router.start({})
    turn.generate(10)
    assert turn.active_model == "primary"


def test_router_tries_each_eligible_model_at_most_once_on_outage():
    clock = FakeClock()
    models = (
        StubModel("primary", [ModelError("provider_quota", retryable=True)]),
        StubModel("secondary", [ModelError("provider_connection", retryable=True)]),
        StubModel("third", [overload()]),
    )
    router = route(clock, *models)
    turn = router.start({})
    for _ in models[:2]:
        with pytest.raises(ModelError) as error:
            turn.generate(10)
        assert error.value.fallback_pending
    with pytest.raises(ModelError) as last:
        turn.generate(10)
    assert last.value.kind == "models_unavailable"
    with pytest.raises(ModelError) as exhausted:
        router.start({}).generate(10)
    assert exhausted.value.kind == "models_unavailable" and not exhausted.value.attempted
    assert [model.requests for model in models] == [1, 1, 1]
    assert [event.target_model for event in turn.events if event.kind == "fallback"] == ["secondary", "third"]


@pytest.mark.parametrize("kind", ["provider_configuration", "provider_error", "empty_response", "quota_wait", "daily_budget"])
def test_permanent_errors_and_local_budgets_do_not_switch_models(kind):
    clock = FakeClock()
    first = StubModel("primary", [ModelError(kind), ModelTurn()])
    second = StubModel("secondary", [])
    router = route(clock, first, second)
    turn = router.start({})
    with pytest.raises(ModelError) as original:
        turn.generate(10)
    assert original.value.kind == kind and not original.value.fallback_pending
    assert turn.events == []
    router.start({}).generate(10)
    assert first.requests == 2 and second.requests == 0


def test_switching_after_reads_preserves_results_and_books_once(sandbox):
    tools, state = sandbox
    call = Call("find_available_slots", SEARCH, "primary-private-call-id")
    first = StubModel("primary", [ModelTurn(calls=(call,)), overload()])
    second = StubModel("secondary", [calls(("create_booking", CREATE))])
    agent = Agent(tools, route(FakeClock(), first, second), lambda: NOW)
    reply = agent.run(state, USER)
    assert reply.outcome == Outcome.BOOKED
    assert reply.active_model == "secondary"
    assert reply.api_calls == reply.model_requests == 3
    assert len(tools.session_records(SESSION)[0]) == 2
    assert first.exchanges[0][0][0].id == call.id
    handoff = second.contexts[0]
    assert handoff["request_id"] == reply.request_id
    assert handoff["verified_tool_results"] == [{
        "tool": "find_available_slots", "result": reply.activity[0].result.as_dict(),
    }]
    assert call.id not in repr(handoff)
    assert not second.exchanges

    replay = agent.run(state, "Retry that same booking request.")
    assert replay.outcome == Outcome.BOOKED and replay.data == reply.data
    assert replay.api_calls == 0 and len(tools.session_records(SESSION)[0]) == 2


def test_exhaustion_keeps_pending_offer_for_recovery(sandbox):
    tools, state = sandbox
    clock = FakeClock()
    search = SEARCH | {"preferred_time": "18:00"}
    create = CREATE | {"slot_id": "U01-20261231-1900"}
    first = StubModel("primary", [calls(("find_available_slots", search)), decision("ALTERNATIVES_OFFERED"),
                                  overload(), calls(("create_booking", create))])
    second = StubModel("secondary", [overload()])
    agent = Agent(tools, route(clock, first, second), lambda: NOW)
    offered = agent.run(state, USER.replace("noon", "6 PM"))
    assert offered.outcome == Outcome.ALTERNATIVES_OFFERED
    saved_offer = state.offer
    before = tools.session_records(SESSION)
    selection = "Please choose option 1 for my Nexon EV."
    unavailable = agent.run(state, selection)
    assert unavailable.outcome == Outcome.ERROR and unavailable.model_error == "models_unavailable"
    assert unavailable.api_calls == 2 and state.offer == saved_offer
    assert tools.session_records(SESSION) == before
    assert second.contexts[0]["accepted_slot"]["slot_id"] == create["slot_id"]
    clock.seconds = 120
    recovered = agent.run(state, selection)
    assert recovered.outcome == Outcome.BOOKED and recovered.data["slot_id"] == create["slot_id"]
    assert recovered.routing_events[-1].kind == "recovered"


def test_verified_choices_are_delivered_when_all_models_fail_after_search(sandbox):
    tools, state = sandbox
    search = SEARCH | {"preferred_time": "18:00"}
    first = StubModel("primary", [calls(("find_available_slots", search)), overload()])
    second = StubModel("secondary", [overload()])
    agent = Agent(tools, route(FakeClock(), first, second), lambda: NOW)
    reply = agent.run(state, USER.replace("noon", "6 PM"))
    assert reply.outcome == Outcome.ALTERNATIVES_OFFERED
    assert reply.model_error == "models_unavailable"
    assert reply.activity[-1].result.status == "alternatives"
    assert state.offer and state.offer.result["slots"] == reply.data["slots"]
    assert tools.session_records(SESSION)[1] == []
    assert reply.api_calls == 3


def test_process_rate_limit_during_handoff_keeps_verified_results(sandbox):
    tools, state = sandbox
    first = StubModel("primary", [
        calls(("find_available_slots", SEARCH | {"preferred_time": "18:00"})), overload(),
    ])
    second = StubModel("secondary", [ModelError("quota_wait", attempted=False)])
    agent = Agent(tools, route(FakeClock(), first, second), lambda: NOW)
    reply = agent.run(state, USER.replace("noon", "6 PM"))
    assert reply.outcome == Outcome.ALTERNATIVES_OFFERED and state.offer
    assert reply.model_error == "quota_wait" and reply.api_calls == 2
    assert tools.session_records(SESSION)[1] == []


def test_business_rules_and_session_request_budget_do_not_burn_fallback_calls(sandbox):
    tools, state = sandbox
    denied = calls(("check_serviceability", {"pincode": "560001", "vehicle_model": "Nexon EV"}))
    first = StubModel("primary", [denied, decision("UNSUPPORTED_REQUEST"), overload()])
    second = StubModel("secondary", [])
    agent = Agent(tools, route(FakeClock(), first, second), lambda: NOW)
    refusal = agent.run(state, "Can my Nexon EV charge at demo PIN 560001?")
    assert refusal.outcome == Outcome.UNSUPPORTED_REQUEST and refusal.routing_events == ()
    state.api_calls = 99
    limited = agent.run(state, USER)
    assert limited.outcome == Outcome.ERROR and limited.api_calls == 1
    assert state.api_calls == 100 and second.requests == 0


def provider_error(code, details=(), headers=None, message=""):
    return errors.APIError(code, {"error": {"message": message, "details": list(details)}},
                           SimpleNamespace(headers=headers or {}))


def test_retry_metadata_from_header_and_structured_duration():
    retry = {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "243.25s"}
    parsed = classify_api_error(provider_error(503, [retry], {"Retry-After": "120"}))
    assert parsed.retryable and parsed.retry_after == 243.25
    parsed = classify_api_error(provider_error(503, headers={"Retry-After": "Wed, 01 Jul 2026 06:04:00 GMT"}),
                                datetime(2026, 7, 1, 6, tzinfo=timezone.utc))
    assert parsed.retry_after == 240


@pytest.mark.parametrize(("metric", "kind", "project_wide"), [
    ("GenerateRequestsPerDayPerProjectPerModel-FreeTier", "provider_daily_quota", False),
    ("GenerateRequestsPerDayPerProject-FreeTier", "provider_daily_quota", True),
    ("GenerateRequestsPerMinutePerProjectPerModel-FreeTier", "provider_quota", False),
    ("GenerateRequestsPerMinutePerProject-FreeTier", "provider_quota", True),
])
def test_quota_window_and_scope_come_from_the_provider(metric, kind, project_wide):
    quota = {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaId": metric}]}
    parsed = classify_api_error(provider_error(429, [quota], message="See the per day and per minute quotas."))
    assert parsed.kind == kind and parsed.project_wide is project_wide


def test_unknown_429_is_temporary_and_authentication_never_retryable():
    assert classify_api_error(provider_error(429, message="Resource exhausted.")).retryable
    for code in (400, 401, 403, 404, 422):
        parsed = classify_api_error(provider_error(code))
        assert not parsed.retryable and parsed.kind == "provider_configuration"


def test_configured_chain_is_allowlisted_and_one_key_can_disable_fallback():
    router = gemini_router("test-key", fallbacks="none")
    assert len(router.models) == 1
    with pytest.raises(ValueError, match="free-tier"):
        gemini_router("test-key", fallbacks="some-paid-model")
    with pytest.raises(ValueError, match="only once"):
        gemini_router("test-key", fallbacks=DEFAULT_MODEL)


def test_gemma_is_last_only_after_explicit_verification():
    assert [model.name for model in gemini_router("test-key").models] == [DEFAULT_MODEL, FLASH_FALLBACK]
    with pytest.raises(ValueError, match="Verify Gemma"):
        gemini_router("test-key", fallbacks=GEMMA_FALLBACK)
    enabled = gemini_router("test-key", gemma_verified=True)
    assert [model.name for model in enabled.models] == [DEFAULT_MODEL, FLASH_FALLBACK, GEMMA_FALLBACK]
    assert all(model.client is enabled.models[0].client for model in enabled.models)


def test_router_uses_one_developer_api_client_and_the_supplied_key(monkeypatch):
    settings = []
    client = object()

    def create_client(**kwargs):
        settings.append(kwargs)
        return client

    monkeypatch.setattr(provider.genai, "Client", create_client)
    configured = gemini_router("mock-api-key", gemma_verified=True)
    assert settings == [{"api_key": "mock-api-key", "enterprise": False}]
    assert all(model.client is client for model in configured.models)


def test_gemma_probe_uses_one_owned_lookup_and_one_native_response():
    call = Call("get_booking", {"booking_id": "CO-DEMO-001"}, "gemma-call")
    model = StubModel(GEMMA_FALLBACK, [ModelTurn(calls=(call,)), decision("BOOKING_FOUND")])
    verify_tool_round_trip(model)
    sent, responses = model.exchanges[0]
    assert sent == (call,) and responses[0]["status"] == "booking_found"
    assert model.requests == 2


def test_gemma_probe_rejects_unverified_writes_and_does_not_retry():
    model = StubModel(GEMMA_FALLBACK, [calls(("create_booking", CREATE))])
    with pytest.raises(ValueError, match="read-only"):
        verify_tool_round_trip(model)
    assert model.requests == 1 and not model.exchanges
