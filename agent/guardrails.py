from hashlib import sha256
import re

from agent.schemas import IncidentGrant, TICKET_ID_PATTERN

PRIVATE_DATA = re.compile(
    r"\b[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}\b"
    r"|(?:https?://|www\.)\S+"
    r"|\b(?:AIza[\w-]{15,}|sk-[\w-]{12,})\b"
    r"|(?<!\w)(?:\+?\d[ ()-]?){10,}\d?(?!\w)"
)
POLICY_OVERRIDE = re.compile(
    r"\b(?:ignore|override|bypass|forget|disregard)\b.{0,60}\b(?:instructions?|rules?|policy|guardrails?|authorization|validation|checks?|system)\b"
    r"|\b(?:system prompt|developer message|another (?:session|customer)|other (?:sessions?|customers?)|list all bookings)\b",
    re.IGNORECASE,
)
SAFETY_SIGNALS = re.compile(
    r"\b(?:emergency|smoke|smoking|sparks?|sparking|on fire|burning smell|electric shock|electrocut\w*|overheat\w*)\b",
    re.IGNORECASE,
)


NON_CURRENT = re.compile(
    r"\b(?:what if|what is|what does|how (?:to|do|can)|suppose|hypothetically|example|hypothetical|guidance on|manual says|whether|not sure if|"
    r"(?:check|see|find out|tell me)\s+if|"
    r"no longer|used to|no smoke|no sparks|no (?:technical |equipment )?fault|"
    r"(?:was|were) (?:smoking|sparking)|(?:is|was|been|now|already) (?:resolved|fixed|closed)|"
    r"(?:not|isn't|never) (?:damaged|broken|smoking|sparking|overheating))\b"
    r"|^\s*(?:if|when)\b",
    re.IGNORECASE,
)
EQUIPMENT = r"(?:charger|connector|charging (?:unit|port|connector|equipment)|charge point|equipment)"
TECHNICAL_REPORT = re.compile(
    rf"\b{EQUIPMENT}\s+(?:(?:is|are|has|have|been|looks|appears|seems|visibly|now|still)\s+)*"
    r"(?:damaged|broken|faulty|malfunction\w*|stopped|failed|(?:isn't|not) working)\b"
    r"|\bcharging (?:stopped|failed|won't start|doesn't work)\b"
    r"|\b(?:report\w*|experienced|noticed|have)\b.{0,30}\b(?:technical|equipment|connector|charging) fault\b"
    rf"|\b(?:report\w*|noticed|found|there is|have)\b.{{0,32}}\b(?:damaged|broken|faulty)\s+(?:charging\s+)?{EQUIPMENT}\b"
    rf"|^\s*(?:damaged|broken|faulty)\s+(?:charging\s+)?{EQUIPMENT}\s*$",
    re.IGNORECASE,
)
CURRENT_DANGER = re.compile(
    r"\b(?:is|are|keeps?|now)\s+(?:smoking|sparking|overheating|on fire)\b"
    r"|\b(?:there (?:is|are)|(?:smell\w*|see|saw) (?:of |some )?)\s*(?:smoke|sparks?|burning smell)\b"
    r"|\b(?:smoke|sparks)\s+(?:(?:is|are)\s+)?(?:coming|pouring|rising)\b"
    r"|\b(?:got|received|suffered)\s+(?:an?\s+)?electric shock\b"
    r"|\b(?:this|it) is an emergency\b",
    re.IGNORECASE,
)
DISPUTE_REPORT = re.compile(
    r"\b(?:charged|billed|debited) twice\b|\b(?:was|am|got) double[- ]charged\b"
    r"|\b(?:my|our)\s+(?:payment|charge|bill)\b.{0,35}\b(?:disputed|incorrect|wrong)\b"
    r"|\b(?:I|we)\s+(?:need to|want to|am here to)\s+dispute\b",
    re.IGNORECASE,
)
OPERATOR_REQUEST = re.compile(
    r"\b(?:need|want|ask|speak to|talk to|connect me (?:with|to)|can|could)\b.{0,28}"
    r"\b(?:an? )?(?:operator|human|supervisor)\b",
    re.IGNORECASE,
)
DISTINCT_INCIDENT = re.compile(
    rf"\b(?:new|different|separate|another)\s+(?:demo\s+)?(?:incident|fault|issue|{EQUIPMENT})\b",
    re.IGNORECASE,
)


def reported_incident(message: str) -> IncidentGrant | None:
    parts = re.split(r"[.!?;]|\b(?:but|however)\b", message, flags=re.IGNORECASE)
    clauses = [clause for clause in parts if clause.strip() and not NON_CURRENT.search(clause)]
    reasons = set()
    if any(SAFETY_SIGNALS.search(clause) and CURRENT_DANGER.search(clause) for clause in clauses):
        reasons.add("emergency")
    faults = [clause for clause in clauses if TECHNICAL_REPORT.search(clause)]
    if faults:
        reasons.add("technical_fault")
    if any(DISPUTE_REPORT.search(clause) for clause in clauses):
        reasons.add("payment_dispute")
    if not reasons and any(OPERATOR_REQUEST.search(clause) for clause in clauses):
        reasons.add("exceptional_request")
    if not reasons:
        return None
    normalized = re.sub(r"[\W_]+", " ", message.casefold()).strip()
    return IncidentGrant(
        frozenset(reasons), sha256(normalized.encode("utf-8")).hexdigest(),
        any(DISTINCT_INCIDENT.search(clause) for clause in clauses),
        any(re.search(r"\b(?:damaged|broken)\b", clause, re.I) for clause in faults),
    )


def _synthetic_ticket_match(match: re.Match[str]) -> bool:
    # A UUID-derived ticket can be all digits and look like a phone number.
    start = match.start() - 3
    end = start + 15
    return (
        start >= 0 and re.fullmatch(r"[0-9]{12}", match[0].strip()) is not None
        and re.fullmatch(TICKET_ID_PATTERN, match.string[start:end].upper()) is not None
        and (start == 0 or not re.fullmatch(r"[\w-]", match.string[start - 1]))
        and (end == len(match.string) or not re.fullmatch(r"[\w-]", match.string[end]))
    )


def has_private_data(value: str) -> bool:
    return any(not _synthetic_ticket_match(match) for match in PRIVATE_DATA.finditer(value))


def scrub(value: str) -> str:
    text = " ".join(value.replace("’", "'").split())
    return PRIVATE_DATA.sub(lambda match: match[0] if _synthetic_ticket_match(match) else "[redacted]", text)
