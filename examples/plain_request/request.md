Write a function that parses a compact duration string such as "1h30m" and returns the total number of seconds.

A duration is a sequence of components. Each component is a non-negative integer written in decimal
digits, immediately followed by a unit letter: "h" (hours), "m" (minutes) or "s" (seconds).
Components appear in the order h, m, s, and each unit appears at most once.
Strings that do not follow this format are invalid and raise ValueError.

>>> parse_duration("1h30m")
5400
>>> parse_duration("45s")
45
