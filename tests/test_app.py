from types import SimpleNamespace

import pytest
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


@pytest.mark.parametrize("bulk", [False, True], ids=["single-ticket", "all-three-tickets"])
def test_sandbox_upgrades_an_open_session_without_resetting_it(monkeypatch, bulk):
    monkeypatch.setenv("GEMINI_API_KEY", "retained-session-test-key")
    model = StubModel("unused", [])
    monkeypatch.setattr(router, "gemini_router", lambda *args, **kwargs: route(FakeClock(), model))
    page = AppTest.from_file("../app.py", default_timeout=10).run()
    state, tools = page.session_state.conversation, page.session_state.tools
    owner, db = state.session_id, tools.db
    ticket_ids = [f"TK-{number:012X}" for number in range(1, 4 if bulk else 2)]
    db.executescript("""
        DROP TABLE escalation_tickets;
        CREATE TABLE escalation_tickets (
            id TEXT PRIMARY KEY, session_id TEXT, priority TEXT, reason TEXT, summary TEXT,
            status TEXT CHECK(status='open'), created_at TEXT, idempotency_key TEXT
        );
    """)
    db.executemany("INSERT INTO escalation_tickets VALUES (?, ?, 'urgent', 'technical_fault', ?, 'open', ?, ?)",
                   [(ticket_id, owner, "Old demo incident", now_india().isoformat(), ticket_id) for ticket_id in ticket_ids])
    state.history = [("Earlier question", "Earlier answer")]
    state.turns = 5
    state.api_calls = 7
    page.session_state.conversation = SimpleNamespace(**{
        key: value for key, value in vars(state).items() if key not in {"recent_ticket_id", "pending_ticket_action"}
    })
    page.session_state.tools = SimpleNamespace(db=db, lock=tools.lock, new_id=tools.new_id)

    message = "close all the tickets" if bulk else f"Please close ticket {ticket_ids[0]}."
    page.chat_input[0].set_value(message).run()

    assert not page.exception
    retained = page.session_state.conversation
    assert retained.session_id == owner and retained.recent_ticket_id == (None if bulk else ticket_ids[0])
    assert retained.history[0] == ("Earlier question", "Earlier answer")
    assert retained.turns == 6 and retained.api_calls == 7 and model.requests == 0
    assert page.session_state.tools.db is db
    assert page.dataframe[0].value.iloc[0]["booking_id"] == DEMO_BOOKING_ID
    assert page.dataframe[1].value[["ticket_id", "status"]].values.tolist() == [
        [ticket_id, "pending_review"] for ticket_id in ticket_ids
    ]
