from streamlit.testing.v1 import AppTest

from agent import router
from agent.provider import ModelError
from agent.schemas import IncidentGrant, TicketResolutionGrant, ToolContext
from database.db import now_india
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


def test_sandbox_requires_operator_confirmation_and_shows_ticket_and_ist_status(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "your_api_key")
    page = AppTest.from_file("../app.py", default_timeout=10).run()
    tools = page.session_state.tools
    owner = page.session_state.conversation.session_id
    now = now_india()
    args = {"reason": "technical_fault", "priority": "urgent", "request_summary": "Damaged demo connector"}
    opened = tools.execute("escalate_to_human", args,
                           ToolContext(owner, "incident", now, incident=IncidentGrant(frozenset({"technical_fault"}))))
    ticket_id = opened.data["ticket_id"]
    tools.execute("resolve_escalation_ticket", {"ticket_id": ticket_id},
                  ToolContext(owner, "review", now, ticket_resolution=TicketResolutionGrant(ticket_id, "request_review")))
    booking = tools.session_records(owner)[0][0]
    noon_slot = booking["slot_id"].replace("-1000", "-1200")
    tools.db.execute("UPDATE bookings SET slot_id = ? WHERE id = ?", (noon_slot, booking["booking_id"]))
    page.run()
    assert not page.exception
    assert page.dataframe[0].value.iloc[0]["starts_at"].endswith("12:00 PM IST")
    assert page.dataframe[1].value.iloc[0]["status"] == "pending_review"

    next(button for button in page.button if button.label == "Close reviewed ticket").click().run()
    assert page.dataframe[1].value.iloc[0]["status"] == "pending_review"

    page.checkbox[0].check()
    next(button for button in page.button if button.label == "Close reviewed ticket").click().run()
    assert not page.exception
    assert page.dataframe[1].value.iloc[0]["status"] == "resolved"
    assert tools.session_records(owner)[1][0]["ticket_id"] == ticket_id
