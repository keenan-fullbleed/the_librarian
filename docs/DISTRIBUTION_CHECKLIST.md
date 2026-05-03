# Distribution Checklist

Before publishing a public repository:

- Confirm no `.env`, API keys, database files, runtime artifacts, generated PDFs, or private source documents are present.
- Run a customer-name and secret scan and justify or remove any hit.
- Run `python manage.py test` from `control_plane/`.
- Run `python ..\scripts\obs_contracts.py validate-json --schema obs.event.v1 --input <sample_event.json>` with a known-good sample.
- Add public issue templates and a security policy.
- Add synthetic redistributable PDF fixtures for CI.
- Confirm Fullbleed is documented as an external dependency/reference, not bundled source.
- Tag the first public release after a clean clone smoke test.
