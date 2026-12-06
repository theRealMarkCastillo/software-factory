"""`factory drift`: was the movement between two commits documentation only?

Why: after `main` moves, a reviewer rebases the candidate (CAND -> CAND') and
reran every gate, about twenty minutes, even when the only drift was
DECISIONS.md and HANDOFF.md. This command answers, from git alone, whether
the files that differ between the two commits are all documentation. Exit 0
docs-only, 1 code moved, 2 usage. Read-only and offline.
"""

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from factory import drift


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "mio").mkdir()
    (repo / "docs").mkdir()
    (repo / "mio" / "a.py").write_text("x = 1\n")
    (repo / "DECISIONS.md").write_text("# D\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _commit(repo, path, text, msg="c"):
    p = repo / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def test_only_docs_moved_is_docs_only(tmp_path, capsys):
    repo = _repo(tmp_path)
    a = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "DECISIONS.md", "# D\n## RFI-1\n")
    _commit(repo, "HANDOFF.md", "hand\n")
    b = _commit(repo, "docs/specs/x.md", "spec\n")
    assert drift.main(["--repo", str(repo), a, b, "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["docs_only"] is True
    assert out["changed"] == ["DECISIONS.md", "HANDOFF.md", "docs/specs/x.md"]
    assert out["code"] == []


def test_a_code_file_among_the_docs_is_not_docs_only(tmp_path, capsys):
    repo = _repo(tmp_path)
    a = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "DECISIONS.md", "# D\n## RFI-1\n")
    b = _commit(repo, "mio/a.py", "x = 2\n")
    assert drift.main(["--repo", str(repo), a, b, "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["docs_only"] is False
    assert out["code"] == ["mio/a.py"]


def test_markdown_inside_a_code_tree_is_code(tmp_path, capsys):
    repo = _repo(tmp_path)
    a = _git(repo, "rev-parse", "HEAD")
    b = _commit(repo, "tests/README.md", "fixture notes\n")
    assert drift.main(["--repo", str(repo), a, b, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == ["tests/README.md"]


def test_lockfile_and_compose_and_dockerfile_are_code(tmp_path, capsys):
    repo = _repo(tmp_path)
    for path in ("uv.lock", "compose.factory.yml", "Dockerfile", "pyproject.toml"):
        a = _git(repo, "rev-parse", "HEAD")
        b = _commit(repo, path, "changed\n")
        assert drift.main(["--repo", str(repo), a, b]) == 1, path


def test_identical_commits_are_docs_only_with_nothing_changed(tmp_path, capsys):
    repo = _repo(tmp_path)
    a = _git(repo, "rev-parse", "HEAD")
    assert drift.main(["--repo", str(repo), a, a, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["changed"] == []


def test_a_deleted_code_file_is_code(tmp_path, capsys):
    repo = _repo(tmp_path)
    a = _git(repo, "rev-parse", "HEAD")
    (repo / "mio" / "a.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "rm")
    b = _git(repo, "rev-parse", "HEAD")
    assert drift.main(["--repo", str(repo), a, b, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == ["mio/a.py"]


def test_an_unknown_commit_is_a_usage_error(tmp_path, capsys):
    repo = _repo(tmp_path)
    a = _git(repo, "rev-parse", "HEAD")
    assert drift.main(["--repo", str(repo), a, "0" * 40]) == 2
    assert "drift" in capsys.readouterr().err


def test_the_text_output_names_each_file_and_its_class(tmp_path, capsys):
    repo = _repo(tmp_path)
    a = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "DECISIONS.md", "# D\n## RFI-1\n")
    b = _commit(repo, "mio/a.py", "x = 2\n")
    drift.main(["--repo", str(repo), a, b])
    out = capsys.readouterr().out
    assert "docs  DECISIONS.md" in out and "code  mio/a.py" in out
    assert out.strip().endswith("code moved")


def test_launcher_knows_the_command():
    from factory import cli

    assert cli.COMMANDS["drift"] == "factory.drift"


def test_the_package_installs_a_factory_drift_script():
    import tomllib
    from pathlib import Path

    data = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    )
    assert data["project"]["scripts"]["factory-drift"] == "factory.drift:main"
