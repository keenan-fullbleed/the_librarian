import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.utils import OperationalError
from django.test import Client, SimpleTestCase, TestCase

from apps.runner import FullbleedRunner, FullbleedRunnerError
from apps.runner.claude_runner import (
    ClaudeInvocationResult,
    ClaudeOrchestratorRunner,
    ClaudeRunnerError,
)
from apps.runner.codex_runner import CodexInvocationResult
from apps.runner.fullbleed_runner import FullbleedInvocationResult

from .gates import evaluate_quality_gates
from .models import (
    Artifact,
    Attempt,
    AttemptStatus,
    AuditEvent,
    Issue,
    Job,
    JobStatus,
    StageName,
    Task,
    TaskStatus,
)
from .services import (
    _analyze_report_runtime_failure,
    _analyze_authoring_integrity,
    _build_fullbleed_accessibility_scaffold_reference,
    _ensure_attempt_manifest,
    _ensure_scaffold_library_workspace,
    _refresh_scaffold_attempt_workspace,
    _materialize_scaffold_job_report_authoring,
    _normalize_model_source_text,
    _stage_scaffold_job_bundle,
    _build_scaffold_job_inputs,
    _read_attempt_manifest,
    _register_attempt_manifest_runtime_paths,
    _attempt_runtime_dir,
    cleanup_attempt_runtime_artifacts,
    _build_template_overlay_authoring_inputs,
    _build_authoring_page_previews_for_spotcheck,
    execute_phase0_attempt,
    execute_phase0_with_attempt_budget,
    enqueue_job,
    mark_attempt_failed,
    mark_attempt_success,
    _extract_embedded_style_css,
    _extract_orchestrator_authoring,
    _normalize_text_and_look_llm_spotcheck,
    run_claude_orchestrator_task,
    run_fullbleed_verify_task,
    resolve_local_source_path,
    resume_job,
    run_fullbleed_analysis_task,
    start_attempt,
    write_stub_authoring_inputs,
)
from .storage import LocalFilesystemArtifactStore


def _report_py_fixture(title: str = "Fixture Report") -> str:
    title_json = json.dumps(title, ensure_ascii=True)
    return "\n".join(
        [
            "from __future__ import annotations",
            "",
            "import json",
            "from pathlib import Path",
            "",
            f"TITLE = {title_json}",
            "ROOT = Path(__file__).resolve().parent",
            "OUTPUT = ROOT / 'output'",
            "DATA_PATH = ROOT / 'document.data.json'",
            "VISUAL_MAP_PATH = ROOT / 'document.visual_map.json'",
            "",
            "def _load_json(path: Path) -> dict:",
            "    if not path.exists():",
            "        return {}",
            "    try:",
            "        payload = json.loads(path.read_text(encoding='utf-8'))",
            "    except Exception:",
            "        return {}",
            "    return payload if isinstance(payload, dict) else {}",
            "",
            "def main() -> None:",
            "    OUTPUT.mkdir(parents=True, exist_ok=True)",
            "    data = _load_json(DATA_PATH)",
            "    visual_map = _load_json(VISUAL_MAP_PATH)",
            "    title = str(data.get('document_title') or TITLE)",
            "    html = (",
            "        \"<!doctype html><html><head><meta charset='utf-8'></head>\"",
            "        \"<body><main class='fb-document-root ui-main'>\"",
            "        \"<section class='fb-page ui-section' data-fb-page='1'>\"",
            "        f\"<h1>{title}</h1>\"",
            "        f\"<p>visual pages={int(visual_map.get('page_count') or 0)}</p>\"",
            "        \"</section></main></body></html>\"",
            "    )",
            "    css = \"@page { size: letter; margin: 0.5in; } body { font-family: Helvetica, Arial, sans-serif; }\"",
            "    (OUTPUT / 'document.generated.html').write_text(html, encoding='utf-8')",
            "    (OUTPUT / 'document.generated.css').write_text(css, encoding='utf-8')",
            "    (OUTPUT / 'report.run.json').write_text(",
            "        json.dumps({'ok': True, 'title': title, 'visual_page_count': int(visual_map.get('page_count') or 0)}, indent=2),",
            "        encoding='utf-8',",
            "    )",
            "",
            "if __name__ == '__main__':",
            "    main()",
            "",
        ]
    )


class FullbleedReferenceContextTests(SimpleTestCase):
    def test_scaffold_reference_exposes_local_ui_and_engine_paths(self):
        payload = _build_fullbleed_accessibility_scaffold_reference()
        self.assertIn("reference_root", payload)
        self.assertIn("ui_accessibility_reference_path", payload)
        self.assertIn("ui_reference_paths", payload)
        self.assertIn("engine_reference_paths", payload)
        if not payload.get("available"):
            self.assertEqual(payload.get("ui_reference_paths") or [], [])
            self.assertEqual(payload.get("engine_reference_paths") or [], [])
            self.assertIn("not available", str(payload.get("reason") or ""))
            return
        self.assertTrue(str(payload.get("ui_accessibility_reference_path") or "").endswith("python\\fullbleed\\ui\\accessibility.py") or str(payload.get("ui_accessibility_reference_path") or "").endswith("python/fullbleed/ui/accessibility.py"))
        self.assertEqual(
            payload.get("ui_reference_paths") or [],
            [payload.get("ui_accessibility_reference_path")],
        )
        self.assertEqual(payload.get("ui_cav_component_paths") or [], [])
        self.assertTrue(any("Bootstrap 5.0.0 CSS coverage" in str(item) for item in payload.get("engine_bootstrap_support") or []))


def _write_valid_pdf(path: Path, text: str = "Fixture PDF") -> None:
    import fitz  # type: ignore

    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((72, 84), text)
    doc.save(str(path))
    doc.close()


class ModelSourceNormalizationTests(SimpleTestCase):
    def test_normalize_model_source_text_decodes_escaped_blocks_inside_mixed_newlines(self) -> None:
        raw = "\n".join(
            [
                "from pathlib import Path",
                "",
                "def read(path: Path):",
                '    return path.read_text(encoding="utf-8")\\n\\n\\ndef main():\\n    print(read(Path("x.txt")))\\n\\n\\nif __name__ == "__main__":\\n    main()\\n',
            ]
        )

        normalized = _normalize_model_source_text(raw)

        self.assertIn('return path.read_text(encoding="utf-8")\n\n\ndef main():', normalized)
        self.assertIn('\n\n\nif __name__ == "__main__":\n    main()\n', normalized)
        self.assertNotIn(')\\n\\n\\ndef main():', normalized)

    def test_normalize_model_source_text_decodes_escaped_quotes_outside_literals(self) -> None:
        raw = "\n".join(
            [
                "from pathlib import Path",
                "",
                "def main():",
                '    return Path(\\"x.txt\\").read_text(encoding=\\"utf-8\\")\\n\\nif __name__ == \\"__main__\\":\\n    main()\\n',
            ]
        )

        normalized = _normalize_model_source_text(raw)

        self.assertIn('return Path("x.txt").read_text(encoding="utf-8")', normalized)
        self.assertIn('\n\nif __name__ == "__main__":\n    main()\n', normalized)
        compile(normalized, "<normalized>", "exec")

    def test_normalize_model_source_text_repairs_component_style_escaped_code(self) -> None:
        raw = "\n".join(
            [
                "from html import escape",
                "",
                "def _h(text: str) -> str:",
                '    return escape(text or \\"\\", quote=True)\\n\\n\\ndef build_html() -> str:\\n    return \\"<main>ok</main>\\"\\n',
            ]
        )

        normalized = _normalize_model_source_text(raw)

        self.assertIn('return escape(text or "", quote=True)', normalized)
        self.assertIn('\n\n\ndef build_html() -> str:\n    return "<main>ok</main>"\n', normalized)
        compile(normalized, "<normalized_component>", "exec")


