from __future__ import annotations

import tempfile
from pathlib import Path

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from apps.jobs.engine_feedback import EngineFeatureRequestStore


class EngineFeatureRequestStoreTests(SimpleTestCase):
    def test_record_requests_dedupes_and_filters_non_engine_candidates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="engine_feedback_store_") as td:
            state_path = Path(td) / "engine_feature_requests.json"
            store = EngineFeatureRequestStore(state_path=state_path)

            recorded = store.record_requests(
                run_id="librarian_run_1",
                job_id="job-1",
                job_source_path="file:///tmp/doc.pdf",
                cycle_number=1,
                render_attempt_number=1,
                phase="post_iteration",
                candidates=[
                    {
                        "category": "bootstrap_css_gap",
                        "severity": "high",
                        "title": "Bootstrap utility coverage gap",
                        "summary": "Bootstrap spacing utility behaved differently than expected in the engine.",
                        "expected_behavior": "Bootstrap 5 spacing utilities should render consistently.",
                        "actual_behavior": "Spacing utilities were ignored on a parity-critical title block.",
                        "why_it_blocked_parity": "Typography and spacing stayed visibly off.",
                        "suggested_engine_feature": "Broaden Bootstrap utility coverage or document unsupported cases.",
                    },
                    {
                        "title": "Invalid authored Python",
                        "summary": "SyntaxError in codex output",
                        "actual_behavior": "SyntaxError: unterminated string literal",
                    },
                ],
                evidence_paths=["C:/tmp/job-1/attempt.manifest.json"],
                attempt_manifest_path="C:/tmp/job-1/attempt.manifest.json",
            )

            self.assertEqual(len(recorded), 1)
            self.assertEqual(recorded[0]["category"], "bootstrap_css_gap")

            recorded_again = store.record_requests(
                run_id="librarian_run_2",
                job_id="job-2",
                job_source_path="file:///tmp/doc2.pdf",
                cycle_number=2,
                render_attempt_number=1,
                phase="post_iteration",
                candidates=[
                    {
                        "category": "bootstrap_css_gap",
                        "severity": "medium",
                        "title": "Bootstrap utility coverage gap",
                        "summary": "Bootstrap spacing utility behaved differently than expected in the engine.",
                        "expected_behavior": "Bootstrap 5 spacing utilities should render consistently.",
                        "actual_behavior": "Spacing utilities were ignored on a parity-critical title block.",
                        "why_it_blocked_parity": "Typography and spacing stayed visibly off.",
                        "suggested_engine_feature": "Broaden Bootstrap utility coverage or document unsupported cases.",
                    }
                ],
                evidence_paths=["C:/tmp/job-2/attempt.manifest.json"],
                attempt_manifest_path="C:/tmp/job-2/attempt.manifest.json",
            )

            self.assertEqual(len(recorded_again), 1)
            summary = store.status_summary()
            self.assertEqual(summary["request_count"], 1)
            self.assertEqual(summary["observation_count"], 2)
            markdown = store.markdown_path.read_text(encoding="utf-8")
            self.assertIn("Bootstrap utility coverage gap", markdown)


class EngineFeedbackViewTests(TestCase):
    def _seed_store(self) -> EngineFeatureRequestStore:
        store = EngineFeatureRequestStore()
        store.record_requests(
            run_id="librarian_run_1",
            job_id="job-queue",
            job_source_path="file:///tmp/doc.pdf",
            cycle_number=1,
            render_attempt_number=1,
            phase="post_iteration",
            candidates=[
                {
                    "category": "asset_image_gap",
                    "severity": "high",
                    "title": "Image placement should be easier",
                    "summary": "The engine supported images, but the placement path was hard to discover.",
                    "expected_behavior": "Image and logo placement should be obvious from examples and references.",
                    "actual_behavior": "Multiple parity touches were needed to find a supported path.",
                    "why_it_blocked_parity": "Logo and seal fidelity lagged behind text/layout parity.",
                    "suggested_engine_feature": "Add clearer image-placement examples and guide rails.",
                }
            ],
            evidence_paths=["C:/tmp/job-queue/attempt.manifest.json"],
            attempt_manifest_path="C:/tmp/job-queue/attempt.manifest.json",
        )
        return store

    def test_queue_view_shows_engine_feedback_summary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="engine_feedback_view_") as td:
            base_dir = Path(td) / "control_plane"
            base_dir.mkdir(parents=True, exist_ok=True)
            with self.settings(BASE_DIR=str(base_dir)):
                self._seed_store()
                response = self.client.get("/")

            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Engine Feedback")
            self.assertContains(response, "Image placement should be easier")
            self.assertContains(response, "Export Markdown")

    def test_engine_feedback_export_view_serves_json(self) -> None:
        with tempfile.TemporaryDirectory(prefix="engine_feedback_export_") as td:
            base_dir = Path(td) / "control_plane"
            base_dir.mkdir(parents=True, exist_ok=True)
            with self.settings(BASE_DIR=str(base_dir)):
                self._seed_store()
                response = self.client.get("/jobs/engine-feedback/export/json")

            self.assertEqual(response.status_code, 200)
            content = b"".join(response.streaming_content).decode("utf-8")
            self.assertIn("Image placement should be easier", content)


class ResetPipelineStateEngineFeedbackTests(TestCase):
    def test_reset_pipeline_state_preserves_engine_feedback_by_default_and_resets_on_flag(self) -> None:
        with tempfile.TemporaryDirectory(prefix="engine_feedback_reset_") as td:
            base_dir = Path(td) / "control_plane"
            base_dir.mkdir(parents=True, exist_ok=True)
            with self.settings(BASE_DIR=str(base_dir)):
                store = EngineFeatureRequestStore()
                store.record_requests(
                    run_id="librarian_run_1",
                    job_id="job-reset",
                    job_source_path="file:///tmp/doc.pdf",
                    cycle_number=1,
                    render_attempt_number=1,
                    phase="post_iteration",
                    candidates=[
                        {
                            "category": "observability_gap",
                            "severity": "medium",
                            "title": "Need richer engine traces",
                            "summary": "More direct verify/runtime traces would help parity iteration move faster.",
                            "expected_behavior": "Engine observability should be easy to hand back into iteration.",
                            "actual_behavior": "Important parity context had to be reconstructed manually.",
                            "why_it_blocked_parity": "Iteration confidence stayed lower than necessary.",
                            "suggested_engine_feature": "Expose a tighter render/verify trace bundle.",
                        }
                    ],
                    evidence_paths=["C:/tmp/job-reset/attempt.manifest.json"],
                    attempt_manifest_path="C:/tmp/job-reset/attempt.manifest.json",
                )
                state_path = store.state_path
                self.assertTrue(state_path.exists())

                call_command("reset_pipeline_state", yes=True)
                self.assertTrue(state_path.exists())

                call_command("reset_pipeline_state", yes=True, reset_engine_feedback=True)
                self.assertFalse(state_path.exists())
                self.assertTrue((base_dir / "runtime" / "engine_feedback").exists())
