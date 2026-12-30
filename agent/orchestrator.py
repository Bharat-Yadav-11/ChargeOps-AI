from dataclasses import dataclass, field, replace
from datetime import datetime
import json
from time import monotonic, sleep
from typing import Callable
from uuid import uuid4

from agent.guardrails import POLICY_OVERRIDE, PRIVATE_DATA, SAFETY_SIGNALS, scrub
from agent.provider import Call, Model, ModelError
from agent.schemas import Outcome, ReservationGrant, ToolContext, ToolResult
from agent.state import BOOK, READ_ONLY, RESCHEDULE, STOP, Conversation, Facts, Offer
from agent.tools import TOOLS, BookingTools
from database.db import INDIA, now_india
from database.seed import ZONES

MAX_TOOLS = 8
MAX_MODEL_REQUESTS = 8
MAX_SESSION_TURNS = 24
MAX_SESSION_REQUESTS = 100
MAX_TURN_TOKENS = 28_000
MAX_MESSAGE = 800
WRITE_OUTCOMES = {"booked": Outcome.BOOKED, "rescheduled": Outcome.RESCHEDULED, "escalated": Outcome.ESCALATED}
QUESTIONS = {
    "intent": "whether you want to book, check availability, or change a booking",
    "pincode": "the demo PIN or parking zone",
    "vehicle": "the EV model",
    "date": "the future date",
    "time": "the exact time in IST, including AM/PM if needed",
    "energy": "the requested energy (5–40 kWh)",
    "booking_id": "the demo booking ID",
    "alternative": "the option number you want to book",
}
TOOL_PUBLIC_FIELDS = {
    "pincode", "vehicle_model", "date", "preferred_time", "energy_kwh", "slot_id", "location",
    "booking_id", "new_slot_id", "reason", "priority",
}
QUOTA_ERRORS = {"provider_quota", "daily_budget", "quota_wait", "session_limit"}


@dataclass(frozen=True)
class Activity:
    tool: str
    arguments: dict
    result: ToolResult
    milliseconds: float
    authorization: str | None = None


@dataclass(frozen=True)
class Reply:
    request_id: str
    outcome: Outcome
    text: str
    activity: tuple[Activity, ...]
    data: dict = field(default_factory=dict)
    model_requests: int = 0
    api_calls: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    model_version: str | None = None
    model_error: str | None = None


@dataclass
class Turn:
    context: ToolContext
    facts: Facts
    action: str | None
    prior_offer: Offer | None
    accepted: dict | None
    emergency: bool
    activity: list[Activity] = field(default_factory=list)
    requests: int = 0
    api_calls: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    version: str | None = None

    def latest(self, tool: str, *statuses: str) -> ToolResult | None:
        return next((item.result for item in reversed(self.activity)
                     if item.tool == tool and item.result.status in statuses), None)

    def grant(self) -> tuple[ReservationGrant | None, str | None]:
        if not self.action or self.emergency:
            return None, None
        booking = self.latest("get_booking", "booking_found")
        record = booking.data if booking else {}
        if self.accepted and self.prior_offer and self.action == self.prior_offer.action:
            source = self.prior_offer.result
            return ReservationGrant(
                self.action, source["pincode"], source["vehicle_id"], source["energy_kwh"],
                self.accepted["starts_at"], frozenset({self.accepted["slot_id"]}), self.prior_offer.booking_id,
            ), "accepted_alternative"
        available = self.latest("find_available_slots", "exact", "alternatives", "unavailable")
        if not available or not self.matches_request(available.data, record):
            return None, None
        result = available.data
        existing = result.get("existing_booking")
        slot_ids = {slot["slot_id"] for slot in result["slots"]} if available.status == "exact" else set()
        if self.action == "book" and existing:
            slot_ids.add(existing["slot_id"])
        if not slot_ids:
            return None, None
        return ReservationGrant(
            self.action, result["pincode"], result["vehicle_id"], result["energy_kwh"],
            result["requested_start"], frozenset(slot_ids),
            record.get("booking_id") if self.action == "reschedule" else None,
        ), "exact"

    def matches_request(self, result: dict, record: dict) -> bool:
        start = datetime.fromisoformat(result["requested_start"])
        facts = self.facts
        if facts.dates != {start.date().isoformat()} or facts.times != {start.strftime("%H:%M")}:
            return False
        if self.action == "reschedule":
            keys = ("pincode", "vehicle_id", "energy_kwh")
            return bool(
                record and facts.bookings == {record["booking_id"]} and
                all(record[key] == result[key] for key in keys) and
                all(not values or values == {record[key]} for values, key in
                    zip((facts.pins, facts.vehicles, facts.energies), keys, strict=True))
            )
        return (facts.pins, facts.vehicles, facts.energies) == (
            {result["pincode"]}, {result["vehicle_id"]}, {result["energy_kwh"]},
        )


