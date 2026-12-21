# Troubleshooting

## Docker

**"Docker is not available" from the command line.** Start Docker Desktop and check that `docker info` works. AVA does
not fall back to running code unsandboxed.

**Docker works in the terminal, but `ava_compete` cannot find it.** VS Code starts the server with its own `PATH`. Run
`which docker`, add that folder to `PATH` in `.vscode/mcp.json`, then restart the server.

**The first run is slow.** AVA builds its sandbox image once, which downloads `python:3.12-slim`.

## Copilot

**The `ava` server does not start.** Run `./scripts/bootstrap.sh`, and check that you opened the repository folder itself
in VS Code. The server uses that folder's `.venv`.

**Copilot answers without using AVA.** Switch the chat to **Agent** mode and name the tool, such as "Use ava_compete".

**"This AVA server is in mock-only mode."** That is the default, to prevent accidental spending. See
[using real models](copilot-integration.md#use-real-models).

**The result has nothing to do with my question.** `mock=true` always replays the same recorded answers.

**"budget_usd is above this server's limit."** Lower the budget, or raise `AVA_MCP_MAX_BUDGET_USD`.

## Keys, models and cost

**"... is not set (environment or .env)."** Add the named key. The default judge uses DeepSeek, so `DEEPSEEK_API_KEY` is
needed even if you pick other competitors.

**"... has no entry in [prices]."** Add the model's price to `ava.toml`. AVA refuses calls it cannot budget for.

**Rate limits and overloaded providers.** AVA waits and retries. If a call still fails, that agent loses the turn and the
round is marked incomplete. Try again later, or use other models.

**Budget exhausted.** The run cannot be resumed. Start again with a higher `--budget`, or with fewer rounds or models.

**A mock run shows a cost.** It is made up. Mock runs spend nothing.

## Runs

**The run stopped with questions.** Answer with `./ava clarify <run-id>`, then `./ava resume <run-id>`.

**"--mock replays recorded answers..."** Mock mode works only with examples that have recorded answers. The
[feature pages](features/compete.md) give a working demo command for each workflow.

**Where are the details?** Read `report.md` in the run folder, then `prompts/` for each model call. See
[run folder](architecture.md#run-folder).
