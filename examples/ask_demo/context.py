# users.py
_cache = {}


def get_user(uid):
    if uid not in _cache:
        _cache[uid] = fetch_user(uid)  # slow network call
    return _cache[uid]
