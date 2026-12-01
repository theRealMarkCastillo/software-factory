# LangGraph hybrid: design and acceptance records

These documents record how the LangGraph orchestration lane was designed,
accepted and repaired.

## Current status: shipped, not runnable on stock Hermes

The `factory_orchestration` package is part of the engine and installs with the
`orchestration` extra. It is opt-in and nothing in the default path
(`factory-run`, `factory-audit`, `factory-coverage`, `factory-verify`) uses it.

Running it needs one thing the engine cannot supply: the Hermes Kanban
dispatcher must launch a fixed runner executable as the card's owning worker,
with the genuine dispatcher grant (option H1 in `owner-handoff.md`). Stock
Hermes has no such extension point. The records below were produced on an
installation that carried H1 as a local Hermes patch.

The reference installation has run unmodified Hermes since 2026-11-15 and will
not carry a local patch, so the lane is idle there: no card is enrolled and all
work uses the managed build and QA lanes. Without H1 the dispatcher starts an
ordinary managed worker for an enrolled card. That worker holds no grant, so
the runner refuses and no graph run begins. The engine does not fall back or
synthesize a grant.

The extension point is requested upstream in
[NousResearch/hermes-agent#156391](https://github.com/NousResearch/hermes-agent/issues/156391).
Until Hermes provides it, treat this lane as unavailable and the documents
below as historical records, not as a description of a working deployment.

Raw run records (worker and reviewer transcripts, request and receipt JSON,
shell snapshots, captured test output) are not published. They carry
host-specific paths, so references below to `evidence/...` name files that
stay on the operator's machine. The acceptance scripts still write them to
`docs/langgraph-hybrid/evidence/`, which is git-ignored.

- `ownership-and-design.md`: ownership boundaries and design.
- `operator-runbook.md`: how to run, inspect and recover the lane.
- `reviewer-sandbox.md`: the sandboxed reviewer.
- `g0-capabilities.md`, `acceptance-2026-11-08.md`, `rollout-2026-11-09.md`,
  `repair-2026-11-10.md`, `owner-handoff.md`: dated acceptance and rollout records.