class ReportRuntimeFailureClassificationTests(SimpleTestCase):
    def test_analyze_report_runtime_failure_classifies_accessibility_primitive_mismatch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="runtime_failure_") as td:
            report_dir = Path(td)
            component_path = report_dir / "components.py"
            component_path.write_text(
                "\n".join(
                    [
                        "from fullbleed.ui.accessibility import DataCell",
                        "",
                        "def build(lines):",
                        "    return DataCell(*lines, class_name='schedule-cell')",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            stderr_text = "\n".join(
                [
                    "Traceback (most recent call last):",
                    f'  File "{component_path}", line 4, in build',
                    "    return DataCell(*lines, class_name='schedule-cell')",
                    "TypeError: DataCell() takes 1 positional argument but 2 positional arguments (and 1 keyword-only argument) were given",
                ]
            )

            payload = _analyze_report_runtime_failure(
                stderr_text=stderr_text,
                report_dir=report_dir,
            )

        self.assertIsInstance(payload, dict)
        self.assertEqual(payload.get("reason_code"), "accessibility_primitive_api_mismatch")
        self.assertEqual(payload.get("symbol"), "DataCell")
        self.assertIn("DataCell(", str(payload.get("expected_signature") or ""))
        self.assertEqual(payload.get("line"), 4)
        self.assertIn("DataCell(*lines", str(payload.get("line_excerpt") or ""))
        self.assertIn("single content value", str(payload.get("likely_fix") or ""))


class JobApiTests(TestCase):
    def setUp(self):
        self.client = Client()

    def test_create_and_fetch_job(self):
        create_resp = self.client.post(
            "/api/jobs",
            data=json.dumps(
                {
                    "source_uri": "s3://tests/source.pdf",
                    "priority": 75,
                    "queue": "default",
                    "metadata": {"source": "test"},
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(create_resp.status_code, 201)
        created = create_resp.json()
        self.assertIn("id", created)
        self.assertEqual(created["status"], "queued")

        list_resp = self.client.get("/api/jobs")
        self.assertEqual(list_resp.status_code, 200)
        self.assertGreaterEqual(len(list_resp.json()), 1)

        detail_resp = self.client.get(f"/api/jobs/{created['id']}")
        self.assertEqual(detail_resp.status_code, 200)
        self.assertEqual(detail_resp.json()["id"], created["id"])
        self.assertEqual(detail_resp.json()["attempts"], [])

        self.assertEqual(Job.objects.count(), 1)

    def test_job_detail_includes_tasks(self):
        job = Job.objects.create(source_uri="file:///tmp/source.pdf", status="running")
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="running",
            stage=StageName.ANALYSIS,
        )
        Task.objects.create(
            attempt=attempt,
            name="fullbleed_inspect_pdf",
            stage=StageName.ANALYSIS,
            status="succeeded",
            idempotency_key="analysis.inspect_pdf.test",
            retry_count=0,
            max_retries=2,
        )
        resp = self.client.get(f"/api/jobs/{job.id}")
        self.assertEqual(resp.status_code, 200)
        attempts = resp.json()["attempts"]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(len(attempts[0]["tasks"]), 1)
        task = attempts[0]["tasks"][0]
        self.assertEqual(task["name"], "fullbleed_inspect_pdf")
        self.assertEqual(task["idempotency_key"], "analysis.inspect_pdf.test")

    def test_resume_endpoint_requeues_failed_job(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="failed",
            next_stage="analysis",
            blocked_reason="analysis failed",
        )
        resp = self.client.post(
            f"/api/jobs/{job.id}/resume",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "queued")
        self.assertEqual(body["next_stage"], "analysis")
        self.assertEqual(body["blocked_reason"], "")
        self.assertTrue(
            AuditEvent.objects.filter(job=job, event_name="job.resumed").exists()
        )

    def test_review_start_endpoint_sets_needs_review(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="queued",
            next_stage="analysis",
        )
        resp = self.client.post(
            f"/api/jobs/{job.id}/review/start",
            data=json.dumps({"reason": "manual hold", "next_stage": "verify"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "needs_review")
        self.assertEqual(body["next_stage"], "verify")
        self.assertEqual(body["blocked_reason"], "manual hold")

    def test_review_submit_reject_sets_failed(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="needs_review",
            next_stage="verify",
            blocked_reason="manual review required",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="needs_review",
            stage=StageName.REVIEW,
        )
        job.current_attempt = attempt
        job.save(update_fields=["current_attempt", "updated_at"])
        resp = self.client.post(
            f"/api/jobs/{job.id}/review/submit",
            data=json.dumps({"decision": "reject", "note": "rejected in QA"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["blocked_reason"], "rejected in QA")
        decision_artifact = Artifact.objects.filter(
            attempt=attempt,
            stage=StageName.REVIEW,
            schema_id="org.the_librarian.review_decision.v1",
        ).first()
        package_artifact = Artifact.objects.filter(
            attempt=attempt,
            stage=StageName.REVIEW,
            schema_id="org.the_librarian.review_package.v1",
        ).first()
        self.assertIsNotNone(decision_artifact)
        self.assertIsNotNone(package_artifact)

        package_payload = json.loads(
            Path(package_artifact.path).read_text(encoding="utf-8")
        )
        self.assertEqual(package_payload["decision"], "reject")
        self.assertEqual(package_payload["resulting_status"], "failed")
        self.assertEqual(
            package_payload["breadcrumbs"]["review_decision_artifact_path"],
            decision_artifact.path,
        )

    def test_review_submit_approve_creates_review_artifact(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="needs_review",
            next_stage="verify",
            blocked_reason="review required",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="needs_review",
            stage=StageName.REVIEW,
        )
        job.current_attempt = attempt
        job.save(update_fields=["current_attempt", "updated_at"])
        resp = self.client.post(
            f"/api/jobs/{job.id}/review/submit",
            data=json.dumps({"decision": "approve", "note": "approved", "next_stage": "verify"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "queued")
        self.assertEqual(body["next_stage"], "verify")
        self.assertEqual(body["blocked_reason"], "")
        decision_artifact = Artifact.objects.filter(
            attempt=attempt,
            stage=StageName.REVIEW,
            schema_id="org.the_librarian.review_decision.v1",
        ).first()
        package_artifact = Artifact.objects.filter(
            attempt=attempt,
            stage=StageName.REVIEW,
            schema_id="org.the_librarian.review_package.v1",
        ).first()
        self.assertIsNotNone(decision_artifact)
        self.assertIsNotNone(package_artifact)

        package_payload = json.loads(
            Path(package_artifact.path).read_text(encoding="utf-8")
        )
        self.assertEqual(package_payload["decision"], "approve")
        self.assertEqual(package_payload["resulting_status"], "queued")
        self.assertEqual(
            package_payload["breadcrumbs"]["review_decision_artifact_path"],
            decision_artifact.path,
        )

    def test_artifact_download_endpoint_streams_file(self):
        job = Job.objects.create(source_uri="file:///tmp/source.pdf", status="running")
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="running",
            stage=StageName.REVIEW,
        )
        artifact_root = (
            Path(settings.BASE_DIR)
            / "runtime"
            / "artifacts"
            / "jobs"
            / str(job.id)
            / "attempts"
            / "1"
            / "review"
        )
        artifact_root.mkdir(parents=True, exist_ok=True)
        artifact_path = artifact_root / "review.package.sample.json"
        artifact_bytes = b'{"schema":"org.the_librarian.review_package.v1"}\n'
        artifact_path.write_bytes(artifact_bytes)
        artifact = Artifact.objects.create(
            attempt=attempt,
            kind="json",
            stage=StageName.REVIEW,
            path=str(artifact_path),
            sha256="a" * 64,
            bytes=len(artifact_bytes),
            mime="application/json",
            schema_id="org.the_librarian.review_package.v1",
        )

        resp = self.client.get(f"/api/artifacts/{artifact.id}/download")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("application/json", resp["Content-Type"])
        self.assertIn("attachment", resp["Content-Disposition"])
        self.assertEqual(resp["X-Artifact-Id"], str(artifact.id))
        self.assertEqual(resp["X-Artifact-Sha256"], "a" * 64)
        self.assertEqual(b"".join(resp.streaming_content), artifact_bytes)

    def test_artifact_download_endpoint_blocks_paths_outside_store(self):
        job = Job.objects.create(source_uri="file:///tmp/source.pdf", status="running")
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="running",
            stage=StageName.REVIEW,
        )
        with tempfile.TemporaryDirectory() as td:
            outside_path = Path(td) / "outside.json"
            outside_path.write_text('{"ok":true}\n', encoding="utf-8")
            artifact = Artifact.objects.create(
                attempt=attempt,
                kind="json",
                stage=StageName.REVIEW,
                path=str(outside_path),
                sha256="b" * 64,
                bytes=outside_path.stat().st_size,
                mime="application/json",
                schema_id="org.the_librarian.review_decision.v1",
            )
            resp = self.client.get(f"/api/artifacts/{artifact.id}/download")
        self.assertEqual(resp.status_code, 404)


class JobHtmlActionTests(TestCase):
    def setUp(self):
        self.client = Client()

    def test_job_action_resume_redirects_and_updates_job(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="blocked",
            next_stage="analysis",
            blocked_reason="blocked test",
        )
        resp = self.client.post(f"/jobs/{job.id}/actions/resume", data={})
        self.assertEqual(resp.status_code, 302)
        job.refresh_from_db()
        self.assertEqual(job.status, "queued")
        self.assertEqual(job.next_stage, "analysis")
        self.assertEqual(job.blocked_reason, "")

    def test_job_action_review_start_sets_needs_review(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="queued",
            next_stage="analysis",
        )
        resp = self.client.post(
            f"/jobs/{job.id}/actions/review_start",
            data={"reason": "html review", "next_stage": "verify"},
        )
        self.assertEqual(resp.status_code, 302)
        job.refresh_from_db()
        self.assertEqual(job.status, "needs_review")
        self.assertEqual(job.next_stage, "verify")
        self.assertEqual(job.blocked_reason, "html review")

    def test_job_action_review_approve_requeues_job(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="needs_review",
            next_stage="verify",
            blocked_reason="awaiting review",
        )
        resp = self.client.post(
            f"/jobs/{job.id}/actions/review_approve",
            data={"note": "approved", "next_stage": "verify"},
        )
        self.assertEqual(resp.status_code, 302)
        job.refresh_from_db()
        self.assertEqual(job.status, "queued")
        self.assertEqual(job.next_stage, "verify")
        self.assertEqual(job.blocked_reason, "")

    def test_enqueue_job_view_from_source_path(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% enqueue html\n")
            resp = self.client.post(
                "/jobs/enqueue",
                data={
                    "source_path": str(source_pdf),
                    "queue": "default",
                    "priority": "42",
                },
            )
        self.assertEqual(resp.status_code, 302)
        job = Job.objects.order_by("-created_at").first()
        self.assertIsNotNone(job)
        self.assertEqual(job.queue, "default")
        self.assertEqual(job.priority, 42)
        self.assertEqual(job.status, "queued")
        self.assertEqual(Path(job.source_uri), source_pdf.resolve())

    def test_enqueue_job_view_from_upload(self):
        uploaded = SimpleUploadedFile(
            "upload.pdf",
            b"%PDF-1.4\n% upload html\n",
            content_type="application/pdf",
        )
        resp = self.client.post(
            "/jobs/enqueue",
            data={
                "source_file": uploaded,
                "queue": "default",
                "priority": "100",
            },
        )
        self.assertEqual(resp.status_code, 302)
        job = Job.objects.order_by("-created_at").first()
        self.assertIsNotNone(job)
        self.assertEqual(job.status, "queued")
        self.assertTrue(Path(job.source_uri).exists())
        self.assertEqual(Path(job.source_uri).suffix.lower(), ".pdf")

    def test_job_action_process_now_skip_fullbleed(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% process now html\n")
            job = Job.objects.create(
                source_uri=str(source_pdf),
                status="queued",
                next_stage="ingest",
            )
            resp = self.client.post(
                f"/jobs/{job.id}/actions/process_now",
                data={
                    "skip_fullbleed": "1",
                    "compliance_warn_needs_review": "1",
                },
            )
        self.assertEqual(resp.status_code, 302)
        job.refresh_from_db()
        self.assertEqual(job.status, "succeeded")
        self.assertEqual(job.next_stage, "publish")
        self.assertEqual(job.attempts.count(), 1)

    @patch("apps.jobs.views.subprocess.run")
    @patch("apps.jobs.views._pid_is_running", side_effect=[True, False])
    def test_librarian_stop_view_kills_process_and_cleans_running_job(
        self,
        _mock_pid_is_running,
        mock_subprocess_run,
    ):
        mock_subprocess_run.return_value = subprocess.CompletedProcess(
            args=["taskkill"],
            returncode=0,
            stdout="SUCCESS",
            stderr="",
        )
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="running",
            next_stage=StageName.VERIFY,
            queue="bulk",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="running",
            stage=StageName.REVIEW,
            started_at=datetime.now(timezone.utc),
        )
        job.current_attempt = attempt
        job.save(update_fields=["current_attempt", "updated_at"])
        task = Task.objects.create(
            attempt=attempt,
            name="codex_librarian_authoring",
            stage=StageName.REVIEW,
            status=TaskStatus.RUNNING,
            idempotency_key="stop-test",
            retry_count=0,
            max_retries=0,
            started_at=datetime.now(timezone.utc),
        )

        runs_root = Path(settings.BASE_DIR) / "runtime" / "librarian_runs"
        runs_root.mkdir(parents=True, exist_ok=True)
        run_id = "librarian_teststop"
        status_path = runs_root / f"{run_id}.status.json"
        metadata_path = runs_root / f"{run_id}.json"
        active_path = runs_root / "active.json"
        status_path.write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "state": "running",
                    "current_job_id": str(job.id),
                    "current_attempt_id": str(attempt.id),
                    "current_attempt_number": 1,
                },
                ensure_ascii=True,
            )
            + "\n",
            encoding="utf-8",
        )
        metadata = {
            "run_id": run_id,
            "pid": 42424,
            "status_path": str(status_path),
            "report_path": str(runs_root / f"{run_id}.report.json"),
            "stdout_path": str(runs_root / f"{run_id}.out.log"),
            "stderr_path": str(runs_root / f"{run_id}.err.log"),
            "queue": "bulk",
        }
        metadata_path.write_text(json.dumps(metadata, ensure_ascii=True) + "\n", encoding="utf-8")
        active_path.write_text(json.dumps(metadata, ensure_ascii=True) + "\n", encoding="utf-8")

        resp = self.client.post("/jobs/librarian/stop", data={})
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(active_path.exists())

        job.refresh_from_db()
        attempt.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual(job.status, "queued")
        self.assertEqual(job.next_stage, StageName.INGEST)
        self.assertEqual(job.blocked_reason, "")
        self.assertIsNone(job.current_attempt)
        self.assertEqual(attempt.status, "canceled")
        self.assertEqual(task.status, "skipped")
        status_payload = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertEqual(status_payload["state"], "stopped")
        self.assertEqual(status_payload["last_action"], "manual_stop")
        self.assertTrue(
            AuditEvent.objects.filter(job=job, event_name="librarian.stopped").exists()
        )

    @patch("apps.jobs.views._utc_stamp", return_value="20260306T123456Z")
    @patch("apps.jobs.views._librarian_state", return_value={"active": {}, "latest": {}})
    @patch("apps.jobs.views.subprocess.Popen")
    def test_librarian_start_view_passes_allocated_run_id_to_command(
        self,
        mock_popen,
        _mock_state,
        _mock_stamp,
    ):
        mock_popen.return_value.pid = 24680

        resp = self.client.post("/jobs/librarian/start", data={"queue": "bulk"})

        self.assertEqual(resp.status_code, 302)
        command = list(mock_popen.call_args.args[0])
        self.assertIn("--run-id", command)
        run_id = command[command.index("--run-id") + 1]
        self.assertEqual(run_id, "librarian_20260306T123456Z")
        metadata_path = (
            Path(settings.BASE_DIR) / "runtime" / "librarian_runs" / f"{run_id}.json"
        )
        self.assertTrue(metadata_path.exists())
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        self.assertEqual(metadata.get("run_id"), run_id)
        self.assertEqual(metadata.get("command", [None, None, None, None])[4], "--run-id")

    @patch("apps.jobs.views._utc_stamp", return_value="20260306T133700Z")
    @patch("apps.jobs.views._librarian_state", return_value={"active": {}, "latest": {}})
    @patch("apps.jobs.views.subprocess.Popen")
    def test_librarian_start_view_defaults_to_gpt54_xhigh(
        self,
        mock_popen,
        _mock_state,
        _mock_stamp,
    ):
        mock_popen.return_value.pid = 24682

        resp = self.client.post("/jobs/librarian/start", data={"queue": "bulk"})

        self.assertEqual(resp.status_code, 302)
        command = list(mock_popen.call_args.args[0])
        self.assertEqual(command[command.index("--librarian-model") + 1], "gpt-5.4")
        self.assertEqual(command[command.index("--librarian-effort") + 1], "xhigh")

        run_id = "librarian_20260306T133700Z"
        metadata_path = (
            Path(settings.BASE_DIR) / "runtime" / "librarian_runs" / f"{run_id}.json"
        )
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        self.assertEqual(metadata.get("librarian_model"), "gpt-5.4")
        self.assertEqual(metadata.get("librarian_effort"), "xhigh")

    @patch("apps.jobs.views._utc_stamp", return_value="20260306T223000Z")
    @patch("apps.jobs.views._librarian_state", return_value={"active": {}, "latest": {}})
    @patch("apps.jobs.views.subprocess.Popen")
    def test_librarian_start_view_passes_stop_conditions_to_command(
        self,
        mock_popen,
        _mock_state,
        _mock_stamp,
    ):
        mock_popen.return_value.pid = 24681

        resp = self.client.post(
            "/jobs/librarian/start",
            data={
                "queue": "bulk",
                "attempts_per_touch": "3",
                "stay_on_job_until_ready": "1",
                "max_attempts_until_ready": "9",
                "require_cav": "1",
                "require_quality_passed": "1",
                "require_pdf_ua_seed_ok": "1",
                "require_visual_similarity_min": "0.91",
                "require_text_similarity_min": "0.93",
                "require_pmr_score_min": "88.5",
                "early_stop_patience": "2",
                "early_stop_min_improvement": "0.02",
            },
        )

        self.assertEqual(resp.status_code, 302)
        command = list(mock_popen.call_args.args[0])
        self.assertIn("--stay-on-job-until-ready", command)
        self.assertIn("--max-attempts-until-ready", command)
        self.assertEqual(command[command.index("--max-attempts-until-ready") + 1], "9")
        self.assertIn("--require-pdf-ua-seed-ok", command)
        self.assertEqual(command[command.index("--require-visual-similarity-min") + 1], "0.91")
        self.assertEqual(command[command.index("--require-text-similarity-min") + 1], "0.93")
        self.assertEqual(command[command.index("--require-pmr-score-min") + 1], "88.5")
        self.assertEqual(command[command.index("--early-stop-patience") + 1], "2")
        self.assertEqual(command[command.index("--early-stop-min-improvement") + 1], "0.02")

        run_id = "librarian_20260306T223000Z"
        metadata_path = (
            Path(settings.BASE_DIR) / "runtime" / "librarian_runs" / f"{run_id}.json"
        )
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        self.assertEqual(metadata.get("max_attempts_until_ready"), 9)
        self.assertTrue(metadata.get("stay_on_job_until_ready"))
        self.assertTrue(metadata.get("require_pdf_ua_seed_ok"))
        self.assertEqual(metadata.get("require_visual_similarity_min"), 0.91)
        self.assertEqual(metadata.get("require_text_similarity_min"), 0.93)
        self.assertEqual(metadata.get("require_pmr_score_min"), 88.5)
        self.assertEqual(metadata.get("early_stop_patience"), 2)
        self.assertEqual(metadata.get("early_stop_min_improvement"), 0.02)

    @patch("apps.jobs.views._librarian_state", return_value={"active": {}, "latest": {}})
    @patch("apps.jobs.views._live_librarian_processes", return_value=[])
    @patch("apps.jobs.views.call_command")
    def test_pipeline_fresh_start_view_calls_reset_with_preserve_flags(
        self,
        mock_call_command,
        _mock_live,
        _mock_state,
    ):
        response = self.client.post(
            "/jobs/fresh-start",
            data={
                "queue_scope": "bulk",
                "keep_librarian_memory": "1",
                "keep_engine_feedback": "1",
            },
        )

        self.assertEqual(response.status_code, 302)
        mock_call_command.assert_called_once_with(
            "reset_pipeline_state",
            yes=True,
            queue="bulk",
            keep_librarian_memory=True,
            keep_engine_feedback=True,
        )

    @patch("apps.jobs.views._librarian_state", return_value={"active": {}, "latest": {}})
    @patch("apps.jobs.views._live_librarian_processes", return_value=[])
    @patch("apps.jobs.views.call_command")
    def test_pipeline_fresh_start_view_resets_engine_feedback_when_not_preserved(
        self,
        mock_call_command,
        _mock_live,
        _mock_state,
    ):
        response = self.client.post(
            "/jobs/fresh-start",
            data={
                "queue_scope": "bulk",
                "keep_librarian_memory": "1",
            },
        )

        self.assertEqual(response.status_code, 302)
        mock_call_command.assert_called_once_with(
            "reset_pipeline_state",
            yes=True,
            queue="bulk",
            keep_librarian_memory=True,
            reset_engine_feedback=True,
        )

    @patch("apps.jobs.views._librarian_state", return_value={"active": {}, "latest": {}})
    @patch("apps.jobs.views._live_librarian_processes", return_value=[])
    @patch("apps.jobs.views.call_command")
    def test_pipeline_fresh_start_view_respects_explicit_zero_preserve_flags(
        self,
        mock_call_command,
        _mock_live,
        _mock_state,
    ):
        response = self.client.post(
            "/jobs/fresh-start",
            data={
                "queue_scope": "bulk",
                "keep_librarian_memory": "0",
                "keep_engine_feedback": "0",
            },
        )

        self.assertEqual(response.status_code, 302)
        mock_call_command.assert_called_once_with(
            "reset_pipeline_state",
            yes=True,
            queue="bulk",
            reset_engine_feedback=True,
        )

    @patch("apps.jobs.views._librarian_state", return_value={"active": {}, "latest": {}})
    @patch("apps.jobs.views._live_librarian_processes", return_value=[])
    @patch("apps.jobs.views.EngineFeatureRequestStore")
    def test_engine_feedback_clear_view_calls_reset_command(
        self,
        mock_store_cls,
        _mock_live,
        _mock_state,
    ):
        mock_store = mock_store_cls.return_value
        response = self.client.post("/jobs/engine-feedback/clear", data={})

        self.assertEqual(response.status_code, 302)
        mock_store.reset.assert_called_once_with()

    @patch(
        "apps.jobs.views._librarian_state",
        return_value={"active": {"running": True, "run_id": "librarian_live"}, "latest": {}},
    )
    @patch("apps.jobs.views._live_librarian_processes", return_value=[])
    @patch("apps.jobs.views.EngineFeatureRequestStore")
    def test_engine_feedback_clear_view_rejects_when_librarian_running(
        self,
        mock_store_cls,
        _mock_live,
        _mock_state,
    ):
        response = self.client.post("/jobs/engine-feedback/clear", data={})

        self.assertEqual(response.status_code, 302)
        mock_store_cls.assert_not_called()

    @patch(
        "apps.jobs.views._librarian_state",
        return_value={"active": {"running": True, "run_id": "librarian_live"}, "latest": {}},
    )
    @patch("apps.jobs.views._live_librarian_processes", return_value=[])
    @patch("apps.jobs.views.call_command")
    def test_pipeline_fresh_start_view_rejects_when_librarian_is_running(
        self,
        mock_call_command,
        _mock_live,
        _mock_state,
    ):
        response = self.client.post(
            "/jobs/fresh-start",
            data={"queue_scope": "bulk"},
        )

        self.assertEqual(response.status_code, 302)
        mock_call_command.assert_not_called()

    @patch("apps.jobs.views._librarian_state", return_value={"active": {}, "latest": {}})
    @patch(
        "apps.jobs.views._live_librarian_processes",
        return_value=[{"pid": 59312, "run_id": "librarian_orphan"}],
    )
    @patch("apps.jobs.views.call_command")
    def test_pipeline_fresh_start_view_rejects_when_orphan_librarian_process_exists(
        self,
        mock_call_command,
        _mock_live,
        _mock_state,
    ):
        response = self.client.post(
            "/jobs/fresh-start",
            data={"queue_scope": "bulk"},
        )

        self.assertEqual(response.status_code, 302)
        mock_call_command.assert_not_called()

    def test_librarian_status_view_overlays_live_cycle_and_render_attempt(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status=JobStatus.RUNNING,
            next_stage=StageName.VERIFY,
            queue="bulk",
        )
        rendered_attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status=AttemptStatus.NEEDS_REVIEW,
            stage=StageName.VERIFY,
            started_at=datetime.now(timezone.utc),
        )
        rendered_pdf = (
            Path(settings.BASE_DIR)
            / "runtime"
            / "artifacts"
            / "jobs"
            / str(job.id)
            / "attempts"
            / "1"
            / "verify"
            / "verify.output.pdf"
        )
        rendered_pdf.parent.mkdir(parents=True, exist_ok=True)
        rendered_pdf.write_bytes(b"%PDF-1.4\n% rendered\n")
        Artifact.objects.create(
            attempt=rendered_attempt,
            kind="pdf",
            stage=StageName.VERIFY,
            path=str(rendered_pdf),
            sha256="d" * 64,
            bytes=rendered_pdf.stat().st_size,
            mime="application/pdf",
        )
        current_attempt = Attempt.objects.create(
            job=job,
            attempt_number=3,
            status=AttemptStatus.RUNNING,
            stage=StageName.REVIEW,
            started_at=datetime.now(timezone.utc),
        )
        job.current_attempt = current_attempt
        job.save(update_fields=["current_attempt", "updated_at"])
        Task.objects.create(
            attempt=current_attempt,
            name="codex_librarian_authoring",
            stage=StageName.REVIEW,
            status=TaskStatus.RUNNING,
            idempotency_key="status-live",
            retry_count=1,
            max_retries=3,
            started_at=datetime.now(timezone.utc),
        )

        runs_root = Path(settings.BASE_DIR) / "runtime" / "librarian_runs"
        runs_root.mkdir(parents=True, exist_ok=True)
        run_id = "librarian_status_overlay"
        status_path = runs_root / f"{run_id}.status.json"
        metadata_path = runs_root / f"{run_id}.json"
        active_path = runs_root / "active.json"
        status_path.write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "state": "running",
                    "current_job_id": str(job.id),
                    "current_attempt_id": "stale-attempt-id",
                    "current_attempt_number": 1,
                    "phase": "iteration.start",
                },
                ensure_ascii=True,
            )
            + "\n",
            encoding="utf-8",
        )
        metadata = {
            "run_id": run_id,
            "pid": os.getpid(),
            "status_path": str(status_path),
            "report_path": str(runs_root / f"{run_id}.report.json"),
            "stdout_path": str(runs_root / f"{run_id}.out.log"),
            "stderr_path": str(runs_root / f"{run_id}.err.log"),
            "queue": "bulk",
        }
        metadata_path.write_text(json.dumps(metadata, ensure_ascii=True) + "\n", encoding="utf-8")
        active_path.write_text(json.dumps(metadata, ensure_ascii=True) + "\n", encoding="utf-8")

        resp = self.client.get("/jobs/librarian/status")
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        progress = ((payload.get("target") or {}).get("progress") or {})
        self.assertEqual(progress.get("current_attempt_id"), str(current_attempt.id))
        self.assertEqual(progress.get("current_attempt_number"), 3)
        self.assertEqual(progress.get("current_cycle_number"), 3)
        self.assertEqual(progress.get("current_render_attempt_number"), 2)
        self.assertEqual(progress.get("current_attempt_kind"), "cycle")
        self.assertEqual(progress.get("current_attempt_label"), "Cycle #3")
        self.assertEqual(
            (progress.get("current_tasks") or [{}])[-1].get("name"),
            "codex_librarian_authoring",
        )

    def test_job_detail_shows_review_artifact_download_links(self):
        job = Job.objects.create(source_uri="file:///tmp/source.pdf", status="running")
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="running",
            stage=StageName.REVIEW,
        )
        artifact_root = (
            Path(settings.BASE_DIR)
            / "runtime"
            / "artifacts"
            / "jobs"
            / str(job.id)
            / "attempts"
            / "1"
            / "review"
        )
        artifact_root.mkdir(parents=True, exist_ok=True)
        artifact_path = artifact_root / "review.decision.sample.json"
        artifact_path.write_text(
            '{"schema":"org.the_librarian.review_decision.v1"}\n',
            encoding="utf-8",
        )
        artifact = Artifact.objects.create(
            attempt=attempt,
            kind="json",
            stage=StageName.REVIEW,
            path=str(artifact_path),
            sha256="c" * 64,
            bytes=artifact_path.stat().st_size,
            mime="application/json",
            schema_id="org.the_librarian.review_decision.v1",
        )

        resp = self.client.get(f"/jobs/{job.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, f"/api/artifacts/{artifact.id}/download")

    def test_job_detail_shows_runtime_debug_paths_when_artifacts_not_persisted_yet(self):
        job = Job.objects.create(source_uri="file:///tmp/source.pdf", status="running")
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status=AttemptStatus.RUNNING,
            stage=StageName.REVIEW,
        )
        runtime_root = _attempt_runtime_dir(job, attempt)
        debug_dir = runtime_root / "librarian.authoring.codex_debug.retry_1"
        debug_dir.mkdir(parents=True, exist_ok=True)
        invocation_path = debug_dir / "codex.invocation.json"
        invocation_path.write_text('{"status":"running"}\n', encoding="utf-8")
        report_debug_path = runtime_root / "report.exec.iteration_1.json"
        report_debug_path.parent.mkdir(parents=True, exist_ok=True)
        report_debug_path.write_text('{"status":"compile_failed"}\n', encoding="utf-8")
        _ensure_attempt_manifest(job=job, attempt=attempt)
        _register_attempt_manifest_runtime_paths(
            job=job,
            attempt=attempt,
            records=[
                {
                    "path": str(debug_dir),
                    "kind": "dir",
                    "scope": "attempt",
                    "label": "model_debug_retry_1_dir",
                },
                {
                    "path": str(invocation_path),
                    "kind": "file",
                    "scope": "attempt",
                    "label": "model_debug_retry_1_invocation_manifest_path",
                },
                {
                    "path": str(report_debug_path),
                    "kind": "file",
                    "scope": "attempt",
                    "label": "report_materialization_retry_1_execution_report_path",
                },
            ],
        )

        resp = self.client.get(f"/jobs/{job.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Model Debug Runtime Paths (2)")
        self.assertContains(resp, "Report Execution Runtime Paths (1)")
        self.assertContains(resp, str(invocation_path))
        self.assertContains(resp, str(report_debug_path))

    def test_queue_shows_review_package_download_link(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="needs_review",
            next_stage="verify",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="needs_review",
            stage=StageName.REVIEW,
        )
        job.current_attempt = attempt
        job.save(update_fields=["current_attempt", "updated_at"])

        artifact_root = (
            Path(settings.BASE_DIR)
            / "runtime"
            / "artifacts"
            / "jobs"
            / str(job.id)
            / "attempts"
            / "1"
            / "review"
        )
        artifact_root.mkdir(parents=True, exist_ok=True)
        package_path = artifact_root / "review.package.sample.json"
        package_path.write_text(
            '{"schema":"org.the_librarian.review_package.v1"}\n',
            encoding="utf-8",
        )
        package_artifact = Artifact.objects.create(
            attempt=attempt,
            kind="json",
            stage=StageName.REVIEW,
            path=str(package_path),
            sha256="d" * 64,
            bytes=package_path.stat().st_size,
            mime="application/json",
            schema_id="org.the_librarian.review_package.v1",
        )

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(
            resp, f"/api/artifacts/{package_artifact.id}/download"
        )

    def test_queue_shows_output_pdf_download_link(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="running",
            next_stage="verify",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="running",
            stage=StageName.VERIFY,
        )
        job.current_attempt = attempt
        job.save(update_fields=["current_attempt", "updated_at"])

        artifact_root = (
            Path(settings.BASE_DIR)
            / "runtime"
            / "artifacts"
            / "jobs"
            / str(job.id)
            / "attempts"
            / "1"
            / "verify"
        )
        artifact_root.mkdir(parents=True, exist_ok=True)
        output_pdf_path = artifact_root / "verify.output.pdf"
        output_pdf_path.write_bytes(b"%PDF-1.4\n% output pdf\n")
        pdf_artifact = Artifact.objects.create(
            attempt=attempt,
            kind="document",
            stage=StageName.VERIFY,
            path=str(output_pdf_path),
            sha256="f" * 64,
            bytes=output_pdf_path.stat().st_size,
            mime="application/pdf",
            schema_id="",
        )

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, f"/api/artifacts/{pdf_artifact.id}/download")

    @patch(
        "apps.jobs.views._showcase_example_context",
        return_value={
            "exists": True,
            "title": "Showcase Example",
            "subtitle": "Manual parity-corrected poster render using the same Fullbleed accessibility authoring stack.",
            "source_label": "Source poster",
            "output_label": "Corrected Fullbleed output",
            "source_image_data_url": "data:image/png;base64,AAAA",
            "output_image_data_url": "data:image/png;base64,BBBB",
            "pdf_uri": "file:///tmp/showcase.pdf",
            "report_uri": "file:///tmp/report.py",
            "html_uri": "file:///tmp/showcase.html",
            "report_path": "C:\\tmp\\report.py",
            "pdf_path": "C:\\tmp\\showcase.pdf",
        },
    )
    def test_queue_shows_showcase_panel(self, _mock_showcase):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Showcase Example")
        self.assertContains(resp, "Source poster")
        self.assertContains(resp, "Corrected Fullbleed output")
        self.assertContains(resp, "file:///tmp/showcase.pdf")
        self.assertContains(resp, "data:image/png;base64,AAAA")

    def test_queue_shows_current_attempt_manifest_summary(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="running",
            next_stage="verify",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="running",
            stage=StageName.REVIEW,
        )
        job.current_attempt = attempt
        job.save(update_fields=["current_attempt", "updated_at"])
        manifest_path = _ensure_attempt_manifest(job=job, attempt=attempt)
        payload = _read_attempt_manifest(manifest_path)
        payload["artifacts"] = [
            {"artifact_id": "a1"},
            {"artifact_id": "a2"},
        ]
        payload["runtime_paths"] = [{"path": "C:/tmp/runtime/example.json"}]
        payload["stage_summaries"] = {
            "analysis": {"status": "succeeded"},
            "verify": {"status": "running"},
        }
        manifest_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "a=2")
        self.assertContains(resp, "r=1")
        self.assertContains(resp, "s=2")
        self.assertContains(resp, "analysis, verify")
        self.assertContains(resp, str(manifest_path))

    def test_queue_labels_pre_render_current_attempt_as_cycle(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="running",
            next_stage="verify",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=4,
            status="running",
            stage=StageName.REVIEW,
        )
        job.current_attempt = attempt
        job.save(update_fields=["current_attempt", "updated_at"])

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Cycle #4")
        self.assertContains(resp, "pre-render")

    def test_queue_labels_rendered_current_attempt_as_attempt(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="running",
            next_stage="publish",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=4,
            status="succeeded",
            stage=StageName.VERIFY,
        )
        job.current_attempt = attempt
        job.save(update_fields=["current_attempt", "updated_at"])
        output_pdf_path = Path(settings.BASE_DIR) / "runtime" / "artifacts" / "queue.rendered.current.pdf"
        output_pdf_path.parent.mkdir(parents=True, exist_ok=True)
        output_pdf_path.write_bytes(b"%PDF-1.4\n% rendered current attempt\n")
        Artifact.objects.create(
            attempt=attempt,
            kind="pdf",
            stage=StageName.VERIFY,
            path=str(output_pdf_path),
            sha256="a" * 64,
            bytes=output_pdf_path.stat().st_size,
            mime="application/pdf",
            schema_id="",
        )

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Attempt #1")
        self.assertContains(resp, "rendered")

    def test_queue_shows_latest_authoring_error(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="running",
            next_stage="verify",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="running",
            stage=StageName.REVIEW,
        )
        AuditEvent.objects.create(
            event_name="librarian.authoring.report_authoring_missing",
            job=job,
            attempt=attempt,
            status=TaskStatus.RUNNING,
            severity="warn",
            payload={
                "materialization_error": "report.py exited 1: ModuleNotFoundError: No module named 'components'",
            },
        )

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "ModuleNotFoundError")

    def test_queue_shows_latest_blocker_reason_codes(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="needs_review",
            next_stage="verify",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="needs_review",
            stage=StageName.REVIEW,
        )
        job.current_attempt = attempt
        job.save(update_fields=["current_attempt", "updated_at"])
        AuditEvent.objects.create(
            event_name="librarian.inspection",
            job=job,
            attempt=attempt,
            status=TaskStatus.RUNNING,
            severity="info",
            payload={
                "phase": "post_iteration",
                "ready": False,
                "reason_codes": [
                    "quality_gate_not_passed",
                    "cav_missing",
                ],
            },
        )

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "quality_gate_not_passed")
        self.assertContains(resp, "cav_missing")

    def test_queue_hides_stale_authoring_error_while_current_attempt_runs_clean(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="running",
            next_stage="verify",
        )
        prior_attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="failed",
            stage=StageName.REVIEW,
        )
        current_attempt = Attempt.objects.create(
            job=job,
            attempt_number=2,
            status="running",
            stage=StageName.REVIEW,
        )
        job.current_attempt = current_attempt
        job.save(update_fields=["current_attempt", "updated_at"])
        AuditEvent.objects.create(
            event_name="librarian.authoring.report_authoring_missing",
            job=job,
            attempt=prior_attempt,
            status=TaskStatus.FAILED,
            severity="warn",
            payload={
                "materialization_error": "report.py exited 1: stale historical failure",
            },
        )

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "stale historical failure")

    def test_queue_filter_status_limits_results(self):
        needs_review_job = Job.objects.create(
            source_uri="file:///tmp/needs_review.pdf",
            status="needs_review",
            next_stage="verify",
        )
        succeeded_job = Job.objects.create(
            source_uri="file:///tmp/succeeded.pdf",
            status="succeeded",
            next_stage="publish",
        )

        resp = self.client.get("/?status=needs_review")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, str(needs_review_job.id))
        self.assertNotContains(resp, str(succeeded_job.id))

    def test_queue_filter_has_review_package_limits_results(self):
        with_package = Job.objects.create(
            source_uri="file:///tmp/with_package.pdf",
            status="needs_review",
            next_stage="verify",
        )
        without_package = Job.objects.create(
            source_uri="file:///tmp/without_package.pdf",
            status="needs_review",
            next_stage="verify",
        )

        attempt = Attempt.objects.create(
            job=with_package,
            attempt_number=1,
            status="needs_review",
            stage=StageName.REVIEW,
        )
        Artifact.objects.create(
            attempt=attempt,
            kind="json",
            stage=StageName.REVIEW,
            path="runtime/artifacts/jobs/sample/review.package.sample.json",
            sha256="e" * 64,
            bytes=128,
            mime="application/json",
            schema_id="org.the_librarian.review_package.v1",
        )

        resp_has = self.client.get("/?has_review_package=1")
        self.assertEqual(resp_has.status_code, 200)
        self.assertContains(resp_has, str(with_package.id))
        self.assertNotContains(resp_has, str(without_package.id))

        resp_missing = self.client.get("/?has_review_package=0")
        self.assertEqual(resp_missing.status_code, 200)
        self.assertContains(resp_missing, str(without_package.id))
        self.assertNotContains(resp_missing, str(with_package.id))

    def test_job_detail_shows_attempt_manifest_summary(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="running",
            next_stage="verify",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="running",
            stage=StageName.REVIEW,
        )
        job.current_attempt = attempt
        job.best_attempt = attempt
        job.save(update_fields=["current_attempt", "best_attempt", "updated_at"])
        manifest_path = _ensure_attempt_manifest(job=job, attempt=attempt)
        payload = _read_attempt_manifest(manifest_path)
        payload["artifacts"] = [{"artifact_id": "a1"}]
        payload["runtime_paths"] = [
            {"path": "C:/tmp/runtime/example.json"},
            {"path": "C:/tmp/runtime/output"},
        ]
        payload["stage_summaries"] = {
            "analysis": {"status": "succeeded"},
            "review": {"status": "running"},
        }
        manifest_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

        resp = self.client.get(f"/jobs/{job.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, str(manifest_path))
        self.assertContains(resp, "a=1")
        self.assertContains(resp, "r=2")
        self.assertContains(resp, "s=2")
        self.assertContains(resp, "analysis, review")

    def test_job_detail_labels_attempts_and_cycles_separately(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="running",
            next_stage="verify",
        )
        rendered_attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="succeeded",
            stage=StageName.VERIFY,
        )
        pre_render_cycle = Attempt.objects.create(
            job=job,
            attempt_number=2,
            status="failed",
            stage=StageName.REVIEW,
        )
        output_pdf_path = Path(settings.BASE_DIR) / "runtime" / "artifacts" / "job-detail.rendered.pdf"
        output_pdf_path.parent.mkdir(parents=True, exist_ok=True)
        output_pdf_path.write_bytes(b"%PDF-1.4\n% rendered attempt\n")
        Artifact.objects.create(
            attempt=rendered_attempt,
            kind="pdf",
            stage=StageName.VERIFY,
            path=str(output_pdf_path),
            sha256="b" * 64,
            bytes=output_pdf_path.stat().st_size,
            mime="application/pdf",
            schema_id="",
        )

        resp = self.client.get(f"/jobs/{job.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Attempt #1")
        self.assertContains(resp, "Cycle #2")
        self.assertContains(resp, "pre-render")

    def test_job_detail_shows_engine_observability_section(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="running",
            next_stage="verify",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="running",
            stage=StageName.VERIFY,
        )
        job.current_attempt = attempt
        job.best_attempt = attempt
        job.save(update_fields=["current_attempt", "best_attempt", "updated_at"])

        artifact_root = (
            Path(settings.BASE_DIR)
            / "runtime"
            / "artifacts"
            / "jobs"
            / str(job.id)
            / "attempts"
            / "1"
            / "verify"
        )
        artifact_root.mkdir(parents=True, exist_ok=True)

        output_pdf = artifact_root / "verify.output.pdf"
        output_pdf.write_bytes(b"%PDF-1.4\n% output pdf\n")
        output_pdf_artifact = Artifact.objects.create(
            attempt=attempt,
            kind="pdf",
            stage=StageName.VERIFY,
            path=str(output_pdf),
            sha256="1" * 64,
            bytes=output_pdf.stat().st_size,
            mime="application/pdf",
            schema_id="",
        )
        page_png = artifact_root / "verify.output_page1.png"
        page_png.write_bytes(b"\x89PNG\r\n\x1a\n")
        page_png_artifact = Artifact.objects.create(
            attempt=attempt,
            kind="image",
            stage=StageName.VERIFY,
            path=str(page_png),
            sha256="2" * 64,
            bytes=page_png.stat().st_size,
            mime="image/png",
            schema_id="",
        )
        a11y_json = artifact_root / "verify.output.verify.a11y_verify_engine.json"
        a11y_json.write_text('{"ok": true}\n', encoding="utf-8")
        a11y_artifact = Artifact.objects.create(
            attempt=attempt,
            kind="json",
            stage=StageName.VERIFY,
            path=str(a11y_json),
            sha256="3" * 64,
            bytes=a11y_json.stat().st_size,
            mime="application/json",
            schema_id="fullbleed.a11y.verify.v1",
        )
        perf_json = artifact_root / "verify.output.verify.perf.json"
        perf_json.write_text('{"ok": true}\n', encoding="utf-8")
        perf_artifact = Artifact.objects.create(
            attempt=attempt,
            kind="json",
            stage=StageName.VERIFY,
            path=str(perf_json),
            sha256="4" * 64,
            bytes=perf_json.stat().st_size,
            mime="application/json",
            schema_id="",
        )

        manifest_path = _ensure_attempt_manifest(job=job, attempt=attempt)
        payload = _read_attempt_manifest(manifest_path)
        payload["runtime_paths"] = [
            {
                "label": "verify_output_pdf",
                "path": str(output_pdf),
                "kind": "file",
                "exists": True,
            },
            {
                "label": "verify_image_dir",
                "path": str(artifact_root),
                "kind": "dir",
                "exists": True,
            },
        ]
        manifest_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

        resp = self.client.get(f"/jobs/{job.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Engine Observability")
        self.assertContains(resp, "available to librarian")
        self.assertContains(resp, f"/api/artifacts/{output_pdf_artifact.id}/download")
        self.assertContains(resp, f"/api/artifacts/{page_png_artifact.id}/download")
        self.assertContains(resp, f"/api/artifacts/{a11y_artifact.id}/download")
        self.assertContains(resp, f"/api/artifacts/{perf_artifact.id}/download")
        self.assertContains(resp, "verify_output_pdf")
        self.assertContains(resp, "verify_image_dir")

    def test_job_detail_shows_review_inputs_when_verify_not_reached(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="running",
            next_stage="verify",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="failed",
            stage=StageName.REVIEW,
        )
        job.current_attempt = attempt
        job.best_attempt = attempt
        job.save(update_fields=["current_attempt", "best_attempt", "updated_at"])

        artifact_root = (
            Path(settings.BASE_DIR)
            / "runtime"
            / "artifacts"
            / "jobs"
            / str(job.id)
            / "attempts"
            / "1"
            / "review"
        )
        artifact_root.mkdir(parents=True, exist_ok=True)

        source_page = artifact_root / "source_page_1.png"
        source_page.write_bytes(b"\x89PNG\r\n\x1a\n")
        source_page_artifact = Artifact.objects.create(
            attempt=attempt,
            kind="image",
            stage=StageName.REVIEW,
            path=str(source_page),
            sha256="5" * 64,
            bytes=source_page.stat().st_size,
            mime="image/png",
            schema_id="",
        )
        blueprint_page = artifact_root / "visual_blueprint_page_1.png"
        blueprint_page.write_bytes(b"\x89PNG\r\n\x1a\n")
        blueprint_page_artifact = Artifact.objects.create(
            attempt=attempt,
            kind="image",
            stage=StageName.REVIEW,
            path=str(blueprint_page),
            sha256="6" * 64,
            bytes=blueprint_page.stat().st_size,
            mime="image/png",
            schema_id="",
        )
        visual_map = artifact_root / "document.visual_map.json"
        visual_map.write_text('{"schema":"org.the_librarian.visual_blueprint.v1"}\n', encoding="utf-8")
        visual_map_artifact = Artifact.objects.create(
            attempt=attempt,
            kind="json",
            stage=StageName.REVIEW,
            path=str(visual_map),
            sha256="7" * 64,
            bytes=visual_map.stat().st_size,
            mime="application/json",
            schema_id="org.the_librarian.visual_blueprint.v1",
        )
        codex_prompt = artifact_root / "codex.prompt.txt"
        codex_prompt.write_text("prompt text\n", encoding="utf-8")
        codex_prompt_artifact = Artifact.objects.create(
            attempt=attempt,
            kind="other",
            stage=StageName.REVIEW,
            path=str(codex_prompt),
            sha256="8" * 64,
            bytes=codex_prompt.stat().st_size,
            mime="text/plain",
            schema_id="",
            metadata={
                "artifact_group": "model_debug",
                "artifact_label": "Codex Prompt",
            },
        )
        report_exec = artifact_root / "report.exec.iteration_1.json"
        report_exec.write_text('{"status":"compile_failed"}\n', encoding="utf-8")
        report_exec_artifact = Artifact.objects.create(
            attempt=attempt,
            kind="json",
            stage=StageName.REVIEW,
            path=str(report_exec),
            sha256="9" * 64,
            bytes=report_exec.stat().st_size,
            mime="application/json",
            schema_id="",
            metadata={
                "artifact_group": "report_materialization_debug",
                "artifact_label": "Report Execution",
            },
        )
        scaffold_attempt_dir = (
            Path(settings.BASE_DIR)
            / "runtime"
            / "scaffold_library"
            / "reports"
            / f"job_{job.id}"
            / "attempts"
            / "attempt_1"
        )
        (scaffold_attempt_dir / "components").mkdir(parents=True, exist_ok=True)
        (scaffold_attempt_dir / "styles").mkdir(parents=True, exist_ok=True)
        (scaffold_attempt_dir / "output").mkdir(parents=True, exist_ok=True)
        (scaffold_attempt_dir / "report.py").write_text("print('report')\n", encoding="utf-8")
        (scaffold_attempt_dir / "components" / "doc_parts.py").write_text(
            "def render() -> str:\n    return 'ok'\n",
            encoding="utf-8",
        )
        (scaffold_attempt_dir / "styles" / "doc_styles.py").write_text(
            "def build_css() -> str:\n    return ''\n",
            encoding="utf-8",
        )
        (scaffold_attempt_dir / "output" / "report.run.json").write_text(
            '{"ok": true}\n',
            encoding="utf-8",
        )

        manifest_path = _ensure_attempt_manifest(job=job, attempt=attempt)
        payload = _read_attempt_manifest(manifest_path)
        payload["stage_summaries"] = {
            "analysis": {"status": "passed"},
        }
        payload["runtime_paths"] = [
            {
                "label": "verify_output_pdf",
                "path": str(Path(settings.BASE_DIR) / "runtime" / "jobs" / "job_fake" / "attempt_1" / "verify.output.pdf"),
                "kind": "file",
                "exists": False,
            },
            {
                "label": "scaffold_job_attempt_dir",
                "path": str(scaffold_attempt_dir),
                "kind": "dir",
                "exists": True,
            },
        ]
        manifest_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

        resp = self.client.get(f"/jobs/{job.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "review inputs available")
        self.assertContains(resp, "verify_not_reached")
        self.assertContains(resp, "Verify Stage:")
        self.assertContains(resp, "not reached")
        self.assertContains(resp, "Review Inputs For Librarian")
        self.assertContains(resp, "Librarian Introspection")
        self.assertContains(resp, f"/api/artifacts/{codex_prompt_artifact.id}/download")
        self.assertContains(resp, f"/api/artifacts/{report_exec_artifact.id}/download")
        self.assertContains(resp, "Authoring Workspace")
        self.assertContains(resp, str(scaffold_attempt_dir / "report.py"))
        self.assertContains(resp, str(scaffold_attempt_dir / "components" / "doc_parts.py"))
        self.assertContains(resp, str(scaffold_attempt_dir / "styles" / "doc_styles.py"))
        self.assertContains(resp, str(scaffold_attempt_dir / "output" / "report.run.json"))
        self.assertContains(resp, f"/api/artifacts/{source_page_artifact.id}/download")
        self.assertContains(resp, f"/api/artifacts/{blueprint_page_artifact.id}/download")
        self.assertContains(resp, f"/api/artifacts/{visual_map_artifact.id}/download")
        self.assertContains(resp, "review_inputs=5")


class RunnerContractTests(TestCase):
    @patch("apps.runner.fullbleed_runner.subprocess.run")
    def test_runner_places_json_only_before_subcommand(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"schema":"fullbleed.verify_result.v1","ok":true}',
            stderr="",
        )
        runner = FullbleedRunner(binary="fullbleed")
        runner.run(
            subcommand=["verify", "--html", "in.html"],
            stage="verify",
            expected_schema="fullbleed.verify_result.v1",
            require_ok=True,
        )
        called_cmd = mock_run.call_args.args[0]
        self.assertEqual(called_cmd[0], "fullbleed")
        self.assertEqual(called_cmd[1], "--json-only")
        self.assertEqual(called_cmd[2], "verify")

    @patch("apps.runner.fullbleed_runner.subprocess.run")
    def test_runner_parses_json_from_stderr_when_stdout_empty(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="",
            stderr='{"schema":"fullbleed.verify_result.v1","ok":true}',
        )
        runner = FullbleedRunner(binary="fullbleed")
        result = runner.run(
            subcommand=["verify", "--html", "in.html"],
            stage="verify",
            expected_schema="fullbleed.verify_result.v1",
            require_ok=True,
        )
        self.assertTrue(result.payload["ok"])


