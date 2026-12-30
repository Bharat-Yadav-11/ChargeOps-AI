from streamlit.testing.v1 import AppTest

from agent import router
from agent.provider import ModelError
from database.seed import DEMO_BOOKING_ID
from tests.test_model_router import FakeClock, StubModel, route
from tests.test_orchestrator import calls


def test_sandbox_displays_disabled_config_and_resets_only_its_state(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "your_api_key")
    page = AppTest.from_file("../app.py", default_timeout=10).run()
    assert not page.exception
    assert page.title[0].value == "ChargeOps AI"
    assert page.chat_input[0].disabled
    assert page.dataframe[0].value.iloc[0]["booking_id"] == DEMO_BOOKING_ID
    first = page.session_state.conversation
    first.turns = 3
    other = AppTest.from_file("../app.py", default_timeout=10).run()
    next(button for button in page.button if button.label == "Reset demo data").click().run()
    assert not page.exception
    assert page.session_state.conversation.session_id != first.session_id
    assert page.session_state.conversation.turns == 3
    assert other.session_state.conversation.session_id != page.session_state.conversation.session_id
    assert not other.exception


def test_sandbox_shows_active_model_and_fallback(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "local-ui-test-key")
    primary = StubModel("primary", [ModelError("provider_unavailable", retryable=True)])
    secondary = StubModel("secondary", [calls(("escalate_to_human", {
        "reason": "technical_fault", "priority": "normal", "request_summary": "Demo connector damaged",
    }))])
    monkeypatch.setattr(router, "gemini_router", lambda *args, **kwargs: route(FakeClock(), primary, secondary))
    page = AppTest.from_file("../app.py", default_timeout=10).run()
    next(button for button in page.button if button.label == "Escalate a fault").click().run()
    assert not page.exception
    captions = [entry.value for entry in page.caption]
    assert any("Model · secondary" in label for label in captions)
    assert any("Fallback · primary → secondary" in label for label in captions)
    assert primary.requests == secondary.requests == 1
