"""Test harness. Runs INSIDE the sandbox (Docker container or unsafe local subprocess).

Stdlib only, Python 3.12+. Two modes:

* ``supervise``: reads a nonce from stdin, runs every test in the tests file in a FRESH
  child interpreter, measures time and kills/limits children from the outside, and prints one
  nonce-framed JSON document with RAW outcomes. It never decides pass/fail.
* ``child``: runs exactly one call. Sends ``READY`` then one JSON line with the raw return value
  (or exception type/MRO/message) plus the post-call arguments over a private pipe. Candidate
  stdout/stderr go to capture files, never into the result channel.

Faking the channel can give a candidate no more than returning that value would: the host
judge applies the oracle to the raw data, and malformed or duplicated messages are treated as a
candidate failure ("corrupted result channel").
"""

from __future__ import annotations

import base64
import json
import os
import select
import signal
import subprocess
import sys
import time

READY = b"READY\n"
MAX_RESULT_BYTES = 8 * 1024 * 1024
CAPTURE_LIMIT = 4096
TAGS = ("__tuple__", "__set__", "__bytes_b64__", "__dict__", "__float__", "__unencodable__")

# --------------------------------------------------------------------------- value codec


def encode_value(value, _depth: int = 0):
    """Encode a Python value to tagged JSON. Unknown objects become ``__unencodable__``."""
    if _depth > 500:
        raise ValueError("value nested too deeply")
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return {"__float__": repr(value)}
        return value
    if isinstance(value, list):
        return [encode_value(v, _depth + 1) for v in value]
    if isinstance(value, tuple):
        return {"__tuple__": [encode_value(v, _depth + 1) for v in value]}
    if isinstance(value, (set, frozenset)):
        items = [encode_value(v, _depth + 1) for v in value]
        return {"__set__": sorted(items, key=lambda x: json.dumps(x, sort_keys=True))}
    if isinstance(value, (bytes, bytearray)):
        return {"__bytes_b64__": base64.b64encode(bytes(value)).decode()}
    if isinstance(value, dict):
        if all(isinstance(k, str) for k in value) and not any(k in TAGS for k in value):
            return {k: encode_value(v, _depth + 1) for k, v in value.items()}
        pairs = [[encode_value(k, _depth + 1), encode_value(v, _depth + 1)] for k, v in value.items()]
        return {"__dict__": sorted(pairs, key=lambda x: json.dumps(x, sort_keys=True))}
    return {"__unencodable__": _safe_repr(value), "type": type(value).__name__}


def decode_value(value):
    """Decode tagged JSON into Python values (tuples, sets, bytes, non-str-key dicts)."""
    if isinstance(value, list):
        return [decode_value(v) for v in value]
    if isinstance(value, dict):
        if len(value) == 1:
            (tag, inner), = value.items()
            if tag == "__tuple__":
                return tuple(decode_value(v) for v in inner)
            if tag == "__set__":
                return {_freeze(decode_value(v)) for v in inner}
            if tag == "__bytes_b64__":
                return base64.b64decode(inner)
            if tag == "__dict__":
                return {_freeze(decode_value(k)): decode_value(v) for k, v in inner}
            if tag == "__float__":
                return float(inner)
        if "__unencodable__" in value:
            raise ValueError("cannot decode an unencodable value")
        return {k: decode_value(v) for k, v in value.items()}
    return value


def _freeze(v):
    if isinstance(v, list):
        return tuple(_freeze(x) for x in v)
    return v


def _safe_repr(v, limit: int = 300) -> str:
    try:
        r = repr(v)
    except BaseException:  # noqa: BLE001 - candidate objects may raise anything
        r = "<unrepresentable>"
    return r[:limit]


def _safe_str(e, limit: int = 2000) -> str:
    try:
        s = str(e)
    except BaseException:  # noqa: BLE001
        s = "<unprintable exception message>"
    return s[:limit]


# --------------------------------------------------------------------------- child mode

