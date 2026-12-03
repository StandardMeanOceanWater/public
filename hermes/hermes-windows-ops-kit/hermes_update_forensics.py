#!/usr/bin/env python3
"""Hermes update failure forensics (read-only: never modifies, deletes, or kills).

Collects evidence into a single Markdown report when a Hermes update fails or stalls:
  1. Update marker (.hermes-update-in-progress)
  2. Running process tree (Hermes.exe / hermes.exe / python.exe / node.exe)
  3. Git repository state (HEAD, origin/main, dirty working tree, lock files)
  4. Update receipts (logs/update_receipts/*.json)
  5. Update log tails (desktop-update-handoff.log, update.log, desktop.log)
  6. .env malformed-line check (line numbers and lengths only, strictly value-free)
  7. Disk space and venv availability

Usage:
    python hermes_update_forensics.py
    python hermes_update_forensics.py --home PATH --out DIR
    python hermes_update_forensics.py --stdout
"""
import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import datetime
from pathlib import Path


def sh(cmd, timeout=30):
    """Run external command with replacement decoding for localized Windows output."""
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, errors="replace",
            timeout=timeout, shell=isinstance(cmd, str),
        )
        out = (r.stdout or "") + (r.stderr or "")
        return out.strip()
    except Exception as e:
        return "ERR: %s" % e


def _default_hermes_home():
    """Return platform default Hermes home (%LOCALAPPDATA%\\hermes on Windows, ~/.hermes otherwise)."""
    suffix = os.environ.get("HERMES_DATA_DIR_SUFFIX", "")
    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_appdata) if local_appdata else Path.home() / "AppData" / "Local"
        return str(base / ("hermes" + suffix))
    return str(Path.home() / (".hermes" + suffix))


def pick_home(explicit=None):
    """Resolve Hermes home: --home -> HERMES_HOME -> %LOCALAPPDATA%\\hermes (win32) or ~/.hermes."""
    if explicit:
        target = explicit
    else:
        env_home = os.environ.get("HERMES_HOME", "").strip()
        target = env_home if env_home else _default_hermes_home()
    if target and os.path.isdir(target) and (
        os.path.exists(os.path.join(target, "config.yaml"))
        or os.path.isdir(os.path.join(target, "hermes-agent"))
    ):
        return os.path.abspath(target)
    return None


def redact_text(text, username, mask=True, hostname=None):
    """Redact C:\\Users\\<actual_user>, standalone username, and hostname when masking is active."""
    if not mask:
        return text
    out = text
    if username:
        pattern = re.compile(r"(?i)([A-Za-z]:[\\/]+Users[\\/]+)" + re.escape(username) + r"(?=[\\/]|$|\s|['\"`])")
        out = pattern.sub(lambda m: m.group(1).replace("/", "\\").rstrip("\\") + "\\<you>", out)
        user_pat = re.compile(r"(?i)(?<![A-Za-z0-9])" + re.escape(username) + r"(?![A-Za-z0-9])")
        out = user_pat.sub("<you>", out)
    if hostname and hostname != "?":
        host_pat = re.compile(r"(?i)(?<![A-Za-z0-9])" + re.escape(hostname) + r"(?![A-Za-z0-9])")
        out = host_pat.sub("<redacted-host>", out)
    return out


def check_env_lines(env_path):
    """Value-free .env check: returns (line_count, missing_eq, empty_key) with (line_no, length)."""
    with open(env_path, "rb") as f:
        lines = f.read().decode("utf-8", errors="replace").split("\n")
    bad = [
        (i, len(l))
        for i, l in enumerate(lines, 1)
        if l.strip() and not l.lstrip().startswith("#") and "=" not in l
    ]
    namebad = [
        (i, len(l))
        for i, l in enumerate(lines, 1)
        if l.strip() and not l.lstrip().startswith("#") and "=" in l and not l.split("=", 1)[0].strip()
    ]
    return len(lines), bad, namebad


def tail(p, n):
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            return [l.rstrip() for l in f.readlines()[-n:]]
    except Exception as e:
        return ["(unreadable %s: %s)" % (p, e)]


