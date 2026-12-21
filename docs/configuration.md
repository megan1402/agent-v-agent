# Configuration

Settings live in [`ava.toml`](../ava.toml) at the repository root. API keys go in the environment or a git-ignored
`.env` file, never in `ava.toml`.

## Models and keys

Use these names with `--agents`, or as `models` in Copilot:

| Name | Model | Key |
|---|---|---|
| `deepseek` (default) | DeepSeek Flash | `DEEPSEEK_API_KEY` |
| `gemini` (default) | Gemini 3.8 Flash | `GEMINI_API_KEY` |
| `gpt_oss` | GPT-OSS 120B, through Groq | `GROQ_API_KEY` |
| `gpt_oss_small` | GPT-OSS 20B, through Groq | `GROQ_API_KEY` |
| `claude` | Claude Haiku 5.5 | `ANTHROPIC_API_KEY` |

Two service roles are separate from the competitors:

- `[adjudicator]` checks tests and acts as the judge in `ask`. Default: DeepSeek V4 Pro.
- `[synthesizer]` merges and repairs code in `run`, `build` and `hunt --repair`. Default: DeepSeek Flash.

With the defaults, `DEEPSEEK_API_KEY` is therefore always needed. A key is needed only for the models a run uses.
To add a model, see [adding models and providers](guides/adding-providers.md).

With `--mock`, the players are `builder`, `skeptic` and `optimizer` instead. Their answers are recorded, so they are not
real models. Without `--agents`, a mock run uses only the first two.

## Before spending money

1. Check the model IDs and prices in `ava.toml`. Prices change, and the Groq ones come from third-party trackers. A model
   with no price is refused.
2. Set a budget with `--budget`.
3. Start the run. AVA first sends each model one tiny call, so a wrong key fails early.

## Budgets and cost figures

| Where | Default limit |
|---|---|
| CLI, per run | $2.00 (`max_cost_usd`) and 1,500,000 tokens (`max_total_tokens`) |
| MCP, per job | No default: every real job must state `budget_usd`, up to $1.00 (`AVA_MCP_MAX_BUDGET_USD`) |
| Benchmark | `--budget` per run, `--max-total` for everything |

| Figure in reports | Meaning |
|---|---|
| Estimated/reserved | The sum of the worst cases set aside before each call. Usually far above the real cost |
| Usage-reported | Reported token counts × the prices in `ava.toml`. Budgets use this |
| Unconfirmed | Calls that failed after they may have been processed. Charged at worst case, and counted against the budget |
| Estimated bill | As above, but $0 for a provider marked `free_tier = true` |

None of these is your actual bill. Check your provider's console. **Mock runs cost nothing**: the amounts they show come
from made-up prices, so that budget handling can be tested.

## Main settings

| Section | Setting | Default | Meaning |
|---|---|---|---|
| `[run]` | `default_agents` | `["deepseek", "gemini"]` | Models used when you name none |
| | `concurrency` | 4 | Parallel model calls, and parallel sandbox runs |
| `[budget]` | `max_repair_iterations` | 3 | Repairs in `run`, `build` and `hunt` |
| `[competition]` | `max_rounds` | 3 | Attack rounds |
| | `patience` | 2 | Revision phases without a fix before stopping |
| | `regression_policy` | `"reject"` | Or `"accept"` |
| | `agent_share` | 0.7 | Part of the budget split between competitors |
| `[competition.attack]` | `max_tokens`, `effort`, `max_tests` | 12000, `"low"`, 5 | Limits per attack. `solve`, `blackbox` and `revise` accept the same table |
| `[execution]` | `timeout_ms`, `mem_mb`, `recursion_limit` | 2000, 192, 3000 | Limits per test |

`effort` is sent only to providers marked `supports_effort`.

## Environment variables

| Variable | Effect |
|---|---|
| `AVA_MODEL` | Model ID for every role. Each role keeps its provider |
| `AVA_MODEL_<NAME>` | Model ID for one role, such as `AVA_MODEL_GEMINI` or `AVA_MODEL_ADJUDICATOR` |
| `AVA_CONFIG` | Use another config file |
| `AVA_RUNS_DIR` | Where run folders go (default `./runs`) |
| `AVA_BENCH_DIR` | Where benchmark results go (default `./bench/results`) |

The `AVA_MCP_*` variables are in the [Copilot guide](copilot-integration.md#server-settings).
