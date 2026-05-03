# The Librarian

The Librarian is an open-source control plane for batch PDF accessibility remediation. It queues documents, runs a scaffold-first authoring pipeline, captures machine-readable evidence, and lets a persistent librarian loop improve reusable accessibility components over time.

This folder is a standalone distribution extracted from the original MVP vault. It intentionally excludes customer-specific material, corpus data, investor deck assets, runtime outputs, local databases, secrets, and smoke-test artifacts.

## What Is Included

- `control_plane/`: Django app, API, dashboard, worker commands, librarian loop, artifact storage, and Fullbleed/Codex/Claude adapters.
- `contracts/`: JSON schemas for observability, review packages, quality gates, orchestrator plans, and artifact manifests.
- `scripts/obs_contracts.py`: contract validation and event summarization helper.
- `docs/`: migration plan, architecture notes, and release checklist.
- `examples/`: generic sample manifest and job policy templates.
- `references/README.md`: optional Fullbleed reference checkout instructions.

## Quick Start

```powershell
cd the_librarian\control_plane
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
python manage.py migrate
python manage.py runserver
```

Open `http://127.0.0.1:8000/`.

Run a local document through the queue pipeline:

```powershell
python manage.py run_phase0_job --source-pdf C:\path\to\document.pdf --skip-fullbleed
```

Enqueue a manifest without executing:

```powershell
python manage.py run_corpus_batch --manifest ..\examples\sample_manifest.json --corpus-root ..\examples --enqueue-only --queue bulk
```

## External Dependencies

The core web app needs Python 3.11+ and the packages in `control_plane/requirements.txt`.

Full remediation runs also expect:

- Fullbleed CLI/Python runtime available on PATH or configured in command flags.
- Optional Codex CLI for librarian inspection.
- Optional Claude CLI or Anthropic API credentials for orchestration.

Fullbleed source is not bundled here. To use local Fullbleed reference docs/scaffolds, clone or keep a checkout at `references/fullbleed-official/`, or set:

```powershell
$env:THE_LIBRARIAN_FULLBLEED_REFERENCE_DIR="C:\path\to\fullbleed-official"
```

## License

The Librarian is distributed under `AGPL-3.0-only`. Fullbleed remains a separate dependency with its own license terms.
