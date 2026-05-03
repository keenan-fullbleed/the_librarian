# Architecture

The Librarian is organized as a Django control plane around durable document remediation jobs.

## Control Plane

`control_plane/apps/jobs` owns the system of record:

- `Job`: source document, queue, status, policy, metadata.
- `Attempt`: one remediation attempt and current scores.
- `Task`: retryable stage work.
- `Artifact`: immutable file records with sha256 and schema IDs.
- `Issue`: normalized accessibility, parity, render, and review findings.
- `AuditEvent`: append-only operational events.

## Pipeline

The current command path is:

1. Ingest local PDF or uploaded source.
2. Analyze source metadata and generate previews.
3. Build structured `document.data.json` and `document.layout.json`.
4. Author with scaffold-first Python report entrypoints.
5. Render and verify with Fullbleed.
6. Evaluate quality, accessibility, and parity gates.
7. Iterate or route to review.

## Librarian Loop

`run_librarian` walks queued corpus jobs and treats the scaffold library as a persistent remediation surface. It inspects a job, renders current scaffold output, evaluates evidence, performs at most the configured remediation touch, records memory/engine feedback, and moves to the next job.

Shared component promotion is expected to be explicit and provenance-backed. Runtime writes belong under `control_plane/runtime/`.

## Contracts

`contracts/schemas` contains the machine-readable event, artifact, review, orchestration, and quality-gate contracts. The app validates core observability events through `apps.obs.ContractValidator`.