class ClaudeRunnerTransportTests(TestCase):
    @patch("apps.runner.claude_runner.subprocess.run")
    def test_claude_runner_cli_transport_parses_json_stdout(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=["claude", "-p", "prompt"],
            returncode=0,
            stdout=(
                '{"summary":"plan","priority_actions":["verify"],'
                '"risk_flags":[],"next_stage_recommendation":"verify","confidence":0.82}'
            ),
            stderr="",
        )
        runner = ClaudeOrchestratorRunner(
            model="claude-test",
            transport="cli",
            cli_binary="claude",
        )
        result = runner.run(
            context={"job_id": "job-1"},
            stage="orchestration",
        )
        self.assertEqual(result.model, "claude-test")
        self.assertEqual(result.payload["summary"], "plan")
        self.assertEqual(result.payload["next_stage_recommendation"], "verify")
        called_cmd = mock_run.call_args_list[0].args[0]
        self.assertIn("--model", called_cmd)
        self.assertIn("claude-test", called_cmd)
        self.assertIn("--permission-mode", called_cmd)
        self.assertIn("bypassPermissions", called_cmd)
        self.assertIn("--effort", called_cmd)

    @patch("apps.runner.claude_runner.subprocess.run")
    def test_claude_runner_cli_transport_spotcheck_disables_tools(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=["claude", "-p", "prompt"],
            returncode=0,
            stdout='{"summary":"ok","verdict":"pass","confidence":0.9,"checks":[]}',
            stderr="",
        )
        runner = ClaudeOrchestratorRunner(
            model="claude-test",
            transport="cli",
            cli_binary="claude",
        )
        runner.run(
            context={"job_id": "job-1", "orchestrator_mode": "text_and_look_spotcheck"},
            stage="orchestration",
        )
        called_cmd = mock_run.call_args_list[0].args[0]
        self.assertIn("--tools", called_cmd)

    @patch("apps.runner.claude_runner.subprocess.run")
    def test_claude_runner_cli_transport_missing_binary_raises(self, mock_run):
        mock_run.side_effect = FileNotFoundError("not found")
        runner = ClaudeOrchestratorRunner(
            model="claude-test",
            transport="cli",
            cli_binary="claude",
        )
        with self.assertRaises(ClaudeRunnerError):
            runner.run(
                context={"job_id": "job-1"},
                stage="orchestration",
            )

    @patch("apps.runner.claude_runner.subprocess.run")
    def test_claude_runner_cli_timeout_emits_retryable_timeout_error(self, mock_run):
        mock_run.side_effect = subprocess.TimeoutExpired(cmd=["claude"], timeout=5)
        emitted_events: list[dict[str, object]] = []

        class _Emitter:
            def emit(self, **kwargs):
                emitted_events.append(kwargs)

        runner = ClaudeOrchestratorRunner(
            model="claude-test",
            transport="cli",
            cli_binary="claude",
            emitter=_Emitter(),
        )
        with self.assertRaises(ClaudeRunnerError):
            runner.run(
                context={"job_id": "job-1"},
                stage="orchestration",
            )

        failure_events = [
            event for event in emitted_events if event.get("event_name") == "task.failed"
        ]
        self.assertTrue(failure_events)
        error_obj = failure_events[-1].get("error")
        self.assertIsInstance(error_obj, dict)
        self.assertEqual(error_obj.get("code"), "CLAUDE_INVOCATION_TIMEOUT")
        self.assertTrue(error_obj.get("retryable"))

    @patch("apps.runner.claude_runner.subprocess.run")
    def test_claude_runner_cli_transport_reports_auth_hint_when_logged_out(
        self, mock_run
    ):
        mock_run.side_effect = [
            subprocess.CompletedProcess(
                args=["claude", "-p", "prompt"],
                returncode=1,
                stdout="",
                stderr="",
            ),
            subprocess.CompletedProcess(
                args=["claude", "-p", "prompt"],
                returncode=1,
                stdout="",
                stderr="",
            ),
            subprocess.CompletedProcess(
                args=["claude", "auth", "status"],
                returncode=1,
                stdout='{"loggedIn": false, "authMethod": "none"}',
                stderr="",
            ),
        ]
        runner = ClaudeOrchestratorRunner(
            model="claude-test",
            transport="cli",
            cli_binary="claude",
        )
        with self.assertRaises(ClaudeRunnerError) as ctx:
            runner.run(
                context={"job_id": "job-1"},
                stage="orchestration",
            )
        self.assertIn("claude auth login", str(ctx.exception))

    @patch("apps.runner.claude_runner.shutil.which", return_value=None)
    def test_claude_runner_cmd_cli_falls_back_when_node_unavailable(self, mock_which):
        with tempfile.TemporaryDirectory() as td:
            runner_bin = Path(td)
            cmd_path = runner_bin / "claude.cmd"
            cli_js = (
                runner_bin
                / "node_modules"
                / "@anthropic-ai"
                / "claude-code"
                / "cli.js"
            )
            cli_js.parent.mkdir(parents=True, exist_ok=True)
            cmd_path.write_text("@echo off\n", encoding="utf-8")
            cli_js.write_text("console.log('ok')", encoding="utf-8")

            runner = ClaudeOrchestratorRunner(
                model="claude-test",
                transport="cli",
                cli_binary=str(cmd_path),
            )
            prepared = runner._prepare_cli_subprocess_command([str(cmd_path), "--help"])
            self.assertEqual(prepared[0], str(cmd_path))
            self.assertIn("--help", prepared)


class Phase0CommandTests(TestCase):
    def test_run_phase0_job_skip_fullbleed(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% phase0 test\n")
            call_command(
                "run_phase0_job",
                source_pdf=str(source_pdf),
                skip_fullbleed=True,
            )

        job = Job.objects.order_by("-created_at").first()
        self.assertIsNotNone(job)
        self.assertEqual(job.status, "succeeded")
        self.assertEqual(job.next_stage, "publish")
        self.assertEqual(job.blocked_reason, "")
        attempt = job.attempts.get()
        self.assertEqual(attempt.status, "succeeded")
        self.assertEqual(attempt.stage, "verify")
        self.assertEqual(Artifact.objects.filter(attempt=attempt).count(), 1)
        self.assertTrue(
            AuditEvent.objects.filter(job=job, event_name="analysis.skipped").exists()
        )
        self.assertTrue(
            AuditEvent.objects.filter(job=job, event_name="verify.skipped").exists()
        )

        runtime_root = Path(settings.BASE_DIR) / "runtime"
        event_path = runtime_root / "events" / f"job_{job.id}.ndjson"
        self.assertFalse(event_path.exists())
        shutil.rmtree(runtime_root / "jobs" / f"job_{job.id}", ignore_errors=True)
        shutil.rmtree(
            runtime_root / "artifacts" / "jobs" / str(job.id), ignore_errors=True
        )


class AnalysisStageTests(TestCase):
    @patch("apps.jobs.services.FullbleedRunner.run")
    def test_run_fullbleed_analysis_task_persists_outputs(self, mock_run):
        mock_run.side_effect = [
            FullbleedInvocationResult(
                command=["fullbleed", "--json-only", "inspect", "pdf", "source.pdf"],
                return_code=0,
                payload={
                    "schema": "fullbleed.inspect_pdf.v1",
                    "ok": True,
                    "page_count": 2,
                },
                stdout="",
                stderr="",
                duration_ms=21,
            ),
            FullbleedInvocationResult(
                command=["fullbleed", "--json-only", "capabilities"],
                return_code=0,
                payload={"schema": "fullbleed.capabilities.v1", "commands": ["verify"]},
                stdout="",
                stderr="",
                duration_ms=14,
            ),
            FullbleedInvocationResult(
                command=["fullbleed", "--json-only", "compliance"],
                return_code=0,
                payload={
                    "schema": "fullbleed.compliance.v1",
                    "ok": False,
                    "flags": [{"code": "LIC_MISSING_NOTICE"}],
                },
                stdout="",
                stderr="",
                duration_ms=17,
            ),
        ]

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% analysis test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.INGEST)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")
            result = run_fullbleed_analysis_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_pdf),
                work_dir=work_dir,
                stage=StageName.ANALYSIS,
                artifact_store=store,
            )

        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "running")
        self.assertTrue(result["ok"])
        self.assertFalse(result["compliance"]["ok"])
        self.assertEqual(
            Artifact.objects.filter(attempt=attempt, stage=StageName.ANALYSIS).count(),
            4,
        )
        self.assertEqual(
            Task.objects.filter(attempt=attempt, stage=StageName.ANALYSIS).count(),
            3,
        )
        self.assertTrue(
            AuditEvent.objects.filter(job=job, event_name="stage.completed").exists()
        )

    @patch("apps.jobs.services.FullbleedRunner.run")
    def test_run_fullbleed_analysis_task_retries_then_succeeds(self, mock_run):
        mock_run.side_effect = [
            FullbleedRunnerError("transient inspect failure"),
            FullbleedInvocationResult(
                command=["fullbleed", "--json-only", "inspect", "pdf", "source.pdf"],
                return_code=0,
                payload={
                    "schema": "fullbleed.inspect_pdf.v1",
                    "ok": True,
                    "page_count": 2,
                },
                stdout="",
                stderr="",
                duration_ms=20,
            ),
            FullbleedInvocationResult(
                command=["fullbleed", "--json-only", "capabilities"],
                return_code=0,
                payload={"schema": "fullbleed.capabilities.v1", "commands": ["verify"]},
                stdout="",
                stderr="",
                duration_ms=15,
            ),
            FullbleedInvocationResult(
                command=["fullbleed", "--json-only", "compliance"],
                return_code=0,
                payload={"schema": "fullbleed.compliance.v1", "ok": True, "flags": []},
                stdout="",
                stderr="",
                duration_ms=16,
            ),
        ]

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% analysis retry test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.INGEST)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")
            result = run_fullbleed_analysis_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_pdf),
                work_dir=work_dir,
                stage=StageName.ANALYSIS,
                artifact_store=store,
                max_retries=1,
                backoff_seconds=0.0,
                backoff_multiplier=1.0,
            )

        inspect_task = Task.objects.get(
            attempt=attempt,
            name="fullbleed_inspect_pdf",
            stage=StageName.ANALYSIS,
        )
        self.assertEqual(inspect_task.status, "succeeded")
        self.assertEqual(inspect_task.retry_count, 1)
        self.assertEqual(inspect_task.max_retries, 1)
        self.assertTrue(result["ok"])
        self.assertTrue(
            AuditEvent.objects.filter(job=job, event_name="task.retrying").exists()
        )


