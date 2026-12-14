def merge_intervals(intervals: list[list[int]]) -> list[list[int]]:
    """Merge overlapping/touching closed intervals without mutating the input."""
    merged: list[list[int]] = []
    for start, end in sorted(intervals, key=lambda iv: (iv[0], iv[1])):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged
