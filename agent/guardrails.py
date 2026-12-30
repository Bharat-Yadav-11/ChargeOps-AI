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


def scrub(value: str) -> str:
    return PRIVATE_DATA.sub("[redacted]", " ".join(value.replace("’", "'").split()))