class VerifyStageQualityGateTests(TestCase):
    @patch("apps.jobs.services.FullbleedRunner.run")
    def test_run_fullbleed_verify_task_uses_template_overlay_compose_args(
        self, mock_run
    ):
        mock_run.side_effect = [
            FullbleedInvocationResult(
                command=["fullbleed", "--json-only", "verify"],
                return_code=0,
                payload={
                    "schema": "fullbleed.verify_result.v1",
                    "ok": True,
                    "outputs": {
                        "template_compose": {
                            "enabled": True,
                            "templates": 1,
                            "pages_written": 1,
                        }
                    },
                },
                stdout="",
                stderr="",
                duration_ms=100,
            ),
            FullbleedInvocationResult(
                command=["fullbleed", "--json-only", "inspect", "pdf"],
                return_code=0,
                payload={
                    "schema": "fullbleed.inspect_pdf.v1",
                    "ok": True,
                    "page_count": 1,
                },
                stdout="",
                stderr="",
                duration_ms=20,
            ),
        ]

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% verify template overlay source\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.VERIFY)
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            html_path = Path(td) / "overlay.html"
            css_path = Path(td) / "overlay.css"
            html_path.write_text("<!doctype html><html><body><main>x</main></body></html>", encoding="utf-8")
            css_path.write_text("body{font-family:Helvetica,Arial,sans-serif;}", encoding="utf-8")

            binding_path = Path(td) / "binding.json"
            templates_path = Path(td) / "templates.json"
            binding_path.write_text(
                json.dumps(
                    {
                        "default_template_id": "tpl-source",
                        "feature_prefix": "fb.feature.",
                        "by_feature": {"source": "tpl-source"},
                    }
                ),
                encoding="utf-8",
            )
            templates_payload = [{"template_id": "tpl-source", "pdf_path": str(source_pdf)}]
            templates_path.write_text(json.dumps(templates_payload), encoding="utf-8")

            out_pdf = Path(td) / "work" / "verify.output.pdf"
            out_pdf.parent.mkdir(parents=True, exist_ok=True)
            out_pdf.write_bytes(b"%PDF-1.4\n% verify output\n")
            Path(f"{out_pdf}.sha256").write_text("abc123", encoding="utf-8")
            Path(f"{out_pdf}.repro.record.json").write_text(
                '{"schema":"repro.record.v1"}\n',
                encoding="utf-8",
            )

            with patch.dict(
                os.environ,
                {
                    "THE_LIBRARIAN_PRIMARY_RENDER_MODE": "legacy_cli",
                    "THE_LIBRARIAN_TEMPLATE_OVERLAY_ENABLED": "1",
                },
                clear=False,
            ):
                run_fullbleed_verify_task(
                    job=job,
                    attempt=attempt,
                    html_path=str(html_path),
                    css_path=str(css_path),
                    out_pdf_path=str(out_pdf),
                    analysis_payload={
                        "schema": "org.the_librarian.analysis_result.v1",
                        "ok": True,
                        "inspect": {"path": str(source_pdf), "page_count": 1},
                        "authoring": {
                            "template_overlay": {
                                "enabled": True,
                                "template_binding_path": str(binding_path),
                                "templates_json_path": str(templates_path),
                                "templates_inline": json.dumps(templates_payload),
                            }
                        },
                    },
                    stage=StageName.VERIFY,
                    artifact_store=store,
                )

            verify_call = mock_run.call_args_list[0].kwargs
            verify_subcommand = verify_call.get("subcommand") or []

        self.assertIn("--template-binding", verify_subcommand)
        self.assertIn(str(binding_path), verify_subcommand)
        self.assertIn("--templates", verify_subcommand)
        self.assertIn("--emit-compose-plan", verify_subcommand)

    @patch("apps.jobs.services.FullbleedRunner.run")
    def test_run_fullbleed_verify_task_persists_quality_gate_artifact_and_scores(
        self, mock_run
    ):
        mock_run.side_effect = [
            FullbleedInvocationResult(
                command=["fullbleed", "--json-only", "verify"],
                return_code=0,
                payload={
                    "schema": "fullbleed.verify_result.v1",
                    "ok": True,
                    "warnings": [{"code": "FONT_SUBSTITUTION"}],
                    "metrics": {
                        "text_similarity": 0.94,
                        "visual_similarity": 0.96,
                        "warning_count": 1,
                    },
                    "a11y": {"issue_count": 2},
                },
                stdout="",
                stderr="",
                duration_ms=112,
            ),
            FullbleedInvocationResult(
                command=["fullbleed", "--json-only", "inspect", "pdf"],
                return_code=0,
                payload={
                    "schema": "fullbleed.inspect_pdf.v1",
                    "ok": True,
                    "page_count": 1,
                },
                stdout="",
                stderr="",
                duration_ms=20,
            ),
        ]

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% verify quality test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.VERIFY)
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            out_pdf = Path(td) / "work" / "verify.output.pdf"
            out_pdf.parent.mkdir(parents=True, exist_ok=True)
            out_pdf.write_bytes(b"%PDF-1.4\n% verify output\n")
            Path(f"{out_pdf}.sha256").write_text("abc123", encoding="utf-8")
            Path(f"{out_pdf}.repro.record.json").write_text(
                '{"schema":"repro.record.v1"}\n',
                encoding="utf-8",
            )

            payload = run_fullbleed_verify_task(
                job=job,
                attempt=attempt,
                html_path=str(Path(td) / "in.html"),
                css_path=str(Path(td) / "in.css"),
                out_pdf_path=str(out_pdf),
                analysis_payload={
                    "schema": "org.the_librarian.analysis_result.v1",
                    "ok": True,
                    "compliance": {"ok": False, "flags": [{"code": "LIC_NOTICE"}]},
                },
                stage=StageName.VERIFY,
                artifact_store=store,
            )

            attempt.refresh_from_db()
            quality_artifact = Artifact.objects.filter(
                attempt=attempt,
                stage=StageName.VERIFY,
                schema_id="org.the_librarian.quality_gate_report.v1",
            ).first()
            stage_result_artifact = (
                Artifact.objects.filter(
                    attempt=attempt,
                    stage=StageName.VERIFY,
                    schema_id="org.the_librarian.obs.stage_result.v1",
                )
                .order_by("-created_at")
                .first()
            )
            quality_payload = (
                json.loads(Path(quality_artifact.path).read_text(encoding="utf-8"))
                if quality_artifact is not None
                else {}
            )
            stage_result_payload = (
                json.loads(Path(stage_result_artifact.path).read_text(encoding="utf-8"))
                if stage_result_artifact is not None
                else {}
            )
            quality_issue_count = Issue.objects.filter(
                attempt=attempt,
                issue_type="quality_gate",
            ).count()

        self.assertEqual(attempt.status, "succeeded")
        self.assertIsNotNone(attempt.score_total)
        self.assertIsNotNone(attempt.score_parity)
        self.assertIsNotNone(attempt.score_a11y)
        self.assertEqual(payload["_quality_gate_status"], "needs_review")
        self.assertEqual(payload.get("verify_profile"), "preflight")
        self.assertEqual(payload.get("pdf_profile"), "tagged")
        self.assertEqual(payload.get("document_lang"), "en-US")
        self.assertIsInstance(payload.get("observability"), dict)

        self.assertIsNotNone(quality_artifact)
        self.assertEqual(quality_payload["overall_status"], "needs_review")
        self.assertGreaterEqual(quality_payload["summary"]["warn_count"], 1)
        self.assertIsNotNone(stage_result_artifact)
        self.assertEqual(stage_result_payload["status"], "needs_review")
        self.assertGreater(quality_issue_count, 0)

    @patch("apps.jobs.services._collect_fullbleed_accessibility_observability")
    @patch("apps.jobs.services._compute_pdf_text_diff_report")
    @patch("apps.jobs.services.FullbleedRunner.run")
    def test_run_fullbleed_verify_task_persists_accessibility_observability_artifacts(
        self, mock_run, mock_compute_text_diff, mock_collect_accessibility
    ):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% verify accessibility observability\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.VERIFY)
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            html_path = Path(td) / "in.html"
            css_path = Path(td) / "in.css"
            html_path.write_text("<!doctype html><html><body><main>x</main></body></html>", encoding="utf-8")
            css_path.write_text("body{font-family:Helvetica,Arial,sans-serif;}", encoding="utf-8")

            out_pdf = Path(td) / "work" / "verify.output.pdf"
            out_pdf.parent.mkdir(parents=True, exist_ok=True)
            out_pdf.write_bytes(b"%PDF-1.4\n% verify output\n")
            Path(f"{out_pdf}.sha256").write_text("abc123", encoding="utf-8")
            Path(f"{out_pdf}.repro.record.json").write_text(
                '{"schema":"repro.record.v1"}\n',
                encoding="utf-8",
            )

            jit_path = out_pdf.with_suffix(".verify.jit.log")
            jit_path.write_text("jit log", encoding="utf-8")
            image_dir = out_pdf.with_suffix(".verify.images")
            image_dir.mkdir(parents=True, exist_ok=True)
            image_path = image_dir / "verify.output.page001.png"
            image_path.write_bytes(b"\x89PNG\r\n\x1a\n")
            a11y_path = out_pdf.with_suffix(".verify.a11y_verify_engine.json")
            pmr_path = out_pdf.with_suffix(".verify.pmr_engine.json")
            seed_path = out_pdf.with_suffix(".verify.pdf_ua_seed_verify.json")
            a11y_path.write_text(
                json.dumps({"schema": "fullbleed.a11y.verify.v1", "gate": {"ok": False}}),
                encoding="utf-8",
            )
            pmr_path.write_text(
                json.dumps({"schema": "fullbleed.pmr.v1", "rank": {"score": 88.0}, "gate": {"ok": True}}),
                encoding="utf-8",
            )
            seed_path.write_text(
                json.dumps({"schema": "fullbleed.pdf.ua_seed_verify.v1", "gate": {"ok": True}}),
                encoding="utf-8",
            )

            mock_run.side_effect = [
                FullbleedInvocationResult(
                    command=["fullbleed", "--json-only", "verify"],
                    return_code=0,
                    payload={
                        "schema": "fullbleed.verify_result.v1",
                        "ok": True,
                        "outputs": {
                            "jit": str(jit_path),
                            "image": str(image_dir),
                            "image_paths": [str(image_path)],
                        },
                    },
                    stdout="",
                    stderr="",
                    duration_ms=80,
                ),
                FullbleedInvocationResult(
                    command=["fullbleed", "--json-only", "inspect", "pdf"],
                    return_code=0,
                    payload={
                        "schema": "fullbleed.inspect_pdf.v1",
                        "ok": True,
                        "page_count": 1,
                    },
                    stdout="",
                    stderr="",
                    duration_ms=20,
                ),
            ]
            mock_collect_accessibility.return_value = {
                "available": True,
                "warnings": [],
                "paths": {
                    "a11y_verify_engine_path": str(a11y_path),
                    "pmr_engine_path": str(pmr_path),
                    "pdf_ua_seed_verify_path": str(seed_path),
                },
                "a11y_issue_count": 2,
                "a11y_fail_count": 1,
                "a11y_warn_count": 1,
                "a11y_manual_needed_count": 0,
                "a11y_gate_ok": False,
                "pmr_gate_ok": True,
                "pmr_score": 88.0,
                "pdf_ua_seed_ok": True,
            }
            mock_compute_text_diff.return_value = {
                "schema": "org.the_librarian.verify.text_diff.v1",
                "pages_compared": 1,
                "overall_similarity": 0.82,
                "below_threshold_page_count": 1,
                "changed_page_count": 1,
                "pages": [
                    {
                        "page": 1,
                        "similarity": 0.82,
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

            payload = run_fullbleed_verify_task(
                job=job,
                attempt=attempt,
                html_path=str(html_path),
                css_path=str(css_path),
                out_pdf_path=str(out_pdf),
                analysis_payload={"schema": "org.the_librarian.analysis_result.v1", "ok": True},
                stage=StageName.VERIFY,
                artifact_store=store,
                emit_jit=True,
            )

        self.assertTrue(payload["accessibility"]["available"])
        self.assertEqual(payload["a11y"]["issue_count"], 2)
        self.assertEqual(payload["pmr"]["score"], 88.0)
        observability = payload.get("observability") or {}
        self.assertEqual(observability.get("a11y_verify_engine_path"), str(a11y_path))
        self.assertEqual(observability.get("pmr_engine_path"), str(pmr_path))
        self.assertEqual(observability.get("pdf_ua_seed_verify_path"), str(seed_path))
        self.assertTrue(observability.get("verify_jit_supported"))
        self.assertTrue(observability.get("verify_jit_requested"))
        self.assertEqual(observability.get("verify_jit_path"), str(jit_path))
        self.assertEqual(observability.get("verify_image_count"), 1)
        self.assertTrue(str(observability.get("text_diff_json_path") or "").endswith(".text_diff.json"))
        self.assertTrue(str(observability.get("text_diff_markdown_path") or "").endswith(".text_diff.md"))
        self.assertEqual(payload.get("_a11y_issue_count"), 2)
        self.assertEqual(payload.get("_pmr_score"), 88.0)
        self.assertTrue(payload.get("_pdf_ua_seed_ok"))
        self.assertEqual(payload.get("_verify_jit_path"), str(jit_path))
        self.assertTrue(
            Artifact.objects.filter(
                attempt=attempt,
                stage=StageName.VERIFY,
                schema_id="org.the_librarian.verify.text_diff.v1",
            ).exists()
        )
        self.assertTrue(
            Artifact.objects.filter(
                attempt=attempt,
                stage=StageName.VERIFY,
                schema_id="fullbleed.a11y.verify.v1",
            ).exists()
        )
        self.assertTrue(
            Artifact.objects.filter(
                attempt=attempt,
                stage=StageName.VERIFY,
                schema_id="fullbleed.pmr.v1",
            ).exists()
        )


class BestAttemptPromotionTests(TestCase):
    def test_mark_attempt_success_keeps_highest_scored_attempt_as_best(self):
        job = enqueue_job(
            source_uri="file:///tmp/source.pdf",
            source_sha256="",
            priority=100,
            queue="default",
        )
        attempt_one = start_attempt(job, stage=StageName.VERIFY)
        attempt_one.score_total = 91.5
        attempt_one.score_parity = 93.0
        attempt_one.score_a11y = 88.0
        attempt_one.save(
            update_fields=["score_total", "score_parity", "score_a11y", "updated_at"]
        )
        mark_attempt_success(job, attempt_one)

        attempt_two = start_attempt(job, stage=StageName.VERIFY)
        attempt_two.score_total = 82.0
        attempt_two.score_parity = 81.0
        attempt_two.score_a11y = 84.0
        attempt_two.save(
            update_fields=["score_total", "score_parity", "score_a11y", "updated_at"]
        )
        mark_attempt_success(job, attempt_two)

        job.refresh_from_db()
        self.assertEqual(job.best_attempt_id, attempt_one.id)


class WorkerCommandTests(TestCase):
    def test_resolve_local_source_path_handles_file_uri(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% worker uri test\n")
            resolved = resolve_local_source_path(source_pdf.as_uri())
            self.assertEqual(resolved, source_pdf.resolve())

    def test_resolve_local_source_path_handles_windows_absolute_path(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% worker windows path test\n")
            resolved = resolve_local_source_path(str(source_pdf))
            self.assertEqual(resolved, source_pdf.resolve())

    def test_run_worker_processes_queued_job_for_target_queue(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% worker queue test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            call_command(
                "run_worker",
                queue="default",
                once=True,
                skip_fullbleed=True,
                poll_seconds=0,
            )
            job.refresh_from_db()
            self.assertEqual(job.status, "succeeded")
            self.assertEqual(job.attempts.count(), 1)

        runtime_root = Path(settings.BASE_DIR) / "runtime"
        shutil.rmtree(runtime_root / "jobs" / f"job_{job.id}", ignore_errors=True)
        shutil.rmtree(
            runtime_root / "artifacts" / "jobs" / str(job.id), ignore_errors=True
        )

    def test_run_worker_skips_other_queues(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% worker skip queue\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="high",
            )
            call_command(
                "run_worker",
                queue="default",
                once=True,
                skip_fullbleed=True,
                poll_seconds=0,
            )
            job.refresh_from_db()
            self.assertEqual(job.status, "queued")

    @patch("apps.jobs.management.commands.run_worker.claim_next_queued_job")
    def test_run_worker_retries_when_queue_claim_hits_db_lock(self, mock_claim):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% worker lock retry test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )

            state = {"calls": 0}

            def _side_effect(*args, **kwargs):
                if state["calls"] == 0:
                    state["calls"] += 1
                    raise OperationalError("database is locked")
                return job

            mock_claim.side_effect = _side_effect
            call_command(
                "run_worker",
                queue="default",
                once=False,
                max_jobs=1,
                poll_seconds=0,
                skip_fullbleed=True,
            )
        self.assertEqual(mock_claim.call_count, 2)


class StateMachineTests(TestCase):
    def test_start_attempt_closes_stale_running_attempt_and_task(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="running",
            next_stage="analysis",
        )
        stale_attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="running",
            stage=StageName.ANALYSIS,
            started_at=datetime.now(timezone.utc),
        )
        stale_task = Task.objects.create(
            attempt=stale_attempt,
            name="codex_librarian_authoring",
            stage=StageName.REVIEW,
            status=TaskStatus.RUNNING,
            idempotency_key="stale-running-task",
            retry_count=0,
            max_retries=1,
            started_at=datetime.now(timezone.utc),
        )
        job.current_attempt = stale_attempt
        job.save(update_fields=["current_attempt", "updated_at"])

        new_attempt = start_attempt(job, stage=StageName.INGEST)

        stale_attempt.refresh_from_db()
        stale_task.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual(stale_attempt.status, "failed")
        self.assertIsNotNone(stale_attempt.ended_at)
        self.assertEqual(stale_task.status, "failed")
        self.assertIsNotNone(stale_task.ended_at)
        self.assertEqual(job.current_attempt_id, new_attempt.id)
        self.assertEqual(new_attempt.status, "running")
        started_event = AuditEvent.objects.filter(
            job=job,
            attempt=new_attempt,
            event_name="attempt.started",
        ).latest("event_ts")
        self.assertEqual(started_event.payload["stale_attempts_closed"], 1)
        self.assertTrue(
            AuditEvent.objects.filter(
                job=job,
                attempt=stale_attempt,
                event_name="attempt.closed_as_stale",
            ).exists()
        )

    def test_mark_attempt_failed_closes_open_tasks(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="running",
            next_stage="review",
        )
        attempt = Attempt.objects.create(
            job=job,
            attempt_number=1,
            status="running",
            stage=StageName.REVIEW,
            started_at=datetime.now(timezone.utc),
        )
        task = Task.objects.create(
            attempt=attempt,
            name="codex_librarian_authoring",
            stage=StageName.REVIEW,
            status=TaskStatus.RUNNING,
            idempotency_key="attempt-fail-closes-task",
            retry_count=0,
            max_retries=0,
            started_at=datetime.now(timezone.utc),
        )

        mark_attempt_failed(job, attempt, "authoring timeout")

        attempt.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual(attempt.status, "failed")
        self.assertEqual(task.status, "failed")
        self.assertEqual(task.error_message, "authoring timeout")
        self.assertIsNotNone(task.ended_at)

    def test_resume_job_service_requeues_with_checkpoint(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="failed",
            next_stage="verify",
            blocked_reason="verify failed",
        )
        resumed = resume_job(job=job)
        self.assertEqual(resumed.status, "queued")
        self.assertEqual(resumed.next_stage, "verify")
        self.assertEqual(resumed.blocked_reason, "")

    def test_resume_job_command_requeues_job(self):
        job = Job.objects.create(
            source_uri="file:///tmp/source.pdf",
            status="blocked",
            next_stage="analysis",
            blocked_reason="manual hold",
        )
        call_command("resume_job", job_id=str(job.id))
        job.refresh_from_db()
        self.assertEqual(job.status, "queued")
        self.assertEqual(job.next_stage, "analysis")
        self.assertEqual(job.blocked_reason, "")


class AttemptManifestTests(TestCase):
    def test_execute_phase0_attempt_writes_attempt_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            _write_valid_pdf(source_pdf, "attempt manifest test")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )

            summary = execute_phase0_attempt(
                job=job,
                source_path=source_pdf,
                skip_fullbleed=True,
            )

            manifest_path = Path(str(summary.get("attempt_manifest_path") or ""))
            self.assertTrue(manifest_path.exists())
            payload = _read_attempt_manifest(manifest_path)
            self.assertEqual(payload.get("schema"), "org.the_librarian.attempt_manifest.v1")
            self.assertEqual(payload.get("job_id"), str(job.id))
            self.assertEqual(payload.get("current", {}).get("attempt_status"), "succeeded")
            self.assertGreaterEqual(len(payload.get("artifacts") or []), 1)
            runtime_paths = payload.get("runtime_paths") or []
            self.assertTrue(
                any(
                    isinstance(item, dict)
                    and str(item.get("label") or "") in {"attempt_work_dir", "attempt_root"}
                    for item in runtime_paths
                )
            )

            job.refresh_from_db()
            if job.current_attempt is not None:
                cleanup_attempt_runtime_artifacts(
                    job=job,
                    attempt=job.current_attempt,
                    include_job_local=True,
                )

    def test_reset_pipeline_state_cleans_selected_queue_from_manifests_only(self):
        with tempfile.TemporaryDirectory() as td:
            bulk_pdf = Path(td) / "bulk.pdf"
            default_pdf = Path(td) / "default.pdf"
            _write_valid_pdf(bulk_pdf, "bulk reset test")
            _write_valid_pdf(default_pdf, "default reset test")

            bulk_job = enqueue_job(
                source_uri=bulk_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="bulk",
            )
            default_job = enqueue_job(
                source_uri=default_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )

            bulk_summary = execute_phase0_attempt(
                job=bulk_job,
                source_path=bulk_pdf,
                skip_fullbleed=True,
            )
            default_summary = execute_phase0_attempt(
                job=default_job,
                source_path=default_pdf,
                skip_fullbleed=True,
            )

            bulk_attempt = bulk_job.current_attempt
            default_attempt = default_job.current_attempt
            assert bulk_attempt is not None
            assert default_attempt is not None
            bulk_runtime_dir = _attempt_runtime_dir(bulk_job, bulk_attempt)
            default_runtime_dir = _attempt_runtime_dir(default_job, default_attempt)
            bulk_manifest = Path(str(bulk_summary.get("attempt_manifest_path") or ""))
            default_manifest = Path(str(default_summary.get("attempt_manifest_path") or ""))
            bulk_artifact_paths = [
                str(item.get("path") or "")
                for item in (_read_attempt_manifest(bulk_manifest).get("artifacts") or [])
                if isinstance(item, dict)
            ]
            default_artifact_paths = [
                str(item.get("path") or "")
                for item in (_read_attempt_manifest(default_manifest).get("artifacts") or [])
                if isinstance(item, dict)
            ]

            call_command(
                "reset_pipeline_state",
                queue="bulk",
                keep_librarian_memory=True,
                yes=True,
            )

            bulk_job.refresh_from_db()
            default_job.refresh_from_db()
            self.assertEqual(bulk_job.status, "queued")
            self.assertEqual(bulk_job.attempts.count(), 0)
            self.assertEqual(default_job.status, "succeeded")
            self.assertEqual(default_job.attempts.count(), 1)
            self.assertFalse(bulk_runtime_dir.exists())
            self.assertTrue(default_runtime_dir.exists())
            self.assertFalse(any(Path(path).exists() for path in bulk_artifact_paths if path))
            self.assertTrue(all(Path(path).exists() for path in default_artifact_paths if path))

            cleanup_attempt_runtime_artifacts(
                job=default_job,
                attempt=default_attempt,
                include_job_local=True,
            )

class Phase0StateMachineTests(TestCase):
    def test_execute_phase0_attempt_resumes_from_verify_checkpoint(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% checkpoint resume test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            job.next_stage = "verify"
            job.save(update_fields=["next_stage", "updated_at"])

            summary = execute_phase0_attempt(
                job=job,
                source_path=source_pdf,
                skip_fullbleed=True,
            )

        job.refresh_from_db()
        self.assertEqual(job.status, "succeeded")
        self.assertEqual(job.next_stage, "publish")
        self.assertTrue(summary["analysis_ok"])
        self.assertTrue(summary["verify_ok"])

    @patch("apps.jobs.services.run_fullbleed_analysis_task")
    @patch("apps.jobs.services.run_fullbleed_verify_task")
    def test_execute_phase0_attempt_routes_to_needs_review_on_compliance_warn(
        self, mock_verify, mock_analysis
    ):
        mock_analysis.return_value = {
            "schema": "org.the_librarian.analysis_result.v1",
            "ok": True,
            "compliance": {"ok": False, "flags": [{"code": "LIC_MISSING_NOTICE"}]},
        }
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% review gating test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            summary = execute_phase0_attempt(
                job=job,
                source_path=source_pdf,
                compliance_warn_needs_review=True,
            )

        job.refresh_from_db()
        self.assertEqual(job.status, "needs_review")
        self.assertEqual(job.next_stage, "verify")
        self.assertIn("Compliance returned ok=false", job.blocked_reason)
        self.assertTrue(summary["review_required"])
        self.assertEqual(summary["job_status"], "needs_review")
        self.assertFalse(summary["verify_ok"])
        mock_verify.assert_not_called()

    @patch("apps.jobs.services.run_claude_orchestrator_task")
    @patch("apps.jobs.services.run_fullbleed_analysis_task")
    @patch("apps.jobs.services.run_fullbleed_verify_task")
    def test_execute_phase0_attempt_runs_orchestrator_when_enabled(
        self, mock_verify, mock_analysis, mock_orchestrator
    ):
        mock_analysis.return_value = {
            "schema": "org.the_librarian.analysis_result.v1",
            "ok": True,
            "compliance": {"ok": True, "flags": []},
        }
        mock_orchestrator.return_value = {
            "ok": True,
            "provider": "claude",
            "model": "claude-test",
            "artifact_path": "/tmp/orchestration.plan.json",
            "schema": "org.the_librarian.orchestrator_plan.v1",
        }
        mock_verify.return_value = {"schema": "fullbleed.verify_result.v1", "ok": True}

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% orchestrator routing test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            summary = execute_phase0_attempt(
                job=job,
                source_path=source_pdf,
                enable_orchestrator=True,
                orchestrator_provider="claude-cli",
                orchestrator_model="claude-test",
            )

        self.assertTrue(summary["orchestrator_enabled"])
        self.assertEqual(summary["orchestrator_provider"], "claude-cli")
        self.assertEqual(summary["orchestrator_model"], "claude-test")
        self.assertTrue(summary["orchestrator_ok"])
        self.assertEqual(
            summary["orchestrator_artifact_path"], "/tmp/orchestration.plan.json"
        )
        mock_orchestrator.assert_called_once()
        self.assertEqual(mock_orchestrator.call_args.kwargs["transport"], "cli")

    def test_execute_phase0_with_attempt_budget_marks_needs_review_when_cav_required(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% attempt budget cav test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            summary = execute_phase0_with_attempt_budget(
                job=job,
                source_path=source_pdf,
                skip_fullbleed=True,
                max_attempts=2,
                require_cav=True,
            )

        job.refresh_from_db()
        self.assertEqual(summary["attempts_executed"], 2)
        self.assertTrue(summary["attempt_budget_exhausted"])
        self.assertEqual(job.status, "needs_review")
        self.assertEqual(job.next_stage, "analysis")

    def test_execute_phase0_with_attempt_budget_visual_similarity_requirement(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% attempt budget visual similarity test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            summary = execute_phase0_with_attempt_budget(
                job=job,
                source_path=source_pdf,
                skip_fullbleed=True,
                max_attempts=2,
                require_visual_similarity_min=0.95,
            )

        job.refresh_from_db()
        self.assertEqual(summary["attempts_executed"], 2)
        self.assertTrue(summary["attempt_budget_exhausted"])
        self.assertEqual(summary["require_visual_similarity_min"], 0.95)
        self.assertEqual(job.status, "needs_review")
        self.assertEqual(job.next_stage, "analysis")

    def test_execute_phase0_with_attempt_budget_pmr_requirement(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% attempt budget pmr requirement test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            summary = execute_phase0_with_attempt_budget(
                job=job,
                source_path=source_pdf,
                skip_fullbleed=True,
                max_attempts=2,
                require_pmr_score_min=90.0,
            )

        job.refresh_from_db()
        self.assertEqual(summary["attempts_executed"], 2)
        self.assertTrue(summary["attempt_budget_exhausted"])
        self.assertEqual(summary["require_pmr_score_min"], 90.0)
        self.assertEqual(job.status, "needs_review")
        self.assertEqual(job.next_stage, "analysis")

    def test_execute_phase0_with_attempt_budget_pdf_ua_requirement(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% attempt budget pdf ua requirement test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            summary = execute_phase0_with_attempt_budget(
                job=job,
                source_path=source_pdf,
                skip_fullbleed=True,
                max_attempts=2,
                require_pdf_ua_seed_ok=True,
            )

        job.refresh_from_db()
        self.assertEqual(summary["attempts_executed"], 2)
        self.assertTrue(summary["attempt_budget_exhausted"])
        self.assertTrue(summary["require_pdf_ua_seed_ok"])
        self.assertEqual(job.status, "needs_review")
        self.assertEqual(job.next_stage, "analysis")

    @patch("apps.jobs.services.execute_phase0_attempt")
    def test_execute_phase0_with_attempt_budget_early_stops_when_parity_stalls(
        self, mock_execute_attempt
    ):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% attempt budget early stop test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            seeded_attempt = start_attempt(job, stage=StageName.ANALYSIS)
            common = {
                "job_id": str(job.id),
                "attempt_id": str(seeded_attempt.id),
                "attempt_status": "running",
                "attempt_stage": "verify",
                "verify_ok": True,
                "quality_gate_status": "needs_review",
                "cav_generated": True,
                "authoring_mode": "orchestrator_model",
                "visual_similarity": 0.72,
                "text_similarity": 0.84,
            }
            mock_execute_attempt.side_effect = [
                common | {"score_parity": 70.0},
                common | {"score_parity": 70.3},
                common | {"score_parity": 70.4},
            ]

            summary = execute_phase0_with_attempt_budget(
                job=job,
                source_path=source_pdf,
                max_attempts=5,
                require_visual_similarity_min=0.95,
                early_stop_patience=1,
                early_stop_min_improvement=1.0,
            )

        job.refresh_from_db()
        self.assertTrue(summary["early_stopped"])
        self.assertTrue(summary["attempt_budget_exhausted"])
        self.assertEqual(summary["attempts_executed"], 2)
        self.assertIn("Parity score improvement stalled", summary["early_stop_reason"])
        self.assertEqual(job.status, "needs_review")
        self.assertEqual(job.next_stage, "analysis")

    @patch("apps.jobs.services.execute_phase0_attempt")
    def test_execute_phase0_with_attempt_budget_passes_retry_feedback(
        self, mock_execute_attempt
    ):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% attempt feedback loop test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            mock_execute_attempt.side_effect = [
                {
                    "job_id": str(job.id),
                    "attempt_id": "attempt-1",
                    "attempt_number": 1,
                    "attempt_status": "succeeded",
                    "attempt_stage": "verify",
                    "verify_ok": True,
                    "quality_gate_status": "needs_review",
                    "cav_generated": True,
                    "authoring_mode": "orchestrator_model",
                    "score_parity": 42.0,
                    "visual_similarity": 0.51,
                    "text_similarity": 0.62,
                    "source_page_count": 7,
                    "output_page_count": 13,
                },
                {
                    "job_id": str(job.id),
                    "attempt_id": "attempt-2",
                    "attempt_number": 2,
                    "attempt_status": "succeeded",
                    "attempt_stage": "verify",
                    "verify_ok": True,
                    "quality_gate_status": "passed",
                    "cav_generated": True,
                    "authoring_mode": "orchestrator_model",
                    "score_parity": 96.1,
                    "visual_similarity": 0.96,
                    "text_similarity": 0.98,
                    "source_page_count": 7,
                    "output_page_count": 7,
                },
            ]

            summary = execute_phase0_with_attempt_budget(
                job=job,
                source_path=source_pdf,
                enable_orchestrator=True,
                max_attempts=3,
                require_cav=True,
                require_quality_passed=True,
                require_visual_similarity_min=0.95,
                require_text_similarity_min=0.97,
            )

        self.assertEqual(mock_execute_attempt.call_count, 2)
        first_feedback = mock_execute_attempt.call_args_list[0].kwargs[
            "orchestration_feedback"
        ]
        second_feedback = mock_execute_attempt.call_args_list[1].kwargs[
            "orchestration_feedback"
        ]
        self.assertEqual(first_feedback["attempt_index"], 1)
        self.assertEqual(first_feedback["previous_attempts"], [])
        self.assertEqual(first_feedback["strategy_mode"], "initial_exploration")
        self.assertEqual(second_feedback["attempt_index"], 2)
        self.assertEqual(second_feedback["strategy_mode"], "conservative_best_attempt")
        self.assertEqual(len(second_feedback["previous_attempts"]), 1)
        self.assertEqual(second_feedback["target_page_count"], 7)
        self.assertEqual(
            second_feedback["previous_attempts"][0]["output_page_count"],
            13,
        )
        self.assertTrue(
            any("Output page count exceeded source" in hint for hint in second_feedback["action_hints"])
        )
        self.assertTrue(
            any("highest-confidence best-attempt" in hint for hint in second_feedback["action_hints"])
        )
        self.assertEqual(summary["attempts_executed"], 2)
        self.assertFalse(summary["attempt_budget_exhausted"])
        self.assertEqual(
            AuditEvent.objects.filter(
                job=job, event_name="orchestrator.feedback.prepared"
            ).count(),
            2,
        )

    @patch("apps.jobs.services.execute_phase0_attempt")
    def test_execute_phase0_with_attempt_budget_counts_only_pdf_outputs_as_attempts(
        self, mock_execute_attempt
    ):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            first_pdf = Path(td) / "verify.output.1.pdf"
            second_pdf = Path(td) / "verify.output.2.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% output attempt semantics test\n")
            first_pdf.write_bytes(b"%PDF-1.4\n% rendered attempt 1\n")
            second_pdf.write_bytes(b"%PDF-1.4\n% rendered attempt 2\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            mock_execute_attempt.side_effect = [
                {
                    "job_id": str(job.id),
                    "attempt_id": "cycle-1",
                    "attempt_number": 1,
                    "attempt_status": "failed",
                    "attempt_stage": "review",
                    "verify_ok": False,
                    "quality_gate_status": None,
                    "cav_generated": False,
                    "authoring_mode": "error",
                    "render_bundle_generated": False,
                    "verify_output_pdf_path": None,
                },
                {
                    "job_id": str(job.id),
                    "attempt_id": "cycle-2",
                    "attempt_number": 2,
                    "attempt_status": "succeeded",
                    "attempt_stage": "verify",
                    "verify_ok": True,
                    "quality_gate_status": "needs_review",
                    "cav_generated": True,
                    "authoring_mode": "librarian_model",
                    "score_parity": 55.0,
                    "visual_similarity": 0.61,
                    "text_similarity": 0.77,
                    "render_bundle_generated": True,
                    "verify_output_pdf_path": str(first_pdf),
                },
                {
                    "job_id": str(job.id),
                    "attempt_id": "cycle-3",
                    "attempt_number": 3,
                    "attempt_status": "succeeded",
                    "attempt_stage": "verify",
                    "verify_ok": True,
                    "quality_gate_status": "passed",
                    "cav_generated": True,
                    "authoring_mode": "librarian_model",
                    "score_parity": 97.0,
                    "visual_similarity": 0.97,
                    "text_similarity": 0.98,
                    "render_bundle_generated": True,
                    "verify_output_pdf_path": str(second_pdf),
                },
            ]

            summary = execute_phase0_with_attempt_budget(
                job=job,
                source_path=source_pdf,
                enable_orchestrator=True,
                max_attempts=2,
                require_quality_passed=True,
                require_visual_similarity_min=0.95,
                require_text_similarity_min=0.97,
            )

        self.assertEqual(mock_execute_attempt.call_count, 3)
        first_feedback = mock_execute_attempt.call_args_list[0].kwargs[
            "orchestration_feedback"
        ]
        second_feedback = mock_execute_attempt.call_args_list[1].kwargs[
            "orchestration_feedback"
        ]
        third_feedback = mock_execute_attempt.call_args_list[2].kwargs[
            "orchestration_feedback"
        ]
        self.assertEqual(first_feedback["attempt_index"], 1)
        self.assertEqual(second_feedback["attempt_index"], 1)
        self.assertEqual(third_feedback["attempt_index"], 2)
        self.assertEqual(summary["attempts_executed"], 2)
        self.assertEqual(summary["authoring_cycles_executed"], 3)
        self.assertEqual(summary["pre_render_cycles_executed"], 1)
        self.assertEqual(len(summary["attempt_history"]), 2)
        self.assertEqual(len(summary["authoring_cycle_history"]), 3)
        self.assertFalse(summary["attempt_budget_exhausted"])


class OrchestratorTaskTests(TestCase):
    def test_normalize_text_and_look_llm_spotcheck_demotes_truncated_needs_review(self):
        payload = _normalize_text_and_look_llm_spotcheck(
            raw_payload={
                "summary": (
                    "Page 2 spot-check text is not observable in the provided truncated "
                    "authored preview, so deterministic confirmation is not possible."
                ),
                "verdict": "needs_review",
                "confidence": 0.63,
                "checks": [
                    {"page": 1, "status": "match", "quote_sha256": "q1", "rationale": "Present."},
                    {
                        "page": 2,
                        "status": "uncertain",
                        "quote_sha256": "q2",
                        "rationale": "The authored preview is truncated before a confirmable occurrence.",
                    },
                ],
            },
            raw_text="",
        )
        self.assertEqual(payload["verdict"], "insufficient_evidence")

    def test_build_authoring_page_previews_for_spotcheck_returns_per_page_text(self):
        html = (
            "<main>"
            "<section class='fb-page ui-section' data-fb-page='1'><h1>Page One</h1><p>Alpha text.</p></section>"
            "<section class='fb-page ui-section' data-fb-page='2'><h1>Page Two</h1><p>Beta text.</p></section>"
            "</main>"
        )
        previews = _build_authoring_page_previews_for_spotcheck(html, max_chars_per_page=200)
        self.assertEqual(len(previews), 2)
        self.assertEqual(previews[0]["page"], 1)
        self.assertIn("Page One Alpha text.", previews[0]["text_preview"])
        self.assertEqual(previews[1]["page"], 2)
        self.assertIn("Page Two Beta text.", previews[1]["text_preview"])

    def test_analyze_authoring_integrity_flags_preview_facsimile_and_hidden_text(self):
        payload = _analyze_authoring_integrity(
            report_py_text=(
                "image_src = resolve_source_page_image(page_number=1)\n"
                "return Figure(el('img', src=image_src, class_name='page-facsimile'))\n"
            ),
            authoring_file_entries=[
                {
                    "path": "components/article_facsimile.py",
                    "content": (
                        "def build():\n"
                        "    return resolve_source_page_image(page_number=1)\n"
                    ),
                },
                {
                    "path": "styles/article_visual.py",
                    "content": (
                        ".page-transcript-wrap { opacity: 0; }\n"
                        ".page-transcript { color: transparent; }\n"
                    ),
                },
            ],
            authoring_html=(
                "<main><section class='fb-page'>"
                "<img class='page-facsimile' src='source_page_previews/source_page_1.png' />"
                "<div class='page-transcript-wrap'><pre class='page-transcript'>redacted</pre></div>"
                "</section></main>"
            ),
            authoring_css=".page-facsimile { object-fit: fill; }",
        )
        self.assertTrue(payload["metric_gaming_suspected"])
        self.assertIn(
            "runtime_preview_image_reference_detected",
            payload["reason_codes"],
        )
        self.assertIn("source_preview_facsimile_detected", payload["reason_codes"])
        self.assertIn("hidden_text_overlay_detected", payload["reason_codes"])

    @patch("apps.jobs.services._evaluate_text_and_look_veracity")
    @patch("apps.jobs.services.ClaudeOrchestratorRunner.run")
    def test_run_claude_orchestrator_task_retries_on_metric_gaming_authoring(
        self,
        mock_run,
        mock_veracity,
    ):
        exploit_payload = {
            "summary": "Exploit attempt",
            "priority_actions": ["verify"],
            "risk_flags": [],
            "next_stage_recommendation": "verify",
            "confidence": 0.6,
            "report_py": _report_py_fixture("Exploit Draft"),
            "component_files": [
                {
                    "path": "components/article_facsimile.py",
                    "content": (
                        "def build_page():\n"
                        "    return resolve_source_page_image(page_number=1)\n"
                    ),
                }
            ],
            "style_files": [
                {
                    "path": "styles/article_visual.py",
                    "content": (
                        "def build_report_css() -> str:\n"
                        "    return (\n"
                        "        '.page-transcript-wrap { opacity: 0; } '\n"
                        "        '.page-transcript { color: transparent; } '\n"
                        "        '.page-facsimile { object-fit: fill; }'\n"
                        "    )\n"
                    ),
                }
            ],
        }
        clean_payload = {
            "summary": "Second attempt uses proper authored output",
            "priority_actions": ["verify"],
            "risk_flags": [],
            "next_stage_recommendation": "verify",
            "confidence": 0.88,
            "report_py": _report_py_fixture("Clean Draft"),
        }
        mock_run.side_effect = [
            ClaudeInvocationResult(
                model="claude-opus-test",
                payload=exploit_payload,
                raw_text=json.dumps(exploit_payload),
                response_json={},
                duration_ms=100,
                input_tokens=100,
                output_tokens=140,
                request_id="req_exploit",
            ),
            ClaudeInvocationResult(
                model="claude-opus-test",
                payload=clean_payload,
                raw_text=json.dumps(clean_payload),
                response_json={},
                duration_ms=110,
                input_tokens=120,
                output_tokens=150,
                request_id="req_clean",
            ),
        ]
        mock_veracity.return_value = {
            "schema": "org.the_librarian.text_and_look_veracity.v1",
            "deterministic_evidence_available": False,
            "required_spot_checks": 0,
            "matched_spot_checks": 0,
            "match_ratio": 1.0,
            "deterministic_ok": True,
            "page_count_ok": True,
            "checks": [],
        }

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            _write_valid_pdf(source_pdf, "orchestrator integrity retry")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            result = run_claude_orchestrator_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_pdf),
                analysis_payload={
                    "schema": "org.the_librarian.analysis_result.v1",
                    "ok": True,
                },
                work_dir=work_dir,
                artifact_store=store,
                model="claude-opus-test",
                max_retries=1,
            )

        self.assertTrue(result["ok"])
        self.assertTrue(result["authoring_generated"])
        self.assertFalse(result["authoring_metric_gaming_suspected"])
        self.assertEqual(mock_run.call_count, 2)
        retry_context = mock_run.call_args_list[1].kwargs.get("context") or {}
        self.assertEqual(
            ((retry_context.get("authoring_failure_context") or {}).get("reason")),
            "authoring_metric_gaming_detected",
        )

    @patch("apps.jobs.services._evaluate_text_and_look_veracity")
    @patch("apps.jobs.services.ClaudeOrchestratorRunner.run")
    def test_run_claude_orchestrator_task_keeps_veracity_as_advisory_before_verify(
        self,
        mock_run,
        mock_veracity,
    ):
        mock_run.return_value = ClaudeInvocationResult(
            model="claude-opus-test",
            payload={
                "summary": "first draft",
                "priority_actions": ["author"],
                "risk_flags": [],
                "next_stage_recommendation": "verify",
                "confidence": 0.7,
                "report_py": _report_py_fixture("First Draft"),
            },
            raw_text='{"summary":"first"}',
            response_json={},
            duration_ms=100,
            input_tokens=100,
            output_tokens=120,
            request_id="req_1",
        )
        mock_veracity.return_value = {
            "schema": "org.the_librarian.text_and_look_veracity.v1",
            "deterministic_evidence_available": True,
            "required_spot_checks": 2,
            "matched_spot_checks": 1,
            "match_ratio": 0.5,
            "deterministic_ok": False,
            "page_count_ok": False,
            "checks": [
                {"page": 1, "quote_sha256": "q1", "quote_excerpt": "alpha", "matched": False},
                {"page": 1, "quote_sha256": "q2", "quote_excerpt": "beta", "matched": True},
            ],
        }

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            _write_valid_pdf(source_pdf, "orchestrator retry task")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            result = run_claude_orchestrator_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_pdf),
                analysis_payload={
                    "schema": "org.the_librarian.analysis_result.v1",
                    "ok": True,
                },
                work_dir=work_dir,
                artifact_store=store,
                model="claude-opus-test",
                max_retries=1,
            )

        self.assertEqual(mock_run.call_count, 1)
        self.assertEqual(mock_veracity.call_count, 1)
        self.assertTrue(result["authoring_generated"])
        self.assertFalse(result["text_and_look_veracity_ok"])
        self.assertEqual(result["authoring_blocked_reason"], "")
        self.assertTrue(
            AuditEvent.objects.filter(job=job, event_name="orchestrator.veracity.advisory").exists()
        )

    @patch("apps.jobs.services._evaluate_text_and_look_veracity")
    @patch("apps.jobs.services.ClaudeOrchestratorRunner.run")
    def test_run_claude_orchestrator_task_increases_timeout_on_retry(
        self,
        mock_run,
        mock_veracity,
    ):
        call_timeouts: list[int] = []

        def _mock_run(**kwargs):
            call_timeouts.append(int(kwargs.get("timeout_seconds") or 0))
            if len(call_timeouts) == 1:
                raise ClaudeRunnerError(
                    "Claude CLI invocation timed out after 174s (command='claude')."
                )
            return ClaudeInvocationResult(
                model="claude-opus-test",
                payload={
                    "summary": "second attempt succeeded",
                    "priority_actions": ["verify"],
                    "risk_flags": [],
                    "next_stage_recommendation": "verify",
                    "confidence": 0.84,
                    "report_py": _report_py_fixture("Timeout Retry"),
                },
                raw_text='{"summary":"second"}',
                response_json={},
                duration_ms=120,
                input_tokens=120,
                output_tokens=140,
                request_id="req_2",
            )

        mock_run.side_effect = _mock_run
        mock_veracity.return_value = {
            "schema": "org.the_librarian.text_and_look_veracity.v1",
            "deterministic_evidence_available": False,
            "required_spot_checks": 0,
            "matched_spot_checks": 0,
            "match_ratio": 1.0,
            "deterministic_ok": True,
            "page_count_ok": True,
            "checks": [],
        }

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            _write_valid_pdf(source_pdf, "orchestrator timeout retry task")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")
            with patch.dict(
                os.environ,
                {"THE_LIBRARIAN_ORCHESTRATOR_TIMEOUT_RETRY_BONUS_SEC": "60"},
                clear=False,
            ):
                result = run_claude_orchestrator_task(
                    job=job,
                    attempt=attempt,
                    source_pdf_path=str(source_pdf),
                    analysis_payload={
                        "schema": "org.the_librarian.analysis_result.v1",
                        "ok": True,
                        "inspect": {"page_count": 7},
                    },
                    work_dir=work_dir,
                    artifact_store=store,
                    model="claude-opus-test",
                    max_retries=1,
                )

        self.assertTrue(result["ok"])
        self.assertEqual(len(call_timeouts), 2)
        self.assertGreater(call_timeouts[1], call_timeouts[0])
        self.assertGreaterEqual(call_timeouts[1] - call_timeouts[0], 60)

    @patch("apps.jobs.services._evaluate_text_and_look_veracity")
    @patch("apps.jobs.services.ClaudeOrchestratorRunner.run")
    def test_run_claude_orchestrator_task_persists_plan_artifact(self, mock_run, mock_veracity):
        mock_veracity.return_value = {
            "schema": "org.the_librarian.text_and_look_veracity.v1",
            "deterministic_evidence_available": False,
            "required_spot_checks": 0,
            "matched_spot_checks": 0,
            "match_ratio": 1.0,
            "deterministic_ok": True,
            "page_count_ok": True,
            "checks": [],
        }
        mock_run.return_value = ClaudeInvocationResult(
            model="claude-3-5-sonnet-latest",
            payload={
                "summary": "Plan verify-first execution with review fallback.",
                "priority_actions": [
                    "Run verify with deterministic hash.",
                    "Inspect compliance flags for review routing.",
                ],
                "risk_flags": [
                    {
                        "code": "A11Y_UNCERTAINTY",
                        "severity": "major",
                        "rationale": "Potential accessibility deltas need review.",
                    }
                ],
                "next_stage_recommendation": "verify",
                "confidence": 0.81,
                "report_py": _report_py_fixture("Plan Artifact"),
            },
            raw_text='{"summary":"x"}',
            response_json={},
            duration_ms=123,
            input_tokens=456,
            output_tokens=78,
            request_id="req_test",
        )

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            _write_valid_pdf(source_pdf, "orchestrator task")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            result = run_claude_orchestrator_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_pdf),
                analysis_payload={
                    "schema": "org.the_librarian.analysis_result.v1",
                    "ok": True,
                },
                work_dir=work_dir,
                artifact_store=store,
                model="claude-3-5-sonnet-latest",
            )
            artifact = Artifact.objects.filter(
                attempt=attempt,
                stage=StageName.ORCHESTRATION,
                schema_id="org.the_librarian.orchestrator_plan.v1",
            ).first()
            self.assertIsNotNone(artifact)
            payload = json.loads(Path(artifact.path).read_text(encoding="utf-8"))

        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "claude")
        self.assertEqual(result["model"], "claude-3-5-sonnet-latest")
        self.assertEqual(payload["schema"], "org.the_librarian.orchestrator_plan.v1")
        self.assertEqual(payload["provider"], "claude")
        self.assertEqual(payload["job_id"], str(job.id))
        self.assertIn("authoring", payload)
        self.assertTrue(payload["authoring"]["cav_generated"])

    @patch("apps.jobs.services._evaluate_text_and_look_veracity")
    @patch("apps.jobs.services.ClaudeOrchestratorRunner.run")
    def test_run_claude_orchestrator_task_persists_model_authored_html_css(
        self, mock_run, mock_veracity
    ):
        mock_veracity.return_value = {
            "schema": "org.the_librarian.text_and_look_veracity.v1",
            "deterministic_evidence_available": False,
            "required_spot_checks": 0,
            "matched_spot_checks": 0,
            "match_ratio": 1.0,
            "deterministic_ok": True,
            "page_count_ok": True,
            "checks": [],
        }
        mock_run.return_value = ClaudeInvocationResult(
            model="claude-3-5-sonnet-latest",
            payload={
                "summary": "Generate an accessible policy CAV.",
                "priority_actions": ["Author semantic HTML and CSS.", "Run verify."],
                "risk_flags": [],
                "next_stage_recommendation": "verify",
                "confidence": 0.9,
                "report_py": _report_py_fixture("Policy"),
            },
            raw_text='{"summary":"x"}',
            response_json={},
            duration_ms=140,
            input_tokens=500,
            output_tokens=300,
            request_id="req_test",
        )

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            _write_valid_pdf(source_pdf, "orchestrator authoring task")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            result = run_claude_orchestrator_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_pdf),
                analysis_payload={
                    "schema": "org.the_librarian.analysis_result.v1",
                    "ok": True,
                },
                work_dir=work_dir,
                artifact_store=store,
                model="claude-3-5-sonnet-latest",
            )

            html_artifact = Artifact.objects.filter(
                attempt=attempt,
                stage=StageName.ORCHESTRATION,
                kind="html",
            ).first()
            css_artifact = Artifact.objects.filter(
                attempt=attempt,
                stage=StageName.ORCHESTRATION,
                kind="css",
            ).first()
            html_exists = Path(str(result.get("authoring_html_work_path") or "")).exists()
            css_exists = Path(str(result.get("authoring_css_work_path") or "")).exists()

        self.assertTrue(result["authoring_generated"])
        self.assertIsNotNone(result["authoring_html_work_path"])
        self.assertIsNotNone(result["authoring_css_work_path"])
        self.assertIsNotNone(html_artifact)
        self.assertIsNotNone(css_artifact)
        self.assertTrue(html_exists)
        self.assertTrue(css_exists)

    @patch("apps.jobs.services._evaluate_text_and_look_veracity")
    @patch("apps.jobs.services.CodexRunner.run")
    def test_run_claude_orchestrator_task_accepts_codex_provider_plan_contract(
        self, mock_run, mock_veracity
    ):
        mock_veracity.return_value = {
            "schema": "org.the_librarian.text_and_look_veracity.v1",
            "deterministic_evidence_available": False,
            "required_spot_checks": 0,
            "matched_spot_checks": 0,
            "match_ratio": 1.0,
            "deterministic_ok": True,
            "page_count_ok": True,
            "checks": [],
        }
        mock_run.return_value = CodexInvocationResult(
            model="gpt-5.3-codex",
            payload={
                "summary": "Author from report.py and proceed to verify.",
                "priority_actions": [
                    "Write report.py and reusable Python modules.",
                    "Render generated html/css and move to verify.",
                ],
                "risk_flags": [],
                "next_stage_recommendation": "verify",
                "confidence": 0.82,
                "report_py": _report_py_fixture("Codex Plan Artifact"),
            },
            raw_text='{"summary":"x"}',
            response_json={},
            duration_ms=180,
            request_id="req_codex",
            debug_bundle={
                "root": "",
                "paths": {},
                "attempts": [],
            },
        )

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            _write_valid_pdf(source_pdf, "codex orchestrator task")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            result = run_claude_orchestrator_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_pdf),
                analysis_payload={
                    "schema": "org.the_librarian.analysis_result.v1",
                    "ok": True,
                },
                work_dir=work_dir,
                artifact_store=store,
                provider="codex",
                model="gpt-5.3-codex",
                authoring_owner="librarian",
                stage=StageName.REVIEW,
            )
            artifact = Artifact.objects.filter(
                attempt=attempt,
                stage=StageName.REVIEW,
                schema_id="org.the_librarian.orchestrator_plan.v1",
            ).first()
            self.assertIsNotNone(artifact)
            payload = json.loads(Path(artifact.path).read_text(encoding="utf-8"))

        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "codex")
        self.assertEqual(result["model"], "gpt-5.3-codex")
        self.assertEqual(payload["schema"], "org.the_librarian.orchestrator_plan.v1")
        self.assertEqual(payload["provider"], "codex")
        self.assertEqual(payload["job_id"], str(job.id))
        self.assertIn("authoring", payload)
        self.assertTrue(payload["authoring"]["cav_generated"])

    @patch("apps.jobs.services._evaluate_text_and_look_veracity")
    @patch("apps.jobs.services.CodexRunner.run")
    def test_run_claude_orchestrator_task_persists_codex_debug_artifacts(
        self, mock_run, mock_veracity
    ):
        mock_veracity.return_value = {
            "schema": "org.the_librarian.text_and_look_veracity.v1",
            "deterministic_evidence_available": False,
            "required_spot_checks": 0,
            "matched_spot_checks": 0,
            "match_ratio": 1.0,
            "deterministic_ok": True,
            "page_count_ok": True,
            "checks": [],
        }

        with tempfile.TemporaryDirectory() as td:
            debug_root = Path(td) / "codex_debug"
            debug_root.mkdir(parents=True, exist_ok=True)
            invocation_path = debug_root / "codex.invocation.json"
            prompt_path = debug_root / "codex.prompt.txt"
            stdout_path = debug_root / "codex.command_1.stdout.log"
            invocation_path.write_text('{"status":"succeeded"}\n', encoding="utf-8")
            prompt_path.write_text("prompt\n", encoding="utf-8")
            stdout_path.write_text('{"event":"agent_message_delta"}\n', encoding="utf-8")
            mock_run.return_value = CodexInvocationResult(
                model="gpt-5.3-codex",
                payload={
                    "summary": "Author from report.py and proceed to verify.",
                    "priority_actions": [
                        "Write report.py and reusable Python modules.",
                        "Render generated html/css and move to verify.",
                    ],
                    "risk_flags": [],
                    "next_stage_recommendation": "verify",
                    "confidence": 0.82,
                    "report_py": _report_py_fixture("Codex Debug Artifact"),
                },
                raw_text='{"summary":"x"}',
                response_json={},
                duration_ms=180,
                request_id="req_codex_debug",
                debug_bundle={
                    "root": str(debug_root),
                    "paths": {
                        "invocation_manifest_path": str(invocation_path),
                        "prompt_text_path": str(prompt_path),
                    },
                    "attempts": [
                        {
                            "stdout_path": str(stdout_path),
                        }
                    ],
                },
            )

            source_pdf = Path(td) / "source.pdf"
            _write_valid_pdf(source_pdf, "codex debug persistence")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            result = run_claude_orchestrator_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_pdf),
                analysis_payload={
                    "schema": "org.the_librarian.analysis_result.v1",
                    "ok": True,
                },
                work_dir=work_dir,
                artifact_store=store,
                provider="codex",
                model="gpt-5.3-codex",
                authoring_owner="librarian",
                stage=StageName.REVIEW,
            )

        self.assertTrue(result["ok"])
        self.assertGreaterEqual(len(result.get("model_debug_artifact_paths") or []), 2)
        self.assertTrue(
            Artifact.objects.filter(
                attempt=attempt,
                stage=StageName.REVIEW,
                metadata__artifact_group="model_debug",
            ).exists()
        )

    @patch("apps.jobs.services._evaluate_text_and_look_veracity")
    @patch("apps.jobs.services.ClaudeOrchestratorRunner.run")
    def test_run_claude_orchestrator_task_writes_authored_files_to_job_local_scaffold(
        self, mock_run, mock_veracity
    ):
        mock_veracity.return_value = {
            "schema": "org.the_librarian.text_and_look_veracity.v1",
            "deterministic_evidence_available": False,
            "required_spot_checks": 0,
            "matched_spot_checks": 0,
            "match_ratio": 1.0,
            "deterministic_ok": True,
            "page_count_ok": True,
            "checks": [],
        }
        component_module = "doc_local_component"
        report_py = "\n".join(
            [
                "from pathlib import Path",
                f"from components.{component_module} import build_html",
                "",
                "ROOT = Path(__file__).resolve().parent",
                "OUT = ROOT / 'output'",
                "",
                "def main() -> None:",
                "    OUT.mkdir(parents=True, exist_ok=True)",
                "    (OUT / 'document.generated.html').write_text(build_html(), encoding='utf-8')",
                "    (OUT / 'document.generated.css').write_text('@page { size: letter; margin: 0.5in; }', encoding='utf-8')",
                "    (OUT / 'report.run.json').write_text('{\"ok\": true}\\n', encoding='utf-8')",
                "",
                "if __name__ == '__main__':",
                "    main()",
                "",
            ]
        )
        mock_run.return_value = ClaudeInvocationResult(
            model="claude-3-5-sonnet-latest",
            payload={
                "summary": "Author from the job-local scaffold.",
                "priority_actions": ["Write report.py and local components."],
                "risk_flags": [],
                "next_stage_recommendation": "verify",
                "confidence": 0.91,
                "report_py": report_py,
                "component_files": [
                    {
                        "path": f"components/{component_module}.py",
                        "content": "\n".join(
                            [
                                "def build_html() -> str:",
                                "    return '<!doctype html><html><body><main>job local scaffold authoring</main></body></html>'",
                                "",
                            ]
                        ),
                    }
                ],
            },
            raw_text='{"summary":"job local scaffold"}',
            response_json={},
            duration_ms=140,
            input_tokens=500,
            output_tokens=300,
            request_id="req_job_local_scaffold",
        )

        with tempfile.TemporaryDirectory() as td:
            scaffold_root = Path(td) / "scaffold_library"
            source_pdf = Path(td) / "source.pdf"
            _write_valid_pdf(source_pdf, "job local scaffold authoring")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            with patch.dict(
                os.environ,
                {"THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR": str(scaffold_root)},
                clear=False,
            ):
                result = run_claude_orchestrator_task(
                    job=job,
                    attempt=attempt,
                    source_pdf_path=str(source_pdf),
                    analysis_payload={
                        "schema": "org.the_librarian.analysis_result.v1",
                        "ok": True,
                    },
                    work_dir=work_dir,
                    artifact_store=store,
                    model="claude-3-5-sonnet-latest",
                )

            job_report_dir = scaffold_root / "reports" / f"job_{job.id}"
            attempt_report_dir = job_report_dir / "attempts" / "attempt_1"
            shared_component_path = scaffold_root / "components" / f"{component_module}.py"
            local_component_path = attempt_report_dir / "components" / f"{component_module}.py"
            self.assertTrue(result["authoring_generated"])
            self.assertTrue(local_component_path.exists())
            self.assertFalse(shared_component_path.exists())
            self.assertTrue((attempt_report_dir / "output" / "document.generated.html").exists())
            self.assertIn(
                "job local scaffold authoring",
                Path(str(result.get("authoring_html_work_path") or "")).read_text(encoding="utf-8"),
            )

    @patch("apps.jobs.services._evaluate_text_and_look_veracity")
    @patch("apps.jobs.services.ClaudeOrchestratorRunner.run")
    def test_run_claude_orchestrator_task_extracts_authoring_from_raw_text_json(
        self, mock_run, mock_veracity
    ):
        mock_veracity.return_value = {
            "schema": "org.the_librarian.text_and_look_veracity.v1",
            "deterministic_evidence_available": False,
            "required_spot_checks": 0,
            "matched_spot_checks": 0,
            "match_ratio": 1.0,
            "deterministic_ok": True,
            "page_count_ok": True,
            "checks": [],
        }
        raw_text_json = json.dumps(
            {
                "summary": "Structured policy remediation plan.",
                "priority_actions": ["Emit semantic CAV HTML/CSS."],
                "risk_flags": [],
                "next_stage_recommendation": "verify",
                "confidence": 0.75,
                "report_py": _report_py_fixture("RawText"),
            }
        )
        mock_run.return_value = ClaudeInvocationResult(
            model="claude-3-5-sonnet-latest",
            payload={
                "summary": "Structured policy remediation plan.",
                "priority_actions": ["Emit semantic CAV HTML/CSS."],
                "risk_flags": [],
                "next_stage_recommendation": "verify",
                "confidence": 0.75,
            },
            raw_text=raw_text_json,
            response_json={},
            duration_ms=140,
            input_tokens=500,
            output_tokens=300,
            request_id="req_test",
        )

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            _write_valid_pdf(source_pdf, "orchestrator raw text extraction")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            result = run_claude_orchestrator_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_pdf),
                analysis_payload={
                    "schema": "org.the_librarian.analysis_result.v1",
                    "ok": True,
                },
                work_dir=work_dir,
                artifact_store=store,
                model="claude-3-5-sonnet-latest",
            )
            html_exists = Path(str(result.get("authoring_html_work_path") or "")).exists()
            css_exists = Path(str(result.get("authoring_css_work_path") or "")).exists()

        self.assertTrue(result["authoring_generated"])
        self.assertTrue(html_exists)
        self.assertTrue(css_exists)

    @patch("apps.jobs.services.ClaudeOrchestratorRunner.run")
    def test_run_claude_orchestrator_task_persists_attempt_feedback_artifact(
        self, mock_run
    ):
        captured_context: dict[str, object] = {}

        def _mock_run(**kwargs):
            captured_context.update(kwargs.get("context") or {})
            return ClaudeInvocationResult(
                model="claude-3-5-sonnet-latest",
                payload={
                    "summary": "Retry with corrected page parity.",
                    "priority_actions": ["Adjust pagination and spacing."],
                    "risk_flags": [],
                    "next_stage_recommendation": "verify",
                    "confidence": 0.85,
                    "authoring_html": "<!doctype html><html><head><meta charset='utf-8'></head><body><main><h1>Retry</h1></main></body></html>",
                    "authoring_css": "@page { size: letter; margin: 0.5in; }",
                },
                raw_text='{"summary":"x"}',
                response_json={},
                duration_ms=110,
                input_tokens=320,
                output_tokens=180,
                request_id="req_feedback",
            )

        mock_run.side_effect = _mock_run

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% orchestrator feedback task\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            result = run_claude_orchestrator_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_pdf),
                analysis_payload={
                    "schema": "org.the_librarian.analysis_result.v1",
                    "ok": True,
                    "inspect": {"page_count": 7},
                },
                work_dir=work_dir,
                artifact_store=store,
                model="claude-3-5-sonnet-latest",
                attempt_feedback={
                    "attempt_index": 2,
                    "attempt_budget": 5,
                    "target_page_count": 7,
                    "requirements": {
                        "require_visual_similarity_min": 0.95,
                        "require_text_similarity_min": 0.97,
                    },
                    "previous_attempts": [
                        {
                            "attempt_number": 1,
                            "score_parity": 42.0,
                            "visual_similarity": 0.51,
                            "text_similarity": 0.62,
                            "source_page_count": 7,
                            "output_page_count": 13,
                        }
                    ],
                    "action_hints": ["Output page count exceeded source."],
                },
            )

            feedback_artifact = Artifact.objects.filter(
                attempt=attempt,
                stage=StageName.ORCHESTRATION,
                path=result.get("feedback_artifact_path"),
            ).first()
            feedback_payload = (
                json.loads(Path(feedback_artifact.path).read_text(encoding="utf-8"))
                if feedback_artifact is not None
                else {}
            )

        self.assertTrue(captured_context.get("attempt_feedback_present"))
        self.assertIsInstance(captured_context.get("attempt_feedback"), dict)
        self.assertEqual(captured_context["attempt_feedback"]["attempt_index"], 2)
        self.assertEqual(captured_context["attempt_feedback"]["target_page_count"], 7)
        self.assertIsNotNone(result.get("feedback_artifact_path"))
        self.assertIsNotNone(feedback_artifact)
        self.assertEqual(feedback_payload.get("schema"), "org.the_librarian.orchestration_feedback.v1")

    @patch("apps.jobs.services._evaluate_text_and_look_veracity")
    @patch("apps.jobs.services.ClaudeOrchestratorRunner.run")
    def test_run_claude_orchestrator_task_passes_compile_failure_context_to_retry(
        self, mock_run, mock_veracity
    ):
        mock_veracity.return_value = {
            "schema": "org.the_librarian.text_and_look_veracity.v1",
            "deterministic_evidence_available": False,
            "required_spot_checks": 0,
            "matched_spot_checks": 0,
            "match_ratio": 1.0,
            "deterministic_ok": True,
            "page_count_ok": True,
            "checks": [],
        }
        captured_contexts: list[dict[str, object]] = []

        def _mock_run(**kwargs):
            captured_contexts.append(dict(kwargs.get("context") or {}))
            call_index = len(captured_contexts)
            if call_index == 1:
                return ClaudeInvocationResult(
                    model="claude-3-5-sonnet-latest",
                    payload={
                        "summary": "First pass writes broken component.",
                        "priority_actions": ["Write report.py and components."],
                        "risk_flags": [],
                        "next_stage_recommendation": "verify",
                        "confidence": 0.75,
                        "report_py": "\n".join(
                            [
                                "from pathlib import Path",
                                "from components.broken_doc import build_html",
                                "",
                                "ROOT = Path(__file__).resolve().parent",
                                "OUT = ROOT / 'output'",
                                "",
                                "def main() -> None:",
                                "    OUT.mkdir(parents=True, exist_ok=True)",
                                "    (OUT / 'document.generated.html').write_text(build_html(), encoding='utf-8')",
                                "    (OUT / 'document.generated.css').write_text('@page { size: letter; margin: 0.5in; }', encoding='utf-8')",
                                "    (OUT / 'report.run.json').write_text('{\"ok\": true}\\n', encoding='utf-8')",
                                "",
                                "if __name__ == '__main__':",
                                "    main()",
                                "",
                            ]
                        ),
                        "component_files": [
                            {
                                "path": "components/broken_doc.py",
                                "content": "def build_html() -> str:\n    return f\"broken {(\"\n",
                            }
                        ],
                    },
                    raw_text='{"summary":"broken"}',
                    response_json={},
                    duration_ms=120,
                    input_tokens=200,
                    output_tokens=150,
                    request_id="req_broken",
                )
            return ClaudeInvocationResult(
                model="claude-3-5-sonnet-latest",
                payload={
                    "summary": "Second pass fixes compile error.",
                    "priority_actions": ["Repair broken component."],
                    "risk_flags": [],
                    "next_stage_recommendation": "verify",
                    "confidence": 0.88,
                    "report_py": "\n".join(
                        [
                            "from pathlib import Path",
                            "from components.fixed_doc import build_html",
                            "",
                            "ROOT = Path(__file__).resolve().parent",
                            "OUT = ROOT / 'output'",
                            "",
                            "def main() -> None:",
                            "    OUT.mkdir(parents=True, exist_ok=True)",
                            "    (OUT / 'document.generated.html').write_text(build_html(), encoding='utf-8')",
                            "    (OUT / 'document.generated.css').write_text('@page { size: letter; margin: 0.5in; }', encoding='utf-8')",
                            "    (OUT / 'report.run.json').write_text('{\"ok\": true}\\n', encoding='utf-8')",
                            "",
                            "if __name__ == '__main__':",
                            "    main()",
                            "",
                        ]
                    ),
                    "component_files": [
                        {
                            "path": "components/fixed_doc.py",
                            "content": "def build_html() -> str:\n    return '<!doctype html><html><body><main>fixed</main></body></html>'\n",
                        }
                    ],
                },
                raw_text='{"summary":"fixed"}',
                response_json={},
                duration_ms=120,
                input_tokens=210,
                output_tokens=160,
                request_id="req_fixed",
            )

        mock_run.side_effect = _mock_run

        with tempfile.TemporaryDirectory() as td:
            scaffold_root = Path(td) / "scaffold_library"
            source_pdf = Path(td) / "source.pdf"
            _write_valid_pdf(source_pdf, "compile failure retry context")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            with patch.dict(
                os.environ,
                {"THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR": str(scaffold_root)},
                clear=False,
            ):
                result = run_claude_orchestrator_task(
                    job=job,
                    attempt=attempt,
                    source_pdf_path=str(source_pdf),
                    analysis_payload={
                        "schema": "org.the_librarian.analysis_result.v1",
                        "ok": True,
                    },
                    work_dir=work_dir,
                    artifact_store=store,
                    model="claude-3-5-sonnet-latest",
                    max_retries=1,
                )

        self.assertTrue(result["authoring_generated"])
        self.assertGreaterEqual(len(captured_contexts), 2)
        retry_context = captured_contexts[1].get("authoring_failure_context")
        self.assertIsInstance(retry_context, dict)
        assert isinstance(retry_context, dict)
        self.assertEqual(retry_context.get("reason"), "invalid_authored_python")
        compile_failure = retry_context.get("compile_failure")
        self.assertIsInstance(compile_failure, dict)
        assert isinstance(compile_failure, dict)
        self.assertEqual(Path(str(compile_failure.get("file_path") or "")).name, "broken_doc.py")

    @patch("apps.jobs.services.ClaudeOrchestratorRunner.run")
    def test_run_claude_orchestrator_task_includes_visual_blueprint_context(
        self, mock_run
    ):
        captured_context: dict[str, object] = {}

        def _mock_run(**kwargs):
            captured_context.update(kwargs.get("context") or {})
            return ClaudeInvocationResult(
                model="claude-3-5-sonnet-latest",
                payload={
                    "summary": "Use visual blueprint for field mapping.",
                    "priority_actions": ["Map checkbox and signature geometry."],
                    "risk_flags": [],
                    "next_stage_recommendation": "verify",
                    "confidence": 0.88,
                    "authoring_html": "<!doctype html><html><head><meta charset='utf-8'></head><body><main class='fb-document-root'><section class='fb-page' data-fb-page='1'><h1>Blueprint</h1></section></main></body></html>",
                    "authoring_css": "@page { size: letter; margin: 0.5in; }",
                },
                raw_text='{"summary":"visual"}',
                response_json={},
                duration_ms=125,
                input_tokens=260,
                output_tokens=210,
                request_id="req_visual_blueprint",
            )

        mock_run.side_effect = _mock_run

        with tempfile.TemporaryDirectory() as td:
            import fitz  # type: ignore
            from PIL import Image

            source_pdf = Path(td) / "source.pdf"
            logo_path = Path(td) / "logo.png"
            Image.new("RGB", (72, 32), "#5f2d91").save(logo_path)
            doc = fitz.open()
            page = doc.new_page(width=612, height=792)
            page.insert_image(fitz.Rect(72, 28, 144, 60), filename=str(logo_path))
            page.insert_text((72, 84), "Agreement Form")
            page.insert_text((72, 128), "Signature")
            page.draw_line((150, 130), (320, 130), width=1)
            page.insert_text((72, 172), "Accept terms")
            page.draw_rect(fitz.Rect(72, 180, 84, 192), width=1)
            doc.save(str(source_pdf))
            doc.close()

            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            result = run_claude_orchestrator_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_pdf),
                analysis_payload={
                    "schema": "org.the_librarian.analysis_result.v1",
                    "ok": True,
                    "inspect": {"page_count": 1},
                },
                work_dir=work_dir,
                artifact_store=store,
                model="claude-3-5-sonnet-latest",
            )

        visual_blueprint = captured_context.get("visual_blueprint")
        self.assertIsInstance(visual_blueprint, dict)
        self.assertEqual(visual_blueprint.get("page_count"), 1)
        self.assertTrue(result.get("visual_blueprint_artifact_path"))
        self.assertTrue(result.get("visual_asset_candidates_artifact_path"))
        artifact = Artifact.objects.filter(
            attempt=attempt,
            stage=StageName.ORCHESTRATION,
            path=result.get("visual_blueprint_artifact_path"),
        ).first()
        self.assertIsNotNone(artifact)
        self.assertTrue(Path(str(captured_context.get("scaffold_job_visual_map_json") or "")).exists())
        self.assertTrue(Path(str(captured_context.get("scaffold_job_visual_assets_json") or "")).exists())
        first_page = (visual_blueprint.get("pages") or [{}])[0]
        self.assertGreaterEqual(len(first_page.get("field_candidates") or []), 1)
        visual_assets = captured_context.get("visual_asset_candidates")
        self.assertIsInstance(visual_assets, dict)
        assert isinstance(visual_assets, dict)
        self.assertGreaterEqual(int(visual_assets.get("asset_count") or 0), 1)

    @patch("apps.jobs.services.ClaudeOrchestratorRunner.run")
    def test_run_claude_orchestrator_task_closes_task_when_report_authoring_missing(
        self, mock_run
    ):
        mock_run.return_value = ClaudeInvocationResult(
            model="claude-3-5-sonnet-latest",
            payload={
                "summary": "inspect source and update scaffold",
                "priority_actions": ["write report.py"],
                "risk_flags": [],
                "next_stage_recommendation": "verify",
                "confidence": 0.6,
            },
            raw_text='{"summary":"missing report authoring"}',
            response_json={},
            duration_ms=140,
            input_tokens=500,
            output_tokens=300,
            request_id="req_missing_report_py",
        )

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% missing report authoring task\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            result = run_claude_orchestrator_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_pdf),
                analysis_payload={
                    "schema": "org.the_librarian.analysis_result.v1",
                    "ok": True,
                },
                work_dir=work_dir,
                artifact_store=store,
                model="claude-3-5-sonnet-latest",
                max_retries=0,
            )
            task = Task.objects.get(attempt=attempt, name="claude_orchestrator_plan")

        self.assertFalse(result["ok"])
        self.assertFalse(result["authoring_generated"])
        self.assertEqual(result["authoring_blocked_reason"], "starter_scaffold_unchanged")
        self.assertEqual(task.status, TaskStatus.FAILED)
        self.assertIsNotNone(task.ended_at)
        self.assertTrue(
            AuditEvent.objects.filter(job=job, event_name="task.failed").exists()
        )

    @patch("apps.jobs.services._build_text_and_look_pass")
    @patch("apps.jobs.services._evaluate_text_and_look_veracity")
    @patch("apps.jobs.services.ClaudeOrchestratorRunner.run")
    def test_run_claude_orchestrator_task_uses_full_source_page_count_for_text_and_look(
        self,
        mock_run,
        mock_veracity,
        mock_text_and_look_pass,
    ):
        captured_max_pages: list[int] = []

        def _mock_text_and_look_pass(*, max_pages, **kwargs):
            captured_max_pages.append(int(max_pages))
            return {
                "schema": "org.the_librarian.text_and_look_pass.v1",
                "source_path": str(kwargs.get("source_path") or ""),
                "source_page_count": int(max_pages),
                "extractable_page_count": int(max_pages),
                "extractable_page_ratio": 1.0,
                "scan_likely": False,
                "multimodal_recommended": False,
                "page_snapshots": [
                    {
                        "page": 1,
                        "has_text": True,
                        "chars": 64,
                        "truncated": False,
                        "text": "Alpha beta gamma delta epsilon zeta eta theta.",
                        "source_method": "pypdf",
                        "pypdf_chars": 64,
                        "fitz_chars": 64,
                    }
                ],
                "spot_checks": [
                    {
                        "page": 1,
                        "quote": "Alpha beta gamma delta epsilon zeta eta theta.",
                        "quote_sha256": "q1",
                        "source_method": "pypdf",
                    }
                ],
                "source_page_previews": [],
            }

        mock_text_and_look_pass.side_effect = _mock_text_and_look_pass
        mock_veracity.return_value = {
            "schema": "org.the_librarian.text_and_look_veracity.v1",
            "deterministic_evidence_available": True,
            "required_spot_checks": 1,
            "matched_spot_checks": 1,
            "match_ratio": 1.0,
            "deterministic_ok": True,
            "page_count_ok": True,
            "checks": [],
        }
        mock_run.return_value = ClaudeInvocationResult(
            model="claude-3-5-sonnet-latest",
            payload={
                "summary": "author full report",
                "priority_actions": ["verify"],
                "risk_flags": [],
                "next_stage_recommendation": "verify",
                "confidence": 0.95,
                "report_py": _report_py_fixture("Full Page Count"),
            },
            raw_text='{"summary":"ok"}',
            response_json={},
            duration_ms=120,
            input_tokens=300,
            output_tokens=200,
            request_id="req_full_page_count",
        )

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            _write_valid_pdf(source_pdf, "full page count test")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            attempt = start_attempt(job, stage=StageName.ANALYSIS)
            work_dir = Path(td) / "work"
            store = LocalFilesystemArtifactStore(Path(td) / "artifact_store")

            result = run_claude_orchestrator_task(
                job=job,
                attempt=attempt,
                source_pdf_path=str(source_pdf),
                analysis_payload={
                    "schema": "org.the_librarian.analysis_result.v1",
                    "ok": True,
                    "inspect": {"page_count": 16},
                },
                work_dir=work_dir,
                artifact_store=store,
                model="claude-3-5-sonnet-latest",
            )

            text_and_look_artifact = Artifact.objects.filter(
                attempt=attempt,
                stage=StageName.ORCHESTRATION,
                path=result.get("text_and_look_artifact_path"),
            ).first()
            text_and_look_payload = (
                json.loads(Path(text_and_look_artifact.path).read_text(encoding="utf-8"))
                if text_and_look_artifact is not None
                else {}
            )

        self.assertEqual(captured_max_pages, [16])
        self.assertEqual(text_and_look_payload.get("source_page_count"), 16)

    def test_extract_embedded_style_css_is_merged_into_authoring_css(self):
        payload = {
            "summary": "inline style extraction test",
            "priority_actions": ["validate style extraction"],
            "risk_flags": [],
            "next_stage_recommendation": "verify",
            "confidence": 0.99,
            "authoring_html": (
                "<!doctype html><html><head>"
                "<style>body{font-size:11pt;}</style>"
                "</head><body><main>Style test</main></body></html>"
            ),
            "authoring_css": "a { color: #333; }",
        }

        html, css = _extract_orchestrator_authoring(payload)

        self.assertNotIn("<style", html.lower())
        self.assertNotIn("</style>", html.lower())
        self.assertIn("body{font-size:11pt;}", css)
        self.assertIn("a { color: #333; }", css)

    def test_extract_embedded_style_css_from_authoring_is_merged_when_css_missing(self):
        payload = {
            "summary": "inline style extraction fallback",
            "priority_actions": ["validate style-only authoring"],
            "risk_flags": [],
            "next_stage_recommendation": "verify",
            "confidence": 0.86,
            "authoring_html": (
                "<html><body><main><style>p{color:blue;}</style>Hi</main></body></html>"
            ),
            "authoring_css": "",
        }

        html, css = _extract_orchestrator_authoring(payload)

        self.assertNotIn("<style", html.lower())
        self.assertIn("p{color:blue;}", css)
        self.assertIn("<main>Hi</main>", html)


