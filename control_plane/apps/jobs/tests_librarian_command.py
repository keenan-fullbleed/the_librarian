from __future__ import annotations

import json
import os
import tempfile
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, TestCase

from apps.jobs.librarian_memory import LibrarianMemoryStore
from apps.jobs.management.commands.run_librarian import (
    _bump_job_priority,
    _coerce_bool,
    _gate_ready,
    _librarian_prompt,
    _next_librarian_job,
    _promote_components_from_attempt,
    _summary_from_existing,
)
from apps.jobs.models import Artifact, Attempt, AuditEvent, Issue, Job, JobStatus, StageName, Task, TaskStatus
from apps.jobs.services import _attempt_manifest_path, _read_attempt_manifest


class LibrarianCommandGateTests(SimpleTestCase):
    def test_librarian_prompt_emphasizes_accessibility_components_and_bootstrap_css(self) -> None:
        prompt = _librarian_prompt()
        self.assertIn("Fullbleed accessibility UI components/primitives", prompt)
        self.assertIn("Bootstrap 5.0.0 CSS support", prompt)
        self.assertIn("images", prompt.lower())
        self.assertIn("engine_feature_requests", prompt)

    def test_coerce_bool_handles_common_values(self) -> None:
        self.assertTrue(_coerce_bool(True))
        self.assertTrue(_coerce_bool("true"))
        self.assertTrue(_coerce_bool("enabled"))
        self.assertFalse(_coerce_bool(False))
        self.assertFalse(_coerce_bool("false"))
        self.assertFalse(_coerce_bool(""))

    def test_gate_requires_template_overlay_when_enabled(self) -> None:
        ready, reasons = _gate_ready(
            {
                "verify_ok": True,
                "quality_gate_status": "passed",
                "cav_generated": True,
                "template_overlay_enabled": False,
            },
            require_cav=True,
            require_quality_passed=True,
            require_template_overlay=True,
        )
        self.assertFalse(ready)
        self.assertIn("template_overlay_missing", reasons)

    def test_gate_allows_non_overlay_when_disabled(self) -> None:
        ready, reasons = _gate_ready(
            {
                "verify_ok": True,
                "quality_gate_status": "passed",
                "cav_generated": True,
                "template_overlay_enabled": False,
            },
            require_cav=True,
            require_quality_passed=True,
            require_template_overlay=False,
        )
        self.assertTrue(ready)
        self.assertEqual(reasons, [])

    def test_gate_blocks_layout_collapse_from_visual_review(self) -> None:
        ready, reasons = _gate_ready(
            {
                "verify_ok": True,
                "quality_gate_status": "passed",
                "cav_generated": True,
                "template_overlay_enabled": True,
                "visual_review": {"layout_collapse_detected": True},
            },
            require_cav=True,
            require_quality_passed=True,
            require_template_overlay=True,
        )
        self.assertFalse(ready)
        self.assertIn("visual_layout_collapse_detected", reasons)

    def test_gate_rejects_fallback_authoring_when_required(self) -> None:
        ready, reasons = _gate_ready(
            {
                "verify_ok": True,
                "quality_gate_status": "passed",
                "cav_generated": True,
                "authoring_mode": "primary_scaffold",
                "scaffold_job_report_path": "/tmp/report.py",
            },
            require_cav=True,
            require_quality_passed=True,
            require_template_overlay=False,
            require_visual_similarity_min=None,
            require_text_similarity_min=None,
            require_non_fallback_authoring=True,
            require_scaffold_job_report=True,
        )
        self.assertFalse(ready)
        self.assertIn("authoring_fallback_or_missing", reasons)

    def test_gate_requires_scaffold_job_report_when_required(self) -> None:
        ready, reasons = _gate_ready(
            {
                "verify_ok": True,
                "quality_gate_status": "passed",
                "cav_generated": True,
                "authoring_mode": "orchestrator_model",
                "scaffold_job_report_path": "",
            },
            require_cav=True,
            require_quality_passed=True,
            require_template_overlay=False,
            require_visual_similarity_min=None,
            require_text_similarity_min=None,
            require_non_fallback_authoring=True,
            require_scaffold_job_report=True,
        )
        self.assertFalse(ready)
        self.assertIn("scaffold_job_report_missing", reasons)

    def test_gate_requires_pmr_and_pdf_ua_when_enabled(self) -> None:
        ready, reasons = _gate_ready(
            {
                "verify_ok": True,
                "quality_gate_status": "passed",
                "cav_generated": True,
                "template_overlay_enabled": True,
                "pmr_score": 80.0,
                "pdf_ua_seed_ok": False,
            },
            require_cav=True,
            require_quality_passed=True,
            require_template_overlay=False,
            require_pmr_score_min=90.0,
            require_pdf_ua_seed_ok=True,
        )
        self.assertFalse(ready)
        self.assertIn("pmr_score_below_threshold", reasons)
        self.assertIn("pdf_ua_seed_not_ok", reasons)

    def test_gate_blocks_authoring_metric_gaming(self) -> None:
        ready, reasons = _gate_ready(
            {
                "verify_ok": True,
                "quality_gate_status": "passed",
                "cav_generated": True,
                "authoring_metric_gaming_suspected": True,
            },
            require_cav=True,
            require_quality_passed=True,
            require_template_overlay=False,
        )
        self.assertFalse(ready)
        self.assertIn("authoring_metric_gaming_detected", reasons)

    def test_gate_allows_scan_text_fallback_when_eligible(self) -> None:
        ready, reasons = _gate_ready(
            {
                "verify_ok": True,
                "quality_gate_status": "passed",
                "cav_generated": True,
                "scan_likely": True,
                "scan_text_fallback_eligible": True,
                "text_similarity": None,
            },
            require_cav=True,
            require_quality_passed=True,
            require_template_overlay=False,
            require_text_similarity_min=0.97,
        )
        self.assertTrue(ready)
        self.assertEqual(reasons, [])


