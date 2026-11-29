# ADR-0001: Record architecture decisions

- **Status:** Accepted
- **Date:** 2026-11-29

## Context
The spec requires ADRs for material choices, each with verification evidence and revisit triggers, so that decisions resting on unverified facts are visible.

## Options
1. Lightweight Markdown ADRs in `adr/`.
2. Decisions recorded only in the spec or commit messages.

## Decision
Option 1. One file per decision, indexed in `adr/README.md`. An ADR stays **Proposed** until the evidence it cites has actually been observed. "Accepted" requires a verification evidence entry that someone can re-run.

## Consequences
A small writing cost per decision. Superseded ADRs remain in place with a pointer to the replacement.

## Verification evidence
N/A (process decision).

## Revisit triggers
The ADR volume becomes unmanageable, or a team tool replaces this.
