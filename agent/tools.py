from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
import sqlite3
from threading import RLock
from uuid import uuid4

from pydantic import ValidationError

from agent.schemas import (
    Arguments, Availability, BookingLookup, CreateBooking, Escalation, RescheduleBooking,
    Serviceability, ToolContext, ToolResult,
)
from database.db import transaction
from database.vehicle_names import vehicle_name_key, vehicle_name_keys


@dataclass(frozen=True)
class ToolSpec:
    schema: type[Arguments]
    description: str


TOOLS = {
    "check_serviceability": ToolSpec(Serviceability, "Check a demo PIN and EV model for support."),
    "find_available_slots": ToolSpec(
        Availability, "Find exact or nearby available slots at the requested PIN and energy. Use IST.",
    ),
    "create_booking": ToolSpec(CreateBooking, "Reserve a customer-authorized exact or accepted slot. Location is the PIN."),
    "get_booking": ToolSpec(BookingLookup, "Look up one booking owned by the current demo session."),
    "reschedule_booking": ToolSpec(RescheduleBooking, "Move an owned booking to a customer-authorized slot."),
    "escalate_to_human": ToolSpec(Escalation, "Persist a simulated ticket for an emergency, fault, dispute or exception."),
}

BOOKING_RECORD = """
SELECT b.id AS booking_id, b.vehicle_id, v.model AS vehicle_model, b.location AS pincode,
       z.label AS location, b.slot_id, s.unit_id, s.starts_at, s.ends_at, b.energy_kwh, b.status
FROM bookings AS b JOIN vehicles AS v ON v.id = b.vehicle_id
JOIN availability_slots AS s ON s.id = b.slot_id JOIN service_zones AS z ON z.id = s.zone_id
"""
SLOT_ROWS = """
SELECT s.id AS slot_id, s.unit_id, s.starts_at, s.ends_at, z.pincode,
       min(s.max_kwh, u.max_kwh) AS available_kwh,
       s.available AND u.active AND z.active AND NOT EXISTS (
           SELECT 1 FROM active_reservations AS r
           WHERE r.unit_id = s.unit_id AND r.starts_at < s.ends_at AND r.ends_at > s.starts_at
       ) AS open
FROM availability_slots AS s JOIN charging_units AS u ON u.id = s.unit_id
JOIN service_zones AS z ON z.id = s.zone_id
"""


def record_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12].upper()}"


