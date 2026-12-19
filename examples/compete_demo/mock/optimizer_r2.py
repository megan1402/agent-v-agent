def merge_intervals(intervals):
    merged = []
    last_end = -1
    for start, end in sorted(intervals):
        if start <= last_end:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
        last_end = merged[-1][1]
    return merged