_BLOCKED_PREFIXES = ("socket.", "ctypes.", "subprocess.", "os.exec", "os.spawn", "os.posix_spawn",
                     "os.fork", "os.forkpty", "os.system", "os.kill", "os.killpg", "pty.", "webbrowser.",
                     "urllib.", "http.", "ftplib.", "smtplib.", "telnetlib.", "nntplib.", "poplib.",
                     "imaplib.", "resource.setrlimit")
_PATH_EVENTS = {"os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.link",
                "os.symlink", "os.truncate", "os.utime", "shutil.rmtree", "shutil.move", "shutil.copyfile",
                "shutil.copytree", "shutil.chown", "os.removexattr", "os.setxattr", "os.chflags"}
_LIST_EVENTS = {"os.listdir", "os.scandir", "glob.glob"}
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def _install_guard(workdir: str, read_ok: list[str]) -> None:
    """Defense-in-depth audit hook. NOT a security boundary (see SECURITY.md)."""
    workdir = os.path.abspath(workdir)
    read_ok = [os.path.abspath(p) for p in read_ok]
    blocked_imports = {"ctypes", "_ctypes", "_posixsubprocess", "multiprocessing", "_multiprocessing"}

    def under(path: str, roots: list[str]) -> bool:
        return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)

    def to_path(p) -> str | None:
        if isinstance(p, int):
            return None
        try:
            p = os.fsdecode(p)
        except Exception:  # noqa: BLE001
            return None
        return os.path.normpath(os.path.join(workdir, p))

    def hook(event: str, args) -> None:
        if event == "open":
            path = to_path(args[0])
            if path is None:
                return
            mode = str(args[1] or "r")
            flags = args[2] or 0
            writing = any(c in mode for c in "wax+") or bool(flags & _WRITE_FLAGS)
            if writing:
                if not under(path, [workdir]):
                    raise PermissionError(f"sandbox: write outside work dir blocked: {path}")
            elif not under(path, [workdir] + read_ok):
                raise PermissionError(f"sandbox: read blocked: {path}")
            return
        if event == "import" and args and args[0] in blocked_imports:
            raise ImportError(f"sandbox: import of {args[0]} blocked")
        if event.startswith(_BLOCKED_PREFIXES):
            raise PermissionError(f"sandbox: {event} blocked")
        if event in _PATH_EVENTS:
            for a in args:
                if isinstance(a, (str, bytes, os.PathLike)):
                    path = to_path(a)
                    if path is not None and not under(path, [workdir]):
                        raise PermissionError(f"sandbox: {event} outside work dir blocked")
        if event in _LIST_EVENTS and args:
            path = to_path(args[0]) if args[0] is not None else workdir
            if path is not None and not under(path, [workdir] + read_ok):
                raise PermissionError(f"sandbox: listing {path} blocked")

    sys.addaudithook(hook)


def _set_limits(mem_mb: int, cpu_s: int) -> None:
    import resource

    limits = [
        ("RLIMIT_AS", mem_mb * 1024 * 1024),
        ("RLIMIT_CPU", cpu_s),
        ("RLIMIT_CORE", 0),
        ("RLIMIT_FSIZE", 8 * 1024 * 1024),
        ("RLIMIT_NOFILE", 64),
    ]
    if sys.platform.startswith("linux"):
        limits.append(("RLIMIT_NPROC", 0))
    for name, value in limits:
        res = getattr(resource, name, None)
        if res is None:
            continue
        try:
            resource.setrlimit(res, (value, value))
        except (ValueError, OSError):
            pass  # e.g. macOS refuses RLIMIT_AS; the supervisor polls RSS instead
    try:
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    except (AttributeError, ValueError):
        pass


