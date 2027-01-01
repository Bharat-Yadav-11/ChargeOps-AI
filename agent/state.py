from collections.abc import Collection
from dataclasses import dataclass, field, fields
from datetime import date, datetime, time, timedelta
import re

from agent.schemas import Outcome
from agent.ticket_intent import TicketAction
from database.seed import VEHICLES, ZONES
from database.vehicle_names import vehicle_name_key, vehicle_name_keys

RESCHEDULE = re.compile(r"\b(?:reschedule|move|shift|rebook|push back|bring forward|change)\b", re.I)
BOOK = re.compile(r"\b(?:book|schedule|reserve|arrange|set up|lock in)\b|\b(?:i(?:'d| would) like|i need|i want)\b.{0,35}\b(?:charging|charge|appointment|session)\b", re.I)
READ_ONLY = re.compile(r"\b(?:availability|available|free slots?|check slots?|hypothetic\w*|see if|what (?:if|would happen)|how (?:do|to|can) (?:i )?(?:book|reserve|schedule)|do not|don't|can't|cannot|won't|shouldn't|no need|without booking|just (?:check|tell|see|look|show)|only (?:check|tell|see|look|show)|if available|wondering if)\b", re.I)
REPEAT_BOOK = re.compile(r"\b(?:repeat|retry|resubmit)\b.{0,65}\b(?:booking|reservation|request)\b", re.I)
CANCEL_BOOKING = re.compile(
    r"\b(?:cancel|call off|void)\s+"
    r"(?:(?:my|the|this|that|our|existing|upcoming|scheduled|demo|charging|ev)\s+)*"
    r"(?:booking|reservation|appointment|session|slot|it|CO-[\w-]+)\b"
    r"|\b(?:booking|reservation|appointment)\s+cancellation\b"
    r"|^\s*(?:please\s+)?cancel[.!]?\s*$",
    re.IGNORECASE,
)
STOP = re.compile(r"\b(?:cancel|never mind|nevermind|forget it|hold off|stop|instead of booking)\b", re.I)
ACCEPT = re.compile(r"\b(?:yes|accept|confirm|book|take(?!\s+(?:a\s+)?look\b)|choose|pick|go ahead|works|fine|please use|let's do|i'll do)\b", re.I)
OPTION = re.compile(r"\b(?:option\s*#?\s*(\d+)|(first|second|third)(?:\s+(?:option|slot|one))?)\b", re.I)
OPTION_REPLY = re.compile(
    r"\s*(?:please\s+|yes,?\s+)?"
    r"(?:(?:(?:i(?:'ll| will)?\s+)?(?:select|choose|pick|book|take|accept|confirm|use)\s+(?:the\s+)?)?option\s*#?\s*)?"
    r"([0-9])(?:,?\s+please)?[.!]?\s*",
    re.I,
)
PIN = re.compile(r"\b[1-9][0-9]{5}\b")
ENERGY = re.compile(r"(?<![\w.+-])(\d+(?:\.\d+)?)\s*(?:kwh|kilowatt[ -]?hours?)\b", re.I)
BOOKING_ID = re.compile(r"\bCO-(?:DEMO-[0-9]{3}|SEED-[0-9]{3}|[A-F0-9]{12})\b", re.I)
OTHER_TIME_ZONE = re.compile(r"\b(?:UTC|GMT|EST|EDT|CST|CDT|MST|MDT|PST|PDT|CET|CEST|JST|BST)\b|\bUTC[+-]", re.I)
CLOCK_TIME = re.compile(
    r"(?<![\w:])(?:(\d{1,2})(?::([0-5]\d))?\s*(a\.?m\.?|p\.?m\.?)|([01]?\d|2[0-3]):([0-5]\d))(?![\w:])",
    re.I,
)
TIME_LABEL = r"(?:noon|midnight|(?:[01]?\d|2[0-3])(?::[0-5]\d)?(?:\s*[ap]\.?m\.?)?)"
TIME_RANGE = re.compile(
    rf"(?<![\w:])(?:between\s+{TIME_LABEL}\s+and\s+{TIME_LABEL}"
    rf"|{TIME_LABEL}\s*(?:\b(?:or|to)\b|[-\u2013\u2014])\s*{TIME_LABEL})"
    r"(?![\w:]|\s*(?:kwh|kilowatt))",
    re.IGNORECASE,
)
RELATIVE_TIME = re.compile(
    rf"\b(?:about|around|roughly|approximately|before|after|by|no (?:earlier|later) than)\s+{TIME_LABEL}"
    r"(?![\w:]|\s*(?:kwh|kilowatt))",
    re.IGNORECASE,
)
ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
BARE_TIME = re.compile(r"\b(?:at|to|for|around)\s+(\d{1,2})(?![\d:]|\s+(?:kwh|a\.?m\.?|p\.?m\.?))\b", re.I)
RELATIVE_DAY = re.compile(r"\b(day after tomorrow|tomorrow|today|yesterday)\b")
WEEKDAY = re.compile(r"\b(?:(this|next)\s+)?(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b")
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