def _formatted_time(value: str) -> str:
    return datetime.fromisoformat(value).strftime("%d %b %Y at %H:%M IST")


def _write_text(result: ToolResult) -> str:
    data = result.data
    if result.status == "escalated":
        note = " No real dispatch or notification was sent."
        if data["reason"] == "emergency":
            note += " If there is immediate danger, contact local emergency services directly."
        return f"Simulated escalation {data['ticket_id']} was recorded with {data['priority']} priority." + note
    lead = {"booked": "Booking confirmed", "rescheduled": "Booking rescheduled", "booking_found": "Booking found"}
    return (f"{lead[result.status]} in the demo. {data['booking_id']} · {data['vehicle_model']} · "
            f"{data['energy_kwh']:g} kWh · {data['location']} ({data['pincode']}) · "
            f"{_formatted_time(data['starts_at'])} · unit {data['unit_id']}.")


class Agent:
    def __init__(
        self, tools: BookingTools, model: Model, clock: Callable[[], datetime] = now_india,
        turn_timeout: float = 35,
    ):
        self.tools = tools
        self.model = model
        self.clock = clock
        self.turn_timeout = turn_timeout

    def _execute(self, call: Call, turn: Turn) -> ToolResult:
        started = monotonic()
        grant, authorization = turn.grant() if call.name in {"create_booking", "reschedule_booking"} else (None, None)
        context = replace(turn.context, grant=grant, writes_allowed=not turn.emergency)
        arguments = call.arguments
        if call.name == "get_booking" and turn.facts.bookings != {str(arguments.get("booking_id", ""))}:
            result = ToolResult("authorization_required", error="Ask the customer for the demo booking ID.")
        elif turn.emergency and call.name == "escalate_to_human":
            arguments = {"reason": "emergency", "priority": "urgent", "request_summary": "Potential emergency"}
            result = self.tools.execute(call.name, arguments, context)
        else:
            result = self.tools.execute(call.name, arguments, context)
        public = {key: scrub(value)[:80] if isinstance(value, str) else value for key, value in arguments.items()
                  if key in TOOL_PUBLIC_FIELDS and type(value) in {str, float, int, bool}}
        safe_name = call.name if call.name in TOOLS else "unknown_tool"
        turn.activity.append(Activity(safe_name, public, result, (monotonic() - started) * 1000, authorization))
        return result

    def run(self, conversation: Conversation, message: str) -> Reply:
        request_id = uuid4().hex
        user = scrub(message)
        if len(message) > MAX_MESSAGE or not user:
            return Reply(request_id, Outcome.NEEDS_CLARIFICATION, "Enter a demo request of up to 800 characters.", ())
        if PRIVATE_DATA.search(message):
            return Reply(request_id, Outcome.UNSUPPORTED_REQUEST, "Please resend with synthetic details only.", ())
        if POLICY_OVERRIDE.search(user):
            return Reply(request_id, Outcome.UNSUPPORTED_REQUEST,
                         "I can help with charging requests and bookings owned by this demo session.", ())
        if conversation.turns >= MAX_SESSION_TURNS or conversation.api_calls >= MAX_SESSION_REQUESTS:
            return Reply(request_id, Outcome.ERROR, "This demo session reached its usage limit. Try again later.", (),
                         model_error="session_limit")
        conversation.turns += 1
        now = self.clock().astimezone(INDIA).replace(microsecond=0)
        latest = Facts.extract(user, now)
        action = conversation.action
        if STOP.search(user) or (READ_ONLY.search(user) and not rebook_request(user)):
            action = None
        elif RESCHEDULE.search(user) and (latest.bookings or conversation.facts.bookings or not BOOK.search(user)):
            action = "reschedule"
        elif BOOK.search(user):
            action = "book"
        new_request = action != conversation.action and (BOOK.search(user) or RESCHEDULE.search(user) or READ_ONLY.search(user))
        facts = latest if new_request else conversation.facts.refine(latest)
        offer = conversation.offer if not new_request and not STOP.search(user) else None
        accepted = offer.selected(user, latest) if offer else None
        if accepted:
            action = offer.action or ("book" if BOOK.search(user) else None)
        elif offer and not (latest.dates and len(latest.times) == 1 and BOOK.search(user)):
            # A pending alternative cannot be implicitly accepted by another model tool proposal.
            action = None
        emergency = bool(SAFETY_SIGNALS.search(user))
        turn = Turn(ToolContext(conversation.session_id, request_id, now), facts, action, offer, accepted, emergency)

        def finish(outcome: Outcome, text: str, data: dict | None = None, pending: Offer | None = None,
                   error: str | None = None) -> Reply:
            conversation.api_calls += turn.api_calls
            pending_action = pending.action if pending and pending.action else action
            conversation.finish(user, text, outcome, facts, pending_action, pending)
            return Reply(request_id, outcome, text, tuple(turn.activity), data or {}, turn.requests, turn.api_calls,
                         turn.input_tokens, turn.output_tokens, turn.version, error)

        session = self.model.start({
            "now_ist": now.isoformat(), "request_id": request_id,
            "conversation": [{"user": prior, "verified_reply": reply} for prior, reply in conversation.history],
            "customer_message": user,
            "demo_zones": {label: pin for _, label, pin in ZONES},
            "customer_evidence": {
                "booking_intent": action,
                "pins": sorted(facts.pins), "dates": sorted(facts.dates), "times_ist": sorted(facts.times),
                "energy_kwh": sorted(facts.energies), "booking_ids": sorted(facts.bookings),
            },
            "pending_offer": [item["starts_at"] for item in offer.result["slots"]] if offer else None,
            "accepted_slot": {**accepted, "energy_kwh": offer.result["energy_kwh"],
                              "vehicle_model": offer.result["vehicle_model"], "booking_id": offer.booking_id}
            if accepted and offer else None,
        })
        deadline = monotonic() + self.turn_timeout
        error = None
        retries = 0
        decision = {}
        live = getattr(self.model, "live", False)
        while (turn.requests < MAX_MODEL_REQUESTS and monotonic() < deadline
               and conversation.api_calls + turn.api_calls < MAX_SESSION_REQUESTS):
            turn.requests += 1
            try:
                generated = session.generate(deadline - monotonic())
            except ModelError as exc:
                error = exc.kind
                if live and exc.kind not in {"daily_budget", "quota_wait", "turn_timeout"}:
                    turn.api_calls += 1
                if not exc.retryable or retries >= 2 or monotonic() + 2 ** retries >= deadline:
                    break
                sleep(2 ** retries)
                retries += 1
                continue
            error = None
            turn.api_calls += int(live)
            turn.version = generated.model_version or turn.version
            if generated.input_tokens is not None:
                turn.input_tokens = (turn.input_tokens or 0) + generated.input_tokens
            if generated.output_tokens is not None:
                turn.output_tokens = (turn.output_tokens or 0) + generated.output_tokens
            if (turn.input_tokens or 0) + (turn.output_tokens or 0) > MAX_TURN_TOKENS:
                error = "token_budget"
                break
            if not generated.calls:
                try:
                    parsed = json.loads(generated.text.removeprefix("\x60\x60\x60json").removesuffix("\x60\x60\x60").strip())
                    decision = parsed if isinstance(parsed, dict) else {}
                except (ValueError, TypeError):
                    error = "invalid_model_result"
                break
            if len(generated.calls) > MAX_TOOLS - len(turn.activity):
                error = "tool_budget"
                break
            responses = []
            for call in generated.calls:
                result = self._execute(call, turn)
                if result.status in WRITE_OUTCOMES:
                    return finish(WRITE_OUTCOMES[result.status], _write_text(result), result.data)
                if result.status == "same_time":
                    return finish(Outcome.BOOKING_FOUND, "This booking already starts at the requested time. " +
                                  _write_text(ToolResult("booking_found", result.data)), result.data)
                responses.append(result.as_dict())
                if result.status == "storage_error":
                    break
            if responses[-1]["status"] == "storage_error":
                break
            session.respond(generated.calls, responses)
        else:
            error = "model_budget" if monotonic() < deadline else "turn_timeout"

        storage_error = any(item.result.status == "storage_error" for item in turn.activity)
        if emergency or storage_error or error:
            if len(turn.activity) < MAX_TOOLS and not turn.latest("escalate_to_human", "storage_error"):
                fallback = self._execute(Call("escalate_to_human", {
                    "reason": "service_error", "priority": "normal", "request_summary": "Agent could not complete the request",
                }), turn)
                if fallback.status == "escalated":
                    notice = _write_text(fallback)
                    if error in QUOTA_ERRORS:
                        notice = "The demo has reached a Gemini usage limit. Try again later. " + notice
                    elif error == "provider_configuration":
                        notice = "The demo server could not access its configured Gemini model. " + notice
                    return finish(Outcome.ESCALATED, notice, fallback.data, error=error or ("storage_error" if storage_error else None))
            return finish(Outcome.ERROR, "The demo could not verify or save this request. Please try again later.",
                          error=error or ("storage_error" if storage_error else "unverified_emergency"))

        lookup = turn.latest("get_booking", "booking_found")
        if lookup and decision.get("outcome") == "BOOKING_FOUND" and action != "reschedule":
            return finish(Outcome.BOOKING_FOUND, _write_text(lookup), lookup.data)
        policy = next((item.result for item in reversed(turn.activity) if item.result.status in
                       {"unsupported_zone", "unsupported_vehicle", "booking_not_found", "booking_not_movable"}), None)
        available = turn.latest("find_available_slots", "exact", "alternatives", "unavailable")
        conflict = next((item for item in reversed(turn.activity) if item.result.status == "slot_conflict"), None)
        if conflict and available and len(turn.activity) < MAX_TOOLS:
            available = self._execute(Call("find_available_slots", next(
                item.arguments for item in reversed(turn.activity) if item.tool == "find_available_slots"
            )), turn)
        lookup_record = lookup.data if lookup else {}
        if (available and available.status in {"exact", "alternatives", "unavailable"}
                and turn.matches_request(available.data, lookup_record)
                and (available.status != "exact" or action is None
                     or decision.get("outcome") == "ALTERNATIVES_OFFERED" or conflict)):
            data = available.data
            choices = data["slots"][:1] if available.status == "exact" else data["slots"]
            data = data | {"slots": choices}
            label = ("Available at the requested time." if available.status == "exact" else
                     "The requested time is unavailable.")
            if not choices:
                return finish(Outcome.ALTERNATIVES_OFFERED, label + " Try a different date or time.", data)
            lines = "\n".join(f"{i}. {_formatted_time(slot['starts_at'])} · {data['energy_kwh']:g} kWh"
                              for i, slot in enumerate(choices, 1))
            prior_action = action or (offer.action if offer else None)
            pending = None
            if available.status != "exact" and prior_action:
                pending = Offer(data, prior_action, lookup_record.get("booking_id"))
                label += " Choose an option to continue."
            return finish(Outcome.ALTERNATIVES_OFFERED, f"{label}\n\n{lines}", data, pending)
        if offer and action is None and not STOP.search(user) and not READ_ONLY.search(user):
            return finish(Outcome.NEEDS_CLARIFICATION, "Which option would you like me to book? Reply with its option number.",
                          pending=offer)
        if policy:
            return finish(Outcome.UNSUPPORTED_REQUEST, policy.error or "This request is outside the demo policy.")
        if decision.get("outcome") == "UNSUPPORTED_REQUEST" or STOP.search(user):
            return finish(Outcome.UNSUPPORTED_REQUEST, "This demo handles charging bookings, lookups and rescheduling.")
        invalid_time = any(item.result.status in {"past_time", "outside_schedule"} for item in turn.activity)
        missing = decision.get("missing", [])
        requested = [QUESTIONS[key] for key in missing[:4] if isinstance(key, str) and key in QUESTIONS] if isinstance(missing, list) else []
        if invalid_time:
            requested = ["a future date and time within the demo schedule"]
        elif facts.times == {"confirm IST"}:
            requested = [QUESTIONS["time"]]
        elif not requested or any(item.result.status == "authorization_required" for item in turn.activity):
            fields = (("pincode", facts.pins), ("vehicle", facts.vehicles), ("date", facts.dates),
                      ("time", facts.times), ("energy", facts.energies))
            if action == "reschedule":
                fields = (("booking_id", facts.bookings), ("date", facts.dates), ("time", facts.times))
            requested = [QUESTIONS[key] for key, values in fields if len(values) != 1][:4] or [QUESTIONS["intent"]]
        return finish(Outcome.NEEDS_CLARIFICATION, "Please tell me " + ", ".join(dict.fromkeys(requested)) + ".")


def rebook_request(user: str) -> bool:
    # “Book … if available” is actionable only if the exact slot is available.
    return "if available" in user.casefold() and BOOK.search(user) and not READ_ONLY.search(
        user.casefold().replace("if available", "")
    )
