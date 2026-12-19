"""Reference implementation of next_cron_time (examples/next_cron_time/task.toml). NEVER shown to the agents.

Independently validated against brute_force.py (a different parser and a day-by-day scan) by
tests/test_p12_cron_task.py; the hidden tests' expected values come from both and must agree.
"""

import calendar
import re

_RANGES = {"minute": (0, 59), "hour": (0, 23), "dom": (1, 31), "month": (1, 12), "dow": (0, 7)}
_STAR = {"minute": (0, 59), "hour": (0, 23), "dom": (1, 31), "month": (1, 12), "dow": (0, 6)}
_NUM = re.compile(r"[0-9]+")
_TIME = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2}) ([0-9]{2}):([0-9]{2})")


def _number(text, lo, hi):
    if not _NUM.fullmatch(text):
        raise ValueError(f"not a number: {text!r}")
    value = int(text)
    if not lo <= value <= hi:
        raise ValueError(f"{value} out of range {lo}-{hi}")
    return value


def _field(text, name):
    lo, hi = _RANGES[name]
    values = set()
    for item in text.split(","):
        base, slash, step_text = item.partition("/")
        step = 1
        if slash:
            if not _NUM.fullmatch(step_text):
                raise ValueError(f"bad step in {item!r}")
            step = int(step_text)
            if step < 1:
                raise ValueError("step must be >= 1")
        if base == "*":
            start, end = _STAR[name]
        elif "-" in base:
            a, _, b = base.partition("-")
            start, end = _number(a, lo, hi), _number(b, lo, hi)
            if start > end:
                raise ValueError(f"range {item!r} is reversed")
        else:
            if slash:
                raise ValueError(f"a step needs * or a range: {item!r}")
            start = end = _number(base, lo, hi)
        values.update(range(start, end + 1, step))
    if name == "dow" and 7 in values:
        values.discard(7)
        values.add(0)
    return values


def _parse(expr):
    if not isinstance(expr, str):
        raise ValueError("expr must be a str")
    parts = expr.split(" ")
    if len(parts) != 5 or any(not p for p in parts):
        raise ValueError("expected exactly five fields separated by single spaces")
    names = ("minute", "hour", "dom", "month", "dow")
    sets = {n: _field(p, n) for n, p in zip(names, parts)}
    return sets, parts[2] != "*", parts[4] != "*"


def _parse_time(text):
    if not isinstance(text, str):
        raise ValueError("after must be a str")
    m = _TIME.fullmatch(text)
    if not m:
        raise ValueError("after must look like YYYY-MM-DD HH:MM")
    y, mo, d, h, mi = (int(g) for g in m.groups())
    if y < 1 or not 1 <= mo <= 12 or not 1 <= d <= calendar.monthrange(y, mo)[1] or h > 23 or mi > 59:
        raise ValueError("after is not a valid date and time")
    return y, mo, d, h, mi


def _weekday(y, mo, d):
    return (calendar.weekday(y, mo, d) + 1) % 7  # Sunday = 0


def next_cron_time(expr: str, after: str) -> str:
    sets, dom_r, dow_r = _parse(expr)
    y, mo, d, h, mi = _parse_time(after)
    minutes, hours = sorted(sets["minute"]), sorted(sets["hour"])
    months, doms, dows = sets["month"], sets["dom"], sets["dow"]

    def day_ok(yy, mm, dd):
        if dom_r and dow_r:
            return dd in doms or _weekday(yy, mm, dd) in dows
        if dom_r:
            return dd in doms
        if dow_r:
            return _weekday(yy, mm, dd) in dows
        return True

    # A schedule restricted by day of month only can be impossible (e.g. Feb 30): detect it up front.
    if dom_r and not dow_r and not any(dd <= (29 if mm == 2 else calendar.monthrange(2001, mm)[1])
                                       for mm in months for dd in doms):
        raise ValueError("the schedule never matches")

    # start one minute after `after`
    mi += 1
    if mi == 60:
        mi, h = 0, h + 1
    if h == 24:
        h, d = 0, d + 1
    if d > calendar.monthrange(y, mo)[1]:
        d, mo = 1, mo + 1
    if mo == 13:
        mo, y = 1, y + 1
    first = True
    while y <= 9999:
        if mo in months:
            for dd in range(d if first else 1, calendar.monthrange(y, mo)[1] + 1):
                same_day = first and dd == d
                if not day_ok(y, mo, dd):
                    continue
                for hh in hours:
                    if same_day and hh < h:
                        continue
                    for mm in minutes:
                        if same_day and hh == h and mm < mi:
                            continue
                        return f"{y:04d}-{mo:02d}-{dd:02d} {hh:02d}:{mm:02d}"
        first = False
        mo += 1
        if mo == 13:
            mo, y = 1, y + 1
    raise ValueError("no matching time up to 9999-12-31 23:59")
