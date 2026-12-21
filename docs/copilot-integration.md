# GitHub Copilot guide

AVA runs as a local [MCP](https://modelcontextprotocol.io) server, so Copilot Chat can start jobs and show you the
results. Copilot never gets to choose the unsafe runner, and AVA never edits your files: Copilot applies changes if you
ask it to.

## Set up

1. Follow the [README quick start](../README.md#quick-start-github-copilot). The server is already defined in
   `.vscode/mcp.json`, and opening the folder in VS Code can run the bootstrap for you if you allow automatic tasks.
2. Run a mock job first, to check that the server and Docker work.

## Use real models

1. Put your [API keys](configuration.md#models-and-keys) in `.env`.
2. In `.vscode/mcp.json`, set `AVA_MCP_MOCK_ONLY` to `"0"`.
3. Restart the server: **MCP: List Servers**, then **ava**, then **Restart Server**.

Real jobs cost money, and every one needs a budget. For example:

```text
Use ava_compete to write a function with signature "def slugify(title: str) -> str" that lowercases the title and
replaces each run of other characters with one hyphen. Use a budget of $0.50 and wait for the result.
```

```text
Use ava_estimate, then ava_ask with models deepseek and gemini, to find bugs in users.py. Pass the file as context.
```

`ava_estimate` gives the worst case for `ava_ask` only. For `ava_compete`, the limit is the budget you set.

The models see only what Copilot passes to the tool. That text goes to your providers, so leave out secrets.

## Tools

| Tool | Purpose |
|---|---|
| `ava_compete` | Start a competition from `request` and `signature`, or from a `task_dir` under `examples/`. 1–5 rounds (default 3) |
| `ava_ask` | Start a multi-model answer. 0–3 critique rounds (default 1) |
| `ava_status` | Progress of a job. Can wait up to 50 seconds |
| `ava_result` | The finished result |
| `ava_cancel` | Stop a job. Costs so far still count |
| `ava_jobs` | Recent jobs |
| `ava_models` | Configured models, the judge and prices |
| `ava_estimate` | Worst-case cost of an `ava_ask` job |

Jobs run in the background and write normal run folders, so `./ava history <job-id>` works on a competition started from
Copilot. Hunt, build and the benchmark are available only from the [command line](cli-reference.md).

## Mock jobs

`mock=true` is free and replays recorded answers, **not answers to your request**. Mock competitions need
`task_dir "examples/compete_demo"`. Name the models `builder`, `skeptic` and `optimizer` for the full three-player demo.
Without them, only the first two play.

## Server settings

Set these under `env` in `.vscode/mcp.json`, then restart the server:

| Variable | Meaning |
|---|---|
| `AVA_MCP_MOCK_ONLY` | `"1"` refuses every real job. This is how the repository ships |
| `AVA_MCP_MAX_BUDGET_USD` | Highest budget a job may ask for (default `1.0`) |
| `PATH` | Must include the folder containing `docker` |
| `AVA_MCP_UNSAFE_LOCAL` | `"1"` runs generated code without a sandbox. For development only |

For another MCP client, use the same command: `.venv/bin/python -m ava.mcp_server`, from the repository root, with the
same variables.

Something not working? See [troubleshooting](troubleshooting.md).
