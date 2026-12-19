"""Build hidden_tests.json: curated edge cases + seeded random cases. Every expected value is computed by BOTH
reference.py and brute_force.py, and the script refuses to write anything if they disagree.

    python examples/next_cron_time/hidden/make_hidden.py [--check N]   # N extra random differential cases
"""

import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import brute_force  # noqa: E402
import reference  # noqa: E402

CURATED = [
    # basics and the hour / day / month / year carries
    ("* * * * *", "2026-12-18 10:07"), ("30 * * * *", "2026-12-18 10:30"), ("0 0 * * *", "2026-12-31 23:59"),
    ("5 4 * * *", "2026-02-28 04:05"), ("0 12 1 * *", "2026-01-31 12:00"), ("0 0 1 1 *", "2026-06-15 08:00"),
    # lists, ranges, steps, leading zeros
    ("0,30 8-10 * * *", "2026-12-18 10:30"), ("10-20/5 * * * *", "2026-12-18 10:21"),
    ("*/7 * * * *", "2026-12-18 10:57"), ("05 07 * * *", "2026-12-18 07:04"), ("0 0-23/6 * * *", "2026-12-18 18:00"),
    ("1-59/58 * * * *", "2026-12-18 10:02"), ("0 0 1,15,31 * *", "2026-04-15 00:00"),
    ("0 0 * 2-3,11 *", "2026-03-31 23:59"), ("0,0,0 0 * * *", "2026-12-18 00:00"),
    # day of week: Sunday as 0 and 7, ranges through 7, steps
    ("0 9 * * 0", "2026-12-18 09:00"), ("0 9 * * 7", "2026-12-18 09:00"), ("0 9 * * 5-7", "2026-12-19 09:00"),
    ("0 9 * * 1-5", "2026-12-18 09:00"), ("0 9 * * */2", "2026-12-18 09:00"), ("0 9 * * 6,7", "2026-12-18 09:00"),
    ("0 9 * * 0-7/7", "2026-12-18 09:00"),
    # day of month / day of week combination: OR only when both are restricted (not exactly "*")
    ("0 0 13 * 5", "2026-12-18 00:00"), ("0 0 13 * 5", "2026-12-24 00:00"), ("0 0 13 * *", "2026-12-14 00:00"),
    ("0 0 * * 5", "2026-12-18 00:00"), ("0 0 */1 * 1", "2026-12-18 00:00"), ("0 0 1-31 * 1", "2026-12-18 00:00"),
    ("0 0 * * */1", "2026-12-18 00:00"), ("0 0 31 2 1", "2026-01-01 00:00"), ("0 0 1 * 1", "2026-12-18 00:00"),
    ("0 0 31 * 0-7", "2026-12-18 00:00"),
    # leap years and impossible dates
    ("0 0 29 2 *", "2026-01-01 00:00"), ("0 0 29 2 *", "2096-03-01 00:00"), ("0 0 29 2 *", "1896-03-01 00:00"),
    ("0 0 29 2 *", "2000-02-29 00:00"), ("0 0 29 2 *", "9996-02-29 00:00"), ("0 0 30 2 *", "2026-01-01 00:00"),
    ("0 0 31 4,6,9,11 *", "2026-01-01 00:00"), ("0 0 31 2,4 *", "2026-01-01 00:00"),
    ("0 0 29-31 2 *", "2027-03-01 00:00"), ("0 0 31 * *", "2026-04-30 00:00"), ("0 0 30 2 6", "2026-01-01 00:00"),
    # the end of the calendar and early years
    ("59 23 31 12 *", "9999-12-31 23:58"), ("* * * * *", "9999-12-31 23:59"), ("0 0 1 1 *", "9999-01-01 00:00"),
    ("* * * * *", "0001-01-01 00:00"), ("0 0 * * 0", "0001-01-01 00:00"),
    # 'after' is excluded (strictly later) and seconds do not exist
    ("0 10 18 12 *", "2026-12-18 10:00"), ("0 10 18 12 *", "2026-12-18 09:59"),
    # invalid expressions
    ("60 * * * *", None), ("* 24 * * *", None), ("* * 0 * *", None), ("* * 32 * *", None), ("* * * 0 *", None),
    ("* * * 13 *", None), ("* * * * 8", None), ("5-1 * * * *", None), ("*/0 * * * *", None), ("5/10 * * * *", None),
    ("* * * *", None), ("* * * * * *", None), ("*  * * * *", None), (" * * * * *", None), ("* * * * * ", None),
    ("*\t* * * *", None), ("* * * JAN *", None), ("* * * * MON", None), ("@daily", None), ("* * ? * *", None),
    ("* * L * *", None), ("* * * * 5#2", None), ("1,,2 * * * *", None), ("1, * * * *", None), ("-1 * * * *", None),
    ("+1 * * * *", None), ("*/ * * * *", None), ("1-* * * * *", None), ("*-5 * * * *", None), ("", None),
    ("1-2-3 * * * *", None), ("*/2/2 * * * *", None), ("٣ * * * *", None),
    # invalid 'after'
    ("* * * * *", "2026-02-29 00:00"), ("* * * * *", "2026-12-18 24:00"), ("* * * * *", "2026-12-18 10:60"),
    ("* * * * *", "2026-12-18T10:00"), ("* * * * *", "2026-12-18 10:00:00"), ("* * * * *", "26-12-18 10:00"),
    ("* * * * *", "2026-1-18 10:00"), ("* * * * *", "0000-01-01 00:00"), ("* * * * *", " 2026-12-18 10:00"),
    ("* * * * *", "2026-13-01 00:00"), ("* * * * *", "2026-00-10 00:00"), ("* * * * *", ""),
]
VALID_AFTER = "2026-12-18 10:07"


