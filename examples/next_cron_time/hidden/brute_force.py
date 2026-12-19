"""Independent oracle for next_cron_time, written separately from reference.py: its own regex-based parser and a
plain day-by-day scan with datetime (no up-front impossibility check, no month skipping). Slow but simple.
Used only offline to validate the reference and the hidden tests. NEVER shown to the agents."""

import datetime as dt
import re

FIELDS = [("minute", 0, 59, 59), ("hour", 0, 23, 23), ("dom", 1, 31, 31), ("month", 1, 12, 12), ("dow", 0, 7, 6)]
ITEM = re.compile(r"^(?:(\*)|(\d+)|(\d+)-(\d+))(?:/(\d+))?$")


def parse_field(text, lo, hi, star_hi):
    out = set()
    for item in text.split(","):
        m = ITEM.match(item)
        if not m:
            raise ValueError(item)
        star, single, a, b, step = m.groups()
        if single is not None and step is not None:
            raise ValueError("step on a single value")
        if star:
            first, last = lo, star_hi
        elif single is not None:
            first = last = int(single)
        else:
            first, last = int(a), int(b)
        if not (lo <= first <= hi and lo <= last <= hi) or first > last:
            raise ValueError(item)
        s = int(step) if step is not None else 1
        if s == 0:
            raise ValueError("zero step")
        out |= set(range(first, last + 1, s))
    return out


def parse(expr):
    if not isinstance(expr, str) or not re.fullmatch(r"[^ ]+( [^ ]+){4}", expr) or not expr.isascii():
        raise ValueError("shape")
    sets = [parse_field(t, lo, hi, sh) for t, (_, lo, hi, sh) in zip(expr.split(" "), FIELDS)]
    dows = {0 if v == 7 else v for v in sets[4]}
    return sets[0], sets[1], sets[2], sets[3], dows, expr.split(" ")[2] != "*", expr.split(" ")[4] != "*"


def next_cron_time(expr, after):
    minutes, hours, doms, months, dows, dom_r, dow_r = parse(expr)
    if not isinstance(after, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", after) \
            or not after.isascii():
        raise ValueError("after")
    start = dt.datetime.strptime(after, "%Y-%m-%d %H:%M")  # raises ValueError for impossible dates/times
    day = start.date()
    last = dt.date(9999, 12, 31)
    while True:
        cron_dow = day.isoweekday() % 7
        if dom_r and dow_r:
            ok = day.day in doms or cron_dow in dows
        else:
            ok = (not dom_r or day.day in doms) and (not dow_r or cron_dow in dows)
        if ok and day.month in months:
            for h in sorted(hours):
                for m in sorted(minutes):
                    t = dt.datetime(day.year, day.month, day.day, h, m)
                    if t > start:
                        return t.strftime("%Y-%m-%d %H:%M").rjust(16, "0")
        if day == last:
            raise ValueError("never")
        day += dt.timedelta(days=1)
