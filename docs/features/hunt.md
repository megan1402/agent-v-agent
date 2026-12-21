# Hunt

`ava hunt` looks for bugs in a Python function you already have. Agents write tests to prove it wrong, and AVA checks and
runs every claim. It is available from the command line only. It is kept and tested, but it is not the focus of current
development.

```bash
./ava hunt path/to/module.py --function my_func
./ava hunt path/to/module.py -f my_func --spec notes.md --repair   # extra requirements, and propose a fix
./ava repro <run-id>                                               # after you change the code: what is fixed?

# Free demo
./ava hunt examples/bughunt/durations.py --mock --non-interactive --repair
```

## How it works

1. **Requirements** come from the docstring, its `>>>` examples (which become trusted tests) and any `--spec` files.
   The code is never treated as its own specification.
2. **Tests** come from two sources: black-box tests written without seeing the code, and attacks written after reading
   the whole module.
3. **Validation** uses the same layers as a [competition](compete.md#which-tests-count). In a hunt, every accepted
   generated test that your code fails also gets an independent cross-check.
4. **Reproduction.** Each failure runs again in a fresh sandbox, to catch flaky results.

With no docstring, almost every claim can only become a question for you.

## Findings

| Category | Meaning |
|---|---|
| Confirmed bug | See below |
| Potential bug | Fails an accepted test, but a condition for "confirmed" is missing. The finding says which |
| Performance concern | Timeout or resource limit on a valid input |
| Specification ambiguity | Wrong only under a requirement you never wrote down |
| Unverified | The failure did not reproduce consistently |
| Invalid | The claim did not hold up. The reason is recorded |
| Security concern | Reserved. Not detected yet |

A bug is **confirmed** if your code fails a docstring example or a requirement you confirmed when asked. Otherwise, all of
these must hold:

- the adjudicator accepted the test with high confidence;
- an independent cross-check agreed;
- the requirement is quoted from your documentation, or derived from clauses quoted from it;
- the failure reproduced.

## Repairs

With `--repair`, the synthesizer model proposes a fix, with up to three attempts. AVA accepts it only if it fixes at
least one failing test and breaks nothing that passed. Repairs are re-tested but not attacked again.

Your file is never modified. An accepted repair is written to `repaired.py` and `repair.diff` in the run folder.

## Output

- `findings.json`: machine-readable findings (format `ava-findings/1`).
- `report.md`: the readable report.
- `repro_test.py`: the same checks as a test file. It runs your code **on your machine, outside the sandbox**.

`ava repro` re-runs the findings in the sandbox against the current file, against `--file other.py`, or against the
accepted repair with `--repaired`. It exits with 0 when everything is fixed.

## Limits

One top-level, non-async function, in a module of at most 200 KB that imports only the standard library. Arguments must
be expressible as JSON. The module's source is sent to the providers you use.
