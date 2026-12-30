import re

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


SUPPORT_INCIDENTS = {
    "technical_fault": re.compile(
        r"\b(?:equipment|technical|charger|charging|connector) fault\b"
        r"|\b(?:charger|connector|charging unit|charge point|charging port)\b.{0,40}"
        r"\b(?:broken|damaged|malfunction\w*|stopped|failed|(?:isn't|not) working)\b"
        r"|\bcharging (?:stopped|failed|won't start|doesn't work)\b",
        re.IGNORECASE,
    ),
    "payment_dispute": re.compile(
        r"\b(?:payment dispute|disput\w*.{0,30}(?:payment|charge|bill)|(?:charged|billed|debited) twice"
        r"|double[- ]charged|duplicate (?:charge|payment)|incorrect (?:charge|bill))\b",
        re.IGNORECASE,
    ),
}


def reported_incident_reasons(message: str) -> frozenset[str]:
    return frozenset(reason for reason, signal in SUPPORT_INCIDENTS.items() if signal.search(message))


def scrub(value: str) -> str:
    return PRIVATE_DATA.sub("[redacted]", " ".join(value.replace("’", "'").split()))
