#!/usr/bin/env python3
"""Generate bridge.json for LocalBridge git-lite v0.4.0 from parent folders.

Scans each parent folder for project folders that contain a .git entry
(directory or worktree file) and writes one root per project, so a parent
folder holding several projects needs no manual config editing.

Usage:
    python tools/make_bridge_config.py D:\\Workspaces\\ACIGNewWorld\\GeneralClaimsProjs
    python tools/make_bridge_config.py D:\\Parent1 D:\\Parent2 --depth 2
    python tools/make_bridge_config.py D:\\Parent --out bridge.json --dry-run

The existing bridge.json (if any) is backed up to bridge.json.bak before
writing. Root ids are slugified folder names; collisions get -2, -3, ...
"""
import argparse
import json
import re
import sys
from pathlib import Path

SKIP_DIRS = {".git", "node_modules", "bin", "obj", ".venv", ".venv-tools", "__pycache__"}


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "repo"


def find_repos(parent: Path, depth: int) -> list[Path]:
    found: list[Path] = []

    def walk(folder: Path, level: int) -> None:
        if (folder / ".git").exists():
            found.append(folder)
            return  # do not descend into a repo looking for nested repos
        if level >= depth:
            return
        try:
            children = sorted(p for p in folder.iterdir() if p.is_dir())
        except OSError:
            return
        for child in children:
            if child.name in SKIP_DIRS or child.name.startswith("."):
                continue
            walk(child, level + 1)

    walk(parent, 0)
    return found


def build_roots(parents: list[Path], depth: int) -> list[dict]:
    roots: list[dict] = []
    used: set[str] = set()
    for parent in parents:
        for repo in find_repos(parent, depth):
            base = slugify(repo.name)
            root_id = base
            n = 2
            while root_id in used:
                root_id = f"{base}-{n}"
                n += 1
            used.add(root_id)
            roots.append({"id": root_id, "path": str(repo)})
    return roots


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parents", nargs="+", help="Parent folder(s) holding project folders")
    parser.add_argument("--out", default="bridge.json", help="Config file to write (default: bridge.json)")
    parser.add_argument("--depth", type=int, default=1,
                        help="How deep below each parent to look for .git (default: 1 = direct children)")
    parser.add_argument("--dry-run", action="store_true", help="Print the config without writing it")
    args = parser.parse_args()

    parents = []
    for raw in args.parents:
        parent = Path(raw).expanduser()
        if not parent.is_dir():
            print(f"error: not a folder: {parent}", file=sys.stderr)
            return 2
        parents.append(parent.resolve())

    roots = build_roots(parents, max(0, args.depth))
    if not roots:
        print("error: no project folders with .git found under the given parent(s)", file=sys.stderr)
        return 1

    config = {"enabled": True, "roots": roots}
    text = json.dumps(config, indent=2) + "\n"

    print(f"found {len(roots)} project(s):")
    for root in roots:
        print(f"  {root['id']:<32} {root['path']}")

    if args.dry_run:
        print("\n--- bridge.json (dry run, not written) ---")
        print(text, end="")
        return 0

    out = Path(args.out)
    if out.exists():
        backup = out.with_suffix(out.suffix + ".bak")
        backup.write_bytes(out.read_bytes())
        print(f"backed up existing config to {backup}")
    out.write_text(text, encoding="utf-8")
    print(f"\nwrote {out.resolve()}")
    print("next: python localbridge_git_lite.py --config bridge.json "
          "--bind 100.99.1.105 --port 8765 --allow 100.83.113.99")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
