import base64
import mimetypes
import uuid
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from django.conf import settings
from django.core.management import call_command
from django.db import transaction
from django.db.models import Count, Prefetch
from django.contrib import messages
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from rest_framework import status
from rest_framework import generics, permissions
from rest_framework.response import Response
from rest_framework.views import APIView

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
from .engine_feedback import EngineFeatureRequestStore
from .services import (
    _attempt_manifest_path,
    _ensure_attempt_manifest,
    _read_attempt_manifest,
    enqueue_job,
    execute_phase0_attempt,
    get_default_artifact_store,
    mark_attempt_failed,
    mark_job_failed,
    resolve_local_source_path,
    resume_job,
    start_job_review,
    submit_job_review,
)
from .storage import file_sha256
from .serializers import (
    JobCreateSerializer,
    JobDetailSerializer,
    JobListSerializer,
)


class JobListCreateAPIView(generics.ListCreateAPIView):
    permission_classes = [permissions.AllowAny]

    def get_queryset(self):
        queryset = Job.objects.select_related("policy").order_by("-created_at")
        status_value = self.request.query_params.get("status")
        queue_value = self.request.query_params.get("queue")
        if status_value:
            queryset = queryset.filter(status=status_value)
        if queue_value:
            queryset = queryset.filter(queue=queue_value)
        return queryset

    def get_serializer_class(self):
        if self.request.method == "POST":
            return JobCreateSerializer
        return JobListSerializer


class JobDetailAPIView(generics.RetrieveAPIView):
    permission_classes = [permissions.AllowAny]
    serializer_class = JobDetailSerializer
    lookup_field = "id"

    def get_queryset(self):
        return Job.objects.select_related("policy", "current_attempt", "best_attempt").prefetch_related(
            Prefetch(
                "attempts",
                queryset=Attempt.objects.prefetch_related(
                    Prefetch("tasks", queryset=Task.objects.order_by("created_at")),
                    Prefetch("artifacts", queryset=Artifact.objects.order_by("created_at")),
                    Prefetch("issues", queryset=Issue.objects.order_by("created_at")),
                ).order_by("-attempt_number"),
            )
        )


class JobResumeAPIView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request, id):
        job = get_object_or_404(Job, id=id)
        next_stage = request.data.get("next_stage")
        if next_stage is not None:
            next_stage = str(next_stage).strip() or None
        try:
            resumed = resume_job(job=job, next_stage=next_stage)
        except ValueError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        payload = JobDetailSerializer(resumed).data
        return Response(payload, status=status.HTTP_200_OK)


class JobReviewStartAPIView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request, id):
        job = get_object_or_404(Job, id=id)
        reason = str(request.data.get("reason") or "manual_review_start").strip()
        next_stage = request.data.get("next_stage")
        if next_stage is not None:
            next_stage = str(next_stage).strip() or None
        try:
            updated = start_job_review(job=job, reason=reason, next_stage=next_stage)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        payload = JobDetailSerializer(updated).data
        return Response(payload, status=status.HTTP_200_OK)


class JobReviewSubmitAPIView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request, id):
        job = get_object_or_404(Job, id=id)
        decision = str(request.data.get("decision") or "").strip().lower()
        note = str(request.data.get("note") or "").strip()
        next_stage = request.data.get("next_stage")
        if next_stage is not None:
            next_stage = str(next_stage).strip() or None
        try:
            updated = submit_job_review(
                job=job,
                decision=decision,
                note=note,
                next_stage=next_stage,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        payload = JobDetailSerializer(updated).data
        return Response(payload, status=status.HTTP_200_OK)


class ArtifactDownloadAPIView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request, id):
        artifact = get_object_or_404(Artifact, id=id)
        store_root = (Path(settings.BASE_DIR) / "runtime" / "artifacts").resolve()

        artifact_path = Path(artifact.path)
        if not artifact_path.is_absolute():
            artifact_path = store_root / artifact_path

        try:
            resolved = artifact_path.resolve(strict=True)
        except FileNotFoundError as exc:
            raise Http404("Artifact file not found.") from exc

        try:
            resolved.relative_to(store_root)
        except ValueError as exc:
            raise Http404("Artifact file path is outside configured store root.") from exc

        if not resolved.is_file():
            raise Http404("Artifact file not found.")

        response = FileResponse(
            resolved.open("rb"),
            as_attachment=True,
            filename=resolved.name,
            content_type=artifact.mime or None,
        )
        response["X-Artifact-Id"] = str(artifact.id)
        response["X-Artifact-Sha256"] = artifact.sha256
        return response


@require_POST
def enqueue_job_view(request):
    source_path_input = (request.POST.get("source_path") or "").strip()
    queue = (request.POST.get("queue") or "default").strip() or "default"
    priority_raw = (request.POST.get("priority") or "100").strip()
    uploaded_file = request.FILES.get("source_file")

    try:
        priority = int(priority_raw)
    except ValueError:
        messages.error(request, "priority must be an integer.")
        return redirect("queue")

    try:
        if uploaded_file is not None:
            uploads_dir = Path(settings.BASE_DIR) / "runtime" / "uploads"
            uploads_dir.mkdir(parents=True, exist_ok=True)
            safe_name = Path(uploaded_file.name).name
            upload_name = f"{uuid.uuid4().hex}_{safe_name}"
            destination = uploads_dir / upload_name
            with destination.open("wb") as out:
                for chunk in uploaded_file.chunks():
                    out.write(chunk)
            source_path = resolve_local_source_path(str(destination))
            metadata = {
                "launcher": "queue_html_form",
                "upload_filename": uploaded_file.name,
            }
        elif source_path_input:
            source_path = resolve_local_source_path(source_path_input)
            metadata = {"launcher": "queue_html_form"}
        else:
            raise ValueError("Provide source path or upload a PDF.")
    except (ValueError, FileNotFoundError) as exc:
        messages.error(request, str(exc))
        return redirect("queue")

    job = enqueue_job(
        source_uri=str(source_path),
        source_sha256=file_sha256(source_path),
        priority=priority,
        queue=queue,
        metadata=metadata,
    )
    messages.success(request, f"Queued job {job.id} on queue {job.queue}.")
    return redirect("job-detail", job_id=job.id)


