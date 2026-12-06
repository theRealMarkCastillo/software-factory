"""Lint gate: ``ruff check`` and ``ruff format --check``, never cached.

It is the cheapest gate, so the runner executes it first and a failure stops
the run before Docker or any long gate starts. ``--no-cache`` matters: a pass
read from a stale ruff cache is not a pass of this tree.

Applicability follows the repo, not the factory: a repo with no ruff
configuration is reported as ``no_config`` (not applicable). A repo that
configures ruff but has no ruff to run fails closed.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

_TIMEOUT_S = 600
_TAIL = 1200


@dataclass
class LintGateResult:
    status: str  # "pass" | "fail" | "no_config" | "error"
    detail: str = ""

    @property
    def passed(self) -> bool:
        return self.status in ("pass", "no_config")

    def to_dict(self) -> dict:
        return {"status": self.status, "passed": self.passed, "detail": self.detail}


def _has_ruff_config(repo: Path) -> bool:
    if (repo / "ruff.toml").is_file() or (repo / ".ruff.toml").is_file():
        return True
    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        return "[tool.ruff" in pyproject.read_text(errors="replace")
    return False


def _find_ruff(venv_path: str) -> str | None:
    if venv_path:
        candidate = Path(venv_path) / "bin" / "ruff"
        if candidate.is_file():
            return str(candidate)
    return shutil.which("ruff")


def run_lint_gate(repo: str, venv_path: str = "") -> LintGateResult:
    root = Path(repo)
    if not _has_ruff_config(root):
        return LintGateResult("no_config", "no ruff configuration in the repo")
    ruff = _find_ruff(venv_path)
    if ruff is None:
        return LintGateResult(
            "error", "ruff is configured but no ruff executable was found"
        )
    failures: list[str] = []
    for label, args in (
        ("ruff check", [ruff, "check", "--no-cache", "."]),
        ("ruff format", [ruff, "format", "--check", "--no-cache", "."]),
    ):
        try:
            done = subprocess.run(
                args, cwd=root, capture_output=True, text=True, timeout=_TIMEOUT_S
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            failures.append(f"{label} did not run: {type(exc).__name__}: {exc}")
            continue
        if done.returncode != 0:
            out = (done.stdout + done.stderr).strip()[-_TAIL:]
            failures.append(f"{label} failed (exit {done.returncode}): {out}")
    if failures:
        return LintGateResult("fail", "; ".join(failures))
    return LintGateResult("pass", "ruff check and ruff format --check are clean")
