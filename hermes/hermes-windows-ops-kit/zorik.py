#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Hermes gateway elevation recovery tool (Windows).

Diagnoses and recovers from the `gateway_elevated` failure mode where the
Hermes gateway is running at HIGH/SYSTEM integrity and the non-elevated
desktop client cannot connect.

Usage:
  python %(prog)s          Diagnose (read-only)
  python %(prog)s --fix    Recover (stop elevated gateway + restart via non-elevated scheduled task)

Uses Python standard library only. Run directly in a terminal (not through an
agent/gateway, since an agent running on the gateway cannot rescue itself).
"""

import argparse
import ctypes
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    from ctypes import wintypes
else:
    wintypes = None

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TokenIntegrityLevel = 25
RID_NAMES = {0x1000: "LOW", 0x2000: "MEDIUM", 0x3000: "HIGH", 0x4000: "SYSTEM"}


def _default_hermes_home():
    """Return platform default Hermes home (%LOCALAPPDATA%\\hermes on Windows, ~/.hermes otherwise)."""
    suffix = os.environ.get("HERMES_DATA_DIR_SUFFIX", "")
    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_appdata) if local_appdata else Path.home() / "AppData" / "Local"
        return (base / ("hermes" + suffix)).resolve()
    return (Path.home() / (".hermes" + suffix)).resolve()


def resolve_home(explicit=None):
    """Resolve Hermes home directory: --home -> HERMES_HOME -> %LOCALAPPDATA%\\hermes (win32) or ~/.hermes."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return _default_hermes_home()


def resolve_hermes_exe(home):
    """Resolve hermes.exe under <home>/bin/hermes.exe, falling back to PATH."""
    candidate = Path(home) / "bin" / "hermes.exe"
    if candidate.exists():
        return str(candidate)
    return shutil.which("hermes") or str(candidate)


def get_integrity(pid):
    """Return process integrity level (LOW/MEDIUM/HIGH/SYSTEM), or None on failure."""
    if sys.platform != "win32" or not hasattr(ctypes, "windll"):
        return None
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    advapi32.GetSidSubAuthorityCount.restype = ctypes.c_void_p
    advapi32.GetSidSubAuthority.restype = ctypes.c_void_p
    advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h_proc:
        return None
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(h_proc, TOKEN_QUERY, ctypes.byref(token)):
        kernel32.CloseHandle(h_proc)
        return None
    needed = wintypes.DWORD(0)
    advapi32.GetTokenInformation(token, TokenIntegrityLevel, None, 0, ctypes.byref(needed))
    if needed.value == 0:
        kernel32.CloseHandle(token)
        kernel32.CloseHandle(h_proc)
        return None
    buf = ctypes.create_string_buffer(needed.value)
    ok = advapi32.GetTokenInformation(token, TokenIntegrityLevel, buf, needed.value, ctypes.byref(needed))
    kernel32.CloseHandle(token)
    kernel32.CloseHandle(h_proc)
    if not ok:
        return None
    sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p)).contents.value
    if not sid:
        return None
    sub_count = ctypes.cast(
        advapi32.GetSidSubAuthorityCount(sid), ctypes.POINTER(ctypes.c_ubyte)
    ).contents.value
    rid = ctypes.cast(
        advapi32.GetSidSubAuthority(sid, sub_count - 1), ctypes.POINTER(ctypes.c_uint32)
    ).contents.value
    return RID_NAMES.get(rid, "RID_%X" % rid)


def _ps(cmd_list):
    return subprocess.run(cmd_list, capture_output=True, text=True, errors="replace")


def find_gateway_pid():
    """Find the python.exe PID running `gateway run`, or None. Raises RuntimeError on query failure."""
    r = _ps([
        "powershell", "-NoProfile", "-Command",
        "Get-CimInstance Win32_Process -Filter \"name='python.exe'\" | "
        "Where-Object { $_.CommandLine -like '*gateway run*' } | "
        "Select-Object -First 1 -ExpandProperty ProcessId",
    ])
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or f"exit {r.returncode}").strip())
    try:
        return int(r.stdout.strip())
    except ValueError:
        return None


def desktop_symptom(home):
    """Check desktop.log for the gateway_elevated fingerprint."""
    desktop_log = Path(home) / "logs" / "desktop.log"
    try:
        with open(desktop_log, "r", encoding="utf-8", errors="replace") as f:
            return "gateway_elevated" in f.read()
    except OSError:
        return False


def find_gateway_task():
    """Find the gateway scheduled task name (Hermes_Gateway_*), or None. Raises RuntimeError on query failure."""
    import csv

    r = _ps(["schtasks", "/query", "/fo", "CSV", "/nh"])
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or f"exit {r.returncode}").strip())
    for row in csv.reader(r.stdout.splitlines()):
        if not row:
            continue
        name = row[0].strip().lstrip("\\")
        if "hermes_gateway" in name.lower():
            return name
    return None


