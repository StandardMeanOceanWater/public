#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""check_doc_paths.py -- Verify file paths and counts referenced in Markdown docs (read-only).

Checks six categories (all read-only):
  A. Absolute paths: Windows drive-letter paths with known extensions or trailing slash.
  B. Folder table counts: `| `sub\` | 42 |` vs actual script count.
  C. Folder section counts: `#### `sub\`（5 支）` vs actual script count.
  D. Bare filenames in sections: `- `script.py`` resolved under its section folder.
  E. Whitelist table rows: `| 1 | `tool.py` |` resolved under root.
  F. Unlisted files: files present on disk but not listed in the section.

Usage:
  python -B check_doc_paths.py <md> [--root DIR] [--only ABCDEF] [--json OUT]

Exit codes: 0 = all clean; 1 = mismatches found; 2 = file or root not found.
"""
from __future__ import annotations

import argparse
import json
import re
import string
import sys
from pathlib import Path

ABS_RE = re.compile(
    r"(?<![\w:/])"
    r"([A-Za-z]:[\\/][^\s`'\"()\[\]<>|，。、；：！？）」』]*)"
)

EXTS = {".py", ".ps1", ".bat", ".cmd", ".sh", ".md", ".json", ".txt", ".exe", ".yml", ".yaml"}
CODE_EXTS = {".py", ".ps1", ".bat", ".cmd", ".sh"}

FOLDER_TABLE_RE = re.compile(r"^\|\s*`([^`\\]+)\\\\?`\s*\|\s*(\d+)\s*\|")
FOLDER_SECTION_RE = re.compile(r"^####\s*`([^`\\]+)\\\\?`（(\d+)\s*支）")
BULLET_FILE_RE = re.compile(r"^-\s*`([^`]+)`")
WHITELIST_ROW_RE = re.compile(r"^\|\s*(\d+)\s*\|\s*`([^`]+)`\s*\|")


def norm(p: str) -> Path:
    return Path(p.replace("\\", "/"))


def parse_abs(text: str) -> list[tuple[int, str]]:
    """Return [(line_no, path)] for tokens that look like files or directories."""
    out = []
    for ln, line in enumerate(text.splitlines(), 1):
        for m in ABS_RE.finditer(line):
            raw = m.group(1).rstrip(".,;")
            raw = re.split(r"[，。、；：！？）」』\s]", raw)[0]
            suffix = Path(raw.replace("\\", "/")).suffix.lower()
            is_dir = raw.endswith(("/", "\\"))
            if suffix in EXTS or is_dir:
                out.append((ln, raw))
    return out


def parse_sections(text: str):
    """Return (folder_rows, sections, whitelist)."""
    folder_rows, sections, whitelist = [], [], []
    cur = None
    for ln, line in enumerate(text.splitlines(), 1):
        if m := FOLDER_SECTION_RE.match(line):
            cur = (m.group(1), int(m.group(2)), [], ln)
            sections.append(cur)
            continue
        if m := FOLDER_TABLE_RE.match(line):
            if line.count("|") >= 3 and m.group(1) and "\\" in line:
                folder_rows.append((m.group(1), int(m.group(2)), ln))
            cur = None
            continue
        if m := WHITELIST_ROW_RE.match(line):
            whitelist.append((int(m.group(1)), m.group(2), ln))
            continue
        if line.startswith("#"):
            cur = None
            continue
        if cur and (m := BULLET_FILE_RE.match(line)):
            name = m.group(1).strip()
            if "—" in name:
                name = name.split("—")[0].strip()
            if name:
                cur[2].append((name, ln))
    return folder_rows, sections, whitelist


def actual_counts(root: Path) -> dict[str, int]:
    """Count script files per subdirectory (excluding .bak)."""
    out = {}
    for d in sorted(root.iterdir()):
        if d.is_dir() and not d.name.startswith("__"):
            n = sum(
                1 for f in d.iterdir()
                if f.is_file() and f.suffix.lower() in CODE_EXTS and not f.name.endswith(".bak")
            )
            out[d.name] = n
    return out


def load_ignore(md: Path) -> list[str]:
    """Load <doc>.ignore prefixes (# comments ignored)."""
    f = Path(str(md) + ".ignore")
    if not f.exists():
        return []
    out = []
    for line in f.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            out.append(s.replace("\\", "/"))
    return out


def run(md: Path, root: Path, only: set[str]) -> dict:
    text = md.read_text(encoding="utf-8", errors="replace")
    report = {
        "doc": str(md), "root": str(root),
        "A_missing_abs": [], "A_ignored": [], "B_count": [],
        "C_count": [], "D_missing_file": [], "E_whitelist": [], "F_unlisted": [],
    }

    ignores = load_ignore(md)

    if "A" in only:
        seen = set()
        for ln, raw in parse_abs(text):
            if raw in seen:
                continue
            seen.add(raw)
            if norm(raw).exists():
                continue
            n = raw.replace("\\", "/")
            if any(n.startswith(g) for g in ignores):
                report["A_ignored"].append({"line": ln, "path": raw, "why": "doc .ignore"})
                continue
            if "..." in raw or "YYYY" in raw:
                report["A_ignored"].append({"line": ln, "path": raw, "why": "placeholder path"})
                continue
            drive = raw[0].upper()
            if drive in string.ascii_uppercase and drive != "C" and not Path(f"{drive}:/").exists():
                report["A_ignored"].append({"line": ln, "path": raw, "why": "unmounted drive"})
                continue
            report["A_missing_abs"].append({"line": ln, "path": raw})

    folder_rows, sections, whitelist = parse_sections(text)
    counts = actual_counts(root)

    if "B" in only:
        for sub, n, ln in folder_rows:
            got = counts.get(sub)
            if got is None:
                report["B_count"].append({
                    "line": ln, "sub": sub, "declared": n, "actual": None, "why": "folder missing",
                })
            elif got != n:
                report["B_count"].append({
                    "line": ln, "sub": sub, "declared": n, "actual": got, "why": "count mismatch",
                })

    if "C" in only:
        for sub, n, files, ln in sections:
            got = counts.get(sub)
            if got is None:
                report["C_count"].append({
                    "line": ln, "sub": sub, "declared": n,
                    "actual": None, "listed": len(files), "why": "folder missing",
                })
            elif got != n:
                report["C_count"].append({
                    "line": ln, "sub": sub, "declared": n,
                    "actual": got, "listed": len(files), "why": "count mismatch",
                })

    if "D" in only:
        for sub, _n, files, _ln in sections:
            d = root / sub
            for name, fln in files:
                if "/" in name or "\\" in name:
                    cand = root / name.replace("\\", "/")
                else:
                    cand = d / name
                if not cand.exists():
                    report["D_missing_file"].append({
                        "line": fln, "sub": sub, "file": name,
                        "looked": str(cand).replace("\\", "/"),
                    })

    if "E" in only:
        for n, name, ln in whitelist:
            cand = root / name
            if not cand.exists():
                report["E_whitelist"].append({"line": ln, "n": n, "file": name})

    if "F" in only:
        for sub, _n, files, _ln in sections:
            d = root / sub
            if not d.is_dir():
                continue
            listed = {f.split("—")[0].strip() for f, _ in files}
            extra = sorted(
                p.name for p in d.iterdir()
                if p.is_file() and not p.name.endswith(".bak") and p.name not in listed
            )
            if extra:
                report["F_unlisted"].append({"sub": sub, "count": len(extra), "sample": extra[:5]})

    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Verify paths and counts referenced in Markdown docs (read-only)")
    ap.add_argument("md", help="Markdown file to check")
    ap.add_argument("--root", default=None, help="Root directory for relative references (default: <md>.parent)")
    ap.add_argument("--only", default="ABCDEF", help="Categories to run, e.g. AD")
    ap.add_argument("--json", help="Write JSON report to file")
    ap.add_argument("--limit", type=int, default=40, help="Max items printed per category (default 40)")
    a = ap.parse_args(argv)

    md = Path(a.md)
    if not md.exists():
        print(f"File not found: {md}")
        return 2
    root = Path(a.root) if a.root else md.parent
    if not root.is_dir():
        print(f"Root directory not found: {root}")
        return 2

    rep = run(md, root, set(a.only.upper()))
    labels = {
        "A_missing_abs": "A Missing absolute paths",
        "B_count": "B Folder table count mismatch",
        "C_count": "C Folder section count mismatch",
        "D_missing_file": "D Missing file in section",
        "E_whitelist": "E Missing whitelist file",
        "F_unlisted": "F Unlisted files on disk",
    }
    total = 0
    counted = ("A_missing_abs", "B_count", "C_count", "D_missing_file", "E_whitelist")
    print(f"Doc: {rep['doc']}")
    print(f"Root: {rep['root']}\n")
    for key, label in labels.items():
        rows = rep[key]
        if key in counted:
            total += len(rows)
        print(f"## {label}: {len(rows)}")
        for r in rows[: a.limit]:
            print("   " + json.dumps(r, ensure_ascii=False))
        if len(rows) > a.limit:
            print(f"   ...and {len(rows) - a.limit} more (use --json for full output)")
        print()
    if rep["A_ignored"]:
        print(f"## A' Ignored paths: {len(rep['A_ignored'])}")
        for r in rep["A_ignored"][: a.limit]:
            print("   " + json.dumps(r, ensure_ascii=False))
        print()
    print(f"Total issues: {total} (F unlisted and A' ignored not counted)")
    if a.json:
        out_path = Path(a.json)
        try:
            same_target = (out_path.resolve() == md.resolve()) or (out_path.exists() and os.path.samefile(out_path, md))
        except OSError:
            same_target = out_path.resolve() == md.resolve()
        if same_target:
            print(f"Refusing to overwrite input markdown file: {a.json}", file=sys.stderr)
            return 2
        Path(a.json).write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON written: {a.json}")
    return 0 if total == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
