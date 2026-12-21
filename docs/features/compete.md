# Compete

`ava compete` (MCP tool: `ava_compete`) is AVA's main workflow. Two or more agents write the same Python function, attack
each other's current versions with tests, and revise their own code. Test results decide the ranking.

## Start one

```bash
# From a task folder
./ava compete examples/next_cron_time --budget 1.00

# From a plain request: you give the exact signature
./ava compete --request-file request.md --signature "def parse(s: str) -> int" --budget 1.00

# Every agent runs the same model independently
./ava compete examples/next_cron_time --same-model deepseek:deepseek-flash

# Free demo
./ava compete examples/compete_demo --mock --agents builder,skeptic,optimizer
```

Only the last command is free. In a plain request, `>>>` examples become trusted tests. All options are in the
[CLI reference](../cli-reference.md#compete).

## What happens in a round

**Round 1**

1. Each agent independently writes an implementation and black-box tests from the specification.
2. Each agent reads the others' code and writes tests meant to break it.
3. The tests run against every current version, and each test is validated.
4. AVA records the verified failures and checks the stop rules.

**Between rounds**

1. Each agent with verified failures revises its own current version.
2. The revision runs against the whole accepted suite.
3. AVA adopts or rejects it under the regression policy.
4. The next attack round targets the versions that are now current.

The competition always ends after an attack round, so every final version has been attacked at least once.

## Ownership

- Versions are named `<agent>-r0`, `<agent>-r1` and so on. All of them are kept, adopted or not.
- When revising, an agent sees its own code and its verified failures: input, expected result, observed result and the
  requirement involved. It never sees who found the failure or anyone else's code.
- When attacking, agents do see rivals' code, labelled "Candidate A", "Candidate B" and so on. That is the only time.

## Which tests count

| Layer | What it does |
|---|---|
| Trusted tests | Written by the task author. Always count; agents cannot override them |
| Deterministic checks | Reject malformed tests, inputs outside the specification and results of the wrong type |
| LLM adjudication | A separate model accepts, rejects or marks the test ambiguous. It sees the specification and the test, never the author, the target or the execution results |
| Probe investigation | If implementations disagree on an input that has no expected value, the adjudicator tries to derive one from the specification |
| Cross-check | A test that every current version fails is judged a second time, because the test itself may be wrong |

Execution shows what the code does. It cannot show that a test's expected value is right, so a wrong verdict from the
adjudicator can still affect a result.

Tests are never accepted by majority vote. Ambiguous tests are excluded, and a competition never pauses to ask you
questions. A test that got no verdict because a call failed is sent to the adjudicator once more.

## Regressions

A regression is a revision that fails an accepted test its previous version passed.

- `--regression-policy reject` (default): the previous version stays current, and the agent is told what broke.
- `--regression-policy accept`: the revision is adopted anyway.

Both count as a regression in the final ranking. Failing a *new* test is not a regression.

## Fairness

- Every competitor gets the same neutral instructions, output limit and number of turns.
- 70% of the budget is split equally between competitors (`agent_share`). The rest pays for adjudication.
- A failed call loses that turn. Nobody gets an extra one.
- If any agent could not afford its next turn, the competition stops for everyone.

## When it stops

| Reason | Meaning |
|---|---|
| `converged` | No verified failure remains against any current version |
| `stalled` | No revision was adopted and the latest attacks found nothing new |
| `no_improvement` | No adopted revision fixed a failure in the last `patience` revision phases (default 2) |
| `max_rounds` | The round limit was reached (default 3) |
| `agent_share`, `spend_limit` | The next round is not affordable |
| `infrastructure` | A round produced no usable attack evidence, for example because every call failed |

Rounds with failed calls are marked incomplete and never count as converged or stalled. "Converged" means the agents
found nothing more. It does not mean the code is correct.

## How the winner is chosen

Current versions are ranked on the final suite, in this order:

1. passes every trusted test;
2. passes every accepted generated test;
3. number of accepted generated tests passed;
4. fewer distinct failure clusters;
5. fewer regressions during the competition;
6. a fixed, seeded tie-break.

If only the tie-break separates the top versions, AVA reports a tie. Code length and model opinions never count.

## Read the result

`./ava history <run-id>` shows each round: attacks, verdicts, failures, revisions, usage and the ranking. Add `--code`
for every version and diff. The same history is in the run's `report.md`.

## Limits

One top-level Python function, standard library only, with arguments that can be written as JSON. There is no synthesis
step: AVA returns the best competitor's code as it is.
