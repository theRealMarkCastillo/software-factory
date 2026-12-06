"""Removing an already-stopped foreign container is not collateral damage.

Why: a run on the FalkorDB card failed its collateral check because someone
tidied exited containers of five unrelated projects while it ran. The check
exists to catch a run damaging live host state; a container that was already
stopped before the run cannot have been stopped by it, and its removal leaves
nothing running changed. Protected projects stay strict: any change there is
still reported. Anything other than "was stopped, now gone" is still reported.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from factory import policy
from factory.policy import ProtectedProjectSnapshot as Snap


def _report(before, after):
    return before.collateral_damage_report(after)


def test_a_stopped_foreign_compose_project_removed_is_not_collateral():
    before = Snap(
        projects={"catproof-local": [("catproof-local-app-1", "a", "exited")]}
    )
    after = Snap()
    assert _report(before, after) == {"protected": [], "unexpected": []}


def test_several_stopped_projects_removed_at_once_are_not_collateral():
    before = Snap(
        projects={
            "haha-lab": [
                ("haha-lab-app-1", "a", "exited"),
                ("haha-lab-db-1", "b", "exited"),
            ],
            "lemon-dev": [("lemon-dev-db-1", "c", "exited")],
        }
    )
    assert _report(before, Snap()) == {"protected": [], "unexpected": []}


def test_a_running_foreign_container_removed_is_still_collateral():
    before = Snap(projects={"other": [("other-app-1", "a", "running")]})
    assert len(_report(before, Snap())["unexpected"]) == 1


def test_a_project_with_one_running_and_one_stopped_removed_is_collateral():
    before = Snap(
        projects={
            "other": [("other-app-1", "a", "running"), ("other-db-1", "b", "exited")]
        }
    )
    assert len(_report(before, Snap())["unexpected"]) == 1


def test_only_the_stopped_member_removed_is_not_collateral():
    before = Snap(
        projects={
            "other": [("other-app-1", "a", "running"), ("other-db-1", "b", "exited")]
        }
    )
    after = Snap(projects={"other": [("other-app-1", "a", "running")]})
    assert _report(before, after)["unexpected"] == []


def test_a_stopped_container_that_starts_is_still_collateral():
    before = Snap(projects={"other": [("other-app-1", "a", "exited")]})
    after = Snap(projects={"other": [("other-app-1", "a", "running")]})
    assert len(_report(before, after)["unexpected"]) == 1


def test_a_new_foreign_container_is_still_collateral():
    after = Snap(projects={"other": [("other-app-1", "a", "exited")]})
    assert len(_report(Snap(), after)["unexpected"]) == 1


def test_a_stopped_bare_container_removed_is_not_collateral():
    before = Snap(unlabeled=[("c3qa-pg", "a", "exited")])
    assert _report(before, Snap())["unexpected"] == []


def test_a_running_bare_container_removed_is_still_collateral():
    before = Snap(unlabeled=[("c3qa-pg", "a", "running")])
    assert len(_report(before, Snap())["unexpected"]) == 1


@pytest.mark.parametrize("status", ["exited", "created", "dead"])
def test_every_not_running_status_counts_as_stopped(status):
    before = Snap(projects={"other": [("other-app-1", "a", status)]})
    assert _report(before, Snap())["unexpected"] == []


@pytest.mark.parametrize("status", ["running", "paused", "restarting", "removing"])
def test_a_live_status_is_not_stopped(status):
    before = Snap(projects={"other": [("other-app-1", "a", status)]})
    assert len(_report(before, Snap())["unexpected"]) == 1


def test_a_protected_project_stays_strict_even_when_stopped(monkeypatch):
    monkeypatch.setattr(policy, "protected_projects", lambda: {"mio"})
    before = Snap(projects={"mio": [("mio-app-1", "a", "exited")]})
    report = _report(before, Snap())
    assert len(report["protected"]) == 1 and report["unexpected"] == []
