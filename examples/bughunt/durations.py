"""A small module with a realistic bug, used as the bug-hunt example (`./ava hunt examples/bughunt/durations.py`)."""

import re

_PATTERN = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


def parse_duration(s: str) -> int:
    """Parse a compact duration such as "1h30m" and return the total number of seconds.

    A duration is one or more components. Each component is a non-negative integer written in decimal
    digits, immediately followed by a unit letter: "h" (hours), "m" (minutes) or "s" (seconds).
    Components appear in the order h, m, s, and each unit appears at most once.
    Any other string, including one with leading or trailing characters, is invalid and raises ValueError.

    >>> parse_duration("1h30m")
    5400
    >>> parse_duration("45s")
    45
    >>> parse_duration("2h")
    7200
    >>> parse_duration("1h1h")
    Traceback (most recent call last):
    ...
    ValueError: invalid duration: '1h1h'
    >>> sorted(parse_duration(x) for x in ["1m", "1s"])
    [1, 60]
    """
    match = _PATTERN.match(s)
    if not match:
        raise ValueError(f"invalid duration: {s!r}")
    hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    return hours * 3600 + minutes * 60 + seconds
