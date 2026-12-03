# hermes-image-router

Modality- and CJK-text-aware image generation router (`image-router` v2.0.0) for Hermes Agent.

> Idea and supervision by Jin Lin; completed by GEMINI-4 (2026-11-30).

## Installation

Copy or link this directory to `$HERMES_HOME/plugins/image_gen/image-router/` (`%LOCALAPPDATA%\hermes\plugins\image_gen\image-router\` on Windows, `~/.hermes/plugins/image_gen/image-router/` on Linux/macOS), run `hermes plugins enable image-router` (which adds `image-router` to `plugins.enabled`), and set `image_gen.provider: image-router` in `config.yaml`:

```yaml
image_gen:
  provider: image-router
```

## Configuration

Configure settings under `plugins.entries.image-router.settings` in `config.yaml` (and optionally set `image_gen.model` or pass `model=` per call to pin a backend):

| Key | Type | Default | Description |
|---|---|---|---|
| `cost_mode` | `str` | `"free_first"` | General text-to-image order: `"free_first"` or `"quality_first"`. |
| `allow_paid_api` | `bool` | `false` | Allow paid API backends (`openrouter`, `openai`, `fal`, paid `gemini`). |
| `cjk_text_routing` | `bool` | `true` | Prefer text-capable backends when CJK text rendering is detected. |
| `auth_cooldown_hours` | `float` | `6.0` | Tier 1 cooldown in hours for auth/invalid-key/hard-quota errors (`[0.1, 168.0]`). |
| `rate_limit_cooldown_seconds` | `int` | `300` | Tier 2 cooldown in seconds for general rate-limit errors (`[5, 86400]`). |

## Routing Scenarios

| Scenario | Trigger | Backend Order |
|---|---|---|
| **A (General T2I)** | No reference images, no CJK text intent | `free_first`: `pollinations` -> `openai-codex` -> opted-in paid<br>`quality_first`: `openai-codex` -> opted-in paid -> `pollinations` |
| **B (CJK Text)** | CJK characters + explicit text intent (not negated) | `openai-codex` -> opted-in paid -> soft-degrade to `pollinations` (adds `warning` & `note`) |
| **C (Image-to-Image)** | Non-empty `image_url`, `reference_image_urls`, or `reference_images` | `openai-codex` -> opted-in edit-capable paid (never degrades to `pollinations`) |

## Tiered Circuit Breaker

| Tier | Trigger | Cooldown |
|---|---|---|
| **Tier 1 (Auth / Hard Quota)** | `401`, `403`, `400 API_KEY_INVALID`, non-Pollinations `402`, Google `429 free_tier` / `limit: 0` | `auth_cooldown_hours` (default `6.0h`) |
| **Tier 2 (Rate Limit)** | General `429`, `rate limit`, `too many requests`, Pollinations `402 FREE_LIMIT` (`60s`) | `rate_limit_cooldown_seconds` (default `300s`, `60s` for Pollinations `FREE_LIMIT`) |
| **Tier 3 (Transient)** | `500`, `502`, `503`, `504`, `TimeoutError`, connection errors | `0s` (never locks `ctx.state`) |

## Privacy, Billing & I2I Notes

- **External Network & Key Guard**: Prompts are sent to external endpoints; `pollinations` encodes the prompt into the `image.pollinations.ai` URL, and `allow_paid_api: false` (default) prevents reading paid API keys (including `POLLINATIONS_API_KEY`).
- **Scenario C (I2I) Scope**: Image-to-image routing uses `openai-codex` or opted-in edit-capable paid backends; `pollinations` and direct Gemini REST are excluded from Scenario C.
- **Migration (`v1.0.0` -> `v2.0.0`) & Rollback**: Back up `config.yaml` and `$HERMES_HOME/plugins/image_gen/image-router/` before upgrading; to roll back, restore the previous plugin folder or set `image_gen.provider` back to your prior provider.
- **Offline Unit Tests**: Run `$env:PYTHONDONTWRITEBYTECODE="1"; python -B -m unittest tests/image-router/test_image_router.py`.

## License

MIT License. See [LICENSE](LICENSE).

## Credits

| Role | Contributor(s) |
|---|---|
| Original Design and Supervision | `Jin Lin` |
| Architecture Blueprint | `GPT-6.2-ASTRA` |
| Audit and Review | `CLAUDE-OPUS5.5, GEMINI-4-CARBON` |
| Engineering Implementation | `DEEPSEEK-FLASH, CLAUDE-SONNET5.5, GPT-6.1-SOL` |
| Decision Models | `Jev1.14, PPLX V1.3` |
