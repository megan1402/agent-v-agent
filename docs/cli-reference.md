# CLI reference

Run commands from the repository root with `./ava`. The first run creates `.venv` and installs dependencies. Add
`--help` to any command for its options.

Generated code runs in Docker unless you pass `--unsafe-local`, which is **not a sandbox**.

## Commands

| Command | Purpose |
|---|---|
| [`compete`](#compete) | Run an adversarial competition |
| [`history <run-id>`](#history) | Show a competition round by round |
| [`ask`](#ask) | Get one answer from several models |
| [`build`](#build) | Build a function from a plain request |
| [`hunt <file>`](#hunt) | Look for bugs in an existing function |
| [`repro <run-id>`](#repro) | Re-check a hunt's findings |
| [`run <task>`](#run) | Run the synthesis pipeline on a task folder |
| [`bench <config>`](#bench) | Run the research benchmark |
| `clarify <run-id>` | Answer a paused run's questions. Add `--answer q1=2 --answer q2="free text"` to skip the prompts |
| `resume <run-id>` | Continue after questions, Ctrl-C or a crash |
| `show <run-id>` | Show a run's report. `--no-code` hides the code |
| `list` | List runs, newest first |

Except for `ask`, a run stopped with Ctrl-C can be resumed. A finished run cannot, and that includes one that ran out of
budget.

## Common options

| Option | Commands | Meaning |
|---|---|---|
| `--mock` | all that call models | Replay recorded answers. Free |
| `--mock-dir DIR` | `compete`, `ask`, `build`, `hunt` | Where the recorded answers are. Required for mock `ask` and `build` |
| `--agents a,b` | `compete`, `ask`, `build`, `hunt`, `run` | Models to use, by name. `hunt` needs at least one, the others two |
| `--budget USD` | all that call models | Most the run may cost. For `bench`, a cap per run |
| `--unsafe-local` | all that execute code | Run generated code directly on your machine |
| `--non-interactive` | `run`, `build`, `hunt` | Never pause. Unclear tests are left out |

## compete

```bash
./ava compete <task-folder> [options]
./ava compete --request "..." --signature "def f(x: int) -> int" [options]
```

| Option | Meaning |
|---|---|
| `--request TEXT`, `--request-file FILE` | Requirements in plain words, instead of a task folder |
| `--signature TEXT` | The exact function header. Required with a request |
| `--rounds N` | Attack rounds, 1–10 (default 3) |
| `--patience N` | Stop after N revision phases without a fix, 1–10 (default 2) |
| `--regression-policy reject\|accept` | Whether a revision may break a passing test (default `reject`) |
| `--same-model provider:model` | Every agent runs this model |

See [Compete](features/compete.md).

## history

`./ava history <run-id> [--code]`. `--code` adds every version and the diff of each revision. The output is also saved as
`history.md` in the run folder.

## ask

```bash
./ava ask "question" [options]
./ava ask --from question.md --context-file code.py [options]
```

| Option | Meaning |
|---|---|
| `--from FILE`, `-r` | Read the request from a file |
| `--context-file FILE`, `-c` | Text given to every model. Repeatable |
| `--rounds N` | Critique rounds, 0–3 (default 1) |
| `--estimate` | Print the most it can cost, without calling a model |

See [Ask](features/ask.md).

## build

```bash
./ava build "request" [options]
./ava build --from request.md -o src/name.py [options]
```

| Option | Meaning |
|---|---|
| `--from FILE`, `-r` | Read the request from a file |
| `--output FILE`, `-o` | Also write the code here, if it passes every mandatory test |
| `--force` | Allow `--output` to replace an existing file |
| `--function NAME`, `-f` | Function name to use |
| `--signature TEXT` | Exact header. Skips the interface draft |

See [Build](features/build.md).

## hunt

| Option | Meaning |
|---|---|
| `--function NAME`, `-f` | Function to check. Needed if the file has several public functions |
| `--spec FILE` | Extra requirements. Repeatable |
| `--repair` | Also propose a fix. Your file is never changed |

See [Hunt](features/hunt.md).

## repro

`./ava repro <run-id>` checks the file as it is now. Use `--file FILE` for another file or `--repaired` for the accepted
repair. It makes no model calls.

## run

`./ava run <task-folder>` runs the [synthesis pipeline](architecture.md#synthesis-pipeline) on a
[task folder](guides/creating-tasks.md). It takes only common options.

## bench

| Option | Meaning |
|---|---|
| `<config>` | `B1`–`B4`, `C1`–`C4`, `B`, `C`, `all` or a comma-separated list |
| `--tasks N` | Number of tasks (default 30) |
| `--repeats N` | Repeats per configuration (default 3) |
| `--dataset FILE` | Another copy of the dataset |
| `--max-total USD` | Hard limit for the whole benchmark |
| `--confirm-spend` | Required for real models |

See [research methodology](research/methodology.md).

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Done. The result passes every mandatory test. For `repro`, everything is fixed |
| 1 | Done, with failures. Also: a competition with incomplete rounds, a hunt that found problems, an `ask` with failed calls |
| 2 | Failed or refused, for example for a bad option, a missing key or no Docker |
| 3 | Waiting for your answers |
| 4 | Budget exhausted |
| 130 | Cancelled |
