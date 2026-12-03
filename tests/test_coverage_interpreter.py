"""Coverage gate interpreter resolution.

Order: FACTORY_COVERAGE_INTERPRETER (``env``), else the subject repo's own
``.venv`` interpreter (``subject-venv``) when ``<repo>/.venv`` is a real
directory inside the repo, else the engine's ``sys.executable`` (``engine``).
The chosen interpreter and its source are recorded on the gate result so the
evidence manifest shows which interpreter ran the subject's tests.

No network and no real pytest run: subprocess.run is faked except in the
missing-tooling test, which executes a local stub interpreter.
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

import factory.coverage as cov_gate

APP_DIFF = (
    "diff --git a/app.py b/app.py\n"
    "new file mode 100644\n"
    "--- /dev/null\n"
    "+++ b/app.py\n"
    "@@ -0,0 +1,2 @@\n"
    "+def add(a, b):\n"
    "+    return a + b\n"
)

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX venv layout")


class FakeProc:
    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class Recorder:
    """Fake subprocess.run that records every non-git interpreter call."""

    def __init__(self, missing=""):
        self.missing = missing
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        if cmd[0] == "git":
            if cmd[1:3] == ["rev-parse", "--verify"]:
                return FakeProc(0, stdout="abc\n")
            if cmd[1] == "diff":
                return FakeProc(0, stdout=APP_DIFF)
            return FakeProc(0, stdout="")
        self.calls.append(list(cmd))
        if cmd[1] == "-c":
            return FakeProc(0, stdout=self.missing)
        return FakeProc(0)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "coverage.json").write_text(
        json.dumps(
            {"files": {"app.py": {"executed_lines": [1, 2], "missing_lines": []}}}
        )
    )
    return repo


def _make_venv(root: Path, script: str = "#!/bin/sh\nexit 0\n") -> Path:
    """Create root/.venv/bin/python as an executable stub; return its path."""
    python = root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(script)
    python.chmod(0o755)
    return python


def _gate(monkeypatch, repo: Path, recorder: Recorder):
    monkeypatch.setattr(cov_gate.subprocess, "run", recorder)
    return cov_gate.run_coverage_gate(str(repo), base="origin/main")


@posix_only
def test_env_override_wins_over_present_subject_venv(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _make_venv(repo)
    monkeypatch.setenv(cov_gate.INTERPRETER_ENV, "/opt/pinned/python")
    rec = Recorder()
    r = _gate(monkeypatch, repo, rec)
    assert r.passed is True
    assert r.interpreter == "/opt/pinned/python"
    assert r.interpreter_source == "env"
    assert {call[0] for call in rec.calls} == {"/opt/pinned/python"}


@posix_only
def test_subject_venv_is_chosen_when_env_unset(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    python = _make_venv(repo)
    monkeypatch.delenv(cov_gate.INTERPRETER_ENV, raising=False)
    rec = Recorder()
    r = _gate(monkeypatch, repo, rec)
    assert r.passed is True
    assert r.interpreter == str(python)
    assert r.interpreter_source == "subject-venv"
    # Both the tooling check and the test run use the subject's venv, and the
    # path is not resolved through the symlinked base interpreter.
    assert len(rec.calls) == 2
    assert {call[0] for call in rec.calls} == {str(python)}


@posix_only
def test_symlinked_venv_falls_back_to_engine(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    _make_venv(outside)
    (repo / ".venv").symlink_to(outside / ".venv", target_is_directory=True)
    monkeypatch.delenv(cov_gate.INTERPRETER_ENV, raising=False)
    rec = Recorder()
    r = _gate(monkeypatch, repo, rec)
    assert r.interpreter == sys.executable
    assert r.interpreter_source == "engine"
    assert {call[0] for call in rec.calls} == {sys.executable}


@posix_only
def test_venv_bin_escaping_the_venv_falls_back_to_engine(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    _make_venv(outside)
    (repo / ".venv").mkdir()
    (repo / ".venv" / "bin").symlink_to(
        outside / ".venv" / "bin", target_is_directory=True
    )
    monkeypatch.delenv(cov_gate.INTERPRETER_ENV, raising=False)
    r = _gate(monkeypatch, repo, Recorder())
    assert r.interpreter_source == "engine"
    assert r.interpreter == sys.executable


def test_missing_venv_falls_back_to_engine(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    monkeypatch.delenv(cov_gate.INTERPRETER_ENV, raising=False)
    rec = Recorder()
    r = _gate(monkeypatch, repo, rec)
    assert r.passed is True
    assert r.interpreter == sys.executable
    assert r.interpreter_source == "engine"
    assert {call[0] for call in rec.calls} == {sys.executable}


@posix_only
def test_non_executable_venv_python_falls_back_to_engine(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    python = _make_venv(repo)
    python.chmod(0o644)
    monkeypatch.delenv(cov_gate.INTERPRETER_ENV, raising=False)
    r = _gate(monkeypatch, repo, Recorder())
    assert r.interpreter_source == "engine"


def test_windows_venv_layout_is_scripts_python_exe(tmp_path):
    venv = tmp_path / ".venv"
    assert cov_gate._venv_python(venv, windows=True) == venv / "Scripts" / "python.exe"
    assert cov_gate._venv_python(venv, windows=False) == venv / "bin" / "python"


@posix_only
def test_interpreter_and_source_are_in_the_evidence(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    python = _make_venv(repo)
    monkeypatch.delenv(cov_gate.INTERPRETER_ENV, raising=False)
    evidence = _gate(monkeypatch, repo, Recorder()).to_dict()
    assert evidence["interpreter"] == str(python)
    assert evidence["interpreter_source"] == "subject-venv"


@posix_only
def test_missing_tooling_in_subject_venv_reports_install_hint(tmp_path, monkeypatch):
    """A real (stub) venv interpreter whose tooling probe fails: the gate
    fails closed with the install hint and names the interpreter it chose."""
    repo = _repo(tmp_path)
    python = _make_venv(repo, script="#!/bin/sh\nexit 1\n")
    monkeypatch.delenv(cov_gate.INTERPRETER_ENV, raising=False)
    r = cov_gate.run_coverage_gate(str(repo), base="HEAD")
    assert r.status == "fail"
    assert r.passed is False
    assert "pip install pytest pytest-cov" in r.detail
    assert r.test_exit_code is None
    evidence = r.to_dict()
    assert evidence["interpreter"] == str(python)
    assert evidence["interpreter_source"] == "subject-venv"


@posix_only
def test_missing_modules_in_subject_venv_names_them_with_hint(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _make_venv(repo)
    monkeypatch.delenv(cov_gate.INTERPRETER_ENV, raising=False)
    r = _gate(monkeypatch, repo, Recorder(missing="pytest_cov"))
    assert r.passed is False
    assert "missing coverage tooling: pytest_cov" in r.detail
    assert "pip install pytest pytest-cov" in r.detail
    assert r.interpreter_source == "subject-venv"
