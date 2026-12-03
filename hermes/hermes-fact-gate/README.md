# hermes-fact-gate

Deterministic controlled-language and provenance gate for Hermes `fact_store` writes. No LLM calls, no network access, and no database dependencies.

> Idea and supervision by Jin Lin; completed by GEMINI-4 (2026-11-30).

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

Copy `hermes-fact-gate` to `$HERMES_HOME/plugins/fact-gate/` (`%LOCALAPPDATA%\hermes\plugins\fact-gate\` on Windows, `~/.hermes/plugins/fact-gate/` on Linux/macOS), run `hermes plugins enable fact-gate` (which adds `fact-gate` to `plugins.enabled`), and configure `settings:` in `config.yaml`:

```yaml
plugins:
  entries:
    fact-gate:
      settings:
        enforce: true
        preset: "standard"
        inject_prompt_hint: true
```

Optional per-rule overrides (`max_cjk`, `max_words`, `require_origin`, `cjk_body_policy`, `body_language`, `enforce_pointer_format`, `over_length_hint`) can be added under `settings` when needed.

## Standalone CLI Usage

```powershell
$env:PYTHONDONTWRITEBYTECODE="1"; python -B fact_gate.py --content "Python 3.12 is installed." --origin "confirmed" --json
```

## Rule Table

| Rule | Verdicts | Summary |
|---|---|---|
| `R1` | `PASS` | Read-only `fact_store` actions (`search`, `probe`, `related`, `reason`, `contradict`, `history`, `list`, `stats`, `export`, `review`, `entities`, `enrich`) bypass body checks (`SKIP_READ`). |
| `R2` | `REJECT` | Non-dict payload or missing/unknown `action` fails closed (`UNKNOWN_ACTION`). |
| `R3` | `REJECT` | Content-write action (`add`, `change`, `correct`, or `update` with `content`) has blank/missing `content`, or metadata-only `correct` lacks `valid_from` (`EMPTY_CONTENT`). |
| `R4` | `REJECT` | `content` is not a string or exceeds `1000` characters (`CONTENT_SIZE`). |
| `R5` | `REJECT` | `content` is phrased as a question (`?`/`？`, `請問`, final `嗎`/`呢`, direct interrogatives; `NOT_A_FACT_QUESTION`, `ASK_OWNER`). |
| `R6` | `WARN` | `content` contains 2+ sentence end marks or a line break (`SPLIT_SENTENCE`). |
| `R7` | `REJECT` / `WARN` | `content` exceeds `max_cjk` / `max_words` or combined length budget (`REJECT` on new `add`, `WARN` on `change`/`correct`/`update`/superseding `add`; `TOO_LONG`). |
| `R8` | `WARN` | `content` uses unsupported absolute terms (`all`, `always`, `never`, `一律`, `全部`, `必然`, `永不`, etc.; `UNSUPPORTED_ABSOLUTE`). |
| `R9` | `WARN` | `origin` is `said`/`confirmed` while `content` uses hedge words (`may`, `might`, `probably`, `可能`, `應該`, `似乎`, etc.) without an explicit uncertainty marker (`HEDGE_ON_ASSERTION`). |
| `R10` | `WARN` | `origin` is `inferred` without an explicit uncertainty marker (`unverified`, `推測`, `待驗`, etc.; `MARK_INFERRED`). |
| `R12` | `WARN` | `content` contains relative time expressions (`today`, `yesterday`, `tomorrow`, `recently`, `今天`, `昨天`, `明天`, `最近`, `目前`, `現在`; `RELATIVE_TIME`). |
| `R13` | `REJECT` | `valid_from` or `valid_to` is not a valid calendar date in `YYYY-MM-DD` format (`DATE_FORMAT`). |
| `R14` | `REJECT` | `valid_from` / `valid_to` falls outside `1900-01-01`..today or `valid_to < valid_from` (`DATE_RANGE`). |
| `R16` | `REJECT` | Malformed or oversized `keywords` (list of `<= 12` non-empty strings `<= 40` chars) or `tags` (non-blank comma-separated string of `<= 12` items `<= 40` chars; `KEYWORDS_LIMIT`). |
| `R19` | `REJECT` / `WARN` | Missing or invalid `origin` — must be `said`, `confirmed`, or `inferred` (`REJECT` under `strict` / `require_origin="reject"`, `WARN` under `standard`; `ORIGIN_MISSING`). |
| `R24` | `WARN` | Unattributed hearsay expressions (`reportedly`, `據說`, `聽說`, `據報導`, `據悉`; `ATTRIBUTE_SOURCE`). |
| `R25` | `PASS` | ID/metadata-only actions (`end`, `forget`, `merge`, `revert`, `remove`, `alias`, `rename`, `split`, `delete_entity`, `rebuild_entities`, or `update` without `content`) skip body checks (`NOT_CONTENT_WRITE`). |
| `R26` | `WARN` | CJK body when `cjk_body_policy="warn"` / `body_language="en"` (`CHINESE_BODY`), or parenthetical CJK glosses exceeding 24 chars single / 40 chars total (`GLOSS_TOO_LONG`). |
| `R28` | `REJECT` / `WARN` | Invalid `See: ...` pointer target outside quotes (`REJECT` when not a safe relative `<path>.md`, `POINTER_FORMAT`) or pointer variant such as `see also` / lowercase `see:` (`WARN`, `POINTER_VARIANT`). |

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
