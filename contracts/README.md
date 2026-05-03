# Observability Contracts

Design-by-contract foundation for The Librarian observability and introspection.

## Schemas
- `schemas/obs.event.v1.json`: Canonical event envelope for NDJSON streams.
- `schemas/obs.stage_result.v1.json`: Stage-level gate and output result contract.
- `schemas/artifact_manifest.v1.json`: Immutable artifact index contract.
- `schemas/obs.run_summary.v1.json`: Roll-up summary contract for run analytics.

## Machine-Readable Catalogs
- `catalog/events.v1.json`: Required event names, stage mapping, and minimum fields.
- `catalog/stages.v1.json`: Stage list, transitions, and required telemetry keys.

## Tooling
- Validate contracts and summarize event streams:
  - `python scripts/obs_contracts.py validate-json --schema obs.event.v1 --input <file.json>`
  - `python scripts/obs_contracts.py validate-ndjson --schema obs.event.v1 --input <events.ndjson>`
  - `python scripts/obs_contracts.py summarize-events --input <events.ndjson> --output <summary.json>`

## Usage Standard
Every production task emits:
1. `task.started`
2. `task.completed` or `task.failed`
3. Artifact references with path + sha256 when outputs are produced.