# These aliases prove that a write matches customer-supplied synthetic details.
ZONE_ALIASES = {label.casefold(): pin for _, label, pin in ZONES}
ZONE_ALIASES.update({label.casefold().removesuffix(" parking zone"): pin for _, label, pin in ZONES})
ZONE_ALIASES.update({label.casefold().removeprefix("demo ").removesuffix(" parking zone"): pin for _, label, pin in ZONES[:1]})
VEHICLE_ALIASES: dict[str, set[str]] = {}
for vehicle_id, label, aliases in VEHICLES:
    for alias in vehicle_name_keys(label, aliases):
        VEHICLE_ALIASES.setdefault(alias, set()).add(vehicle_id)


def _mentioned(text: str, aliases: Collection[str]) -> set[str]:
    matches = set()
    for alias in sorted(aliases, key=lambda name: (-len(name), name)):
        text, found = re.subn(rf"(?<!\w){re.escape(alias)}(?!\w)", " ", text)
        if found:
            matches.add(alias)
    return matches


def _dates(message: str, today: date) -> frozenset[str]:
    days = set(ISO_DATE.findall(message))
    offsets = {"yesterday": -1, "today": 0, "tomorrow": 1, "day after tomorrow": 2}
    days.update((today + timedelta(days=offsets[word])).isoformat() for word in RELATIVE_DAY.findall(message))
    for modifier, weekday in WEEKDAY.findall(message):
        distance = (WEEKDAYS.index(weekday) - today.weekday()) % 7
        if modifier == "next" and distance == 0:
            distance = 7
        days.add((today + timedelta(days=distance)).isoformat())
    return frozenset(days)


def _times(message: str) -> frozenset[str]:
    if OTHER_TIME_ZONE.search(message):
        return frozenset({"confirm IST"})
    clock_text = ISO_DATE.sub(" ", message)
    if TIME_RANGE.search(clock_text) or RELATIVE_TIME.search(clock_text):
        return frozenset({"confirm exact time"})
    times = set()
    for hour, minute, suffix, military_hour, military_minute in CLOCK_TIME.findall(message):
        if suffix and 1 <= int(hour) <= 12:
            h = int(hour) % 12 + (12 if suffix.startswith("p") else 0)
            times.add(time(h, int(minute or 0)).strftime("%H:%M"))
        if military_hour:
            times.add(time(int(military_hour), int(military_minute)).strftime("%H:%M"))
    if re.search(r"\bnoon\b", message):
        times.add("12:00")
    if re.search(r"\bmidnight\b", message):
        # Get an explicit clock time when the calendar boundary is unclear.
        times.add("confirm exact time")
    for hour in BARE_TIME.findall(CLOCK_TIME.sub(" ", message)):
        if 1 <= int(hour) <= 12:
            # An unqualified 6 could be AM or PM. Retain the ambiguity for the write gate.
            times.update({f"{int(hour) % 12:02}:00", f"{int(hour) % 12 + 12:02}:00"})
    return frozenset(times)


