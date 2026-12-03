#!/usr/bin/env python3
"""release_residue_scan.py -- Pre-release residue scan for any delivery folder.

Generic and project-agnostic. Built-in rules check only universally disallowed items:
  path     author-machine absolute paths (Windows Users\<name>, /home/<name>)
  pii      email addresses, phone prefixes
  version  hand-typed version fields (gate/rule/schema/package version keys)

Project-specific codenames, personal names, or internal terms belong in an
external JSON file passed via --patterns.

Usage:
    python -B release_residue_scan.py --root <folder> [--manifest] [--patterns <json>] [--allow <str>] [--json]

Exit codes: 0 CLEAN (or all hits allowed) / 1 BLOCKED (unallowed hits or MANIFEST mismatch) / 2 bad args.
"""
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

SKIP_DIRS = {'__pycache__', '.git', '.venv', 'venv', 'node_modules', '.mypy_cache'}
TEXT_EXT = {
    '.md', '.py', '.yaml', '.yml', '.json', '.txt', '.toml', '.cfg', '.ini',
    '.ps1', '.bat', '.sh', '.html', '.css', '.js',
}

BUILTIN = [
    ('path', r'[A-Za-z]:[\\/](?:Users|Documents and Settings)[\\/][^\s\\/:"\'`<>|]+'),
    ('path', r'(?<![\w])/(?:home|Users)/[^\s/:"\'`<>|]+(?:/|$)'),
    ('pii', r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'),
    ('pii', r'\x2b886'),
    ('version', r'\bspec_version\b'),
    ('version', r'\b(?:gate|rule|schema|package)_version["\']?\s*[:=]'),
]


def load_patterns(path):
    """Load external JSON: {"patterns": [{"category": "...", "regex": "..."}], "allow": [...]}."""
    if not path:
        return [], []
    data = json.loads(Path(path).expanduser().read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError('patterns JSON root must be an object')
    raw_pats = data.get('patterns', [])
    if not isinstance(raw_pats, list):
        raise ValueError('patterns must be a list')
    pats = []
    for p in raw_pats:
        if not isinstance(p, dict) or not isinstance(p.get('regex'), str):
            raise ValueError('each pattern must be an object with string regex')
        cat = p.get('category', 'custom')
        if not isinstance(cat, str):
            raise ValueError('pattern category must be a string')
        pats.append((cat, p['regex']))
    raw_allow = data.get('allow', [])
    if not isinstance(raw_allow, list):
        raise ValueError('allow must be a list')
    allow = []
    for a in raw_allow:
        val = a['value'] if isinstance(a, dict) else a
        if not isinstance(val, str):
            raise ValueError('allow entries must be strings')
        allow.append(val)
    return pats, allow


def compile_patterns(extra):
    return [(cat, re.compile(pat, re.IGNORECASE)) for cat, pat in BUILTIN + extra]


def iter_files(root):
    for p in sorted(root.rglob('*')):
        if p.is_file() and not any(part in SKIP_DIRS for part in p.relative_to(root).parts):
            yield p


def _read_text_file(p):
    raw = p.read_bytes()
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        return raw.decode('utf-16')
    return raw.decode('utf-8')


def scan(root, patterns, allow):
    compiled = compile_patterns(patterns)
    hits, files = [], 0
    for p in iter_files(root):
        if p.suffix.lower() not in TEXT_EXT:
            continue
        rel = p.relative_to(root).as_posix()
        try:
            text = _read_text_file(p)
        except (UnicodeDecodeError, OSError) as exc:
            hits.append({
                'file': rel,
                'line': 1,
                'category': 'io',
                'match': type(exc).__name__,
                'text': str(exc)[:120],
            })
            continue
        files += 1
        lines = text.split('\n')
        for cat, rx in compiled:
            for m in rx.finditer(text):
                line_no = text.count('\n', 0, m.start()) + 1
                hits.append({
                    'file': rel,
                    'line': line_no,
                    'category': cat,
                    'match': m.group(0),
                    'text': lines[line_no - 1].strip()[:120],
                })
    for h in hits:
        h['allowed'] = any(a and (a in h['match'] or a in h['text']) for a in allow)
    return hits, files


def manifest_check(root):
    mf = root / 'MANIFEST.json'
    if not mf.exists():
        return {'present': False}
    try:
        man = json.loads(mf.read_text(encoding='utf-8'))
        if not isinstance(man, dict) or not isinstance(man.get('files'), list):
            raise ValueError('MANIFEST.json must be an object with a files list')
    except (OSError, ValueError) as exc:
        return {
            'present': True,
            'error': str(exc),
            'file_count': None,
            'listed': 0,
            'on_disk': 0,
            'missing': [],
            'extra': [],
            'mismatch': [],
            'duplicates': [],
            'count_mismatch': True,
        }
    listed = {}
    duplicates = []
    for r in man.get('files', []):
        rel = r['path']
        if rel in listed:
            duplicates.append(rel)
        listed[rel] = r
    on_disk = {p.relative_to(root).as_posix(): p for p in iter_files(root)}
    on_disk.pop('MANIFEST.json', None)
    missing = sorted(set(listed) - set(on_disk))
    extra = sorted(set(on_disk) - set(listed))
    bad = []
    for rel, row in listed.items():
        p = on_disk.get(rel)
        if p is None:
            continue
        data = p.read_bytes()
        if len(data) != row.get('bytes') or hashlib.sha256(data).hexdigest() != row.get('sha256'):
            bad.append(rel)
    fc = man.get('file_count')
    count_mismatch = (fc != len(man.get('files', [])))
    return {
        'present': True,
        'file_count': fc,
        'listed': len(listed),
        'on_disk': len(on_disk),
        'missing': missing,
        'extra': extra,
        'mismatch': bad,
        'duplicates': sorted(set(duplicates)),
        'count_mismatch': count_mismatch,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description='Release residue scan for any delivery folder')
    ap.add_argument('--root', help='folder that will be handed to someone else')
    ap.add_argument('--patterns', help='JSON file with project-specific patterns/allow list')
    ap.add_argument('--allow', action='append', default=[], help='reviewed exception substring')
    ap.add_argument('--manifest', action='store_true', help='verify MANIFEST.json if present')
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args(argv)

    if not args.root:
        print('root_required: give --root <folder>', file=sys.stderr)
        return 2
    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        print('root_not_a_directory: %s' % root, file=sys.stderr)
        return 2

    try:
        extra, allow_from_file = load_patterns(args.patterns)
        compile_patterns(extra)
    except (OSError, ValueError, KeyError, re.error) as exc:
        print('patterns_unreadable: %s' % exc, file=sys.stderr)
        return 2

    allow = list(args.allow) + list(allow_from_file)
    hits, files = scan(root, extra, allow)
    man = manifest_check(root) if args.manifest else None
    bad = [h for h in hits if not h['allowed']]
    manifest_bad = bool(man and man.get('present') and (
        man.get('error') or man['missing'] or man['extra'] or man['mismatch']
        or man.get('duplicates') or man.get('count_mismatch')
    ))

    if args.json:
        print(json.dumps({
            'root': str(root),
            'files_scanned': files,
            'hits': hits,
            'blocking': len(bad),
            'manifest': man,
            'patterns_used': len(extra),
        }, ensure_ascii=False, indent=1))
    else:
        print('root: %s' % root)
        print('files scanned: %d | builtin+extra patterns: %d | hits: %d | blocking: %d'
              % (files, len(BUILTIN) + len(extra), len(hits), len(bad)))
        for h in hits:
            print('  %s %s:%d [%s] %s | %s' % (
                'ALLOWED' if h['allowed'] else 'BLOCK',
                h['file'], h['line'], h['category'], h['match'], h['text'],
            ))
        if man and man.get('present'):
            print('manifest: %s listed / %s on disk | missing=%s extra=%s mismatch=%s'
                  % (man['listed'], man['on_disk'], man['missing'], man['extra'], man['mismatch']))
        print('verdict: ' + ('BLOCKED' if (bad or manifest_bad) else 'CLEAN'))
    return 1 if (bad or manifest_bad) else 0


if __name__ == '__main__':
    sys.exit(main())
