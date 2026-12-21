# Research methodology

> Does adversarial multi-agent coding produce more reliable implementations than single-agent coding under equivalent
> token budgets?

This page covers what the benchmark measures today, what it does not, and how to run it. Findings are in
[results](results.md).

## Status

| Part | Status |
|---|---|
| Eight configurations, held-out scoring, token matching, summary report | Implemented and tested with mock models |
| Small real-model pilot | Done once, partly. Inconclusive |
| Full benchmark: 30 tasks, 3 repeats | Not run |
| `ava compete` as a benchmark configuration | Not implemented |

### The main gap

B4 and C4 run the [synthesis pipeline](../architecture.md#synthesis-pipeline): one attack round, then a synthesizer model
merges and repairs. They do **not** run the round-by-round competition in `ava compete`. So the benchmark:

- cannot yet say anything about the competition loop;
- cannot separate the effect of adversarial tests from the effect of synthesis.

Answering the research question needs the competition added as its own configuration, with adversarial testing, repeated
revision and synthesis measured separately.

## Configurations

| Own budget | Matched to C4's tokens | Approach |
|---|---|---|
| B1: one attempt | C1: repeated sampling, best one selected | Single agent |
| B2: own tests, up to 3 repairs | C2: self-testing and repair until the budget is used | Single agent with self-repair |
| B3: two agents, best one selected | C3: repeated sampling, best one selected | Multi-agent selection, no attacks |
| B4: full pipeline | C4: full pipeline, which sets the budget | Adversarial tests and synthesis |

Single-agent setups use the first of your `default_agents`; the others use the first two.

### Why budgets are matched

A multi-agent run uses far more tokens than one attempt, and more attempts alone can improve results. C4 therefore runs
first, and C1–C3 get a target equal to its average tokens per run. The summary marks any setup more than 15% away as not
comparable. B1–B4 show each approach at its natural cost and should not be used to answer the research question.

## Held-out tests

- The dataset is EvalPlus HumanEval+ Mini v0.1.10 (Apache-2.0): the first N usable tasks, the same for every setup.
- Agents see only the original prompt and its examples. Those examples become trusted tests.
- Hidden tests run only after a run has finished. A test in the suite checks that agent code never imports them.
- The reference solution also labels generated tests, which gives the adjudicator's precision and recall.

The summary reports pass@1 (every hidden test passes), hidden pass rate, regressions, invalid tests, tokens, cost and
latency, with bootstrap 95% confidence intervals.

## Threats to validity

- HumanEval is public, so models may have seen the tasks.
- Easy tasks hide differences, because every setup passes.
- Passing the hidden tests is evidence, not proof.
- The adjudicator can wrongly accept or reject tests. Baselines have no adjudicator.
- Results depend on the models, prompts and prices used at the time.

## Run it

Download the dataset once. It is git-ignored:

```bash
mkdir -p bench/data && curl -L -o bench/data/HumanEvalPlus-Mini-v0.1.10.jsonl.gz \
  https://github.com/evalplus/humanevalplus_release/releases/download/v0.1.10/HumanEvalPlus-Mini.jsonl.gz
```

**Free check with mock models.** This tests the machinery, not model quality. Three tasks have recorded answers:

```bash
./ava bench all --tasks 3 --mock
```

**Real models cost money.** Without `--confirm-spend`, AVA prints the worst case and stops:

```bash
# Small: at most $0.75 in total. C2 also brings in C4, which sets its budget
./ava bench B1,C2 --tasks 5 --repeats 1 --budget 0.25 --max-total 0.75 --confirm-spend

# Full: 8 setups × 3 repeats × 30 tasks = 720 runs
./ava bench all --tasks 30 --repeats 3 --confirm-spend
```

At the default $2.00 cap per run, the worst case for the full benchmark is $1,440. Always set `--max-total`: a run starts
only if its whole cap still fits. Skipped runs are listed in the summary, and then setups may cover different tasks.

Output goes to `bench/results/<timestamp>/`: run folders, `index.sqlite` and `summary.md`.

## Hidden tests for a competition

`examples/next_cron_time` has 155 hidden tests. After a competition on it, score every version without model calls:

```bash
.venv/bin/python scripts/score_hidden.py runs/<run-id> examples/next_cron_time/hidden/hidden_tests.json
```

This is a diagnostic for one task, not a benchmark.
