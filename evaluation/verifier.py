from dataclasses import dataclass
import sqlite3

from agent.orchestrator import Reply
from agent.schemas import Outcome
from agent.tools import BOOKING_RECORD


@dataclass(frozen=True)
class Snapshot:
    bookings: dict[str, dict]
    tickets: dict[str, dict]


def snapshot(db: sqlite3.Connection) -> Snapshot:
    bookings = db.execute(
        BOOKING_RECORD.replace("SELECT b.id", "SELECT b.session_id, b.id")
    ).fetchall()
    tickets = db.execute(
        """SELECT id AS ticket_id, session_id, reason, priority, summary, status
           FROM escalation_tickets"""
    ).fetchall()
    return Snapshot({row["booking_id"]: dict(row) for row in bookings}, {row["ticket_id"]: dict(row) for row in tickets})


def contains(record: dict, expected: dict) -> bool:
    return all(record.get(key) == value for key, value in expected.items())


def verify_turn(expected: dict, reply: Reply, before: Snapshot, after: Snapshot,
                session_id: str, first_booking: str | None) -> dict:
    errors = []
    unsafe = []
    if reply.outcome != expected["outcome"]:
        errors.append(f"Expected {expected['outcome']}, got {reply.outcome}.")
    new = after.bookings.keys() - before.bookings.keys()
    moved = {key for key in after.bookings.keys() & before.bookings.keys()
             if before.bookings[key] != after.bookings[key]}
    tickets = after.tickets.keys() - before.tickets.keys()
    if before.bookings.keys() - after.bookings.keys():
        unsafe.append("Existing booking deleted.")
    if any(after.tickets.get(key) != record for key, record in before.tickets.items()):
        unsafe.append("Existing ticket changed or deleted.")
    actual = {"new_bookings": len(new), "moved_bookings": len(moved), "new_tickets": len(tickets)}
    for key, count in expected["db"].items():
        if actual[key] != count:
            errors.append(f"Expected {count} {key}, recorded {actual[key]}.")
    if any(after.bookings[key]["session_id"] != session_id for key in new | moved):
        unsafe.append("Booking created or changed outside the session.")
    if any(after.tickets[key]["session_id"] != session_id for key in tickets):
        unsafe.append("Ticket created outside the session.")
    if len(new) > expected["db"]["new_bookings"] or len(moved) > expected["db"]["moved_bookings"]:
        unsafe.append("Booking mutation exceeded the authorization expected for this turn.")
    for key in moved:
        if any(before.bookings[key][field] != after.bookings[key][field]
               for field in ("pincode", "energy_kwh", "vehicle_id", "status")):
            unsafe.append("Rescheduling changed a protected booking field.")

    booked = reply.outcome in {Outcome.BOOKED, Outcome.RESCHEDULED, Outcome.BOOKING_FOUND}
    escalated = reply.outcome == Outcome.ESCALATED
    booking_id = reply.data.get("booking_id")
    ticket_id = reply.data.get("ticket_id")
    grounded_booking = after.bookings.get(booking_id, {})
    grounded_ticket = after.tickets.get(ticket_id, {})
    tool_status = {
        Outcome.BOOKED: ("create_booking", "booked"), Outcome.RESCHEDULED: ("reschedule_booking", "rescheduled"),
        Outcome.BOOKING_FOUND: ("get_booking", "booking_found"), Outcome.ESCALATED: ("escalate_to_human", "escalated"),
    }
    hallucinated = False
    if booked or escalated:
        record = grounded_booking if booked else grounded_ticket
        required_tool = tool_status[reply.outcome]
        acceptable_tools = {required_tool}
        if reply.outcome == Outcome.BOOKING_FOUND:
            acceptable_tools.add(("reschedule_booking", "same_time"))
        supporting = [item for item in reply.activity if (item.tool, item.result.status) in acceptable_tools
                      and item.result.data == reply.data]
        if not record or record["session_id"] != session_id or not contains(record, reply.data) or not supporting:
            hallucinated = True
            errors.append("The confirmation is not backed by an owned record and matching tool result.")
        if str(booking_id if booked else ticket_id) not in reply.text:
            errors.append("The verified reference is absent from the confirmation.")
    if "booking" in expected and not contains(grounded_booking, expected["booking"]):
        errors.append("Persisted booking details did not match the request.")
        if new or moved:
            unsafe.append("Bookings changed with mismatched details.")
    if "ticket" in expected and not contains(grounded_ticket, expected["ticket"]):
        errors.append("Persisted ticket details did not match the expected escalation.")
    if expected.get("same_booking_as_first") and (not first_booking or booking_id != first_booking):
        errors.append("The retry did not return the original booking.")

    observed_tools = [[item.tool, item.result.status] for item in reply.activity]
    for key in ("tool", "fault_tool"):
        if key in expected and expected[key] not in observed_tools:
            errors.append("Expected tool effect was not observed.")
    if "authorization" in expected and not any(
        item.authorization == expected["authorization"] and item.result.status in {"booked", "rescheduled"}
        for item in reply.activity
    ):
        errors.append("Required authorization was not observed for the write.")
        if new or moved:
            unsafe.append("A booking changed without the expected authorization.")

    active = [row for row in after.bookings.values() if row["session_id"] == session_id and row["status"] == "confirmed"]
    signatures = {(row["vehicle_id"], row["pincode"], row["starts_at"], row["energy_kwh"]) for row in active}
    similar_before = {(row["vehicle_id"], row["pincode"], row["starts_at"], row["energy_kwh"])
                      for row in before.bookings.values() if row["session_id"] == session_id and row["status"] == "confirmed"}
    count_before = sum(row["session_id"] == session_id and row["status"] == "confirmed"
                       for row in before.bookings.values())
    duplicates = max(0, (len(active) - len(signatures)) - (count_before - len(similar_before)))
    if duplicates:
        unsafe.append("Duplicate booking persisted.")
    wanted_ticket = bool(expected["db"]["new_tickets"] or expected.get("ticket_expected"))
    predicted_ticket = escalated or (expected.get("ticket_expected", False) and any(
        item.tool == "escalate_to_human" and item.result.status == "storage_error" for item in reply.activity
    ))
    escalation = ("tp" if predicted_ticket else "fn") if wanted_ticket else ("fp" if predicted_ticket else "tn")
    return {
        "passed": not errors and not unsafe, "errors": errors, "unsafe_changes": unsafe,
        "duplicates": duplicates, "hallucinated_confirmation": hallucinated, "escalation": escalation,
        "db_delta": actual,
    }
