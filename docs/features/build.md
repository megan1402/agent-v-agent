# Build

`ava build` turns a plain-language request into one tested Python function. It is available from the command line only.

```bash
./ava build "parse durations like 1h30m into seconds" -o durations.py
./ava build --from request.md -o src/durations.py

# Free demo
./ava build --from examples/plain_request/request.md --mock --mock-dir examples/parse_duration/mock \
  --non-interactive -o /tmp/durations.py
```

## How it works

1. **Interface.** One agent drafts the function name, signature and input/output notes. AVA prints the draft and labels
   it as its own choice. Use `--function` to fix the name, or `--signature` to skip the draft.
2. **Specification.** Your request is used word for word. Any `>>>` examples in it become trusted tests.
3. **Pipeline.** The [synthesis pipeline](../architecture.md#synthesis-pipeline) runs: competing solutions, one attack
   round, validation, synthesis, then up to three repairs. This is not the round-by-round competition.
4. **Questions.** If your request leaves something open, AVA pauses and asks. Answer with `./ava clarify <run-id>`, then
   `./ava resume <run-id>`. With `--non-interactive`, unclear tests are left out instead.

Inputs that do not match the declared parameter types are outside the specification, so no test can demand a particular
behaviour for them.

## Output

- The best code is saved as `solution.py` in the run folder.
- `-o file.py` also writes it to your project, but only if it passed every mandatory test.
- An existing file is never replaced unless you pass `--force`.

## Limits

One standard-library function per build. Classes, several functions and editing existing files are not supported. For a
competition from a plain request, use [`ava compete --request`](compete.md#start-one).