def is_admin():
    if sys.platform != "win32" or not hasattr(ctypes, "windll"):
        return False
    try:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False


def diagnose(home):
    print("=== Hermes Gateway Elevation Diagnosis ===")
    print("Hermes home: %s" % home)
    try:
        pid = find_gateway_pid()
    except RuntimeError as exc:
        print("FAIL: CIM process query failed: %s" % exc)
        return 1
    integ = None
    if not pid:
        print("FAIL: gateway process not found (may not be running, or not gateway_elevated)")
    else:
        integ = get_integrity(pid)
        print("gateway process: PID=%s  integrity=%s" % (pid, integ))
        if integ in ("HIGH", "SYSTEM"):
            print("-> gateway is elevated (%s); non-elevated desktop client cannot connect (gateway_elevated)." % integ)
        else:
            print("-> gateway is not elevated (%s). If desktop still fails, check other causes." % integ)
    print("desktop.log historical gateway_elevated fingerprint: %s" % ("present" if desktop_symptom(home) else "absent"))
    if integ in ("HIGH", "SYSTEM"):
        print()
        print(
            'To fix: "%s" "%s" --home "%s" --fix  (requires Administrator terminal; Telegram will pause 10-30s)'
            % (sys.executable, Path(__file__).resolve(), home)
        )
    return 0


def fix(home):
    if not is_admin():
        print("FAIL: --fix requires an Administrator terminal to stop an elevated gateway.")
        return 1
    try:
        task = find_gateway_task()
    except RuntimeError as exc:
        print("FAIL: schtasks /query failed: %s" % exc)
        return 1
    if not task:
        print("FAIL: gateway scheduled task (Hermes_Gateway_*) not found; reboot manually.")
        return 1
    hermes_exe = resolve_hermes_exe(home)
    try:
        old_pid = find_gateway_pid()
    except RuntimeError as exc:
        print("FAIL: CIM process query failed: %s" % exc)
        return 1
    stopped_pid = None
    if old_pid:
        integ = get_integrity(old_pid)
        if integ in ("HIGH", "SYSTEM"):
            print("Stopping elevated gateway (PID=%s, integrity=%s)..." % (old_pid, integ))
            r = _ps([hermes_exe, "gateway", "stop", "--yes"])
            out = (r.stdout or "").strip() or (r.stderr or "").strip()
            print(out or "(no output)")
            stopped_pid = old_pid
            for _ in range(15):
                if find_gateway_pid() != stopped_pid:
                    break
                time.sleep(1)
        else:
            print("Gateway (PID=%s) is not elevated (integrity=%s); skipping stop." % (old_pid, integ))
    else:
        print("Gateway process not found; skipping stop.")
    print("Restarting gateway via non-elevated scheduled task: %s" % task)
    r = _ps(["schtasks", "/run", "/tn", task])
    print((r.stdout or "").strip() or (r.stderr or "").strip())
    if r.returncode != 0:
        print("FAIL: schtasks /run failed (exit=%s)." % r.returncode)
        return 1
    new_pid = None
    for _ in range(30):
        cand = find_gateway_pid()
        if cand and cand != stopped_pid:
            new_pid = cand
            break
        time.sleep(1)
    if not new_pid:
        print("FAIL: gateway did not restart within 30s. Check gateway.log.")
        return 1
    new_integ = get_integrity(new_pid)
    if new_integ in ("HIGH", "SYSTEM"):
        print("FAIL: gateway restarted elevated (PID=%s, integrity=%s)." % (new_pid, new_integ))
        return 1
    if new_integ != "MEDIUM":
        print("FAIL: gateway restarted with unexpected integrity (PID=%s, integrity=%s)." % (new_pid, new_integ))
        return 1
    print("OK: new gateway running (PID=%s, integrity=%s)." % (new_pid, new_integ))
    print("\nDone. Once gateway stabilizes, launch desktop Hermes normally.")
    print("Verify: gateway.log should contain 'telegram connected'.")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog=Path(sys.argv[0]).name,
        description="Hermes gateway elevation recovery tool (Windows)",
        usage="%(prog)s [--home PATH] [--fix]",
    )
    ap.add_argument("--home", help="Hermes home directory (default: $HERMES_HOME, %%LOCALAPPDATA%%\\hermes on Windows, or ~/.hermes)")
    ap.add_argument("--fix", action="store_true", help="Stop elevated gateway and restart via non-elevated task")
    args = ap.parse_args(argv)
    home = resolve_home(args.home)
    return fix(home) if args.fix else diagnose(home)


if __name__ == "__main__":
    sys.exit(main())
