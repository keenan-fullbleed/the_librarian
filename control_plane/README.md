# The Librarian Control Plane

Django control plane for The Librarian. Run it from this directory.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
python manage.py migrate
python manage.py runserver
```

Useful commands:

```powershell
python manage.py run_phase0_job --source-pdf C:\path\to\document.pdf --skip-fullbleed
python manage.py run_worker --queue default --once
python manage.py run_librarian --queue bulk --limit 100 --skip-librarian-model
python manage.py run_corpus_batch --manifest ..\examples\sample_manifest.json --corpus-root ..\examples --enqueue-only --queue bulk
```

Runtime output is intentionally ignored under `control_plane/runtime/`.
The SQLite database is local development state and is not part of the source distribution.
