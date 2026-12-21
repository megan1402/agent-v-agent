# Adding models and providers

## A model from a provider you already use

In `ava.toml`, copy a block under **ADD MORE MODELS HERE**, change it and add a price:

```toml
[agents.my_model]        # the name you use in requests: letters, digits and _
role = "builder"         # used by run, build and hunt only: builder, skeptic or optimizer
provider = "deepseek"
model = "exact-model-id"
max_tokens = 12000

[prices."exact-model-id"]
input_per_mtok = 1.0     # USD per million tokens
output_per_mtok = 2.0
```

Then use `--agents my_model,gemini`, or add the name to `default_agents`. In a competition, every agent's output limit is
the smallest `max_tokens` among the competitors. Each extra model adds cost.

## A new OpenAI-compatible provider

Add a provider table as well, and put the key in `.env`:

```toml
[providers.myhost]
base_url = "https://api.myhost.example/v1"   # https only; AVA calls <base_url>/chat/completions
key_env = "MYHOST_API_KEY"
capabilities = { structured_output = "json_object" }
```

| Option | Meaning |
|---|---|
| `structured_output = "json_object"` | JSON mode, with the schema in the prompt |
| `structured_output = "json_schema"` | Strict schemas. Only for models documented to support them |
| `structured_output = "prompt"` | The schema is only in the prompt |
| `supports_effort = true` | Send `reasoning_effort` when a stage or role sets `effort` |
| `max_retries`, `max_retry_wait_s` | Retries for rate limits and server errors (defaults 4 and 60). Set these next to `key_env` |
| `free_tier = true` | Count calls as $0 in the estimated bill. Set it only after checking your account. Budgets still use list prices |

Your first real run checks each model with one tiny call.

## Any other API

1. Implement the `Provider` protocol in `src/ava/providers/base.py`:
   - `name`;
   - `capabilities(model, overrides)`, which returns the parameters the model accepts;
   - `async complete(request, capabilities)`, which returns an `LLMResponse` with the reported token counts, and raises
     `ProviderError` on failure. Set `billed_unknown=True` if the failed request may still be billed.
2. Register it in `build_providers` (`src/ava/providers/__init__.py`) and `BUILTIN_PROVIDERS` (`src/ava/config.py`).
3. Check its key in `validate_for_real_run` (`src/ava/config.py`), so a missing key fails before any call.
4. Add prices to `ava.toml`, and tests that need no network: see `tests/test_p8_openai_compat.py`.

Providers never see run state. `ava.llm.LLM` handles budgets, schema checks and retries of unusable replies.