def newest(pattern, n=5):
    fs = sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True)[:n]
    return [(f, datetime.fromtimestamp(os.path.getmtime(f)).strftime("%m-%d %H:%M")) for f in fs]


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="Hermes update failure forensics (read-only)")
    ap.add_argument("--home", help="Hermes home directory (default: $HERMES_HOME, %%LOCALAPPDATA%%\\hermes on Windows, or ~/.hermes)")
    ap.add_argument("--out", help="Output directory for report (default: system temp / hermes-forensics)")
    ap.add_argument("--stdout", action="store_true", help="Print report to stdout only (do not write file)")
    ap.add_argument("--include-host-info", action="store_true", help="Include unmasked host/user names in report")
    a = ap.parse_args(argv)

    mask = not a.include_host_info
    actual_host = os.environ.get("COMPUTERNAME", "?")
    actual_user = os.environ.get("USERNAME", "") or os.environ.get("USER", "")
    disp_host = actual_host if not mask else "<REDACTED_HOST>"
    disp_user = (actual_user or "?") if not mask else "<REDACTED_USER>"

    home = pick_home(a.home)
    L = []
    w = L.append
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    w("# Hermes Update Forensics Report")
    w("")
    w("- Timestamp: %s" % stamp)
    w("- Host: %s (User: %s)" % (disp_host, disp_user))
    w("- Hermes home: %s" % (redact_text(home, actual_user, mask, actual_host) if home else "**not found** (use --home)"))
    if not home:
        w("\nHermes home not found. Re-run with `--home <path>`.")
        print("\n".join(L))
        return 1

    marker = os.path.join(home, ".hermes-update-in-progress")
    logs = os.path.join(home, "logs")
    repo = os.path.join(home, "hermes-agent")

    # --- 1. Update marker ---
    w("\n## 1. Update Marker")
    if os.path.exists(marker):
        try:
            with open(marker, encoding="utf-8", errors="replace") as f:
                body = f.read().strip()
        except Exception:
            body = "(unreadable)"
        w("- `%s` **present** (content: %s)" % (
            redact_text(marker, actual_user, mask, actual_host),
            redact_text(body.replace("\n", " / "), actual_user, mask, actual_host),
        ))
    else:
        w("- marker absent (no update currently marked in progress)")

    # --- 2. Processes ---
    w("\n## 2. Running Processes")
    try:
        tl = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
        )
        tl_ok = (tl.returncode == 0)
        out = tl.stdout if tl_ok else ""
    except Exception:
        tl_ok = False
        out = ""
    if not tl_ok:
        w("- Process list unavailable (`tasklist` failed)")
    else:
        cnt = Counter()
        for l in out.splitlines():
            if l.startswith('"'):
                cnt[l.split('","')[0].strip('"')] += 1
        for name, note in [
            ("Hermes.exe", "Desktop app"),
            ("hermes.exe", "CLI shim"),
            ("python.exe", "Backend / agent / kernel"),
            ("node.exe", "MCP / frontend"),
        ]:
            w("- %-12s running: %2d  (%s)" % (name, cnt.get(name, 0), note))
        w("- Total processes: %d" % sum(cnt.values()))
        if cnt.get("Hermes.exe", 0) == 0:
            w("  - Desktop app is not running")
    w("\nCommand lines for Hermes / python / node:")
    ps = (
        "Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'Hermes|hermes|python|node' } | "
        "Select-Object ProcessId,ParentProcessId,Name,CommandLine | Format-Table -AutoSize | Out-String -Width 250"
    )
    out = sh(["powershell", "-NoProfile", "-Command", ps], timeout=60)
    w("```")
    for l in (out.splitlines()[:40] if out else ["(no output)"]):
        w(redact_text(l, actual_user, mask, actual_host))
    w("```")

    # --- 3. Git state ---
    w("\n## 3. Git Repository State")
    if os.path.isdir(os.path.join(repo, ".git")):
        for label, args in [
            ("HEAD", ["git", "-C", repo, "log", "-1", "--format=%h %ci %s"]),
            ("origin/main", ["git", "-C", repo, "log", "-1", "--format=%h %ci %s", "origin/main"]),
            ("ahead/behind", ["git", "-C", repo, "rev-list", "--left-right", "--count", "HEAD...origin/main"]),
            ("branch", ["git", "-C", repo, "branch", "--show-current"]),
            ("working tree (empty=clean)", ["git", "-C", repo, "status", "--porcelain"]),
        ]:
            w("- %s: `%s`" % (label, redact_text(sh(args) or "(empty)", actual_user, mask, actual_host)[:400]))
        inprog = [
            x for x in ["MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "index.lock"]
            if os.path.exists(os.path.join(repo, ".git", x))
        ]
        w("- in-progress git ops: %s" % (inprog or "none"))
    else:
        w("- `%s/.git` does not exist" % redact_text(repo, actual_user, mask, actual_host))

    # --- 4. Update receipts ---
    w("\n## 4. Update Receipts")
    recs = newest(os.path.join(logs, "update_receipts", "*.json"), 5)
    if not recs:
        w("- No receipts found")
    for f, mt in recs:
        try:
            with open(f, encoding="utf-8", errors="replace") as fp:
                d = json.load(fp)
            line = "- `%s` [%s] kind=%s outcome=%s exit=%s finished=%s warnings=%s" % (
                os.path.basename(f), mt, d.get("kind"), d.get("outcome"),
                d.get("exit_code"), d.get("finished_at"), d.get("warnings"),
            )
            w(redact_text(line, actual_user, mask, actual_host))
        except Exception as e:
            line = "- `%s` [%s] (parse error: %s)" % (os.path.basename(f), mt, e)
            w(redact_text(line, actual_user, mask, actual_host))

    # --- 5. Log tails ---
    for name, n in [("desktop-update-handoff.log", 60), ("update.log", 40), ("desktop.log", 25)]:
        p = os.path.join(logs, name)
        w("\n## 5. Log Tail `%s`" % name)
        if not os.path.exists(p):
            w("- does not exist")
            continue
        w("- modified: %s (%d bytes)" % (
            datetime.fromtimestamp(os.path.getmtime(p)).strftime("%Y-%m-%d %H:%M:%S"),
            os.path.getsize(p),
        ))
        w("```")
        for l in tail(p, n):
            w(redact_text(l, actual_user, mask, actual_host)[:300])
        w("```")

    # --- 6. .env malformed lines (value-free) ---
    w("\n## 6. .env Syntax Check (line numbers and lengths only)")
    env = os.path.join(home, ".env")
    if os.path.exists(env):
        try:
            line_count, bad, namebad = check_env_lines(env)
            w("- total lines: %d" % line_count)
            w("- lines without `=`: %s" % (bad or "none"))
            w("- lines with `=` but empty key: %s" % (namebad or "none"))
        except Exception as e:
            w("- read failed: %s" % e)
    else:
        w("- no `.env` file")

    # --- 7. Disk space & venv ---
    w("\n## 7. Disk Space & Venv")
    for drive in sorted({os.path.splitdrive(home)[0] + "\\", "C:\\"}):
        try:
            u = shutil.disk_usage(drive)
            w("- %s free %.1f GB / %.1f GB (%.0f%% used)" % (
                drive, u.free / 2**30, u.total / 2**30, 100 * u.used / u.total,
            ))
        except Exception as e:
            w("- %s unreadable: %s" % (drive, e))
    venv = os.path.join(repo, "venv", "Scripts", "python.exe")
    w("- venv python: %s" % ("present" if os.path.exists(venv) else "**missing**"))
    if os.path.exists(venv):
        w("- venv probe: `%s`" % (sh([venv, "-c", "import sys;print(sys.version)"])[:200] or "(no output)"))

    report = "\n".join(L)
    if a.stdout:
        print(report)
        return 0

    outdir = Path(a.out) if a.out else Path(tempfile.gettempdir()) / "hermes-forensics"
    outdir.mkdir(parents=True, exist_ok=True)
    outfile = outdir / ("hermes_update_forensics_%s.md" % datetime.now().strftime("%Y%m%d_%H%M%S"))
    outfile.write_text(report, encoding="utf-8")
    print(report)
    print("\nReport saved: %s" % redact_text(str(outfile), actual_user, mask, actual_host))
    return 0


if __name__ == "__main__":
    sys.exit(main())
