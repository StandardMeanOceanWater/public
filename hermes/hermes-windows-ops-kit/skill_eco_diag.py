#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Skill ecosystem diagnostics: usage.json residue / zombies / ghost references.

Usage: python skill_eco_diag.py [--skills-dir PATH] [--home PATH] [--json]
Checks:
  1. usage.json residue (absent from filesystem; excludes bundled provenance)
  2. Active skills on filesystem missing from usage.json
  3. Zombies (use_count=0 and present in active tree)
  4. Ghost related_skills references (target not in active tree)
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

EXCLUDE_DIRS = (".curator_backups", ".removed_skills", ".hub")


def _default_hermes_home():
    """Return platform default Hermes home (%LOCALAPPDATA%\\hermes on Windows, ~/.hermes otherwise)."""
    suffix = os.environ.get("HERMES_DATA_DIR_SUFFIX", "")
    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_appdata) if local_appdata else Path.home() / "AppData" / "Local"
        return base / ("hermes" + suffix)
    return Path.home() / (".hermes" + suffix)


def resolve_skills_dir(skills_dir=None, home=None):
    """Resolve skills directory: --skills-dir -> --home/skills -> HERMES_HOME/skills -> %LOCALAPPDATA%\\hermes\\skills (win32) or ~/.hermes/skills."""
    if skills_dir:
        return Path(skills_dir).expanduser().resolve()
    if home:
        return (Path(home).expanduser() / "skills").resolve()
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return (Path(env_home).expanduser() / "skills").resolve()
    return (_default_hermes_home() / "skills").resolve()


def diagnose_skills(skills_dir: Path) -> dict:
    """Run read-only skill ecosystem diagnostics on skills_dir."""
    usage_path = skills_dir / ".usage.json"
    if usage_path.exists():
        with open(usage_path, encoding="utf-8") as f:
            usage = json.load(f)
    else:
        usage = {}

    active_skills = set()
    archived_skills = set()
    for root, _dirs, files in os.walk(skills_dir):
        norm = root.replace("\\", "/")
        if "/.archive" in norm or norm.endswith("/.archive"):
            if "SKILL.md" in files:
                archived_skills.add(os.path.basename(root))
            continue
        if any(x in root for x in EXCLUDE_DIRS):
            continue
        if "SKILL.md" in files:
            active_skills.add(os.path.basename(root))

    bundled = set()
    for fn in (".bundled_manifest", ".curator_suppressed"):
        fp = skills_dir / fn
        if fp.exists():
            with open(fp, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        bundled.add(line.split(":", 1)[0])

    usage_keys = set(usage.keys())
    residue_all = sorted(usage_keys - active_skills - archived_skills)
    residue = [
        {
            "name": k,
            "use_count": usage[k].get("use_count"),
            "installed": usage[k].get("installed"),
        }
        for k in residue_all
        if k not in bundled
    ]
    bundled_samples = [k for k in residue_all if k in bundled]
    missing_in_usage = sorted(active_skills - usage_keys)
    zombies = sorted(
        k for k, v in usage.items()
        if v.get("use_count", 0) == 0 and k in active_skills
    )

    ghosts = []
    for root, _dirs, files in os.walk(skills_dir):
        norm = root.replace("\\", "/")
        if "/.archive" in norm or norm.endswith("/.archive"):
            continue
        if any(x in root for x in EXCLUDE_DIRS):
            continue
        if "SKILL.md" not in files:
            continue
        p = Path(root) / "SKILL.md"
        content = p.read_text(encoding="utf-8", errors="replace")
        src = os.path.basename(root)
        fm_match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", content, re.DOTALL)
        frontmatter = fm_match.group(1) if fm_match else ""
        m = re.search(r"related_skills:\s*\[([^\]]*)\]", frontmatter)
        if m:
            refs = [x.strip().strip("\"'") for x in m.group(1).split(",") if x.strip()]
            for ref in refs:
                if ref not in active_skills:
                    ghosts.append({"source": src, "target": ref, "format": "inline"})
        m2 = re.search(r"related_skills:\s*\n((?:\s+- .*\n?)+)", frontmatter)
        if m2:
            refs = [re.sub(r"^\s*-\s*", "", x).strip().strip("\"'") for x in m2.group(1).split("\n") if x.strip()]
            for ref in refs:
                if ref not in active_skills:
                    ghosts.append({"source": src, "target": ref, "format": "list"})

    return {
        "skills_dir": str(skills_dir),
        "usage_entries": len(usage),
        "active_skills_count": len(active_skills),
        "archived_skills_count": len(archived_skills),
        "residue": residue,
        "bundled_samples": bundled_samples,
        "missing_in_usage": missing_in_usage,
        "zombies": zombies,
        "ghosts": ghosts,
    }


def format_report(report: dict) -> str:
    """Format diagnostic dict as human-readable text."""
    lines = [
        f"=== usage.json: {report['usage_entries']} entries ===",
        f"=== FS active SKILL.md dirs: {report['active_skills_count']} (archived: {report['archived_skills_count']}) ===",
        f"\n=== usage.json residue (missing on FS, non-bundled): {len(report['residue'])} ===",
    ]
    for r in report["residue"]:
        lines.append(f"  - {r['name']}  (use_count={r['use_count']}, installed={r['installed']})")
    lines.append(f"=== bundled provenance entries (not residue): {len(report['bundled_samples'])} ===")
    lines.append("  " + ", ".join(report["bundled_samples"]) if report["bundled_samples"] else "  (none)")
    lines.append(f"\n=== Active on FS but missing in usage.json: {len(report['missing_in_usage'])} ===")
    for k in report["missing_in_usage"]:
        lines.append(f"  - {k}")
    lines.append(f"\n=== Zombies (use_count=0 and active): {len(report['zombies'])} ===")
    for k in report["zombies"]:
        lines.append(f"  - {k}")
    lines.append("\n=== Ghost related_skills (target not in active tree) ===")
    for g in report["ghosts"]:
        tag = "GHOST" if g["format"] == "inline" else "GHOST(list)"
        lines.append(f"  {tag}: {g['source']} -> {g['target']}")
    lines.append(f"  (scan complete; {len(report['ghosts'])} ghosts)")
    return "\n".join(lines)


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Hermes skill ecosystem diagnostics (read-only)")
    ap.add_argument("--skills-dir", help="Path to skills directory")
    ap.add_argument("--home", help="Hermes home directory (uses <home>/skills)")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    args = ap.parse_args(argv)

    skills_dir = resolve_skills_dir(args.skills_dir, args.home)
    if not skills_dir.is_dir():
        print(f"skills_dir_not_found: {skills_dir}", file=sys.stderr)
        return 2

    report = diagnose_skills(skills_dir)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