class LibrarianPriorityAgingTests(TestCase):
    _STATUSES = [
        JobStatus.QUEUED,
        JobStatus.NEEDS_REVIEW,
        JobStatus.BLOCKED,
        JobStatus.FAILED,
        JobStatus.SUCCEEDED,
        JobStatus.READY,
    ]

    def test_bump_job_priority_increments_priority_and_touches(self) -> None:
        job = Job.objects.create(
            source_uri="file:///tmp/example.pdf",
            priority=100,
            queue="default",
        )
        before, after = _bump_job_priority(
            job=job,
            delta=1,
            run_id="librarian_test",
            phase="post_iteration",
            action="iterated_not_ready",
        )
        self.assertEqual(before, 100)
        self.assertEqual(after, 101)
        job.refresh_from_db()
        self.assertEqual(job.priority, 101)
        librarian_meta = (job.metadata or {}).get("librarian") or {}
        self.assertEqual(librarian_meta.get("touches"), 1)
        self.assertEqual(librarian_meta.get("last_action"), "iterated_not_ready")
        self.assertEqual(AuditEvent.objects.filter(event_name="librarian.priority.bumped").count(), 1)

    def test_summary_from_existing_exposes_expected_scaffold_paths_before_first_attempt(self) -> None:
        job = Job.objects.create(
            source_uri="file:///tmp/example.pdf",
            priority=100,
            queue="default",
        )
        summary = _summary_from_existing(job)
        expected = summary.get("expected_scaffold_paths") or {}
        self.assertEqual(
            expected.get("job_report_dir"),
            str(
                Path(settings.BASE_DIR)
                / "runtime"
                / "scaffold_library"
                / "reports"
                / f"job_{job.id}"
            ),
        )
        self.assertEqual(
            expected.get("job_report_py"),
            str(
                Path(settings.BASE_DIR)
                / "runtime"
                / "scaffold_library"
                / "reports"
                / f"job_{job.id}"
                / "report.py"
            ),
        )
        readiness = expected.get("readiness") or {}
        self.assertIn("report.py", readiness.get("required_missing") or [])
        bootstrap = summary.get("scaffold_bootstrap_contract") or {}
        self.assertTrue(bool(bootstrap.get("bootstrap_required")))
        self.assertEqual(
            ((bootstrap.get("readiness") or {}) if isinstance(bootstrap.get("readiness"), dict) else {}).get("next_required_action"),
            "bootstrap_job_scaffold_bundle",
        )
        generator = bootstrap.get("generator") or {}
        self.assertIn("fullbleed new accessible", str(generator.get("command_template") or ""))
        required_outputs = bootstrap.get("required_outputs") or {}
        self.assertEqual(required_outputs.get("job_report_py"), expected.get("job_report_py"))

    def test_summary_from_existing_exposes_verify_targets_and_first_blocking_failure(self) -> None:
        job = Job.objects.create(
            source_uri="file:///tmp/example.pdf",
            priority=100,
            queue="default",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="failed",
            stage=StageName.REVIEW,
            metadata={},
        )
        job.current_attempt = attempt
        job.save(update_fields=["current_attempt", "updated_at"])
        Task.objects.create(
            attempt=attempt,
            name="codex_librarian_authoring",
            stage=StageName.REVIEW,
            status=TaskStatus.FAILED,
            error_message="report.py exited 1: missing generated html",
        )

        summary = _summary_from_existing(job)

        verify_artifacts = summary.get("verify_artifacts") or {}
        output_pdf = verify_artifacts.get("output_pdf") or {}
        self.assertTrue(str(output_pdf.get("path") or "").endswith("attempt_1\\verify.output.pdf"))
        self.assertFalse(bool(output_pdf.get("exists")))

        failure = summary.get("first_blocking_failure") or {}
        self.assertEqual(failure.get("source"), "task")
        self.assertIn("missing generated html", str(failure.get("reason") or ""))

        gate_codes = summary.get("preverify_gate_codes") or []
        self.assertIn("scaffold_job_report_missing", gate_codes)
        self.assertIn("materialization_outputs_missing", gate_codes)

    def test_summary_from_existing_surfaces_accessibility_failures_and_scan_context(self) -> None:
        job = Job.objects.create(
            source_uri="file:///tmp/example.pdf",
            priority=100,
            queue="default",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="needs_review",
            stage=StageName.REVIEW,
            metadata={},
        )
        job.current_attempt = attempt
        job.save(update_fields=["current_attempt", "updated_at"])

        with tempfile.TemporaryDirectory(prefix="librarian_summary_") as td:
            tmp_dir = Path(td)
            quality_path = tmp_dir / "verify.output.quality_gate_report.json"
            quality_path.write_text(
                json.dumps(
                    {
                        "gate_results": [
                            {
                                "gate_name": "pmr_score",
                                "status": "fail",
                                "severity": "major",
                                "issue_count": 1,
                                "message": "PMR score below threshold.",
                            },
                            {
                                "gate_name": "a11y_issue_budget",
                                "status": "warn",
                                "severity": "major",
                                "issue_count": 2,
                                "message": "Accessibility issues remain.",
                            },
                        ],
                        "summary": {"warn_count": 1, "fail_count": 1},
                    }
                ),
                encoding="utf-8",
            )
            Artifact.objects.create(
                attempt=attempt,
                kind="json",
                stage=StageName.VERIFY,
                path=str(quality_path),
                sha256="q" * 64,
                bytes=quality_path.stat().st_size,
                mime="application/json",
                schema_id="org.the_librarian.quality_gate_report.v1",
            )
            Issue.objects.create(
                attempt=attempt,
                issue_type="quality_gate",
                severity="major",
                location={"stage": "verify", "gate_name": "pmr_score"},
                message="Quality gate pmr_score returned fail.",
                rule_id="pmr_score",
                metadata={"gate_status": "fail"},
            )
            text_and_look_path = tmp_dir / "text_and_look_pass.json"
            text_and_look_path.write_text(
                json.dumps(
                    {
                        "schema": "org.the_librarian.text_and_look_pass.v1",
                        "scan_likely": True,
                        "extractable_page_ratio": 0.0,
                    }
                ),
                encoding="utf-8",
            )
            veracity_path = tmp_dir / "text_and_look_veracity.json"
            veracity_path.write_text(
                json.dumps(
                    {
                        "schema": "org.the_librarian.text_and_look_veracity.v1",
                        "scan_likely": True,
                        "verdict": "insufficient_evidence",
                        "combined_ok": False,
                    }
                ),
                encoding="utf-8",
            )
            Task.objects.create(
                attempt=attempt,
                name="codex_librarian_authoring",
                stage=StageName.REVIEW,
                status=TaskStatus.FAILED,
                result_payload={
                    "text_and_look_artifact_path": str(text_and_look_path),
                    "text_and_look_veracity_artifact_path": str(veracity_path),
                },
            )

            summary = _summary_from_existing(job)

        self.assertTrue(bool(summary.get("scan_likely")))
        self.assertTrue(bool(summary.get("scan_text_fallback_eligible")))
        self.assertEqual(summary.get("text_similarity_gate_mode"), "scan_fallback")
        ocr_details = summary.get("ocr_verification_details") or {}
        self.assertTrue(bool(ocr_details.get("available")))
        self.assertEqual(ocr_details.get("mode"), "advisory_verification")
        self.assertTrue(bool(ocr_details.get("scan_likely")))
        self.assertEqual(ocr_details.get("verdict"), "insufficient_evidence")
        self.assertFalse(bool(ocr_details.get("enforced")))
        failing = summary.get("failing_accessibility_details") or {}
        self.assertGreaterEqual(int(failing.get("issue_count") or 0), 2)
        items = failing.get("items") or []
        rule_ids = {str(item.get("rule_id") or "") for item in items if isinstance(item, dict)}
        self.assertIn("pmr_score", rule_ids)
        self.assertIn("a11y_issue_budget", rule_ids)

    def test_summary_from_existing_surfaces_text_diff_and_metadata_persistence_mismatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="librarian_summary_runtime_") as td:
            base_dir = Path(td) / "control_plane"
            with self.settings(BASE_DIR=str(base_dir)):
                job = Job.objects.create(
                    source_uri="file:///tmp/example.pdf",
                    priority=100,
                    queue="default",
                )
                attempt = Attempt.objects.create(
                    job=job,
                    attempt_number=1,
                    status="needs_review",
                    stage=StageName.REVIEW,
                    metadata={},
                )
                job.current_attempt = attempt
                job.save(update_fields=["current_attempt", "updated_at"])

                runtime_dir = (
                    Path(base_dir)
                    / "runtime"
                    / "jobs"
                    / f"job_{job.id}"
                    / "attempt_1"
                )
                runtime_dir.mkdir(parents=True, exist_ok=True)
                text_diff_path = runtime_dir / "verify.output.text_diff.json"
                text_diff_path.write_text(
                    json.dumps(
                        {
                            "schema": "org.the_librarian.verify.text_diff.v1",
                            "overall_similarity": 0.81,
                            "below_threshold_page_count": 1,
                            "changed_page_count": 1,
                            "pages": [
                                {
                                    "page": 1,
                                    "similarity": 0.81,
                                    "changed": True,
                                    "segments": [
                                        {
                                            "op": "replace",
                                            "source_excerpt": "alpha beta",
                                            "output_excerpt": "alpha gamma",
                                        }
                                    ],
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )

                report_output_dir = (
                    Path(base_dir)
                    / "runtime"
                    / "scaffold_library"
                    / "reports"
                    / f"job_{job.id}"
                    / "attempts"
                    / "attempt_1"
                    / "output"
                )
                report_output_dir.mkdir(parents=True, exist_ok=True)
                generated_html = report_output_dir / "document.generated.html"
                generated_html.write_text(
                    "<!doctype html><html lang='en'><head><title>Example Title</title></head><body><main class='fb-document-root'><section class='fb-page' data-fb-page='1'>x</section></main></body></html>",
                    encoding="utf-8",
                )
                (report_output_dir / "document.generated.css").write_text(
                    ".fb-page { min-height: 100vh; overflow: hidden; }",
                    encoding="utf-8",
                )
                a11y_path = runtime_dir / "verify.output.verify.a11y_verify_engine.json"
                a11y_path.write_text(
                    json.dumps(
                        {
                            "schema": "fullbleed.a11y.verify.v1",
                            "findings": [
                                {
                                    "rule_id": "fb.a11y.html.lang_present_valid",
                                    "verdict": "fail",
                                    "severity": "high",
                                    "message": "HTML lang missing/invalid or metadata mismatch.",
                                    "evidence": [
                                        {
                                            "selector": "html",
                                            "values": {"lang": "en"},
                                        }
                                    ],
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )

                summary = _summary_from_existing(job)

        text_diff = summary.get("text_diff_details") or {}
        self.assertTrue(bool(text_diff.get("available")))
        self.assertEqual(int(text_diff.get("below_threshold_page_count") or 0), 1)
        failing = summary.get("failing_accessibility_details") or {}
        items = failing.get("items") or []
        lang_item = next(
            (
                item
                for item in items
                if isinstance(item, dict)
                and str(item.get("rule_id") or "") == "fb.a11y.html.lang_present_valid"
            ),
            {},
        )
        self.assertEqual(lang_item.get("diagnostic_class"), "metadata_persistence_mismatch")
        self.assertEqual(((lang_item.get("observed_dom") or {}).get("lang")), "en")

    def test_summary_from_existing_exposes_bootstrap_activation_state(self) -> None:
        with tempfile.TemporaryDirectory(prefix="librarian_bootstrap_runtime_") as td:
            base_dir = Path(td) / "control_plane"
            with self.settings(BASE_DIR=str(base_dir)):
                scaffold_root = base_dir / "runtime" / "scaffold_library"
                (scaffold_root / "vendor" / "css").mkdir(parents=True, exist_ok=True)
                (scaffold_root / "vendor" / "css" / "bootstrap.min.css").write_text(
                    "/* bootstrap */",
                    encoding="utf-8",
                )
                (scaffold_root / "report.py").write_text(
                    "@Document(bootstrap=True)\n",
                    encoding="utf-8",
                )

                job = Job.objects.create(
                    source_uri="file:///tmp/example.pdf",
                    priority=100,
                    queue="default",
                )
                summary = _summary_from_existing(job)

        activation = summary.get("bootstrap_activation") or {}
        self.assertTrue(bool(activation.get("runtime_vendor_css_exists")))
        self.assertTrue(bool(activation.get("runtime_scaffold_bootstrap_enabled")))
        self.assertEqual(activation.get("status"), "active")

    def test_next_librarian_job_prefers_newer_when_priority_ties(self) -> None:
        older = Job.objects.create(
            source_uri="file:///tmp/older.pdf",
            priority=100,
            queue="default",
        )
        newer = Job.objects.create(
            source_uri="file:///tmp/newer.pdf",
            priority=100,
            queue="default",
        )
        Job.objects.filter(id=older.id).update(created_at=older.created_at - timedelta(seconds=30))
        picked = _next_librarian_job(
            statuses=self._STATUSES,
            queue_filter="default",
            processed_job_ids=set(),
        )
        self.assertIsNotNone(picked)
        assert picked is not None
        self.assertEqual(str(picked.id), str(newer.id))

        picked_next = _next_librarian_job(
            statuses=self._STATUSES,
            queue_filter="default",
            processed_job_ids={newer.id},
        )
        self.assertIsNotNone(picked_next)
        assert picked_next is not None
        self.assertEqual(str(picked_next.id), str(older.id))


class LibrarianPromotionTests(TestCase):
    def test_promote_components_from_attempt_stages_and_records_provenance(self) -> None:
        with tempfile.TemporaryDirectory(prefix="librarian_promote_") as td:
            base_dir = Path(td) / "control_plane"
            scaffold_root = Path(td) / "scaffold_library"
            with self.settings(BASE_DIR=str(base_dir)), \
                tempfile.TemporaryDirectory(prefix="librarian_memory_store_") as memory_td:
                previous_scaffold = os.environ.get("THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR")
                os.environ["THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR"] = str(scaffold_root)
                try:
                    job = Job.objects.create(
                        source_uri="file:///tmp/source.pdf",
                        status=JobStatus.READY,
                        queue="bulk",
                        next_stage=StageName.PUBLISH,
                    )
                    attempt = Attempt.objects.create(
                        job=job,
                        attempt_number=1,
                        status="succeeded",
                        stage=StageName.REVIEW,
                    )
                    authored_dir = (
                        Path(base_dir)
                        / "runtime"
                        / "jobs"
                        / f"job_{job.id}"
                        / "attempt_1"
                        / "components"
                    )
                    authored_dir.mkdir(parents=True, exist_ok=True)
                    source_component = authored_dir / "demo_component.py"
                    source_component.write_text(
                        "\n".join(
                            [
                                "def render() -> str:",
                                "    return 'ok'",
                                "",
                            ]
                        ),
                        encoding="utf-8",
                    )
                    memory_store = LibrarianMemoryStore(
                        memory_path=Path(memory_td) / "corpus_memory.json",
                        use_embeddings=False,
                    )

                    stats = _promote_components_from_attempt(
                        run_id="run_promote_test",
                        job=job,
                        attempt=attempt,
                        summary={"quality_gate_status": "passed", "score_parity": 98.5},
                        memory_store=memory_store,
                    )
                    attempt_manifest = _read_attempt_manifest(
                        _attempt_manifest_path(job, attempt)
                    )
                finally:
                    if previous_scaffold is None:
                        os.environ.pop("THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR", None)
                    else:
                        os.environ["THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR"] = previous_scaffold

            self.assertEqual(stats["promotion_decision"], "promote")
            self.assertEqual(stats["promoted_count"], 1)
            self.assertTrue(Path(stats["promotion_manifest_path"]).exists())
            self.assertTrue(Path(stats["rollback_manifest_path"]).exists())
            self.assertTrue(Path(stats["staging_dir"]).exists())
            self.assertTrue(Path(stats["promoted_files"][0]).exists())

            promotion_manifest = json.loads(
                Path(stats["promotion_manifest_path"]).read_text(encoding="utf-8")
            )
            self.assertEqual(
                promotion_manifest["schema"],
                "org.the_librarian.component_promotion_manifest.v1",
            )
            self.assertEqual(promotion_manifest["promoted_count"], 1)
            self.assertEqual(promotion_manifest["rejected_count"], 0)
            self.assertTrue(
                str(promotion_manifest["promoted"][0].get("staging_path") or "").strip()
            )

            runtime_labels = {
                str(item.get("label") or "")
                for item in (attempt_manifest.get("runtime_paths") or [])
                if isinstance(item, dict)
            }
            self.assertIn("promotion_manifest", runtime_labels)
            self.assertIn("promotion_rollback_manifest", runtime_labels)

    def test_promote_components_from_attempt_rejects_invalid_candidate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="librarian_promote_reject_") as td:
            base_dir = Path(td) / "control_plane"
            scaffold_root = Path(td) / "scaffold_library"
            with self.settings(BASE_DIR=str(base_dir)), \
                tempfile.TemporaryDirectory(prefix="librarian_memory_store_") as memory_td:
                previous_scaffold = os.environ.get("THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR")
                os.environ["THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR"] = str(scaffold_root)
                try:
                    job = Job.objects.create(
                        source_uri="file:///tmp/source.pdf",
                        status=JobStatus.READY,
                        queue="bulk",
                        next_stage=StageName.PUBLISH,
                    )
                    attempt = Attempt.objects.create(
                        job=job,
                        attempt_number=1,
                        status="succeeded",
                        stage=StageName.REVIEW,
                    )
                    authored_dir = (
                        Path(base_dir)
                        / "runtime"
                        / "jobs"
                        / f"job_{job.id}"
                        / "attempt_1"
                        / "components"
                    )
                    authored_dir.mkdir(parents=True, exist_ok=True)
                    invalid_json = authored_dir / "bad_component.json"
                    invalid_json.write_text("{not-valid-json", encoding="utf-8")
                    memory_store = LibrarianMemoryStore(
                        memory_path=Path(memory_td) / "corpus_memory.json",
                        use_embeddings=False,
                    )

                    stats = _promote_components_from_attempt(
                        run_id="run_promote_reject",
                        job=job,
                        attempt=attempt,
                        summary={"quality_gate_status": "passed", "score_parity": 87.0},
                        memory_store=memory_store,
                    )
                finally:
                    if previous_scaffold is None:
                        os.environ.pop("THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR", None)
                    else:
                        os.environ["THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR"] = previous_scaffold

            self.assertEqual(stats["promotion_decision"], "defer")
            self.assertEqual(stats["promoted_count"], 0)
            self.assertEqual(stats["rejected_count"], 1)
            self.assertTrue(Path(stats["promotion_manifest_path"]).exists())
            self.assertEqual(stats["rejected_files"], [str(invalid_json)])
