def merge_intervals(intervals):
    result = []
    for iv in sorted(intervals, key=lambda iv: iv[0]):
        if result and iv[0] <= result[-1][1]:
            result[-1][1] = max(result[-1][1], iv[1])
        else:
            result.append(list(iv))
    return result
