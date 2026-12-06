"""Collateral check and agent-started stacks: ``factory-*`` is exempt, the rest is not.

A concurrent worker's scratch stack used to read as host churn and failed an
unrelated run. The runner already exempts ``factory-*`` Compose projects; bare
``docker run`` containers named ``factory-*`` get the same treatment. The
exemption must never hide a real collision, so the negatives matter as much as
the positives. Deterministic: no Docker.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from factory.policy import ProtectedProjectSnapshot as Snap


def _report(before, after):
    return before.collateral_damage_report(after)


def test_a_new_bare_factory_container_is_not_collateral():
    before = Snap()
    after = Snap(unlabeled=[("factory-qa-t7-postgres", "a1", "running")])
    assert _report(before, after) == {"protected": [], "unexpected": []}


def test_a_bare_factory_container_changing_state_is_not_collateral():
    before = Snap(unlabeled=[("factory-qa-t7-postgres", "a1", "running")])
    after = Snap(unlabeled=[("factory-qa-t7-postgres", "a1", "exited")])
    assert _report(before, after)["unexpected"] == []


def test_a_bare_container_without_the_prefix_is_still_collateral():
    before = Snap()
    after = Snap(unlabeled=[("qa-c2-pg", "b2", "running")])
    assert len(_report(before, after)["unexpected"]) == 1


def test_a_lookalike_prefix_is_not_exempt():
    for name in ("factoryx-pg", "my-factory-pg", "Factory-pg", "factory_pg"):
        after = Snap(unlabeled=[(name, "c3", "running")])
        assert len(_report(Snap(), after)["unexpected"]) == 1, name


def test_a_foreign_container_is_reported_even_beside_a_factory_one():
    before = Snap(unlabeled=[("factory-qa-t7-pg", "a1", "running")])
    after = Snap(
        unlabeled=[
            ("factory-qa-t7-pg", "a1", "running"),
            ("somebody-elses-db", "d4", "exited"),
        ]
    )
    detail = " ".join(_report(before, after)["unexpected"])
    assert "somebody-elses-db" in detail
    assert "factory-qa-t7-pg" not in detail


def test_a_removed_foreign_container_is_collateral():
    before = Snap(unlabeled=[("keep-me", "e5", "running")])
    assert len(_report(before, Snap())["unexpected"]) == 1


def test_a_protected_project_change_stays_protected_beside_factory_noise(
    monkeypatch,
):
    monkeypatch.setattr("factory.policy.protected_projects", lambda: {"prod-stack"})
    before = Snap(
        projects={"prod-stack": [("db", "old", "running")]},
        unlabeled=[],
    )
    after = Snap(
        projects={"prod-stack": [("db", "new", "running")]},
        unlabeled=[("factory-qa-t7-pg", "a1", "running")],
    )
    report = _report(before, after)
    assert len(report["protected"]) == 1
    assert report["unexpected"] == []


def test_a_factory_named_compose_project_is_still_exempt():
    before = Snap()
    after = Snap(projects={"factory-t-1-ab12cd": [("app", "x", "running")]})
    assert _report(before, after) == {"protected": [], "unexpected": []}
