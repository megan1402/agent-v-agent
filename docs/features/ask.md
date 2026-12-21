# Ask

`ava ask` (MCP tool: `ava_ask`) gets one answer from several models. Use it for explanations, reviews, designs and other
questions that tests cannot settle.

**Nothing is executed.** Unlike a competition, the final answer is a model's judgement.

## How it works

1. Two or more models answer independently.
2. Each model critiques the others' answers, which are labelled "Response A", "Response B" and so on.
3. Each model replies to every critique of its own answer and can revise it.
4. A judge model reads the final answers, critiques and replies, then writes the answer you get. It also lists
   agreements, disagreements, caveats and which critiques it upheld.

Steps 2 and 3 repeat for each round: 0 to 3, default 1. They stop early if there are no critiques. Each phase runs only
if the budget covers it for every model that needs a turn.

The judge is the `[adjudicator]` in `ava.toml`. By default it is a different model from the competitors, but it shares a
provider with `deepseek`. Give it another provider if you want full independence.

## Use it

```bash
./ava ask "Is this cache thread-safe?" --context-file cache.py --estimate     # worst-case cost, no model calls
./ava ask "Is this cache thread-safe?" --context-file cache.py --budget 0.50  # real models

# Free demo
./ava ask --from examples/ask_demo/request.md --context-file examples/ask_demo/context.py \
  --mock --mock-dir examples/ask_demo/mock
```

The models see only the request and the context you pass. They cannot read your repository.

## Output and limits

The run folder holds `answer.md` (the answer and how it was reached), `ask.json` (full state) and `prompts/` (every
call). If the judge fails or the budget runs out, you get the models' own latest answers, marked as unjudged.

Requests can be up to 20,000 characters and context up to 120,000. `ava list`, `show` and `resume` do not cover ask runs.
