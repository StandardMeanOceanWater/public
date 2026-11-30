#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""orphan_residue_scan.py -- READ-ONLY scan for leftovers of uninstalled programs.

Uses winreg + os.path and finishes in seconds.

Checks (nothing is ever modified):
  1a  dead ProgIDs        HKLM/HKCU\\SOFTWARE\\Classes\\<progid>\\shell\\<verb>\\command -> missing exe
  1b  dead .ext assoc     <hive>\\...\\Classes\\.ext  default value -> non-existent ProgID
  1c  dead OpenWithProgids entries
  2   uninstall entries   InstallLocation / uninstaller executable gone
  3   firewall rules      App= path gone  (read from the raw store, no netsh)
  4   services            ImagePath executable gone
  5   scheduled tasks     action executable gone
  6   Run / RunOnce       target gone
  7   App Paths           default value target gone
"""
import argparse
import json
import os
import re
import string
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

try:
    import winreg
    HKLM = winreg.HKEY_LOCAL_MACHINE
    HKCU = winreg.HKEY_CURRENT_USER
except ImportError:
    winreg = None
    HKLM = None
    HKCU = None

EXE_EXT = re.compile(r'(?i)\.(exe|com|bat|cmd)$')
SYSTEM_PATH = re.compile(r'(?i)^[A-Z]:\\(Windows|Program Files\\Windows|Program Files \(x86\)\\Windows)\\')
BUILTIN_PROGID = re.compile(
    r'(?i)^(txtfile|pngfile|jpegfile|giffile|bmpfile|htmlfile|inifile|regfile|'
    r'batfile|cmdfile|exefile|comfile|scrfile|fonfile|wordpad|Applications)$'
)


def get_mounted_drives():
    """Return set of uppercase mounted drive letters (e.g. {'C', 'D'})."""
    drives = set()
    for letter in string.ascii_uppercase:
        if os.path.exists(f"{letter}:\\"):
            drives.add(letter)
    return drives


def open_key(root, path):
    if winreg is None or root is None:
        return None
    try:
        return winreg.OpenKey(root, path)
    except OSError:
        return None


def vals(key):
    out = {}
    i = 0
    while True:
        try:
            n, d, _t = winreg.EnumValue(key, i)
        except OSError:
            break
        out[n or ''] = d
        i += 1
    return out


def subs(key):
    out = []
    i = 0
    while True:
        try:
            out.append(winreg.EnumKey(key, i))
        except OSError:
            break
        i += 1
    return out


def norm_target(s):
    """Turn a command line into the executable path it starts."""
    if not s:
        return None
    s = str(s).strip()
    m = re.match(r'^"([^"]+)"', s)
    if m:
        return m.group(1).strip()
    m = re.match(r'(?i)^(.+?\.(?:exe|com|bat|cmd))(\s|$)', s)
    if m:
        return m.group(1).strip()
    return s


def classify_target(raw_path, mounted=None):
    """Classify a raw path/command as 'ok', 'unmounted', or 'missing'."""
    q = norm_target(raw_path)
    if not q:
        return 'ok'
    q = os.path.expandvars(q)
    if re.search(r'(?i)^\\?%?SystemRoot%?', q):
        sys_root = os.environ.get('SystemRoot') or r'C:\Windows'
        q = re.sub(r'(?i)^\\?%?SystemRoot%?', lambda _m: sys_root, q)
    if not re.match(r'^[A-Za-z]:\\', q) and not q.startswith('\\\\'):
        return 'ok'
    if SYSTEM_PATH.match(q):
        return 'ok'
    if re.match(r'^[A-Za-z]:\\', q):
        drive = q[0].upper()
        if mounted is None:
            mounted = get_mounted_drives()
        if drive not in mounted:
            return 'unmounted'
    return 'ok' if os.path.exists(q) else 'missing'


def target_exists(s, mounted=None, skipped=None, context=''):
    """Return True if target exists or is on an unmounted drive (recording skipped)."""
    status = classify_target(s, mounted=mounted)
    if status == 'unmounted':
        if skipped is not None:
            skipped.append((context, str(s)))
        return True
    return status == 'ok'


def progid_exists(progid):
    if not progid:
        return True
    if BUILTIN_PROGID.match(progid):
        return True
    for root in (HKLM, HKCU):
        k = open_key(root, r'SOFTWARE\Classes\%s' % progid) if root is HKLM else open_key(root, r'Software\Classes\%s' % progid)
        if k:
            winreg.CloseKey(k)
            return True
    return False


def scan_classes(root, hive, dead_progid, dead_ext, dead_openwith, progid_cache, mounted, skipped):
    classes = open_key(root, r'SOFTWARE\Classes') if hive == 'HKLM' else open_key(root, r'Software\Classes')
    if not classes:
        return
    for name in subs(classes):
        if not name.startswith('.'):
            try:
                sk = winreg.OpenKey(classes, name + r'\shell')
            except OSError:
                sk = None
            if sk:
                for verb in subs(sk):
                    try:
                        ck = winreg.OpenKey(sk, verb + r'\command')
                    except OSError:
                        continue
                    cv = vals(ck)
                    winreg.CloseKey(ck)
                    cmd = cv.get('')
                    if cmd and EXE_EXT.search(norm_target(cmd) or '') and not target_exists(
                        cmd, mounted=mounted, skipped=skipped, context=f'1a {hive}\\{name}\\{verb}'
                    ):
                        dead_progid.append((hive, name, verb, cmd))
                winreg.CloseKey(sk)
            continue
        try:
            ek = winreg.OpenKey(classes, name)
        except OSError:
            continue
        ev = vals(ek)
        prog = str(ev.get('', '') or '')
        if prog:
            if prog not in progid_cache:
                progid_cache[prog] = progid_exists(prog)
            if not progid_cache[prog]:
                dead_ext.append((hive, name, prog))
        ow = None
        try:
            ow = winreg.OpenKey(ek, 'OpenWithProgids')
        except OSError:
            pass
        if ow:
            for pn in vals(ow):
                if not pn:
                    continue
                if pn not in progid_cache:
                    progid_cache[pn] = progid_exists(pn)
                if not progid_cache[pn]:
                    dead_openwith.append((hive, name, pn))
            winreg.CloseKey(ow)
        winreg.CloseKey(ek)
    winreg.CloseKey(classes)


def scan_uninstall(root, hive, out, mounted, skipped):
    for path in (
        r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall',
        r'SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall',
    ):
        if hive == 'HKCU':
            if 'WOW6432Node' in path:
                continue
            base = open_key(root, r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall')
        else:
            base = open_key(root, path)
        if not base:
            continue
        for guid in subs(base):
            try:
                k = winreg.OpenKey(base, guid)
            except OSError:
                continue
            v = vals(k)
            winreg.CloseKey(k)
            name = str(v.get('DisplayName', '') or '')
            if not name:
                continue
            inst = str(v.get('InstallLocation', '') or '').strip()
            un = str(v.get('UninstallString', '') or '') or str(v.get('QuietUninstallString', '') or '')
            reasons = []
            if inst:
                st_inst = classify_target(inst, mounted=mounted)
                if st_inst == 'unmounted':
                    skipped.append((f'2 {hive} {name} (InstallLocation)', inst))
                elif st_inst == 'missing':
                    reasons.append('InstallLocation=%s' % inst)
            if un and 'msiexec' not in un.lower():
                st_un = classify_target(un, mounted=mounted)
                if st_un == 'unmounted':
                    skipped.append((f'2 {hive} {name} (UninstallString)', un))
                elif st_un == 'missing':
                    reasons.append('uninstaller=%s' % norm_target(un))
            if reasons:
                out.append((hive, name, v.get('DisplayVersion', ''), '; '.join(reasons)))


def scan_firewall(out, mounted, skipped):
    """Read the raw rule store instead of netsh."""
    roots = [
        r'SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules',
        r'SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\DomainProfile\FirewallRules',
        r'SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\PublicProfile\FirewallRules',
        r'SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\StandardProfile\FirewallRules',
    ]
    for path in roots:
        k = open_key(HKLM, path)
        if not k:
            continue
        for _guid, data in vals(k).items():
            fields = {}
            for part in str(data).split('|'):
                if '=' in part:
                    kk, _, vv = part.partition('=')
                    fields[kk.lower()] = vv
            app = fields.get('app')
            if not app or app in ('Any', 'System', '') or app.startswith('{'):
                continue
            if not target_exists(app, mounted=mounted, skipped=skipped, context=f"3 firewall {fields.get('name', '?')}"):
                out.append((
                    fields.get('name', '?'), fields.get('dir', '?'),
                    fields.get('action', '?'), fields.get('active', '?'), app,
                ))
        winreg.CloseKey(k)


def scan_services(out, mounted, skipped):
    base = open_key(HKLM, r'SYSTEM\CurrentControlSet\Services')
    if not base:
        return
    for name in subs(base):
        try:
            k = winreg.OpenKey(base, name)
        except OSError:
            continue
        v = vals(k)
        winreg.CloseKey(k)
        img = str(v.get('ImagePath', '') or '').strip()
        if not img:
            continue
        t = norm_target(img)
        if not t or not re.match(r'^[A-Za-z]:\\', os.path.expandvars(t)):
            continue
        if re.search(r'(?i)svchost\.exe$', t):
            continue
        if not target_exists(t, mounted=mounted, skipped=skipped, context=f'4 service {name}'):
            out.append((name, str(v.get('DisplayName', '') or ''), img))
    winreg.CloseKey(base)


PS_TASKS = (
    r"Get-ScheduledTask -ErrorAction SilentlyContinue | ForEach-Object { $t = $_; "
    r"$t.Actions | ForEach-Object { if ($_.Execute) { "
    r"'{0}|{1}' -f ($t.TaskPath + $t.TaskName), $_.Execute } } }"
)


def scan_tasks(out, mounted, skipped):
    if sys.platform != 'win32':
        return
    try:
        r = subprocess.run(
            ['powershell', '-NoProfile', '-Command', PS_TASKS],
            capture_output=True, text=True, timeout=180,
            encoding='utf-8', errors='replace',
        )
    except Exception as e:
        out.append(('(scan failed)', str(e)))
        return
    for line in (r.stdout or '').splitlines():
        line = line.strip()
        if '|' not in line:
            continue
        task, _, exe = line.partition('|')
        if not target_exists(exe, mounted=mounted, skipped=skipped, context=f'5 task {task}'):
            out.append((task, str(exe)))


def scan_run(out, mounted, skipped):
    keys = [
        (HKLM, r'SOFTWARE\Microsoft\Windows\CurrentVersion\Run'),
        (HKLM, r'SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce'),
        (HKLM, r'SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Run'),
        (HKLM, r'SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\RunOnce'),
        (HKCU, r'Software\Microsoft\Windows\CurrentVersion\Run'),
        (HKCU, r'Software\Microsoft\Windows\CurrentVersion\RunOnce'),
    ]
    for root, path in keys:
        k = open_key(root, path)
        if not k:
            continue
        hive = 'HKLM' if root is HKLM else 'HKCU'
        for name, data in vals(k).items():
            if not target_exists(data, mounted=mounted, skipped=skipped, context=f'6 {hive} {name}'):
                out.append((hive, path, name, str(data)))
        winreg.CloseKey(k)


def scan_apppaths(out, mounted, skipped):
    for root, path, hive in (
        (HKLM, r'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths', 'HKLM'),
        (HKCU, r'Software\Microsoft\Windows\CurrentVersion\App Paths', 'HKCU'),
    ):
        base = open_key(root, path)
        if not base:
            continue
        for name in subs(base):
            try:
                k = winreg.OpenKey(base, name)
            except OSError:
                continue
            v = vals(k)
            winreg.CloseKey(k)
            t = str(v.get('', '') or '')
            if t and not target_exists(t, mounted=mounted, skipped=skipped, context=f'7 {hive} {name}'):
                out.append((hive, name, t))
        winreg.CloseKey(base)


def main(argv=None):
    ap = argparse.ArgumentParser(description='Read-only Windows registry/task orphan residue scan')
    ap.add_argument('--out', help='Output directory for Markdown report (default: system temp / orphan_scan)')
    ap.add_argument('--stdout', action='store_true', help='Print report to stdout only (do not write file)')
    ap.add_argument('--json', action='store_true', help='Emit JSON output')
    args = ap.parse_args(argv)

    if winreg is None:
        print('winreg is only available on Windows.', file=sys.stderr)
        return 2

    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    mounted = get_mounted_drives()
    skipped = []
    dp, de, dow = [], [], []
    cache = {}
    scan_classes(HKLM, 'HKLM', dp, de, dow, cache, mounted, skipped)
    scan_classes(HKCU, 'HKCU', dp, de, dow, cache, mounted, skipped)
    un, fw, sv, tk, rn, ap_list = [], [], [], [], [], []
    scan_uninstall(HKLM, 'HKLM', un, mounted, skipped)
    scan_uninstall(HKCU, 'HKCU', un, mounted, skipped)
    scan_firewall(fw, mounted, skipped)
    scan_services(sv, mounted, skipped)
    scan_tasks(tk, mounted, skipped)
    scan_run(rn, mounted, skipped)
    scan_apppaths(ap_list, mounted, skipped)

    counts = dict(
        progid=len(dp), ext=len(de), openwith=len(dow), uninstall=len(un),
        firewall=len(fw), services=len(sv), tasks=len(tk), run=len(rn),
        apppaths=len(ap_list), skipped_unmounted=len(skipped),
    )

    if args.json:
        payload = {
            'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'mounted_drives': sorted(mounted),
            'counts': counts,
            'dead_progid': dp,
            'dead_ext': de,
            'dead_openwith': dow,
            'uninstall': un,
            'firewall': fw,
            'services': sv,
            'tasks': tk,
            'run': rn,
            'apppaths': ap_list,
            'skipped_unmounted': skipped,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    L = []
    L.append('# Orphan residue scan (python, read-only)\n')
    L.append('- when: %s' % datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    L.append('- mode: READ-ONLY (nothing changed)')
    L.append('- mounted drives: %s' % ', '.join(sorted(mounted)))
    L.append('- scope: HKLM + HKCU, Classes / Uninstall / firewall raw store / services / tasks / Run / App Paths\n')
    L.append('## Summary\n')
    L.append('| check | count |')
    L.append('|---|---|')
    for label, n in (
        ('1a dead ProgIDs', len(dp)), ('1b dead .ext -> ProgID', len(de)),
        ('1c dead OpenWithProgids', len(dow)), ('2 uninstall entries', len(un)),
        ('3 firewall rules', len(fw)), ('4 services', len(sv)),
        ('5 scheduled tasks', len(tk)), ('6 Run/RunOnce', len(rn)),
        ('7 App Paths', len(ap_list)), ('Skipped (unmounted drive)', len(skipped)),
    ):
        L.append('| %s | %d |' % (label, n))
    L.append('')

    def sec(title, rows, fmt):
        L.append('\n## %s (%d)\n' % (title, len(rows)))
        if not rows:
            L.append('(clean)')
            return
        for r in rows:
            L.append('- ' + fmt(r))

    sec('1a. dead ProgIDs (shell command -> missing exe)', dp,
        lambda r: '%s\\SOFTWARE\\Classes\\%s  [%s]  ->  %s' % (r[0], r[1], r[2], r[3]))
    sec('1b. dead extension associations', de, lambda r: '%s  %s  ->  %s (ProgID missing)' % (r[0], r[1], r[2]))
    sec('1c. dead OpenWithProgids entries', dow, lambda r: '%s  %s  ->  %s (ProgID missing)' % (r[0], r[1], r[2]))
    sec('2. uninstall entries pointing at missing files', un,
        lambda r: '%s | %s %s | %s' % (r[0], r[1], r[2], r[3]))
    sec('3. firewall rules whose program is gone', fw,
        lambda r: '%s  [%s %s %s]  ->  %s' % r)
    sec('4. services whose ImagePath exe is gone', sv, lambda r: '%s (%s)  ->  %s' % r)
    sec('5. scheduled tasks whose action exe is gone', tk, lambda r: '%s  ->  %s' % r)
    sec('6. Run / RunOnce entries whose target is gone', rn, lambda r: '%s %s : %s = %s' % r)
    sec('7. App Paths entries whose target is gone', ap_list, lambda r: '%s %s = %s' % r)
    sec('Skipped (unmounted drive)', skipped, lambda r: '%s -> %s' % r)
    text = '\n'.join(L)

    if args.stdout:
        print(text)
        return 0

    outdir = Path(args.out) if args.out else Path(tempfile.gettempdir()) / 'orphan_scan'
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / ('orphan_py_%s.md' % ts)
    path.write_text(text, encoding='utf-8')
    print(text)
    print('\n[report] %s' % path)
    print('[counts] %s' % counts)
    return 0


if __name__ == '__main__':
    sys.exit(main())
