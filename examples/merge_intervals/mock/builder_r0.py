def merge_intervals(intervals: list[list[int]]) -> list[list[int]]:
    intervals.sort(key=lambda iv: iv[0])  # BUG: mutates the caller's list
    merged: list[list[int]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = end  # BUG: should be max(...) for nested intervals
        else:
            merged.append([start, end])
    return merged
