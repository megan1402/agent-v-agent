# Results so far

**These results do not answer the research question.** They are small runs that mainly tested the machinery. Nothing here
shows that adversarial coding is better or worse than single-agent coding. See the
[methodology](methodology.md#the-main-gap) for what is missing.

The raw run folders are git-ignored, so they are not in the repository. Costs are token counts × list prices, not bills.

## Benchmark pilot, 18 December 2026

Five HumanEval+ tasks, one repeat, DeepSeek Flash in every role, $1.00 limit. 30 of 40 planned runs finished, costing
$0.91. C2 and C3 did not run, because the limit was reached.

| Setup | Runs | Tasks passing all hidden tests | Mean tokens | Mean cost |
|---|---|---|---|---|
| B1: one attempt | 5 | 5 / 5 | 1,346 | $0.001 |
| B2: self-repair | 5 | 5 / 5 | 10,513 | $0.010 |
| B3: multi-agent selection | 5 | 5 / 5 | 12,850 | $0.012 |
| B4: full pipeline | 5 | 5 / 5 | 60,453 | $0.055 |
| C1: repeated sampling | 5 | 5 / 5 | 55,190 | $0.043 |
| C4: full pipeline | 5 | 5 / 5 | 64,303 | $0.061 |

- Every setup passed every task, so the tasks were too easy to separate them.
- The full pipeline used about 45 times the tokens of one attempt, with no measurable gain here.
- B4 and C4 are the synthesis pipeline, not `ava compete`.

## Real-model competitions, 18 December 2026

Two single runs of `ava compete`, with no single-agent baseline to compare against.

| Task | Competitors | Cost | What happened |
|---|---|---|---|
| `semver_compare` | Three DeepSeek Flash agents | $0.12 | No verified failures, so nothing was revised. Provider errors exposed reliability problems that were then fixed |
| `next_cron_time` | DeepSeek Flash and Gemini 3.8 Flash | $0.22 | One agent's code failed two attack tests, and its revision fixed both. Round 1 was incomplete because the rival's attack call failed |

On the 155 hidden tests for `next_cron_time`, the revised version went from 154 to 155 passing. The other agent's first
version already passed all 155, and the final versions tied on the competition's own tests. This shows the loop working
once. It does not show an advantage.

## Not done yet

- The full benchmark (30 tasks, 3 repeats).
- Any benchmark of the competition loop.
- Harder tasks that leave room for differences.
- A bug hunt with real models.
