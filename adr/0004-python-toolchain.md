# ADR-0004: Python toolchain and dependency authority

- **Status:** Accepted (uv 0.13.10 installed user-locally, tarball sha256-verified; CPython 3.12.16 managed; `uv sync --locked` verified)
- **Date:** 2026-11-29

## Context
The system Python is 3.10.12, with no pip, no ensurepip and no venv bootstrap. Installing `python3-venv`/`python3-pip` needs sudo. The spec requires one dependency authority plus a lockfile.

## Options
1. **uv**, installed user-locally into `~/.local/bin` (no root). It manages a project Python (3.12) and produces `uv.lock`.
2. apt `python3-venv` + pip-tools. Needs sudo and is stuck on 3.10.
3. Poetry. Also needs a bootstrap pip.

## Decision (proposed)
Option 1. `pyproject.toml` is the single dependency declaration, `uv.lock` is committed, and `.python-version` pins 3.12. CI uses the same lock (`uv sync --locked`).

## Consequences
Downloading the uv binary and a managed CPython means fetching software from the internet. It is non-privileged, but still needs user approval under the spec's install rule. The installer method and version will be pinned from upstream docs (see `docs/research_sources.md`).

## Verification evidence (to collect)
`uv --version`, `uv python list`, `uv sync --locked` success, and `uv.lock` committed.

## Revisit triggers
uv is unavailable in CI, or the org standardizes elsewhere.