def _form_bool(raw: str | None) -> bool:
    return (raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _optional_float(raw: str | None) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    return float(text)


def _optional_int(raw: str | None) -> int | None:
    text = str(raw or "").strip()
    if not text:
        return None
    return int(text)


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _runtime_root() -> Path:
    return Path(settings.BASE_DIR) / "runtime"


def _librarian_runs_root() -> Path:
    return _runtime_root() / "librarian_runs"


def _load_json_file(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(payload, dict):
        return payload
    return {}


def _serve_local_file(path: Path, *, content_type: str | None = None) -> FileResponse:
    try:
        resolved = path.resolve(strict=True)
    except FileNotFoundError as exc:
        raise Http404("File not found.") from exc
    if not resolved.is_file():
        raise Http404("File not found.")
    return FileResponse(
        resolved.open("rb"),
        as_attachment=True,
        filename=resolved.name,
        content_type=content_type,
    )


def _data_url_for_local_path(path: Path) -> str:
    resolved = path.resolve(strict=True)
    mime = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
    encoded = base64.b64encode(resolved.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _showcase_example_context() -> dict[str, Any]:
    job_id = "71db93ef-c01b-4907-ad6e-03f02bd0b87d"
    report_root = (
        Path(settings.BASE_DIR)
        / "control_plane"
        / "runtime"
        / "scaffold_library"
        / "reports"
        / f"job_{job_id}"
    )
    output_root = report_root / "output"
    source_image = (
        Path(settings.BASE_DIR)
        / "control_plane"
        / "runtime"
        / "artifacts"
        / "jobs"
        / job_id
        / "attempts"
        / "3"
        / "review"
        / "source_page_1.png"
    )
    output_image = output_root / "document.generated_page1.png"
    pdf_path = output_root / "document.generated.pdf"
    html_path = output_root / "document.generated.html"
    report_path = report_root / "report.py"

    exists = all(path.exists() for path in (source_image, output_image, pdf_path, report_path))
    context: dict[str, Any] = {
        "exists": exists,
        "job_id": job_id,
        "title": "Showcase Example",
        "subtitle": "Manual parity-corrected poster render using the same Fullbleed accessibility authoring stack.",
        "source_label": "Source poster",
        "output_label": "Corrected Fullbleed output",
        "source_path": str(source_image),
        "output_path": str(output_image),
        "pdf_path": str(pdf_path),
        "html_path": str(html_path),
        "report_path": str(report_path),
        "source_uri": source_image.resolve().as_uri() if source_image.exists() else "",
        "output_uri": output_image.resolve().as_uri() if output_image.exists() else "",
        "pdf_uri": pdf_path.resolve().as_uri() if pdf_path.exists() else "",
        "html_uri": html_path.resolve().as_uri() if html_path.exists() else "",
        "report_uri": report_path.resolve().as_uri() if report_path.exists() else "",
        "source_image_data_url": "",
        "output_image_data_url": "",
    }
    if exists:
        try:
            context["source_image_data_url"] = _data_url_for_local_path(source_image)
            context["output_image_data_url"] = _data_url_for_local_path(output_image)
        except OSError:
            context["exists"] = False
    return context


def _sorted_engine_feedback_requests(store: EngineFeatureRequestStore) -> list[dict[str, Any]]:
    requests = [
        item
        for item in (store.data.get("requests") or [])
        if isinstance(item, dict)
    ]
    return sorted(
        requests,
        key=lambda item: (
            -int(item.get("times_seen") or 0),
            str(item.get("last_seen_utc") or ""),
            str(item.get("title") or ""),
        ),
    )


def _source_display_fields(source_uri: str) -> tuple[str, str]:
    raw = str(source_uri or "").strip()
    if not raw:
        return "-", "-"
    path_text = raw
    try:
        parsed = urlparse(raw)
        if parsed.scheme in {"", "file"}:
            candidate = unquote(parsed.path or "")
            if parsed.scheme == "file" and candidate.startswith("/") and len(candidate) >= 3:
                if candidate[2] == ":":
                    candidate = candidate[1:]
            if candidate:
                path_text = candidate
    except Exception:
        path_text = raw
    try:
        source_name = Path(path_text).name or path_text
    except Exception:
        source_name = path_text
    source_tail = raw if len(raw) <= 140 else f"...{raw[-137:]}"
    return source_name, source_tail


def _attempt_manifest_summary(job: Job, attempt: Attempt | None) -> dict:
    if attempt is None:
        return {}
    manifest_path = _attempt_manifest_path(job, attempt)
    payload = _read_attempt_manifest(manifest_path)
    artifacts = payload.get("artifacts") if isinstance(payload.get("artifacts"), list) else []
    runtime_paths = (
        payload.get("runtime_paths")
        if isinstance(payload.get("runtime_paths"), list)
        else []
    )
    stage_summaries = (
        payload.get("stage_summaries")
        if isinstance(payload.get("stage_summaries"), dict)
        else {}
    )
    current = payload.get("current") if isinstance(payload.get("current"), dict) else {}
    return {
        "path": str(manifest_path),
        "exists": manifest_path.exists(),
        "artifact_count": len([item for item in artifacts if isinstance(item, dict)]),
        "runtime_path_count": len(
            [item for item in runtime_paths if isinstance(item, dict)]
        ),
        "stage_summary_count": len(
            [key for key in stage_summaries.keys() if str(key or "").strip()]
        ),
        "stage_names": [
            str(key)
            for key in stage_summaries.keys()
            if str(key or "").strip()
        ],
        "updated_ts": str(payload.get("updated_ts") or "").strip(),
        "attempt_status": str(current.get("attempt_status") or attempt.status or "").strip(),
        "attempt_stage": str(current.get("attempt_stage") or attempt.stage or "").strip(),
        "job_status": str(current.get("job_status") or job.status or "").strip(),
        "job_next_stage": str(current.get("job_next_stage") or job.next_stage or "").strip(),
    }


def _inspection_reason_codes_from_event(event: AuditEvent | None) -> list[str]:
    if event is None:
        return []
    payload = event.payload if isinstance(event.payload, dict) else {}
    raw_codes = payload.get("reason_codes")
    codes: list[str] = []
    if isinstance(raw_codes, list):
        for item in raw_codes:
            text = str(item or "").strip()
            if text and text not in codes:
                codes.append(text)
    if codes:
        return codes
    inspection_path_text = str(payload.get("inspection_path") or "").strip()
    if not inspection_path_text:
        return []
    inspection_payload = _load_json_file(Path(inspection_path_text))
    raw_codes = inspection_payload.get("deterministic_gate_reason_codes")
    if not isinstance(raw_codes, list):
        raw_codes = inspection_payload.get("deterministic_gate_failures")
    if not isinstance(raw_codes, list):
        return []
    for item in raw_codes:
        text = str(item or "").strip()
        if text and text not in codes:
            codes.append(text)
    return codes


def _artifact_entry(artifact: Artifact, label: str) -> dict:
    return {
        "id": str(artifact.id),
        "label": label,
        "path": str(artifact.path or ""),
        "name": Path(str(artifact.path or "")).name,
        "bytes": int(artifact.bytes or 0),
        "schema_id": str(artifact.schema_id or ""),
        "mime": str(artifact.mime or ""),
    }


def _runtime_path_entry(item: dict[str, Any], label: str | None = None) -> dict[str, Any]:
    path_text = str(item.get("path") or "").strip()
    return {
        "label": str(label or item.get("label") or "").strip() or Path(path_text).name,
        "path": path_text,
        "name": Path(path_text).name if path_text else "",
        "kind": str(item.get("kind") or "").strip(),
        "exists": bool(item.get("exists")),
    }


def _expand_runtime_dir_entries(
    entries: list[dict[str, Any]],
    *,
    include_predicate: Any | None = None,
) -> list[dict[str, Any]]:
    expanded: list[dict[str, Any]] = list(entries)
    seen = {str(item.get("path") or "").strip().lower() for item in entries}
    for entry in list(entries):
        if str(entry.get("kind") or "").strip().lower() != "dir":
            continue
        path_text = str(entry.get("path") or "").strip()
        if not path_text:
            continue
        root = Path(path_text)
        if not root.exists() or not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir(), key=lambda item: item.name.lower())
        except OSError:
            continue
        for child in children:
            if not child.is_file():
                continue
            if callable(include_predicate) and not include_predicate(child):
                continue
            child_entry = {
                "label": f"{entry.get('label')}/{child.name}",
                "path": str(child),
                "name": child.name,
                "kind": "file",
                "exists": True,
            }
            key = str(child).lower()
            if key in seen:
                continue
            seen.add(key)
            expanded.append(child_entry)
    expanded.sort(key=lambda item: str(item.get("label") or ""))
    return expanded


def _page_number_from_artifact_path(path_text: str) -> int | None:
    match = re.search(r"page[_-]?(\d+)\.(png|jpg|jpeg)$", str(path_text or ""), re.IGNORECASE)
    if not match:
        return None
    try:
        page_num = int(match.group(1))
    except Exception:
        return None
    return page_num if page_num > 0 else None


def _attempt_engine_observability(job: Job, attempt: Attempt) -> dict:
    review_artifacts = [
        artifact
        for artifact in attempt.artifacts.all()
        if str(artifact.stage or "") == StageName.REVIEW
    ]
    verify_artifacts = [
        artifact
        for artifact in attempt.artifacts.all()
        if str(artifact.stage or "") == StageName.VERIFY
    ]
    output_pdf: dict | None = None
    page_images: list[dict] = []
    source_page_images: list[dict] = []
    visual_blueprint_images: list[dict] = []
    engine_reports: list[dict] = []
    diagnostics: list[dict] = []
    review_diagnostics: list[dict] = []
    model_debug_artifacts: list[dict] = []
    model_debug_runtime_paths: list[dict] = []
    report_materialization_debug_artifacts: list[dict] = []
    report_materialization_runtime_paths: list[dict] = []
    authoring_component_files: list[dict] = []
    authoring_style_files: list[dict] = []
    authoring_outputs: list[dict] = []
    authoring_report_py: dict | None = None
    scaffold_runtime_paths: list[dict] = []

    engine_schema_labels = {
        "fullbleed.a11y.verify.v1": "A11y Verify Engine",
        "fullbleed.pmr.v1": "PMR Engine",
        "fullbleed.pdf.ua_seed_verify.v1": "PDF/UA Seed Verify",
        "fullbleed.pdf.reading_order_trace.v1": "Reading Order Trace",
        "fullbleed.pdf.structure_trace.v1": "PDF Structure Trace",
    }
    engine_suffix_labels = {
        ".verify.a11y_verify_engine.json": "A11y Verify Engine",
        ".verify.pmr_engine.json": "PMR Engine",
        ".verify.pdf_ua_seed_verify.json": "PDF/UA Seed Verify",
        ".verify.reading_order_trace.json": "Reading Order Trace",
        ".verify.reading_order_trace_render.json": "Reading Order Trace Render",
        ".verify.pdf_structure_trace.json": "PDF Structure Trace",
        ".verify.pdf_structure_trace_render.json": "PDF Structure Trace Render",
    }
    diagnostic_suffix_labels = {
        ".quality_gate_report.json": "Quality Gate Report",
        ".verify_payload.json": "Verify Payload",
        ".inspect_pdf.json": "Inspect PDF",
        ".parity_metrics.json": "Parity Metrics",
        ".verify.manifest.json": "Verify Manifest",
        ".verify.page_data.json": "Verify Page Data",
        ".verify.glyph_report.json": "Verify Glyph Report",
        ".verify.perf.json": "Verify Perf",
        ".verify.compose_plan.json": "Verify Compose Plan",
        ".verify.jit.log": "Verify JIT Log",
        ".stage_result.json": "Stage Result",
        ".repro.record.json": "Repro Record",
        ".sha256": "Output SHA256",
    }
    review_diagnostic_suffix_labels = {
        "document.visual_map.json": "Visual Map",
        "librarian.authoring.feedback.json": "Authoring Feedback",
        "librarian.authoring.text_and_look_pass.json": "Text and Look Pass",
        "librarian.authoring.text_and_look_veracity.iteration_1.json": "Text and Look Veracity",
    }

    for artifact in verify_artifacts:
        path_text = str(artifact.path or "")
        lower_path = path_text.lower()
        if output_pdf is None and str(artifact.mime or "") == "application/pdf":
            output_pdf = _artifact_entry(artifact, "Output PDF")
            continue
        if str(artifact.kind or "") == "image":
            page_number = _page_number_from_artifact_path(path_text)
            label = f"Page {page_number}" if page_number is not None else Path(path_text).name
            entry = _artifact_entry(artifact, label)
            entry["page_number"] = page_number
            page_images.append(entry)
            continue
        if str(artifact.schema_id or "") in engine_schema_labels:
            engine_reports.append(
                _artifact_entry(artifact, engine_schema_labels[str(artifact.schema_id or "")])
            )
            continue
        matched = False
        for suffix, label in engine_suffix_labels.items():
            if lower_path.endswith(suffix):
                engine_reports.append(_artifact_entry(artifact, label))
                matched = True
                break
        if matched:
            continue
        for suffix, label in diagnostic_suffix_labels.items():
            if lower_path.endswith(suffix):
                diagnostics.append(_artifact_entry(artifact, label))
                matched = True
                break
        if matched:
            continue
        if str(artifact.schema_id or "") in {
            "fullbleed.verify_result.v1",
            "fullbleed.inspect_pdf.v1",
            "org.the_librarian.quality_gate_report.v1",
            "org.the_librarian.obs.stage_result.v1",
        }:
            diagnostics.append(
                _artifact_entry(artifact, str(artifact.schema_id or "").strip())
            )

    for artifact in review_artifacts:
        path_text = str(artifact.path or "")
        lower_name = Path(path_text).name.lower()
        metadata = artifact.metadata if isinstance(artifact.metadata, dict) else {}
        artifact_group = str(metadata.get("artifact_group") or "").strip().lower()
        artifact_label = str(metadata.get("artifact_label") or "").strip() or Path(path_text).name
        if artifact_group == "model_debug":
            model_debug_artifacts.append(_artifact_entry(artifact, artifact_label))
            continue
        if artifact_group == "report_materialization_debug":
            report_materialization_debug_artifacts.append(
                _artifact_entry(artifact, artifact_label)
            )
            continue
        if str(artifact.kind or "") == "image" and lower_name.startswith("source_page_"):
            source_page_images.append(_artifact_entry(artifact, Path(path_text).name))
            continue
        if str(artifact.kind or "") == "image" and lower_name.startswith("visual_blueprint_page_"):
            visual_blueprint_images.append(_artifact_entry(artifact, Path(path_text).name))
            continue
        if lower_name in review_diagnostic_suffix_labels:
            review_diagnostics.append(
                _artifact_entry(artifact, review_diagnostic_suffix_labels[lower_name])
            )

    page_images.sort(
        key=lambda item: (
            item.get("page_number") is None,
            int(item.get("page_number") or 0),
            str(item.get("name") or ""),
        )
    )
    engine_reports.sort(key=lambda item: str(item.get("label") or ""))
    diagnostics.sort(key=lambda item: str(item.get("label") or ""))
    source_page_images.sort(key=lambda item: str(item.get("name") or ""))
    visual_blueprint_images.sort(key=lambda item: str(item.get("name") or ""))
    review_diagnostics.sort(key=lambda item: str(item.get("label") or ""))
    model_debug_artifacts.sort(key=lambda item: str(item.get("label") or ""))
    report_materialization_debug_artifacts.sort(key=lambda item: str(item.get("label") or ""))

    manifest_payload = _read_attempt_manifest(_attempt_manifest_path(job, attempt))
    stage_summaries = (
        manifest_payload.get("stage_summaries")
        if isinstance(manifest_payload.get("stage_summaries"), dict)
        else {}
    )
    verify_stage_observed = "verify" in stage_summaries
    runtime_paths = []
    scaffold_job_attempt_dir_path: Path | None = None
    for item in manifest_payload.get("runtime_paths") or []:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        lower_label = label.lower()
        lower_path = str(item.get("path") or "").strip().lower()
        if not label.startswith("verify_"):
            if (
                lower_label.startswith("model_debug_")
                or ".codex_debug." in lower_path
                or Path(lower_path).name.startswith("codex.")
            ):
                model_debug_runtime_paths.append(_runtime_path_entry(item, label))
                continue
            if (
                lower_label.startswith("report_materialization_")
                or "report.preflight" in lower_path
                or "report.exec" in lower_path
                or lower_path.endswith("report.run.json")
                or lower_path.endswith("document.generated.html")
                or lower_path.endswith("document.generated.css")
            ):
                report_materialization_runtime_paths.append(_runtime_path_entry(item, label))
                continue
            if label.startswith("scaffold_"):
                scaffold_entry = _runtime_path_entry(item, label)
                scaffold_runtime_paths.append(scaffold_entry)
                if label == "scaffold_job_attempt_dir" and scaffold_entry["path"]:
                    scaffold_job_attempt_dir_path = Path(scaffold_entry["path"])
            continue
        runtime_paths.append(_runtime_path_entry(item, label))
    runtime_paths.sort(key=lambda item: str(item.get("label") or ""))
    scaffold_runtime_paths.sort(key=lambda item: str(item.get("label") or ""))
    model_debug_runtime_paths.sort(key=lambda item: str(item.get("label") or ""))
    report_materialization_runtime_paths.sort(key=lambda item: str(item.get("label") or ""))
    model_debug_runtime_paths = _expand_runtime_dir_entries(
        model_debug_runtime_paths,
        include_predicate=lambda child: child.name.lower().startswith("codex."),
    )
    report_materialization_runtime_paths = _expand_runtime_dir_entries(
        report_materialization_runtime_paths,
        include_predicate=lambda child: (
            child.name.lower().startswith("report.")
            or child.name.lower().startswith("document.generated.")
        ),
    )

    if scaffold_job_attempt_dir_path and scaffold_job_attempt_dir_path.exists():
        report_py_path = scaffold_job_attempt_dir_path / "report.py"
        if report_py_path.exists():
            authoring_report_py = {
                "label": "report.py",
                "path": str(report_py_path),
                "name": report_py_path.name,
            }
        for candidate in sorted((scaffold_job_attempt_dir_path / "components").rglob("*.py")):
            if candidate.is_file():
                authoring_component_files.append(
                    {
                        "label": candidate.name,
                        "path": str(candidate),
                        "name": candidate.name,
                    }
                )
        for candidate in sorted((scaffold_job_attempt_dir_path / "styles").rglob("*.py")):
            if candidate.is_file():
                authoring_style_files.append(
                    {
                        "label": candidate.name,
                        "path": str(candidate),
                        "name": candidate.name,
                    }
                )
        for name, label in (
            ("document.generated.html", "Generated HTML"),
            ("document.generated.css", "Generated CSS"),
            ("report.run.json", "Report Run"),
        ):
            candidate = scaffold_job_attempt_dir_path / "output" / name
            if candidate.exists():
                authoring_outputs.append(
                    {
                        "label": label,
                        "path": str(candidate),
                        "name": candidate.name,
                    }
                )

    review_input_count = (
        len(source_page_images)
        + len(visual_blueprint_images)
        + len(review_diagnostics)
        + len(model_debug_artifacts)
        + len(model_debug_runtime_paths)
        + len(report_materialization_debug_artifacts)
        + len(report_materialization_runtime_paths)
    )
    authoring_workspace_available = bool(
        authoring_report_py
        or authoring_component_files
        or authoring_style_files
        or authoring_outputs
    )
    verify_outputs_available = bool(output_pdf and page_images)
    review_inputs_available = bool(
        source_page_images or visual_blueprint_images or review_diagnostics or authoring_workspace_available
    )

    availability_notes: list[str] = []
    if verify_stage_observed or verify_artifacts:
        if output_pdf is None:
            availability_notes.append("missing_output_pdf")
        if not page_images:
            availability_notes.append("missing_output_page_images")
        if not engine_reports:
            availability_notes.append("missing_engine_reports")
        if not diagnostics:
            availability_notes.append("missing_verify_diagnostics")
    else:
        availability_notes.append("verify_not_reached")
    if not source_page_images:
        availability_notes.append("missing_source_page_inputs")
    if not visual_blueprint_images and not review_diagnostics:
        availability_notes.append("missing_review_visual_inputs")
    if not authoring_workspace_available:
        availability_notes.append("missing_authoring_workspace")

    availability_mode = "missing"
    if verify_outputs_available:
        availability_mode = "verify_outputs"
    elif review_inputs_available:
        availability_mode = "review_inputs"

    return {
        "output_pdf": output_pdf,
        "page_images": page_images,
        "source_page_images": source_page_images,
        "visual_blueprint_images": visual_blueprint_images,
        "engine_reports": engine_reports,
        "diagnostics": diagnostics,
        "review_diagnostics": review_diagnostics,
        "model_debug_artifacts": model_debug_artifacts,
        "model_debug_runtime_paths": model_debug_runtime_paths,
        "report_materialization_debug_artifacts": report_materialization_debug_artifacts,
        "report_materialization_runtime_paths": report_materialization_runtime_paths,
        "authoring_report_py": authoring_report_py,
        "authoring_component_files": authoring_component_files,
        "authoring_style_files": authoring_style_files,
        "authoring_outputs": authoring_outputs,
        "scaffold_runtime_paths": scaffold_runtime_paths,
        "runtime_paths": runtime_paths,
        "verify_stage_observed": verify_stage_observed,
        "verify_outputs_available": verify_outputs_available,
        "review_inputs_available": review_inputs_available,
        "authoring_workspace_available": authoring_workspace_available,
        "available_for_librarian": verify_outputs_available or review_inputs_available,
        "availability_mode": availability_mode,
        "availability_notes": availability_notes,
        "verify_artifact_count": len(verify_artifacts),
        "review_input_count": review_input_count,
        "model_debug_artifact_count": len(model_debug_artifacts),
        "report_materialization_debug_artifact_count": len(
            report_materialization_debug_artifacts
        ),
    }


def _attempt_display_context(
    *,
    cycle_number: int,
    has_render_output: bool,
    render_attempt_number: int | None = None,
) -> dict:
    if has_render_output:
        number = int(render_attempt_number or 1)
        return {
            "kind": "attempt",
            "number": number,
            "label": f"Attempt #{number}",
            "detail": "rendered",
        }
    return {
        "kind": "cycle",
        "number": int(cycle_number),
        "label": f"Cycle #{int(cycle_number)}",
        "detail": "pre-render",
    }


def _attempt_has_render_output(attempt: Attempt | None) -> bool:
    if attempt is None:
        return False
    return Artifact.objects.filter(
        attempt=attempt,
        stage=StageName.VERIFY,
        kind="pdf",
    ).exists()


def _augment_librarian_progress_with_live_db_state(progress: dict[str, Any] | None) -> dict[str, Any]:
    payload = dict(progress or {})
    current_job_id = str(payload.get("current_job_id") or "").strip()
    if not current_job_id:
        return payload
    try:
        job = Job.objects.select_related("current_attempt").get(id=current_job_id)
    except Job.DoesNotExist:
        return payload

    current_attempt = job.current_attempt or job.attempts.filter(
        status=AttemptStatus.RUNNING
    ).order_by("-attempt_number").first()
    if current_attempt is None:
        return payload

    rendered_before = (
        Artifact.objects.filter(
            attempt__job=job,
            attempt__attempt_number__lt=current_attempt.attempt_number,
            stage=StageName.VERIFY,
            kind="pdf",
        )
        .values("attempt_id")
        .distinct()
        .count()
    )
    has_render_output = _attempt_has_render_output(current_attempt)
    render_attempt_number = int(rendered_before + 1)
    display = _attempt_display_context(
        cycle_number=int(current_attempt.attempt_number),
        has_render_output=has_render_output,
        render_attempt_number=render_attempt_number,
    )
    running_tasks = list(
        Task.objects.filter(
            attempt=current_attempt,
            status__in=[TaskStatus.RUNNING, TaskStatus.RETRYING, TaskStatus.PENDING],
        )
        .order_by("created_at")
        .values("name", "status", "stage", "retry_count", "max_retries")
    )

    payload["current_attempt_id"] = str(current_attempt.id)
    payload["current_attempt_number"] = int(current_attempt.attempt_number)
    payload["current_cycle_number"] = int(current_attempt.attempt_number)
    payload["current_render_attempt_number"] = render_attempt_number
    payload["current_attempt_kind"] = display.get("kind")
    payload["current_attempt_label"] = display.get("label")
    payload["current_attempt_status"] = current_attempt.status
    payload["current_attempt_stage"] = current_attempt.stage
    payload["current_attempt_has_render_output"] = bool(has_render_output)
    payload["current_tasks"] = running_tasks
    if running_tasks:
        payload["current_task_name"] = str(running_tasks[-1].get("name") or "")
    return payload


def _pid_is_running(pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return False
    if os.name == "nt":
        try:
            completed = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}"],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception:
            return False
        output = (completed.stdout or "") + "\n" + (completed.stderr or "")
        return str(pid) in output
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _extract_flag_value(command_line: str, flag: str) -> str:
    text = str(command_line or "")
    pattern = re.compile(rf"{re.escape(flag)}\s+(?:\"([^\"]+)\"|(\S+))")
    match = pattern.search(text)
    if not match:
        return ""
    return str(match.group(1) or match.group(2) or "").strip()


def _live_librarian_processes() -> list[dict[str, Any]]:
    processes: list[dict[str, Any]] = []
    if os.name == "nt":
        ps_script = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.Name -match '^python(\\.exe)?$' -and $_.CommandLine -match 'run_librarian' } | "
            "Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"
        )
        try:
            completed = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                check=False,
                capture_output=True,
                text=True,
                timeout=8,
            )
            raw = str(completed.stdout or "").strip()
            if raw:
                parsed = json.loads(raw)
                rows = parsed if isinstance(parsed, list) else [parsed]
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    pid = int(row.get("ProcessId") or 0)
                    command_line = str(row.get("CommandLine") or "").strip()
                    if pid <= 0 or not command_line:
                        continue
                    processes.append(
                        {
                            "pid": pid,
                            "command_line": command_line,
                            "run_id": _extract_flag_value(command_line, "--run-id"),
                            "status_path": _extract_flag_value(command_line, "--status-out"),
                            "report_path": _extract_flag_value(command_line, "--report-out"),
                        }
                    )
        except Exception:
            return []
    else:
        try:
            completed = subprocess.run(
                ["ps", "-ax", "-o", "pid=,command="],
                check=False,
                capture_output=True,
                text=True,
                timeout=8,
            )
            for line in str(completed.stdout or "").splitlines():
                line = line.strip()
                if not line or "run_librarian" not in line:
                    continue
                parts = line.split(None, 1)
                if len(parts) != 2:
                    continue
                pid = int(parts[0])
                command_line = parts[1].strip()
                processes.append(
                    {
                        "pid": pid,
                        "command_line": command_line,
                        "run_id": _extract_flag_value(command_line, "--run-id"),
                        "status_path": _extract_flag_value(command_line, "--status-out"),
                        "report_path": _extract_flag_value(command_line, "--report-out"),
                    }
                )
        except Exception:
            return []
    return [item for item in processes if _pid_is_running(int(item.get("pid") or 0))]


