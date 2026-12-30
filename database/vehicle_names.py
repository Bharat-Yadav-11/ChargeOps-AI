import re
from unicodedata import normalize

SEPARATORS = re.compile(r"[\s\-\u2010-\u2015]+")


def vehicle_name_key(name: str) -> str:
    return SEPARATORS.sub(" ", normalize("NFKC", name).casefold()).strip()


def vehicle_name_keys(canonical_model: str, aliases: tuple[str, ...] = ()) -> set[str]:
    canonical = vehicle_name_key(canonical_model)
    # Catalog model names begin with the manufacturer.
    _, _, unbranded = canonical.partition(" ")
    return {canonical, unbranded, *(vehicle_name_key(alias) for alias in aliases)} - {""}
