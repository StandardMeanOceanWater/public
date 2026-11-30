# hermes-fact-gate

Deterministic controlled-language and provenance gate for Hermes `fact_store` writes. No LLM calls, no network access, and no database dependencies.

## Package Layout

```text
hermes-fact-gate/
  plugin.yaml
  __init__.py
  fact_gate.py
  skills/fact-gate/SKILL.md
  GUIDE.zh-TW.md
  README.md
  LICENSE
```

## Installation & Configuration

Copy `hermes-fact-gate` into your Hermes plugins directory and enable it in `config.yaml`:

```yaml
plugins:
  entries:
    fact-gate:
      enabled: true
      settings:
        enforce: true
        preset: "standard"
        inject_prompt_hint: true
```

Optional per-rule overrides (`max_cjk`, `max_words`, `require_origin`, `cjk_body_policy`, `body_language`, `enforce_pointer_format`, `over_length_hint`) can be added under `settings` when needed.

## Standalone CLI Usage

```powershell
$env:PYTHONDONTWRITEBYTECODE="1"; python -B fact_gate.py --content "Python 3.12 is installed." --origin "local-env" --json
```

## Rule Table

| Rule | Verdicts | Summary |
|---|---|---|
| `R1` | `PASS` | Read-only `fact_store` actions bypass write checks. |
| `R2` | `REJECT` | ID-only actions require a valid non-empty `id`. |
| `R3` | `REJECT` | Content actions (`add`, `change`, `correct`) require non-empty `content`. |
| `R4` | `REJECT` | Reject secrets, tokens, passwords, or private keys in `content`. |
| `R5` | `REJECT` | Reject Markdown tables, code fences, or multi-line blocks. |
| `R6` | `WARN` | Warn on hedge words or uncertain phrasing. |
| `R7` | `REJECT`, `WARN` | Missing `origin`/`source` provenance (`REJECT` in `strict`, `WARN` in `standard`). |
| `R8` | `WARN` | Warn on raw URLs in `content`; prefer structured provenance. |
| `R9` | `WARN` | Warn on vague pronouns without a clear referent. |
| `R10` | `WARN` | Warn on CJK body when `cjk_body_policy` is `warn`. |
| `R12` | `WARN` | Warn on non-English body when `body_language` is `en`. |
| `R13` | `REJECT` | Reject relative dates (`today`, `yesterday`, `tomorrow`). |
| `R14` | `REJECT` | Reject invalid or future `YYYY-MM-DD` dates relative to `today`. |
| `R16` | `REJECT` | Reject compound or multi-fact records. |
| `R19` | `REJECT`, `WARN` | Body exceeds `max_cjk` or `max_words` length limit. |
| `R24` | `WARN` | Warn on missing or non-list `tags`. |
| `R25` | `PASS` | Unrecognized `action` passes through without blocking. |
| `R26` | `WARN` | Warn when `pointer` format is non-standard. |
| `R28` | `REJECT`, `WARN` | Pointer format check (`REJECT` when `enforce_pointer_format` is enabled, `WARN` otherwise). |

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
