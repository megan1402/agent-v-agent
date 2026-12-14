def parse_duration(s: str) -> int:
    text = s.lower()
    if text == "":
        raise ValueError("empty duration")
    factors = {"h": 3600, "m": 60, "s": 1}
    total = 0
    number = ""
    seen = set()
    for ch in text:
        if ch.isdigit():
            number += ch
        elif ch in factors:
            if not number or ch in seen:
                raise ValueError(f"invalid duration: {s!r}")
            seen.add(ch)
            total += int(number) * factors[ch]
            number = ""
        else:
            raise ValueError(f"unexpected character {ch!r}")
    if number:
        raise ValueError("trailing number without unit")
    return total