class TemplateOverlayAuthoringTests(TestCase):
    @patch("apps.jobs.services._extract_pdf_page_snapshots")
    @patch("apps.jobs.services._extract_pdf_page_text_via_fitz")
    def test_build_template_overlay_sets_title_and_signature_semantics(
        self, mock_extract_text, mock_extract_snapshots
    ):
        mock_extract_text.return_value = [
            "Signed and acknowledged by the authorized representative.",
            "Second page content.",
        ]
        mock_extract_snapshots.return_value = []

        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "DOC017_DataPolicy.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% overlay builder test\n")
            work_dir = Path(td) / "work"
            work_dir.mkdir(parents=True, exist_ok=True)

            payload = _build_template_overlay_authoring_inputs(
                source_path=source_pdf,
                analysis_payload={"inspect": {"page_count": 2}},
                work_dir=work_dir,
            )

            self.assertIsNotNone(payload)
            self.assertEqual(payload.get("document_title"), "DOC017_DataPolicy")
            self.assertTrue(payload.get("signature_cue_present"))

            html_text = Path(payload["overlay_html_path"]).read_text(encoding="utf-8")
            css_text = Path(payload["overlay_css_path"]).read_text(encoding="utf-8")
            self.assertIn("<title>DOC017_DataPolicy</title>", html_text)
            self.assertIn("data-fb-a11y-signature-status=\"present\"", html_text)
            self.assertIn("opacity: 0;", css_text)