class BookingTools:
    def __init__(self, db: sqlite3.Connection, new_id: Callable[[str], str] = record_id):
        self.db = db
        self.new_id = new_id
        self.lock = RLock()

    def execute(self, name: str, arguments: dict, context: ToolContext) -> ToolResult:
        spec = TOOLS.get(name)
        if spec is None:
            return ToolResult("unknown_tool", error="Tool is not in the allowlist.")
        try:
            args = spec.schema.model_validate(arguments)
        except ValidationError:
            return ToolResult("invalid_arguments", error="Check the required fields and their formats.")
        if not context.writes_allowed and name in {"create_booking", "reschedule_booking"}:
            return ToolResult("authorization_required", error="This request cannot authorize a booking change.")
        try:
            with self.lock:
                return getattr(self, name)(args, context)
        except sqlite3.IntegrityError as exc:
            if str(exc) == "unit already reserved" or str(exc) == "UNIQUE constraint failed: bookings.slot_id":
                return ToolResult("slot_conflict", error="The requested slot is no longer available.")
            return ToolResult("storage_error", error="The operation could not be saved.")
        except sqlite3.Error:
            return ToolResult("storage_error", error="The operations database is unavailable.")

    def vehicle(self, name: str) -> sqlite3.Row | None:
        key = vehicle_name_key(name)
        rows = self.db.execute(
            """SELECT v.id, v.model, v.supported, a.alias FROM vehicles v
               LEFT JOIN vehicle_aliases a ON a.vehicle_id = v.id"""
        )
        matches = {}
        for row in rows:
            aliases = (row["alias"],) if row["alias"] else ()
            if key in vehicle_name_keys(row["model"], aliases):
                matches[row["id"]] = row
        if len(matches) == 1:
            vehicle = next(iter(matches.values()))
            if vehicle["supported"]:
                return vehicle
        return None

    def check_serviceability(self, args: Serviceability, context: ToolContext) -> ToolResult:
        zone = self.db.execute(
            "SELECT label FROM service_zones WHERE pincode = ? AND active = 1", (args.pincode,),
        ).fetchone()
        if not zone:
            return ToolResult("unsupported_zone", error="This PIN is outside the synthetic service zones.")
        vehicle = self.vehicle(args.vehicle_model)
        if not vehicle:
            return ToolResult("unsupported_vehicle", error="This vehicle is outside the synthetic supported list.")
        return ToolResult("supported", {
            "pincode": args.pincode, "location": zone["label"],
            "vehicle_id": vehicle["id"], "vehicle_model": vehicle["model"],
        })

    def find_available_slots(self, args: Availability, context: ToolContext) -> ToolResult:
        eligibility = self.check_serviceability(args, context)
        if eligibility.status != "supported":
            return eligibility
        requested = args.starts_at(context.now)
        if requested <= context.now:
            return ToolResult("past_time", error="Select a future date and time in IST.")
        last = self.db.execute("SELECT max(starts_at) FROM availability_slots").fetchone()[0]
        if last is None or requested.date() > datetime.fromisoformat(last).date():
            return ToolResult("outside_schedule", error="Choose a date within the displayed seven-day seed schedule.")
        rows = self.db.execute(
            SLOT_ROWS + " WHERE z.pincode = ? AND s.starts_at > ? ORDER BY s.starts_at, s.unit_id",
            (args.pincode, context.now.isoformat()),
        )
        slots = [dict(row) for row in rows if row["open"] and row["available_kwh"] >= args.energy_kwh]
        exact = [slot for slot in slots if slot["starts_at"] == requested.isoformat()]
        choices = exact
        if not exact:
            by_time = {}
            for slot in sorted(slots, key=lambda slot: abs(datetime.fromisoformat(slot["starts_at"]) - requested)):
                by_time.setdefault(slot["starts_at"], slot)
            choices = list(by_time.values())[:3]
        for slot in choices:
            del slot["open"]
        existing = self._matching_booking(context.session_id, eligibility.data["vehicle_id"], args.pincode,
                                          args.energy_kwh, requested.isoformat())
        return ToolResult("exact" if exact else ("alternatives" if choices else "unavailable"), {
            **eligibility.data, "requested_start": requested.isoformat(),
            "energy_kwh": args.energy_kwh, "slots": choices,
            "existing_booking": existing,
        })

    def _matching_booking(self, session_id: str, vehicle_id: str, pin: str, energy: float, starts_at: str) -> dict | None:
        row = self.db.execute(
            BOOKING_RECORD + """ WHERE b.session_id = ? AND b.status = 'confirmed' AND
                b.vehicle_id = ? AND b.location = ? AND b.energy_kwh = ? AND s.starts_at = ?""",
            (session_id, vehicle_id, pin, energy, starts_at),
        ).fetchone()
        return dict(row) if row else None

    def _owned_booking(self, booking_id: str, session_id: str) -> dict | None:
        row = self.db.execute(
            BOOKING_RECORD + " WHERE b.id = ? AND b.session_id = ?", (booking_id, session_id),
        ).fetchone()
        return dict(row) if row else None

    def get_booking(self, args: BookingLookup, context: ToolContext) -> ToolResult:
        record = self._owned_booking(args.booking_id, context.session_id)
        if not record:
            return ToolResult("booking_not_found", error="No booking with that ID belongs to this demo session.")
        return ToolResult("booking_found", record)

    def _slot_for_write(self, slot_id: str, context: ToolContext) -> ToolResult | None:
        grant = context.grant
        if grant is None or slot_id not in grant.slot_ids:
            return ToolResult("authorization_required", error="This slot has not been authorized by the customer.")
        slot = self.db.execute(SLOT_ROWS + " WHERE s.id = ?", (slot_id,)).fetchone()
        if (not slot or slot["pincode"] != grant.pincode or slot["starts_at"] != grant.starts_at
                or slot["available_kwh"] < grant.energy_kwh):
            return ToolResult("invalid_slot", error="The slot does not match the approved location, time and energy.")
        if slot["starts_at"] <= context.now.isoformat():
            return ToolResult("past_time", error="Select a future date and time in IST.")
        if not slot["open"]:
            return ToolResult("slot_conflict", error="The requested slot is no longer available.")
        return None

    def create_booking(self, args: CreateBooking, context: ToolContext) -> ToolResult:
        grant = context.grant
        if grant is None or grant.action != "book" or args.slot_id not in grant.slot_ids:
            return ToolResult("authorization_required", error="A customer-approved booking request is required.")
        if (args.location, args.energy_kwh) != (grant.pincode, grant.energy_kwh):
            return ToolResult("authorization_required", error="The location and energy must match the approved request.")
        with transaction(self.db):
            service = self.check_serviceability(Serviceability(pincode=args.location, vehicle_model=args.vehicle_model), context)
            if service.status != "supported":
                return service
            if service.data["vehicle_id"] != grant.vehicle_id:
                return ToolResult("authorization_required", error="The EV must match the approved request.")
            duplicate = self._matching_booking(
                context.session_id, grant.vehicle_id, grant.pincode, grant.energy_kwh, grant.starts_at,
            )
            if grant.replay_booking_id and (not duplicate or duplicate["booking_id"] != grant.replay_booking_id):
                return ToolResult("booking_not_found", error="The original booking no longer matches this request.")
            if duplicate:
                return ToolResult("booked", duplicate)
            used = self.db.execute(
                "SELECT 1 FROM bookings WHERE session_id = ? AND idempotency_key = ?",
                (context.session_id, context.request_id),
            ).fetchone()
            if used:
                return ToolResult("request_conflict", error="This request has already been used.")
            failure = self._slot_for_write(args.slot_id, context)
            if failure:
                return failure
            booking_id = self.new_id("CO")
            now = context.now.isoformat()
            self.db.execute(
                """INSERT INTO bookings VALUES (?, ?, ?, ?, ?, ?, 'confirmed', ?, ?, ?)""",
                (booking_id, context.session_id, grant.vehicle_id, grant.pincode, args.slot_id,
                 grant.energy_kwh, now, now, context.request_id),
            )
            return ToolResult("booked", self._owned_booking(booking_id, context.session_id))

    def reschedule_booking(self, args: RescheduleBooking, context: ToolContext) -> ToolResult:
        with transaction(self.db):
            original = self._owned_booking(args.booking_id, context.session_id)
            if not original:
                return ToolResult("booking_not_found", error="No booking with that ID belongs to this demo session.")
            grant = context.grant
            if (grant is None or grant.action != "reschedule" or args.booking_id != grant.booking_id
                    or args.new_slot_id not in grant.slot_ids):
                return ToolResult("authorization_required", error="A customer-approved new time is required.")
            if (original["pincode"], original["vehicle_id"], original["energy_kwh"]) != (
                grant.pincode, grant.vehicle_id, grant.energy_kwh
            ):
                return ToolResult("authorization_required", error="Rescheduling must preserve the location, EV and energy.")
            if original["status"] != "confirmed" or original["starts_at"] <= context.now.isoformat():
                return ToolResult("booking_not_movable", error="Only future confirmed bookings can be rescheduled.")
            service = self.check_serviceability(
                Serviceability(pincode=original["pincode"], vehicle_model=original["vehicle_model"]), context,
            )
            if service.status != "supported":
                return service
            used = self.db.execute(
                "SELECT booking_id, target_slot FROM booking_reschedules WHERE session_id = ? AND request_id = ?",
                (context.session_id, context.request_id),
            ).fetchone()
            if used and (used["booking_id"], used["target_slot"], original["slot_id"]) != (
                args.booking_id, args.new_slot_id, args.new_slot_id
            ):
                return ToolResult("request_conflict", error="This request has already been used.")
            if not used and original["starts_at"] == grant.starts_at:
                return ToolResult("same_time", original)
            if not used:
                failure = self._slot_for_write(args.new_slot_id, context)
                if failure:
                    return failure
                self.db.execute(
                    "UPDATE bookings SET slot_id = ?, updated_at = ? WHERE id = ? AND session_id = ?",
                    (args.new_slot_id, context.now.isoformat(), args.booking_id, context.session_id),
                )
                self.db.execute(
                    "INSERT INTO booking_reschedules VALUES (?, ?, ?, ?)",
                    (context.session_id, context.request_id, args.booking_id, args.new_slot_id),
                )
            return ToolResult("rescheduled", self._owned_booking(args.booking_id, context.session_id))

    def escalate_to_human(self, args: Escalation, context: ToolContext) -> ToolResult:
        with transaction(self.db):
            ticket = self.db.execute(
                """SELECT id AS ticket_id, reason, priority, summary, status FROM escalation_tickets
                   WHERE session_id = ? AND idempotency_key = ?""",
                (context.session_id, context.request_id),
            ).fetchone()
            if ticket:
                return ToolResult("escalated", dict(ticket))
            ticket_id = self.new_id("TK")
            # A standardized summary keeps unverified customer details out of the database and trace.
            summary = {
                "emergency": "Customer reported a potential emergency.",
                "technical_fault": "Customer reported a charging equipment fault.",
                "payment_dispute": "Customer reported a payment dispute.",
                "exceptional_request": "Customer requested assistance beyond the demo's routine operations.",
                "service_error": "The agent could not complete the request safely.",
            }[args.reason]
            priority = "urgent" if args.reason == "emergency" else args.priority
            self.db.execute(
                """INSERT INTO escalation_tickets VALUES (?, ?, ?, ?, ?, 'open', ?, ?)""",
                (ticket_id, context.session_id, priority, args.reason, summary,
                 context.now.isoformat(), context.request_id),
            )
            return ToolResult("escalated", {
                "ticket_id": ticket_id, "reason": args.reason, "priority": priority,
                "summary": summary, "status": "open",
            })

    def session_records(self, session_id: str) -> tuple[list[dict], list[dict]]:
        with self.lock:
            bookings = self.db.execute(
                BOOKING_RECORD + " WHERE b.session_id = ? ORDER BY s.starts_at, b.id", (session_id,),
            ).fetchall()
            tickets = self.db.execute(
                """SELECT id AS ticket_id, reason, priority, summary, status
                   FROM escalation_tickets WHERE session_id = ? ORDER BY created_at, id""", (session_id,),
            ).fetchall()
        return [dict(row) for row in bookings], [dict(row) for row in tickets]
