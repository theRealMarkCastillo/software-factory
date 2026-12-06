"""
Factory Compose execution wrapper.

This is the ONLY code path allowed to actually build/run/teardown Docker
Compose environments for factory cards. It sits on top of factory.policy
and adds no privilege the policy module doesn't already enforce -- it
just sequences preflight -> run -> postflight -> cleanup, and guarantees
cleanup runs even on failure.

Usage (CLI):
    python3 -m factory.runner \
        --card t_abc123 \
        --repo /path/to/repo \
        --compose compose.factory.yml \
        --test-service test \
        --timeout 300

Path arguments (--compose, --env-file, --env-example) are repo-relative by
default (e.g. --compose docker-compose.yml for a file in the repo root). An
absolute path, or a path relative to the current working directory that
already exists, is used as-is instead of being re-joined onto --repo.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

from factory.audit import run_dependency_audit
from factory.coverage import _diff_added_lines, run_coverage_gate
from factory.datamodel import DATA_MODEL_FILENAME, run_data_model_gate
from factory.evidence import (
    MODES,
    REQUIRED_ARTIFACTS,
    capture_source,
    check_evidence,
    resolve_base_info,
    write_evidence_manifest,
)
from factory.holdout import load_holdout
from factory.lint import run_lint_gate
from factory.policy import (
    PolicyViolation,
    ProtectedProjectSnapshot,
    _acquire_port_lock,
    allocate_host_ports,
    assert_safe_compose_file,
    assert_safe_repo_root,
    deployment_port_target,
    holdout_override,
    new_factory_project,
    rewrite_deployment_ports,
    run_compose,
    teardown,
)


class PreDockerPolicyViolation(PolicyViolation):
    """A refusal from validation before any Docker work begins."""

    project_name: str


def _now() -> float:
    """The clock phase timings use (a seam for tests)."""
    return time.monotonic()


@dataclass
class RunResult:
    card_id: str
    project_name: str
    exit_code: int | None = None
    passed: bool = False
    stage: str = "not_started"
    error: str | None = None
    artifacts_dir: str | None = None
    duration_s: float = 0.0
    collateral_damage: bool = False
    gates: dict = field(default_factory=dict)
    gates_run: bool = True
    mode: str = "acceptance"
    log: list[str] = field(default_factory=list)

    def __setattr__(self, name, value):
        # Charge the time spent in the stage being left, so every run reports
        # seconds per phase without each assignment site doing the sums.
        if name == "stage":
            current = self.__dict__.get("stage")
            if current == value and "_stage_since" in self.__dict__:
                return
            now = _now()
            since = self.__dict__.get("_stage_since")
            if current is not None and since is not None:
                spent = self.__dict__.setdefault("_timings", {})
                spent[current] = spent.get(current, 0.0) + (now - since)
            object.__setattr__(self, "_stage_since", now)
        object.__setattr__(self, name, value)

    def stop_clock(self) -> None:
        """Fold the open stage into the timings and stop counting.

        Called once the run has ended, before the result is serialised, so the
        dict written to ``result.json`` and any later ``to_dict()`` agree to the
        last digit instead of drifting by the milliseconds between the calls.
        """
        since = self.__dict__.get("_stage_since")
        if since is not None:
            spent = self.__dict__.setdefault("_timings", {})
            spent[self.stage] = spent.get(self.stage, 0.0) + (_now() - since)
            object.__setattr__(self, "_stage_since", None)

    def timings(self) -> dict:
        """Seconds per stage, counting the stage still open."""
        out = dict(self.__dict__.get("_timings", {}))
        since = self.__dict__.get("_stage_since")
        if since is not None:
            out[self.stage] = out.get(self.stage, 0.0) + (_now() - since)
        return {k: round(v, 2) for k, v in out.items()}

    def to_dict(self) -> dict:
        return {
            "card_id": self.card_id,
            "project_name": self.project_name,
            "exit_code": self.exit_code,
            "passed": self.passed,
            "stage": self.stage,
            "error": self.error,
            "artifacts_dir": self.artifacts_dir,
            "duration_s": round(self.duration_s, 2),
            "collateral_damage": self.collateral_damage,
            "gates": self.gates,
            "gates_run": self.gates_run,
            "mode": self.mode,
            "log": self.log,
            "timings": self.timings(),
        }


def _gate_dict(outcome) -> dict:
    """Normalize a gate result to a plain dict for RunResult/manifest folding."""
    if isinstance(outcome, dict):
        return outcome
    to_dict = getattr(outcome, "to_dict", None)
    if callable(to_dict):
        converted = to_dict()
        return converted if isinstance(converted, dict) else {"raw": str(converted)}
    return {"raw": str(outcome)}


def _diff_has_added_python(repo: Path, base: str) -> bool:
    """True when the diff vs `base` adds at least one python line.

    If the diff cannot be computed (not a git repo, base missing), we err on
    the side of running the gate rather than skipping it.
    """
    added, _err = _diff_added_lines(repo, base)
    if added is None:
        return True
    return any(added.values())


def _run_preflight_gates(repo: Path, result: RunResult, base_info: dict) -> bool:
    """Run the audit/coverage/datamodel gates and record their results.

    ``base_info`` is the immutable diff base captured BEFORE any gate ran
    (``{"ref", "kind", "sha"}``); coverage measures against that SHA and records
    it, so the gate's measurement is bound to the same base a later promotion
    must advance from.

    Returns True when all gates pass. Never raises: a gate that throws is
    itself a fail-closed condition. Called BEFORE anything touches Docker.

    Each gate records its full result on ``result.gates`` (folding into the
    evidence manifest happens in ``run_factory_card``). Failure is per-gate:
    a failing gate stops the pipeline at its own stage and Docker never runs.
    """
    base_ref = base_info.get("ref") or "main"
    base_sha = base_info.get("sha") or ""
    base_kind = base_info.get("kind") or "unresolved"
    coverage_base = {
        "base": base_ref,
        "base_sha": base_sha,
        "base_kind": base_kind,
    }
    diff_base = base_sha or base_ref

    venv_path = str(repo / ".venv") if (repo / ".venv").is_dir() else ""

    # 0. Lint gate: the cheapest gate runs first, uncached, so a lint error
    #    costs seconds instead of the whole run. Fails closed on a crash.
    result.stage = "lint_gate"
    try:
        lint = run_lint_gate(str(repo), venv_path=venv_path)
        result.gates["lint"] = _gate_dict(lint)
    except Exception as exc:  # noqa: BLE001 - gate crash is fail-closed evidence
        result.gates["lint"] = {
            "status": "error",
            "passed": False,
            "detail": f"{type(exc).__name__}: {exc}",
        }
    if not result.gates["lint"].get("passed", False):
        result.stage = "lint_gate"
        result.passed = False
        result.error = f"lint gate failed: {result.gates['lint'].get('detail')}"
        return False

    # 1. Dependency audit gate. venv_path points at what ACTUALLY runs when a
    #    repo-local .venv exists; a confirmed vulnerability fails closed.
    result.stage = "audit_gate"
    try:
        audit = run_dependency_audit(str(repo), venv_path=venv_path)
        result.gates["audit"] = _gate_dict(audit)
    except Exception as exc:  # noqa: BLE001 - gate crash is fail-closed evidence
        result.gates["audit"] = {
            "status": "error",
            "passed": False,
            "detail": f"{type(exc).__name__}: {exc}",
        }
    # Fail closed: only a verified pass (or a substantiated no-manifest
    # inapplicability) may advance to Docker. An audit that could not read or
    # verify a report is not a warning -- it is a blocking gate result.
    audit_status = result.gates["audit"].get("status")
    if audit_status not in ("pass", "no_manifest"):
        result.log.append(
            f"dependency audit blocked the run: {result.gates['audit'].get('detail')}"
        )
        result.stage = "audit_gate"
        result.passed = False
        result.error = f"audit gate failed: {result.gates['audit'].get('detail')}"
        return False

    # 2. Coverage delta gate. Skipped entirely (a log line, not a pass) when
    #    the diff vs base adds no python lines -- nothing new to measure.
    if _diff_has_added_python(repo, diff_base):
        result.stage = "coverage_gate"
        try:
            cov = run_coverage_gate(str(repo), base=diff_base, require_fresh=True)
            cov = _gate_dict(cov)
            cov.update(coverage_base)
            result.gates["coverage"] = cov
        except Exception as exc:  # noqa: BLE001 - gate crash is fail-closed evidence
            result.gates["coverage"] = {
                "status": "error",
                "passed": False,
                "detail": f"{type(exc).__name__}: {exc}",
                **coverage_base,
            }
        if not result.gates["coverage"].get("passed", False):
            result.stage = "coverage_gate"
            result.passed = False
            result.error = (
                f"coverage gate failed: {result.gates['coverage'].get('detail')}"
            )
            return False
    else:
        result.gates["coverage"] = {
            "status": "skipped",
            "reason": "no_added_python",
            **coverage_base,
        }
        result.log.append(
            f"coverage gate skipped: no added python lines vs {base_ref!r}"
        )

    # 3. Data-model gate: run only when a data-model.yml is present.
    if (repo / DATA_MODEL_FILENAME).is_file():
        result.stage = "datamodel_gate"
        try:
            dm = run_data_model_gate(str(repo))
            result.gates["datamodel"] = _gate_dict(dm)
        except Exception as exc:  # noqa: BLE001 - gate crash is fail-closed evidence
            result.gates["datamodel"] = {
                "status": "error",
                "passed": False,
                "detail": f"{type(exc).__name__}: {exc}",
            }
        if result.gates["datamodel"].get("status") != "pass":
            result.stage = "datamodel_gate"
            result.passed = False
            result.error = (
                f"data-model gate failed: {result.gates['datamodel'].get('detail')}"
            )
            return False
    else:
        result.gates["datamodel"] = {"status": "skipped", "reason": "no_data_model"}
        result.log.append(f"data-model gate skipped: no {DATA_MODEL_FILENAME}")

    return True


def _resolve_input_path(
    repo: Path, raw: str, kind: str, *, required: bool = True
) -> Path:
    """Resolve a runner input path that may be repo-relative or as-given.

    ``raw`` is the path exactly as supplied by the caller. It is first tried
    repo-relative (``repo / raw``, the documented default), then as-given
    (absolute, or relative to the current working directory). When ``required``
    and neither interpretation exists, raise a PolicyViolation naming both
    tried paths and clarifying that compose/env paths are repo-relative. When
    ``required`` is False (used for optional env files), fall back to the
    repo-relative interpretation even if it does not exist so the caller can
    record its absence.
    """
    raw_path = Path(raw)
    repo_joined = repo / raw_path
    candidates = [repo_joined, raw_path]
    for cand in candidates:
        try:
            if cand.is_file():
                return cand.resolve()
        except OSError:
            continue
    if required:
        tried = ", ".join(str(c) for c in candidates)
        raise PolicyViolation(
            f"{kind} not found under either interpretation (tried: {tried}). "
            f"{kind} paths are repo-relative; pass a path relative to the "
            f"repo root (e.g. docker-compose.yml) or an absolute path."
        )
    return (repo / raw_path).resolve()


def _load_compose_files(
    compose_files: list[Path],
    repo_root: Path | None = None,
    *,
    deployment: bool = False,
) -> dict:
    """Validate every input, then merge mappings for final policy validation.

    Validation is deliberately conservative: overrides cannot legalize an
    unsafe declaration in an earlier file. This avoids relying on an
    incomplete reimplementation of Compose's sequence and reset semantics.

    ``compose_files`` must already be resolved absolute paths (see
    ``_resolve_input_path``).
    """
    if yaml is None:
        raise PolicyViolation("pyyaml is required to statically validate compose files")
    merged: dict = {"services": {}}

    def merge(left: dict, right: dict) -> dict:
        out = dict(left)
        for key, value in right.items():
            if isinstance(out.get(key), dict) and isinstance(value, dict):
                out[key] = merge(out[key], value)
            else:
                out[key] = value
        return out

    for full in compose_files:
        if not full.is_file():
            raise PolicyViolation(f"compose file not found: {full}")
        with open(full) as f:
            doc = yaml.safe_load(f) or {}
        if not isinstance(doc, dict):
            raise PolicyViolation(f"compose document must be a mapping: {full}")
        assert_safe_compose_file(
            doc,
            repo_root=repo_root or compose_files[0].parent,
            require_services=False,
            deployment=deployment,
        )
        merged = merge(merged, doc)
    return merged


def _run_holdout(card_id, repo, compose_files, model, suite, run_id, timeout):
    """A second disposable project; all potentially secret diagnostics stay private."""
    from factory.holdout import summary_counts

    block = {
        **suite.digests,
        "project_name": new_factory_project(card_id + "-holdout"),
        "exit_code": None,
        "passed": None,
        "failed": None,
        "duration_s": 0.0,
        "teardown_ok": False,
        "safety_clean": False,
    }
    start = time.monotonic()
    # Validate again before creating output; runs/ may not contain symlinks.
    current = load_holdout(str(suite.root), repo)
    if current.digests != suite.digests:
        return block
    private = suite.root / "runs" / run_id
    private.mkdir(parents=True, exist_ok=False, mode=0o700)
    override = private / "compose.override.yml"
    override.write_text(yaml.safe_dump(holdout_override(model, str(suite.root), repo)))
    files = [*compose_files, str(override)]
    project_directory = str(Path(compose_files[0]).parent)
    before = ProtectedProjectSnapshot.capture()
    try:
        proc = run_compose(
            block["project_name"],
            files,
            [
                "up",
                "--build",
                "--abort-on-container-exit",
                "--exit-code-from",
                suite.service,
                suite.service,
            ],
            timeout=timeout,
            project_directory=project_directory,
        )
        block["exit_code"] = proc.returncode
        (private / "stdout.log").write_text(proc.stdout or "")
        (private / "stderr.log").write_text(proc.stderr or "")
        block.update(summary_counts(proc.stdout or ""))
        logs = run_compose(
            block["project_name"],
            files,
            ["logs", "--no-color"],
            timeout=60,
            project_directory=project_directory,
        )
        (private / "compose.stdout.log").write_text(logs.stdout or "")
        (private / "compose.stderr.log").write_text(logs.stderr or "")
    except Exception as exc:  # noqa: BLE001 - never leak command/output into public evidence
        (private / "exception.log").write_text(str(exc))
        for name in ("stdout", "stderr"):
            value = getattr(exc, name, "") or ""
            if isinstance(value, bytes):
                value = value.decode(errors="replace")
            (private / f"{name}.log").write_text(value)
        block["exit_code"] = 124 if isinstance(exc, subprocess.TimeoutExpired) else 125
    finally:
        try:
            proc = teardown(
                block["project_name"], files, project_directory=project_directory
            )
            block["teardown_ok"] = proc.returncode == 0
            (private / "teardown.stdout.log").write_text(proc.stdout or "")
            (private / "teardown.stderr.log").write_text(proc.stderr or "")
        except Exception as exc:  # noqa: BLE001
            (private / "teardown.exception.log").write_text(str(exc))
        try:
            after = ProtectedProjectSnapshot.capture()
            block["safety_clean"] = not before.diff(after)
        except Exception as exc:  # noqa: BLE001
            (private / "snapshot.exception.log").write_text(str(exc))
    block["duration_s"] = round(time.monotonic() - start, 3)
    if load_holdout(str(suite.root), repo).digests != suite.digests:
        block["exit_code"] = 125
    return block


def run_factory_card(
    card_id: str,
    repo_path: str,
    compose_files: list[str],
    test_service: str | None = None,
    timeout: int = 900,
    artifacts_root: str = "~/.hermes/kanban/factory-artifacts",
    entry_point: str = "docker compose test service",
    env_file: str = ".env",
    env_example: str = ".env.example",
    fixture_paths: list[str] | None = None,
    run_gates: bool = True,
    mode: str | None = None,
    base_ref: str | None = None,
    deployment: bool = False,
    check: str | None = None,
    wait_timeout: int = 300,
    holdout: str | None = None,
) -> RunResult:
    """
    Full sanctioned lifecycle for a factory Compose job:
      1. Statically validate the compose config (policy.assert_safe_compose_file)
      1b. Capture the source revision and the immutable diff-base SHA, run the
          pre-Docker gates (audit / coverage / data-model) against that base and
          fail closed at the first failing gate -- Docker never builds on top of
          a gate that did not pass. Gate results are recorded on the RunResult
          and folded into the evidence manifest.
      2. Snapshot all host containers (preflight)
      3. Generate a unique factory-* project name
      4. docker compose up --build --abort-on-container-exit --exit-code-from <test_service>
      5. Collect logs to an artifacts directory
      6. ALWAYS tear down (finally block) -- own resources only
      7. Snapshot all host containers again (postflight) and classify changes
      8. A known protected-project change is a safety incident with a durable
         marker; unknown-host churn is still a failed collateral warning.
      9. Capture the end-of-run source snapshot, write a schema-v2 evidence
         manifest (source start/end, base SHA, engine fingerprint, teardown,
         safety, hashed logs, checksum sidecar) and enforce it with the shared
         schema-v2 checker: a green run whose evidence cannot be certified is
         itself a failure.

    ``mode`` selects acceptance (default when gates run) or diagnostic (the
    default when gates are disabled). Diagnostic evidence is recorded honestly
    and can never certify. An explicit ``mode="acceptance"`` together with
    ``run_gates=False`` is refused before any gate or Docker work: the
    contradiction must not be recordable.

    Intentional breaking-behavior change : the pre-Docker gates
    run by DEFAULT (``run_gates=True``). Previously the runner never
    invoked the gates at all, so a green result carried no audit/coverage/data-
    model guarantee. To opt out, pass ``run_gates=False`` (or ``--no-gates`` on
    the CLI); a disabled-gate run is visibly second-class and records
    ``gates_run: false`` / ``mode: "diagnostic"``.
    """
    if holdout is not None:
        if deployment:
            raise ValueError("--holdout forbids --deployment")
        if not run_gates:
            raise ValueError("--holdout forbids --no-gates")
        if mode not in (None, "acceptance"):
            raise ValueError("--holdout forbids diagnostic mode")
    if deployment and (not check or test_service is not None):
        raise ValueError("deployment requires --check and forbids --test-service")
    if deployment and (not run_gates or mode not in (None, "deployment")):
        raise ValueError("deployment requires gates and deployment evidence mode")
    if wait_timeout <= 0:
        raise ValueError("wait timeout must be positive")
    test_service = "test" if test_service is None else test_service
    if mode is not None and mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}: {mode!r}")
    if mode == "acceptance" and not run_gates:
        raise ValueError(
            "explicit acceptance mode requires gates; --no-gates can only "
            "produce diagnostic evidence"
        )
    resolved_mode = (
        "deployment"
        if deployment
        else mode or ("acceptance" if run_gates else "diagnostic")
    )
    if resolved_mode == "deployment" and not deployment:
        raise ValueError("deployment evidence requires deployment execution")

    project_name = new_factory_project(card_id)
    try:
        repo = Path(repo_path).expanduser().resolve()
        if not repo.is_dir():
            raise PolicyViolation(f"repo path does not exist: {repo}")
        # Reject a sensitive subject root before resolving any compose/env input or
        # touching Docker. This closes the repo_root=/etc reachability path.
        assert_safe_repo_root(repo)
        holdout_suite = load_holdout(holdout, repo) if holdout is not None else None
        if holdout_suite is not None:
            public_root = Path(artifacts_root).expanduser().resolve()
            if (
                public_root.is_relative_to(holdout_suite.root)
                or holdout_suite.root.is_relative_to(public_root)
                or repo.is_relative_to(holdout_suite.root)
            ):
                raise PolicyViolation(
                    "holdout, repository and public artifacts must not overlap"
                )
        holdout_block = None
        check_path = None
        if deployment:
            assert check is not None
            check_path = (repo / check).resolve()
            if (
                Path(check).is_absolute()
                or not check_path.is_relative_to(repo)
                or not check_path.is_file()
                or not os.access(check_path, os.X_OK)
            ):
                raise PolicyViolation(
                    "--check must be a repo-relative executable inside the repo"
                )

        result = RunResult(
            card_id=card_id, project_name="", mode=resolved_mode, gates_run=run_gates
        )
        start = time.time()

        # The shared evidence structure requires this input in every run mode.
        # Refuse before gates or host work, retaining the late check as a backstop.
        example_path = _resolve_input_path(
            repo, env_example, "env example", required=False
        )
        if not example_path.is_file():
            result.project_name = project_name
            result.stage = "env_example_missing"
            expected = (
                str(example_path.relative_to(repo))
                if example_path.is_relative_to(repo)
                else str(example_path)
            )
            result.error = (
                f"Required env example missing: {expected}; "
                "add the file or pass --env-example <path>"
            )
            artifacts_dir = Path(artifacts_root).expanduser() / result.project_name
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            result.artifacts_dir = str(artifacts_dir)
            result.duration_s = time.time() - start
            result.stop_clock()
            (artifacts_dir / "result.json").write_text(
                json.dumps(result.to_dict(), indent=2) + "\n"
            )
            return result

        # 1. Static validation before anything touches Docker.
        result.stage = "validating_compose"
        resolved_compose = [
            _resolve_input_path(repo, f, "compose file") for f in compose_files
        ]
        if deployment:
            # Inspect each original file: a later override or allocated rewrite must
            # never conceal an unsafe developer-facing publication. No gate/waiver
            # setting can bypass this check, and refusal performs no Docker work.
            assert yaml is not None
            refusals = []
            for path in resolved_compose:
                doc = yaml.safe_load(path.read_text()) or {}
                if not isinstance(doc, dict):
                    raise PolicyViolation(f"compose document must be a mapping: {path}")
                for service, config in (doc.get("services") or {}).items():
                    if not isinstance(config, dict):
                        continue  # ordinary Compose validation diagnoses this below
                    mappings = config.get("ports") or []
                    if not isinstance(mappings, list):
                        raise PolicyViolation("deployment ports must be a list")
                    for mapping in mappings:
                        try:
                            deployment_port_target(mapping)
                        except PolicyViolation as exc:
                            refusals.append(
                                {
                                    "file": str(path),
                                    "service": service,
                                    "spec": mapping,
                                    "reason": str(exc),
                                }
                            )
            if refusals:
                result.project_name = project_name
                result.stage = "exposure_refused"
                result.error = "\n".join(
                    f"{item['file']}: service {item['service']!r}, "
                    f"port {item['spec']!r}: {item['reason']}"
                    for item in refusals
                )
                artifacts_dir = Path(artifacts_root).expanduser() / result.project_name
                artifacts_dir.mkdir(parents=True, exist_ok=True)
                result.artifacts_dir = str(artifacts_dir)
                result.duration_s = time.time() - start
                source = capture_source(repo)
                write_evidence_manifest(
                    artifacts_dir,
                    repo,
                    entry_point=entry_point,
                    command=[],
                    mode=resolved_mode,
                    gates_run=run_gates,
                    source_start=source,
                    source_end=source,
                    base=resolve_base_info(
                        repo, "main" if base_ref is None else base_ref
                    ),
                    runtime={
                        "deployment": {"exposure_refusals": refusals},
                        "teardown": {
                            "attempted": False,
                            "ok": False,
                            "detail": "source exposure refused before Docker",
                        },
                        "safety": {
                            "postflight": "not_run",
                            "protected_changes": [],
                            "unexpected_changes": [],
                            "collateral_damage": False,
                        },
                    },
                    card_id=card_id,
                    project_name=result.project_name,
                    execution={
                        "exit_code": result.exit_code,
                        "passed": False,
                        "stage": result.stage,
                        "error": result.error,
                        "duration_s": round(result.duration_s, 2),
                    },
                )
                return result
        merged_compose = _load_compose_files(
            resolved_compose, repo_root=repo, deployment=deployment
        )
        assert_safe_compose_file(merged_compose, repo_root=repo, deployment=deployment)
        if holdout_suite is not None:
            holdout_override(merged_compose, str(holdout_suite.root), repo)
        if not deployment and test_service not in merged_compose.get("services", {}):
            raise PolicyViolation(
                f"test_service '{test_service}' not found in compose services: "
                f"{list(merged_compose.get('services', {}).keys())}"
            )

        result.project_name = project_name

        # 1b. Capture the source and the immutable diff base BEFORE any gate runs,
        #     then run the gates against that captured base. Resolving the base only
        #     afterwards could not bind what was actually measured.
        base_info = resolve_base_info(repo, "main" if base_ref is None else base_ref)
        if base_info["kind"] != "commit":
            code = base_info.get("error", "base_not_found")
            if base_ref is not None or code != "base_not_found":
                result.stage = "base_resolution"
                alternatives = ", ".join(base_info.get("alternatives", []))
                result.error = (
                    f"{code}: cannot resolve diff base to a commit: {base_info['ref']}"
                )
                if alternatives:
                    result.error += f"; alternatives: {alternatives}"
                result.duration_s = time.time() - start
                return result
            # Legacy omitted-main diagnostics retain execution and artifacts, but
            # unresolved evidence still fails certification in the shared checker.
            base_info = {"ref": "main", "kind": "unresolved", "sha": ""}
        source_start = capture_source(repo)

        # Pre-Docker gates: fail closed BEFORE anything is built or run.
        result.gates_run = run_gates
        if not run_gates:
            result.gates["audit"] = {"status": "disabled", "reason": "gates_disabled"}
            result.gates["datamodel"] = {
                "status": "disabled",
                "reason": "gates_disabled",
            }
            result.gates["coverage"] = {
                "status": "disabled",
                "reason": "gates_disabled",
                "base": base_info["ref"],
                "base_sha": base_info["sha"],
                "base_kind": base_info["kind"],
            }
            result.log.append(
                "GATES SKIPPED (--no-gates): this run is second-class evidence "
                "and cannot certify an assembled-system claim on its own"
            )
        elif not _run_preflight_gates(repo, result, base_info):
            artifacts_dir = Path(artifacts_root).expanduser() / project_name
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            result.artifacts_dir = str(artifacts_dir)
            result.duration_s = time.time() - start
            result.stop_clock()
            (artifacts_dir / "result.json").write_text(
                json.dumps(result.to_dict(), indent=2) + "\n"
            )
            return result

        abs_compose_files = [str(p) for p in resolved_compose]

        artifacts_dir = Path(artifacts_root).expanduser() / project_name
    except PolicyViolation as exc:
        refusal = PreDockerPolicyViolation(*exc.args)
        refusal.project_name = project_name
        raise refusal from exc

    artifacts_dir.mkdir(parents=True, exist_ok=True)
    result.artifacts_dir = str(artifacts_dir)

    # 2. Preflight snapshot of protected projects.
    result.stage = "preflight_snapshot"
    before = ProtectedProjectSnapshot.capture()
    # Teardown is recorded in the evidence manifest: an attempted-but-failed
    # teardown can never certify, so the outcome must survive this function.
    teardown_state = {
        "attempted": False,
        "ok": False,
        "detail": "teardown never ran",
    }
    deployment_state = {}
    terminal_stage = None
    port_stack = ExitStack()
    up_args = (
        ["up", "-d", "--build", "--wait", "--wait-timeout", str(wait_timeout)]
        if deployment
        else [
            "up",
            "--build",
            "--abort-on-container-exit",
            "--exit-code-from",
            test_service,
        ]
    )

    try:
        if deployment:
            assert yaml is not None and check_path is not None
            port_stack.enter_context(_acquire_port_lock())
            count = sum(
                len(s.get("ports", []) or [])
                for s in merged_compose["services"].values()
            )
            ports = rewrite_deployment_ports(
                merged_compose, allocate_host_ports(count, lock_held=True)
            )
            assert_safe_compose_file(merged_compose, repo_root=repo, deployment=True)
            resolved = artifacts_dir / "compose.resolved.yml"
            resolved.write_text(yaml.safe_dump(merged_compose, sort_keys=False))
            abs_compose_files = [str(resolved.resolve())]
            deployment_state = {
                "ports": ports,
                "compose_sha256": hashlib.sha256(resolved.read_bytes()).hexdigest(),
                "check": {
                    "path": str(check_path.relative_to(repo)),
                    "sha256": hashlib.sha256(check_path.read_bytes()).hexdigest(),
                },
                "wait": {"ok": False},
                "check_outcome": {"ok": False},
            }
        # 3/4. Build and run, treating the test service's exit code as authoritative.
        result.stage = "running"
        proc = run_compose(
            project_name,
            abs_compose_files,
            up_args,
            timeout=timeout,
            **(
                {"project_directory": str(repo), "deployment": True}
                if deployment
                else {}
            ),
        )
        result.exit_code = proc.returncode
        result.passed = proc.returncode == 0
        if deployment:
            deployment_state["wait"] = {
                "ok": result.passed,
                "exit_code": proc.returncode,
            }
            if not result.passed:
                terminal_stage = "deployment_wait_failed"
            else:
                env = {
                    key: os.environ[key]
                    for key in ("PATH", "HOME", "TMPDIR", "LANG")
                    if key in os.environ
                }
                env["FACTORY_HOST"] = "127.0.0.1"
                for mapping in deployment_state["ports"]:
                    service = re.sub(r"[^A-Z0-9]", "_", mapping["service"].upper())
                    key = f"FACTORY_PORT_{service}_{mapping['target']}"
                    if key in env:
                        raise PolicyViolation(
                            "deployment port environment key collision"
                        )
                    env[key] = str(mapping["published"])
                try:
                    check_proc = subprocess.run(
                        [str(check_path)],
                        cwd=repo,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                        check=False,
                    )
                    result.exit_code = check_proc.returncode
                    result.passed = check_proc.returncode == 0
                    deployment_state["check_outcome"] = {
                        "ok": result.passed,
                        "exit_code": check_proc.returncode,
                    }
                    (artifacts_dir / "check.stdout.log").write_text(
                        check_proc.stdout or ""
                    )
                    (artifacts_dir / "check.stderr.log").write_text(
                        check_proc.stderr or ""
                    )
                    if not result.passed:
                        terminal_stage = "deployment_check_failed"
                except subprocess.TimeoutExpired as exc:
                    result.passed = False
                    result.exit_code = 124
                    result.error = str(exc)
                    terminal_stage = "deployment_check_timeout"
                    deployment_state["check_outcome"] = {"ok": False, "timeout": True}
                    for name, value in (("stdout", exc.stdout), ("stderr", exc.stderr)):
                        (artifacts_dir / f"check.{name}.log").write_text(
                            value.decode(errors="replace")
                            if isinstance(value, bytes)
                            else value or ""
                        )

        # 5. Collect logs regardless of outcome.
        result.stage = "collecting_logs"
        (artifacts_dir / "up.stdout.log").write_text(proc.stdout or "")
        (artifacts_dir / "up.stderr.log").write_text(proc.stderr or "")

        logs_proc = run_compose(
            project_name,
            abs_compose_files,
            ["logs", "--no-color"],
            timeout=60,
            **(
                {"project_directory": str(repo), "deployment": True}
                if deployment
                else {}
            ),
        )
        (artifacts_dir / "compose.log").write_text(logs_proc.stdout or "")

    except Exception as exc:  # noqa: BLE001 - a crashed/hung run still leaves evidence
        result.stage = "run_failed"
        result.error = str(exc)
        result.passed = False
        # Capture whatever partial output exists (e.g. TimeoutExpired carries
        if deployment:
            terminal_stage = (
                "deployment_wait_timeout"
                if isinstance(exc, subprocess.TimeoutExpired)
                else "deployment_run_failed"
            )
        elif isinstance(exc, subprocess.TimeoutExpired):
            terminal_stage = "run_timeout"
            result.error = f"run_timeout: exceeded --timeout {timeout}s: {exc}"
        # stdout/stderr) so a crashed/hung run still leaves evidence behind.
        partial_out = getattr(exc, "stdout", "") or ""
        partial_err = getattr(exc, "stderr", "") or ""
        if isinstance(partial_out, bytes):
            partial_out = partial_out.decode(errors="replace")
        if isinstance(partial_err, bytes):
            partial_err = partial_err.decode(errors="replace")
        try:
            if partial_out:
                (artifacts_dir / "up.stdout.log").write_text(partial_out)
            if partial_err:
                (artifacts_dir / "up.stderr.log").write_text(partial_err)
            (artifacts_dir / "RUN_FAILED.txt").write_text(
                f"{type(exc).__name__}: {exc}\n"
            )
        except OSError:
            pass  # artifact write is best-effort; the exception itself is recorded

    finally:
        # 6. Always tear down our own resources, no matter what happened above.
        # Don't overwrite an already-terminal stage ("run_failed") -- the stage
        # field must keep telling QC where the run actually died.
        if not result.stage.startswith(("SAFETY_INCIDENT", "COLLATERAL_WARNING")):
            result.stage = "tearing_down"
        teardown_state["attempted"] = True
        try:
            teardown_proc = teardown(
                project_name,
                abs_compose_files,
                **(
                    {"project_directory": str(repo), "deployment": True}
                    if deployment
                    else {}
                ),
            )
            if teardown_proc.returncode != 0:
                warning = f"teardown failed with exit code {teardown_proc.returncode}"
                teardown_state.update(
                    ok=False, detail=f"teardown exited {teardown_proc.returncode}"
                )
                result.log.append(warning)
                result.error = result.error or warning
                result.passed = False
            else:
                teardown_state.update(ok=True, detail="")
        except Exception as teardown_exc:  # noqa: BLE001 - teardown failure is reportable
            # Teardown failure is itself a reportable event, but we still
            # proceed to the postflight safety check -- that check is more
            # important than a clean stage transition.
            warning = f"teardown warning: {teardown_exc}"
            teardown_state.update(
                ok=False, detail=f"{type(teardown_exc).__name__}: {teardown_exc}"
            )
            result.log.append(warning)
            result.error = result.error or warning
            result.passed = False

        finally:
            port_stack.close()
        if deployment and not teardown_state["ok"]:
            terminal_stage = "deployment_teardown_failed"

    if result.passed and holdout_suite is not None:
        try:
            holdout_block = _run_holdout(
                card_id,
                repo,
                abs_compose_files,
                merged_compose,
                holdout_suite,
                project_name,
                timeout,
            )
            result.passed = (
                holdout_block["exit_code"] == 0
                and holdout_block["teardown_ok"]
                and holdout_block["safety_clean"]
                and not holdout_block["failed"]
            )
        except Exception:  # noqa: BLE001 - private diagnostics must never enter public artifacts
            result.passed = False
        if not result.passed:
            terminal_stage = "holdout_failed"
            result.error = "holdout failed (private output withheld)"

    # 7/8. Postflight safety verification -- this can override everything else.
    result.stage = "postflight_verification"
    try:
        after = ProtectedProjectSnapshot.capture()
    except PolicyViolation as exc:
        result.passed = False
        result.error = str(exc)
        result.stage = "postflight_failed"
        result.duration_s = time.time() - start
        (artifacts_dir / "POSTFLIGHT_FAILURE.txt").write_text(str(exc))
        return result

    collateral = before.collateral_damage_report(after)
    protected_changes = collateral["protected"]
    unexpected_changes = collateral["unexpected"]
    if protected_changes:
        detail = (
            "PROTECTED PROJECT STATE CHANGED -- factory run must be treated as a "
            "safety incident, not a normal failure:\n" + "\n".join(protected_changes)
        )
        result.collateral_damage = True
        result.passed = False
        result.error = detail
        result.stage = "SAFETY_INCIDENT"
        result.duration_s = time.time() - start
        (artifacts_dir / "SAFETY_INCIDENT.txt").write_text(detail)
        _write_danger_marker(card_id, project_name, detail, artifacts_root)
        return result
    if unexpected_changes:
        detail = (
            "UNEXPECTED CONTAINER STATE CHANGED -- factory run failed pending review:\n"
            + "\n".join(unexpected_changes)
        )
        result.collateral_damage = True
        result.passed = False
        result.error = detail
        result.stage = "COLLATERAL_WARNING"
        result.duration_s = time.time() - start
        result.log.append(detail)
        (artifacts_dir / "COLLATERAL_WARNING.txt").write_text(detail)
        return result

    result.stage = (
        "complete" if result.passed else terminal_stage or "complete_with_errors"
    )
    result.duration_s = time.time() - start
    # End-of-run source snapshot: proves the source did not move while the
    # gates measured it and Compose ran it. A change cannot certify.
    source_end = capture_source(repo)
    safety = {
        "postflight": "clean",
        "protected_changes": list(protected_changes),
        "unexpected_changes": list(unexpected_changes),
        "collateral_damage": bool(result.collateral_damage),
    }
    resolved_env_file = str(
        _resolve_input_path(repo, env_file, "env file", required=False)
    )
    resolved_env_example = str(
        _resolve_input_path(repo, env_example, "env example", required=False)
    )
    try:
        manifest_path = write_evidence_manifest(
            artifacts_dir,
            repo,
            entry_point=entry_point,
            command=["docker", "compose", *up_args],
            env_file=resolved_env_file,
            env_example=resolved_env_example,
            fixture_paths=fixture_paths or [],
            audit=result.gates.get("audit"),
            coverage=result.gates.get("coverage"),
            datamodel=result.gates.get("datamodel"),
            gates_run=result.gates_run,
            mode=resolved_mode,
            source_start=source_start,
            source_end=source_end,
            base=base_info,
            runtime={
                "teardown": teardown_state,
                "safety": safety,
                **({"deployment": deployment_state} if deployment else {}),
            },
            holdout=holdout_block,
            holdout_required=holdout_suite is not None,
            # A passing run must carry all three logs; a failed run records
            # whichever logs exist so the failure stays diagnosable.
            artifacts=list(REQUIRED_ARTIFACTS)
            + (
                ["compose.resolved.yml", "check.stdout.log", "check.stderr.log"]
                if deployment
                else []
            )
            if result.passed
            else None,
            card_id=card_id,
            project_name=project_name,
            execution={
                "exit_code": result.exit_code,
                "passed": result.passed,
                "stage": result.stage,
                "duration_s": round(result.duration_s, 2),
            },
        )
    except Exception as exc:  # noqa: BLE001 - evidence failures must fail the run
        result.passed = False
        result.stage = "evidence_generation"
        result.error = f"evidence generation failed: {exc}"
        result.log.append(result.error)
        return result
    # Evidence enforcement: the written manifest must itself pass the shared
    # schema-v2 checker -- schema identity, acceptance mode, clean/unchanged
    # source, complete execution, teardown, safety, gate policy, engine
    # identity and hashed artifacts. A manifest that cannot certify the claim
    # it records fails the run, even a green one. The legacy v1 reader is NOT
    # used here; it exists only for older artifacts and readers.
    manifest = json.loads(manifest_path.read_text())
    # Failed runs retain diagnostic evidence and their original failure;
    # only a candidate acceptance pass needs certification here.
    if not result.passed:
        return result
    try:
        evidence_check = check_evidence(manifest, artifacts_dir=artifacts_dir)
        failure = (
            ""
            if evidence_check.ok
            else f"{evidence_check.reason}: {evidence_check.detail}"
        )
    except Exception as exc:  # noqa: BLE001 - a crashing checker fails closed
        failure = f"checker_error: {type(exc).__name__}: {exc}"
    if failure:
        result.passed = False
        result.error = f"evidence_enforcement: {failure}"
        result.stage = "evidence_enforcement"
        result.log.append(f"ASSEMBLED EVIDENCE REJECTED: {failure}")
        (artifacts_dir / "EVIDENCE_REJECTED.txt").write_text(
            f"evidence rejected: {failure}\n"
        )
    return result


def _write_danger_marker(
    card_id: str, project_name: str, detail: str, artifacts_root: str
) -> None:
    """
    Durable HITL fail-fast marker. On a
    protected-resource DANGER, write a timestamped `.danger` file so that even
    if the Telegram gateway is unreachable and no live agent notices, a human
    (or a later sweep) sees a durable on-disk alert that a protected workload
    changed and the factory must NOT auto-clean or auto-retry it.

    Path: <artifacts root>/pending-human/<project>.danger
    """
    pending = Path(artifacts_root).expanduser() / "pending-human"
    pending.mkdir(parents=True, exist_ok=True)
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    danger = pending / f"{project_name}.danger"
    danger.write_text(
        f"[{now}] SAFETY INCIDENT\n"
        f"card: {card_id}\n"
        f"project: {project_name}\n"
        f"detail: {detail}\n"
        f"ACTION REQUIRED: protected Docker resource changed. Do NOT "
        f"auto-clean, do NOT auto-retry. Investigate before any further "
        f"factory work on this host.\n"
    )


def run_artifact_retention(
    artifacts_root: str = "~/.hermes/kanban/factory-artifacts",
    keep: int = 10,
) -> dict:
    """
    Retain only the most recent `keep` artifact dirs (newest-first), delete the
    rest. GC-boundary safety: this function ONLY ever deletes directories
    directly under the artifacts root -- never a path that resolves outside it.

    Returns {'deleted': [names], 'kept': [names]} for the caller/report.
    """
    root = Path(artifacts_root).expanduser().resolve()
    if not root.is_dir():
        return {"deleted": [], "kept": [], "reason": "no artifact root yet"}

    # Safety: never follow symlinks out of the root, and refuse a root that
    # is itself a top-level home dir (belt-and-suspenders against a bad config).
    if root == Path.home().resolve() or root == Path("/").resolve():
        raise PolicyViolation(
            f"refusing to run artifact retention with unsafe root: {root}"
        )

    dirs = sorted(
        (d for d in root.iterdir() if d.is_dir() and not d.is_symlink()),
        key=lambda d: d.stat().st_mtime,
        reverse=True,  # newest first
    )

    keep_count = max(0, int(keep))
    # NEVER GC the pending-human marker dir — it is the durable HITL fail-fast
    # alert. Deleting it would hide a protected-resource DANGER from a human.
    # It is excluded from both the delete set and keep-count pressure.
    delete_dirs = [d for d in dirs[keep_count:] if d.name != "pending-human"]

    deleted = []
    for d in delete_dirs:
        # Double-check each target is really inside root before nuking.
        if d.resolve().is_relative_to(root.resolve()):
            shutil.rmtree(d, ignore_errors=True)
            if d.exists():
                raise PolicyViolation(f"retention could not delete path: {d}")
            deleted.append(d.name)
        else:
            raise PolicyViolation(f"refusing retention delete of out-of-root path: {d}")

    return {
        "deleted": deleted,
        "kept": sorted(
            d.name for d in dirs if d.name not in {x.name for x in delete_dirs}
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a factory Compose card safely.")
    parser.add_argument("--card", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument(
        "--base",
        default=None,
        help="Diff base ref (default: main; resolved once before gates).",
    )
    parser.add_argument(
        "--compose",
        action="append",
        required=True,
        dest="compose_files",
        help=(
            "Compose file path. Repo-relative by default (e.g. docker-compose.yml "
            "for the repo root); an absolute or cwd-relative path is also accepted."
        ),
    )
    parser.add_argument("--test-service", default=None)
    parser.add_argument(
        "--deployment",
        action="store_true",
        help="Validate a real deployment using allocated loopback ports and a host check.",
    )
    parser.add_argument(
        "--check", help="Repo-relative executable host check (trusted repository code)."
    )
    parser.add_argument("--wait-timeout", type=int, default=300)
    parser.add_argument("--entry-point", default="docker compose test service")
    parser.add_argument(
        "--env-file",
        default=".env",
        help="File hashed for evidence only, not injected into Compose "
        "(repo-relative by default; absolute/cwd-relative accepted).",
    )
    parser.add_argument(
        "--env-example",
        default=".env.example",
        help="Required env example path "
        "(repo-relative by default; absolute/cwd-relative accepted).",
    )
    parser.add_argument("--fixture", action="append", default=[])
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument(
        "--artifacts-root", default="~/.hermes/kanban/factory-artifacts"
    )
    parser.add_argument(
        "--retention",
        type=int,
        default=None,
        metavar="N",
        help="Keep the newest N artifact dirs, delete older ones (default: off).",
    )
    parser.add_argument(
        "--no-gates",
        action="store_true",
        help="Skip the pre-Docker gates (audit/coverage/datamodel). The run is "
        "marked second-class in its result and evidence manifest.",
    )
    parser.add_argument(
        "--mode",
        choices=["acceptance", "diagnostic"],
        default=None,
        help="Evidence mode. Default: acceptance when gates run, diagnostic "
        "when --no-gates is given. Diagnostic evidence can never certify.",
    )
    parser.add_argument(
        "--holdout",
        help="Absolute operator-owned holdout directory outside the repo (acceptance only).",
    )
    args = parser.parse_args(argv)
    if args.holdout is not None:
        if args.deployment:
            parser.error("--holdout forbids --deployment")
        if args.no_gates:
            parser.error("--holdout forbids --no-gates")
        if args.mode == "diagnostic":
            parser.error("--holdout forbids diagnostic mode")
    if args.deployment and (not args.check or args.test_service is not None):
        parser.error("--deployment requires --check and forbids --test-service")
    if args.deployment and (args.no_gates or args.mode is not None):
        parser.error("--deployment requires gates and selects its own evidence class")
    if not args.deployment and (args.check or args.wait_timeout != 300):
        parser.error("--check and --wait-timeout require --deployment")
    if args.wait_timeout <= 0:
        parser.error("--wait-timeout must be positive")

    # A run without gates cannot be acceptance evidence. Refuse the
    # contradiction as a usage error before any gate or Docker work.
    if args.no_gates and args.mode == "acceptance":
        print(
            "factory-run: error: --no-gates cannot be combined with --mode "
            "acceptance; a run without gates can only produce diagnostic evidence",
            file=sys.stderr,
        )
        return 2

    try:
        result = run_factory_card(
            card_id=args.card,
            repo_path=args.repo,
            compose_files=args.compose_files,
            test_service=args.test_service,
            timeout=args.timeout,
            entry_point=args.entry_point,
            env_file=args.env_file,
            env_example=args.env_example,
            fixture_paths=args.fixture,
            run_gates=not args.no_gates,
            mode=args.mode,
            artifacts_root=args.artifacts_root,
            base_ref=args.base,
            deployment=args.deployment,
            check=args.check,
            wait_timeout=args.wait_timeout,
            holdout=args.holdout,
        )
    except PreDockerPolicyViolation as exc:
        result = RunResult(
            card_id=args.card,
            project_name=exc.project_name,
            passed=False,
            stage="policy_violation",
            error=str(exc),
            mode=(
                "deployment"
                if args.deployment
                else args.mode or ("diagnostic" if args.no_gates else "acceptance")
            ),
            gates_run=not args.no_gates,
        )
        artifacts_dir = Path(args.artifacts_root).expanduser() / result.project_name
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        result.artifacts_dir = str(artifacts_dir)
        result.stop_clock()
        (artifacts_dir / "result.json").write_text(
            json.dumps(result.to_dict(), indent=2) + "\n"
        )
    print(json.dumps(result.to_dict(), indent=2))

    if args.retention is not None:
        gc = run_artifact_retention(
            artifacts_root=args.artifacts_root, keep=args.retention
        )
        print(f"artifact-retention(keep={args.retention}): ", end="")
        if gc.get("deleted"):
            print(f"deleted {len(gc['deleted'])} old artifact dir(s): {gc['deleted']}")
        else:
            print("nothing to delete")

    return 0 if result.passed and not result.collateral_damage else 1


if __name__ == "__main__":
    sys.exit(main())
