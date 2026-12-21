# Agent v Agent (AVA)

**Adversarial multi-agent coding with execution-verified results.**

[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)

AVA makes AI models compete to write a Python function. Each model writes its own implementation, then writes tests
designed to break the others. AVA checks every test against the requirements, runs it in an isolated Docker container,
and gives each model the verified failures in its own code to fix.

The winner is ranked on execution results, not on a model's opinion of the code. Use AVA inside GitHub Copilot Chat
through MCP, or from the command line.

## See it work

In the bundled demo, one player's `merge_intervals` passes the task's own examples but loses data when one interval
contains another. A rival finds it in round 1:

```text
skeptic attacked builder-r0
  merge_intervals([[1, 10], [2, 3]])  expected [[1, 10]]  observed [[1, 3]]

builder-r0 → builder-r1   adopted: fixes 1 verified failure, no regressions
skeptic-r0 → skeptic-r1   rejected: breaks 3 tests that skeptic-r0 passes
```

After three rounds, AVA ranks the final versions on all the accepted tests:

| Rank | Version | Tests passed | Regressions |
|---|---|---|---|
| 1 | `builder-r1` | 20 / 20 | 0 |
| 2 | `skeptic-r2` | 20 / 20 | 1 |
| 3 | `optimizer-r2` | 19 / 20 | 0 |

This is condensed from a real run of the free demo. The players and their bugs are scripted, so it shows the mechanism,
not model quality. The tests really do run in Docker.

## Why AVA?

- **Adversarial testing.** Rivals read each other's code and look for inputs that break it.
- **Results come from execution.** No model picks the winner of a competition.
- **Independent ownership.** Each agent revises only its own code and never sees a rival's while doing so.
- **Regression protection.** By default, a revision that breaks a passing test is not adopted.
- **Any mix of models.** Anthropic, DeepSeek, Gemini, Groq and other OpenAI-compatible APIs.
- **Full history.** Every version, attack, verdict and revision is recorded.
- **Spending limits.** Each run has a cost and token budget, split equally between competitors.

## How a competition works

```mermaid
flowchart TD
    A[Each agent writes its own code and tests] --> B[Agents attack rivals' current versions]
    B --> C[Run the tests in Docker]
    C --> D[Check each test against the requirements]
    D --> E{Stop?}
    E -- No --> F[Each agent revises only its own code]
    F --> G[Re-run all the tests and reject regressions]
    G --> B
    E -- Yes --> H[Rank by execution results]
```

A test counts only if it survives validation, and every accepted test stays in the suite for later rounds. Agents never
edit each other's code. See [how competitions work](docs/features/compete.md) for validation, ranking and stop rules.

## Quick start: GitHub Copilot

You need macOS or Linux, Python 3.12+, Docker running, and VS Code with GitHub Copilot. The demo needs no API keys.

1. Clone and install. Everything goes into a local `.venv`.

   ```bash
   git clone https://github.com/megan1402/agent-v-agent.git
   cd agent-v-agent
   ./scripts/bootstrap.sh
   ```

2. Open the folder in VS Code. From the Command Palette, run **MCP: List Servers**, then **ava**, then **Start Server**.
3. Open Copilot Chat in **Agent** mode and send:

   ```text
   Use ava_compete with mock=true, task_dir "examples/compete_demo" and models builder, skeptic and optimizer.
   Wait for it to finish, then show me the result.
   ```

4. Then try the question-answering workflow, which runs no code:

   ```text
   Use ava_ask with mock=true and request "demo". Wait for it to finish, then show me the result.
   ```

With `mock=true`, AVA replays recorded answers, whatever you ask. Real models need [your own API keys](#use-real-models)
and one setting change: see the [Copilot guide](docs/copilot-integration.md).

## Quick start: command line

```bash
# Free demo, in Docker
./ava compete examples/compete_demo --mock --agents builder,skeptic,optimizer
./ava history <run-id> --code

# Real models: needs API keys and costs money, here at most $1.00
./ava compete --request "Return the n-th Fibonacci number, with fib(0) = 0. Raise ValueError if n is negative." \
  --signature "def fib(n: int) -> int" --budget 1.00

# Other workflows, also with real models
./ava build "parse durations like 1h30m into seconds" -o durations.py
./ava hunt path/to/module.py --function my_func
```

The [CLI reference](docs/cli-reference.md) lists every command, option and exit code.

## What AVA can do

| Workflow | What it does | Runs code? | Where |
|---|---|---|---|
| [**Compete**](docs/features/compete.md) | Models write, attack and revise rival implementations | Yes | Copilot, CLI |
| [**Ask**](docs/features/ask.md) | Models answer, critique each other anonymously and revise; a judge model writes the final answer | No | Copilot, CLI |
| [**Hunt**](docs/features/hunt.md) | Agents try to prove bugs in a function you already have | Yes | CLI |
| [**Build**](docs/features/build.md) | Turns a plain-language request into one tested function | Yes | CLI |
| [**Benchmark**](docs/research/methodology.md) | Compares single-agent and multi-agent setups on held-out tests | Yes | CLI |

Build and the benchmark's "full pipeline" use an older workflow that merges candidates with a synthesizer model. It is
separate from the competition: see [architecture](docs/architecture.md#two-code-workflows).

## Use real models

Put your keys in the environment or in a git-ignored `.env` file:

```bash
DEEPSEEK_API_KEY=...   # default competitor, plus the judge (always needed with the default setup)
GEMINI_API_KEY=...     # default competitor
```

Models, providers and prices live in [`ava.toml`](ava.toml). Groq and Anthropic models are configured there too, each
with its own key. Check the model IDs and prices before spending money.

Command-line runs are capped at $2.00 by default. Copilot jobs must state a budget, up to $1.00 unless you raise the
limit, and the server starts in mock-only mode. Budgets use the prices in `ava.toml`, so your real bill may differ. See
[configuration](docs/configuration.md).

## The research question

> Does adversarial multi-agent coding produce more reliable implementations than single-agent coding under equivalent
> token budgets?

**There is no answer yet.** The benchmark compares one-shot generation, self-repair, multi-agent selection and an
adversarial pipeline. It scores them on tests the agents never see, at matched token budgets.

- **Pilot, inconclusive:** on five easy tasks, every setup that ran passed every task.
- **Known gap:** the benchmark measures the older synthesis pipeline, not yet the `ava compete` loop.

See the [methodology](docs/research/methodology.md) and [results so far](docs/research/results.md).

## Security and limitations

- Generated code runs in Docker with no network, a read-only filesystem and no API keys. If Docker is missing, AVA
  refuses to run code. Docker is still not a strong boundary against a determined attacker.
- `--unsafe-local` runs generated code directly on your machine. It is not a sandbox.
- Your request, context and code go to the providers you configure. Leave out anything confidential.
- Passing every test is evidence, not proof. A model decides whether many of the tests are valid, and it can be wrong.
- Compete, build and hunt each work on one Python function at a time, standard library only.

Read [SECURITY.md](SECURITY.md) for the full threat model.

## Documentation

- **Use it:** [Copilot guide](docs/copilot-integration.md) · [CLI reference](docs/cli-reference.md) ·
  [Configuration](docs/configuration.md) · [Troubleshooting](docs/troubleshooting.md)
- **Extend it:** [Creating tasks](docs/guides/creating-tasks.md) · [Adding models and providers](docs/guides/adding-providers.md) ·
  [Contributing](CONTRIBUTING.md)
- **Understand it:** [Architecture](docs/architecture.md) · [Design decisions](DECISIONS.md) ·
  [Research methodology](docs/research/methodology.md)

## Licence

[MIT](LICENSE)
