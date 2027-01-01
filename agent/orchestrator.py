from dataclasses import dataclass, field, replace
from datetime import date, datetime
import re
from time import monotonic, sleep
from typing import Callable, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent.guardrails import POLICY_OVERRIDE, has_private_data, reported_incident, scrub
from agent.provider import Call, Model, ModelError
from agent.router import RoutingEvent
from agent.schemas import Availability, IncidentGrant, Outcome, ReservationGrant, TicketResolutionGrant, ToolContext, ToolResult
from agent.state import (
    ACCEPT, BOOK, CANCEL_BOOKING, OPTION_REPLY, READ_ONLY, REPEAT_BOOK, RESCHEDULE, STOP, Conversation, Facts, Offer,
)
from agent.ticket_intent import TicketRequest, ticket_request
from agent.tools import TOOLS, BookingTools
from database.db import INDIA, now_india
from database.seed import VEHICLES, ZONES

MAX_TOOLS = 8
MAX_MODEL_REQUESTS = 8
MAX_SESSION_TURNS = 24
MAX_SESSION_REQUESTS = 100
MAX_TURN_TOKENS = 28_000
MAX_MESSAGE = 800
BOOKING_WRITE_OUTCOMES = {"booked": Outcome.BOOKED, "rescheduled": Outcome.RESCHEDULED}
INCIDENT_PRIORITY = ("emergency", "technical_fault", "payment_dispute")
TICKET_TOOL_RESULTS = {"escalated", "escalation_exists", "ticket_ambiguous"}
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
    "booking_id", "new_slot_id", "ticket_id", "reason", "priority",
}
QUOTA_ERRORS = {"provider_quota", "provider_daily_quota", "daily_budget", "quota_wait", "session_limit"}
FORMAT_ERRORS = {"invalid_model_result", "empty_response"}
UNAVAILABLE_MODEL_ERRORS = {"models_unavailable", "daily_budget", "quota_wait", "provider_daily_quota"}
POLICY_DENIALS = {"unsupported_zone", "unsupported_vehicle", "booking_not_found", "booking_not_movable"}
CANCELLATION_REPLY = "Cancellation is outside this demo's booking operations. Your booking has not changed."


class FinalDecision(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    outcome: Literal["NEEDS_CLARIFICATION", "ALTERNATIVES_OFFERED", "UNSUPPORTED_REQUEST", "BOOKING_FOUND"]
    missing: list[Literal["intent", "pincode", "vehicle", "date", "time", "energy", "booking_id", "alternative"]] = Field(default_factory=list)


def parse_decision(text: str) -> FinalDecision:
    text = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.IGNORECASE | re.DOTALL)
    return FinalDecision.model_validate_json(fenced[1] if fenced else text)


@dataclass(frozen=True)
class Activity:
    tool: str
    arguments: dict
    result: ToolResult
    milliseconds: float
    authorization: str | None = None
    proposed_schedule: dict[str, str] | None = None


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
    active_model: str | None = None
    routing_events: tuple[RoutingEvent, ...] = ()


