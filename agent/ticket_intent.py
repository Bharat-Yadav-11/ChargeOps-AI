import re
from dataclasses import dataclass
from typing import Literal

from agent.schemas import TICKET_ID_PATTERN

TicketAction = Literal["lookup", "update", "reported_resolution", "request_review", "request_all_reviews"]
REFERENCE = re.compile(r"\bTK-[\w-]*", re.IGNORECASE)
TICKET_SELECTION = re.compile(
    r"\s*(?:(?:use|choose|select|ticket(?: id)?|the one(?: with id)?|it's)\s+)?TK-[\w-]+[.!]?\s*",
    re.IGNORECASE,
)
TICKET_TOPIC = re.compile(r"\b(?:tickets?|escalations?|support cases?)\b", re.IGNORECASE)
ISSUE_TOPIC = re.compile(r"\b(?:incident|issue|fault|problem|connector|charger|payment)\b", re.IGNORECASE)
CLOSE_ALL = re.compile(
    r"\s*(?:(?:can|could|would) you\s+)?(?:please\s+)?(?:close|resolve)\s+all\s+"
    r"(?:of\s+)?(?:(?:the|my|our)\s+)?(?:(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+)?"
    r"(?:(?:open|unresolved|demo|support|escalation)\s+)*tickets(?:,?\s+please)?[.!?]?\s*",
    re.IGNORECASE,
)
TICKET_SUBJECT = (
    r"(?:(?:my|the|this|that|our|original|open|existing|support|escalation|demo|technical)\s+)*"
    r"(?:tickets?|incidents?|escalations?|cases?|issues?|problems?|faults?|TK-[\w-]+)\b"
)
CLOSE = re.compile(
    rf"\b(?:close|resolve)\s+(?:{TICKET_SUBJECT}|it\b)"
    rf"|\bmark\s+{TICKET_SUBJECT}(?:\s+(?:id\s+)?TK-[\w-]+)?\s+as\s+(?:closed?|resolved)\b"
    r"|\b(?:request\w*|need|want|please)\b.{0,30}\b(?:ticket|incident|case) closure\b"
    r"|\b(?:would like|want|need|please)\b.{0,40}\b(?:ticket|case|incident)\b.{0,20}\b(?:closed|resolved)\b"
    r"|^\s*(?:please\s+)?(?:close|resolve)[.!]?\s*$",
    re.IGNORECASE,
)
MARK_REFERENCED = re.compile(r"\bmark\s+(?:it|them)\s+as\s+(?:closed?|resolved)\b", re.IGNORECASE)
NEGATED_CLOSE = re.compile(r"\b(?:do not|don't|never|no need to|not yet)\s+(?:close|resolve|mark)\b", re.IGNORECASE)
QUESTION = re.compile(r"\b(?:how (?:do|can|would|should) (?:I|we)|how to|what if|hypothetically)\b", re.IGNORECASE)
STATUS_CHECK = re.compile(r"\b(?:did you|have you|(?:has|was|is) (?:the|my|this|that))\b", re.IGNORECASE)
DONE = re.compile(
    r"\b(?:is|are|was|were|been|now|already)\s+(?:already\s+|now\s+)?(?:resolved|fixed|closed)\b"
    r"|\b(?:working again|works again|no longer (?:an issue|a problem|damaged|broken|smoking))\b"
    r"|\b(?:I|we|they)(?:'ve| have)?\s+(?:fixed|resolved|solved)\s+(?:(?:the|this|that|my|our)\s+)?"
    r"(?:issue|problem|fault|it)\b",
    re.IGNORECASE,
)
RESOLVED_SHORT = re.compile(r"\s*(?:resolved|fixed|solved)(?:\s+(?:now|already))?[.!]?\s*", re.IGNORECASE)
UPDATE = re.compile(r"\b(?:update|follow[ -]up|still|ongoing|not (?:fixed|resolved)|remains)\b", re.IGNORECASE)
NEW_REPORT = re.compile(
    r"\b(?:open|create|file|raise|log|report)\b.{0,38}\b(?:ticket|incident|escalation|fault)\b", re.IGNORECASE,
)
STATUS_QUERY = re.compile(r"\b(?:status|check|show|look up)\b|[?]\s*$", re.IGNORECASE)
STATUS = re.compile(r"\b(?:status|lookup|look up|show|check|details|open|closed|resolved)\b", re.IGNORECASE)
REASON_HINTS = {
    "technical_fault": re.compile(r"\b(?:technical|equipment|connector|charger|charging fault)\b", re.IGNORECASE),
    "payment_dispute": re.compile(r"\b(?:payment|billing|refund|dispute)\b", re.IGNORECASE),
    "emergency": re.compile(r"\bemergency\b", re.IGNORECASE),
}


@dataclass(frozen=True)
class TicketRequest:
    action: TicketAction
    ticket_ids: tuple[str, ...]
    invalid_reference: bool = False
    reason: str | None = None


def ticket_request(message: str, has_context: bool = False, pending: TicketAction | None = None) -> TicketRequest | None:
    references = {part.upper() for part in REFERENCE.findall(message)}
    ticket_ids = tuple(sorted(part for part in references if re.fullmatch(TICKET_ID_PATTERN, part)))
    ticket_topic = bool(references or TICKET_TOPIC.search(message))
    issue_topic = bool(ISSUE_TOPIC.search(message))
    action: TicketAction
    if ticket_topic and STATUS_CHECK.search(message) and STATUS_QUERY.search(message):
        action = "lookup"
    elif CLOSE_ALL.fullmatch(message):
        action = "request_all_reviews"
    elif ((CLOSE.search(message) or (has_context and MARK_REFERENCED.search(message)))
          and not (NEGATED_CLOSE.search(message) or QUESTION.search(message))):
        action = "request_review"
    elif references and pending and TICKET_SELECTION.fullmatch(message):
        action = pending
    elif ((DONE.search(message) and (ticket_topic or issue_topic or has_context))
          or (has_context and RESOLVED_SHORT.fullmatch(message))) and not STATUS_QUERY.search(message):
        action = "reported_resolution"
    elif not references and NEW_REPORT.search(message):
        return None  # An explicit opening request still needs independently grounded incident evidence.
    elif STATUS_QUERY.search(message) and STATUS.search(message) and (ticket_topic or (has_context and issue_topic)):
        action = "lookup"
    elif UPDATE.search(message) and (ticket_topic or (has_context and issue_topic)):
        action = "update"
    elif ticket_topic and (references or re.search(r"\b(?:my|the|that|original|existing)\b", message, re.I)):
        action = "lookup"
    else:
        return None
    reasons = [reason for reason, pattern in REASON_HINTS.items() if pattern.search(message)]
    return TicketRequest(action, ticket_ids, len(ticket_ids) != len(references), reasons[0] if len(reasons) == 1 else None)