def child_main() -> None:
    payload = json.loads(sys.stdin.buffer.read().decode())
    fd = int(payload["result_fd"])
    sys.dont_write_bytecode = True
    _set_limits(int(payload["mem_mb"]), int(payload["cpu_s"]))
    sys.setrecursionlimit(int(payload["recursion_limit"]))
    workdir = payload["workdir"]
    candidate = payload["candidate"]
    read_ok = sorted({sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix,
                      os.path.dirname(os.__file__), candidate, "/dev/null", "/dev/urandom",
                      "/usr/share/zoneinfo"})
    args = decode_value(payload["args"])
    kwargs = decode_value(payload["kwargs"])
    _install_guard(workdir, read_ok)
    result: dict
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location("candidate", candidate)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        fn = getattr(module, payload["function"])
    except BaseException as e:  # noqa: BLE001 - import failure is a candidate failure
        os.write(fd, READY)
        _emit(fd, _raised(e, note="candidate failed to load"), args, kwargs)
        os._exit(0)
    os.write(fd, READY)
    try:
        value = fn(*args, **kwargs)
        try:
            result = {"outcome": "returned", "value": encode_value(value)}
        except BaseException:  # noqa: BLE001
            result = {"outcome": "returned", "value": {"__unencodable__": _safe_repr(value)}}
    except BaseException as e:  # noqa: BLE001 - every candidate exception is data
        result = _raised(e)
    _emit(fd, result, args, kwargs)
    os._exit(0)


def _raised(e: BaseException, note: str = "") -> dict:
    return {"outcome": "raised", "exc_type": type(e).__name__,
            "exc_mro": [c.__name__ for c in type(e).__mro__], "message": _safe_str(e), "note": note}


def _emit(fd: int, result: dict, args, kwargs) -> None:
    for stream in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__):
        try:
            stream.flush()
        except BaseException:  # noqa: BLE001 - candidate may have replaced/closed streams
            pass
    try:
        result["post_args"] = encode_value(list(args))
        result["post_kwargs"] = encode_value(dict(kwargs))
    except BaseException:  # noqa: BLE001
        result["post_args"] = {"__unencodable__": "post-call args"}
        result["post_kwargs"] = {}
    data = (json.dumps(result) + "\n").encode()
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


# --------------------------------------------------------------------------- supervisor mode


def _rss_bytes(pid: int) -> int | None:
    """Resident set size of ``pid``, or None if unknown."""
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/statm") as f:
                return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            return None
    if sys.platform == "darwin":
        try:
            import ctypes

            lib = _libproc()
            buf = ctypes.create_string_buffer(96)
            if lib.proc_pidinfo(pid, 4, ctypes.c_uint64(0), buf, 96) == 96:
                return int.from_bytes(buf.raw[8:16], "little")
        except Exception:  # noqa: BLE001
            return None
    return None


_LIBPROC = None


def _libproc():
    global _LIBPROC
    if _LIBPROC is None:
        import ctypes

        _LIBPROC = ctypes.CDLL("/usr/lib/libproc.dylib")
    return _LIBPROC


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def run_one(cfg: dict, test: dict, index: int) -> dict:
    """Run one test in a fresh child and return its raw outcome (no pass/fail)."""
    workdir = os.path.join(cfg["workdir"], f"t{index}")
    os.makedirs(workdir, exist_ok=True)
    out_path, err_path = os.path.join(workdir, ".stdout"), os.path.join(workdir, ".stderr")
    r, w = os.pipe()
    timeout_s = cfg["timeout_ms"] / 1000.0
    payload = {
        "result_fd": w, "mem_mb": cfg["mem_mb"], "cpu_s": int(timeout_s + cfg["startup_ms"] / 1000.0) + 1,
        "recursion_limit": cfg["recursion_limit"], "workdir": workdir, "candidate": cfg["candidate"],
        "function": cfg["function"], "args": test.get("args", []), "kwargs": test.get("kwargs", {}),
    }
    out_f, err_f = open(out_path, "wb"), open(err_path, "wb")
    env = {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0", "PATH": "/usr/bin:/bin"}
    proc = subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", os.path.abspath(__file__), "child"],
        stdin=subprocess.PIPE, stdout=out_f, stderr=err_f, pass_fds=(w,), cwd=workdir, env=env,
        start_new_session=True, close_fds=True,
    )
    os.close(w)
    out_f.close()
    err_f.close()
    try:
        proc.stdin.write(json.dumps(payload).encode())
        proc.stdin.close()
    except OSError:
        pass
    buf = b""
    t_start = time.monotonic()
    t_ready = t_end = None
    deadline = t_start + cfg["startup_ms"] / 1000.0
    outcome = None
    limit_bytes = cfg["mem_mb"] * 1024 * 1024
    eof = False
    while not eof:
        now = time.monotonic()
        if now > deadline:
            outcome = "timeout"
            break
        rss = _rss_bytes(proc.pid)
        if rss is not None and rss > limit_bytes:
            outcome = "memory"
            break
        ready, _, _ = select.select([r], [], [], min(0.01, max(0.0, deadline - now)))
        if not ready:
            continue
        chunk = os.read(r, 65536)
        if not chunk:
            eof = True
            t_end = t_end or time.monotonic()
            break
        buf += chunk
        if t_ready is None and buf.startswith(READY):
            t_ready = time.monotonic()
            deadline = t_ready + timeout_s
        if t_ready is not None and buf.count(b"\n") >= 2 and t_end is None:
            t_end = time.monotonic()
        if len(buf) > MAX_RESULT_BYTES:
            outcome = "too_large"
            break
    os.close(r)
    if outcome is not None:
        _kill_group(proc)
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        proc.wait()
    _kill_group(proc)  # reap anything left in the session
    raw = _classify(outcome, buf, proc.returncode, t_ready, t_end)
    raw["test_id"] = test["id"]
    raw["stdout"] = _read_capture(out_path)
    raw["stderr"] = _read_capture(err_path)
    return raw


