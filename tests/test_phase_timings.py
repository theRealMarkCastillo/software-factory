"""Every run records how long each phase took.

Why: build time could not be split into phases, so the slow part of a
two-hour card was a guess. A run now reports seconds per stage under
``timings``. Deterministic: a fake clock, no Docker.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from factory import runner


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t

    def tick(self, s):
        self.t += s


def _result(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(runner, "_now", clock)
    return runner.RunResult(card_id="c", project_name="p"), clock


def test_time_is_charged_to_the_stage_it_was_spent_in(monkeypatch):
    r, clock = _result(monkeypatch)
    r.stage = "running"
    clock.tick(30)
    r.stage = "collecting_logs"
    clock.tick(5)
    r.stage = "tearing_down"
    clock.tick(12)
    d = r.to_dict()["timings"]
    assert d["running"] == 30.0
    assert d["collecting_logs"] == 5.0
    assert d["tearing_down"] == 12.0


def test_the_open_stage_is_counted_when_the_result_is_read(monkeypatch):
    r, clock = _result(monkeypatch)
    r.stage = "running"
    clock.tick(7)
    assert r.to_dict()["timings"]["running"] == 7.0
    clock.tick(3)
    assert r.to_dict()["timings"]["running"] == 10.0


def test_a_stage_entered_twice_adds_up(monkeypatch):
    r, clock = _result(monkeypatch)
    r.stage = "running"
    clock.tick(4)
    r.stage = "collecting_logs"
    clock.tick(1)
    r.stage = "running"
    clock.tick(6)
    assert r.to_dict()["timings"]["running"] == 10.0


def test_setting_the_same_stage_again_does_not_reset_the_clock(monkeypatch):
    r, clock = _result(monkeypatch)
    r.stage = "running"
    clock.tick(4)
    r.stage = "running"
    clock.tick(4)
    assert r.to_dict()["timings"]["running"] == 8.0


def test_a_new_result_reports_no_timings_but_the_key_exists(monkeypatch):
    r, _ = _result(monkeypatch)
    assert r.to_dict()["timings"] == {"not_started": 0.0}


def test_preflight_charges_each_gate_to_its_own_stage(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(runner, "_now", clock)

    def lint(*a, **k):
        clock.tick(2)
        return {"status": "pass", "passed": True}

    def audit(*a, **k):
        clock.tick(40)
        return {"status": "pass", "passed": True}

    def cov(*a, **k):
        clock.tick(300)
        return {"status": "pass", "passed": True}

    monkeypatch.setattr(runner, "run_lint_gate", lint)
    monkeypatch.setattr(runner, "run_dependency_audit", audit)
    monkeypatch.setattr(runner, "run_coverage_gate", cov)
    monkeypatch.setattr(runner, "_diff_has_added_python", lambda *a: True)
    res = runner.RunResult(card_id="c", project_name="")
    assert runner._run_preflight_gates(tmp_path, res, {"ref": "main"}) is True
    t = res.to_dict()["timings"]
    assert t["lint_gate"] == 2.0
    assert t["audit_gate"] == 40.0
    assert t["coverage_gate"] == 300.0


def test_after_the_clock_stops_two_reads_agree_exactly(monkeypatch):
    r, clock = _result(monkeypatch)
    r.stage = "running"
    clock.tick(3)
    r.stage = "policy_violation"
    clock.tick(0.004)
    r.stop_clock()
    first = r.to_dict()["timings"]
    clock.tick(0.009)
    assert r.to_dict()["timings"] == first
    assert first["running"] == 3.0


def test_every_result_json_write_stops_the_clock_first():
    import re
    from pathlib import Path

    src = Path(runner.__file__).read_text()
    writes = [m.start() for m in re.finditer(r'"result\.json"\)\.write_text', src)]
    assert writes, "no result.json writes found"
    for pos in writes:
        window = src[max(0, pos - 200) : pos]
        assert "stop_clock()" in window, src[pos - 120 : pos + 40]
