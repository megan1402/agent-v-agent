def merge_intervals(intervals: list[list[int]]) -> list[list[int]]:
    ordered = sorted((list(iv) for iv in intervals), key=lambda iv: iv[0])
    merged: list[list[int]] = []
    for start, end in ordered:
        if merged and start < merged[-1][1]:  # BUG: touching intervals are not merged
            merged[-1][1] = end  # BUG: should be max(...) for nested intervals
        else:
            merged.append([start, end])
    return merged
