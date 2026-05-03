from __future__ import annotations

import json
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from apps.jobs.librarian_memory import LibrarianMemoryStore, build_default_knowledge_pack


class LibrarianMemoryStoreTests(SimpleTestCase):
    def test_default_knowledge_pack_matches_python_first_parity_workflow(self) -> None:
        pack = build_default_knowledge_pack()
        notes = pack.get("provider_policy", {}).get("notes") or []
        capabilities = pack.get("capabilities") or []
        guardrails = pack.get("guardrails") or []
        playbooks = pack.get("playbooks") or []

        self.assertTrue(any("report.py" in str(item) for item in notes))
        self.assertTrue(any("fullbleed.ui.accessibility" in str(item) for item in notes))
        self.assertTrue(any("python/fullbleed/ui/accessibility.py" in str(item) for item in notes + capabilities + guardrails))
        self.assertTrue(any("Verify-stage PDF/page-image artifacts" in str(item) for item in capabilities))
        self.assertTrue(any("Bootstrap 5.0.0 CSS" in str(item) for item in capabilities))
        self.assertFalse(any("Template overlay composition" in str(item) for item in capabilities))
        self.assertTrue(any("Require verify-stage artifacts" in str(item) for item in guardrails))
        self.assertTrue(any("silently omitting" in str(item) for item in guardrails))
        triggers = {str(item.get("trigger") or "") for item in playbooks if isinstance(item, dict)}
        self.assertIn("verify_not_ok", triggers)
        self.assertIn("authoring_fallback_or_missing", triggers)

    def test_memory_persists_and_reloads(self) -> None:
        with tempfile.TemporaryDirectory(prefix="librarian_memory_test_") as tmp:
            memory_path = Path(tmp) / "corpus_memory.json"
            store = LibrarianMemoryStore(memory_path=memory_path, use_embeddings=False)
            store.record_event(
                run_id="run_1",
                job_id="job_1",
                phase="post_iteration",
                action="iterated_not_ready",
                summary={
                    "quality_gate_status": "needs_review",
                    "score_parity": 0.61,
                    "verify_ok": False,
                    "cav_generated": True,
                },
                gate_failures=["quality_gate_not_passed"],
                model_verdict="iterate",
                note="first pass",
            )

            reloaded = LibrarianMemoryStore(memory_path=memory_path, use_embeddings=False)
            summary = reloaded.status_summary()
            self.assertEqual(summary["jobs_seen"], 1)
            self.assertGreaterEqual(summary["events_count"], 1)
            self.assertTrue(Path(summary["events_path"]).exists())
            self.assertTrue(Path(summary["index_path"]).exists())

            state_payload = json.loads(memory_path.read_text(encoding="utf-8"))
            self.assertNotIn("events", state_payload)
            self.assertNotIn("reference_docs", state_payload)

    def test_prompt_memory_returns_lessons(self) -> None:
        with tempfile.TemporaryDirectory(prefix="librarian_memory_prompt_") as tmp:
            memory_path = Path(tmp) / "corpus_memory.json"
            store = LibrarianMemoryStore(memory_path=memory_path, use_embeddings=False)
            store.record_event(
                run_id="run_2",
                job_id="job_2",
                phase="post_iteration",
                action="iterated_not_ready",
                summary={
                    "quality_gate_status": "failed",
                    "score_parity": 0.52,
                    "verify_ok": False,
                    "cav_generated": False,
                },
                gate_failures=["quality_gate_not_passed", "cav_missing"],
                model_verdict="iterate",
                note="missing cav",
            )
            payload = store.build_prompt_memory(
                summary={
                    "job_status": "needs_review",
                    "quality_gate_status": "failed",
                    "verify_ok": False,
                    "cav_generated": False,
                    "score_parity": 0.5,
                },
                phase="pre_iteration",
                top_k=5,
            )
            self.assertEqual(payload["schema"], "org.the_librarian.librarian_memory_prompt.v1")
            self.assertTrue(payload["lessons"])
            self.assertEqual(payload["event_ledger_path"], str(memory_path.with_name("corpus_memory.events.ndjson")))
            self.assertEqual(payload["retrieval_index_path"], str(memory_path.with_name("corpus_memory.index.json")))

    def test_lexical_provider_reports_requested_and_active(self) -> None:
        with tempfile.TemporaryDirectory(prefix="librarian_memory_lexical_") as tmp:
            memory_path = Path(tmp) / "corpus_memory.json"
            store = LibrarianMemoryStore(
                memory_path=memory_path,
                use_embeddings=True,
                embedding_provider="lexical",
            )
            store.record_event(
                run_id="run_3",
                job_id="job_3",
                phase="post_iteration",
                action="iterated_not_ready",
                summary={
                    "quality_gate_status": "failed",
                    "score_parity": 0.41,
                    "verify_ok": False,
                    "cav_generated": False,
                },
                gate_failures=["quality_gate_not_passed"],
                model_verdict="iterate",
                note="lexical mode",
            )
            summary = store.status_summary()
            self.assertEqual(summary["embedding_provider_requested"], "lexical")
            self.assertEqual(summary["embedding_provider_active"], "lexical")

    def test_bootstrap_reference_documents_and_retrieval(self) -> None:
        with tempfile.TemporaryDirectory(prefix="librarian_memory_bootstrap_") as tmp:
            memory_path = Path(tmp) / "corpus_memory.json"
            store = LibrarianMemoryStore(
                memory_path=memory_path,
                use_embeddings=False,
                embedding_provider="lexical",
            )
            stats = store.bootstrap_reference_documents(
                documents=[
                    {
                        "path": "/tmp/fullbleed/docs/ui-accessibility.md",
                        "title": "docs/ui-accessibility.md",
                        "category": "ui_docs",
                        "tags": ["fullbleed", "ui", "accessibility"],
                        "text": "FieldGrid and SemanticTable are preferred semantic primitives.",
                    },
                    {
                        "path": "/tmp/fullbleed/scaffold/README.md",
                        "title": "scaffold README",
                        "category": "scaffold",
                        "tags": ["scaffold", "accessible"],
                        "text": "Use fullbleed new accessible and AccessibilityEngine render bundle flow.",
                    },
                ],
                source_id="fullbleed_ui_kits",
            )
            self.assertEqual(stats["processed"], 2)
            payload = store.build_prompt_memory(
                summary={
                    "job_status": "needs_review",
                    "quality_gate_status": "failed",
                    "verify_ok": False,
                    "cav_generated": False,
                    "score_parity": 0.4,
                },
                phase="pre_iteration",
                top_k=4,
            )
            refs = payload.get("reference_snippets") or []
            self.assertTrue(refs)

    def test_prompt_memory_pins_priority_fullbleed_references(self) -> None:
        with tempfile.TemporaryDirectory(prefix="librarian_memory_priority_") as tmp:
            memory_path = Path(tmp) / "corpus_memory.json"
            store = LibrarianMemoryStore(
                memory_path=memory_path,
                use_embeddings=False,
                embedding_provider="lexical",
            )
            store.bootstrap_reference_documents(
                documents=[
                    {
                        "path": "C:/repo/references/fullbleed-official/python/fullbleed/ui/accessibility.py",
                        "title": "python/fullbleed/ui/accessibility.py",
                        "category": "ui_accessibility",
                        "tags": ["fullbleed", "ui", "accessibility", "primitives"],
                        "text": "Accessibility UI semantic primitives.",
                    },
                    {
                        "path": "C:/repo/references/fullbleed-official/python/fullbleed_cli/scaffold_templates/new/accessible/report.py",
                        "title": "python/fullbleed_cli/scaffold_templates/new/accessible/report.py",
                        "category": "scaffold",
                        "tags": ["scaffold", "accessible", "report"],
                        "text": "Accessible scaffold report authoring entrypoint.",
                    },
                    {
                        "path": "C:/repo/references/fullbleed-official/python/fullbleed_cli/scaffold.py",
                        "title": "python/fullbleed_cli/scaffold.py",
                        "category": "engine_assets",
                        "tags": ["scaffold", "bootstrap5", "assets"],
                        "text": "Bootstrap asset defaults and vendoring behavior.",
                    },
                ],
                source_id="fullbleed_ui_kits",
            )
            payload = store.build_prompt_memory(
                summary={"job_status": "queued", "verify_ok": False},
                phase="pre_iteration",
                top_k=1,
            )
            refs = payload.get("reference_snippets") or []
            paths = {str(item.get("path") or "") for item in refs if isinstance(item, dict)}
            self.assertIn(
                "C:/repo/references/fullbleed-official/python/fullbleed/ui/accessibility.py",
                paths,
            )
            self.assertTrue(
                any(int(item.get("priority") or 0) > 0 for item in refs if isinstance(item, dict))
            )

    def test_legacy_combined_memory_migrates_to_sidecars(self) -> None:
        with tempfile.TemporaryDirectory(prefix="librarian_memory_migrate_") as tmp:
            memory_path = Path(tmp) / "corpus_memory.json"
            memory_path.write_text(
                json.dumps(
                    {
                        "schema": "org.the_librarian.librarian_memory.v1",
                        "created_at_utc": "2026-03-06T00:00:00Z",
                        "updated_at_utc": "2026-03-06T00:00:00Z",
                        "knowledge_pack": {"schema": "legacy"},
                        "aggregate": {"jobs_seen": 1, "runs_seen": 2},
                        "handoff": {"summary": "legacy"},
                        "embedding": {"enabled": False},
                        "events": [
                            {
                                "id": "event-1",
                                "ts_utc": "2026-03-06T00:00:01Z",
                                "job_id": "job_legacy",
                                "text": "legacy event",
                            }
                        ],
                        "reference_docs": [
                            {
                                "id": "ref-1",
                                "source": "legacy",
                                "path": "/tmp/legacy.md",
                                "text": "legacy ref",
                            }
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            store = LibrarianMemoryStore(memory_path=memory_path, use_embeddings=False)
            summary = store.status_summary()
            self.assertEqual(summary["events_count"], 1)
            self.assertEqual(summary["reference_docs_count"], 1)

            state_payload = json.loads(memory_path.read_text(encoding="utf-8"))
            self.assertNotIn("events", state_payload)
            self.assertNotIn("reference_docs", state_payload)
            self.assertTrue(Path(summary["events_path"]).exists())
            self.assertTrue(Path(summary["index_path"]).exists())
