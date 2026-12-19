def merge_intervals(intervals):
    ends = {}
    for start, end in intervals:
        ends[start] = end
    merged = []
    for start in sorted(ends):
        end = ends[start]
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged
