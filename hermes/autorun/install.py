#!/usr/bin/env python3
"""Install the autorun skill into a Hermes home.

Three modes:
  copy (default)  copy the portable files into <prefix>/skills/autonomous-ai-agents/autorun
  --link DIR      make that folder a link to DIR (development only)
  --check         compile, run --help, run the two test suites

The package holds no project state. AGENT.md, STATUS.md, relay_baton.md, _out/
and BLOCKING_AUDIT.md are never copied.

Exit codes: 0 ok, 2 failed check or failed install, 3 bad arguments.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEST = Path("skills") / "autonomous-ai-agents" / "autorun"
PORTABLE = ("SKILL.md", "autorun.py", "templates/relay_baton.md",
            "test_autorun.py", "test_relay_control.py",
            "install.py", "README.md", "VERSION")


class Stop(Exception):
    def __init__(self, message, code=2):
        super().__init__(message)
        self.code = code


class _ArgParser(argparse.ArgumentParser):
    def error(self, message):
        raise Stop(f"bad arguments: {message}", 3)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def version() -> str:
    return (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def manifest() -> dict:
    return {"version": version(),
            "files": {name: sha256(ROOT / name) for name in PORTABLE}}


def default_prefix() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "hermes"
    return Path.home() / ".local" / "share" / "hermes"


def run(argv, cwd: Path) -> int:
    """Run a child process without PYTHONPATH, so a foreign venv cannot shadow the stdlib."""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    env.pop("PYTHONPATH", None)
    proc = subprocess.run([str(a) for a in argv], cwd=str(cwd), env=env,
                          capture_output=True, encoding="utf-8", errors="replace")
    tail = (proc.stdout or "") + (proc.stderr or "")
    lines = [line for line in tail.strip().splitlines() if line.strip()]
    print("\n".join(lines[-12:]))
    return proc.returncode


def _is_link(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _verify_manifest(target: Path) -> None:
    mf = target / "MANIFEST.json"
    if not mf.is_file():
        if target == ROOT:
            raise Stop(f"missing MANIFEST.json in {target}")
        return
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise Stop(f"corrupt MANIFEST.json in {target}: {exc}")
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        raise Stop(f"invalid MANIFEST.json in {target}: missing 'files' map")
    for name in PORTABLE:
        p = target / name
        if not p.is_file():
            raise Stop(f"missing {name} in {target}")
        if sha256(p) != files.get(name):
            raise Stop(f"MANIFEST.json mismatch for {name} in {target}")


def check(target: Path) -> None:
    """Compile, ask for help, then run both suites. Any failure stops the install."""
    print(f"check: {target}")
    _verify_manifest(target)
    if run([sys.executable, "-m", "py_compile", target / "autorun.py"], target):
        raise Stop("autorun.py does not compile")
    if run([sys.executable, "-B", target / "autorun.py", "--help"], target):
        raise Stop("--help failed")
    counts = {}
    for suite in ("test_autorun.py", "test_relay_control.py"):
        if not (target / suite).is_file():
            raise Stop(f"missing {suite}")
        proc = subprocess.run([sys.executable, "-B", str(target / suite)], cwd=str(target),
                              env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
                              capture_output=True, encoding="utf-8", errors="replace")
        out = (proc.stdout or "") + (proc.stderr or "")
        ran_match = None
        for line in out.splitlines():
            if re.search(r"^Ran ([1-9][0-9]*) tests?\b", line):
                ran_match = line
        if proc.returncode:
            print(out[-1500:])
            raise Stop(f"{suite} failed")
        if not ran_match:
            print(out[-1500:])
            raise Stop(f"{suite} ran 0 tests or produced no count")
        counts[suite] = ran_match
    print("  " + "; ".join(f"{k}: {v}" for k, v in counts.items()))


def remove_link(dest: Path) -> None:
    """Remove a link or a folder. Never recurse into a junction: rmtree would empty the target."""
    if dest.is_symlink():
        dest.unlink()
    elif getattr(dest, "is_junction", None) and dest.is_junction():
        os.rmdir(dest)
    elif dest.is_dir():
        shutil.rmtree(dest)
    elif dest.exists():
        dest.unlink()


def link(dest: Path, target: Path = ROOT) -> None:
    if os.name == "nt":
        proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(dest), str(target)],
                              capture_output=True, encoding="utf-8", errors="replace")
        if proc.returncode:
            raise Stop(f"mklink /J failed: {(proc.stdout or proc.stderr).strip()}")
    else:
        dest.symlink_to(target, target_is_directory=True)


def same(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def install(prefix: Path, *, force: bool, upgrade: bool, dry: bool) -> None:
    dest = prefix / DEST
    if same(dest, ROOT):
        print(f"already installed as a link at {dest}")
        print("nothing to copy; edit the source folder directly")
        return
    if _is_link(dest) and not force:
        raise Stop(f"{dest} is a link/junction; use --force to replace with a copy", 2)
    if (dest.exists() or _is_link(dest)) and not force:
        if not upgrade:
            raise Stop(f"{dest} exists; use --upgrade to compare or --force to replace")
        old = dest / "MANIFEST.json"
        if old.is_file():
            try:
                json.loads(old.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise Stop(f"corrupt MANIFEST.json in {dest}: {exc}", 2)
        new_files = manifest()["files"]
        for name in PORTABLE:
            actual_path = dest / name
            if not actual_path.is_file():
                state = "missing"
            elif sha256(actual_path) != new_files[name]:
                state = "differs"
            else:
                state = "same"
            print(f"  {state:8} {name}")
        if dry:
            print("dry run: nothing written")
            return
    if dry:
        print(f"dry run: would copy {len(PORTABLE)} files to {dest}")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = dest.with_name("." + dest.name + ".installing-" + uuid.uuid4().hex[:8])
    backup = dest.with_name("." + dest.name + ".bak-" + uuid.uuid4().hex[:8])
    try:
        (staging / "templates").mkdir(parents=True, exist_ok=True)
        for name in PORTABLE:
            shutil.copy2(ROOT / name, staging / name)
        (staging / "MANIFEST.json").write_text(
            json.dumps(manifest(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        had_dest = dest.exists() or _is_link(dest)
        if had_dest:
            os.rename(str(dest), str(backup))
        try:
            os.rename(str(staging), str(dest))
        except OSError:
            if had_dest and (backup.exists() or _is_link(backup)) and not (dest.exists() or _is_link(dest)):
                os.rename(str(backup), str(dest))
            raise
        if had_dest and (backup.exists() or _is_link(backup)):
            remove_link(backup)
    finally:
        if staging.exists() or _is_link(staging):
            remove_link(staging)
    print(f"installed {len(PORTABLE)} files to {dest}")
    print(f"version {version()}")


def main(argv=None) -> int:
    p = _ArgParser(description="Install the autorun skill.")
    p.add_argument("--prefix", metavar="DIR", help="Hermes home to install into; default %%LOCALAPPDATA%%\\hermes")
    p.add_argument("--link", metavar="DIR", help="make the skill folder a link to DIR instead of copying")
    p.add_argument("--check", action="store_true", help="compile, run --help and both test suites")
    p.add_argument("--upgrade", action="store_true", help="compare MANIFEST.json before writing")
    p.add_argument("--write-manifest", action="store_true", help="rewrite MANIFEST.json from the source files")
    p.add_argument("--force", action="store_true", help="replace an existing install")
    p.add_argument("--dry-run", action="store_true", help="print the plan and exit")
    try:
        args = p.parse_args(argv)
        if args.write_manifest:
            if args.link or args.check or args.upgrade or args.force or args.prefix:
                raise Stop("--write-manifest cannot be combined with --link, --check, --upgrade, --force, or --prefix", 3)
            if args.dry_run:
                print(f"dry run: would write MANIFEST.json for version {version()}")
                return 0
            (ROOT / "MANIFEST.json").write_text(
                json.dumps(manifest(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
            print(f"manifest written for version {version()}")
            return 0
        if args.check:
            if args.upgrade or args.force or args.dry_run:
                raise Stop("--check cannot be combined with --upgrade, --force, or --dry-run", 3)
            if args.link and args.prefix:
                raise Stop("--check cannot combine --link and --prefix", 3)
            target = (Path(args.link).resolve() if args.link
                      else ((Path(args.prefix).resolve() / DEST) if args.prefix else ROOT))
            check(target)
            return 0
        if args.link:
            if args.upgrade:
                raise Stop("--link cannot be combined with --upgrade", 3)
            src_dir = Path(args.link).resolve()
            if not src_dir.is_dir():
                raise Stop(f"link source is not a directory: {args.link}", 3)
            dest = (Path(args.prefix) if args.prefix else default_prefix()) / DEST
            if (dest.exists() or _is_link(dest)) and not args.force:
                raise Stop(f"{dest} exists; use --force to replace it")
            if args.dry_run:
                print(f"dry run: would link {dest} -> {src_dir}")
                return 0
            backup = None
            if dest.exists() or _is_link(dest):
                backup = dest.with_name(dest.name + ".bak-" + uuid.uuid4().hex[:8])
                os.rename(str(dest), str(backup))
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                link(dest, src_dir)
            except Exception:
                if backup is not None and (backup.exists() or _is_link(backup)) and not (dest.exists() or _is_link(dest)):
                    os.rename(str(backup), str(dest))
                raise
            if backup is not None and (backup.exists() or _is_link(backup)):
                remove_link(backup)
            print(f"linked {dest} -> {src_dir}")
            return 0
        install(Path(args.prefix) if args.prefix else default_prefix(),
                force=args.force, upgrade=args.upgrade, dry=args.dry_run)
        return 0
    except Stop as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
