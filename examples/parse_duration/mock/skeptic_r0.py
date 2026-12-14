def parse_duration(s: str) -> int:
    s = s.strip().lower()
    if s == "":
        return 0
    factors = {"h": 3600, "m": 60, "s": 1}
    total = 0
    number = ""
    seen = set()
    for ch in s:
        if ch.isdigit():
            number += ch
        elif ch in factors:
            if not number or ch in seen:
                raise ValueError(f"invalid duration: {s!r}")
            value = int(number)
            if value <= 0:
                raise ValueError("components must be positive")
            seen.add(ch)
            total += value * factors[ch]
            number = ""
        else:
            raise ValueError(f"unexpected character {ch!r}")
    if number:
        raise ValueError("trailing number without unit")
    return total
