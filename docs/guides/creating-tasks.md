# Creating tasks

A task folder describes one function precisely enough to test. Use it with `ava compete` or `ava run`. For a quick
one-off, `ava compete --request` needs no folder.

Create `examples/<name>/task.toml`:

```toml
task_id = "clamp"
title = "Clamp a number to a range"
function_name = "clamp"
signature = "def clamp(x: int, low: int, high: int) -> int"   # must start with "def <function_name>("
description = """
Return x limited to the closed range [low, high]. Raise ValueError if low > high.
"""
input_requirements = "x, low and high are ints."
output_requirements = "An int."
constraints = ["Use only the Python standard library."]

[[trusted_tests]]
args = [5, 0, 3]
expect = 3

[[trusted_tests]]
args = [1, 3, 0]
raises = "ValueError"
```

Then run `./ava compete examples/clamp --budget 0.50`. This uses real models and costs money.

## Writing a good task

- **Settle the edge cases.** Say what happens for empty, invalid and extreme inputs. Tests on anything you leave open
  are excluded as ambiguous.
- **Add 3 to 6 trusted tests.** They always count. If one contradicts the description, AVA flags it.

Each trusted test needs `args` and/or `kwargs`, plus one of these:

| Field | Passes when |
|---|---|
| `expect = value` | The result equals the value. Types must match too |
| `raises = "ValueError"` | That exception is raised |
| `checker = true` | The task's `output_checker` accepts the result |
| `property = "no_mutation"` | The arguments are unchanged after the call |
| `property = "max_time_ms"`, `param = 500` | The call finishes in time |

## Optional fields

```toml
float_tolerance = 1e-9        # top-level: must come before any [table]

# Return False for inputs outside the specification
input_validator = '''
def validator(input):         # {"args": [...], "kwargs": {...}}
    return len(input["args"]) == 3
'''

# When several outputs are acceptable
output_checker = '''
def checker(input, output):
    return isinstance(output, int)
'''

[performance]
max_ms_per_call = 1000
```

`input_validator` and `output_checker` run **on your machine, outside the sandbox**. Only run task files you trust.

## Examples to copy

- `examples/compete_demo`: validator and a mutation check, with a full mock competition.
- `examples/parse_duration`: deliberately leaves questions open.
- `examples/next_cron_time`: a harder task for real models, with hidden tests.

To make a task playable with `--mock`, add recorded answers: see
[mock fixtures](../../CONTRIBUTING.md#mock-fixtures).