def _classify(outcome, buf: bytes, returncode: int, t_ready, t_end) -> dict:
    duration = None if (t_ready is None or t_end is None) else (t_end - t_ready) * 1000.0
    if outcome == "timeout":
        phase = "during the call" if t_ready is not None else "before the call started"
        return {"outcome": "timeout", "note": f"killed by supervisor: time limit exceeded {phase}",
                "duration_ms": None}
    if outcome == "memory":
        return {"outcome": "resource_limit", "note": "killed by supervisor: memory limit exceeded",
                "duration_ms": None}
    if outcome == "too_large":
        return {"outcome": "corrupted", "note": "corrupted result channel: result too large",
                "duration_ms": None}
    lines = buf.split(b"\n")
    if len(lines) == 3 and lines[0] + b"\n" == READY and lines[2] == b"":
        try:
            msg = json.loads(lines[1].decode())
        except (ValueError, UnicodeDecodeError):
            msg = None
        if isinstance(msg, dict) and msg.get("outcome") in ("returned", "raised"):
            msg["duration_ms"] = duration
            return msg
    if returncode is not None and returncode < 0:
        sig = -returncode
        if sig in (signal.SIGSEGV, signal.SIGBUS, getattr(signal, "SIGXCPU", -1)):
            return {"outcome": "resource_limit", "duration_ms": None,
                    "note": f"child killed by signal {sig} (stack/CPU limit)"}
        return {"outcome": "corrupted", "duration_ms": None,
                "note": f"corrupted result channel: child killed by signal {sig}"}
    detail = "no result" if not buf else "malformed or duplicated result"
    return {"outcome": "corrupted", "duration_ms": None,
            "note": f"corrupted result channel: {detail} (exit code {returncode})"}


def _read_capture(path: str) -> str:
    try:
        with open(path, "rb") as f:
            data = f.read(CAPTURE_LIMIT + 1)
    except OSError:
        return ""
    text = data[:CAPTURE_LIMIT].decode("utf-8", "replace")
    return text + ("\n...[truncated]" if len(data) > CAPTURE_LIMIT else "")


def supervise_main(argv: list[str]) -> None:
    cfg = json.loads(argv[0]) if argv else {}
    nonce = sys.stdin.readline().strip()
    with open(cfg["tests"]) as f:
        tests = json.load(f)
    results = [run_one(cfg, t, i) for i, t in enumerate(tests)]
    doc = json.dumps({"results": results})
    sys.stdout.write(f"\n<<AVA-BEGIN {nonce}>>\n{doc}\n<<AVA-END {nonce}>>\n")
    sys.stdout.flush()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "child":
        child_main()
    elif len(sys.argv) >= 2 and sys.argv[1] == "supervise":
        supervise_main(sys.argv[2:])
    else:
        sys.stderr.write("usage: harness.py supervise CONFIG_JSON | child\n")
        sys.exit(2)