@dataclass(frozen=True)
class Facts:
    pins: frozenset[str] = frozenset()
    vehicles: frozenset[str] = frozenset()
    dates: frozenset[str] = frozenset()
    times: frozenset[str] = frozenset()
    energies: frozenset[float] = frozenset()
    bookings: frozenset[str] = frozenset()

    @classmethod
    def extract(cls, message: str, now: datetime):
        text = message.casefold()
        zones = _mentioned(text, ZONE_ALIASES)
        vehicles = _mentioned(vehicle_name_key(text), VEHICLE_ALIASES)
        return cls(
            frozenset(PIN.findall(text)) | frozenset(ZONE_ALIASES[alias] for alias in zones),
            frozenset(key for alias in vehicles for key in VEHICLE_ALIASES[alias]),
            _dates(text, now.date()), _times(text),
            frozenset(float(value) for value in ENERGY.findall(text)),
            frozenset(part.upper() for part in BOOKING_ID.findall(text)),
        )

    def refine(self, latest: "Facts") -> "Facts":
        return Facts(*(getattr(latest, item.name) or getattr(self, item.name) for item in fields(self)))

    def mentions_vehicle(self, proposed: str, customer_messages: tuple[str, ...]) -> bool:
        name = vehicle_name_key(proposed)
        if not name or name in {"unknown", "n/a", "unspecified", "not provided", "ev", "electric vehicle"}:
            return False
        known = VEHICLE_ALIASES.get(name)
        if known:
            return len(known) == 1 and self.vehicles == known
        return any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", vehicle_name_key(message))
                   for message in customer_messages)

    @classmethod
    def from_booking(cls, record: dict) -> "Facts":
        start = datetime.fromisoformat(record["starts_at"])
        return cls(
            frozenset({record["pincode"]}), frozenset({record["vehicle_id"]}),
            frozenset({start.date().isoformat()}), frozenset({start.strftime("%H:%M")}),
            frozenset({record["energy_kwh"]}), frozenset({record["booking_id"]}),
        )


@dataclass(frozen=True)
class Offer:
    result: dict
    action: str | None
    booking_id: str | None

    def selected(self, message: str, latest: Facts) -> dict | None:
        numbered_reply = OPTION_REPLY.fullmatch(message)
        if not (numbered_reply or ACCEPT.search(message)) or STOP.search(message) or READ_ONLY.search(message):
            return None
        if latest.pins and latest.pins != {self.result["pincode"]}:
            return None
        if latest.vehicles and latest.vehicles != {self.result["vehicle_id"]}:
            return None
        if latest.energies and latest.energies != {self.result["energy_kwh"]}:
            return None
        if latest.bookings and latest.bookings != {self.booking_id}:
            return None
        choices = self.result["slots"]
        indices = ({int(numbered_reply[1])} if numbered_reply else
                   {int(number) if number else ("first", "second", "third").index(word.lower()) + 1
                    for number, word in OPTION.findall(message)})
        selected = []
        for index, item in enumerate(choices, 1):
            start = datetime.fromisoformat(item["starts_at"])
            if indices and indices != {index}:
                continue
            if latest.dates and latest.dates != {start.date().isoformat()}:
                continue
            if latest.times and latest.times != {start.strftime("%H:%M")}:
                continue
            selected.append(item)
        return selected[0] if len(selected) == 1 else None


@dataclass
class Conversation:
    session_id: str
    history: list[tuple[str, str]] = field(default_factory=list)
    facts: Facts = field(default_factory=Facts)
    action: str | None = None
    offer: Offer | None = None
    pending_messages: tuple[str, ...] = ()
    recent_booking: dict | None = None
    recent_ticket_id: str | None = None
    pending_ticket_action: TicketAction | None = None
    turns: int = 0
    api_calls: int = 0

    def finish(self, user: str, reply: str, outcome: Outcome, facts: Facts, action: str | None,
               offer: Offer | None, customer_messages: tuple[str, ...], *, preserve_pending: bool = False):
        self.history = (self.history + [(user, reply)])[-4:]
        pending = preserve_pending or outcome == Outcome.NEEDS_CLARIFICATION or offer is not None
        self.facts = facts if pending else Facts()
        self.action = action if pending else None
        self.offer = offer
        self.pending_messages = customer_messages[-4:] if pending else ()
