#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""who_locks_file.py -- Identify which process locks a file on Windows.

Combines two user-mode mechanisms without requiring Sysinternals handle.exe:
  1) Windows Restart Manager API (rstrtmgr.dll: RmStartSession,
     RmRegisterResources, RmGetList, RmEndSession) to query processes holding
     open handles to the target file.
  2) Win32_Process CIM scan (CommandLine, ParentProcessId, CreationDate) to
     match command-line arguments and flag svchost.exe COM automation orphans
     and common office/viewer processes.

Scope note: Restart Manager reports user-mode processes with registered file
handles; kernel/driver-level locks or memory-mapped sections without open
handles may not appear in RmGetList.

Usage:
  python who_locks_file.py "<path>" [--json]
"""
import argparse
import ctypes
import json
import os
import subprocess
import sys

PS = (
    "Get-CimInstance Win32_Process | "
    "Select-Object ProcessId,ParentProcessId,Name,CreationDate,CommandLine | "
    "ConvertTo-Json -Compress"
)
WATCH = (
    "winword", "excel", "powerpnt", "pdfxcview", "acrobat", "acrord32",
    "soffice", "sumatra", "foxitpdf", "notepad", "code",
)


def restart_manager_pids(full_path):
    """Query Windows Restart Manager (rstrtmgr.dll) for PIDs locking full_path.

    Returns a list of dicts: [{"pid": int, "app_name": str, "service_name": str}].
    Returns [] on non-Windows platforms or if Restart Manager cannot open/query.
    """
    if sys.platform != "win32":
        return []
    from ctypes import wintypes

    CCH_RM_SESSION_KEY = 32
    CCH_RM_MAX_APP_NAME = 255
    CCH_RM_MAX_SVC_NAME = 63
    ERROR_MORE_DATA = 234

    class RM_UNIQUE_PROCESS(ctypes.Structure):
        _fields_ = [
            ("dwProcessId", wintypes.DWORD),
            ("ProcessStartTime", wintypes.FILETIME),
        ]

    class RM_PROCESS_INFO(ctypes.Structure):
        _fields_ = [
            ("Process", RM_UNIQUE_PROCESS),
            ("strAppName", wintypes.WCHAR * (CCH_RM_MAX_APP_NAME + 1)),
            ("strServiceShortName", wintypes.WCHAR * (CCH_RM_MAX_SVC_NAME + 1)),
            ("ApplicationType", wintypes.UINT),
            ("AppStatus", wintypes.ULONG),
            ("TSSessionId", wintypes.DWORD),
            ("bRestartable", wintypes.BOOL),
        ]

    try:
        rstrtmgr = ctypes.windll.rstrtmgr
    except Exception:
        return []

    session = wintypes.DWORD(0)
    session_key = ctypes.create_unicode_buffer(CCH_RM_SESSION_KEY + 1)
    if rstrtmgr.RmStartSession(ctypes.byref(session), 0, session_key) != 0:
        return []
    try:
        files = (wintypes.LPCWSTR * 1)(full_path)
        if rstrtmgr.RmRegisterResources(session, 1, files, 0, None, 0, None) != 0:
            return []
        needed = wintypes.UINT(0)
        count = wintypes.UINT(0)
        reasons = wintypes.DWORD(0)
        rc = rstrtmgr.RmGetList(session, ctypes.byref(needed), ctypes.byref(count), None, ctypes.byref(reasons))
        if rc == 0 or needed.value == 0:
            return []
        if rc != ERROR_MORE_DATA:
            return []
        buf = (RM_PROCESS_INFO * needed.value)()
        count = wintypes.UINT(needed.value)
        rc = rstrtmgr.RmGetList(session, ctypes.byref(needed), ctypes.byref(count), buf, ctypes.byref(reasons))
        if rc != 0:
            return []
        results = []
        for i in range(count.value):
            info = buf[i]
            results.append({
                "pid": int(info.Process.dwProcessId),
                "app_name": info.strAppName,
                "service_name": info.strServiceShortName,
            })
        return results
    finally:
        rstrtmgr.RmEndSession(session)


def redact_cmdline(text, username=None):
    import getpass
    import re

    if not text:
        return text
    user = username if username is not None else (os.environ.get("USERNAME") or getpass.getuser())
    if user:
        text = re.sub(
            rf"(?i)([A-Za-z]:\\Users\\){re.escape(user)}(?=[\\/]|$|\s|['\"`])",
            r"\1<USER>",
            text,
        )
    text = re.sub(
        r"(?i)(--?(?:api[_-]?key|apikey|token|secret|password|passwd)(?:=|\s+))(?:\"[^\"]*\"|'[^']*'|\S+)",
        r"\1<REDACTED>",
        text,
    )
    return text


def procs():
    if sys.platform != "win32":
        return []
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", PS],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
        ).stdout
        data = json.loads(out) if out and out.strip() else []
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return []
    return data if isinstance(data, list) else [data]


def analyze(path):
    full = os.path.abspath(path)
    base = os.path.basename(full)
    exists = os.path.exists(full)

    writable = None
    lock_error = None
    if exists:
        try:
            with open(full, "r+b"):
                pass
            writable = True
        except Exception as e:
            writable = False
            lock_error = f"{type(e).__name__}: {e}"

    rm_hits = restart_manager_pids(full) if exists else []
    rm_by_pid = {r["pid"]: r for r in rm_hits}

    allp = procs()
    by_pid = {p["ProcessId"]: p for p in allp if "ProcessId" in p}

    me, chain = os.getpid(), set()
    while me and me in by_pid and me not in chain:
        chain.add(me)
        me = by_pid[me].get("ParentProcessId")

    hits = {}
    for pid, rm in rm_by_pid.items():
        if pid in chain:
            continue
        p = by_pid.get(pid, {"ProcessId": pid, "Name": rm.get("app_name", "?")})
        parent = p.get("ParentProcessId")
        pname = (by_pid.get(parent) or {}).get("Name", "?")
        hits[pid] = {
            "pid": pid,
            "name": p.get("Name") or rm.get("app_name", "?"),
            "app_name": rm.get("app_name", ""),
            "service_name": rm.get("service_name", ""),
            "creation_date": p.get("CreationDate"),
            "command_line": redact_cmdline(p.get("CommandLine") or ""),
            "parent_pid": parent,
            "parent_name": pname,
            "com_orphan": pname.lower() == "svchost.exe",
            "sources": ["restart_manager"],
        }

    suspects = []
    for p in allp:
        pid = p.get("ProcessId")
        if pid in chain:
            continue
        cmd = p.get("CommandLine") or ""
        if base and base in cmd:
            if pid in hits:
                hits[pid]["sources"].append("cmdline")
            else:
                parent = p.get("ParentProcessId")
                pname = (by_pid.get(parent) or {}).get("Name", "?")
                hits[pid] = {
                    "pid": pid,
                    "name": p.get("Name", "?"),
                    "app_name": "",
                    "service_name": "",
                    "creation_date": p.get("CreationDate"),
                    "command_line": redact_cmdline(cmd),
                    "parent_pid": parent,
                    "parent_name": pname,
                    "com_orphan": pname.lower() == "svchost.exe",
                    "sources": ["cmdline"],
                }
        elif pid not in hits and p.get("Name", "").lower().replace(".exe", "") in WATCH:
            suspects.append({
                "pid": pid,
                "name": p.get("Name", "?"),
                "creation_date": p.get("CreationDate"),
                "command_line": redact_cmdline(cmd)[:160],
            })

    return {
        "path": full,
        "exists": exists,
        "writable": writable,
        "lock_error": lock_error,
        "hits": list(hits.values()),
        "suspects": suspects,
    }


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="Identify which process locks a file on Windows")
    ap.add_argument("path", help="Target file path")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    args = ap.parse_args(argv)

    res = analyze(args.path)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    print(f"Target: {res['path']}")
    print(f"Exists: {res['exists']}")
    if res["exists"]:
        print(f"Writable: {'yes' if res['writable'] else 'no -> ' + str(res['lock_error'])}")

    if res["hits"]:
        print("\nProcesses holding or referencing this file:")
        for h in res["hits"]:
            src = "+".join(h["sources"])
            print(f"  PID {h['pid']}  {h['name']}  [{src}]  started={h['creation_date']}")
            if h["command_line"]:
                print(f"    cmd: {h['command_line']}")
            extra = " (svchost=DCOM/COM automation, likely an unclosed script orphan)" if h["com_orphan"] else ""
            print(f"    parent PID {h['parent_pid']} = {h['parent_name']}{extra}")
    else:
        print("\nNo matching process found via Restart Manager or CommandLine (could be a kernel/driver lock).")

    if res["suspects"]:
        print("\nOther open office/viewer processes (clues only):")
        for s in res["suspects"]:
            print(f"  PID {s['pid']}  {s['name']}  started={s['creation_date']}  {s['command_line']}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
