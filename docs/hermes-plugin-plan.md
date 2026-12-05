# Hermes plugin: plan

Status: **not started. Waiting on owner ratification of findings F1–F7** in
[hermes-plugin-design.md](hermes-plugin-design.md).

Each build card follows the factory chain: tests-only RED commit, then implementation,
then an independent `factory-qa` review at a frozen revision, then `factory promote`.
Promotion authority for build cards belongs to the factory chain. The operator steps
are marked **OWNER**.

- [ ] **1. ENGINE-RELEASE-READY:** engine 0.2.0. `uv build` produces a wheel and an sdist.
      The wheel installs in a clean venv. `factory verify` and `factory promote` run with
      `HOME` set to a temporary directory and no `FACTORY_HOST_CONFIG` (F2, F4). No publish.
- [ ] **2. PLUGIN:** `integrations/hermes/plugin/` with `plugin.yaml`, `__init__.py` and
      `pyproject.toml`. It registers `factory_verify`, `factory_promote` and the curated
      skills, declares capabilities, and has a README with a disclosure section. Tests
      cover each tool's certify/refuse paths and include the private-text grep gate (F5,
      F6). `hermes plugins validate` and `doctor` pass against the local wheel.
- [ ] **3. OWNER: publish 0.2.0 to PyPI** (API token or trusted publisher on the owner's
      account). Read back the project page.
- [ ] **4. CLEAN-INSTALL-ACCEPTANCE:** a throwaway `HERMES_HOME` installs from GitHub at
      the promoted SHA and enables the plugin. A one-shot chat calls both tools on the
      committed fixtures. The transcript and versions go in `docs/acceptance/`. The
      README's unverified line is updated (F3).
- [ ] **5. CHRONOGRAPH-RUN:** declare the verdict rule in a committed file before the run,
      run it, and publish the results under `benchmarks/chronograph/results/` whatever
      they show.
- [ ] **6. OWNER: catalog PR.** Add `plugin-catalog/software-factory.yaml` to
      `NousResearch/hermes-agent`, pinned to the full SHA, with disclosures. CI must be
      green before review.

## Decision log

| Date | Decision | By |
| --- | --- | --- |
| 2026-12-05 | Publish, for credibility and community participation; package only the gate | Mark |
