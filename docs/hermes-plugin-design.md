# Hermes plugin: design

Status: **draft, awaiting owner ratification of the findings below. Nothing built.**
Plan: [hermes-plugin-plan.md](hermes-plugin-plan.md). Checked against `main` @ `f5bfcd7`
and Hermes v0.23.6 on 2026-12-05.

## Intent

List the factory's verification gate in the Hermes plugin catalog, so that
`hermes plugins install software-factory` gives any Hermes user evidence-bound
verification and guarded promotion. The goal is credibility and community
participation: a published, reviewed, independently installable artifact with
honest proof, not a user-acquisition push.

The gate is the part of the factory that other Hermes automation does not
provide. Rosters (hermes-teammates) and workflow graphs (hermes-workflows) route
agent work; this plugin checks the result. It is meant to compose with them, for
example as the check before a review card is approved.

## Goals

1. A native Hermes plugin with two tools:
   - `factory_verify`: read-only, offline re-check of an evidence directory against
     an explicit candidate and base revision.
   - `factory_promote`: verify in-process, then move exactly one local ref by
     compare-and-swap. It never pushes, tags or deploys.
2. The curated public skills (intake, QC gating, worker, one-verifiable-change and
   the others in `integrations/hermes/skills`) bundled through
   `ctx.register_skill()`, so they load namespaced and never collide with a user's
   own skills.
3. The engine published to PyPI as `hermes-software-factory` (the name was free on
   2026-12-05), so `pip install hermes-software-factory` works outside Hermes too.
4. Clean-install acceptance recorded as evidence, closing the "unverified" line in
   the README.
5. One ChronoGraph benchmark run, with its verdict declared before the run and the
   results published whatever they show.
6. A catalog entry PR to `NousResearch/hermes-agent`, opened by the repository
   owner (catalog rule 5).

## Not in scope

- `factory run`, `coverage`, `audit` and `datamodel` as plugin tools. They execute
  repository tests and Docker on the host, which is a different trust story from a
  catalog plugin. They stay CLI-only and documented.
- Board, profile or role setup. `factory roles check` stays a CLI.
- The LangGraph intra-card lane. It is not runnable on stock Hermes.
- Hooks, a desktop pane, background processes, self-update, network calls,
  telemetry.

## What would make it a failure

- It passes `hermes plugins validate` but the tools fail on a machine that is not
  this one (hidden dependence on `~/.hermes` paths, `FACTORY_HOST_CONFIG` or the
  ops repository).
- A private path, host name or installation detail ships in the plugin or the
  skills.
- The PR is declined under catalog rule 9 (core override) or rule 12 (approvals).
- Credibility claims run ahead of evidence, for example a README that says
  "verified" for something only run here.

## Approach

| Option | Verdict |
| --- | --- |
| Plugin in a subdirectory (`integrations/hermes/plugin/`) depending on the engine from PyPI | **Chosen.** The installer copies only the subdirectory (`plugins_cmd_install.py`, `_resolve_subdir_within`), so the plugin cannot import `factory/` from the repository. The dependency is PyYAML only. |
| Plugin at the repository root, importing `factory/` directly | Rejected: a root `__init__.py` makes the checkout a package, which changes pytest module resolution for the whole test suite. *Arx's call.* |
| Portable package (`plugin.json` + skills, no tools) | Rejected: skills alone don't carry the gate. |
| Git URL dependency instead of PyPI | Rejected: an unreviewed moving dependency inside a SHA-pinned catalog entry. |

## Consistency findings (ratify before the first build card)

| # | Finding | Proposed resolution | Acceptance evidence |
| --- | --- | --- | --- |
| F1 | A subdirectory install can't reach the engine package in the same repository. | Publish the engine to PyPI. The plugin declares `hermes-software-factory>=0.2,<0.3` in its `pyproject.toml`. | `hermes plugins validate --install-deps` passes in a fresh `HERMES_HOME` |
| F2 | Engine defaults are installation-specific: artifacts under `~/.hermes`, example protected projects. | The tools take explicit `artifacts_dir`, `repo`, `candidate`, `base` and `target`, and need no `FACTORY_HOST_CONFIG`. A test runs verify and promote with `HOME` set to a temporary directory. | A test in the plugin card, plus the acceptance log |
| F3 | The README says clean-install Hermes acceptance is unverified. | A dedicated acceptance card installs from GitHub at a pinned SHA into a throwaway `HERMES_HOME` and records the transcript. The README line changes only after that. | Committed acceptance record with the SHA and Hermes version |
| F4 | `pyproject` is at 0.1.0, and the catalog needs a truthful `requires_hermes` (rule 14). | Engine 0.2.0. The plugin declares `requires_hermes: ">=0.23.6"`, the only version actually tested. | Manifest and the validate output |
| F5 | The skills must not carry private-installation text. | A grep gate in the plugin test fails on home paths, host names, `software-factory-ops` absolute paths and Telegram ids. | The test |
| F6 | `factory_promote` moves a ref. Catalog rule 12 forbids routing around approvals, and rule 13 needs disclosure of shell commands. | Include it. It runs only `git` with argv (no shell), refuses everything the CLI refuses, never pushes, and is disclosed in the README. *Arx's call; the alternative is verify-only for v1.* | Disclosure section, plus tests for each refusal path |
| F7 | PyPI publishing and the catalog PR need the owner's accounts and explicit authorization. | Both are operator steps in the plan, not agent cards. Commits for the catalog PR use the owner's noreply identity. | The PyPI project page and the PR URL |

## Done means

- `hermes plugins validate --install-deps` and `hermes plugins doctor` are clean at
  the pinned SHA.
- Acceptance record: a fresh `HERMES_HOME` installs from GitHub, enables the plugin,
  `factory_verify` certifies a good fixture and refuses a tampered one, and
  `factory_promote` advances a fixture ref and refuses a moved base.
- `pip install hermes-software-factory==0.2.0` works in a clean venv.
- The ChronoGraph result is published with its pre-declared verdict.
- The catalog PR is open, with a disclosure section.
