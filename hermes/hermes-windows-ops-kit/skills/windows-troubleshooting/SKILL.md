---
name: windows-troubleshooting
description: "Windows operational troubleshooting knowledge for Hermes agents: out-of-process rescue, UIPI/UAC elevation mismatch, MSYS vs Win32 path traps, process spawning flags, encoding/escaping, and file-lock forensics."
platforms: [windows]
---

# Windows Troubleshooting for Hermes

## 1. Out-of-Process Rescue Rationale

An agent running inside the Hermes gateway cannot reliably rescue the gateway itself:
if the gateway is elevated, frozen, or holding a lock, in-process commands inherit the
same broken state or terminate mid-recovery. Run diagnostic and recovery scripts directly
from a standalone Windows terminal (`cmd.exe` or `powershell.exe`) outside the gateway.

## 2. Tool Routing Table

| Symptom / Need | Tool | Mode |
|---|---|---|
| Desktop client cannot connect (`gateway_elevated`) | `zorik.py` | Read-only by default; `--fix` restarts non-elevated |
| Hermes update stalled or failed | `hermes_update_forensics.py` | Read-only report |
| `PermissionError` / `WinError 32` file lock | `who_locks_file.py` | Read-only (Restart Manager + CIM) |
| Leftover registry/firewall/service/task entries | `orphan_residue_scan.py` | Read-only scan |
| Skill `.usage.json` residue, zombies, or ghost refs | `skill_eco_diag.py` | Read-only diagnostics |
| Pre-release path/PII/version residue check | `release_residue_scan.py` | Read-only scan |
| Markdown doc path and count verification | `check_doc_paths.py` | Read-only verification |

## 3. UIPI / UAC Elevation Mismatch

Windows User Interface Privilege Isolation (UIPI) blocks a standard (`MEDIUM` integrity)
desktop process from sending messages or connecting to an elevated (`HIGH` or `SYSTEM`
integrity) gateway process.

- **Diagnosis**: Check process integrity via `OpenProcessToken` + `TokenIntegrityLevel`.
- **Recovery**: Stop the elevated gateway from an Administrator terminal, then restart it
  via its non-elevated scheduled task (`Hermes_Gateway_*`) so it runs at `MEDIUM` integrity.

## 4. MSYS / Git Bash vs Win32 Path Traps

- Git Bash / MSYS2 automatically rewrites POSIX-looking arguments (e.g. `/c/...` or `/foo`)
  into Windows paths unless `MSYS_NO_PATHCONV=1` is set.
- `schtasks /query` and `tasklist` switches like `/fo` or `/NH` can be mangled by MSYS
  path conversion. Prefer `powershell.exe` or `cmd.exe`, or set `MSYS_NO_PATHCONV=1`.
- `tasklist /FI "IMAGENAME eq ..."` is case-insensitive on Windows: filtering separately
  for `Hermes.exe` and `hermes.exe` double-counts the same processes.

## 5. Process Spawning & Lifecycle on Windows

- **`DETACHED_PROCESS` vs `CREATE_NO_WINDOW`**: Use `CREATE_NO_WINDOW` (`0x08000000`) for
  background helpers that still need a hidden console; use `DETACHED_PROCESS` (`0x00000008`)
  only when the child must not inherit any console.
- **Scheduled task timeouts**: Set `ExecutionTimeLimit` to `PT0S` for long-running
  daemons; otherwise Windows Task Scheduler kills them after 72 hours by default.
- **Never use `os.kill(pid, 0)`** on Windows to probe process liveness: on Win32,
  `os.kill` calls `TerminateProcess` or `GenerateConsoleCtrlEvent` and can kill or
  corrupt the target. Use `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, ...)` or
  `Get-CimInstance Win32_Process`.
- **Bytecode suppression**: Always run Python tools with `PYTHONDONTWRITEBYTECODE=1`
  and `python -B` so `__pycache__` / `.pyc` files are not left behind in clean
  distribution directories.

## 6. Encoding, Escaping, and `st_ctime_ns`

- Localized Windows `tasklist` and `powershell` output may contain non-UTF-8 bytes
  (e.g. CP950/Big5 or CP932). Always decode with `errors="replace"` or force UTF-8
  (`reconfigure(encoding="utf-8", errors="replace")`).
- On Windows, `os.stat().st_ctime_ns` is **file creation time**, not POSIX metadata
  change time (`ctime`). Do not use `st_ctime_ns` to detect permission or rename changes.

## 7. Update Locks, Office COM Orphans, and Non-TTY Hooks

- **Update locks**: A lingering `.hermes-update-in-progress` marker with no running
  `Hermes.exe` indicates a stalled update; check `logs/update.log` and `git status`.
- **Office COM orphans**: `WINWORD.EXE` / `EXCEL.EXE` launched via DCOM (`svchost.exe`
  parent) without a visible window can hold `WinError 32` locks indefinitely until
  terminated.
- **Non-TTY shell hooks**: Backgrounded scripts without a TTY must not prompt for
  interactive input or assume `sys.stdin.isatty()` is `True`.

## 8. Post-Recovery Verification

- Confirm the gateway process is running at `MEDIUM` integrity (`python -B zorik.py`) and no stale `.hermes-update-in-progress` marker remains.
- Run `python -B skill_eco_diag.py --json` to check consistency between `.usage.json` and the skills directory, and whether `related_skills` points to missing skills.
- Check `hermes doctor` or a quick `hermes` CLI prompt to confirm normal end-to-end operation before resuming workloads.
