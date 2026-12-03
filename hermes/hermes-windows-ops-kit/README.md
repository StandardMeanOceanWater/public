# hermes-windows-ops-kit

Standalone, standard-library-only Windows operational and diagnostic tools for Hermes environments.

> Idea and supervision by Jin Lin; completed by GEMINI-4 (2026-11-30).

## Requirements

- Windows 10 or Windows 11 (read-only CLI `--help` and pure-Python checks also run cross-platform)
- Python 3.9+ (standard library only; no third-party packages required)

Run Python with `PYTHONDONTWRITEBYTECODE=1` and `python -B` to keep the directory free of `__pycache__` and `.pyc` files.

## CLI Reference

### 1. `zorik.py` — Gateway Elevation Recovery

Diagnoses and recovers from `gateway_elevated` (gateway running at `HIGH`/`SYSTEM` integrity while the desktop client runs at `MEDIUM`).

```powershell
python -B zorik.py [--home PATH] [--fix]
```

- Resolves Hermes home via `--home` -> `HERMES_HOME` -> `%LOCALAPPDATA%\hermes` (on Windows) or `~/.hermes`.
- Read-only by default; `--fix` requires an Administrator terminal and returns `0` only when the restarted gateway is confirmed at `MEDIUM` integrity.

### 2. `hermes_update_forensics.py` — Update Failure Forensics

Collects a read-only Markdown report covering update markers, running processes, git state, update receipts, log tails, `.env` syntax (line numbers and lengths only, strictly value-free), disk space, and venv status.

```powershell
python -B hermes_update_forensics.py [--home PATH] [--out DIR] [--stdout] [--include-host-info]
```

- Masks `COMPUTERNAME`, `USERNAME`, and `%USERPROFILE%` by default unless `--include-host-info` is passed.
- Default `--out` is `<temp>/hermes-forensics`.

### 3. `who_locks_file.py` — File Lock Forensics

Identifies which process holds a lock on a file using the Windows Restart Manager API (`rstrtmgr.dll`) and a `Win32_Process` CIM scan.

```powershell
python -B who_locks_file.py <path> [--json]
```

- Reports user-mode processes with open handles or matching command lines, and flags `svchost.exe` COM automation orphans.

### 4. `orphan_residue_scan.py` — Orphan Registry & Task Scan

Read-only scan of `HKLM`/`HKCU` Classes, Uninstall entries, raw firewall rules, services, scheduled tasks, `Run`/`RunOnce`, and `App Paths`.

```powershell
python -B orphan_residue_scan.py [--out DIR] [--stdout] [--json]
```

- Automatically skips targets on unmounted drive letters and lists them under `Skipped (unmounted drive)`.

### 5. `skill_eco_diag.py` — Skill Ecosystem Diagnostics

Audits `.usage.json` residue, active skills missing from `.usage.json`, zero-use zombies, and ghost `related_skills` references.

```powershell
python -B skill_eco_diag.py [--skills-dir PATH] [--home PATH] [--json]
```

### 6. `release_residue_scan.py` — Pre-Release Residue Scan

Scans a delivery folder for author-machine paths, PII, hand-typed version fields, and optional `MANIFEST.json` mismatches.

```powershell
python -B release_residue_scan.py --root <folder> [--manifest] [--patterns <json>] [--allow <str>] [--json]
```

- Exit codes: `0` CLEAN, `1` BLOCKED, `2` invalid arguments.

### 7. `check_doc_paths.py` — Markdown Path & Count Verifier

Verifies absolute paths, folder table counts, section counts, bare filenames, and whitelist entries referenced in Markdown documentation.

```powershell
python -B check_doc_paths.py <md> [--root DIR] [--only ABCDEF] [--json OUT]
```

## Installing the Skill

Copy `skills/windows-troubleshooting/SKILL.md` into your Hermes skills directory:

```powershell
$hermesHome = python -B -c "from zorik import resolve_home; print(resolve_home())"
New-Item -ItemType Directory -Force -Path (Join-Path $hermesHome 'skills') | Out-Null
Copy-Item -Recurse skills\windows-troubleshooting (Join-Path $hermesHome 'skills')
```

## Boundaries

- All 7 tools are read-only by default; only `zorik.py --fix` modifies process state.
- `release_residue_scan.py` and `check_doc_paths.py` never modify target files.

## License

MIT License — see `LICENSE`.

## Credits

| Role | Contributor(s) |
|---|---|
| Original Design and Supervision | `Jin Lin` |
| Architecture Blueprint | `GPT-6.2-ASTRA` |
| Audit and Review | `CLAUDE-OPUS5.5, GEMINI-4-CARBON` |
| Engineering Implementation | `DEEPSEEK-FLASH, CLAUDE-SONNET5.5, GPT-6.1-SOL` |
| Decision Models | `Jev1.14, PPLX V1.3` |
