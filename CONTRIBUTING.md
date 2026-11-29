# Contributing to NetOps360

Read `CLAUDE.md` (durable rules) and `docs/project_spec.md` (authoritative spec)
first. Security issues go through `SECURITY.md`, not public issues.

## Setup

The toolchain is managed by uv (ADR-0004). Python is pinned by `.python-version`
(3.12), and dependencies are locked in `uv.lock`.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh   # or see docs/environment.md
make doctor        # read-only host checks
make setup         # uv sync --locked -> .venv
make help          # targets available so far (unimplemented ones exit 2)
```

Never edit `uv.lock` by hand. To change dependencies, edit `pyproject.toml`, run
`uv lock`, and commit both files together.

## Everyday targets

| Target | What it does |
| --- | --- |
| `make lint` / `make format` | Ruff lint plus format check / apply fixes |
| `make typecheck` | `mypy --strict` on `src/` |
| `make test-unit`, `make test-contract`, `make test` | pytest by marker / all |
| `make intent-validate`, `make generate` | validate intent / render `artifacts/generated/` |
| `make lab-up-minimal`, `make lab-health`, `make validate LAB_ENV=<env>`, `make lab-down LAB_ENV=<env>` | live lab. `validate` is **disruptive but restoring**. `validate` and `lab-down` refuse unless `LAB_ENV` is given explicitly (the default `full` lab is never torn down or disrupted by accident) |
| `make evidence-verify` | verify an evidence bundle's hashes |

The CI jobs run the same commands (`.github/workflows/ci.yml`). The helpers in
`scripts/ci/` (`pip-audit.sh`, `sbom.sh`, `workflow-lint.sh`, `telemetry-check.sh`)
also run locally. `telemetry-check.sh` needs Docker. See `.github/README-ci.md`.

## Tests

Markers are declared in `pyproject.toml`, and `--strict-markers` is on:

- `unit`, `contract`, `offline`: no lab, no network, no Docker. PR CI runs
  `pytest -m "unit or contract or offline"`.
- `contract`: runs against **captured real** sonic-vs outputs, tagged with the
  build/version they came from.
- `integration`, `change`, `failure`, `e2e`, `slow`, `requires_lab`, `requires_gnmi`:
  live or heavier tests.

Rules:

- **Never mock live tests.** A live test skips explicitly when the lab is missing
  (`pytest.skip("lab ... not running")`). It never falls back to a mock or a fixture.
- Mocks live only in clearly named unit-test fixtures.
- Disruptive tests (fault injection, link shutdowns) must be gated (for example,
  `NETOPS360_ALLOW_FAULTS=1`) and never run in CI.
- New behaviour needs a negative test (invalid intent, fail-closed path), not only
  the happy path.

## Generated artifacts and evidence

- `intent/` is the single source of truth. `artifacts/generated/` is derived,
  deterministic, and hash-manifested. Regenerate it with `make generate` and commit
  the result. Never hand-edit it. CI fails if `netops generate --env all --check`
  finds drift (exit 3).
- Every live run writes an evidence bundle tagged with its platform (`sonic-vs`,
  `sonic-vm`, `mock`, or `hardware`). Routine bundles stay local (git-ignored). Only
  curated bundles (`artifacts/evidence/milestones/` and the like) are committed, and
  they must pass `make evidence-verify`.
- Evidence and logs must not contain secrets. Do not claim more than the evidence
  shows. Implemented is not the same as tested (status words: `CLAUDE.md`).
- Never invent commands, image tags, YANG or Redis paths, or outputs. Mark them
  UNVERIFIED or BLOCKED and cite sources in `docs/research_sources.md`.

## Commit hygiene

- Make small, focused commits with an imperative subject (no more than about 72
  characters). The body explains *why*, and references the slice and ADR (for
  example, `Slice H`, `ADR-0015`).
- Intent changes and their regenerated artifacts go in the same commit.
- Before pushing, run `make lint typecheck test-unit` and
  `uv run --locked netops generate --env all --check`.
- Optional local hooks: `uvx pre-commit install` (ruff, ruff-format, check-yaml,
  end-of-file-fixer, gitleaks).
- No secrets, `.env`, keys, lab runtime files (`tmp/`), or routine evidence in
  commits.
- Do not force-push shared branches, and never run `git reset --hard` on shared work.
- Every third-party GitHub Action is pinned by full commit SHA with a `# vX.Y.Z`
  comment. `tests/unit/test_ci_policy.py` enforces this together with least-privilege
  permissions, no `pull_request_target`, timeouts, and lab-runner isolation.

## License

Apache-2.0 (`LICENSE`). By contributing, you agree that your contributions are
licensed under it. *(The owner chose this license as a placeholder and has not yet
confirmed it.)*