def outcome(fn, expr, after):
    try:
        return {"expect": fn(expr, after)}
    except ValueError:
        return {"raises": "ValueError"}


def random_expr(rng):
    def field(lo, hi):
        kind = rng.choice(["*", "*", "n", "list", "range", "step", "rstep"])
        n = lambda: rng.randint(lo, hi)  # noqa: E731
        if kind == "*":
            return "*"
        if kind == "n":
            return str(n())
        if kind == "list":
            return ",".join(str(n()) for _ in range(rng.randint(2, 4)))
        a, b = sorted((n(), n()))
        if kind == "range":
            return f"{a}-{b}"
        if kind == "step":
            return f"*/{rng.randint(1, max(1, hi - lo))}"
        return f"{a}-{b}/{rng.randint(1, max(1, b - a + 1))}"
    return " ".join([field(0, 59), field(0, 23), field(1, 31), field(1, 12), field(0, 7)])


def random_after(rng):
    y = rng.choice([rng.randint(1, 3000), rng.randint(1990, 2100), 2026])
    mo, h, mi = rng.randint(1, 12), rng.randint(0, 23), rng.randint(0, 59)
    d = rng.randint(1, 28 if mo == 2 else 30)
    return f"{y:04d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}"


def cases(n_random, seed=20261218):
    rng = random.Random(seed)
    out = [(e, a if a is not None else VALID_AFTER) for e, a in CURATED]
    out += [(random_expr(rng), random_after(rng)) for _ in range(n_random)]
    return out


def main():
    check = int(sys.argv[sys.argv.index("--check") + 1]) if "--check" in sys.argv else 0
    tests, disagreements = [], []
    for i, (expr, after) in enumerate(cases(60 + check)):
        ref, brute = outcome(reference.next_cron_time, expr, after), outcome(brute_force.next_cron_time, expr, after)
        if ref != brute:
            disagreements.append((expr, after, ref, brute))
        elif i < len(CURATED) + 60:
            tests.append({"args": [expr, after], **ref})
    if disagreements:
        for d in disagreements[:20]:
            print("DISAGREE", d)
        sys.exit(f"{len(disagreements)} disagreement(s): nothing written")
    (HERE / "hidden_tests.json").write_text(json.dumps(tests, indent=1, ensure_ascii=False) + "\n")
    print(f"wrote {len(tests)} hidden tests; reference and brute force agree on all "
          f"{len(CURATED) + 60 + check} cases")


if __name__ == "__main__":
    main()
