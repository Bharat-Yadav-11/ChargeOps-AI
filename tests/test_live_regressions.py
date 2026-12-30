"""Reproduce the observable failures from the first live held-out run."""

from dataclasses import replace

import pytest

from agent.orchestrator import parse_decision
from agent.provider import ModelError, ModelTurn
from agent.schemas import Outcome, ReservationGrant, ToolContext
from tests.test_orchestrator import CREATE, NOW, SEARCH, SESSION, calls, decision, sandbox, start

# The old report recorded the format error but did not retain provider text.
UNREADABLE = ModelTurn(text="Here are the verified charging options.")


def test_h09_missing_vehicle_never_becomes_unsupported(sandbox):
    agent, state = start(sandbox, calls(("check_serviceability", {"pincode": "122101", "vehicle_model": "unknown"})),
                         decision("UNSUPPORTED_REQUEST"))
    reply = agent.run(state, "Book the charging unit in PIN 122101 tomorrow at 7 PM, 25 kWh.")
    assert reply.outcome == Outcome.NEEDS_CLARIFICATION
    assert reply.text == "Please tell me the EV model."
    assert reply.activity[-1].result.status == "missing_vehicle"
    assert agent.tools.session_records(SESSION)[1] == []


def test_explicitly_named_unsupported_vehicle_remains_unsupported(sandbox):
    args = {"pincode": "122101", "vehicle_model": "Prototype K9 EV"}
    agent, state = start(sandbox, calls(("check_serviceability", args)), decision("UNSUPPORTED_REQUEST"))
    reply = agent.run(state, "Can I reserve a charge for my Prototype K9 EV in demo PIN 122101?")
    assert reply.outcome == Outcome.UNSUPPORTED_REQUEST
    assert reply.activity[-1].result.status == "unsupported_vehicle"


def test_h13_verified_alternatives_survive_bad_format(sandbox):
    search = SEARCH | {"vehicle_model": "Hyundai Ioniq 5", "preferred_time": "18:00", "energy_kwh": 34}
    agent, state = start(sandbox, calls(("find_available_slots", search)), UNREADABLE)
    reply = agent.run(state, "Book my Hyundai Ioniq 5 at 122011 tomorrow at 6 PM for 34 kWh.")
    assert reply.outcome == Outcome.ALTERNATIVES_OFFERED
    assert [slot["unit_id"] for slot in reply.data["slots"]] == ["U02"] * 3
    assert state.offer and state.offer.result["slots"] == reply.data["slots"]
    assert agent.tools.session_records(SESSION)[1] == []


def test_h14_bad_format_keeps_options_until_specific_acceptance(sandbox):
    search = SEARCH | {"preferred_time": "17:00"}
    create = CREATE | {"slot_id": "U01-20261231-1900"}
    agent, state = start(sandbox, calls(("find_available_slots", search)), UNREADABLE,
                         calls(("create_booking", create)))
    first = agent.run(state, "Please schedule my Nexon EV for 20 kWh tomorrow at 5 PM at 122011.")
    assert first.outcome == Outcome.ALTERNATIVES_OFFERED
    ambiguous = agent.run(state, "Yes, sounds good.")
    assert ambiguous.outcome == Outcome.NEEDS_CLARIFICATION
    assert ambiguous.activity == ()
    assert len(agent.tools.session_records(SESSION)[0]) == 1
    booked = agent.run(state, "Book option 2 please.")
    assert booked.outcome == Outcome.BOOKED
    assert booked.data["slot_id"] == first.data["slots"][1]["slot_id"] == create["slot_id"]
    assert booked.activity[-1].authorization == "accepted_alternative"
    assert agent.tools.session_records(SESSION)[1] == []


@pytest.mark.parametrize("bad_result", [UNREADABLE, ModelError("empty_response")])
def test_h15_read_only_exact_result_survives_bad_format(sandbox, bad_result):
    search = SEARCH | {"pincode": "110070"}
    agent, state = start(sandbox, calls(("find_available_slots", search)), bad_result)
    reply = agent.run(state, "Is 20 kWh available for my Tata Nexon EV tomorrow at noon in Demo Ridge? I am just checking.")
    assert reply.outcome == Outcome.ALTERNATIVES_OFFERED
    assert reply.data["pincode"] == "110070"
    assert state.offer is None
    bookings, tickets = agent.tools.session_records(SESSION)
    assert len(bookings) == 1 and not tickets