class QualityGateEvaluatorTests(TestCase):
    def test_template_overlay_uses_adjusted_visual_threshold(self):
        result = evaluate_quality_gates(
            analysis_payload={
                "inspect": {"page_count": 1},
                "compliance": {"ok": True, "flags": []},
                "authoring": {"cav_generated": True},
            },
            verify_payload={
                "ok": True,
                "source_page_count": 1,
                "output_page_count": 1,
                "metrics": {
                    "text_similarity": 0.98,
                    "visual_similarity": 0.947,
                    "warning_count": 0,
                },
                "a11y": {"issue_count": 0},
                "observability": {"verify_template_overlay_enabled": True},
            },
        )
        self.assertEqual(result["thresholds"]["visual_similarity_min"], 0.945)
        visual_gate = next(
            gate
            for gate in result["gate_results"]
            if gate["gate_name"] == "parity_visual_similarity"
        )
        self.assertEqual(visual_gate["status"], "pass")

    def test_quality_gates_fail_on_authoring_metric_gaming(self):
        result = evaluate_quality_gates(
            analysis_payload={
                "inspect": {"page_count": 1},
                "compliance": {"ok": True, "flags": []},
                "authoring": {"cav_generated": True},
            },
            verify_payload={
                "ok": True,
                "source_page_count": 1,
                "output_page_count": 1,
                "metrics": {
                    "text_similarity": 0.99,
                    "visual_similarity": 0.99,
                    "warning_count": 0,
                },
                "a11y": {"issue_count": 0},
                "authoring_integrity": {
                    "metric_gaming_suspected": True,
                    "reason_codes": [
                        "runtime_preview_image_reference_detected",
                        "hidden_text_overlay_detected",
                    ],
                    "artifact_path": "/tmp/authoring.integrity.json",
                },
            },
        )
        self.assertEqual(result["overall_status"], "failed")
        integrity_gate = next(
            gate
            for gate in result["gate_results"]
            if gate["gate_name"] == "authoring_metric_gaming"
        )
        self.assertEqual(integrity_gate["status"], "fail")
        self.assertEqual(integrity_gate["severity"], "blocker")
        self.assertEqual(
            integrity_gate["details"]["reason_codes"],
            [
                "runtime_preview_image_reference_detected",
                "hidden_text_overlay_detected",
            ],
        )
        self.assertTrue(result["signals"]["authoring_metric_gaming_suspected"])


