# Security model

## Threat model

Candidate code is written by an LLM. We assume it is **buggy and occasionally destructive**, not
written by a skilled attacker. The execution layer protects against:

| Threat | Docker runner | Unsafe local runner (`--unsafe-local`) |
|---|---|---|
| Infinite loops | per-test timeout enforced by the supervisor (kills the child's process group) + host wall timeout → `docker kill` | per-test timeout + host wall timeout |
| Memory bombs | `RLIMIT_AS` in the child, supervisor RSS polling, container `--memory 256m --memory-swap 256m` | supervisor RSS polling (macOS ignores `RLIMIT_AS`) |
| Fork bombs | `--pids-limit 64`, `RLIMIT_NPROC=0` in the child (Linux), audit hook blocks `os.fork`/`subprocess` | audit hook blocks fork/exec/spawn only |
| Filesystem writes/deletes | `--read-only` root, 16 MB `/tmp` tmpfs, read-only mounts, audit hook | audit hook only (writes allowed only in a per-test temp dir) |
| Network calls | `--network none` + audit hook | audit hook only |
| Reading secrets / env / home | nothing mounted except harness, candidate and test *inputs*; empty environment; audit hook restricts reads | empty environment; audit hook restricts reads to the Python install, the candidate file and the per-test temp dir |
| Hogging the host | `--cpus 1`, memory/pids limits, bounded concurrency (semaphore, default 4) | bounded concurrency, `RLIMIT_CPU` |
| Faking test results | see "Result trust boundary" | same |

**Docker is NOT a boundary against a determined attacker.** On macOS, Docker runs containers
inside a Linux VM, which adds a layer, but container escapes and VM escapes exist. Running
*untrusted third-party tasks* (where a human adversary might write the task or steer the model)
would need gVisor, Firecracker, or a throwaway VM per run.

**The unsafe local runner is NOT a sandbox.** It runs candidate code as your user. It exists for
deterministic mock fixtures and code you have reviewed. It only runs when `--unsafe-local` is
passed, prints a red warning, and is never an automatic fallback: without Docker and without the
flag, `ava` refuses to execute anything and explains both options.

## Result trust boundary

* Inside the sandbox, `harness.py supervise` runs **each test in a fresh child interpreter**
  (`python -I -S -B`), so no state is shared between tests.
* The child sends back **raw data only** — the encoded return value, or exception type + MRO
  names + message, plus the post-call arguments (for mutation checks) — over a private pipe,
  framed as `READY\n<json>\n`. Candidate stdout/stderr go to capture files.
* The supervisor measures duration (from `READY` to the result), and detects timeouts, kills,
  signals and memory overruns itself, from outside the child.
* The supervisor's report to the host is framed with a random per-batch **nonce** that the host
  sends over the supervisor's stdin; it is never in argv, env or any file the child can read.
  Output without exactly one correctly-nonced frame is an infra error.
* **Pass/fail is decided on the host** by `execution/judge.py`, which never imports candidate code.
  It applies the oracle (exact / raises / property / checker) to raw data. The checker is the
  task's *trusted* `output_checker`, written by the task author.
* A missing, malformed or duplicated child message is a **candidate failure**
  (`unexpected_exception`, note "corrupted result channel"), not an infra error.

Consequence: a candidate that forges a message on the result pipe can achieve at most what
returning that value would have achieved (if it forges and then exits, the forged value is judged
exactly as a return value; if it forges and returns, the channel is corrupted and it fails).

## Benchmark

- Dataset reference solutions are executed through the same runner as candidates (Docker by default), never
  imported into the ava process.
- The dataset file is read only by `ava.bench.heldout`; agents never receive hidden inputs or reference code.
- A real-API benchmark refuses to start without `--confirm-spend` and prints the worst-case total first.

## Known limitations

* The audit hook (`sys.addaudithook`) is defense in depth, not isolation: native extensions or
  interpreter-internals tricks can bypass it. `ctypes`/`_ctypes` imports are blocked to make the
  obvious bypass harder. Path checks use normalized, not symlink-resolved, paths.
* Candidates can forge the post-call arguments used by the `no_mutation` property (equivalent to
  restoring the arguments before returning).
* Timing (`max_time_ms`) is wall-clock measured by the supervisor and includes pipe latency and
  host noise; Docker on macOS adds VM jitter.
* Memory limiting on macOS (local runner) is by RSS polling every ~10 ms; a very fast allocation
  can overshoot the limit briefly.
* The local runner cannot cap process counts on macOS; fork/spawn are blocked only by the audit
  hook. The fork-bomb test is therefore Docker-only.
* The trusted `input_validator` / `output_checker` run in the host process. They are part of the
  task definition: only run tasks whose TOML you trust.
* Provider API keys (DeepSeek, Gemini, Groq, Anthropic) are read from the environment or the
  git-ignored `.env`, sent only to that provider's configured `https://` base URL (plain http is
  refused), and never written to run folders or error messages.
* Task descriptions, generated code and test results are sent to every provider a role uses. Don't
  put confidential code in a task unless you accept those providers' data policies.
* No API key is ever passed to the sandbox (the container receives no environment
  variables; the local supervisor gets a minimal fixed environment).

## Bug hunt (`ava hunt`)

* The hunted module is executed only inside the sandbox (Docker by default), exactly like generated code:
  it is treated as untrusted, never imported into the ava process. The file is parsed with `ast` on the
  host, never executed there.
* The function's whole module (source and docstring) is sent to the providers of the agent roles (attack
  prompts show the code); the adjudicator receives only the docstring-derived specification and the
  test inputs. The CLI prints which providers will receive it before a real run.
* Prompt injection: comments or strings in the hunted code can try to steer the attacking agents. That
  can only produce tests, and every test still goes through the deterministic checks, the blinded
  adjudicator (which never sees the code) and execution. The docstring is the requirements source by
  design, so text in it is treated as the developer's requirements.
* `repro_test.py` runs your function **on your machine, outside the sandbox**, with the inputs shown in the
  file (it says so at the top). Read it before running it if the inputs matter to you.
* The original file is never written. A repair goes to `repaired.py` / `repair.diff` in the run folder.
