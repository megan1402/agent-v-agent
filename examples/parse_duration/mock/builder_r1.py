import re

_TOKEN = re.compile(r"(\d+)([hms])")
_FACTOR = {"h": 3600, "m": 60, "s": 1}


def parse_duration(s: str) -> int:
    """Parse '1h30m'-style durations into seconds (units are case-insensitive)."""
    if s == "":
        raise ValueError("empty duration")
    text = s.lower()
    tokens = _TOKEN.findall(text)
    if "".join(n + u for n, u in tokens) != text:
        raise ValueError(f"invalid duration: {s!r}")
    seen = set()
    total = 0
    for number, unit in tokens:
        if unit in seen:
            raise ValueError(f"duplicate unit {unit!r}")
        seen.add(unit)
        total += int(number) * _FACTOR[unit]
    return total
