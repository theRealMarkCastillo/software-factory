"""Was the movement between two commits documentation only?

A reviewer rebases a verified candidate (CAND) onto a moved ``main`` and
gets CAND'. The files that differ between CAND and CAND' are exactly the
drift that was rebased over. When all of them are documentation, the code
trees are byte-identical and the evidence gathered on CAND still describes
CAND'; when any is not, every gate must run again.

Documentation means: any file under ``docs/`` and any ``*.md`` at the
repository root. A Markdown file inside a code tree (``tests/README.md``)
is code: it may be a fixture. Lockfiles, Compose files, Dockerfiles and
``pyproject.toml`` are code.

Read-only and offline. Exit 0 docs-only, 1 code moved, 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import PurePosixPath

DOCS_DIRS = ("docs",)


def is_docs(path: str) -> bool:
    parts = PurePosixPath(path).parts
    if not parts:
        return False
    if parts[0] in DOCS_DIRS:
        return True
    return len(parts) == 1 and parts[0].lower().endswith(".md")


def changed_files(repo: str, a: str, b: str) -> list[str]:
    """Names that differ between two commits, from git, sorted."""
    for ref in (a, b):
        probe = subprocess.run(
            ["git", "-C", repo, "cat-file", "-e", f"{ref}^{{commit}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode != 0:
            raise ValueError(f"not a commit in {repo}: {ref}")
    proc = subprocess.run(
        ["git", "-C", repo, "diff", "--name-only", "-z", a, b],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ValueError(proc.stderr.decode("utf-8", "replace").strip())
    names = [n.decode("utf-8", "surrogateescape") for n in proc.stdout.split(b"\0")]
    return sorted(n for n in names if n)


def classify(repo: str, a: str, b: str) -> dict:
    changed = changed_files(repo, a, b)
    code = [p for p in changed if not is_docs(p)]
    return {
        "from": a,
        "to": b,
        "changed": changed,
        "docs": [p for p in changed if is_docs(p)],
        "code": code,
        "docs_only": not code,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="factory-drift",
        description=(
            "Say whether the files that differ between two commits are all "
            "documentation (docs/ and root *.md). Exit 0 docs-only, 1 code "
            "moved, 2 usage error."
        ),
    )
    parser.add_argument("--repo", required=True, help="git repository")
    parser.add_argument("a", help="the verified commit (CAND)")
    parser.add_argument("b", help="the rebased commit (CAND')")
    parser.add_argument("--json", action="store_true", help="machine-readable")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = classify(args.repo, args.a, args.b)
    except (ValueError, OSError) as exc:
        print(f"factory-drift: error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        for path in result["changed"]:
            print(f"{'docs' if is_docs(path) else 'code'}  {path}")
        print("docs only" if result["docs_only"] else "code moved")
    return 0 if result["docs_only"] else 1