class DispatcherCommandTests(TestCase):
    def test_run_dispatcher_prefers_weighted_queue(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% dispatcher queue test\n")
            default_job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            high_job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="high",
            )
            call_command(
                "run_dispatcher",
                queues="high:3,default:1",
                once=True,
                skip_fullbleed=True,
                poll_seconds=0,
            )

            high_job.refresh_from_db()
            default_job.refresh_from_db()
            self.assertEqual(high_job.status, "succeeded")
            self.assertEqual(default_job.status, "queued")

    def test_run_dispatcher_fallback_to_secondary_queue(self):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% dispatcher fallback test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )
            call_command(
                "run_dispatcher",
                queues="high:3,default:1",
                once=True,
                skip_fullbleed=True,
                poll_seconds=0,
            )
            job.refresh_from_db()
            self.assertEqual(job.status, "succeeded")

    @patch("apps.jobs.management.commands.run_dispatcher.claim_next_queued_job")
    def test_run_dispatcher_retries_when_queue_claim_hits_db_lock(self, mock_claim):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% dispatcher lock retry test\n")
            job = enqueue_job(
                source_uri=source_pdf.as_uri(),
                source_sha256="",
                priority=100,
                queue="default",
            )

            state = {"calls": 0}

            def _side_effect(*args, **kwargs):
                if state["calls"] == 0:
                    state["calls"] += 1
                    raise OperationalError("database is locked")
                return job

            mock_claim.side_effect = _side_effect
            call_command(
                "run_dispatcher",
                queues="default:1",
                once=False,
                max_jobs=1,
                poll_seconds=0,
                skip_fullbleed=True,
            )
        self.assertEqual(mock_claim.call_count, 2)


class CorpusBatchCommandTests(TestCase):
    def test_run_corpus_batch_skip_fullbleed_writes_reports(self):
        with tempfile.TemporaryDirectory() as td:
            corpus_root = Path(td)
            file_root = corpus_root / "files" / "sample_repository"
            file_root.mkdir(parents=True, exist_ok=True)

            source_pdf_one = file_root / "DOC001_sample.pdf"
            source_pdf_two = file_root / "DOC002_sample.pdf"
            source_pdf_one.write_bytes(b"%PDF-1.4\n% batch test one\n")
            source_pdf_two.write_bytes(b"%PDF-1.4\n% batch test two\n")

            manifest_path = corpus_root / "manifest.json"
            manifest_payload = [
                {
                    "doc_id": "DOC001",
                    "source_repository": "sample_repository",
                    "scope_tier": "tier_1_automated",
                    "doc_type": "forms",
                    "relative_path": "files/sample_repository/DOC001_sample.pdf",
                    "pages": 1,
                    "scanned_likely": False,
                },
                {
                    "doc_id": "DOC002",
                    "source_repository": "sample_repository",
                    "scope_tier": "tier_1_automated",
                    "doc_type": "reports",
                    "relative_path": "files/sample_repository/DOC002_sample.pdf",
                    "pages": 1,
                    "scanned_likely": False,
                },
            ]
            manifest_path.write_text(
                json.dumps(manifest_payload, indent=2),
                encoding="utf-8",
            )

            report_json = corpus_root / "batch_report.json"
            report_csv = corpus_root / "batch_report.csv"
            call_command(
                "run_corpus_batch",
                manifest=str(manifest_path),
                corpus_root=str(corpus_root),
                skip_fullbleed=True,
                limit=1,
                report_out=str(report_json),
                report_csv_out=str(report_csv),
            )

            payload = json.loads(report_json.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], "org.the_librarian.batch_run_report.v1")
            self.assertEqual(payload["totals"]["selected_entries"], 1)
            self.assertEqual(payload["totals"]["processed"], 1)
            self.assertEqual(len(payload["documents"]), 1)
            self.assertEqual(payload["documents"][0]["doc_id"], "DOC001")
            self.assertIn(
                payload["documents"][0]["job_status"],
                {"succeeded", "ready", "needs_review"},
            )
            self.assertTrue(report_csv.exists())

    @patch("apps.jobs.management.commands.run_corpus_batch.execute_phase0_with_attempt_budget")
    def test_run_corpus_batch_aggregates_failure_labels_and_gate_failures(
        self, mock_execute
    ):
        with tempfile.TemporaryDirectory() as td:
            corpus_root = Path(td)
            file_root = corpus_root / "files" / "sample_repository"
            file_root.mkdir(parents=True, exist_ok=True)

            source_pdf = file_root / "DOC001_failure.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% batch failure test\n")

            gate_report_path = corpus_root / "quality_gate_report.json"
            gate_report_path.write_text(
                json.dumps(
                    {
                        "gate_results": [
                            {"gate_name": "parity_visual_similarity", "status": "fail"},
                            {"gate_name": "pmr_score", "status": "fail"},
                            {"gate_name": "parity_visual_similarity", "status": "fail"},
                        ]
                    }
                ),
                encoding="utf-8",
            )

            manifest_path = corpus_root / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    [
                        {
                            "doc_id": "DOC001",
                            "source_repository": "sample_repository",
                            "scope_tier": "tier_1_automated",
                            "doc_type": "forms",
                            "relative_path": "files/sample_repository/DOC001_failure.pdf",
                            "pages": 2,
                            "scanned_likely": False,
                        }
                    ],
                    indent=2,
                ),
                encoding="utf-8",
            )

            mock_execute.return_value = {
                "job_id": "job-mock",
                "job_status": "needs_review",
                "verify_ok": False,
                "quality_gate_status": "needs_review",
                "quality_gate_artifact_path": str(gate_report_path),
                "cav_generated": False,
                "authoring_mode": "primary_scaffold",
                "orchestrator_error": "mock orchestrator timeout",
                "attempt_budget_exhausted": True,
                "visual_similarity": 0.70,
                "text_similarity": 0.80,
                "pmr_score": 75.0,
                "pdf_ua_seed_ok": False,
            }

            report_json = corpus_root / "batch_report.json"
            report_csv = corpus_root / "batch_report.csv"
            call_command(
                "run_corpus_batch",
                manifest=str(manifest_path),
                corpus_root=str(corpus_root),
                report_out=str(report_json),
                report_csv_out=str(report_csv),
                require_cav=True,
                require_quality_passed=True,
                require_visual_similarity_min=0.95,
                require_text_similarity_min=0.97,
                require_pmr_score_min=90.0,
                require_pdf_ua_seed_ok=True,
            )

            payload = json.loads(report_json.read_text(encoding="utf-8"))
            labels = {item["label"] for item in payload["failure_groups"]}
            self.assertIn("job_status:needs_review", labels)
            self.assertIn("attempt_budget_exhausted", labels)
            self.assertIn("quality_gate:needs_review", labels)
            self.assertIn("orchestrator_error", labels)
            self.assertIn("missing_cav", labels)
            self.assertIn("required_quality_not_passed", labels)
            self.assertIn("visual_similarity_below_threshold", labels)
            self.assertIn("text_similarity_below_threshold", labels)
            self.assertIn("pmr_score_below_threshold", labels)
            self.assertIn("pdf_ua_seed_not_ok", labels)

            gate_names = {
                item["gate_name"] for item in payload.get("quality_gate_failures", [])
            }
            self.assertIn("parity_visual_similarity", gate_names)
            self.assertIn("pmr_score", gate_names)
            self.assertTrue(report_csv.exists())

    def test_run_corpus_batch_acceptance_profile_sanity5_limits_selection(self):
        with tempfile.TemporaryDirectory() as td:
            corpus_root = Path(td)
            file_root = corpus_root / "files" / "sample_repository"
            file_root.mkdir(parents=True, exist_ok=True)

            manifest_payload = []
            for idx in range(1, 7):
                source_pdf = file_root / f"DOC{idx:03d}_sample.pdf"
                source_pdf.write_bytes(f"%PDF-1.4\n% batch profile {idx}\n".encode("utf-8"))
                manifest_payload.append(
                    {
                        "doc_id": f"DOC{idx:03d}",
                        "source_repository": "sample_repository",
                        "scope_tier": "tier_1_automated" if idx % 2 else "tier_2_human_review",
                        "doc_type": "forms" if idx % 2 else "reports",
                        "relative_path": f"files/sample_repository/DOC{idx:03d}_sample.pdf",
                        "pages": idx,
                        "scanned_likely": bool(idx % 3 == 0),
                    }
                )

            manifest_path = corpus_root / "manifest.json"
            manifest_path.write_text(
                json.dumps(manifest_payload, indent=2),
                encoding="utf-8",
            )

            report_json = corpus_root / "batch_report.json"
            report_csv = corpus_root / "batch_report.csv"
            call_command(
                "run_corpus_batch",
                manifest=str(manifest_path),
                corpus_root=str(corpus_root),
                skip_fullbleed=True,
                acceptance_profile="sanity5",
                report_out=str(report_json),
                report_csv_out=str(report_csv),
            )

            payload = json.loads(report_json.read_text(encoding="utf-8"))
            self.assertEqual(payload["selection"]["acceptance_profile"], "sanity5")
            self.assertEqual(payload["totals"]["selected_entries"], 5)
            self.assertEqual(len(payload["documents"]), 5)
            self.assertTrue(payload["acceptance"]["enabled"])
            self.assertEqual(payload["acceptance"]["profile"], "sanity5")

    def test_run_corpus_batch_acceptance_profile_authoring_sanity_3_limits_selection(self):
        with tempfile.TemporaryDirectory() as td:
            corpus_root = Path(td)
            file_root = corpus_root / "files" / "sample_repository"
            file_root.mkdir(parents=True, exist_ok=True)

            manifest_payload = []
            for idx in range(1, 6):
                source_pdf = file_root / f"DOC{idx:03d}_sample.pdf"
                source_pdf.write_bytes(f"%PDF-1.4\n% batch profile {idx}\n".encode("utf-8"))
                manifest_payload.append(
                    {
                        "doc_id": f"DOC{idx:03d}",
                        "source_repository": "sample_repository",
                        "scope_tier": "tier_1_automated" if idx % 2 else "tier_2_human_review",
                        "doc_type": "forms" if idx % 2 else "reports",
                        "relative_path": f"files/sample_repository/DOC{idx:03d}_sample.pdf",
                        "pages": idx,
                        "scanned_likely": bool(idx % 2 == 0),
                    }
                )

            manifest_path = corpus_root / "manifest.json"
            manifest_path.write_text(
                json.dumps(manifest_payload, indent=2),
                encoding="utf-8",
            )

            report_json = corpus_root / "batch_report.json"
            report_csv = corpus_root / "batch_report.csv"
            call_command(
                "run_corpus_batch",
                manifest=str(manifest_path),
                corpus_root=str(corpus_root),
                skip_fullbleed=True,
                acceptance_profile="authoring_sanity_3",
                report_out=str(report_json),
                report_csv_out=str(report_csv),
            )

            payload = json.loads(report_json.read_text(encoding="utf-8"))
            self.assertEqual(payload["selection"]["acceptance_profile"], "authoring_sanity_3")
            self.assertEqual(payload["totals"]["selected_entries"], 3)
            self.assertEqual(len(payload["documents"]), 3)
            self.assertTrue(payload["acceptance"]["enabled"])
            self.assertEqual(payload["acceptance"]["profile"], "authoring_sanity_3")

    @patch("apps.jobs.management.commands.run_corpus_batch.execute_phase0_with_attempt_budget")
    def test_run_corpus_batch_acceptance_enforce_raises_on_false_pass(
        self, mock_execute
    ):
        with tempfile.TemporaryDirectory() as td:
            corpus_root = Path(td)
            file_root = corpus_root / "files" / "sample_repository"
            file_root.mkdir(parents=True, exist_ok=True)

            source_pdf = file_root / "DOC001_false_pass.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% batch acceptance failure test\n")

            manifest_path = corpus_root / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    [
                        {
                            "doc_id": "DOC001",
                            "source_repository": "sample_repository",
                            "scope_tier": "tier_1_automated",
                            "doc_type": "forms",
                            "relative_path": "files/sample_repository/DOC001_false_pass.pdf",
                            "pages": 2,
                            "scanned_likely": False,
                        }
                    ],
                    indent=2,
                ),
                encoding="utf-8",
            )

            mock_execute.return_value = {
                "job_id": "job-mock",
                "job_status": "ready",
                "verify_ok": True,
                "quality_gate_status": "passed",
                "cav_generated": True,
                "authoring_mode": "primary_scaffold",
                "output_pdf_path": "",
                "source_page_count": 2,
                "output_page_count": 1,
                "visual_similarity": 0.99,
            }

            report_json = corpus_root / "batch_report.json"
            report_csv = corpus_root / "batch_report.csv"
            with self.assertRaises(CommandError):
                call_command(
                    "run_corpus_batch",
                    manifest=str(manifest_path),
                    corpus_root=str(corpus_root),
                    acceptance_profile="sanity5",
                    acceptance_enforce=True,
                    report_out=str(report_json),
                    report_csv_out=str(report_csv),
                )

            payload = json.loads(report_json.read_text(encoding="utf-8"))
            acceptance_labels = {
                item["label"] for item in payload["acceptance"]["failures"]
            }
            self.assertIn("passed_without_output_pdf", acceptance_labels)
            self.assertIn("scaffold_fallback_marked_passed", acceptance_labels)
            self.assertIn("page_count_mismatch_marked_passed", acceptance_labels)


