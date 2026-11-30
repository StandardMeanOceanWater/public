---
name: fact-gate
description: Controlled-language and provenance rules for Hermes fact_store writes.
---

# fact-gate

Deterministic write gate for Hermes `fact_store` (`add`, `change`, `correct`).

## Authoring Rules

- **One fact per record**: Keep each entry atomic. Do not join multiple facts with semicolons or compound clauses.
- **Length**: Under `standard` preset, keep body `<= 75` CJK characters or `<= 50` English words. Under `strict` preset, keep body `<= 50` CJK characters or `<= 30` English words.
- **Provenance**: Always include `origin` (or `source`) metadata.
- **Dates**: Use explicit `YYYY-MM-DD` dates. Never use relative dates such as `today`, `yesterday`, or `tomorrow`.
- **No secrets or raw blocks**: Never store API keys, tokens, passwords, code fences, or Markdown tables.
- **Recovery**:
  - `SELF_FIX`: Shorten, split, or reformat the record and retry.
  - `ASK_OWNER`: Stop and ask the owner before retrying.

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
