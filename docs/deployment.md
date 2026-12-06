# Deploying a private installation of the public engine

Use this repository as the source of truth for engine code and portable skills.
Keep installation configuration and local skill supplements in an independent
private operations repository. Do not maintain another copy of the engine there.
Keep credentials and Hermes runtime databases outside Git.

Pin a full public Git commit in the operations repository. Prepare a detached
checkout of that commit and run `uv sync --locked`, the test suite, and lint.
Install engine and skills from that same checkout. Preserve local supplements
explicitly, and check installed skill names for duplicates before replacing them.
Use separate development and deployed checkouts so edits do not change a running
installation. Keep the prior deployment for rollback.

## Host policy

Select host configuration explicitly in the launcher, using an absolute path:

```sh
export FACTORY_HOST_CONFIG=/absolute/path/to/private-ops/host-policy.json
/path/to/deployed-engine/.venv/bin/factory-run --help
```

Example configuration:

```json
{
  "protected_projects": ["my-production-app"],
  "reserved_host_ports": [9000]
}
```

These lists add protection to the built-in defaults; they cannot remove defaults,
allow arbitrary project names, permit host ports in Compose, or disable sensitive
mount checks. Unknown keys, malformed values, relative config paths, and missing
files fail closed. No configuration is auto-discovered from a subject repository.
Every non-factory container change still fails postflight, even if not explicitly
listed. Explicitly protected names also take precedence over the factory prefix.
Keep the operator configuration stable for the duration of a job.

A subject repository nested below the operator's home directory is supported: its
Compose files may bind existing ordinary relative paths. A relative mount is still
rejected when it resolves to the repository root, names or contains a credential
or metadata subtree (including `.env*` variants), leaves the repository, or
contains a symlink pointing at the root, out of the repository, or into a
sensitive subtree. Absolute paths under `/Users` or `/home`, and a `repo_path`
that is the host root, a sensitive host root, or a home directory, are rejected
before Compose validation.

Configure artifact storage through `--artifacts-root` and select an existing Docker
endpoint through the launcher's environment. Do not change global Docker context
or restart services during deployment. Subject repositories keep their own Python
environments. The coverage gate uses `FACTORY_COVERAGE_INTERPRETER` when set,
else the subject repository's own `.venv` interpreter when `<repo>/.venv` is a
real directory (not a symlink), else the runner's interpreter; the evidence
records which one ran (`interpreter_source`: `env`, `subject-venv`, `engine`).

The coverage gate stops the subject's test suite after 600 seconds unless
`FACTORY_COVERAGE_TEST_TIMEOUT_S` sets another limit. The value must be a whole
number of seconds from 1 to 7200, written with digits only; an empty value, a
float, a sign, spaces, zero or anything above 7200 fails the gate before any
test runs and never falls back to the default. The evidence records the limit
that applied and where it came from (`test_timeout_s`, `test_timeout_source`:
`env` or `default`), and a timeout names both the limit and the variable.

`factory drift --repo <clone> <a> <b>` says whether the files that differ
between two commits are all documentation (`docs/` and root `*.md`): exit 0
docs-only, 1 code moved, 2 usage error; `--json` for a machine-readable
result. A reviewer uses it after rebasing a verified candidate onto a moved
`main`: when the drift was documentation only, the candidate's evidence
still describes the rebased commit and the long gates need not run again.

The collateral check no longer reports an unprotected container that was
already stopped before a run and is simply gone after it (someone tidied a
stopped stack while the run was in progress). A protected project still
reports any change; a start, a new container or a running container removed
is still reported.

## Deployment source exposure rule

Opt-in deployment validation (`--deployment --check`) inspects **every original
Compose file supplied with `--compose`**, before merging overrides or rewriting
ports. Every published mapping must explicitly bind `127.0.0.1` or `::1`:

```yaml
services:
  web:
    image: nginx
    ports:
      - "127.0.0.1:8080:80"
      - "[::1]:8081:81"
      - target: 82
        published: 8082
        host_ip: "127.0.0.1"
```

Bare `8080:80` or `80`, wildcard binds (`0.0.0.0`, `::`), empty host IPs,
non-loopback addresses, and unresolved host-IP interpolation are refused.
Port ranges remain unsupported even when bound to loopback; only single static
TCP targets are supported. Explicit loopback with an omitted published port is
supported (`127.0.0.1::80`, or long syntax with `host_ip` and `target`).
An override cannot legalize an unsafe publication in another source file.
There is no flag, environment override, allowlist, or waiver for this rule.

Refusal returns `passed: false`, stage `exposure_refused`, and per-mapping
service/specification reasons in the result and evidence manifest, before any
image build or container start. Successful validation still replaces the source
ports with allocated factory-range loopback ports; it does not reuse source host
ports. Acceptance mode is unchanged and refuses all published ports.

## Promotion

1. Develop and validate generic changes in the public repository.
2. Update the full revision pin in the private operations repository.
3. Prepare and test the new release without changing the active deployment.
4. Switch the engine and installed skills together, retaining local supplements.
5. Verify the actual installed entry point and configuration before accepting work.
6. Roll back to the previous validated release if verification fails.

Tests and CLI smoke checks do not establish live Compose or agent orchestration
acceptance. Record those separately. Existing sessions may retain loaded skill
content; use a fresh session after a skill update.