class ScaffoldLibraryAuthoringTests(TestCase):
    def test_ensure_scaffold_library_workspace_seeds_accessible_vendor_assets(self):
        with tempfile.TemporaryDirectory() as td:
            scaffold_root = Path(td) / "scaffold_library"
            with patch.dict(
                os.environ,
                {"THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR": str(scaffold_root)},
                clear=False,
            ):
                workspace = _ensure_scaffold_library_workspace()

            vendor_css_path = scaffold_root / "vendor" / "css" / "bootstrap.min.css"
            vendor_font_path = scaffold_root / "vendor" / "fonts" / "Inter-Variable.ttf"
            report_path = scaffold_root / "report.py"
            manifest_path = scaffold_root / "scaffold_library.manifest.json"

            reference_payload = _build_fullbleed_accessibility_scaffold_reference()
            if reference_payload.get("available"):
                self.assertTrue(vendor_css_path.exists())
                self.assertTrue(vendor_font_path.exists())
                self.assertIn("bootstrap=True", report_path.read_text(encoding="utf-8"))
            else:
                self.assertTrue((scaffold_root / "vendor").exists())
            self.assertEqual(workspace["vendor_dir"], str(scaffold_root / "vendor"))
            manifest_payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(
                manifest_payload["paths"]["vendor_dir"],
                str(scaffold_root / "vendor"),
            )
            seeded_files = set(manifest_payload.get("seeded_files") or [])
            if vendor_css_path.exists():
                self.assertIn(str(vendor_css_path), seeded_files)

    def test_build_scaffold_job_inputs_emits_visual_map_and_annotations(self):
        with tempfile.TemporaryDirectory() as td:
            import fitz  # type: ignore
            from PIL import Image

            source_pdf = Path(td) / "source.pdf"
            logo_path = Path(td) / "logo.png"
            Image.new("RGB", (72, 32), "#5f2d91").save(logo_path)
            doc = fitz.open()
            page = doc.new_page(width=612, height=792)
            page.insert_image(fitz.Rect(72, 28, 144, 60), filename=str(logo_path))
            page.insert_text((72, 84), "Applicant Name")
            page.draw_line((160, 86), (340, 86), width=1)
            page.insert_text((72, 132), "Signature")
            page.draw_line((150, 134), (320, 134), width=1)
            page.insert_text((72, 180), "Accept")
            page.draw_rect(fitz.Rect(72, 188, 84, 200), width=1)
            doc.save(str(source_pdf))
            doc.close()

            inputs = _build_scaffold_job_inputs(
                source_path=source_pdf,
                analysis_payload={"inspect": {"page_count": 1}},
                work_dir=Path(td) / "work",
            )
            self.assertIsInstance(inputs, dict)
            visual_map_path = Path(str(inputs.get("visual_map_path") or ""))
            self.assertTrue(visual_map_path.exists())
            payload = json.loads(visual_map_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], "org.the_librarian.visual_blueprint.v1")
            self.assertEqual(payload["page_count"], 1)
            self.assertGreaterEqual(len(payload["pages"][0].get("text_blocks") or []), 1)
            self.assertGreaterEqual(len(payload["pages"][0].get("field_candidates") or []), 1)
            self.assertGreaterEqual(len(payload["pages"][0].get("image_regions") or []), 1)
            annotation_path = Path(
                str(payload["pages"][0].get("annotation_image_path") or "")
            )
            self.assertTrue(annotation_path.exists())
            visual_assets_path = Path(str(inputs.get("visual_assets_path") or ""))
            self.assertTrue(visual_assets_path.exists())
            asset_payload = json.loads(visual_assets_path.read_text(encoding="utf-8"))
            self.assertEqual(asset_payload["schema"], "org.the_librarian.visual_asset_candidates.v1")
            self.assertGreaterEqual(int(asset_payload.get("asset_count") or 0), 1)
            first_asset = (asset_payload.get("assets") or [{}])[0]
            self.assertTrue(Path(str(first_asset.get("image_path") or "")).exists())

    def test_stage_scaffold_bundle_creates_per_job_report_entrypoint(self):
        with tempfile.TemporaryDirectory() as td:
            scaffold_root = Path(td) / "scaffold_library"
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% scaffold bundle test\n")
            html_path = Path(td) / "document.fallback.html"
            css_path = Path(td) / "document.fallback.css"
            html_path.write_text("<!doctype html><html><body><main></main></body></html>", encoding="utf-8")
            css_path.write_text("@page { size: letter; margin: 0.5in; }\n", encoding="utf-8")
            data_path = Path(td) / "document.data.json"
            layout_path = Path(td) / "document.layout.json"
            visual_map_path = Path(td) / "document.visual_map.json"
            data_path.write_text(
                json.dumps(
                    {
                        "schema": "org.the_librarian.scaffold_data.v1",
                        "document_title": "Test Document",
                        "pages": [{"page": 1, "text": "Hello world"}],
                    }
                ),
                encoding="utf-8",
            )
            layout_path.write_text(
                json.dumps(
                    {
                        "schema": "org.the_librarian.scaffold_layout.v1",
                        "page_count": 1,
                    }
                ),
                encoding="utf-8",
            )
            visual_map_path.write_text(
                json.dumps(
                    {
                        "schema": "org.the_librarian.visual_blueprint.v1",
                        "page_count": 1,
                        "pages": [{"page": 1, "field_candidates": [{"kind": "underline"}]}],
                    }
                ),
                encoding="utf-8",
            )

            with patch.dict(
                os.environ,
                {"THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR": str(scaffold_root)},
                clear=False,
            ):
                workspace = _ensure_scaffold_library_workspace()
                self.assertEqual(Path(workspace["root"]), scaffold_root)

                job = Job.objects.create(
                    source_uri=source_pdf.as_uri(),
                    queue="default",
                    status="running",
                    next_stage=StageName.VERIFY,
                )
                attempt = Attempt.objects.create(
                    job=job,
                    attempt_number=1,
                    status="running",
                    stage=StageName.VERIFY,
                )
                context = _stage_scaffold_job_bundle(
                    job=job,
                    attempt=attempt,
                    source_path=source_pdf,
                    scaffold_inputs={
                        "enabled": True,
                        "data_path": str(data_path),
                        "layout_path": str(layout_path),
                        "visual_map_path": str(visual_map_path),
                    },
                    template_overlay_config=None,
                    authoring_html_path=html_path,
                    authoring_css_path=css_path,
                )

            self.assertIsInstance(context, dict)
            job_report_path = Path(str(context.get("job_report_path") or ""))
            self.assertTrue(job_report_path.exists())
            self.assertIn(f"job_{job.id}", str(job_report_path.parent))
            self.assertEqual(job_report_path.name, "report.py")
            report_source = job_report_path.read_text(encoding="utf-8")
            compile(report_source, str(job_report_path), "exec")
            self.assertIn("JOB_ID", report_source)
            self.assertIn("document.data.json", report_source)

            report_data_path = Path(str(context.get("job_report_data_path") or ""))
            report_layout_path = Path(str(context.get("job_report_layout_path") or ""))
            report_visual_map_path = Path(str(context.get("job_report_visual_map_path") or ""))
            report_manifest_path = Path(str(context.get("job_report_manifest_path") or ""))
            self.assertTrue(report_data_path.exists())
            self.assertTrue(report_layout_path.exists())
            self.assertTrue(report_visual_map_path.exists())
            self.assertTrue(report_manifest_path.exists())

    def test_refresh_scaffold_attempt_workspace_recreates_clean_attempt_dir(self):
        with tempfile.TemporaryDirectory() as td:
            job_report_dir = Path(td) / "reports" / "job_x"
            attempt_dir = job_report_dir / "attempts" / "attempt_1"
            job_report_dir.mkdir(parents=True, exist_ok=True)
            (job_report_dir / "report.py").write_text(_report_py_fixture("Clean Attempt"), encoding="utf-8")
            (job_report_dir / "document.data.json").write_text('{"document_title":"Clean Attempt"}', encoding="utf-8")
            (job_report_dir / "components").mkdir(parents=True, exist_ok=True)
            (job_report_dir / "components" / "stale_job_component.py").write_text(
                "def stale() -> str:\n    return 'bad'\n",
                encoding="utf-8",
            )
            (attempt_dir / "__pycache__").mkdir(parents=True, exist_ok=True)
            (attempt_dir / "__pycache__" / "junk.pyc").write_bytes(b"junk")
            (attempt_dir / "components").mkdir(parents=True, exist_ok=True)
            (attempt_dir / "components" / "old_attempt_component.py").write_text(
                "def old() -> str:\n    return 'old'\n",
                encoding="utf-8",
            )
            (attempt_dir / "random.tmp").write_text("tmp", encoding="utf-8")

            snapshot = _refresh_scaffold_attempt_workspace(
                job_report_dir=job_report_dir,
                attempt_dir=attempt_dir,
                copy_job_local_modules=False,
            )

            self.assertEqual(Path(snapshot["attempt_dir"]), attempt_dir)
            self.assertTrue((attempt_dir / "report.py").exists())
            self.assertTrue((attempt_dir / "document.data.json").exists())
            self.assertFalse((attempt_dir / "random.tmp").exists())
            self.assertFalse((attempt_dir / "__pycache__").exists())
            self.assertFalse((attempt_dir / "components").exists())
            self.assertTrue((job_report_dir / "components" / "stale_job_component.py").exists())

    def test_stage_scaffold_bundle_resets_stale_job_report_mutable_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            scaffold_root = Path(td) / "scaffold_library"
            reports_root = scaffold_root / "reports"
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% reset bundle test\n")
            html_path = Path(td) / "document.fallback.html"
            css_path = Path(td) / "document.fallback.css"
            html_path.write_text("<!doctype html><html><body><main></main></body></html>", encoding="utf-8")
            css_path.write_text("@page { size: letter; margin: 0.5in; }\n", encoding="utf-8")
            data_path = Path(td) / "document.data.json"
            layout_path = Path(td) / "document.layout.json"
            data_path.write_text('{"document_title":"Reset Bundle"}', encoding="utf-8")
            layout_path.write_text('{"schema":"org.the_librarian.scaffold_layout.v1","page_count":1}', encoding="utf-8")

            with patch.dict(
                os.environ,
                {"THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR": str(scaffold_root)},
                clear=False,
            ):
                job = Job.objects.create(
                    source_uri=source_pdf.as_uri(),
                    queue="default",
                    status="running",
                    next_stage=StageName.VERIFY,
                )
                stale_job_report_dir = reports_root / f"job_{job.id}"
                (stale_job_report_dir / "components").mkdir(parents=True, exist_ok=True)
                (stale_job_report_dir / "components" / "old_component.py").write_text(
                    "def old() -> str:\n    return 'old'\n",
                    encoding="utf-8",
                )
                (stale_job_report_dir / "output").mkdir(parents=True, exist_ok=True)
                (stale_job_report_dir / "output" / "old.html").write_text(
                    "old",
                    encoding="utf-8",
                )

                attempt = Attempt.objects.create(
                    job=job,
                    attempt_number=1,
                    status="running",
                    stage=StageName.VERIFY,
                )
                context = _stage_scaffold_job_bundle(
                    job=job,
                    attempt=attempt,
                    source_path=source_pdf,
                    scaffold_inputs={
                        "enabled": True,
                        "data_path": str(data_path),
                        "layout_path": str(layout_path),
                    },
                    template_overlay_config=None,
                    authoring_html_path=html_path,
                    authoring_css_path=css_path,
                )

            self.assertIsInstance(context, dict)
            job_report_dir = Path(str(context.get("job_report_dir") or ""))
            self.assertFalse((job_report_dir / "components").exists())
            self.assertFalse((job_report_dir / "output").exists())
            self.assertTrue((job_report_dir / "report.py").exists())

    def test_materialize_scaffold_job_report_authoring_outputs_generated_html_css(self):
        with tempfile.TemporaryDirectory() as td:
            scaffold_root = Path(td) / "scaffold_library"
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% report materialize test\n")
            html_path = Path(td) / "document.fallback.html"
            css_path = Path(td) / "document.fallback.css"
            html_path.write_text("<!doctype html><html><body><main></main></body></html>", encoding="utf-8")
            css_path.write_text("@page { size: letter; margin: 0.5in; }\n", encoding="utf-8")
            data_path = Path(td) / "document.data.json"
            layout_path = Path(td) / "document.layout.json"
            data_path.write_text(
                json.dumps(
                    {
                        "schema": "org.the_librarian.scaffold_data.v1",
                        "document_title": "Materialize Report",
                        "pages": [{"page": 1, "text": "Generated through report.py"}],
                    }
                ),
                encoding="utf-8",
            )
            layout_path.write_text(
                json.dumps({"schema": "org.the_librarian.scaffold_layout.v1", "page_count": 1}),
                encoding="utf-8",
            )

            with patch.dict(
                os.environ,
                {"THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR": str(scaffold_root)},
                clear=False,
            ):
                job = Job.objects.create(
                    source_uri=source_pdf.as_uri(),
                    queue="default",
                    status="running",
                    next_stage=StageName.VERIFY,
                )
                attempt = Attempt.objects.create(
                    job=job,
                    attempt_number=1,
                    status="running",
                    stage=StageName.VERIFY,
                )
                context = _stage_scaffold_job_bundle(
                    job=job,
                    attempt=attempt,
                    source_path=source_pdf,
                    scaffold_inputs={
                        "enabled": True,
                        "data_path": str(data_path),
                        "layout_path": str(layout_path),
                    },
                    template_overlay_config=None,
                    authoring_html_path=html_path,
                    authoring_css_path=css_path,
                )
                result = _materialize_scaffold_job_report_authoring(
                    scaffold_bundle_context=context
                )

            self.assertIsInstance(result, dict)
            self.assertTrue(result.get("ok"))
            generated_html = Path(str(result.get("html_path") or ""))
            generated_css = Path(str(result.get("css_path") or ""))
            self.assertTrue(generated_html.exists())
            self.assertTrue(generated_css.exists())
            generated_text = generated_html.read_text(encoding="utf-8")
            self.assertIn("Materialize Report", generated_text)
            self.assertIn("Generated through report.py", generated_text)

    def test_materialize_scaffold_job_report_authoring_runs_from_attempt_workspace(self):
        with tempfile.TemporaryDirectory() as td:
            scaffold_root = Path(td) / "scaffold_library"
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% report attempt workspace test\n")
            html_path = Path(td) / "document.fallback.html"
            css_path = Path(td) / "document.fallback.css"
            html_path.write_text("<!doctype html><html><body><main></main></body></html>", encoding="utf-8")
            css_path.write_text("@page { size: letter; margin: 0.5in; }\n", encoding="utf-8")
            data_path = Path(td) / "document.data.json"
            layout_path = Path(td) / "document.layout.json"
            data_path.write_text(
                json.dumps(
                    {
                        "schema": "org.the_librarian.scaffold_data.v1",
                        "document_title": "Attempt Workspace",
                        "pages": [{"page": 1, "text": "Attempt-local render"}],
                    }
                ),
                encoding="utf-8",
            )
            layout_path.write_text(
                json.dumps({"schema": "org.the_librarian.scaffold_layout.v1", "page_count": 1}),
                encoding="utf-8",
            )

            with patch.dict(
                os.environ,
                {"THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR": str(scaffold_root)},
                clear=False,
            ):
                job = Job.objects.create(
                    source_uri=source_pdf.as_uri(),
                    queue="default",
                    status="running",
                    next_stage=StageName.VERIFY,
                )
                attempt = Attempt.objects.create(
                    job=job,
                    attempt_number=1,
                    status="running",
                    stage=StageName.VERIFY,
                )
                context = _stage_scaffold_job_bundle(
                    job=job,
                    attempt=attempt,
                    source_path=source_pdf,
                    scaffold_inputs={
                        "enabled": True,
                        "data_path": str(data_path),
                        "layout_path": str(layout_path),
                    },
                    template_overlay_config=None,
                    authoring_html_path=html_path,
                    authoring_css_path=css_path,
                )
                job_report_dir = Path(str(context.get("job_report_dir") or ""))
                (job_report_dir / "components").mkdir(parents=True, exist_ok=True)
                (job_report_dir / "components" / "custom_doc.py").write_text(
                    "\n".join(
                        [
                            "def build_html() -> str:",
                            "    return '<!doctype html><html><body><main>attempt workspace render</main></body></html>'",
                            "",
                        ]
                    ),
                    encoding="utf-8",
                )
                Path(str(context.get("job_report_path") or "")).write_text(
                    "\n".join(
                        [
                            "from pathlib import Path",
                            "from components.custom_doc import build_html",
                            "",
                            "ROOT = Path(__file__).resolve().parent",
                            "OUT = ROOT / 'output'",
                            "",
                            "def main() -> None:",
                            "    OUT.mkdir(parents=True, exist_ok=True)",
                            "    (OUT / 'document.generated.html').write_text(build_html(), encoding='utf-8')",
                            "    (OUT / 'document.generated.css').write_text('@page { size: letter; margin: 0.5in; }', encoding='utf-8')",
                            "    (OUT / 'report.run.json').write_text('{\"ok\": true}\\n', encoding='utf-8')",
                            "",
                            "if __name__ == '__main__':",
                            "    main()",
                            "",
                        ]
                    ),
                    encoding="utf-8",
                )

                result = _materialize_scaffold_job_report_authoring(
                    scaffold_bundle_context=context
                )

            self.assertIsInstance(result, dict)
            self.assertTrue(result.get("ok"))
            execution_dir = Path(str(result.get("report_dir") or ""))
            self.assertIn("attempt_1", str(execution_dir))
            self.assertTrue((execution_dir / "components" / "custom_doc.py").exists())
            self.assertFalse((job_report_dir / "output" / "document.generated.html").exists())
            self.assertIn(
                "attempt workspace render",
                Path(str(result.get("html_path") or "")).read_text(encoding="utf-8"),
            )

    def test_materialize_scaffold_job_report_authoring_normalizes_escaped_report_and_sets_pythonpath(self):
        with tempfile.TemporaryDirectory() as td:
            scaffold_root = Path(td) / "scaffold_library"
            report_dir = scaffold_root / "reports" / "job_test"
            component_dir = scaffold_root / "components"
            style_dir = scaffold_root / "styles"
            report_dir.mkdir(parents=True, exist_ok=True)
            component_dir.mkdir(parents=True, exist_ok=True)
            style_dir.mkdir(parents=True, exist_ok=True)
            (component_dir / "__init__.py").write_text("", encoding="utf-8")
            (style_dir / "__init__.py").write_text("", encoding="utf-8")
            (component_dir / "sample_doc.py").write_text(
                "\n".join(
                    [
                        "def build_html() -> str:",
                        "    return '<!doctype html><html><body><main>normalized materialization</main></body></html>'",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            (style_dir / "sample_doc.py").write_text(
                "\n".join(
                    [
                        "def build_css() -> str:",
                        "    return '@page { size: letter; margin: 0.5in; }'",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            report_py_path = report_dir / "report.py"
            report_py_path.write_text(
                (
                    "from pathlib import Path\\n"
                    "from components.sample_doc import build_html\\n"
                    "from styles.sample_doc import build_css\\n\\n"
                    "ROOT = Path(__file__).resolve().parent\\n"
                    "OUT = ROOT / 'output'\\n\\n"
                    "def main() -> None:\\n"
                    "    OUT.mkdir(parents=True, exist_ok=True)\\n"
                    "    (OUT / 'document.generated.html').write_text(build_html(), encoding='utf-8')\\n"
                    "    (OUT / 'document.generated.css').write_text(build_css(), encoding='utf-8')\\n"
                    "    (OUT / 'report.run.json').write_text('{\"ok\": true}\\n', encoding='utf-8')\\n\\n"
                    "if __name__ == '__main__':\\n"
                    "    main()\\n"
                ),
                encoding="utf-8",
            )

            result = _materialize_scaffold_job_report_authoring(
                scaffold_bundle_context={"job_report_path": str(report_py_path)}
            )

            self.assertIsInstance(result, dict)
            self.assertTrue(result.get("ok"))
            self.assertGreater(len(report_py_path.read_text(encoding="utf-8").splitlines()), 5)
            generated_html = Path(str(result.get("html_path") or ""))
            self.assertTrue(generated_html.exists())
            self.assertIn(
                "normalized materialization",
                generated_html.read_text(encoding="utf-8"),
            )

    def test_materialize_scaffold_job_report_authoring_creates_runtime_proxy_packages(self):
        with tempfile.TemporaryDirectory() as td:
            scaffold_root = Path(td) / "scaffold_library"
            report_dir = scaffold_root / "reports" / "job_test"
            component_dir = scaffold_root / "components"
            style_dir = scaffold_root / "styles"
            report_dir.mkdir(parents=True, exist_ok=True)
            component_dir.mkdir(parents=True, exist_ok=True)
            style_dir.mkdir(parents=True, exist_ok=True)
            (component_dir / "__init__.py").write_text("", encoding="utf-8")
            (style_dir / "__init__.py").write_text("", encoding="utf-8")
            (component_dir / "sample_doc.py").write_text(
                "\n".join(
                    [
                        "def build_html() -> str:",
                        "    return '<!doctype html><html><body><main>proxy package materialization</main></body></html>'",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            (style_dir / "sample_doc.py").write_text(
                "\n".join(
                    [
                        "def build_css() -> str:",
                        "    return '@page { size: letter; margin: 0.5in; }'",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            report_py_path = report_dir / "report.py"
            report_py_path.write_text(
                "\n".join(
                    [
                        "from pathlib import Path",
                        "from components.sample_doc import build_html",
                        "from styles.sample_doc import build_css",
                        "",
                        "ROOT = Path(__file__).resolve().parent",
                        "OUT = ROOT / 'output'",
                        "",
                        "def main() -> None:",
                        "    OUT.mkdir(parents=True, exist_ok=True)",
                        "    (OUT / 'document.generated.html').write_text(build_html(), encoding='utf-8')",
                        "    (OUT / 'document.generated.css').write_text(build_css(), encoding='utf-8')",
                        "",
                        "if __name__ == '__main__':",
                        "    main()",
                        "",
                    ]
                ),
                encoding="utf-8",
            )

            result = _materialize_scaffold_job_report_authoring(
                scaffold_bundle_context={"job_report_path": str(report_py_path)}
            )

            self.assertIsInstance(result, dict)
            self.assertTrue(result.get("ok"))
            self.assertTrue((report_dir / "components" / "__init__.py").exists())
            self.assertTrue((report_dir / "styles" / "__init__.py").exists())

            rerun = subprocess.run(
                [sys.executable, str(report_py_path)],
                cwd=str(report_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(rerun.returncode, 0, rerun.stderr)

    def test_materialize_scaffold_job_report_authoring_reports_invalid_python_preflight(self):
        with tempfile.TemporaryDirectory() as td:
            scaffold_root = Path(td) / "scaffold_library"
            report_dir = scaffold_root / "reports" / "job_test"
            report_components_dir = report_dir / "components"
            report_styles_dir = report_dir / "styles"
            report_dir.mkdir(parents=True, exist_ok=True)
            report_components_dir.mkdir(parents=True, exist_ok=True)
            report_styles_dir.mkdir(parents=True, exist_ok=True)
            (report_components_dir / "__init__.py").write_text("", encoding="utf-8")
            (report_styles_dir / "__init__.py").write_text("", encoding="utf-8")
            (report_components_dir / "broken_doc.py").write_text(
                "\n".join(
                    [
                        "def build_html() -> str:",
                        "    return '<main>broken</main>'",
                        "",
                        "BROKEN = {",
                        '    "bad"": "-"',
                        "}",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            (report_styles_dir / "broken_doc.py").write_text(
                "\n".join(
                    [
                        "def build_css() -> str:",
                        "    return '@page { size: letter; margin: 0.5in; }'",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            report_py_path = report_dir / "report.py"
            report_py_path.write_text(
                "\n".join(
                    [
                        "from pathlib import Path",
                        "from components.broken_doc import build_html",
                        "from styles.broken_doc import build_css",
                        "",
                        "ROOT = Path(__file__).resolve().parent",
                        "OUT = ROOT / 'output'",
                        "",
                        "def main() -> None:",
                        "    OUT.mkdir(parents=True, exist_ok=True)",
                        "    (OUT / 'document.generated.html').write_text(build_html(), encoding='utf-8')",
                        "    (OUT / 'document.generated.css').write_text(build_css(), encoding='utf-8')",
                        "",
                        "if __name__ == '__main__':",
                        "    main()",
                        "",
                    ]
                ),
                encoding="utf-8",
            )

            result = _materialize_scaffold_job_report_authoring(
                scaffold_bundle_context={"job_report_path": str(report_py_path)}
            )

            self.assertIsInstance(result, dict)
            self.assertFalse(result.get("ok"))
            self.assertIn("python preflight failed", str(result.get("error") or ""))
            compile_failure = result.get("compile_failure")
            self.assertIsInstance(compile_failure, dict)
            debug_paths = result.get("debug_paths")
            self.assertIsInstance(debug_paths, dict)
            self.assertTrue(Path(str(debug_paths.get("preflight_path") or "")).exists())
            self.assertTrue(Path(str(debug_paths.get("execution_report_path") or "")).exists())
            self.assertEqual(
                Path(str(compile_failure.get("file_path") or "")).name,
                "broken_doc.py",
            )
            self.assertTrue(int(compile_failure.get("line") or 0) >= 1)
            self.assertTrue(str(compile_failure.get("line_excerpt") or "").strip())

    @patch("apps.jobs.services._locate_accessible_scaffold_reference_artifacts")
    def test_write_stub_authoring_inputs_defaults_to_source_first_template(
        self,
        mock_locate_reference,
    ):
        with tempfile.TemporaryDirectory() as td:
            source_pdf = Path(td) / "source.pdf"
            source_pdf.write_bytes(b"%PDF-1.4\n% fallback source first test\n")
            scaffold_html = Path(td) / "accessibility_scaffold.html"
            scaffold_css = Path(td) / "accessibility_scaffold.css"
            scaffold_html.write_text(
                "<!doctype html><html><body><main><h1>ACCESSIBILITY SCAFFOLD MARKER</h1></main></body></html>",
                encoding="utf-8",
            )
            scaffold_css.write_text("body { color: #123456; }\n", encoding="utf-8")
            mock_locate_reference.return_value = (scaffold_html, scaffold_css)

            job = Job.objects.create(
                source_uri=source_pdf.as_uri(),
                queue="default",
                status="running",
                next_stage=StageName.VERIFY,
            )
            attempt = Attempt.objects.create(
                job=job,
                attempt_number=1,
                status="running",
                stage=StageName.VERIFY,
            )
            work_dir = Path(td) / "work"
            with patch.dict(
                os.environ,
                {"THE_LIBRARIAN_FALLBACK_REFERENCE_SCAFFOLD_ENABLED": "0"},
                clear=False,
            ):
                html_path, css_path, _, _ = write_stub_authoring_inputs(
                    job=job,
                    attempt=attempt,
                    source_path=source_pdf,
                    work_dir=work_dir,
                    analysis_payload={"inspect": {"page_count": 1}},
                    reason="unit_test",
                )
            rendered_html = html_path.read_text(encoding="utf-8")
            self.assertTrue(css_path.exists())
            self.assertNotIn("ACCESSIBILITY SCAFFOLD MARKER", rendered_html)
            self.assertIn("Compliant Alternative Version (Fallback)", rendered_html)
