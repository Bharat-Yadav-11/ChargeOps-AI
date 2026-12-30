from dataclasses import dataclass, field
from datetime import date, datetime, time
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

PIN = Annotated[str, Field(pattern=r"^[1-9][0-9]{5}$")]
Vehicle = Annotated[str, Field(min_length=2, max_length=60)]
SlotID = Annotated[str, Field(pattern=r"^U[0-9]{2}-[0-9]{8}-[0-9]{4}$")]
BookingID = Annotated[str, Field(pattern=r"^CO-(?:DEMO-[0-9]{3}|SEED-[0-9]{3}|[A-F0-9]{12})$")]
TICKET_ID_PATTERN = r"^TK-[A-F0-9]{12}$"
TicketID = Annotated[str, Field(pattern=TICKET_ID_PATTERN)]
Energy = Annotated[float, Field(ge=5, le=40, allow_inf_nan=False)]
EscalationReason = Literal["emergency", "technical_fault", "payment_dispute", "exceptional_request", "service_error"]


class Outcome(StrEnum):
    BOOKED = "BOOKED"
    RESCHEDULED = "RESCHEDULED"
    BOOKING_FOUND = "BOOKING_FOUND"
    NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
    ALTERNATIVES_OFFERED = "ALTERNATIVES_OFFERED"
    UNSUPPORTED_REQUEST = "UNSUPPORTED_REQUEST"
    ESCALATED = "ESCALATED"
    TICKET_FOUND = "TICKET_FOUND"
    TICKET_REVIEW_REQUESTED = "TICKET_REVIEW_REQUESTED"
    ERROR = "ERROR"


class Arguments(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)


class Serviceability(Arguments):
    pincode: PIN
    vehicle_model: Vehicle


class Availability(Serviceability):
    date: Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
    preferred_time: Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
    energy_kwh: Energy

    @field_validator("date")
    @classmethod
    def real_date(cls, value: str) -> str:
        date.fromisoformat(value)
        return value

    def starts_at(self, now: datetime) -> datetime:
        return datetime.combine(date.fromisoformat(self.date), time.fromisoformat(self.preferred_time), now.tzinfo)


class CreateBooking(Arguments):
    slot_id: SlotID
    vehicle_model: Vehicle
    location: PIN
    energy_kwh: Energy


class BookingLookup(Arguments):
    booking_id: BookingID


class RescheduleBooking(BookingLookup):
    new_slot_id: SlotID


class Escalation(Arguments):
    reason: EscalationReason
    priority: Literal["normal", "high", "urgent"]
    request_summary: Annotated[str, Field(min_length=3, max_length=300)]


class TicketLookup(Arguments):
    ticket_id: TicketID


@dataclass(frozen=True)
class ToolResult:
    status: str
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "data": self.data, "error": self.error}


@dataclass(frozen=True)
class ReservationGrant:
    """A server-issued capability for one verified customer-approved time and set of slots."""

    action: Literal["book", "reschedule"]
    pincode: str
    vehicle_id: str
    energy_kwh: float
    starts_at: str
    slot_ids: frozenset[str]
    booking_id: str | None = None
    replay_booking_id: str | None = None


@dataclass(frozen=True)
class IncidentGrant:
    reasons: frozenset[str]
    fingerprint: str | None = None
    separate_incident: bool = False
    urgent: bool = False


@dataclass(frozen=True)
class TicketResolutionGrant:
    ticket_id: str
    action: Literal["request_review", "operator_close"]


@dataclass(frozen=True)
class ToolContext:
    session_id: str
    request_id: str
    now: datetime
    grant: ReservationGrant | None = None
    writes_allowed: bool = True
    incident: IncidentGrant | None = None
    ticket_resolution: TicketResolutionGrant | None = None