def _write_json_file(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")


def _terminate_process_tree(pid: int | None) -> tuple[bool, str]:
    if pid is None or pid <= 0:
        return False, "missing_pid"
    if os.name == "nt":
        completed = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        details = "\n".join(
            part.strip() for part in [completed.stdout or "", completed.stderr or ""] if part.strip()
        )
        stopped = not _pid_is_running(pid)
        if completed.returncode != 0 and not stopped:
            raise RuntimeError(details or f"taskkill failed for pid={pid} exit={completed.returncode}")
        return stopped or completed.returncode == 0, details
    try:
        os.kill(pid, 15)
    except OSError as exc:
        if not _pid_is_running(pid):
            return False, str(exc)
        raise
    return not _pid_is_running(pid), ""


@transaction.atomic
def _cleanup_stopped_librarian_job(*, active: dict, reason: str) -> dict:
    progress = active.get("progress") or {}
    current_job_id = str(progress.get("current_job_id") or "").strip()
    if not current_job_id:
        return {"job_cleaned": False, "reason": "missing_current_job_id"}

    try:
        job = Job.objects.select_related("current_attempt").get(id=current_job_id)
    except Job.DoesNotExist:
        return {"job_cleaned": False, "reason": "job_not_found", "job_id": current_job_id}

    running_attempts = list(job.attempts.filter(status=AttemptStatus.RUNNING).order_by("attempt_number"))
    running_tasks = list(
        Task.objects.filter(
            attempt__in=running_attempts,
            status__in=[TaskStatus.RUNNING, TaskStatus.RETRYING, TaskStatus.PENDING],
        )
        .select_related("attempt")
        .order_by("attempt__attempt_number", "created_at")
    )
    now = datetime.now(timezone.utc)

    for task in running_tasks:
        task.status = TaskStatus.SKIPPED
        task.ended_at = now
        task.error_code = task.error_code or "manual_stop"
        task.error_message = reason
        task.save(update_fields=["status", "ended_at", "error_code", "error_message", "updated_at"])
        AuditEvent.objects.create(
            event_name="task.skipped",
            job=job,
            attempt=task.attempt,
            task=task,
            status=task.status,
            severity="info",
            payload={"message": reason, "actor": "dashboard_stop"},
        )

    latest_attempt = running_attempts[-1] if running_attempts else job.current_attempt
    for attempt in running_attempts:
        attempt.status = AttemptStatus.CANCELED
        attempt.ended_at = now
        attempt.save(update_fields=["status", "ended_at", "updated_at"])
        _ensure_attempt_manifest(job=job, attempt=attempt)
        AuditEvent.objects.create(
            event_name="attempt.canceled",
            job=job,
            attempt=attempt,
            status=attempt.status,
            severity="info",
            payload={"message": reason, "actor": "dashboard_stop"},
        )

    if job.status == JobStatus.RUNNING or running_attempts:
        job.status = JobStatus.QUEUED
        job.next_stage = StageName.INGEST
        job.blocked_reason = ""
        job.current_attempt = None
        job.save(update_fields=["status", "next_stage", "blocked_reason", "current_attempt", "updated_at"])
        AuditEvent.objects.create(
            event_name="librarian.stopped",
            job=job,
            attempt=latest_attempt,
            status="stopped",
            severity="info",
            payload={"message": reason, "actor": "dashboard_stop"},
        )

    return {
        "job_cleaned": True,
        "job_id": str(job.id),
        "attempts_canceled": len(running_attempts),
        "tasks_skipped": len(running_tasks),
    }


def _librarian_state() -> dict:
    runs_root = _librarian_runs_root()
    active_path = runs_root / "active.json"
    active = _load_json_file(active_path)
    active_pid = int(active.get("pid") or 0) if str(active.get("pid") or "").isdigit() else None
    active_running = _pid_is_running(active_pid)
    if active and not active_running:
        active["running"] = False
    elif active:
        active["running"] = True
    if active:
        status_path_text = str(active.get("status_path") or "").strip()
        report_path_text = str(active.get("report_path") or "").strip()
        if status_path_text:
            active["progress"] = _load_json_file(Path(status_path_text))
        if report_path_text:
            active["report"] = _load_json_file(Path(report_path_text))

    latest = {}
    if runs_root.exists():
        candidates = sorted(
            [
                path
                for path in runs_root.glob("*.json")
                if path.name not in {"active.json"}
                and not path.name.endswith(".status.json")
            ],
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            latest = _load_json_file(candidates[0])
            if latest:
                latest["metadata_path"] = str(candidates[0])
                status_path_text = str(latest.get("status_path") or "").strip()
                report_path_text = str(latest.get("report_path") or "").strip()
                if status_path_text:
                    latest["progress"] = _load_json_file(Path(status_path_text))
                if report_path_text:
                    latest["report"] = _load_json_file(Path(report_path_text))

    return {
        "active": active,
        "latest": latest,
    }


def _tail_text_file(path: Path | None, *, max_lines: int = 80) -> list[str]:
    if path is None or not path.exists() or not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return lines
    return lines[-max_lines:]


def librarian_status_view(request):
    state = _librarian_state()
    active = dict(state.get("active") or {})
    latest = state.get("latest") or {}
    engine_feedback_store = EngineFeatureRequestStore()
    if active:
        active["progress"] = _augment_librarian_progress_with_live_db_state(
            active.get("progress") if isinstance(active.get("progress"), dict) else {}
        )
    target = active if active else latest

    stdout_path = Path(str(target.get("stdout_path") or "").strip()) if target.get("stdout_path") else None
    stderr_path = Path(str(target.get("stderr_path") or "").strip()) if target.get("stderr_path") else None

    payload = {
        "ok": True,
        "active": active,
        "latest": latest,
        "target": target,
        "running": bool(active.get("running")) if active else False,
        "events_tail": ((target.get("progress") or {}).get("events_tail") or []),
        "stdout_tail": _tail_text_file(stdout_path, max_lines=80),
        "stderr_tail": _tail_text_file(stderr_path, max_lines=40),
        "engine_feedback": {
            "summary": engine_feedback_store.status_summary(),
            "recent": engine_feedback_store.recent_requests(limit=5),
        },
    }
    return JsonResponse(payload, status=200)


@require_POST
def librarian_stop_view(request):
    runs_root = _librarian_runs_root()
    active_path = runs_root / "active.json"
    state = _librarian_state()
    active = state.get("active") or {}
    if not active and active_path.exists():
        active = _load_json_file(active_path)
        status_path_text = str(active.get("status_path") or "").strip()
        if status_path_text:
            active["progress"] = _load_json_file(Path(status_path_text))
    if not active:
        live_processes = _live_librarian_processes()
        if live_processes:
            live = live_processes[0]
            active = {
                "run_id": str(live.get("run_id") or ""),
                "pid": int(live.get("pid") or 0),
                "running": True,
                "status_path": str(live.get("status_path") or ""),
                "report_path": str(live.get("report_path") or ""),
            }
            status_path_text = str(active.get("status_path") or "").strip()
            if status_path_text:
                active["progress"] = _load_json_file(Path(status_path_text))
    if not active and not active_path.exists():
        messages.warning(request, "No active librarian run to stop.")
        return redirect("queue")

    run_id = str(active.get("run_id") or "").strip()
    pid = int(active.get("pid") or 0) if str(active.get("pid") or "").isdigit() else None
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    reason = "Librarian stopped from dashboard."

    stop_result = "already_inactive"
    stop_details = ""
    stop_ok = True
    if bool(active.get("running")) and pid:
        try:
            stopped, stop_details = _terminate_process_tree(pid)
            stop_result = "stopped" if stopped else "already_inactive"
        except Exception as exc:
            stop_ok = False
            stop_result = "stop_failed"
            stop_details = str(exc)

    cleanup_stats = _cleanup_stopped_librarian_job(active=active, reason=reason)

    metadata_path = runs_root / f"{run_id}.json" if run_id else None
    metadata = _load_json_file(metadata_path) if metadata_path else {}
    if not metadata:
        metadata = dict(active)
    metadata["running"] = False
    metadata["stop_requested_at_utc"] = now_iso
    metadata["stopped_at_utc"] = now_iso
    metadata["stop_result"] = stop_result
    metadata["stop_details"] = stop_details or None
    metadata["cleanup"] = cleanup_stats
    if metadata_path is not None:
        _write_json_file(metadata_path, metadata)

    status_path_text = str(active.get("status_path") or "").strip()
    if status_path_text:
        status_path = Path(status_path_text)
        status_payload = _load_json_file(status_path)
        if not status_payload:
            status_payload = {"run_id": run_id}
        status_payload["state"] = "stopped" if stop_ok else "stop_failed"
        status_payload["updated_at_utc"] = now_iso
        status_payload["stopped_at_utc"] = now_iso
        status_payload["last_action"] = "manual_stop"
        status_payload["stop_result"] = stop_result
        status_payload["stop_details"] = stop_details or None
        status_payload["cleanup"] = cleanup_stats
        _write_json_file(status_path, status_payload)

    if active_path.exists():
        active_path.unlink()

    if stop_ok:
        messages.success(
            request,
            f"Librarian stop issued: run_id={run_id or '-'} result={stop_result}.",
        )
    else:
        messages.error(
            request,
            f"Librarian stop failed for run_id={run_id or '-'}: {stop_details or 'unknown error'}.",
        )
    return redirect("queue")


def queue_view(request):
    status_filter = (request.GET.get("status") or "").strip()
    needs_review_only = (request.GET.get("needs_review_only") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    has_review_package = (request.GET.get("has_review_package") or "").strip()

    package_job_ids = Artifact.objects.filter(
        stage=StageName.REVIEW,
        schema_id="org.the_librarian.review_package.v1",
    ).values_list("attempt__job_id", flat=True)

    jobs_qs = Job.objects.select_related("policy", "current_attempt", "best_attempt")
    if status_filter:
        jobs_qs = jobs_qs.filter(status=status_filter)
    if needs_review_only:
        jobs_qs = jobs_qs.filter(status=JobStatus.NEEDS_REVIEW)
    if has_review_package == "1":
        jobs_qs = jobs_qs.filter(id__in=package_job_ids)
    elif has_review_package == "0":
        jobs_qs = jobs_qs.exclude(id__in=package_job_ids)

    jobs = list(jobs_qs.order_by("-created_at")[:200])
    latest_review_package_by_job: dict = {}
    latest_output_pdf_by_job: dict = {}
    latest_authoring_error_by_job: dict = {}
    latest_blocker_codes_by_job: dict = {}
    current_attempt_blocker_codes_by_job: dict = {}
    current_attempt_error_by_job: dict = {}
    rendered_attempt_counts_by_job: dict = {}
    current_attempt_render_output_ids: set = set()
    if jobs:
        job_ids = [job.id for job in jobs]
        current_attempt_ids = [job.current_attempt_id for job in jobs if job.current_attempt_id]
        render_count_rows = (
            Artifact.objects.filter(
                attempt__job_id__in=job_ids,
                stage=StageName.VERIFY,
                mime="application/pdf",
            )
            .values("attempt__job_id")
            .annotate(rendered_attempts=Count("attempt", distinct=True))
        )
        rendered_attempt_counts_by_job = {
            row["attempt__job_id"]: int(row["rendered_attempts"] or 0)
            for row in render_count_rows
        }
        package_artifacts = (
            Artifact.objects.filter(
                attempt__job_id__in=job_ids,
                stage=StageName.REVIEW,
                schema_id="org.the_librarian.review_package.v1",
            )
            .select_related("attempt__job")
            .order_by("attempt__job_id", "-created_at")
        )
        for artifact in package_artifacts:
            if artifact.attempt.job_id not in latest_review_package_by_job:
                latest_review_package_by_job[artifact.attempt.job_id] = artifact
        output_pdf_artifacts = (
            Artifact.objects.filter(
                attempt__job_id__in=job_ids,
                mime="application/pdf",
            )
            .exclude(stage=StageName.INGEST)
            .select_related("attempt__job")
            .order_by("attempt__job_id", "-created_at")
        )
        for artifact in output_pdf_artifacts:
            if artifact.attempt.job_id not in latest_output_pdf_by_job:
                latest_output_pdf_by_job[artifact.attempt.job_id] = artifact
        if current_attempt_ids:
            current_attempt_render_output_ids = set(
                Artifact.objects.filter(
                    attempt_id__in=current_attempt_ids,
                    stage=StageName.VERIFY,
                    mime="application/pdf",
                ).values_list("attempt_id", flat=True)
            )
            current_attempt_tasks = (
                Task.objects.filter(attempt_id__in=current_attempt_ids)
                .exclude(error_message="")
                .select_related("attempt__job")
                .order_by("attempt__job_id", "-updated_at", "-created_at")
            )
            for task in current_attempt_tasks:
                if task.attempt.job_id in current_attempt_error_by_job:
                    continue
                error_text = str(task.error_message or "").strip()
                if error_text:
                    current_attempt_error_by_job[task.attempt.job_id] = error_text
            current_attempt_authoring_events = (
                AuditEvent.objects.filter(
                    attempt_id__in=current_attempt_ids,
                    event_name__contains="report_authoring_missing",
                )
                .order_by("job_id", "-event_ts")
            )
            for event in current_attempt_authoring_events:
                if event.job_id in current_attempt_error_by_job:
                    continue
                payload = event.payload if isinstance(event.payload, dict) else {}
                current_attempt_error_by_job[event.job_id] = (
                    str(payload.get("materialization_error") or "").strip()
                    or str(payload.get("task_name") or "").strip()
                    or "report authoring failed"
                )
            current_attempt_inspection_events = (
                AuditEvent.objects.filter(
                    attempt_id__in=current_attempt_ids,
                    event_name="librarian.inspection",
                )
                .order_by("job_id", "-event_ts")
            )
            for event in current_attempt_inspection_events:
                if event.job_id in current_attempt_blocker_codes_by_job:
                    continue
                codes = _inspection_reason_codes_from_event(event)
                if codes:
                    current_attempt_blocker_codes_by_job[event.job_id] = codes
        authoring_error_events = AuditEvent.objects.filter(
            job_id__in=job_ids,
            event_name__contains="report_authoring_missing",
        ).order_by("job_id", "-event_ts")
        for event in authoring_error_events:
            if event.job_id in latest_authoring_error_by_job:
                continue
            payload = event.payload if isinstance(event.payload, dict) else {}
            latest_authoring_error_by_job[event.job_id] = (
                str(payload.get("materialization_error") or "").strip()
                or str(payload.get("task_name") or "").strip()
                or "report authoring failed"
            )
        inspection_events = AuditEvent.objects.filter(
            job_id__in=job_ids,
            event_name="librarian.inspection",
        ).order_by("job_id", "-event_ts")
        for event in inspection_events:
            if event.job_id in latest_blocker_codes_by_job:
                continue
            codes = _inspection_reason_codes_from_event(event)
            if codes:
                latest_blocker_codes_by_job[event.job_id] = codes
    for job in jobs:
        job.latest_review_package_artifact = latest_review_package_by_job.get(job.id)
        job.latest_output_pdf_artifact = latest_output_pdf_by_job.get(job.id)
        current_attempt_error = current_attempt_error_by_job.get(job.id, "")
        if current_attempt_error:
            job.latest_authoring_error = current_attempt_error
        elif job.current_attempt and job.current_attempt.status == AttemptStatus.RUNNING:
            job.latest_authoring_error = ""
        else:
            job.latest_authoring_error = latest_authoring_error_by_job.get(job.id, "")
        job.latest_blocker_reason_codes = current_attempt_blocker_codes_by_job.get(
            job.id
        ) or latest_blocker_codes_by_job.get(job.id, [])
        source_name, source_tail = _source_display_fields(str(job.source_uri))
        job.source_name = source_name
        job.source_uri_tail = source_tail
        job.current_attempt_manifest = _attempt_manifest_summary(job, job.current_attempt)
        if job.current_attempt is not None:
            has_render_output = job.current_attempt_id in current_attempt_render_output_ids
            render_attempt_number = (
                rendered_attempt_counts_by_job.get(job.id, 0)
                if has_render_output
                else None
            )
            job.current_attempt_display = _attempt_display_context(
                cycle_number=int(job.current_attempt.attempt_number),
                has_render_output=has_render_output,
                render_attempt_number=render_attempt_number,
            )
        else:
            job.current_attempt_display = {}
    librarian = _librarian_state()
    engine_feedback_store = EngineFeatureRequestStore()
    engine_feedback_summary = engine_feedback_store.status_summary()
    engine_feedback = {
        "summary": engine_feedback_summary,
        "recent": engine_feedback_store.recent_requests(limit=6),
        "view_url": "/jobs/engine-feedback",
        "export_json_url": "/jobs/engine-feedback/export/json",
        "export_ndjson_url": "/jobs/engine-feedback/export/ndjson",
        "export_md_url": "/jobs/engine-feedback/export/md",
    }
    showcase = _showcase_example_context()
    dashboard_status_counts = Counter(str(job.status or "").strip() for job in jobs)
    dashboard_stats = {
        "visible_jobs": len(jobs),
        "queued": int(dashboard_status_counts.get(JobStatus.QUEUED, 0)),
        "running": int(dashboard_status_counts.get(JobStatus.RUNNING, 0)),
        "needs_review": int(dashboard_status_counts.get(JobStatus.NEEDS_REVIEW, 0)),
        "ready": int(dashboard_status_counts.get(JobStatus.READY, 0)),
        "failed": int(dashboard_status_counts.get(JobStatus.FAILED, 0)),
        "with_output_pdf": sum(1 for job in jobs if job.latest_output_pdf_artifact),
        "with_review_package": sum(1 for job in jobs if job.latest_review_package_artifact),
        "engine_feedback_open": int(engine_feedback_summary.get("open_count") or 0),
    }
    run_defaults = {
        "queue": "bulk",
        "limit": 0,
        "orchestrator_provider": "codex-cli",
        "orchestrator_model": "gpt-5.3-codex",
        "attempts_per_touch": 2,
        "stay_on_job_until_ready": True,
        "max_attempts_until_ready": 0,
        "require_cav": True,
        "require_quality_passed": True,
        "require_pdf_ua_seed_ok": False,
        "require_visual_similarity_min": 0.95,
        "require_text_similarity_min": 0.97,
        "require_pmr_score_min": "",
        "early_stop_patience": 0,
        "early_stop_min_improvement": 0.0,
        "require_non_fallback_authoring": True,
        "require_scaffold_job_report": True,
        "librarian_model": "gpt-5.4",
        "librarian_effort": "xhigh",
        "memory_top_k": 8,
        "memory_max_events": 800,
        "memory_embedding_provider": "local",
        "memory_embedding_model": "",
        "memory_bootstrap_fullbleed_ui_kits": True,
        "memory_bootstrap_max_files": 160,
        "memory_bootstrap_root": "",
        "memory_path": "",
        "verify_emit_jit": False,
        "memory_reset": False,
        "memory_disable_embeddings": False,
        "memory_bootstrap_reset_source": False,
        "skip_librarian_model": False,
    }
    run_defaults.update(dict(librarian.get("active") or librarian.get("latest") or {}))
    return render(
        request,
        "jobs/queue.html",
        {
            "jobs": jobs,
            "status_options": JobStatus.choices,
            "librarian": librarian,
            "engine_feedback": engine_feedback,
            "showcase": showcase,
            "dashboard_stats": dashboard_stats,
            "run_defaults": run_defaults,
            "filters": {
                "status": status_filter,
                "needs_review_only": needs_review_only,
                "has_review_package": has_review_package,
            },
        },
    )


def engine_feedback_view(request):
    store = EngineFeatureRequestStore()
    summary = store.status_summary()
    requests = _sorted_engine_feedback_requests(store)
    return render(
        request,
        "jobs/engine_feedback.html",
        {
            "summary": summary,
            "requests": requests,
            "export_json_url": "/jobs/engine-feedback/export/json",
            "export_ndjson_url": "/jobs/engine-feedback/export/ndjson",
            "export_md_url": "/jobs/engine-feedback/export/md",
        },
    )


def engine_feedback_export_view(request, fmt: str):
    store = EngineFeatureRequestStore()
    fmt_normalized = str(fmt or "").strip().lower()
    if not store.state_path.exists():
        store.save()
    export_map = {
        "json": (store.state_path, "application/json"),
        "ndjson": (store.ledger_path, "application/x-ndjson"),
        "md": (store.markdown_path, "text/markdown; charset=utf-8"),
    }
    target = export_map.get(fmt_normalized)
    if target is None:
        raise Http404("Unknown export format.")
    path, content_type = target
    return _serve_local_file(path, content_type=content_type)


@require_POST
def pipeline_fresh_start_view(request):
    queue = (request.POST.get("queue_scope") or "").strip()
    keep_librarian_memory = _form_bool(request.POST.get("keep_librarian_memory"))
    keep_engine_feedback = _form_bool(request.POST.get("keep_engine_feedback"))

    state = _librarian_state()
    active = state.get("active") or {}
    live_processes = _live_librarian_processes()
    if (active and bool(active.get("running"))) or live_processes:
        pid_text = ""
        if live_processes:
            pid_text = f" (live pid {live_processes[0].get('pid')})"
        messages.warning(
            request,
            f"Stop the active librarian run before starting a fresh reset{pid_text}.",
        )
        return redirect("queue")

    try:
        call_kwargs: dict[str, Any] = {"yes": True}
        if queue:
            call_kwargs["queue"] = queue
        if keep_librarian_memory:
            call_kwargs["keep_librarian_memory"] = True
        if keep_engine_feedback:
            call_kwargs["keep_engine_feedback"] = True
        else:
            call_kwargs["reset_engine_feedback"] = True
        call_command("reset_pipeline_state", **call_kwargs)
    except Exception as exc:
        messages.error(request, f"Fresh start failed: {exc}")
        return redirect("queue")

    scope_label = queue or "all queues"
    preserved: list[str] = []
    cleared: list[str] = []
    if keep_librarian_memory:
        preserved.append("memory")
    if keep_engine_feedback:
        preserved.append("engine feedback")
    else:
        cleared.append("engine feedback")
    preserved_text = ", preserving " + " and ".join(preserved) if preserved else ""
    cleared_text = ", clearing " + " and ".join(cleared) if cleared else ""
    messages.success(
        request,
        f"Fresh start complete for {scope_label}{preserved_text}{cleared_text}.",
    )
    return redirect("queue")


@require_POST
def engine_feedback_clear_view(request):
    state = _librarian_state()
    active = state.get("active") or {}
    live_processes = _live_librarian_processes()
    if (active and bool(active.get("running"))) or live_processes:
        pid_text = ""
        if live_processes:
            pid_text = f" (live pid {live_processes[0].get('pid')})"
        messages.warning(
            request,
            f"Stop the active librarian run before clearing engine feedback{pid_text}.",
        )
        return redirect("queue")

    try:
        EngineFeatureRequestStore().reset()
    except Exception as exc:
        messages.error(request, f"Engine feedback clear failed: {exc}")
        return redirect("queue")

    messages.success(request, "Engine feedback cleared.")
    return redirect("queue")


@require_POST
def librarian_start_view(request):
    queue = (request.POST.get("queue") or "").strip()
    limit_raw = (request.POST.get("limit") or "").strip()
    enable_orchestrator = _form_bool(request.POST.get("enable_orchestrator"))
    orchestrator_provider = (
        request.POST.get("orchestrator_provider") or "codex-cli"
    ).strip() or "codex-cli"
    orchestrator_model = (
        request.POST.get("orchestrator_model") or "gpt-5.3-codex"
    ).strip() or "gpt-5.3-codex"
    librarian_model = (
        request.POST.get("librarian_model") or "gpt-5.4"
    ).strip() or "gpt-5.4"
    librarian_effort = (
        request.POST.get("librarian_effort") or "xhigh"
    ).strip() or "xhigh"
    librarian_cli_binary = (
        request.POST.get("librarian_cli_binary")
        or os.getenv("CODEX_CLI_BIN")
        or "codex"
    ).strip() or "codex"
    require_cav = _form_bool(request.POST.get("require_cav"))
    require_quality_passed = _form_bool(request.POST.get("require_quality_passed"))
    require_pdf_ua_seed_ok = _form_bool(request.POST.get("require_pdf_ua_seed_ok"))
    require_non_fallback_authoring = _form_bool(
        request.POST.get("require_non_fallback_authoring")
    )
    require_scaffold_job_report = _form_bool(
        request.POST.get("require_scaffold_job_report")
    )
    verify_emit_jit = _form_bool(request.POST.get("verify_emit_jit"))
    stay_on_job_until_ready = _form_bool(request.POST.get("stay_on_job_until_ready"))
    attempts_per_touch_raw = (request.POST.get("attempts_per_touch") or "2").strip()
    max_attempts_until_ready_raw = (
        request.POST.get("max_attempts_until_ready") or "0"
    ).strip()
    require_visual_similarity_min_raw = (
        request.POST.get("require_visual_similarity_min") or "0.95"
    ).strip()
    require_text_similarity_min_raw = (
        request.POST.get("require_text_similarity_min") or "0.97"
    ).strip()
    require_pmr_score_min_raw = (request.POST.get("require_pmr_score_min") or "").strip()
    early_stop_patience_raw = (request.POST.get("early_stop_patience") or "0").strip()
    early_stop_min_improvement_raw = (
        request.POST.get("early_stop_min_improvement") or "0.0"
    ).strip()
    skip_librarian_model = _form_bool(request.POST.get("skip_librarian_model"))
    memory_path = (request.POST.get("memory_path") or "").strip()
    memory_top_k_raw = (request.POST.get("memory_top_k") or "8").strip()
    memory_max_events_raw = (request.POST.get("memory_max_events") or "800").strip()
    memory_reset = _form_bool(request.POST.get("memory_reset"))
    memory_disable_embeddings = _form_bool(request.POST.get("memory_disable_embeddings"))
    memory_embedding_provider = (request.POST.get("memory_embedding_provider") or "local").strip().lower()
    memory_embedding_model = (request.POST.get("memory_embedding_model") or "").strip()
    memory_bootstrap_fullbleed_ui_kits = _form_bool(
        request.POST.get("memory_bootstrap_fullbleed_ui_kits")
    )
    memory_bootstrap_root = (request.POST.get("memory_bootstrap_root") or "").strip()
    memory_bootstrap_max_files_raw = (request.POST.get("memory_bootstrap_max_files") or "160").strip()
    memory_bootstrap_reset_source = _form_bool(request.POST.get("memory_bootstrap_reset_source"))

    if librarian_effort.lower() not in {"low", "medium", "high", "xhigh"}:
        messages.error(
            request, "librarian effort must be one of: low, medium, high, xhigh."
        )
        return redirect("queue")

    if limit_raw:
        try:
            limit = int(limit_raw)
        except ValueError:
            messages.error(request, "limit must be an integer.")
            return redirect("queue")
        if limit < 0:
            messages.error(request, "limit must be >= 0.")
            return redirect("queue")
    else:
        limit = 0

    try:
        attempts_per_touch = int(attempts_per_touch_raw)
    except ValueError:
        messages.error(request, "attempts_per_touch must be an integer.")
        return redirect("queue")
    if attempts_per_touch < 1:
        messages.error(request, "attempts_per_touch must be >= 1.")
        return redirect("queue")
    try:
        max_attempts_until_ready = int(max_attempts_until_ready_raw)
    except ValueError:
        messages.error(request, "max_attempts_until_ready must be an integer.")
        return redirect("queue")
    if max_attempts_until_ready < 0:
        messages.error(request, "max_attempts_until_ready must be >= 0.")
        return redirect("queue")
    if require_visual_similarity_min_raw:
        try:
            require_visual_similarity_min = float(require_visual_similarity_min_raw)
        except ValueError:
            messages.error(request, "require_visual_similarity_min must be a number.")
            return redirect("queue")
    else:
        require_visual_similarity_min = 0.95
    if require_visual_similarity_min is not None and not (
        0.0 <= require_visual_similarity_min <= 1.0
    ):
        messages.error(request, "require_visual_similarity_min must be between 0.0 and 1.0.")
        return redirect("queue")
    if require_text_similarity_min_raw:
        try:
            require_text_similarity_min = float(require_text_similarity_min_raw)
        except ValueError:
            messages.error(request, "require_text_similarity_min must be a number.")
            return redirect("queue")
    else:
        require_text_similarity_min = 0.97
    if require_text_similarity_min is not None and not (
        0.0 <= require_text_similarity_min <= 1.0
    ):
        messages.error(request, "require_text_similarity_min must be between 0.0 and 1.0.")
        return redirect("queue")
    try:
        require_pmr_score_min = _optional_float(require_pmr_score_min_raw)
    except ValueError:
        messages.error(request, "require_pmr_score_min must be a number.")
        return redirect("queue")
    if require_pmr_score_min is not None and not (0.0 <= require_pmr_score_min <= 100.0):
        messages.error(request, "require_pmr_score_min must be between 0.0 and 100.0.")
        return redirect("queue")
    try:
        early_stop_patience = int(early_stop_patience_raw)
    except ValueError:
        messages.error(request, "early_stop_patience must be an integer.")
        return redirect("queue")
    if early_stop_patience < 0:
        messages.error(request, "early_stop_patience must be >= 0.")
        return redirect("queue")
    try:
        early_stop_min_improvement = float(early_stop_min_improvement_raw)
    except ValueError:
        messages.error(request, "early_stop_min_improvement must be a number.")
        return redirect("queue")
    if early_stop_min_improvement < 0.0:
        messages.error(request, "early_stop_min_improvement must be >= 0.0.")
        return redirect("queue")

    try:
        memory_top_k = int(memory_top_k_raw)
    except ValueError:
        messages.error(request, "memory_top_k must be an integer.")
        return redirect("queue")
    if memory_top_k <= 0:
        messages.error(request, "memory_top_k must be >= 1.")
        return redirect("queue")

    try:
        memory_max_events = int(memory_max_events_raw)
    except ValueError:
        messages.error(request, "memory_max_events must be an integer.")
        return redirect("queue")
    if memory_max_events <= 0:
        messages.error(request, "memory_max_events must be >= 1.")
        return redirect("queue")
    try:
        memory_bootstrap_max_files = int(memory_bootstrap_max_files_raw)
    except ValueError:
        messages.error(request, "memory_bootstrap_max_files must be an integer.")
        return redirect("queue")
    if memory_bootstrap_max_files <= 0:
        messages.error(request, "memory_bootstrap_max_files must be >= 1.")
        return redirect("queue")

    allowed_embedding_providers = {"local", "sentence-transformers", "ollama", "openai", "auto", "lexical"}
    if memory_embedding_provider not in allowed_embedding_providers:
        messages.error(
            request,
            "memory_embedding_provider must be one of: local, sentence-transformers, ollama, openai, auto, lexical.",
        )
        return redirect("queue")

    state = _librarian_state()
    active = state.get("active") or {}
    if active and bool(active.get("running")):
        messages.warning(
            request,
            "A librarian run is already active. Wait for completion or stop it manually before starting another.",
        )
        return redirect("queue")

    run_id = f"librarian_{_utc_stamp()}"
    runs_root = _librarian_runs_root()
    runs_root.mkdir(parents=True, exist_ok=True)
    batch_reports_root = _runtime_root() / "batch_reports"
    batch_reports_root.mkdir(parents=True, exist_ok=True)

    report_path = batch_reports_root / f"{run_id}.json"
    stdout_path = runs_root / f"{run_id}.out.log"
    stderr_path = runs_root / f"{run_id}.err.log"
    metadata_path = runs_root / f"{run_id}.json"
    status_path = runs_root / f"{run_id}.status.json"
    active_path = runs_root / "active.json"

    command: list[str] = [
        sys.executable,
        "-u",
        "manage.py",
        "run_librarian",
        "--run-id",
        run_id,
        "--report-out",
        str(report_path),
        "--status-out",
        str(status_path),
        "--runner-binary",
        "fullbleed",
        "--orchestrator-provider",
        orchestrator_provider,
        "--orchestrator-model",
        orchestrator_model,
        "--librarian-cli-binary",
        librarian_cli_binary,
        "--librarian-model",
        librarian_model,
        "--librarian-effort",
        librarian_effort.lower(),
        "--attempts-per-touch",
        str(attempts_per_touch),
        "--max-attempts-until-ready",
        str(max_attempts_until_ready),
        "--memory-top-k",
        str(memory_top_k),
        "--memory-max-events",
        str(memory_max_events),
        "--memory-embedding-provider",
        memory_embedding_provider,
        "--memory-bootstrap-max-files",
        str(memory_bootstrap_max_files),
    ]
    if memory_embedding_model:
        command.extend(["--memory-embedding-model", memory_embedding_model])
    if memory_bootstrap_root:
        command.extend(["--memory-bootstrap-root", memory_bootstrap_root])
    if memory_path:
        command.extend(["--memory-path", memory_path])
    if queue:
        command.extend(["--queue", queue])
    if limit > 0:
        command.extend(["--limit", str(limit)])
    if stay_on_job_until_ready:
        command.append("--stay-on-job-until-ready")
    else:
        command.append("--no-stay-on-job-until-ready")
    if require_cav:
        command.append("--require-cav")
    else:
        command.append("--no-require-cav")
    if require_quality_passed:
        command.append("--require-quality-passed")
    else:
        command.append("--no-require-quality-passed")
    if require_pdf_ua_seed_ok:
        command.append("--require-pdf-ua-seed-ok")
    else:
        command.append("--no-require-pdf-ua-seed-ok")
    if require_visual_similarity_min is not None:
        command.extend(
            ["--require-visual-similarity-min", str(require_visual_similarity_min)]
        )
    if require_text_similarity_min is not None:
        command.extend(
            ["--require-text-similarity-min", str(require_text_similarity_min)]
        )
    if require_pmr_score_min is not None:
        command.extend(["--require-pmr-score-min", str(require_pmr_score_min)])
    command.extend(["--early-stop-patience", str(early_stop_patience)])
    command.extend(
        ["--early-stop-min-improvement", str(early_stop_min_improvement)]
    )
    if require_non_fallback_authoring:
        command.append("--require-non-fallback-authoring")
    else:
        command.append("--allow-fallback-authoring")
    if require_scaffold_job_report:
        command.append("--require-scaffold-job-report")
    else:
        command.append("--allow-missing-scaffold-job-report")
    if verify_emit_jit:
        command.append("--verify-emit-jit")
    if skip_librarian_model:
        command.append("--skip-librarian-model")
    if memory_reset:
        command.append("--memory-reset")
    if memory_disable_embeddings:
        command.append("--memory-disable-embeddings")
    if memory_bootstrap_fullbleed_ui_kits:
        command.append("--memory-bootstrap-fullbleed-ui-kits")
    else:
        command.append("--no-memory-bootstrap-fullbleed-ui-kits")
    if memory_bootstrap_reset_source:
        command.append("--memory-bootstrap-reset-source")

    creationflags = 0
    if os.name == "nt" and hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        creationflags |= subprocess.CREATE_NEW_PROCESS_GROUP

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    with stdout_path.open("w", encoding="utf-8") as stdout_handle, stderr_path.open(
        "w", encoding="utf-8"
    ) as stderr_handle:
        process = subprocess.Popen(
            command,
            cwd=str(settings.BASE_DIR),
            stdout=stdout_handle,
            stderr=stderr_handle,
            env=env,
            creationflags=creationflags,
        )

    metadata = {
        "run_id": run_id,
        "pid": process.pid,
        "started_at_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "queue": queue or None,
        "limit": limit,
        "requested_enable_orchestrator": bool(enable_orchestrator),
        "effective_enable_orchestrator": False,
        "effective_force_model_authoring": True,
        "orchestrator_provider": orchestrator_provider,
        "orchestrator_model": orchestrator_model,
        "attempts_per_touch": int(attempts_per_touch),
        "stay_on_job_until_ready": bool(stay_on_job_until_ready),
        "max_attempts_until_ready": int(max_attempts_until_ready),
        "require_cav": bool(require_cav),
        "require_quality_passed": bool(require_quality_passed),
        "require_pdf_ua_seed_ok": bool(require_pdf_ua_seed_ok),
        "require_visual_similarity_min": require_visual_similarity_min,
        "require_text_similarity_min": require_text_similarity_min,
        "require_pmr_score_min": require_pmr_score_min,
        "early_stop_patience": int(early_stop_patience),
        "early_stop_min_improvement": float(early_stop_min_improvement),
        "require_non_fallback_authoring": bool(require_non_fallback_authoring),
        "require_scaffold_job_report": bool(require_scaffold_job_report),
        "skip_librarian_model": bool(skip_librarian_model),
        "librarian_cli_binary": librarian_cli_binary,
        "librarian_model": librarian_model,
        "librarian_effort": librarian_effort.lower(),
        "memory_path": memory_path or None,
        "memory_top_k": int(memory_top_k),
        "memory_max_events": int(memory_max_events),
        "memory_reset": bool(memory_reset),
        "memory_disable_embeddings": bool(memory_disable_embeddings),
        "memory_embedding_provider": memory_embedding_provider,
        "memory_embedding_model": memory_embedding_model or None,
        "memory_bootstrap_fullbleed_ui_kits": bool(memory_bootstrap_fullbleed_ui_kits),
        "memory_bootstrap_root": memory_bootstrap_root or None,
        "memory_bootstrap_max_files": int(memory_bootstrap_max_files),
        "memory_bootstrap_reset_source": bool(memory_bootstrap_reset_source),
        "report_path": str(report_path),
        "status_path": str(status_path),
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "command": command,
    }
    metadata_path.write_text(
        json.dumps(metadata, indent=2, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )
    active_path.write_text(
        json.dumps(metadata, indent=2, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )

    messages.success(
        request,
        f"Librarian started: run_id={run_id}, pid={process.pid}. "
        f"Report: {report_path}",
    )
    return redirect("queue")


def job_detail_view(request, job_id):
    job = get_object_or_404(
        Job.objects.select_related("policy", "current_attempt", "best_attempt").prefetch_related(
            Prefetch(
                "attempts",
                queryset=Attempt.objects.prefetch_related(
                    Prefetch("tasks", queryset=Task.objects.order_by("created_at")),
                    Prefetch("artifacts", queryset=Artifact.objects.order_by("created_at")),
                    Prefetch("issues", queryset=Issue.objects.order_by("created_at")),
                ).order_by("-attempt_number"),
            )
        ),
        id=job_id,
    )
    review_artifacts = list(
        Artifact.objects.filter(attempt__job=job, stage=StageName.REVIEW)
        .select_related("attempt")
        .order_by("-created_at")
    )
    job.current_attempt_manifest = _attempt_manifest_summary(job, job.current_attempt)
    job.best_attempt_manifest = _attempt_manifest_summary(job, job.best_attempt)
    attempts = list(job.attempts.all())
    rendered_attempt_number = 0
    attempts_by_sequence = list(reversed(attempts))
    for attempt in attempts_by_sequence:
        attempt.manifest_summary = _attempt_manifest_summary(job, attempt)
        attempt.engine_observability = _attempt_engine_observability(job, attempt)
        has_render_output = bool(
            attempt.engine_observability.get("output_pdf")
            or attempt.engine_observability.get("verify_outputs_available")
        )
        if has_render_output:
            rendered_attempt_number += 1
        attempt.display = _attempt_display_context(
            cycle_number=int(attempt.attempt_number),
            has_render_output=has_render_output,
            render_attempt_number=rendered_attempt_number if has_render_output else None,
        )
    return render(
        request,
        "jobs/job_detail.html",
        {
            "job": job,
            "review_artifacts": review_artifacts,
            "attempts": attempts,
        },
    )


@require_POST
def job_action_view(request, job_id, action):
    job = get_object_or_404(Job, id=job_id)
    try:
        if action == "resume":
            next_stage = (request.POST.get("next_stage") or "").strip() or None
            resume_job(job=job, next_stage=next_stage)
            messages.success(request, "Job resumed.")
        elif action == "review_start":
            reason = (request.POST.get("reason") or "manual_review_start").strip()
            next_stage = (request.POST.get("next_stage") or "").strip() or None
            start_job_review(job=job, reason=reason, next_stage=next_stage)
            messages.success(request, "Job moved to needs_review.")
        elif action == "review_approve":
            next_stage = (request.POST.get("next_stage") or "").strip() or None
            note = (request.POST.get("note") or "").strip()
            submit_job_review(
                job=job,
                decision="approve",
                note=note,
                next_stage=next_stage,
            )
            messages.success(request, "Review approved; job re-queued.")
        elif action == "review_reject":
            note = (request.POST.get("note") or "").strip() or "Review rejected"
            next_stage = (request.POST.get("next_stage") or "").strip() or None
            submit_job_review(
                job=job,
                decision="reject",
                note=note,
                next_stage=next_stage,
            )
            messages.warning(request, "Review rejected; job marked failed.")
        elif action == "process_now":
            if job.status == JobStatus.RUNNING:
                raise ValueError("Cannot process a job already running.")
            source_path = resolve_local_source_path(job.source_uri)
            skip_fullbleed = _form_bool(request.POST.get("skip_fullbleed"))
            enforce_compliance = _form_bool(request.POST.get("enforce_compliance"))
            compliance_warn_needs_review = _form_bool(
                request.POST.get("compliance_warn_needs_review")
            )
            enable_orchestrator = _form_bool(request.POST.get("enable_orchestrator"))
            orchestrator_provider = (
                request.POST.get("orchestrator_provider") or "codex-cli"
            ).strip() or "codex-cli"
            orchestrator_model = (
                request.POST.get("orchestrator_model") or "gpt-5.3-codex"
            ).strip() or "gpt-5.3-codex"
            runner_binary = (request.POST.get("runner_binary") or "fullbleed").strip() or "fullbleed"
            artifact_store = get_default_artifact_store()
            try:
                summary = execute_phase0_attempt(
                    job=job,
                    source_path=source_path,
                    runner_binary=runner_binary,
                    artifact_store=artifact_store,
                    skip_fullbleed=skip_fullbleed,
                    enforce_compliance=enforce_compliance,
                    compliance_warn_needs_review=compliance_warn_needs_review,
                    enable_orchestrator=enable_orchestrator,
                    orchestrator_provider=orchestrator_provider,
                    orchestrator_model=orchestrator_model,
                )
            except Exception as exc:
                attempt = job.attempts.order_by("-created_at").first()
                if attempt is not None and attempt.status == AttemptStatus.RUNNING:
                    mark_attempt_failed(job, attempt, message=str(exc))
                elif job.status not in {JobStatus.BLOCKED, JobStatus.FAILED}:
                    mark_job_failed(job=job, message=str(exc))
                raise ValueError(f"Process-now failed: {exc}") from exc
            messages.success(
                request,
                f"Process-now completed: status={summary['job_status']} next_stage={summary['job_next_stage']}.",
            )
        else:
            messages.error(request, f"Unknown action: {action}")
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect("job-detail", job_id=job_id)
