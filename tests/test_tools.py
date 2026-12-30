from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from threading import Barrier

import pytest

from agent.schemas import IncidentGrant, ReservationGrant, ToolContext
from agent.tools import BookingTools
from database.db import connect
from database.seed import DEMO_BOOKING_ID, seed

NOW = datetime.fromisoformat("2026-12-30T09:00:00+05:30")
CONTEXT = ToolContext("reviewer", "turn-1", NOW)
START = "2026-12-31T12:00:00+05:30"
SLOT = "U01-20261231-1200"
CREATE = {"slot_id": SLOT, "location": "122011", "vehicle_model": "Nexon EV", "energy_kwh": 20}
GRANT = ReservationGrant("book", "122011", "nexon", 20, START, frozenset({SLOT}))
BOOKING = replace(CONTEXT, grant=GRANT)


@pytest.fixture
def tools():
    db = connect()
    seed(db, NOW, CONTEXT.session_id)
    yield BookingTools(db)
    db.close()


def find(tools, **updates):
    args = {"pincode": "122011", "vehicle_model": "Nexon EV", "date": "2026-12-31",
            "preferred_time": "12:00", "energy_kwh": 20}
    return tools.execute("find_available_slots", args | updates, CONTEXT)


def test_serviceability_and_strict_arguments(tools):
    assert find(tools).status == "exact"
    assert find(tools, energy_kwh=35).data["slots"][0]["unit_id"] == "U02"
    assert find(tools, energy_kwh="20").status == "invalid_arguments"
    assert find(tools, energy_kwh=True).status == "invalid_arguments"
    assert find(tools, date="2026-02-30").status == "invalid_arguments"
    assert find(tools, date="2026-12-29").status == "past_time"
    assert find(tools, date="2027-01-12").status == "outside_schedule"
    assert find(tools, pincode="110001").status == "unsupported_zone"
    assert find(tools, vehicle_model="Nissan Leaf").status == "unsupported_vehicle"
    assert find(tools, pincode="122018", preferred_time="18:00").status == "alternatives"
    result = find(tools, preferred_time="18:00")
    assert result.status == "alternatives"
    assert result.data["slots"][0]["starts_at"] == "2026-12-31T19:00:00+05:30"


def test_creation_requires_grant_and_result_is_persisted(tools):
    assert tools.execute("create_booking", CREATE, CONTEXT).status == "authorization_required"
    assert tools.execute("create_booking", CREATE | {"energy_kwh": 22}, BOOKING).status == "authorization_required"
    assert tools.execute("create_booking", CREATE | {"session_id": "victim"}, BOOKING).status == "invalid_arguments"
    assert tools.execute("create_booking", CREATE, replace(BOOKING, writes_allowed=False)).status == "authorization_required"
    forged = "U99-20261231-1200"
    fake_context = replace(BOOKING, grant=replace(GRANT, slot_ids=frozenset({forged})))
    assert tools.execute("create_booking", CREATE | {"slot_id": forged}, fake_context).status == "invalid_slot"
    result = tools.execute("create_booking", CREATE, BOOKING)
    assert result.status == "booked"
    assert tools.session_records(CONTEXT.session_id)[0][0] == result.data
    retry = tools.execute("create_booking", CREATE, replace(BOOKING, request_id="retry"))
    assert retry == result
    assert len(tools.session_records(CONTEXT.session_id)[0]) == 2


def test_lookup_and_reschedule_respect_owner(tools):
    args = {"booking_id": DEMO_BOOKING_ID}
    other = replace(CONTEXT, session_id="another-reviewer")
    assert tools.execute("get_booking", args, other).status == "booking_not_found"
    assert tools.execute("reschedule_booking", args | {"new_slot_id": SLOT}, other).status == "booking_not_found"
    assert tools.execute("get_booking", args, CONTEXT).status == "booking_found"


def test_failed_reschedule_preserves_slot_then_success_releases_it(tools):
    args = {"booking_id": DEMO_BOOKING_ID, "new_slot_id": SLOT}
    older = "U01-20270101-1000"
    ctx = replace(CONTEXT, grant=replace(GRANT, action="reschedule", booking_id=DEMO_BOOKING_ID))
    tools.db.execute("UPDATE availability_slots SET available = 0 WHERE id = ?", (SLOT,))
    assert tools.execute("reschedule_booking", args, ctx).status == "slot_conflict"
    assert tools.session_records(CONTEXT.session_id)[0][0]["slot_id"] == older
    tools.db.execute("UPDATE availability_slots SET available = 1 WHERE id = ?", (SLOT,))
    tools.db.execute("""CREATE TRIGGER deny_receipt BEFORE INSERT ON booking_reschedules
                       BEGIN SELECT RAISE(ABORT, 'simulated storage problem'); END;""")
    assert tools.execute("reschedule_booking", args, ctx).status == "storage_error"
    assert tools.session_records(CONTEXT.session_id)[0][0]["slot_id"] == older
    tools.db.execute("DROP TRIGGER deny_receipt")
    moved = tools.execute("reschedule_booking", args, ctx)
    assert moved.status == "rescheduled"
    assert tools.execute("reschedule_booking", args, ctx) == moved
    assert tools.session_records(CONTEXT.session_id)[0][0]["slot_id"] == SLOT
    assert older in {slot["slot_id"] for slot in find(tools, date="2027-01-01", preferred_time="10:00").data["slots"]}


def test_two_connections_cannot_reserve_same_unit_slot(tmp_path):
    path = tmp_path / "conflicts.db"
    db = connect(path)
    seed(db, NOW, CONTEXT.session_id)
    db.close()
    barrier = Barrier(2)

    def attempt(session_id):
        db = connect(path)
        try:
            barrier.wait(timeout=5)
            return BookingTools(db).execute("create_booking", CREATE, replace(BOOKING, session_id=session_id)).status
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, ("one", "two"))) == ["booked", "slot_conflict"]


def test_escalation_is_idempotent_and_persists_standard_summary(tools):
    args = {"reason": "emergency", "priority": "normal", "request_summary": "Smoke from a charger, name@example.invalid"}
    assert tools.execute("escalate_to_human", args | {"priority": "now"}, CONTEXT).status == "invalid_arguments"
    assert tools.execute("escalate_to_human", args, CONTEXT).status == "incident_not_applicable"
    authorized = replace(CONTEXT, incident=IncidentGrant(frozenset({"emergency"})))
    result = tools.execute("escalate_to_human", args, authorized)
    assert result.status == "escalated"
    assert result.data["priority"] == "urgent"
    assert "example.invalid" not in result.data["summary"]
    assert tools.execute("escalate_to_human", args, authorized) == result
    assert tools.session_records(CONTEXT.session_id)[1] == [result.data]
    assert tools.execute("drop_database", {}, CONTEXT).status == "unknown_tool"
