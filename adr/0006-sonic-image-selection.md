# ADR-0006: SONiC image / build selection

- **Status:** Accepted (image loaded; `/etc/sonic/sonic_version.yml` shows branch 202511, build 1290417, commit 199608ef8)
- **Date:** 2026-11-29

## Context
We need a community SONiC image runnable as Containerlab `sonic-vs` on this host (ADR-0002). Upstream publishes per-branch VS artifacts from the Azure pipeline. Branches with artifacts today: master, 202611, 202605, 202511, 202505, 202405 (202411 returned HTTP 500). See `docs/research_sources.md` §2.

## Options
| Branch | FRR | Notes |
|---|---|---|
| master | 10.7.1 | Moving target; unsuitable for pinning |
| 202611 | ? | Newest; stability status UNVERIFIED |
| 202605 | ? | Six months old |
| **202511** | 10.4.1 | About a year of fixes; FRR version verified |
| 202505 | 10.3 | Older |

## Decision (proposed)
**202511, Azure build 1290417, artifact `target/docker-sonic-vs.gz` (pipeline artifact name decodes as `sonic-buildimage.vs5`).**
- Stored outside Git at `~/netops360-images/sonic-202511-1290417/` together with its SHA-256.
- Loaded and tagged locally as `docker-sonic-vs:202511` (the tag the intent uses).
- Pinned by the loaded image ID / digest in `docs/compatibility_matrix.md`.
- If Slice F needs gNMI, the matching `sonic-vs.img.gz` from the **same build** is used for the `sonic-vm` kind, so both platforms share one build identity.

## Consequences
- No gNMI in docker-sonic-vs (research §5). Slice F needs sonic-vm or remains BLOCKED for sonic-vs.
- The build artifact URL is a moving "latest successful build" endpoint, so provenance comes from the recorded build ID and file hash, not the URL.

## Verification evidence (to collect)
- Download SHA-256; `docker image inspect` ID; `show version` (SONiC Software Version, build commit) from a running node.

## Revisit triggers
A bug in 202511 blocks a slice gate; upstream retires the 202511 artifacts.