@dataclass
class Turn:
    context: ToolContext
    facts: Facts
    action: str | None
    prior_offer: Offer | None
    accepted: dict | None
    emergency: bool
    customer_messages: tuple[str, ...]
    cancellation: bool = False
    ticket_id: str | None = None
    replay_booking_id: str | None = None
    activity: list[Activity] = field(default_factory=list)
    requests: int = 0
    api_calls: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    version: str | None = None

    @property
    def incident_reasons(self) -> frozenset[str]:
        incident = self.context.incident
        return incident.reasons - {"exceptional_request"} if incident else frozenset()

    def latest(self, tool: str, *statuses: str) -> ToolResult | None:
        return next((item.result for item in reversed(self.activity)
                     if item.tool == tool and item.result.status in statuses), None)

    def policy_denial(self) -> ToolResult | None:
        return next((entry.result for entry in reversed(self.activity) if entry.result.status in POLICY_DENIALS), None)

    def search_schedule(self) -> dict[str, str] | ToolResult:
        if self.accepted:
            start = datetime.fromisoformat(self.accepted["starts_at"])
            return {"date": start.date().isoformat(), "preferred_time": start.strftime("%H:%M")}
        if len(self.facts.dates) != 1:
            return ToolResult("missing_date", error="Ask for one exact charging date.")
        requested_date = next(iter(self.facts.dates))
        try:
            date.fromisoformat(requested_date)
        except ValueError:
            return ToolResult("missing_date", error="Ask for a valid charging date.")
        requested_time = next(iter(self.facts.times)) if len(self.facts.times) == 1 else ""
        if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", requested_time):
            return ToolResult("missing_time", error="Ask for one exact charging time in IST.")
        return {"date": requested_date, "preferred_time": requested_time}

    def grant(self) -> tuple[ReservationGrant | None, str | None]:
        if not self.action or self.emergency or self.cancellation:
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
            replay_booking_id=self.replay_booking_id,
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


def _ticket_text(record: dict) -> str:
    statuses = {
        "open": "open",
        "pending_review": "pending simulated operator review",
        "resolved": "resolved by a simulated operator",
    }
    return f"Simulated ticket {record['ticket_id']} is {statuses[record['status']]}."


