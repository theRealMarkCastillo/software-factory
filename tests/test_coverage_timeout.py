"""The coverage gate's test time limit is a setting, and it fails closed.

``FACTORY_COVERAGE_TEST_TIMEOUT_S``: unset keeps the 600 s default; a base-10
integer from 1 to 7200 is the limit; anything else fails the gate before any
test runs. The limit and where it came from are on every result. No real
waiting: ``subprocess.run`` is faked and the timeout it receives is captured.
"""

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import factory.coverage as cov_gate

VAR = "FACTORY_COVERAGE_TEST_TIMEOUT_S"

APP_DIFF = (
    "diff --git a/app.py b/app.py\n"
    "new file mode 100644\n"
    "--- /dev/null\n"
    "+++ b/app.py\n"
    "@@ -0,0 +1,2 @@\n"
    "+def add(a, b):\n"
    "+    return a + b\n"
)


class FakeProc:
    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class Fake:
    """Fake subprocess.run: records the suite run's timeout; can time out."""

    def __init__(self, *, expire=False, suite_exit=0):
        self.expire = expire
        self.suite_exit = suite_exit
        self.suite_calls: list[dict] = []

    def __call__(self, cmd, **kwargs):
        if cmd[0] == "git":
            if cmd[1:3] == ["rev-parse", "--verify"]:
                return FakeProc(0, stdout="abc\n")
            if cmd[1] == "diff":
                return FakeProc(0, stdout=APP_DIFF)
            return FakeProc(0, stdout="")
        if cmd[1] == "-c":  # tooling probe
            return FakeProc(0, stdout="")
        self.suite_calls.append(dict(kwargs))
        if self.expire:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 0))
        return FakeProc(self.suite_exit)


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "coverage.json").write_text(
        json.dumps(
            {"files": {"app.py": {"executed_lines": [1, 2], "missing_lines": []}}}
        )
    )
    return repo


def _gate(tmp_path, monkeypatch, fake, value=None):
    if value is None:
        monkeypatch.delenv(VAR, raising=False)
    else:
        monkeypatch.setenv(VAR, value)
    monkeypatch.setattr(cov_gate.subprocess, "run", fake)
    repo = _repo(tmp_path)
    return cov_gate.run_coverage_gate(str(repo), base="main", require_fresh=False)


def test_unset_keeps_the_600_second_default(tmp_path, monkeypatch):
    fake = Fake()
    r = _gate(tmp_path, monkeypatch, fake)
    assert fake.suite_calls[0]["timeout"] == 600
    d = r.to_dict()
    assert d["test_timeout_s"] == 600
    assert d["test_timeout_source"] == "default"


def test_a_valid_value_is_the_limit_and_the_source_is_env(tmp_path, monkeypatch):
    fake = Fake()
    r = _gate(tmp_path, monkeypatch, fake, "1800")
    assert fake.suite_calls[0]["timeout"] == 1800
    d = r.to_dict()
    assert d["test_timeout_s"] == 1800
    assert d["test_timeout_source"] == "env"


@pytest.mark.parametrize("value", ["1", "7200"])
def test_the_bounds_are_accepted(tmp_path, monkeypatch, value):
    fake = Fake()
    _gate(tmp_path, monkeypatch, fake, value)
    assert fake.suite_calls[0]["timeout"] == int(value)


@pytest.mark.parametrize(
    "value",
    ["0", "7201", "-5", "", " ", "abc", "1.5", "1e3", " 1800", "1800 ", "1_800", "+5"],
)
def test_anything_else_fails_closed_before_any_test_runs(tmp_path, monkeypatch, value):
    fake = Fake()
    r = _gate(tmp_path, monkeypatch, fake, value)
    assert r.passed is False and r.status == "fail"
    assert fake.suite_calls == []
    assert VAR in r.detail
    assert "1" in r.detail and "7200" in r.detail


def test_a_failed_gate_still_reports_the_limit_it_would_have_used(
    tmp_path, monkeypatch
):
    fake = Fake(suite_exit=1)
    d = _gate(tmp_path, monkeypatch, fake, "900").to_dict()
    assert d["passed"] is False
    assert d["test_timeout_s"] == 900 and d["test_timeout_source"] == "env"


def test_a_timeout_names_the_limit_and_the_variable(tmp_path, monkeypatch):
    fake = Fake(expire=True)
    r = _gate(tmp_path, monkeypatch, fake, "42")
    assert r.passed is False
    assert "42" in r.detail and VAR in r.detail
    d = r.to_dict()
    assert d["test_timeout_s"] == 42 and d["test_timeout_source"] == "env"


def test_a_default_timeout_message_also_names_the_variable(tmp_path, monkeypatch):
    fake = Fake(expire=True)
    r = _gate(tmp_path, monkeypatch, fake)
    assert "600" in r.detail and VAR in r.detail


def test_an_invalid_value_still_reports_its_source(tmp_path, monkeypatch):
    fake = Fake()
    d = _gate(tmp_path, monkeypatch, fake, "abc").to_dict()
    assert d["test_timeout_source"] == "env"
    assert d["test_timeout_s"] is None


def test_the_limit_reaches_the_run_result_at_the_runner_boundary(tmp_path, monkeypatch):
    from factory import runner

    gate = cov_gate.CoverageGateResult(
        status="pass",
        passed=True,
        test_timeout_s=1800,
        test_timeout_source="env",
    )
    monkeypatch.setattr(runner, "run_lint_gate", lambda *a, **k: {"passed": True})
    monkeypatch.setattr(
        runner, "run_dependency_audit", lambda *a, **k: {"status": "pass"}
    )
    monkeypatch.setattr(runner, "run_coverage_gate", lambda *a, **k: gate)
    monkeypatch.setattr(runner, "_diff_has_added_python", lambda *a: True)
    res = runner.RunResult(card_id="c", project_name="")
    assert runner._run_preflight_gates(tmp_path, res, {"ref": "main"}) is True
    cov = res.to_dict()["gates"]["coverage"]
    assert cov["test_timeout_s"] == 1800 and cov["test_timeout_source"] == "env"
