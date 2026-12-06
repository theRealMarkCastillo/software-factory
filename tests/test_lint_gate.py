"""The lint gate: ruff check and ruff format --check, run first, never cached.

Why it exists: a review once ran its long gates for ~55 minutes and only then
learned that ``ruff check .`` failed, because the builder's pass came from a
stale cache. Lint is the cheapest gate, so it runs before everything else and
bypasses the cache. Deterministic: uses stub ``ruff`` executables, no Docker,
no network.
"""

import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from factory import runner
from factory.lint import run_lint_gate

STUB = """#!/bin/sh
# records every call, then exits with the code for this subcommand
echo "$@" >> "$0.calls"
case "$1" in
  check) exit {check} ;;
  format) exit {fmt} ;;
esac
exit 3
"""


def _repo(tmp_path, *, config=True, stub=None, check=0, fmt=0):
    repo = tmp_path / "repo"
    repo.mkdir()
    if config:
        (repo / "pyproject.toml").write_text("[tool.ruff]\nline-length = 88\n")
    if stub:
        exe = repo / ".venv" / "bin" / "ruff"
        exe.parent.mkdir(parents=True)
        exe.write_text(STUB.format(check=check, fmt=fmt))
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return repo


def _calls(repo):
    p = repo / ".venv" / "bin" / "ruff.calls"
    return p.read_text().splitlines() if p.exists() else []


def test_no_ruff_config_is_skipped_not_failed(tmp_path):
    repo = _repo(tmp_path, config=False)
    r = run_lint_gate(str(repo), venv_path="")
    assert r.status == "no_config"
    assert r.passed is True


def test_clean_repo_passes_and_never_uses_the_cache(tmp_path):
    repo = _repo(tmp_path, stub=True)
    r = run_lint_gate(str(repo), venv_path=str(repo / ".venv"))
    assert r.status == "pass" and r.passed is True
    calls = _calls(repo)
    assert len(calls) == 2
    assert all("--no-cache" in c for c in calls)
    assert any(c.startswith("check") for c in calls)
    assert any(c.startswith("format") and "--check" in c for c in calls)


def test_a_lint_error_fails_and_names_the_check(tmp_path):
    repo = _repo(tmp_path, stub=True, check=1)
    r = run_lint_gate(str(repo), venv_path=str(repo / ".venv"))
    assert r.status == "fail" and r.passed is False
    assert "ruff check" in r.detail


def test_a_format_error_fails_and_names_the_check(tmp_path):
    repo = _repo(tmp_path, stub=True, fmt=1)
    r = run_lint_gate(str(repo), venv_path=str(repo / ".venv"))
    assert r.status == "fail" and r.passed is False
    assert "ruff format" in r.detail


def test_both_failures_are_reported_together(tmp_path):
    repo = _repo(tmp_path, stub=True, check=1, fmt=1)
    r = run_lint_gate(str(repo), venv_path=str(repo / ".venv"))
    assert "ruff check" in r.detail and "ruff format" in r.detail


def test_config_but_no_ruff_fails_closed(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    r = run_lint_gate(str(repo), venv_path="")
    assert r.status == "error" and r.passed is False
    assert "ruff" in r.detail


def test_ruff_toml_counts_as_config(tmp_path):
    repo = _repo(tmp_path, config=False, stub=True)
    (repo / "ruff.toml").write_text("line-length = 88\n")
    r = run_lint_gate(str(repo), venv_path=str(repo / ".venv"))
    assert r.status == "pass"


def test_to_dict_carries_the_fields_the_manifest_needs(tmp_path):
    repo = _repo(tmp_path, stub=True)
    d = run_lint_gate(str(repo), venv_path=str(repo / ".venv")).to_dict()
    assert {"status", "passed", "detail"} <= set(d)


def _preflight(repo, monkeypatch, order):
    """Run the real preflight with the later gates replaced by recorders."""
    monkeypatch.setattr(
        runner,
        "run_dependency_audit",
        lambda *a, **k: order.append("audit") or {"status": "pass", "passed": True},
    )
    monkeypatch.setattr(runner, "_diff_has_added_python", lambda *a: False)
    res = runner.RunResult(card_id="c", project_name="", mode="acceptance")
    ok = runner._run_preflight_gates(repo, res, {"ref": "main"})
    return ok, res


def test_lint_runs_before_the_dependency_audit(tmp_path, monkeypatch):
    repo = _repo(tmp_path, stub=True)
    order: list[str] = []
    ok, res = _preflight(repo, monkeypatch, order)
    assert ok is True
    assert res.gates["lint"]["status"] == "pass"
    assert order == ["audit"]
    assert list(res.gates)[0] == "lint"


def test_a_lint_failure_stops_before_the_audit_and_names_the_stage(
    tmp_path, monkeypatch
):
    repo = _repo(tmp_path, stub=True, check=1)
    order: list[str] = []
    ok, res = _preflight(repo, monkeypatch, order)
    assert ok is False
    assert order == []  # the audit never ran: the cheap gate failed first
    assert res.stage == "lint_gate"
    assert res.passed is False
    assert "lint gate failed" in res.error


def test_a_crash_in_the_gate_is_blocking_evidence(tmp_path, monkeypatch):
    repo = _repo(tmp_path, stub=True)

    def boom(*a, **k):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(runner, "run_lint_gate", boom)
    ok, res = _preflight(repo, monkeypatch, [])
    assert ok is False
    assert res.gates["lint"]["status"] == "error"
    assert "RuntimeError" in res.gates["lint"]["detail"]
