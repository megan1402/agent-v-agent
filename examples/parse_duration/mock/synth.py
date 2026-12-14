import re

_PATTERN = re.compile(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")


def parse_duration(s: str) -> int:
    """Parse '1h30m'-style durations (components in h, m, s order; units case-insensitive)."""
    text = s.lower()
    match = _PATTERN.fullmatch(text)
    if text == "" or match is None:
        raise ValueError(f"invalid duration: {s!r}")
    hours, minutes, seconds = (int(g) if g is not None else 0 for g in match.groups())
    return hours * 3600 + minutes * 60 + seconds