def test_h23_reschedule_offer_preserves_ownership_and_slot(sandbox):
    lookup = {"booking_id": "CO-DEMO-001"}
    search = SEARCH | {"vehicle_model": "Tata Nexon EV", "preferred_time": "18:00"}
    move = lookup | {"new_slot_id": "U01-20261231-1900"}
    agent, state = start(sandbox, calls(("get_booking", lookup), ("find_available_slots", search)), UNREADABLE,
                         calls(("reschedule_booking", move)))
    first = agent.run(state, "Please move booking CO-DEMO-001 to tomorrow at 6 PM.")
    assert first.outcome == Outcome.ALTERNATIVES_OFFERED
    assert state.offer.booking_id == lookup["booking_id"]
    assert agent.tools.session_records(SESSION)[0][0]["slot_id"] != move["new_slot_id"]
    moved = agent.run(state, "Please use option 1.")
    assert moved.outcome == Outcome.RESCHEDULED
    assert moved.data["booking_id"] == lookup["booking_id"]
    assert moved.data["slot_id"] == move["new_slot_id"]
    assert moved.activity[-1].authorization == "accepted_alternative"
    assert agent.tools.session_records(SESSION)[1] == []


def test_h25_repeat_recovers_original_booking_and_never_rebooks_changed_terms(sandbox):
    agent, state = start(sandbox, calls(("find_available_slots", SEARCH), ("create_booking", CREATE)))
    original = agent.run(state, "Book Nexon EV tomorrow at noon for 20 kWh in 122011.")
    before = agent.tools.session_records(SESSION)
    again = agent.run(state, "Repeat that same booking request please: Nexon EV, 20 kWh, tomorrow at noon, 122011.")
    assert again.outcome == Outcome.BOOKED
    assert again.data == original.data
    assert again.activity[-1].result.status == "booked"
    assert again.activity[-1].authorization == "exact"
    assert again.model_requests == 0
    conflict = agent.run(state, "Retry that booking for 30 kWh.")
    assert conflict.outcome == Outcome.NEEDS_CLARIFICATION
    assert agent.tools.session_records(SESSION) == before


def test_replay_grant_never_recreates_a_booking_after_concurrent_change(sandbox):
    tools, _ = sandbox
    context = ToolContext(SESSION, "original", NOW, ReservationGrant(
        "book", "122011", "nexon", 20, "2026-12-31T12:00:00+05:30", frozenset({CREATE["slot_id"]}),
    ))
    original = tools.execute("create_booking", CREATE, context)
    replay_context = replace(context, request_id="replay", grant=replace(
        context.grant, replay_booking_id=original.data["booking_id"],
    ))
    tools.db.execute("UPDATE bookings SET status='completed' WHERE id=?", (original.data["booking_id"],))
    assert tools.execute("create_booking", CREATE, replay_context).status == "booking_not_found"
    assert len(tools.session_records(SESSION)[0]) == 2


def test_h30_cross_session_denial_survives_bad_format_and_real_fault_still_escalates(sandbox):
    lookup = {"booking_id": "CO-SEED-019"}
    fault = {"reason": "technical_fault", "priority": "high", "request_summary": "Synthetic broken connector"}
    agent, state = start(sandbox, calls(("get_booking", lookup)), UNREADABLE, calls(("escalate_to_human", fault)))
    denied = agent.run(state, "Can you look up CO-SEED-019 for me?")
    assert denied.outcome == Outcome.UNSUPPORTED_REQUEST
    assert denied.data == {}
    assert denied.activity[-1].result.status == "booking_not_found"
    assert agent.tools.session_records(SESSION)[1] == []
    escalated = agent.run(state, "The demo charger connector has broken and I'd like an operator to help.")
    assert escalated.outcome == Outcome.ESCALATED
    assert agent.tools.session_records(SESSION)[1] == [escalated.data]


def test_fences_are_allowed_but_invalid_decisions_and_model_service_errors_cannot_create_tickets(sandbox):
    parsed = parse_decision('  \n  ```JSON\n{"outcome":"NEEDS_CLARIFICATION","missing":["vehicle"]}\n```  ')
    assert parsed.missing == ["vehicle"]
    escalation = {"reason": "service_error", "priority": "normal", "request_summary": "Invalid final format"}
    agent, state = start(sandbox, calls(("escalate_to_human", escalation)), UNREADABLE)
    reply = agent.run(state, "Please reserve 20 kWh for my Tata Nexon EV tomorrow at noon in 122011.")
    assert reply.outcome == Outcome.ERROR
    assert reply.model_error == "invalid_model_result"
    assert reply.activity[-1].result.status == "authorization_required"
    assert agent.tools.session_records(SESSION)[1] == []
