# autorun skill — install package

This folder is both the project and the install source. `install.py` copies the
portable files into a Hermes home, or links them for development.

No project state is in the package: `AGENT.md`, `STATUS.md`, `relay_baton.md`,
`_out/` and `BLOCKING_AUDIT.md` stay out.

## Files

| Path | Purpose |
|---|---|
| `SKILL.md` | The skill text Hermes loads |
| `autorun.py` | The launcher and the relay controller |
| `templates/relay_baton.md` | Template for a new project baton |
| `test_autorun.py` | Offline tests for the launcher |
| `test_relay_control.py` | Offline tests for the controller |
| `install.py` | Install, link, check, upgrade |
| `MANIFEST.json` | Version and sha256 of each portable file |
| `VERSION` | Version string |

## Install on another machine

```powershell
git clone <repo> autorun
cd autorun
python install.py --check                # run the tests in place first
python install.py                        # copy into %LOCALAPPDATA%\hermes
python install.py --prefix "./hermes-home"   # or into a named Hermes home
```

`install.py` writes to `<prefix>/skills/autonomous-ai-agents/autorun/`.
The default prefix is `%LOCALAPPDATA%\hermes`.

## Development on one machine

```powershell
python install.py --link . --force
```

The link mode makes the Hermes skill folder point at the source folder. One
copy, no drift. This mode is for development only. Do not use it as an
acceptance form, because the skill folder then holds project state too.

## Upgrade

```powershell
python install.py --upgrade
```

`--upgrade` compares the new `MANIFEST.json` against the actual installed files
on disk and prints the difference before writing. Writing replaces the target
directory atomically via a hidden staging directory.

## Check

```bash
python install.py --check
```

`--check` compiles `autorun.py`, runs `--help`, then runs both test suites with
`-B` and no `PYTHONPATH`. It prints the test counts.

## Regenerate the manifest

```bash
python install.py --write-manifest
```

## License

MIT License — see [LICENSE](LICENSE).

## Credits

| Role | Contributor(s) |
|---|---|
| Original Design and Supervision | `Jin Lin` |
| Architecture and Review | `GPT-6.2-ASTRA, CLAUDE-OPUS5.5, GEMINI-4-CARBON` |
| Engineering and Live Validation | `DEEPSEEK-FLASH, GEMINI-4` |
| Decision Models | `PPLX-DECIDER V1.3` |
