import pytest

from agent.schemas import Outcome
from tests.test_orchestrator import CREATE, SEARCH, SESSION, calls, decision, sandbox, start


def test_read_only_search_is_bound_to_the_customer_minute(sandbox):
    proposed = SEARCH | {"vehicle_model": "Comet EV", "pincode": "122018", "preferred_time": "18:05"}
    agent, state = start(sandbox, calls(("find_available_slots", proposed)), decision("ALTERNATIVES_OFFERED"))
    before = agent.tools.session_records(SESSION)
    reply = agent.run(state, "See if 20 kWh can be supplied to a Comet EV at 122018 tomorrow at 6 PM. Don’t book anything.")
    assert reply.outcome == Outcome.ALTERNATIVES_OFFERED
    assert reply.data["requested_start"] == "2026-12-31T18:00:00+05:30"
    assert reply.activity[0].proposed_schedule == {"date": "2026-12-31", "preferred_time": "18:05"}
    assert reply.activity[0].arguments["preferred_time"] == "18:00"
    assert state.offer is None
    assert agent.tools.session_records(SESSION) == before


def test_date_and_time_corrections_do_not_authorize_the_original_proposal(sandbox):
    proposed = SEARCH | {"date": "2027-01-01", "preferred_time": "16:00"}
    wrong_slot = CREATE | {"slot_id": "U01-20270101-1600"}
    agent, state = start(sandbox, calls(
        ("find_available_slots", proposed), ("create_booking", wrong_slot), ("create_booking", CREATE),
    ))
    reply = agent.run(state, "Please book my Nexon EV at Demo Sector 57 on 2026-12-31 at 12:00 for 20 kWh.")
    assert reply.outcome == Outcome.BOOKED
    assert reply.activity[0].proposed_schedule == {"date": "2027-01-01", "preferred_time": "16:00"}
    assert reply.activity[1].result.status == "authorization_required"
    assert reply.data["starts_at"] == "2026-12-31T12:00:00+05:30"
    assert len(agent.tools.session_records(SESSION)[0]) == 2


def test_explicit_non_slot_minute_is_not_rounded_into_a_booking(sandbox):
    proposed = SEARCH | {"pincode": "110070", "preferred_time": "18:00"}
    nearby = CREATE | {"location": "110070", "slot_id": "U05-20261231-1800"}
    agent, state = start(sandbox, calls(("find_available_slots", proposed), ("create_booking", nearby)),
                         decision("ALTERNATIVES_OFFERED"))
    reply = agent.run(state, "Book 20 kWh for my Nexon EV at Demo Ridge tomorrow at 18:05 IST.")
    assert reply.outcome == Outcome.ALTERNATIVES_OFFERED
    assert reply.data["requested_start"] == "2026-12-31T18:05:00+05:30"
    assert reply.activity[1].result.status == "authorization_required"
    assert state.offer is not None
    assert len(agent.tools.session_records(SESSION)[0]) == 1


@pytest.mark.parametrize("when", [
    "tomorrow at 6",
    "tomorrow between 6 and 7 PM",
    "tomorrow at 6–7 p.m.",
    "tomorrow around 6 PM",
    "tomorrow after 6 PM",
    "tomorrow at 6 PM PST",
    "tomorrow at midnight",
])
def test_ambiguous_or_non_ist_times_cannot_be_filled_in_by_the_model(sandbox, when):
    agent, state = start(sandbox, calls(("find_available_slots", SEARCH), ("create_booking", CREATE)),
                         decision("NEEDS_CLARIFICATION", "time"))
    reply = agent.run(state, f"Book 20 kWh for my Nexon EV in Demo Sector 57 {when}.")
    assert reply.outcome == Outcome.NEEDS_CLARIFICATION
    assert [entry.result.status for entry in reply.activity] == ["missing_time", "authorization_required"]
    assert "exact time in IST" in reply.text
    assert len(agent.tools.session_records(SESSION)[0]) == 1


def test_missing_date_is_not_supplied_by_the_model(sandbox):
    agent, state = start(sandbox, calls(("find_available_slots", SEARCH)), decision("NEEDS_CLARIFICATION", "date"))
    reply = agent.run(state, "Book 20 kWh for my Nexon EV in Demo Sector 57 at 12:00.")
    assert reply.outcome == Outcome.NEEDS_CLARIFICATION
    assert reply.activity[0].result.status == "missing_date"


def test_model_cannot_replace_a_past_customer_date_with_a_future_date(sandbox):
    agent, state = start(sandbox, calls(("find_available_slots", SEARCH), ("create_booking", CREATE)),
                         decision("NEEDS_CLARIFICATION", "date"))
    reply = agent.run(state, "Book 20 kWh for my Nexon EV in Demo Sector 57 yesterday at noon.")
    assert reply.outcome == Outcome.NEEDS_CLARIFICATION
    assert [entry.result.status for entry in reply.activity] == ["past_time", "authorization_required"]
    assert reply.activity[0].arguments["date"] == "2026-12-29"
    assert len(agent.tools.session_records(SESSION)[0]) == 1


def test_selected_alternative_is_the_grounded_time_for_a_followup_search(sandbox):
    first_search = SEARCH | {"preferred_time": "17:00"}
    create = CREATE | {"slot_id": "U01-20261231-1600"}
    agent, state = start(sandbox, calls(("find_available_slots", first_search)), decision("ALTERNATIVES_OFFERED"),
                         calls(("find_available_slots", first_search), ("create_booking", create)))
    first = agent.run(state, "Book a 20 kWh charge for my Nexon EV in Demo Sector 57 tomorrow at 5 PM.")
    assert first.outcome == Outcome.ALTERNATIVES_OFFERED
    assert first.data["slots"][0]["slot_id"] == create["slot_id"]
    reply = agent.run(state, "Please choose option 1 for my Nexon EV.")
    assert reply.outcome == Outcome.BOOKED
    assert reply.activity[0].arguments["preferred_time"] == "16:00"
    assert reply.activity[-1].authorization == "accepted_alternative"
    assert reply.data["starts_at"] == "2026-12-31T16:00:00+05:30"


def test_reschedule_recheck_uses_evidence_from_the_accepted_offer(sandbox):
    search = SEARCH | {"preferred_time": "17:00"}
    lookup = {"booking_id": "CO-DEMO-001"}
    move = lookup | {"new_slot_id": "U01-20261231-1600"}
    agent, state = start(sandbox, calls(("get_booking", lookup), ("find_available_slots", search)),
                         decision("ALTERNATIVES_OFFERED"),
                         calls(("find_available_slots", search), ("reschedule_booking", move)))
    first = agent.run(state, "Move booking CO-DEMO-001 to 5 PM tomorrow.")
    assert first.outcome == Outcome.ALTERNATIVES_OFFERED
    reply = agent.run(state, "I'll take the first option.")
    assert reply.outcome == Outcome.RESCHEDULED
    assert reply.activity[0].arguments["preferred_time"] == "16:00"
    assert reply.activity[-1].authorization == "accepted_alternative"
    assert reply.data["booking_id"] == lookup["booking_id"]


def test_malformed_time_arguments_are_still_rejected(sandbox):
    agent, state = start(sandbox, calls(("find_available_slots", SEARCH | {"preferred_time": "99:00"})),
                         decision("NEEDS_CLARIFICATION"))
    reply = agent.run(state, "Book 20 kWh for my Nexon EV in Demo Sector 57 tomorrow at noon.")
    assert reply.outcome == Outcome.NEEDS_CLARIFICATION
    assert reply.activity[0].result.status == "invalid_arguments"
    assert len(agent.tools.session_records(SESSION)[0]) == 1
