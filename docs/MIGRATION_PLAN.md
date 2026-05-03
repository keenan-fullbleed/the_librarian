# Migration Plan

## Goal

Turn the original MVP implementation into a standalone open-source project named The Librarian without carrying customer-specific material, corpus data, local runtime state, or legacy branding.

## Kept

- Django control plane and dashboard.
- Job, attempt, task, artifact, issue, and audit models.
- Phase 0 job execution commands.
- Librarian corpus loop and scaffold-library promotion code.
- Fullbleed runner adapter and accessibility/parity gate logic.
- Codex and Claude orchestration adapters.
- Observability contracts and validation script.
- Engine feedback ledger and export flow.

## Removed

- Customer source PDFs and extracted source text.
- Customer public corpus files and manifests.
- Customer-specific corpus builder script.
- Investor deck and pitch assets.
- Local `.env`, SQLite database, runtime artifacts, logs, smoke outputs, and `None*` memory scratch files.
- Generated caches and compiled Python files.

## Rebranded

- Django project module renamed to `librarian_cp`.
- Schema namespace moved to `org.the_librarian.*`.
- Environment prefix moved to `THE_LIBRARIAN_*`.
- UI labels moved to The Librarian.
- Default sample corpus path: `data/raw-docs/sample-corpus`.

## Follow-Up Work

- Decide whether the public repository should keep AGPL only or add a contributor license policy.
- Add a minimal synthetic PDF fixture set that can be redistributed.
- Add CI for `python manage.py test` with mocked Fullbleed/Codex/Claude calls.
- Split the long service module into pipeline, scaffold, parity, and orchestration modules.
- Add Docker Compose for Postgres/Redis when moving beyond SQLite dev mode.
- Add a public security policy and responsible disclosure contact.