def _ticket_choices(records: list[dict]) -> str:
    choices = ", ".join(f"{item['ticket_id']} ({item['reason'].replace('_', ' ')})" for item in records)
    return f"Which ticket do you mean? Provide one ticket ID: {choices}."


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

    def _check_search_evidence(self, arguments: dict, turn: Turn) -> ToolResult | None:
        name = arguments.get("vehicle_model")
        pin = arguments.get("pincode")
        if not isinstance(name, str) or not isinstance(pin, str):
            return None  # The tool schema reports malformed types.
        owned = turn.latest("get_booking", "booking_found")
        if turn.accepted and turn.prior_offer:
            source = turn.prior_offer.result
            offered_vehicle = Facts(vehicles=frozenset({source["vehicle_id"]}))
            if pin == source["pincode"] and offered_vehicle.mentions_vehicle(name, ()):
                return None
        if turn.action == "reschedule" and owned:
            if pin == owned.data["pincode"] and Facts.from_booking(owned.data).mentions_vehicle(name, ()):
                return None
        if turn.facts.pins != {pin.strip()}:
            return ToolResult("missing_pincode", error="Ask the customer for the demo PIN or parking zone.")
        if turn.replay_booking_id is None and not turn.facts.mentions_vehicle(name, turn.customer_messages):
            return ToolResult("missing_vehicle", error="Ask the customer for the EV model.")
        return None

    def _execute(self, call: Call, turn: Turn, *, recovery: bool = False) -> ToolResult:
        started = monotonic()
        grant, authorization = turn.grant() if call.name in {"create_booking", "reschedule_booking"} else (None, None)
        context = replace(turn.context, grant=grant,
                          writes_allowed=not (turn.emergency or turn.incident_reasons or turn.cancellation
                                              or turn.ticket_id is not None))
        if recovery and not turn.emergency:
            context = replace(context, incident=IncidentGrant(frozenset({"service_error"})))
        arguments = call.arguments
        proposed_schedule = None
        if call.name == "get_booking" and turn.facts.bookings != {str(arguments.get("booking_id", ""))}:
            result = ToolResult("authorization_required", error="Ask the customer for the demo booking ID.")
        elif call.name in {"get_escalation_ticket", "resolve_escalation_ticket"} and (
                turn.ticket_id is None or turn.ticket_id != arguments.get("ticket_id")):
            result = ToolResult("authorization_required", error="Ask the customer to identify the demo ticket.")
        elif turn.emergency and call.name == "escalate_to_human":
            arguments = {"reason": "emergency", "priority": "urgent", "request_summary": "Potential emergency"}
            result = self.tools.execute(call.name, arguments, context)
        elif call.name == "find_available_slots":
            try:
                proposed = Availability.model_validate(arguments)
            except ValidationError:
                result = self.tools.execute(call.name, arguments, context)
            else:
                evidence_error = self._check_search_evidence(arguments, turn)
                schedule = evidence_error or turn.search_schedule()
                if isinstance(schedule, ToolResult):
                    result = schedule
                else:
                    original = {"date": proposed.date, "preferred_time": proposed.preferred_time}
                    if schedule != original:
                        proposed_schedule = original
                        arguments = arguments | schedule
                    result = self.tools.execute(call.name, arguments, context)
        elif call.name == "check_serviceability":
            result = self._check_search_evidence(arguments, turn) or self.tools.execute(call.name, arguments, context)
        elif call.name == "escalate_to_human" and not recovery:
            reason = arguments.get("reason")
            if reason == "service_error":
                result = ToolResult("authorization_required", error="Service-error escalation requires a verified system failure.")
            elif ((turn.cancellation or turn.policy_denial()) and isinstance(reason, str)
                  and reason not in turn.incident_reasons):
                result = ToolResult("escalation_not_applicable", error="Explain the demo policy to the customer.")
            else:
                result = self.tools.execute(call.name, arguments, context)
        else:
            result = self.tools.execute(call.name, arguments, context)
        public = {key: scrub(value)[:80] if isinstance(value, str) else value for key, value in arguments.items()
                  if key in TOOL_PUBLIC_FIELDS and type(value) in {str, float, int, bool}}
        safe_name = call.name if call.name in TOOLS else "unknown_tool"
        turn.activity.append(Activity(
            safe_name, public, result, (monotonic() - started) * 1000, authorization, proposed_schedule,
        ))
        return result

    def _follow_ticket(self, request: TicketRequest, turn: Turn, conversation: Conversation) -> tuple[Outcome, str, dict]:
        if request.action == "request_all_reviews":
            conversation.pending_ticket_action = None
            if turn.emergency:
                return Outcome.NEEDS_CLARIFICATION, (
                    "The reported immediate concern needs attention. Contact local emergency services directly if there is danger."
                ), {}
            started = monotonic()
            result = self.tools.request_session_ticket_reviews(turn.context)
            turn.activity.append(Activity("request_session_ticket_reviews", {}, result, (monotonic() - started) * 1000))
            if result.status == "no_tickets_for_review":
                return Outcome.UNSUPPORTED_REQUEST, "There are no demo tickets awaiting review in this session.", {}
            if result.status != "ticket_review_requested":
                return Outcome.ERROR, "The demo could not save the ticket review requests. Please try again.", {}
            count = len(result.data["tickets"])
            label = "1 ticket is" if count == 1 else f"{count} tickets are"
            text = f"{label} pending review. Open Simulated operator review to review and close each ticket."
            return Outcome.TICKET_REVIEW_REQUESTED, text, result.data
        if request.invalid_reference:
            conversation.pending_ticket_action = request.action
            return Outcome.NEEDS_CLARIFICATION, "Please enter the complete demo ticket ID.", {}
        if len(request.ticket_ids) > 1:
            conversation.pending_ticket_action = request.action
            return Outcome.NEEDS_CLARIFICATION, "Please choose one ticket ID for this request.", {}
        if request.ticket_ids:
            ticket_id = request.ticket_ids[0]
        else:
            tickets = [item for item in self.tools.tickets_for_session(conversation.session_id)
                       if request.reason is None or item["reason"] == request.reason]
            candidates = [item for item in tickets if item["status"] != "resolved"] or tickets
            if len(candidates) != 1:
                conversation.pending_ticket_action = request.action
                text = _ticket_choices(candidates) if candidates else "I could not identify a matching demo ticket. What is its ticket ID?"
                return Outcome.NEEDS_CLARIFICATION, text, {}
            ticket_id = candidates[0]["ticket_id"]

        conversation.pending_ticket_action = None
        turn.ticket_id = ticket_id
        if request.action == "request_review" and not turn.emergency:
            turn.context = replace(turn.context, ticket_resolution=TicketResolutionGrant(ticket_id, "request_review"))
            result = self._execute(Call("resolve_escalation_ticket", {"ticket_id": ticket_id}), turn)
        else:
            result = self._execute(Call("get_escalation_ticket", {"ticket_id": ticket_id}), turn)
        if result.status == "ticket_not_found":
            return Outcome.UNSUPPORTED_REQUEST, result.error, {}
        if result.status not in {"ticket_found", "ticket_review_requested", "ticket_resolved"}:
            return Outcome.ERROR, "The demo could not verify the ticket or save its review request.", {}

        text = _ticket_text(result.data)
        if turn.emergency:
            text += " The reported immediate concern needs attention. Contact local emergency services directly if there is danger."
        elif result.status == "ticket_review_requested":
            text += " Open Simulated operator review to review and close it."
        elif request.action == "reported_resolution" and result.data["status"] == "open":
            text += " You can request a simulated operator review if you want it closed."
        outcome = Outcome.TICKET_REVIEW_REQUESTED if result.status == "ticket_review_requested" else Outcome.TICKET_FOUND
        return outcome, text, result.data

    def run(self, conversation: Conversation, message: str) -> Reply:
        request_id = uuid4().hex
        user = scrub(message)
        if len(message) > MAX_MESSAGE or not user:
            return Reply(request_id, Outcome.NEEDS_CLARIFICATION, "Enter a demo request of up to 800 characters.", ())
        if has_private_data(message):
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
        cancellation = bool(CANCEL_BOOKING.search(user))
        incident = reported_incident(user)
        incident_reason = next((reason for reason in INCIDENT_PRIORITY if incident and reason in incident.reasons), None)
        emergency = incident_reason == "emergency"
        ticket = ticket_request(user, conversation.recent_ticket_id is not None, conversation.pending_ticket_action)
        numbered_choice = OPTION_REPLY.fullmatch(user) if conversation.offer or "option" in user.casefold() else None
        if ticket or incident_reason:
            # Handle incident and ticket turns without carrying booking authorization into them.
            facts, action, offer, accepted = latest, None, None, None
            customer_messages = (user,)
        elif numbered_choice:
            facts, offer = conversation.facts, conversation.offer
            action = offer.action if offer else conversation.action
            choices = offer.result["slots"] if offer else ()
            number = int(numbered_choice[1])
            accepted = choices[number - 1] if 1 <= number <= len(choices) else None
            customer_messages = conversation.pending_messages
        else:
            action = conversation.action
            if cancellation or STOP.search(user) or (READ_ONLY.search(user) and not rebook_request(user)):
                action = None
            elif RESCHEDULE.search(user) and (latest.bookings or conversation.facts.bookings or not BOOK.search(user)):
                action = "reschedule"
            elif BOOK.search(user):
                action = "book"
            new_request = action != conversation.action and (BOOK.search(user) or RESCHEDULE.search(user) or READ_ONLY.search(user))
            facts = latest if new_request else conversation.facts.refine(latest)
            offer = conversation.offer if not (new_request or cancellation or STOP.search(user)) else None
            accepted = offer.selected(user, latest) if offer else None
            if accepted:
                action = offer.action or ("book" if BOOK.search(user) else None)
            elif offer and not (latest.dates and len(latest.times) == 1 and BOOK.search(user)):
                # A pending alternative cannot be implicitly accepted by another model tool proposal.
                action = None
            customer_messages = (user,) if new_request else (*conversation.pending_messages, user)
        turn = Turn(ToolContext(conversation.session_id, request_id, now, incident=incident if ticket is None else None),
                    facts, action, offer, accepted, emergency, customer_messages, cancellation=cancellation)
        session = None

        def finish(outcome: Outcome, text: str, data: dict | None = None, pending: Offer | None = None,
                   error: str | None = None, preserve_pending: bool = False) -> Reply:
            conversation.api_calls += turn.api_calls
            pending_action = pending.action if pending and pending.action else action
            if ticket or incident_reason:
                conversation.finish(user, text, outcome, conversation.facts, conversation.action, conversation.offer,
                                    conversation.pending_messages, preserve_pending=True)
            else:
                conversation.finish(user, text, outcome, facts, pending_action, pending, customer_messages,
                                    preserve_pending=preserve_pending)
            if data and outcome in {Outcome.BOOKED, Outcome.RESCHEDULED}:
                conversation.recent_booking = dict(data)
            elif data and "ticket_id" in data and outcome in {Outcome.ESCALATED, Outcome.TICKET_FOUND, Outcome.TICKET_REVIEW_REQUESTED}:
                conversation.recent_ticket_id = data["ticket_id"]
            return Reply(request_id, outcome, text, tuple(turn.activity), data or {}, turn.requests, turn.api_calls,
                         turn.input_tokens, turn.output_tokens, turn.version, error,
                         active_model=getattr(session, "active_model", None),
                         routing_events=tuple(getattr(session, "events", ())))

        if ticket is None and incident:
            started = monotonic()
            replay = self.tools.find_escalation_replay(turn.context)
            if replay.status == "ticket_found":
                ticket = TicketRequest("lookup", (replay.data["ticket_id"],))
            elif replay.status in {"ticket_ambiguous", "storage_error"}:
                ticket = TicketRequest("lookup", ())
                turn.activity.append(Activity("find_escalation_replay", {}, replay, (monotonic() - started) * 1000))
                if replay.status == "storage_error":
                    return finish(Outcome.ERROR, "I could not verify whether this incident already has a ticket. Please try again.")
                conversation.pending_ticket_action = ticket.action
                return finish(Outcome.NEEDS_CLARIFICATION, _ticket_choices(replay.data["tickets"]))

        if ticket:
            outcome, text, data = self._follow_ticket(ticket, turn, conversation)
            return finish(outcome, text, data)

        if cancellation and not (emergency or turn.incident_reasons):
            return finish(Outcome.UNSUPPORTED_REQUEST, CANCELLATION_REPLY)

        def finish_escalation(result: ToolResult, error: str | None = None) -> Reply:
            if result.status == "ticket_ambiguous":
                conversation.pending_ticket_action = "lookup"
                return finish(Outcome.NEEDS_CLARIFICATION, _ticket_choices(result.data["tickets"]), error=error)
            if result.status == "escalation_exists":
                text = _ticket_text(result.data)
                if emergency:
                    text += " If there is immediate danger, contact local emergency services directly."
                return finish(Outcome.TICKET_FOUND, text, result.data, error=error)
            notice = _write_text(result)
            if result.data["reason"] == "service_error":
                if error in QUOTA_ERRORS:
                    notice = "The demo has reached a Gemini usage limit. Try again later. " + notice
                elif error == "provider_configuration":
                    notice = "The demo server could not access its configured Gemini model. " + notice
            return finish(Outcome.ESCALATED, notice, result.data, error=error)

        def operational_failure(error: str | None) -> Reply:
            if len(turn.activity) < MAX_TOOLS and not turn.latest("escalate_to_human", "storage_error"):
                fallback = self._execute(Call("escalate_to_human", {
                    "reason": incident_reason or "service_error", "priority": "normal",
                    "request_summary": "Reported demo incident" if incident_reason else "Agent could not complete the request",
                }), turn, recovery=incident_reason is None)
                if fallback.status in TICKET_TOOL_RESULTS:
                    return finish_escalation(fallback, error)
                if fallback.status == "storage_error":
                    error = error or "storage_error"
            return finish(Outcome.ERROR, "The demo could not verify or save this request. Please try again later.",
                          error=error or "unverified_incident")

        if numbered_choice and not incident_reason:
            if not offer:
                guidance = "Ask me to check charging availability to get new options."
                if action == "book" and not facts.pins:
                    guidance = "Please tell me the demo PIN or parking zone first."
                return finish(Outcome.NEEDS_CLARIFICATION, "There is no slot offer to select yet. " + guidance)
            if not accepted:
                return finish(Outcome.NEEDS_CLARIFICATION, "Reply with one of the displayed option numbers.", pending=offer)
            if action == "reschedule":
                result = self._execute(Call("reschedule_booking", {
                    "booking_id": offer.booking_id, "new_slot_id": accepted["slot_id"],
                }), turn)
            else:
                source = offer.result
                result = self._execute(Call("create_booking", {
                    "slot_id": accepted["slot_id"], "location": source["pincode"],
                    "vehicle_model": source["vehicle_model"], "energy_kwh": source["energy_kwh"],
                }), turn)
            if result.status in BOOKING_WRITE_OUTCOMES:
                return finish(BOOKING_WRITE_OUTCOMES[result.status], _write_text(result), result.data)
            if result.status == "same_time":
                return finish(Outcome.BOOKING_FOUND, "This booking already starts at the requested time. " +
                              _write_text(ToolResult("booking_found", result.data)), result.data)
            if result.status in {"slot_conflict", "past_time", "invalid_slot"}:
                return finish(Outcome.NEEDS_CLARIFICATION, "That option is no longer available. Ask me for new charging times.")
            if result.status == "storage_error":
                return operational_failure("storage_error")
            return finish(Outcome.UNSUPPORTED_REQUEST, result.error or "The selected slot could not be verified.")

        if REPEAT_BOOK.search(user) and not (incident_reason or cancellation or STOP.search(user) or READ_ONLY.search(user)) and not offer:
            receipt = conversation.recent_booking
            recorded_facts = Facts.from_booking(receipt) if receipt else Facts()
            if not receipt or recorded_facts.refine(latest) != recorded_facts:
                return finish(Outcome.NEEDS_CLARIFICATION,
                              "Please specify the original booking, or provide the details for a new booking.")
            turn.facts = recorded_facts
            turn.action = "book"
            turn.replay_booking_id = receipt["booking_id"]
            start = datetime.fromisoformat(receipt["starts_at"])
            search = self._execute(Call("find_available_slots", {
                "pincode": receipt["pincode"], "vehicle_model": receipt["vehicle_model"],
                "date": start.date().isoformat(), "preferred_time": start.strftime("%H:%M"),
                "energy_kwh": receipt["energy_kwh"],
            }), turn)
            if search.status == "storage_error":
                return operational_failure("storage_error")
            existing = search.data.get("existing_booking")
            if not existing or existing["booking_id"] != receipt["booking_id"]:
                return finish(Outcome.UNSUPPORTED_REQUEST, "The original booking is no longer available for this request.")
            replay = self._execute(Call("create_booking", {
                "slot_id": existing["slot_id"], "location": existing["pincode"],
                "vehicle_model": existing["vehicle_model"], "energy_kwh": existing["energy_kwh"],
            }), turn)
            if replay.status == "booked":
                return finish(Outcome.BOOKED, _write_text(replay), replay.data)
            if replay.status == "storage_error":
                return operational_failure("storage_error")
            return finish(Outcome.UNSUPPORTED_REQUEST, replay.error or "The original booking could not be verified.")

        if offer and action is None and ACCEPT.search(user) and not emergency:
            return finish(Outcome.NEEDS_CLARIFICATION,
                          "Which option would you like me to book? Reply with its option number.", pending=offer)

        session = self.model.start({
            "now_ist": now.isoformat(), "request_id": request_id,
            "conversation": [{"user": prior, "verified_reply": reply} for prior, reply in conversation.history],
            "customer_message": user,
            "demo_zones": {label: pin for _, label, pin in ZONES},
            "customer_evidence": {
                "booking_intent": action,
                "vehicle_models": [name for key, name, _ in VEHICLES if key in facts.vehicles],
                "pins": sorted(facts.pins), "dates": sorted(facts.dates), "times_ist": sorted(facts.times),
                "energy_kwh": sorted(facts.energies), "booking_ids": sorted(facts.bookings),
                "reported_incidents": sorted(incident.reasons) if incident else [],
                "recent_ticket_id": conversation.recent_ticket_id,
            },
            "pending_offer": [item["starts_at"] for item in offer.result["slots"]] if offer else None,
            "accepted_slot": {**accepted, "energy_kwh": offer.result["energy_kwh"],
                              "vehicle_model": offer.result["vehicle_model"], "booking_id": offer.booking_id}
            if accepted and offer else None,
        })
        deadline = monotonic() + self.turn_timeout
        error = None
        retries = 0
        decision = None
        live = getattr(self.model, "live", False)
        model_tool_budget = MAX_TOOLS - (1 if incident_reason else 0)
        while (turn.requests < MAX_MODEL_REQUESTS and monotonic() < deadline
               and conversation.api_calls + turn.api_calls < MAX_SESSION_REQUESTS):
            turn.requests += 1
            try:
                generated = session.generate(deadline - monotonic())
            except ModelError as exc:
                error = exc.kind
                if live and exc.attempted:
                    turn.api_calls += 1
                if exc.fallback_pending:
                    if (turn.requests >= MAX_MODEL_REQUESTS or monotonic() >= deadline
                            or conversation.api_calls + turn.api_calls >= MAX_SESSION_REQUESTS):
                        error = "models_unavailable"
                        break
                    continue
                delay = max(2 ** retries, exc.retry_after or 0)
                if not exc.retryable or retries >= 2 or monotonic() + delay >= deadline:
                    break
                sleep(delay)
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
                    decision = parse_decision(generated.text)
                except ValidationError:
                    error = "invalid_model_result"
                break
            if len(generated.calls) > model_tool_budget - len(turn.activity):
                error = "tool_budget"
                break
            responses = []
            for call in generated.calls:
                result = self._execute(call, turn)
                if result.status in TICKET_TOOL_RESULTS:
                    return finish_escalation(result)
                if result.status in BOOKING_WRITE_OUTCOMES:
                    return finish(BOOKING_WRITE_OUTCOMES[result.status], _write_text(result), result.data)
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

        policy = turn.policy_denial()
        if policy and not (emergency or turn.incident_reasons):
            return finish(Outcome.UNSUPPORTED_REQUEST, policy.error or "This request is outside the demo policy.", error=error)
        storage_error = any(item.result.status == "storage_error" for item in turn.activity)
        if incident_reason or storage_error or (error and error not in FORMAT_ERRORS | UNAVAILABLE_MODEL_ERRORS):
            return operational_failure(error or ("storage_error" if storage_error else None))

        final_outcome = decision.outcome if decision else None
        lookup = turn.latest("get_booking", "booking_found")
        if lookup and action is None:
            return finish(Outcome.BOOKING_FOUND, _write_text(lookup), lookup.data, error=error)
        if cancellation:
            return finish(Outcome.UNSUPPORTED_REQUEST, CANCELLATION_REPLY)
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
                     or final_outcome == "ALTERNATIVES_OFFERED" or conflict)):
            data = available.data
            choices = data["slots"][:1] if available.status == "exact" else data["slots"]
            data = data | {"slots": choices}
            label = ("Available at the requested time." if available.status == "exact" else
                     "The requested time is unavailable.")
            if not choices:
                return finish(Outcome.ALTERNATIVES_OFFERED, label + " Try a different date or time.", data, error=error)
            prior_action = action or (offer.action if offer else None)
            pending = None
            if available.status != "exact" and prior_action:
                pending = Offer(data, prior_action, lookup_record.get("booking_id"))
                label += " Reply with the option number you want, such as Option 1."
            lines = [f"{_formatted_time(slot['starts_at'])} · {data['energy_kwh']:g} kWh" for slot in choices]
            if pending:
                lines = [f"Option {i} · {line}" for i, line in enumerate(lines, 1)]
            return finish(Outcome.ALTERNATIVES_OFFERED, "\n\n".join([label, *lines]), data, pending, error=error)
        if offer and action is None and not STOP.search(user) and not READ_ONLY.search(user):
            return finish(Outcome.NEEDS_CLARIFICATION, "Which option would you like me to book? Reply with its option number.",
                          pending=offer)
        if policy:
            return finish(Outcome.UNSUPPORTED_REQUEST, policy.error or "This request is outside the demo policy.", error=error)
        if error in UNAVAILABLE_MODEL_ERRORS:
            return finish(Outcome.ERROR, "The demo could not reach an eligible model. Please try again later.",
                          pending=offer, error=error, preserve_pending=True)
        evidence_statuses = {item.result.status for item in turn.activity}
        gaps = [QUESTIONS[key] for key in ("pincode", "vehicle", "date", "time") if f"missing_{key}" in evidence_statuses]
        if gaps:
            return finish(Outcome.NEEDS_CLARIFICATION, "Please tell me " + " and ".join(gaps) + ".", error=error)
        if action == "book" and not facts.vehicles and final_outcome == "UNSUPPORTED_REQUEST":
            return finish(Outcome.NEEDS_CLARIFICATION, "Please tell me the EV model.")
        if "incident_not_applicable" in evidence_statuses:
            return finish(Outcome.NEEDS_CLARIFICATION,
                          "Are you reporting a new incident or asking about an existing ticket? Include the ticket ID if available.")
        if final_outcome == "UNSUPPORTED_REQUEST" or STOP.search(user):
            return finish(Outcome.UNSUPPORTED_REQUEST, "This demo handles charging bookings, lookups and rescheduling.")
        if offer and accepted:
            return finish(Outcome.NEEDS_CLARIFICATION,
                          "I could not verify that booking change. Please send the option number again.",
                          pending=offer, error=error)
        invalid_time = any(item.result.status in {"past_time", "outside_schedule"} for item in turn.activity)
        requested = [QUESTIONS[key] for key in decision.missing[:4]] if decision else []
        if invalid_time:
            requested = ["a future date and time within the demo schedule"]
        elif facts.times in ({"confirm IST"}, {"confirm exact time"}):
            requested = [QUESTIONS["time"]]
        elif not requested or any(item.result.status == "authorization_required" for item in turn.activity):
            fields = (("pincode", facts.pins), ("vehicle", facts.vehicles), ("date", facts.dates),
                      ("time", facts.times), ("energy", facts.energies))
            if action == "reschedule":
                fields = (("booking_id", facts.bookings), ("date", facts.dates), ("time", facts.times))
            requested = [QUESTIONS[key] for key, values in fields if len(values) != 1][:4]
        if not requested and error in FORMAT_ERRORS:
            return finish(Outcome.ERROR, "I could not verify an action for this request. Please try again.", error=error)
        return finish(Outcome.NEEDS_CLARIFICATION,
                      "Please tell me " + ", ".join(dict.fromkeys(requested or [QUESTIONS["intent"]])) + ".", error=error)


def rebook_request(user: str) -> bool:
    # “Book … if available” is actionable only if the exact slot is available.
    return "if available" in user.casefold() and BOOK.search(user) and not READ_ONLY.search(
        user.casefold().replace("if available", "")
    )
