from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.jobs.engine_feedback import EngineFeatureRequestStore
from apps.jobs.models import Artifact, Attempt, AttemptStatus, AuditEvent, Job, JobStatus, StageName
from apps.jobs.librarian_memory import LibrarianMemoryStore
from apps.jobs.services import (
    _attempt_manifest_path,
    _build_fullbleed_accessibility_scaffold_reference,
    _register_attempt_manifest_runtime_paths,
    _read_attempt_manifest,
    execute_phase0_with_attempt_budget,
    get_default_artifact_store,
    mark_job_ready,
    resolve_local_source_path,
    set_job_checkpoint,
)
from apps.jobs.storage import file_sha256
from apps.runner import CodexRunner, CodexRunnerError


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _latest_attempt(job: Job) -> Attempt | None:
    return job.current_attempt or job.attempts.order_by("-attempt_number").first()


def _expected_scaffold_paths(job: Job) -> dict[str, Any]:
    library_root = _scaffold_library_root()
    reports_dir = library_root / "reports"
    job_report_dir = reports_dir / f"job_{job.id}"
    expected = {
        "scaffold_library_root": str(library_root),
        "reports_dir": str(reports_dir),
        "job_report_dir": str(job_report_dir),
        "job_report_py": str(job_report_dir / "report.py"),
        "job_report_manifest_json": str(job_report_dir / "report.manifest.json"),
        "job_report_data_json": str(job_report_dir / "document.data.json"),
        "job_report_layout_json": str(job_report_dir / "document.layout.json"),
        "job_report_visual_map_json": str(job_report_dir / "document.visual_map.json"),
        "attempts_dir": str(job_report_dir / "attempts"),
        "required_authoring_artifacts": [
            "report.py",
            "document.data.json",
            "document.layout.json",
        ],
    }
    required_checks = {
        "report.py": (job_report_dir / "report.py").exists(),
        "document.data.json": (job_report_dir / "document.data.json").exists(),
        "document.layout.json": (job_report_dir / "document.layout.json").exists(),
    }
    expected["readiness"] = {
        "job_report_dir_exists": job_report_dir.exists(),
        "required_existing": required_checks,
        "required_missing": [
            name for name, exists in required_checks.items() if not bool(exists)
        ],
    }
    return expected


def _scaffold_bootstrap_contract(job: Job, attempt: Attempt | None = None) -> dict[str, Any]:
    expected = _expected_scaffold_paths(job)
    job_report_dir = Path(str(expected.get("job_report_dir") or "").strip())
    attempt_number = int(attempt.attempt_number) if attempt is not None else 1
    attempt_dir = job_report_dir / "attempts" / f"attempt_{attempt_number}"
    output_dir = attempt_dir / "output"
    reference = _build_fullbleed_accessibility_scaffold_reference()
    required_missing = (
        ((expected.get("readiness") or {}) if isinstance(expected.get("readiness"), dict) else {})
        .get("required_missing")
        or []
    )
    scaffold_missing = bool(required_missing)
    return {
        "bootstrap_required": scaffold_missing,
        "generator": {
            "kind": "accessible_scaffold_seed",
            "command_template": str(reference.get("command") or "fullbleed new accessible <destination>"),
            "template_path": str(reference.get("template_path") or ""),
            "reference_root": str(reference.get("reference_root") or ""),
            "runtime_fixture_dir": str(reference.get("runtime_fixture_dir") or ""),
            "job_report_dir": str(job_report_dir),
            "attempt_report_dir": str(attempt_dir),
        },
        "required_outputs": {
            "job_report_py": str(expected.get("job_report_py") or ""),
            "job_report_data_json": str(expected.get("job_report_data_json") or ""),
            "job_report_layout_json": str(expected.get("job_report_layout_json") or ""),
            "job_report_visual_map_json": str(expected.get("job_report_visual_map_json") or ""),
        },
        "planned_outputs": {
            "generated_html": str(output_dir / "document.generated.html"),
            "generated_css": str(output_dir / "document.generated.css"),
            "report_run_json": str(output_dir / "report.run.json"),
            "verify_output_pdf": str(_attempt_runtime_dir_local(job, _placeholder_attempt(attempt_number)) / "verify.output.pdf"),
            "verify_page_images_dir": str(_attempt_runtime_dir_local(job, _placeholder_attempt(attempt_number)) / "verify.output.verify.images"),
        },
        "readiness": {
            "required_missing": list(required_missing),
            "next_required_action": "bootstrap_job_scaffold_bundle" if scaffold_missing else "materialize_and_verify",
        },
        "bootstrap_activation": _bootstrap_activation_state(
            expected=expected,
            attempt=attempt,
        ),
        "reference_support": {
            "engine_bootstrap_support": list(reference.get("engine_bootstrap_support") or []),
            "expected_artifacts": list(reference.get("expected_artifacts") or []),
        },
    }


def _safe_json_payload(path_like: str | Path | None) -> dict[str, Any]:
    text = str(path_like or "").strip()
    if not text:
        return {}
    path = Path(text)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _read_text_payload(path_like: str | Path | None, *, max_chars: int = 250000) -> str:
    text = str(path_like or "").strip()
    if not text:
        return ""
    path = Path(text)
    if not path.exists():
        return ""
    try:
        return path.read_text(encoding="utf-8")[: max(max_chars, 0)]
    except Exception:
        return ""


def _bootstrap_enabled_in_report(report_path: Path | None) -> bool | None:
    if report_path is None or not report_path.exists():
        return None
    try:
        text = report_path.read_text(encoding="utf-8")
    except Exception:
        return None
    return "bootstrap=True" in text


def _bootstrap_activation_state(
    *,
    expected: dict[str, Any],
    attempt: Attempt | None,
) -> dict[str, Any]:
    scaffold_root = _scaffold_library_root()
    runtime_report_path = scaffold_root / "report.py"
    runtime_vendor_css_path = scaffold_root / "vendor" / "css" / "bootstrap.min.css"
    job_report_path = Path(str(expected.get("job_report_py") or "").strip())
    attempt_report_path = None
    if attempt is not None:
        attempt_report_path = (
            Path(str(expected.get("job_report_dir") or "").strip())
            / "attempts"
            / f"attempt_{attempt.attempt_number}"
            / "report.py"
        )
    runtime_enabled = _bootstrap_enabled_in_report(runtime_report_path)
    job_enabled = _bootstrap_enabled_in_report(job_report_path)
    attempt_enabled = _bootstrap_enabled_in_report(attempt_report_path)
    any_enabled = any(flag is True for flag in (attempt_enabled, job_enabled, runtime_enabled))
    vendor_exists = runtime_vendor_css_path.exists()
    status = "active" if any_enabled and vendor_exists else "available_but_inactive"
    if not vendor_exists:
        status = "missing_vendor_asset"
    return {
        "runtime_scaffold_report_path": str(runtime_report_path),
        "runtime_scaffold_bootstrap_enabled": runtime_enabled,
        "runtime_vendor_css_path": str(runtime_vendor_css_path),
        "runtime_vendor_css_exists": vendor_exists,
        "job_report_bootstrap_enabled": job_enabled,
        "attempt_report_bootstrap_enabled": attempt_enabled,
        "status": status,
        "activation_hint": (
            "Use bootstrap=True on the Document decorator/report seed and keep vendor/css/bootstrap.min.css available in the scaffold workspace."
        ),
    }


def _attempt_runtime_dir_local(job: Job, attempt: Attempt) -> Path:
    return (
        Path(settings.BASE_DIR)
        / "runtime"
        / "jobs"
        / f"job_{job.id}"
        / f"attempt_{attempt.attempt_number}"
    )


def _planned_materialization_artifacts(job: Job, attempt: Attempt) -> dict[str, Any]:
    expected = _expected_scaffold_paths(job)
    job_report_dir = Path(str(expected.get("job_report_dir") or "").strip())
    attempt_dir = job_report_dir / "attempts" / f"attempt_{attempt.attempt_number}"
    output_dir = attempt_dir / "output"

    def _entry(path: Path, *, producer_stage: str = StageName.REVIEW) -> dict[str, Any]:
        return {
            "path": str(path),
            "exists": path.exists(),
            "producer_stage": producer_stage,
        }

    return {
        "attempt_report_dir": _entry(attempt_dir),
        "report_py": _entry(attempt_dir / "report.py"),
        "components_dir": _entry(attempt_dir / "components"),
        "styles_dir": _entry(attempt_dir / "styles"),
        "generated_html": _entry(output_dir / "document.generated.html"),
        "generated_css": _entry(output_dir / "document.generated.css"),
        "report_run_json": _entry(output_dir / "report.run.json"),
        "report_preflight_json": _entry(output_dir / "report.preflight.iteration_1.json"),
        "report_exec_json": _entry(output_dir / "report.exec.iteration_1.json"),
    }


def _planned_verify_artifacts(job: Job, attempt: Attempt) -> dict[str, Any]:
    runtime_dir = _attempt_runtime_dir_local(job, attempt)
    image_dir = runtime_dir / "verify.output.verify.images"
    image_paths = sorted(image_dir.glob("verify.output_page*.png")) if image_dir.exists() else []

    def _entry(path: Path, *, producer_stage: str = StageName.VERIFY) -> dict[str, Any]:
        return {
            "path": str(path),
            "exists": path.exists(),
            "producer_stage": producer_stage,
        }

    return {
        "output_pdf": _entry(runtime_dir / "verify.output.pdf"),
        "verify_payload_json": _entry(runtime_dir / "verify.output.verify_payload.json"),
        "inspect_pdf_json": _entry(runtime_dir / "verify.output.inspect_pdf.json"),
        "quality_gate_report_json": _entry(runtime_dir / "verify.output.quality_gate_report.json"),
        "parity_metrics_json": _entry(runtime_dir / "verify.output.parity_metrics.json"),
        "text_diff_json": _entry(runtime_dir / "verify.output.text_diff.json"),
        "text_diff_markdown": _entry(runtime_dir / "verify.output.text_diff.md"),
        "stage_result_json": _entry(runtime_dir / "verify.output.stage_result.json"),
        "a11y_verify_engine_json": _entry(runtime_dir / "verify.output.verify.a11y_verify_engine.json"),
        "pmr_engine_json": _entry(runtime_dir / "verify.output.verify.pmr_engine.json"),
        "pdf_ua_seed_verify_json": _entry(runtime_dir / "verify.output.verify.pdf_ua_seed_verify.json"),
        "page_images_dir": _entry(image_dir),
        "page_images": {
            "count": len(image_paths),
            "paths": [str(path) for path in image_paths[:8]],
            "producer_stage": StageName.VERIFY,
        },
    }


def _placeholder_attempt(attempt_number: int = 1) -> Attempt:
    return Attempt(attempt_number=max(int(attempt_number), 1))


def _first_blocking_failure(job: Job, attempt: Attempt) -> dict[str, Any] | None:
    attempt_meta = attempt.metadata if isinstance(attempt.metadata, dict) else {}
    blocked_reason = str(
        attempt_meta.get("authoring_blocked_reason")
        or attempt_meta.get("orchestrator_authoring_blocked_reason")
        or ""
    ).strip()
    if blocked_reason:
        return {
            "source": "attempt_metadata",
            "producer_stage": str(attempt.stage or ""),
            "reason": blocked_reason,
        }

    for task in attempt.tasks.order_by("-updated_at"):
        error_message = str(task.error_message or "").strip()
        if not error_message:
            continue
        return {
            "source": "task",
            "producer_stage": str(task.stage or ""),
            "task_name": str(task.name or ""),
            "task_status": str(task.status or ""),
            "error_code": str(task.error_code or ""),
            "reason": error_message[:1200],
        }

    failure_event = (
        AuditEvent.objects.filter(
            job=job,
            attempt=attempt,
            event_name__in=[
                "task.failed",
                "task.retrying",
                "stage.failed",
                "stage.retrying",
                "librarian.authoring.postprocess_error",
                "orchestrator.postprocess_error",
            ],
        )
        .order_by("-event_ts", "-id")
        .first()
    )
    if failure_event is not None and isinstance(failure_event.payload, dict):
        payload = failure_event.payload
        message = str(
            payload.get("message")
            or payload.get("error")
            or payload.get("reason")
            or ""
        ).strip()
        if message:
            return {
                "source": "audit_event",
                "event_name": str(failure_event.event_name or ""),
                "producer_stage": str(payload.get("stage") or attempt.stage or ""),
                "task_name": str(payload.get("task_name") or ""),
                "reason": message[:1200],
            }

    if str(job.blocked_reason or "").strip():
        return {
            "source": "job",
            "producer_stage": str(job.next_stage or attempt.stage or ""),
            "reason": str(job.blocked_reason or "").strip()[:1200],
        }
    return None


def _preverify_gate_codes(summary: dict[str, Any]) -> list[str]:
    expected = (
        summary.get("expected_scaffold_paths")
        if isinstance(summary.get("expected_scaffold_paths"), dict)
        else {}
    )
    readiness = expected.get("readiness") if isinstance(expected.get("readiness"), dict) else {}
    required_missing = readiness.get("required_missing") if isinstance(readiness.get("required_missing"), list) else []
    reasons: list[str] = []
    if "report.py" in required_missing:
        reasons.append("scaffold_job_report_missing")
    if "document.data.json" in required_missing:
        reasons.append("scaffold_job_data_missing")
    if "document.layout.json" in required_missing:
        reasons.append("scaffold_job_layout_missing")
    materialization = (
        summary.get("planned_materialization_artifacts")
        if isinstance(summary.get("planned_materialization_artifacts"), dict)
        else {}
    )
    report_py = materialization.get("report_py") if isinstance(materialization.get("report_py"), dict) else {}
    generated_html = materialization.get("generated_html") if isinstance(materialization.get("generated_html"), dict) else {}
    generated_css = materialization.get("generated_css") if isinstance(materialization.get("generated_css"), dict) else {}
    report_run = materialization.get("report_run_json") if isinstance(materialization.get("report_run_json"), dict) else {}
    if report_py and not bool(report_py.get("exists")):
        reasons.append("scaffold_job_report_missing")
    if report_run and not bool(report_run.get("exists")):
        reasons.append("materialization_outputs_missing")
    if generated_html and not bool(generated_html.get("exists")):
        reasons.append("generated_html_missing")
    if generated_css and not bool(generated_css.get("exists")):
        reasons.append("generated_css_missing")
    deduped: list[str] = []
    seen: set[str] = set()
    for reason in reasons:
        key = str(reason).strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        deduped.append(str(reason))
    return deduped


def _is_accessibility_gate_name(gate_name: str) -> bool:
    text = str(gate_name or "").strip().lower()
    return any(
        token in text
        for token in ("a11y", "pmr", "pdf_ua", "pdf.ua", "reading_order", "structure")
    )


def _normalize_accessibility_report_items(payload: dict[str, Any], *, source: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for key in ("issues", "findings", "violations", "results", "checks", "audits"):
        raw_items = payload.get(key)
        if not isinstance(raw_items, list):
            continue
        for item in raw_items[:20]:
            if not isinstance(item, dict):
                continue
            rule_id = str(
                item.get("rule_id")
                or item.get("audit_id")
                or item.get("id")
                or item.get("check_id")
                or item.get("name")
                or ""
            ).strip()
            status = str(
                item.get("status")
                or item.get("outcome")
                or item.get("verdict")
                or ""
            ).strip().lower()
            severity = str(item.get("severity") or "").strip().lower() or "major"
            message = str(
                item.get("message")
                or item.get("summary")
                or item.get("description")
                or item.get("title")
                or ""
            ).strip()
            entry: dict[str, Any] = {
                "source": source,
                "rule_id": rule_id,
                "status": status,
                "severity": severity,
                "message": message,
            }
            for field in ("page", "region", "node", "selector", "element", "path"):
                value = item.get(field)
                if value not in (None, "", [], {}):
                    entry[field] = value
            evidence = item.get("evidence") if isinstance(item.get("evidence"), list) else []
            if evidence:
                condensed_evidence: list[dict[str, Any]] = []
                for evidence_item in evidence[:3]:
                    if not isinstance(evidence_item, dict):
                        continue
                    condensed = {
                        field: evidence_item.get(field)
                        for field in ("page", "selector", "node", "region", "path")
                        if evidence_item.get(field) not in (None, "", [], {})
                    }
                    values = evidence_item.get("values")
                    if isinstance(values, dict) and values:
                        condensed["values"] = values
                    if condensed:
                        condensed_evidence.append(condensed)
                        for field in ("page", "selector", "node", "region", "path"):
                            if field not in entry and field in condensed:
                                entry[field] = condensed[field]
                        if "values" in condensed and "observed_values" not in entry:
                            entry["observed_values"] = condensed["values"]
                if condensed_evidence:
                    entry["evidence"] = condensed_evidence
            remediation_hint = _accessibility_remediation_hint(rule_id)
            if remediation_hint:
                entry["remediation_hint"] = remediation_hint
            items.append(entry)
    return items


def _accessibility_remediation_hint(rule_id: str) -> str | None:
    text = str(rule_id or "").strip().lower()
    if not text:
        return None
    if "lang_present_valid" in text:
        return "Confirm Document/document_lang metadata and emitted html lang agree; do not rely on raw markup alone."
    if "title_present_nonempty" in text:
        return "Set an explicit document title through scaffold Document metadata and confirm it persists into emitted artifacts."
    if "table" in text:
        return "Use SemanticTable/RowHeader/ColumnHeader/DataCell primitives and confirm headers/associations survive emission."
    if "field" in text or "form" in text or "label" in text:
        return "Use accessibility form primitives so labels, help text, and field associations stay explicit in emitted output."
    if "reading_order" in text or "structure" in text:
        return "Reduce absolute positioning and preserve semantic source order so reading-order and structure traces remain stable."
    return None


def _resolve_generated_html_css_paths(summary: dict[str, Any]) -> tuple[str, str]:
    materialization = (
        summary.get("planned_materialization_artifacts")
        if isinstance(summary.get("planned_materialization_artifacts"), dict)
        else {}
    )
    generated_html = materialization.get("generated_html") if isinstance(materialization.get("generated_html"), dict) else {}
    generated_css = materialization.get("generated_css") if isinstance(materialization.get("generated_css"), dict) else {}
    return (
        str(generated_html.get("path") or "").strip(),
        str(generated_css.get("path") or "").strip(),
    )


def _extract_html_metadata(path_like: str | Path | None) -> dict[str, Any]:
    html_text = _read_text_payload(path_like, max_chars=300000)
    if not html_text:
        return {}
    html_open = re.search(r"<html\b([^>]*)>", html_text, flags=re.IGNORECASE)
    title_match = re.search(r"<title[^>]*>(.*?)</title>", html_text, flags=re.IGNORECASE | re.DOTALL)
    lang = None
    if html_open is not None:
        lang_match = re.search(r"""\blang\s*=\s*["']([^"']+)["']""", html_open.group(1), flags=re.IGNORECASE)
        if lang_match is not None:
            lang = lang_match.group(1).strip() or None
    title = None
    if title_match is not None:
        title = re.sub(r"\s+", " ", title_match.group(1)).strip() or None
    return {
        "path": str(path_like or ""),
        "lang": lang,
        "title": title,
    }


def _annotate_accessibility_metadata_mismatches(
    items: list[dict[str, Any]],
    *,
    html_metadata: dict[str, Any],
) -> list[dict[str, Any]]:
    lang_present = str(html_metadata.get("lang") or "").strip()
    title_present = str(html_metadata.get("title") or "").strip()
    for item in items:
        if not isinstance(item, dict):
            continue
        rule_id = str(item.get("rule_id") or "").strip().lower()
        if rule_id in {
            "fb.a11y.html.lang_present_valid",
            "pmr.doc.lang_present_valid",
        } and lang_present:
            item["diagnostic_class"] = "metadata_persistence_mismatch"
            item["observed_dom"] = {"lang": lang_present}
            item["remediation_hint"] = (
                "DOM already contains html lang. Investigate scaffold Document/document_lang metadata persistence rather than editing emitted markup only."
            )
        if rule_id in {
            "fb.a11y.html.title_present_nonempty",
            "pmr.doc.title_present_nonempty",
        } and title_present:
            item["diagnostic_class"] = "metadata_persistence_mismatch"
            item["observed_dom"] = {"title": title_present}
            item["remediation_hint"] = (
                "DOM already contains a title. Investigate scaffold Document/document_title metadata persistence rather than editing emitted markup only."
            )
    return items


def _extract_report_component_hints(report_dir: Path | None) -> list[str]:
    if report_dir is None:
        return []
    components_dir = report_dir / "components"
    if not components_dir.exists():
        return []
    return [str(path) for path in sorted(components_dir.glob("*.py"))[:8]]


def _parse_fb_page_wrappers(html_text: str) -> list[dict[str, Any]]:
    wrappers: list[dict[str, Any]] = []
    pattern = re.compile(
        r"<(?P<tag>\w+)(?P<attrs>[^>]*)class=['\"](?P<class_name>[^'\"]*\bfb-page\b[^'\"]*)['\"](?P<rest>[^>]*)>",
        flags=re.IGNORECASE,
    )
    for index, match in enumerate(pattern.finditer(html_text), start=1):
        attrs = (match.group("attrs") or "") + " " + (match.group("rest") or "")
        page_no = None
        page_match = re.search(r"""\bdata-fb-page\s*=\s*["'](\d+)["']""", attrs, flags=re.IGNORECASE)
        if page_match is not None:
            try:
                page_no = int(page_match.group(1))
            except Exception:
                page_no = None
        wrappers.append(
            {
                "index": int(index),
                "tag": str(match.group("tag") or "").strip().lower(),
                "class_name": str(match.group("class_name") or "").strip(),
                "data_fb_page": page_no,
                "opening_tag": match.group(0)[:240],
            }
        )
        if len(wrappers) >= 32:
            break
    return wrappers


def _extract_suspect_css_selectors(css_text: str) -> list[str]:
    selectors: list[str] = []
    pattern = re.compile(r"([^{]+)\{([^}]*)\}", flags=re.MULTILINE)
    for match in pattern.finditer(css_text):
        selector = re.sub(r"\s+", " ", str(match.group(1) or "").strip())
        body = str(match.group(2) or "")
        lowered = selector.lower() + " " + body.lower()
        if not any(
            token in lowered
            for token in (
                "fb-page",
                "@page",
                "overflow",
                "transform",
                "scale",
                "position",
                "height",
                "width",
                "page-break",
            )
        ):
            continue
        selectors.append(selector[:180])
        if len(selectors) >= 10:
            break
    return selectors


def _layout_collapse_diagnostics(summary: dict[str, Any], attempt: Attempt) -> dict[str, Any]:
    visual_review = summary.get("visual_review") if isinstance(summary.get("visual_review"), dict) else {}
    collapse_pages = [
        int(page)
        for page in (visual_review.get("layout_collapse_pages") or [])
        if str(page).strip()
    ]
    if not collapse_pages:
        return {"available": False, "ownership_mode": "none", "items": []}
    html_path_text, css_path_text = _resolve_generated_html_css_paths(summary)
    html_text = _read_text_payload(html_path_text)
    css_text = _read_text_payload(css_path_text)
    wrappers = _parse_fb_page_wrappers(html_text) if html_text else []
    report_dir_text = (
        str(summary.get("scaffold_job_report_dir") or "").strip()
        or str((summary.get("expected_scaffold_paths") or {}).get("job_report_dir") or "").strip()
    )
    report_dir = Path(report_dir_text) if report_dir_text else None
    component_candidates = _extract_report_component_hints(report_dir)
    suspect_css_selectors = _extract_suspect_css_selectors(css_text) if css_text else []
    paired_pages = visual_review.get("paired_pages") if isinstance(visual_review.get("paired_pages"), list) else []
    items: list[dict[str, Any]] = []
    for page in collapse_pages:
        page_entry = next(
            (
                candidate for candidate in paired_pages
                if isinstance(candidate, dict) and int(candidate.get("page") or 0) == int(page)
            ),
            {},
        )
        wrapper = next(
            (
                candidate for candidate in wrappers
                if isinstance(candidate, dict)
                and (
                    int(candidate.get("data_fb_page") or 0) == int(page)
                    or int(candidate.get("index") or 0) == int(page)
                )
            ),
            None,
        )
        items.append(
            {
                "page": int(page),
                "source_stats": page_entry.get("source_stats") if isinstance(page_entry, dict) else {},
                "output_stats": page_entry.get("output_stats") if isinstance(page_entry, dict) else {},
                "page_wrapper_hint": wrapper,
                "component_candidates": component_candidates,
                "suspect_css_selectors": suspect_css_selectors[:6],
            }
        )
    return {
        "available": True,
        "ownership_mode": "heuristic",
        "collapsed_page_count": len(collapse_pages),
        "collapsed_pages": collapse_pages,
        "generated_html_path": html_path_text or None,
        "generated_css_path": css_path_text or None,
        "page_wrapper_count": len(wrappers),
        "component_candidates": component_candidates,
        "suspect_css_selectors": suspect_css_selectors,
        "items": items,
        "limitations": [
            "Heuristic control-plane mapping only; no first-class engine DOM/component ownership trace is available."
        ],
    }


def _failing_accessibility_details(summary: dict[str, Any], attempt: Attempt) -> dict[str, Any]:
    details: list[dict[str, Any]] = []
    quality_payload = _safe_json_payload(summary.get("quality_gate_artifact_path"))
    gate_results = quality_payload.get("gate_results") if isinstance(quality_payload.get("gate_results"), list) else []
    for gate in gate_results[:20]:
        if not isinstance(gate, dict):
            continue
        gate_name = str(gate.get("gate_name") or "").strip()
        status = str(gate.get("status") or "").strip().lower()
        if status not in {"warn", "fail"} or not _is_accessibility_gate_name(gate_name):
            continue
        details.append(
            {
                "source": "quality_gate",
                "rule_id": gate_name,
                "status": status,
                "severity": str(gate.get("severity") or "").strip().lower() or "major",
                "issue_count": int(gate.get("issue_count") or 0),
                "message": str(gate.get("message") or "").strip(),
                "details": gate.get("details") if isinstance(gate.get("details"), dict) else {},
            }
        )

    for issue in attempt.issues.order_by("-created_at")[:20]:
        rule_id = str(issue.rule_id or "").strip()
        if not _is_accessibility_gate_name(rule_id):
            continue
        entry = {
            "source": "issue",
            "rule_id": rule_id,
            "status": str((issue.metadata or {}).get("gate_status") or "").strip().lower(),
            "severity": str(issue.severity or "").strip().lower(),
            "message": str(issue.message or "").strip(),
            "location": issue.location if isinstance(issue.location, dict) else {},
        }
        details.append(entry)

    verify_artifacts = (
        summary.get("verify_artifacts")
        if isinstance(summary.get("verify_artifacts"), dict)
        else {}
    )
    a11y_artifact = verify_artifacts.get("a11y_verify_engine_json")
    pmr_artifact = verify_artifacts.get("pmr_engine_json")
    if isinstance(a11y_artifact, dict) and bool(a11y_artifact.get("exists")):
        details.extend(
            _normalize_accessibility_report_items(
                _safe_json_payload(a11y_artifact.get("path")),
                source="a11y_report",
            )
        )
    if isinstance(pmr_artifact, dict) and bool(pmr_artifact.get("exists")):
        details.extend(
            _normalize_accessibility_report_items(
                _safe_json_payload(pmr_artifact.get("path")),
                source="pmr_report",
            )
        )

    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in details:
        key = json.dumps(
            {
                "source": item.get("source"),
                "rule_id": item.get("rule_id"),
                "message": item.get("message"),
                "page": item.get("page"),
                "region": item.get("region"),
                "node": item.get("node"),
            },
            sort_keys=True,
            ensure_ascii=True,
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)

    report_path = (
        str(summary.get("scaffold_job_report_path") or "").strip()
        or str((summary.get("expected_scaffold_paths") or {}).get("job_report_py") or "").strip()
    )
    report_manifest_path = (
        str(summary.get("scaffold_job_report_manifest_path") or "").strip()
        or str((summary.get("expected_scaffold_paths") or {}).get("job_report_manifest_json") or "").strip()
    )
    report_dir_text = (
        str(summary.get("scaffold_job_report_dir") or "").strip()
        or str((summary.get("expected_scaffold_paths") or {}).get("job_report_dir") or "").strip()
    )
    report_dir = Path(report_dir_text) if report_dir_text else None
    generated_html_path, generated_css_path = _resolve_generated_html_css_paths(summary)
    html_metadata = _extract_html_metadata(generated_html_path)
    source_hints = {
        "report_py": report_path or None,
        "report_manifest": report_manifest_path or None,
        "components_dir": str(report_dir / "components") if report_dir is not None else None,
        "styles_dir": str(report_dir / "styles") if report_dir is not None else None,
        "generated_html": generated_html_path or None,
        "generated_css": generated_css_path or None,
    }
    deduped = _annotate_accessibility_metadata_mismatches(
        deduped,
        html_metadata=html_metadata,
    )
    return {
        "issue_count": len(deduped),
        "items": deduped[:12],
        "source_hints": source_hints,
        "html_metadata": html_metadata,
    }


def _scan_text_context(summary: dict[str, Any], attempt: Attempt) -> dict[str, Any]:
    text_and_look_path, veracity_path, pass_payload, veracity_payload = (
        _latest_text_and_look_payloads(attempt)
    )
    scan_likely = bool(pass_payload.get("scan_likely")) or bool(veracity_payload.get("scan_likely"))
    gate_mode = "numeric"
    gate_status = "measured" if summary.get("text_similarity") is not None else "missing"
    fallback_eligible = False
    if scan_likely and _coerce_float(summary.get("text_similarity")) is None:
        fallback_eligible = bool(
            veracity_payload
            and (
                bool(veracity_payload.get("combined_ok"))
                or bool(veracity_payload.get("ocr_deterministic_ok"))
                or str(veracity_payload.get("verdict") or "").strip().lower()
                == "insufficient_evidence"
            )
        )
        gate_mode = "scan_fallback"
        gate_status = "eligible" if fallback_eligible else "missing"
    return {
        "text_and_look_artifact_path": text_and_look_path or None,
        "text_and_look_veracity_artifact_path": veracity_path or None,
        "scan_likely": scan_likely,
        "extractable_page_ratio": _coerce_float(pass_payload.get("extractable_page_ratio")),
        "text_similarity_gate_mode": gate_mode,
        "text_similarity_gate_status": gate_status,
        "scan_text_fallback_eligible": fallback_eligible,
    }


def _latest_text_and_look_payloads(
    attempt: Attempt,
) -> tuple[str | None, str | None, dict[str, Any], dict[str, Any]]:
    task_payload: dict[str, Any] = {}
    for task in attempt.tasks.order_by("-updated_at"):
        if not isinstance(task.result_payload, dict):
            continue
        if task.result_payload.get("text_and_look_artifact_path") or task.result_payload.get(
            "text_and_look_veracity_artifact_path"
        ):
            task_payload = task.result_payload
            break
    text_and_look_path = str(task_payload.get("text_and_look_artifact_path") or "").strip() or None
    veracity_path = (
        str(task_payload.get("text_and_look_veracity_artifact_path") or "").strip() or None
    )
    pass_payload = _safe_json_payload(text_and_look_path)
    veracity_payload = _safe_json_payload(veracity_path)
    return text_and_look_path, veracity_path, pass_payload, veracity_payload


def _ocr_verification_details(summary: dict[str, Any], attempt: Attempt) -> dict[str, Any]:
    text_and_look_path, veracity_path, pass_payload, veracity_payload = (
        _latest_text_and_look_payloads(attempt)
    )
    if not pass_payload and not veracity_payload:
        return {
            "available": False,
            "mode": "advisory_verification",
            "text_and_look_artifact_path": text_and_look_path,
            "text_and_look_veracity_artifact_path": veracity_path,
            "enforced": False,
        }

    checks_raw = veracity_payload.get("checks")
    checks = checks_raw if isinstance(checks_raw, list) else []
    mismatches: list[dict[str, Any]] = []
    for item in checks:
        if not isinstance(item, dict) or bool(item.get("matched")):
            continue
        mismatches.append(
            {
                "page": (
                    int(item.get("page"))
                    if str(item.get("page") or "").strip().isdigit()
                    else None
                ),
                "quote_excerpt": str(item.get("quote_excerpt") or "").strip()[:180],
                "match_mode": str(item.get("match_mode") or "").strip() or "missing",
                "quote_sha256": str(item.get("quote_sha256") or "").strip() or None,
            }
        )
        if len(mismatches) >= 8:
            break

    llm_spotcheck = (
        veracity_payload.get("llm_spotcheck")
        if isinstance(veracity_payload.get("llm_spotcheck"), dict)
        else {}
    )
    return {
        "available": True,
        "mode": "advisory_verification",
        "text_and_look_artifact_path": text_and_look_path,
        "text_and_look_veracity_artifact_path": veracity_path,
        "scan_likely": bool(pass_payload.get("scan_likely")) or bool(veracity_payload.get("scan_likely")),
        "extractable_page_ratio": _coerce_float(pass_payload.get("extractable_page_ratio")),
        "source_page_count": int(pass_payload.get("source_page_count") or veracity_payload.get("source_page_count") or 0),
        "authored_page_count": int(veracity_payload.get("authored_page_count") or 0),
        "page_count_ok": _coerce_bool(veracity_payload.get("page_count_ok")),
        "required_spot_checks": int(veracity_payload.get("required_spot_checks") or 0),
        "matched_spot_checks": int(veracity_payload.get("matched_spot_checks") or 0),
        "match_ratio": _coerce_float(veracity_payload.get("match_ratio")),
        "ocr_deterministic_ok": _coerce_bool(veracity_payload.get("ocr_deterministic_ok")),
        "combined_ok": _coerce_bool(veracity_payload.get("combined_ok")),
        "verdict": str(veracity_payload.get("verdict") or "").strip() or None,
        "deterministic_evidence_available": _coerce_bool(
            veracity_payload.get("deterministic_evidence_available")
        ),
        "enforced": _coerce_bool(veracity_payload.get("enforced")),
        "enforcement_reason": str(veracity_payload.get("enforcement_reason") or "").strip() or None,
        "llm_spotcheck_verdict": str(llm_spotcheck.get("verdict") or "").strip() or None,
        "llm_spotcheck_confidence": _coerce_float(llm_spotcheck.get("confidence")),
        "mismatches": mismatches,
        "verification_note": (
            "OCR/text-and-look evidence is advisory verification only. "
            "Use it to correct wording, order, and omission drift; do not treat it as a readiness gate."
        ),
    }


def _text_diff_details(summary: dict[str, Any]) -> dict[str, Any]:
    verify_artifacts = (
        summary.get("verify_artifacts")
        if isinstance(summary.get("verify_artifacts"), dict)
        else {}
    )
    text_diff = verify_artifacts.get("text_diff_json") if isinstance(verify_artifacts.get("text_diff_json"), dict) else {}
    text_diff_path = str(text_diff.get("path") or "").strip()
    payload = _safe_json_payload(text_diff_path)
    if not payload:
        return {
            "available": False,
            "path": text_diff_path or None,
            "pages": [],
        }
    pages = payload.get("pages") if isinstance(payload.get("pages"), list) else []
    interesting_pages = [
        page
        for page in pages
        if isinstance(page, dict)
        and (
            bool(page.get("changed"))
            or float(page.get("similarity") or 1.0) < float(payload.get("similarity_threshold") or 0.97)
        )
    ]
    return {
        "available": True,
        "path": text_diff_path,
        "overall_similarity": payload.get("overall_similarity"),
        "below_threshold_page_count": payload.get("below_threshold_page_count"),
        "changed_page_count": payload.get("changed_page_count"),
        "pages": interesting_pages[:8],
    }


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in {"1", "true", "yes", "on", "enabled"}:
        return True
    if text in {"0", "false", "no", "off", "disabled", ""}:
        return False
    return False


def _coerce_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_page_number_from_path(path: Path) -> int | None:
    name = path.name.lower()
    patterns = [
        r"source_page_(\d+)\.png$",
        r"verify\.output_page(\d+)\.png$",
        r"page[_\-]?(\d+)\.png$",
    ]
    for pattern in patterns:
        match = re.search(pattern, name)
        if match:
            try:
                page = int(match.group(1))
            except Exception:
                return None
            if page > 0:
                return page
    return None


def _image_ink_bbox_stats(path: Path) -> dict[str, Any]:
    try:
        from PIL import Image
    except Exception:
        return {"available": False, "error": "pillow_unavailable"}
    try:
        with Image.open(path) as image:
            gray = image.convert("L")
            width, height = gray.size
            total_px = max(int(width * height), 1)
            histogram = gray.histogram()
            ink_px = int(sum(histogram[:245])) if isinstance(histogram, list) else 0
            ink_ratio = float(ink_px) / float(total_px)
            mask = gray.point(lambda px: 255 if int(px) < 245 else 0, mode="L")
            bbox = mask.getbbox()
            if bbox is None:
                return {
                    "available": True,
                    "width": int(width),
                    "height": int(height),
                    "ink_ratio": round(ink_ratio, 6),
                    "bbox_ratio": 0.0,
                    "bbox": None,
                }
            min_x, min_y, max_x, max_y = [int(v) for v in bbox]
            bbox_w = max(max_x - min_x, 0)
            bbox_h = max(max_y - min_y, 0)
            bbox_ratio = float(bbox_w * bbox_h) / float(total_px)
            return {
                "available": True,
                "width": int(width),
                "height": int(height),
                "ink_ratio": round(ink_ratio, 6),
                "bbox_ratio": round(bbox_ratio, 6),
                "bbox": [min_x, min_y, max_x, max_y],
            }
    except Exception as exc:
        return {"available": False, "error": f"image_read_failed: {exc}"}


def _render_source_preview_images_for_librarian(
    *,
    job: Job,
    attempt: Attempt,
    max_pages: int = 4,
) -> dict[int, Path]:
    previews: dict[int, Path] = {}
    try:
        import fitz  # type: ignore
    except Exception:
        return previews

    try:
        source_path = resolve_local_source_path(job.source_uri)
    except Exception:
        return previews
    if not source_path.exists():
        return previews

    out_dir = (
        Path(settings.BASE_DIR)
        / "runtime"
        / "jobs"
        / f"job_{job.id}"
        / "librarian"
        / f"attempt_{attempt.attempt_number}"
        / "source_page_previews"
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        doc = fitz.open(str(source_path))
    except Exception:
        return previews
    try:
        page_count = int(doc.page_count)
        limit = min(max(page_count, 0), max(max_pages, 1))
        for page_index in range(limit):
            page_no = page_index + 1
            out_path = out_dir / f"source_page_{page_no}.png"
            if not out_path.exists():
                try:
                    pix = doc.load_page(page_index).get_pixmap(alpha=False, dpi=144)
                    pix.save(str(out_path))
                except Exception:
                    continue
            if out_path.exists():
                previews[page_no] = out_path
    finally:
        try:
            doc.close()
        except Exception:
            pass
    return previews


def _collect_visual_review_context(
    *,
    job: Job,
    attempt: Attempt,
    max_pages: int = 4,
) -> dict[str, Any]:
    source_by_page: dict[int, Path] = {}
    output_by_page: dict[int, Path] = {}
    for artifact in attempt.artifacts.filter(path__iendswith=".png").order_by("-created_at"):
        path = Path(str(artifact.path))
        if not path.exists():
            continue
        page = _extract_page_number_from_path(path)
        if page is None or page > max(max_pages, 1):
            continue
        lowered = str(path).replace("\\", "/").lower()
        if "/source_page_previews/" in lowered or path.name.lower().startswith("source_page_"):
            source_by_page.setdefault(page, path)
        if "verify.output_page" in path.name.lower():
            output_by_page.setdefault(page, path)

    attempt_dir = (
        Path(settings.BASE_DIR)
        / "runtime"
        / "jobs"
        / f"job_{job.id}"
        / f"attempt_{attempt.attempt_number}"
    )
    source_preview_dir = attempt_dir / "source_page_previews"
    if source_preview_dir.exists():
        for path in sorted(source_preview_dir.glob("source_page_*.png")):
            page = _extract_page_number_from_path(path)
            if page is None or page > max(max_pages, 1):
                continue
            source_by_page.setdefault(page, path)
    output_image_dir = attempt_dir / "verify.output.verify.images"
    if output_image_dir.exists():
        for path in sorted(output_image_dir.glob("verify.output_page*.png")):
            page = _extract_page_number_from_path(path)
            if page is None or page > max(max_pages, 1):
                continue
            output_by_page.setdefault(page, path)

    if not source_by_page:
        rendered = _render_source_preview_images_for_librarian(
            job=job,
            attempt=attempt,
            max_pages=max_pages,
        )
        source_by_page.update(rendered)

    paired_pages = sorted(set(source_by_page.keys()).intersection(output_by_page.keys()))
    pair_entries: list[dict[str, Any]] = []
    attachment_paths: list[str] = []
    collapse_pages: list[int] = []
    for page in paired_pages[: max(max_pages, 1)]:
        source_path = source_by_page[page]
        output_path = output_by_page[page]
        source_stats = _image_ink_bbox_stats(source_path)
        output_stats = _image_ink_bbox_stats(output_path)

        collapse = False
        source_bbox = source_stats.get("bbox_ratio")
        output_bbox = output_stats.get("bbox_ratio")
        source_ink = source_stats.get("ink_ratio")
        output_ink = output_stats.get("ink_ratio")
        if isinstance(source_bbox, (int, float)) and isinstance(output_bbox, (int, float)):
            collapse = collapse or (float(output_bbox) < max(0.08, float(source_bbox) * 0.35))
        if isinstance(source_ink, (int, float)) and isinstance(output_ink, (int, float)):
            collapse = collapse or (float(output_ink) < max(0.01, float(source_ink) * 0.35))
        if collapse:
            collapse_pages.append(int(page))

        pair_entries.append(
            {
                "page": int(page),
                "source_image_path": str(source_path),
                "output_image_path": str(output_path),
                "source_stats": source_stats,
                "output_stats": output_stats,
                "layout_collapse_detected": bool(collapse),
            }
        )
        attachment_paths.extend([str(source_path), str(output_path)])

    return {
        "schema": "org.the_librarian.librarian_visual_review.v1",
        "available": bool(pair_entries),
        "max_pages_considered": int(max(max_pages, 1)),
        "paired_page_count": len(pair_entries),
        "source_image_count": len(source_by_page),
        "output_image_count": len(output_by_page),
        "layout_collapse_detected": bool(collapse_pages),
        "layout_collapse_pages": collapse_pages,
        "paired_pages": pair_entries,
        "attachment_paths": attachment_paths[:8],
    }


def _visual_attachment_paths_from_summary(summary: dict[str, Any], *, max_images: int = 8) -> list[str]:
    visual = summary.get("visual_review")
    if not isinstance(visual, dict):
        return []
    paths_raw = visual.get("attachment_paths")
    if not isinstance(paths_raw, list):
        return []
    paths: list[str] = []
    seen: set[str] = set()
    for item in paths_raw:
        text = str(item or "").strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        if Path(text).exists():
            paths.append(text)
        if len(paths) >= max(max_images, 1):
            break
    return paths


def _summary_from_existing(job: Job) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "job_id": str(job.id),
        "job_status": job.status,
        "job_next_stage": job.next_stage,
        "job_blocked_reason": job.blocked_reason,
        "verify_ok": False,
        "quality_gate_status": None,
        "cav_generated": False,
        "score_parity": None,
        "visual_similarity": None,
        "text_similarity": None,
        "template_overlay_enabled": None,
        "template_overlay_binding_path": None,
        "template_overlay_templates_path": None,
        "verify_compose_plan_path": None,
        "authoring_metric_gaming_suspected": False,
        "authoring_metric_gaming_reason_codes": [],
        "authoring_integrity_artifact_path": None,
        "scaffold_job_report_path": None,
        "scaffold_job_report_manifest_path": None,
        "scaffold_job_report_dir": None,
        "expected_scaffold_paths": _expected_scaffold_paths(job),
        "scaffold_bootstrap_contract": {},
        "bootstrap_activation": {},
        "planned_materialization_artifacts": {},
        "verify_artifacts": {},
        "preverify_gate_codes": [],
        "first_blocking_failure": None,
        "scan_likely": False,
        "scan_text_fallback_eligible": False,
        "text_similarity_gate_mode": "numeric",
        "text_similarity_gate_status": "missing",
        "ocr_verification_details": {"available": False, "mode": "advisory_verification"},
        "text_diff_details": {"available": False, "pages": []},
        "a11y_issue_count": None,
        "a11y_verify_ok": None,
        "pmr_score": None,
        "pmr_ok": None,
        "pdf_ua_seed_ok": None,
        "failing_accessibility_details": {"issue_count": 0, "items": [], "source_hints": {}},
        "visual_review_available": False,
        "visual_layout_collapse_detected": False,
        "visual_review": {},
        "layout_collapse_diagnostics": {"available": False, "ownership_mode": "none", "items": []},
    }
    attempt = _latest_attempt(job)
    if attempt is None:
        placeholder_attempt = _placeholder_attempt(1)
        summary["scaffold_bootstrap_contract"] = _scaffold_bootstrap_contract(
            job,
            placeholder_attempt,
        )
        summary["bootstrap_activation"] = (
            summary["scaffold_bootstrap_contract"].get("bootstrap_activation")
            if isinstance(summary["scaffold_bootstrap_contract"], dict)
            else {}
        )
        summary["planned_materialization_artifacts"] = _planned_materialization_artifacts(
            job, placeholder_attempt
        )
        summary["verify_artifacts"] = _planned_verify_artifacts(job, placeholder_attempt)
        summary["preverify_gate_codes"] = _preverify_gate_codes(summary)
        return summary
    summary["attempt_id"] = str(attempt.id)
    summary["attempt_number"] = int(attempt.attempt_number)
    summary["attempt_status"] = attempt.status
    summary["attempt_stage"] = attempt.stage
    attempt_manifest_path = str(
        (attempt.metadata or {}).get("attempt_manifest_path")
        or _attempt_manifest_path(job, attempt)
    ).strip()
    summary["attempt_manifest_path"] = attempt_manifest_path or None
    if attempt_manifest_path:
        manifest_payload = _read_attempt_manifest(Path(attempt_manifest_path))
        if manifest_payload:
            summary["attempt_manifest_artifact_count"] = len(
                manifest_payload.get("artifacts") or []
            )
            summary["attempt_manifest_runtime_path_count"] = len(
                manifest_payload.get("runtime_paths") or []
            )
    summary["verify_ok"] = attempt.status == AttemptStatus.SUCCEEDED
    summary["quality_gate_status"] = (attempt.metadata or {}).get("quality_gate_status")
    summary["score_parity"] = attempt.score_parity
    attempt_meta = attempt.metadata if isinstance(attempt.metadata, dict) else {}
    if "cav_generated" in attempt_meta:
        summary["cav_generated"] = bool(attempt_meta.get("cav_generated"))
    summary["authoring_mode"] = str(attempt_meta.get("authoring_mode") or "").strip() or None
    summary["visual_similarity"] = _coerce_float(attempt_meta.get("visual_similarity"))
    summary["text_similarity"] = _coerce_float(attempt_meta.get("text_similarity"))
    summary["authoring_metric_gaming_suspected"] = _coerce_bool(
        attempt_meta.get("authoring_metric_gaming_suspected")
    )
    summary["authoring_metric_gaming_reason_codes"] = [
        str(code).strip()
        for code in (attempt_meta.get("authoring_metric_gaming_reason_codes") or [])
        if str(code).strip()
    ][:8]
    summary["authoring_integrity_artifact_path"] = (
        str(attempt_meta.get("authoring_integrity_artifact_path") or "").strip() or None
    )
    summary["template_overlay_enabled"] = (
        attempt_meta.get("template_overlay_enabled")
        if "template_overlay_enabled" in attempt_meta
        else None
    )
    summary["template_overlay_binding_path"] = (
        str(attempt_meta.get("template_overlay_binding_path") or "").strip() or None
    )
    summary["template_overlay_templates_path"] = (
        str(attempt_meta.get("template_overlay_templates_path") or "").strip() or None
    )
    summary["verify_compose_plan_path"] = (
        str(attempt_meta.get("verify_compose_plan_path") or "").strip() or None
    )
    summary["scaffold_bootstrap_contract"] = _scaffold_bootstrap_contract(job, attempt)
    summary["bootstrap_activation"] = (
        summary["scaffold_bootstrap_contract"].get("bootstrap_activation")
        if isinstance(summary["scaffold_bootstrap_contract"], dict)
        else {}
    )
    summary["planned_materialization_artifacts"] = _planned_materialization_artifacts(job, attempt)
    summary["verify_artifacts"] = _planned_verify_artifacts(job, attempt)
    summary["first_blocking_failure"] = _first_blocking_failure(job, attempt)

    html_artifact = (
        attempt.artifacts.filter(stage=StageName.VERIFY, path__iendswith=".html")
        .order_by("-created_at")
        .first()
    )
    if html_artifact is not None:
        summary["authoring_html_path"] = html_artifact.path
        summary["cav_generated"] = True

    quality_artifact = (
        attempt.artifacts.filter(schema_id="org.the_librarian.quality_gate_report.v1")
        .order_by("-created_at")
        .first()
    )
    if quality_artifact is not None:
        summary["quality_gate_artifact_path"] = quality_artifact.path
        quality_payload = _safe_json_payload(quality_artifact.path)
        summary["quality_gate_summary"] = (
            quality_payload.get("summary") if isinstance(quality_payload.get("summary"), dict) else {}
        )
    scaffold_bundle_artifact = (
        attempt.artifacts.filter(schema_id="org.the_librarian.scaffold_job_bundle.v1")
        .order_by("-created_at")
        .first()
    )
    if scaffold_bundle_artifact is not None:
        summary["scaffold_bundle_manifest_path"] = scaffold_bundle_artifact.path
        try:
            payload = json.loads(
                Path(scaffold_bundle_artifact.path).read_text(encoding="utf-8")
            )
        except Exception:
            payload = {}
        paths = payload.get("paths") if isinstance(payload, dict) else {}
        if isinstance(paths, dict):
            summary["scaffold_job_report_path"] = (
                str(paths.get("job_report_py") or "").strip() or None
            )
            summary["scaffold_job_report_manifest_path"] = (
                str(paths.get("job_report_manifest_json") or "").strip() or None
            )
            summary["scaffold_job_report_dir"] = (
                str(paths.get("job_report_dir") or "").strip() or None
            )
    if summary.get("template_overlay_enabled") is None:
        stage_event = (
            AuditEvent.objects.filter(
                job=job,
                attempt=attempt,
                event_name="stage.completed",
            )
            .order_by("-event_ts")
            .first()
        )
        if stage_event is not None and isinstance(stage_event.payload, dict):
            stage_payload = stage_event.payload
            if "cav_generated" in stage_payload:
                summary["cav_generated"] = bool(stage_payload.get("cav_generated"))
            if not summary.get("authoring_mode"):
                summary["authoring_mode"] = (
                    str(stage_payload.get("authoring_mode") or "").strip() or None
                )
            summary["template_overlay_enabled"] = _coerce_bool(
                stage_payload.get("template_overlay_enabled")
            )
            if summary.get("visual_similarity") is None:
                summary["visual_similarity"] = _coerce_float(
                    stage_payload.get("visual_similarity")
                )
            if summary.get("text_similarity") is None:
                summary["text_similarity"] = _coerce_float(
                    stage_payload.get("text_similarity")
                )
            if not summary.get("verify_compose_plan_path"):
                summary["verify_compose_plan_path"] = (
                    str(stage_payload.get("compose_plan_path") or "").strip() or None
                )
            if not summary.get("scaffold_job_report_path"):
                summary["scaffold_job_report_path"] = (
                    str(stage_payload.get("scaffold_job_report_path") or "").strip() or None
                )
            if not summary.get("scaffold_job_report_manifest_path"):
                summary["scaffold_job_report_manifest_path"] = (
                    str(stage_payload.get("scaffold_job_report_manifest_path") or "").strip()
                    or None
                )
    verify_payload_artifact = (
        attempt.artifacts.filter(schema_id="fullbleed.verify_result.v1")
        .order_by("-created_at")
        .first()
    )
    verify_payload = _safe_json_payload(
        verify_payload_artifact.path if verify_payload_artifact is not None else ""
    )
    observability = (
        verify_payload.get("observability")
        if isinstance(verify_payload.get("observability"), dict)
        else {}
    )
    if verify_payload:
        a11y_obj = verify_payload.get("a11y") if isinstance(verify_payload.get("a11y"), dict) else {}
        try:
            summary["a11y_issue_count"] = int(a11y_obj.get("issue_count"))
        except (TypeError, ValueError):
            summary["a11y_issue_count"] = None
        summary["a11y_verify_ok"] = (
            ((verify_payload.get("accessibility") or {}) if isinstance(verify_payload.get("accessibility"), dict) else {}).get("a11y_verify_ok")
        )
        summary["pmr_score"] = _coerce_float(
            ((verify_payload.get("pmr") or {}) if isinstance(verify_payload.get("pmr"), dict) else {}).get("score")
        )
        summary["pmr_ok"] = (
            ((verify_payload.get("pmr") or {}) if isinstance(verify_payload.get("pmr"), dict) else {}).get("ok")
        )
        summary["pdf_ua_seed_ok"] = (
            ((verify_payload.get("accessibility") or {}) if isinstance(verify_payload.get("accessibility"), dict) else {}).get("pdf_ua_seed_ok")
        )
    for key, obs_key in (
        ("text_diff_json", "text_diff_json_path"),
        ("a11y_verify_engine_json", "a11y_verify_engine_path"),
        ("pmr_engine_json", "pmr_engine_path"),
        ("pdf_ua_seed_verify_json", "pdf_ua_seed_verify_path"),
    ):
        if isinstance(summary["verify_artifacts"].get(key), dict):
            entry = dict(summary["verify_artifacts"][key])
            artifact_path = str(observability.get(obs_key) or "").strip()
            if artifact_path:
                entry["path"] = artifact_path
                entry["exists"] = Path(artifact_path).exists()
            summary["verify_artifacts"][key] = entry
    scan_context = _scan_text_context(summary, attempt)
    summary.update(scan_context)
    summary["ocr_verification_details"] = _ocr_verification_details(summary, attempt)
    visual_review = _collect_visual_review_context(job=job, attempt=attempt, max_pages=4)
    summary["visual_review"] = visual_review
    summary["visual_review_available"] = bool(visual_review.get("available"))
    summary["visual_layout_collapse_detected"] = bool(
        visual_review.get("layout_collapse_detected")
    )
    summary["preverify_gate_codes"] = _preverify_gate_codes(summary)
    summary["failing_accessibility_details"] = _failing_accessibility_details(summary, attempt)
    summary["text_diff_details"] = _text_diff_details(summary)
    summary["layout_collapse_diagnostics"] = _layout_collapse_diagnostics(summary, attempt)
    verify_artifacts = summary.get("verify_artifacts")
    if isinstance(verify_artifacts, dict):
        first_blocking = summary.get("first_blocking_failure")
        if isinstance(first_blocking, dict):
            verify_artifacts["first_blocking_failure"] = first_blocking
    return summary


def _gate_ready(
    summary: dict[str, Any],
    require_cav: bool,
    require_quality_passed: bool,
    require_template_overlay: bool,
    require_visual_similarity_min: float | None = None,
    require_text_similarity_min: float | None = None,
    require_pmr_score_min: float | None = None,
    require_pdf_ua_seed_ok: bool = False,
    require_non_fallback_authoring: bool = False,
    require_scaffold_job_report: bool = False,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if not bool(summary.get("verify_ok")):
        reasons.append("verify_not_ok")
    if require_quality_passed and str(summary.get("quality_gate_status") or "").strip().lower() != "passed":
        reasons.append("quality_gate_not_passed")
    if require_cav and not bool(summary.get("cav_generated")):
        reasons.append("cav_missing")
    if require_template_overlay and not _coerce_bool(summary.get("template_overlay_enabled")):
        reasons.append("template_overlay_missing")
    visual_similarity = _coerce_float(summary.get("visual_similarity"))
    if require_visual_similarity_min is not None and (
        visual_similarity is None or visual_similarity < require_visual_similarity_min
    ):
        reasons.append("visual_similarity_below_threshold")
    text_similarity = _coerce_float(summary.get("text_similarity"))
    if require_text_similarity_min is not None and (
        (
            text_similarity is None
            and not (
                _coerce_bool(summary.get("scan_likely"))
                and _coerce_bool(summary.get("scan_text_fallback_eligible"))
            )
        )
        or (
            text_similarity is not None
            and text_similarity < require_text_similarity_min
        )
    ):
        reasons.append("text_similarity_below_threshold")
    pmr_score = _coerce_float(summary.get("pmr_score"))
    if require_pmr_score_min is not None and (
        pmr_score is None or pmr_score < require_pmr_score_min
    ):
        reasons.append("pmr_score_below_threshold")
    if require_pdf_ua_seed_ok and not _coerce_bool(summary.get("pdf_ua_seed_ok")):
        reasons.append("pdf_ua_seed_not_ok")
    if _coerce_bool(summary.get("authoring_metric_gaming_suspected")) or str(
        summary.get("orchestrator_authoring_blocked_reason") or ""
    ).strip() == "authoring_metric_gaming_detected":
        reasons.append("authoring_metric_gaming_detected")
    if require_non_fallback_authoring:
        authoring_mode = str(summary.get("authoring_mode") or "").strip().lower()
        fallback_modes = {
            "",
            "not_generated",
            "error",
            "skip_fullbleed",
            "template_emergency",
            "deterministic_extracted",
            "primary_scaffold",
            "deterministic_scaffold_extracted",
            "scaffold_job_report",
        }
        if authoring_mode in fallback_modes:
            reasons.append("authoring_fallback_or_missing")
    if require_scaffold_job_report:
        if not str(summary.get("scaffold_job_report_path") or "").strip():
            reasons.append("scaffold_job_report_missing")
    visual_review = summary.get("visual_review")
    if isinstance(visual_review, dict) and bool(visual_review.get("layout_collapse_detected")):
        reasons.append("visual_layout_collapse_detected")
    return len(reasons) == 0, reasons


def _normalize_verdict(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if text in {"ready", "pass", "passed", "approve", "approved"}:
        return "ready"
    return "iterate"


def _engine_feedback_evidence_paths(
    summary: dict[str, Any] | None,
    *extra_paths: Any,
) -> list[str]:
    payload = summary if isinstance(summary, dict) else {}
    candidates: list[str] = []
    keys = (
        "attempt_manifest_path",
        "authoring_integrity_artifact_path",
        "scaffold_bundle_manifest_path",
        "scaffold_job_report_path",
        "scaffold_job_report_manifest_path",
        "scaffold_job_report_dir",
        "quality_gate_artifact_path",
        "authoring_html_path",
        "verify_output_pdf_path",
        "verify_compose_plan_path",
        "template_overlay_binding_path",
        "template_overlay_templates_path",
        "visual_blueprint_artifact_path",
        "orchestrator_visual_blueprint_artifact_path",
        "document_visual_map_path",
        "report_preflight_path",
        "report_exec_path",
        "report_stdout_path",
        "report_stderr_path",
    )
    for key in keys:
        text = str(payload.get(key) or "").strip()
        if text:
            candidates.append(text)
    for value in extra_paths:
        text = str(value or "").strip()
        if text:
            candidates.append(text)
    normalized: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(item)
    return normalized


def _heuristic_engine_feedback_candidates_from_error(error_text: str) -> list[dict[str, Any]]:
    text = str(error_text or "").strip()
    if not text:
        return []
    lowered = text.lower()
    engine_tokens = (
        "fullbleed",
        "engine",
        "bootstrap",
        "css",
        "font",
        "typography",
        "image",
        "logo",
        "figure",
        "svg",
        "asset",
        "table",
        "form",
        "checkbox",
        "signature",
        "pmr",
        "pdf/ua",
        "reading order",
        "trace",
        "verify",
        "render",
        "layout",
        "compose",
        "finalize",
        "observability",
    )
    if not any(token in lowered for token in engine_tokens):
        return []
    category = "observability_gap"
    if any(token in lowered for token in ("image", "logo", "figure", "svg", "asset")):
        category = "asset_image_gap"
    elif any(token in lowered for token in ("bootstrap", "css")):
        category = "bootstrap_css_gap"
    elif any(token in lowered for token in ("font", "typography")):
        category = "font_typography_gap"
    elif any(token in lowered for token in ("table",)):
        category = "table_semantics_gap"
    elif any(token in lowered for token in ("form", "checkbox", "signature")):
        category = "form_control_gap"
    elif any(token in lowered for token in ("layout", "render", "compose", "finalize")):
        category = "layout_capability_gap"
    return [
        {
            "category": category,
            "severity": "medium",
            "title": "Engine-facing friction during parity iteration",
            "summary": text,
            "expected_behavior": (
                "The engine should support or clearly expose the required parity path "
                "without forcing hidden workarounds."
            ),
            "actual_behavior": text,
            "why_it_blocked_parity": "The librarian could not complete the render/review touch cleanly.",
            "suggested_engine_feature": (
                "Add or better document the engine capability needed for this parity path."
            ),
            "workaround_attempted": "Librarian parity iteration",
            "workaround_outcome": "Touch ended with an engine-facing failure signal.",
        }
    ]


def _librarian_prompt() -> str:
    return (
        "You are the corpus librarian and maintainer of a persistent scaffold-first rendering library. "
        "Use report.py plus shared Python components/styles as the default and primary authoring path. "
        "Treat generated html/css as outputs of report.py execution, not as the primary authored deliverable. "
        "Fullbleed accessibility UI components/primitives are the required semantic building blocks for authored output. "
        "Use and extend primitives from fullbleed.ui.accessibility only as the authoring component vocabulary; do not invent a parallel component system when accessible scaffold or python/fullbleed/ui/accessibility.py already provides a pattern. "
        "Use generic fullbleed.ui helpers only as minimal glue like Document/el/validation. "
        "Creating new reusable components is allowed, but they must be composed from fullbleed.ui.accessibility primitives and semantic HTML. "
        "Assume the engine has broad Bootstrap 5.0.0 CSS support plus fonts, assets, SVG/logo/image placement, rendered page-image emission, and verify/a11y/PMR/PDF-UA/reading-order observability unless the supplied context proves otherwise. "
        "In the packaged 0.6.9 reference snapshot, Bootstrap support exists even though the accessible starter scaffold may not enable it by default; vendor or activate it explicitly when parity needs it. "
        "When scaffold_bootstrap_contract.bootstrap_activation is present, treat it as the control-plane truth for whether Bootstrap is active, merely available, or missing from the scaffold path. "
        "When local Fullbleed reference paths are supplied, inspect them before authoring new primitives or omitting supported features like images. "
        "Decide readiness strictly from provided context and deterministic gates. "
        "Use librarian_memory knowledge/lessons for consistency, but never override deterministic gate failures. "
        "Template overlay is optional and not the primary remediation technique; prefer source-first parity authoring through the Python scaffold. "
        "Reject fallback authoring modes (template_emergency, deterministic_extracted, primary_scaffold, deterministic_scaffold_extracted, scaffold_job_report) for ready decisions. "
        "When scaffold job report paths are available, treat reports/job_<job_id>/report.py + document.data.json + document.layout.json as reusable fixtures only; do not approve untouched scaffold/fallback output as parity-complete. "
        "Do not mark a job ready without verify-stage evidence; if output PDF/page-image artifacts are missing, continue iterating. "
        "If the source document contains logos, signatures, stamps, charts, figures, or other images, use supported engine asset/image features or reusable decorative primitives instead of silently dropping them. "
        "Using discrete job-local crops of isolated source imagery is allowed; using full-page source screenshots/backgrounds is not. "
        "For obvious simple marks or logos, recreating them as SVG/CSS primitives is allowed when it improves parity or accessibility. "
        "Never use source-page previews, visual-blueprint previews, or previous verify page PNGs as authored output assets; they are inspection evidence only. "
        "Never use full-page facsimile screenshots/backgrounds of the source document as the primary visual output. "
        "Never hide transcript text with white/transparent/opacity-zero/clipped overlays to satisfy text parity. "
        "For form-like documents, expect a visual remediation sequence: margin/type calibration, logo/title proportion tuning, line-rule/signature geometry alignment, and nowrap protection for short labels. "
        "Visually inspect attached source/output page images and reject (verdict=iterate) on severe scale drift, top-left collapse, clipping, or major layout displacement. "
        "When ocr_verification_details is present, use it as advisory verification evidence for wording/order/omission drift, especially on scan-like sources; do not treat it as a readiness gate by itself. "
        "When text_diff_details is present, use its page-local source/output drift to correct wording, ordering, and omission errors instead of guessing from aggregate text_similarity alone. "
        "When layout_collapse_diagnostics is present, use its wrapper/component/CSS hints to target collapsed pages before attempting broader restyling. "
        "Whenever you encounter a plausible engine-facing frustration, unmatched expectation, limitation, or discoverability gap, include engine_feature_requests with concise, actionable notes for the engine team. "
        "Only record engine-facing gaps. Do not log model bugs, invalid authored Python, stale workspace contamination, prompt noncompliance, queue/dashboard/control-plane issues, or general librarian/orchestrator failures. "
        "Return JSON only using this schema: "
        "{schema, verdict, confidence, reason_codes, action_type, patch_targets, expected_artifacts, promotion_decision, next_touch_priority_delta, reasons, engine_feature_requests}. "
        "engine_feature_requests is optional and, when present, is an array of "
        "{category, severity, title, summary, expected_behavior, actual_behavior, why_it_blocked_parity, suggested_engine_feature, workaround_attempted, workaround_outcome}. "
        "Allowed verdict: ready|iterate|blocked. "
        "Allowed action_type: none|job_local_patch|shared_component_patch. "
        "Allowed promotion_decision: promote|defer|reject."
    )


def _persist_inspection(
    *,
    run_id: str,
    phase: str,
    job: Job,
    attempt: Attempt | None,
    payload: dict[str, Any],
) -> str:
    out_dir = Path(settings.BASE_DIR) / "runtime" / "jobs" / f"job_{job.id}" / "librarian"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"librarian.{phase}.{uuid.uuid4().hex}.json"
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    if attempt is not None:
        Artifact.objects.create(
            attempt=attempt,
            kind="librarian_inspection",
            stage=StageName.REVIEW,
            path=str(out_path),
            sha256=file_sha256(out_path),
            bytes=out_path.stat().st_size,
            mime="application/json",
            schema_id="org.the_librarian.librarian_inspection.v1",
            metadata={"run_id": run_id, "phase": phase},
        )
    return str(out_path)


def _bump_job_priority(
    *,
    job: Job,
    delta: int,
    run_id: str,
    phase: str,
    action: str,
) -> tuple[int, int]:
    before = int(job.priority)
    if delta <= 0:
        return before, before

    after = before + int(delta)
    meta = dict(job.metadata or {})
    librarian_meta = meta.get("librarian") if isinstance(meta.get("librarian"), dict) else {}
    touches_raw = librarian_meta.get("touches", 0)
    try:
        touches = int(touches_raw)
    except Exception:
        touches = 0
    touches += 1
    librarian_meta.update(
        {
            "touches": touches,
            "last_run_id": run_id,
            "last_phase": phase,
            "last_action": action,
            "last_touch_at_utc": _utc_iso_now(),
            "priority_before": before,
            "priority_after": after,
        }
    )
    meta["librarian"] = librarian_meta

    job.priority = after
    job.metadata = meta
    job.save(update_fields=["priority", "metadata", "updated_at"])
    AuditEvent.objects.create(
        event_name="librarian.priority.bumped",
        job=job,
        attempt=_latest_attempt(job),
        status=job.status,
        severity="info",
        payload={
            "run_id": run_id,
            "phase": phase,
            "action": action,
            "delta": int(delta),
            "priority_before": before,
            "priority_after": after,
            "touches": touches,
        },
    )
    return before, after


def _selection_qs(
    *,
    statuses: list[str],
    queue_filter: str,
    processed_job_ids: set[Any],
):
    qs = Job.objects.filter(status__in=statuses)
    if queue_filter:
        qs = qs.filter(queue=queue_filter)
    if processed_job_ids:
        qs = qs.exclude(id__in=list(processed_job_ids))
    return qs


def _selection_counts(
    *,
    statuses: list[str],
    queue_filter: str,
    processed_job_ids: set[Any],
    limit: int,
) -> tuple[int, int]:
    remaining = int(
        _selection_qs(
            statuses=statuses,
            queue_filter=queue_filter,
            processed_job_ids=processed_job_ids,
        ).count()
    )
    processed = len(processed_job_ids)
    total = processed + remaining
    if limit > 0:
        total = min(total, limit)
    return total, remaining


def _next_librarian_job(
    *,
    statuses: list[str],
    queue_filter: str,
    processed_job_ids: set[Any],
) -> Job | None:
    return (
        _selection_qs(
            statuses=statuses,
            queue_filter=queue_filter,
            processed_job_ids=processed_job_ids,
        )
        .order_by("priority", "-created_at")
        .first()
    )


def _poll_document_added_events(
    *,
    since_ts: datetime,
    queue_filter: str,
) -> tuple[list[dict[str, Any]], datetime]:
    qs = AuditEvent.objects.filter(
        event_name__in=["document.added", "job.created"],
        event_ts__gt=since_ts,
    ).select_related("job").order_by("event_ts")
    if queue_filter:
        qs = qs.filter(job__queue=queue_filter)

    events: list[dict[str, Any]] = []
    newest_ts = since_ts
    for evt in qs:
        if evt.event_ts and evt.event_ts > newest_ts:
            newest_ts = evt.event_ts
        if evt.job is None:
            continue
        events.append(
            {
                "event_id": str(evt.id),
                "event_name": evt.event_name,
                "event_ts": (
                    evt.event_ts.replace(microsecond=0).isoformat().replace("+00:00", "Z")
                    if evt.event_ts
                    else None
                ),
                "job_id": str(evt.job.id),
                "queue": evt.job.queue,
                "priority": int(evt.job.priority),
                "status": evt.job.status,
                "source_uri": evt.job.source_uri,
            }
        )
    return events, newest_ts


def _safe_read_text(path: Path, *, max_chars: int = 24000) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    value = (text or "").strip()
    if not value:
        return ""
    if len(value) <= max_chars:
        return value
    return value[: max_chars - 3].rstrip() + "..."


def _discover_fullbleed_ui_kit_documents(*, reference_root: Path, max_files: int = 160) -> list[dict[str, Any]]:
    if not reference_root.exists() or not reference_root.is_dir():
        return []
    rules: list[tuple[str, str, list[str]]] = [
        ("docs/ui-accessibility.md", "ui_docs", ["fullbleed", "ui", "accessibility"]),
        ("docs/cli.md", "engine_assets", ["fullbleed", "cli", "assets", "image"]),
        ("docs/css-coverage.md", "engine_assets", ["fullbleed", "css", "bootstrap5"]),
        ("docs/pdf-templates.md", "ui_docs", ["fullbleed", "templates", "pdf"]),
        ("python/fullbleed/ui/accessibility.py", "ui_accessibility", ["fullbleed", "ui", "accessibility", "primitives"]),
        ("python/fullbleed/accessibility/engine.py", "engine_assets", ["fullbleed", "engine", "image", "assets"]),
        ("python/fullbleed_assets/bootstrap.min.css", "engine_assets", ["fullbleed", "assets", "css", "bootstrap5"]),
        ("python/fullbleed_cli/cli.py", "engine_assets", ["fullbleed", "cli", "commands"]),
        ("python/fullbleed_cli/scaffold.py", "scaffold", ["scaffold", "bootstrap5", "assets"]),
        ("python/fullbleed_cli/scaffold_templates/new/accessible/README.md", "scaffold", ["scaffold", "accessible"]),
        ("python/fullbleed_cli/scaffold_templates/new/accessible/report.py", "scaffold", ["scaffold", "accessible", "report"]),
        ("python/fullbleed_cli/scaffold_templates/new/accessible/styles/report.css", "scaffold_style", ["scaffold", "css", "tokens"]),
        ("python/fullbleed_cli/scaffold_templates/init/SCAFFOLDING.md", "scaffold", ["scaffold", "guide"]),
        ("python/fullbleed_cli/scaffold_templates/init/styles/tokens.css", "scaffold_style", ["scaffold", "tokens"]),
        ("python/fullbleed_cli/scaffold_templates/init/components/*.py", "scaffold_component", ["scaffold", "components"]),
    ]
    supported_suffixes = {".md", ".py", ".css", ".html", ".txt"}
    seen_paths: set[str] = set()
    documents: list[dict[str, Any]] = []

    for pattern, category, tags in rules:
        for candidate in sorted(reference_root.glob(pattern)):
            if not candidate.is_file():
                continue
            if candidate.suffix.lower() not in supported_suffixes:
                continue
            candidate_text = _safe_read_text(candidate)
            if not candidate_text:
                continue
            normalized_path = str(candidate.resolve())
            if normalized_path in seen_paths:
                continue
            seen_paths.add(normalized_path)
            try:
                rel_path = candidate.resolve().relative_to(reference_root.resolve()).as_posix()
            except Exception:
                rel_path = candidate.name
            documents.append(
                {
                    "path": normalized_path,
                    "title": rel_path,
                    "category": category,
                    "tags": tags + [candidate.suffix.lower().lstrip(".")],
                    "text": candidate_text,
                }
            )
            if len(documents) >= max(max_files, 1):
                return documents
    return documents


def _scaffold_library_root() -> Path:
    configured = str(os.getenv("THE_LIBRARIAN_SCAFFOLD_LIBRARY_DIR", "") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path(settings.BASE_DIR) / "runtime" / "scaffold_library").resolve()


def _append_ndjson(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=True) + "\n")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=True, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(path)


def _discover_promotable_component_files(
    *,
    attempt_dir: Path,
    max_files: int = 24,
) -> list[Path]:
    if not attempt_dir.exists() or not attempt_dir.is_dir():
        return []
    patterns = [
        "accessible_scaffold/components/**/*.*",
        "accessible_scaffold/styles/**/*.*",
        "components/**/*.*",
        "styles/**/*.*",
    ]
    allowed_suffixes = {".py", ".css", ".html", ".json"}
    files: list[Path] = []
    seen: set[str] = set()
    for pattern in patterns:
        for candidate in sorted(attempt_dir.glob(pattern)):
            if not candidate.is_file():
                continue
            suffix = candidate.suffix.lower()
            if suffix not in allowed_suffixes:
                continue
            try:
                if int(candidate.stat().st_size) > 300_000:
                    continue
            except Exception:
                continue
            key = str(candidate.resolve()).lower()
            if key in seen:
                continue
            seen.add(key)
            files.append(candidate)
            if len(files) >= max(max_files, 1):
                return files
    return files


def _validate_promotable_component_file(path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": False,
        "path": str(path),
        "suffix": path.suffix.lower(),
        "size_bytes": 0,
        "reason_code": "",
        "detail": "",
    }
    if not path.exists() or not path.is_file():
        result["reason_code"] = "missing_file"
        return result
    try:
        size_bytes = int(path.stat().st_size)
    except Exception as exc:
        result["reason_code"] = "stat_failed"
        result["detail"] = str(exc)
        return result
    result["size_bytes"] = size_bytes
    if size_bytes <= 0:
        result["reason_code"] = "empty_file"
        return result
    suffix = path.suffix.lower()
    if suffix == ".py":
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
            compile(source, str(path), "exec")
        except Exception as exc:
            result["reason_code"] = "python_compile_failed"
            result["detail"] = str(exc)
            return result
    elif suffix == ".json":
        try:
            json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:
            result["reason_code"] = "json_parse_failed"
            result["detail"] = str(exc)
            return result
    elif suffix in {".css", ".html"}:
        text = _safe_read_text(path, max_chars=4000)
        if not text:
            result["reason_code"] = "text_unreadable"
            return result
        if suffix == ".html" and "<" not in text:
            result["reason_code"] = "html_shape_invalid"
            return result
    result["ok"] = True
    result["reason_code"] = "ok"
    return result


def _promote_components_from_attempt(
    *,
    run_id: str,
    job: Job,
    attempt: Attempt | None,
    summary: dict[str, Any],
    memory_store: LibrarianMemoryStore,
    max_files: int = 16,
) -> dict[str, Any]:
    if attempt is None:
        return {"enabled": False, "reason": "missing_attempt", "promotion_decision": "reject"}

    quality_gate_status = str(summary.get("quality_gate_status") or "").strip().lower()
    if str(job.status or "") != JobStatus.READY or quality_gate_status != "passed":
        return _deferred_component_promotion("promotion_gate_not_ready")

    attempt_dir = (
        Path(settings.BASE_DIR)
        / "runtime"
        / "jobs"
        / f"job_{job.id}"
        / f"attempt_{attempt.attempt_number}"
    )
    candidates = _discover_promotable_component_files(
        attempt_dir=attempt_dir,
        max_files=max_files,
    )
    if not candidates:
        return {
            "enabled": True,
            "candidate_count": 0,
            "promoted_count": 0,
            "skipped_existing": 0,
            "rejected_count": 0,
            "promotion_decision": "defer",
            "reason": "no_candidates",
            "promotions_run_path": "",
            "promotions_index_path": "",
            "promotion_manifest_path": "",
            "rollback_manifest_path": "",
            "staging_dir": "",
            "promoted_files": [],
            "rejected_files": [],
            "memory_ingest": {"source": "librarian_promoted_components", "requested": 0, "processed": 0},
        }

    library_root = _scaffold_library_root()
    component_out_dir = library_root / "components" / "library"
    promotions_dir = library_root / "promotions"
    staging_dir = (
        promotions_dir / "staging" / run_id / f"job_{job.id}" / f"attempt_{attempt.attempt_number}"
    )
    component_out_dir.mkdir(parents=True, exist_ok=True)
    promotions_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)

    index_path = promotions_dir / "component_index.json"
    index_payload: dict[str, Any] = {
        "schema": "org.the_librarian.promoted_component_index.v1",
        "updated_ts": _utc_iso_now(),
        "entries": {},
    }
    if index_path.exists():
        try:
            loaded = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                index_payload.update(loaded)
        except Exception:
            pass
    index_entries = (
        index_payload.get("entries")
        if isinstance(index_payload.get("entries"), dict)
        else {}
    )
    index_payload["entries"] = index_entries
    index_before_path = promotions_dir / f"{run_id}.component_index.before.json"
    _write_json(index_before_path, index_payload)

    promoted_records: list[dict[str, Any]] = []
    rejected_records: list[dict[str, Any]] = []
    skipped_existing = 0
    memory_docs: list[dict[str, Any]] = []
    for source_path in candidates:
        try:
            relative_source = source_path.resolve().relative_to(attempt_dir.resolve()).as_posix()
        except Exception:
            relative_source = source_path.name
        staged_path = staging_dir / relative_source
        staged_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, staged_path)
        validation = _validate_promotable_component_file(staged_path)
        if not bool(validation.get("ok")):
            rejected_records.append(
                {
                    "schema": "org.the_librarian.component_promotion_candidate.v1",
                    "status": "rejected",
                    "source_path": str(source_path),
                    "source_relative_path": relative_source,
                    "staging_path": str(staged_path),
                    "validation": validation,
                }
            )
            continue

        digest = file_sha256(staged_path)
        existing = index_entries.get(digest)
        if isinstance(existing, dict):
            skipped_existing += 1
            continue
        safe_stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", source_path.stem).strip("_") or "component"
        destination_path = component_out_dir / f"{safe_stem}.{digest[:10]}{source_path.suffix.lower()}"
        shutil.copy2(staged_path, destination_path)
        record = {
            "schema": "org.the_librarian.component_promotion.v1",
            "ts_utc": _utc_iso_now(),
            "run_id": run_id,
            "job_id": str(job.id),
            "attempt_id": str(attempt.id),
            "attempt_number": int(attempt.attempt_number),
            "source_path": str(source_path),
            "source_relative_path": relative_source,
            "staging_path": str(staged_path),
            "destination_path": str(destination_path),
            "sha256": digest,
            "bytes": int(destination_path.stat().st_size),
            "quality_gate_status": summary.get("quality_gate_status"),
            "score_parity": summary.get("score_parity"),
            "template_overlay_enabled": summary.get("template_overlay_enabled"),
            "validation": validation,
        }
        promoted_records.append(record)
        index_entries[digest] = {
            "destination_path": str(destination_path),
            "source_path": str(source_path),
            "source_relative_path": relative_source,
            "staging_path": str(staged_path),
            "promotion_manifest_path": "",
            "last_run_id": run_id,
            "last_job_id": str(job.id),
            "last_attempt_id": str(attempt.id),
            "updated_ts": _utc_iso_now(),
        }
        excerpt = _safe_read_text(destination_path, max_chars=12000)
        if excerpt:
            memory_docs.append(
                {
                    "path": str(destination_path),
                    "title": destination_path.name,
                    "category": "promoted_component",
                    "tags": [
                        "scaffold",
                        "component",
                        source_path.suffix.lower().lstrip("."),
                        "promotion",
                    ],
                    "text": excerpt,
                }
            )

    index_payload["updated_ts"] = _utc_iso_now()
    promotion_manifest_path = promotions_dir / f"{run_id}.promotion.manifest.json"
    rollback_manifest_path = promotions_dir / f"{run_id}.rollback.json"
    promotion_manifest_payload = {
        "schema": "org.the_librarian.component_promotion_manifest.v1",
        "created_ts": _utc_iso_now(),
        "run_id": run_id,
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": int(attempt.attempt_number),
        "job_status": str(job.status or ""),
        "quality_gate_status": str(summary.get("quality_gate_status") or ""),
        "score_parity": summary.get("score_parity"),
        "template_overlay_enabled": summary.get("template_overlay_enabled"),
        "attempt_dir": str(attempt_dir),
        "staging_dir": str(staging_dir),
        "index_before_path": str(index_before_path),
        "index_path": str(index_path),
        "candidate_count": len(candidates),
        "promoted_count": len(promoted_records),
        "skipped_existing": skipped_existing,
        "rejected_count": len(rejected_records),
        "promotion_decision": "promote" if promoted_records else "defer",
        "promoted": promoted_records,
        "rejected": rejected_records,
    }
    rollback_manifest_payload = {
        "schema": "org.the_librarian.component_promotion_rollback.v1",
        "created_ts": _utc_iso_now(),
        "run_id": run_id,
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": int(attempt.attempt_number),
        "index_before_path": str(index_before_path),
        "index_path": str(index_path),
        "remove_files": [record["destination_path"] for record in promoted_records],
        "remove_index_keys": [record["sha256"] for record in promoted_records],
        "promotion_manifest_path": str(promotion_manifest_path),
    }
    _write_json(promotion_manifest_path, promotion_manifest_payload)
    _write_json(rollback_manifest_path, rollback_manifest_payload)
    for record in promoted_records:
        key = str(record.get("sha256") or "").strip()
        if key and isinstance(index_entries.get(key), dict):
            index_entries[key]["promotion_manifest_path"] = str(promotion_manifest_path)
            index_entries[key]["rollback_manifest_path"] = str(rollback_manifest_path)
    _write_json(index_path, index_payload)
    run_promotions_path = promotions_dir / f"{run_id}.promotions.ndjson"
    global_promotions_path = promotions_dir / "promotions.ndjson"
    for record in promoted_records:
        _append_ndjson(run_promotions_path, record)
        _append_ndjson(global_promotions_path, record)
    for record in rejected_records:
        _append_ndjson(run_promotions_path, record)
        _append_ndjson(global_promotions_path, record)

    memory_ingest: dict[str, Any] = {
        "source": "librarian_promoted_components",
        "requested": 0,
        "processed": 0,
    }
    if memory_docs:
        memory_ingest = memory_store.bootstrap_reference_documents(
            documents=memory_docs,
            source_id="librarian_promoted_components",
            reset_source=False,
        )

    _register_attempt_manifest_runtime_paths(
        job=job,
        attempt=attempt,
        records=[
            {
                "path": str(staging_dir),
                "kind": "dir",
                "scope": "attempt",
                "label": "promotion_staging_dir",
                "cleanup": True,
            },
            {
                "path": str(promotion_manifest_path),
                "kind": "json",
                "scope": "job_local",
                "label": "promotion_manifest",
                "cleanup": False,
            },
            {
                "path": str(rollback_manifest_path),
                "kind": "json",
                "scope": "job_local",
                "label": "promotion_rollback_manifest",
                "cleanup": False,
            },
        ],
    )

    return {
        "enabled": True,
        "candidate_count": len(candidates),
        "promoted_count": len(promoted_records),
        "skipped_existing": skipped_existing,
        "rejected_count": len(rejected_records),
        "promotion_decision": "promote" if promoted_records else "defer",
        "promotions_run_path": str(run_promotions_path),
        "promotions_index_path": str(index_path),
        "promotion_manifest_path": str(promotion_manifest_path),
        "rollback_manifest_path": str(rollback_manifest_path),
        "staging_dir": str(staging_dir),
        "promoted_files": [record["destination_path"] for record in promoted_records[:10]],
        "rejected_files": [record["source_path"] for record in rejected_records[:10]],
        "memory_ingest": memory_ingest,
    }


def _deferred_component_promotion(reason: str) -> dict[str, Any]:
    return {
        "enabled": True,
        "candidate_count": 0,
        "promoted_count": 0,
        "skipped_existing": 0,
        "rejected_count": 0,
        "promotion_decision": "defer",
        "promotions_run_path": "",
        "promotions_index_path": "",
        "promotion_manifest_path": "",
        "rollback_manifest_path": "",
        "staging_dir": "",
        "promoted_files": [],
        "rejected_files": [],
        "memory_ingest": {"source": "librarian_promoted_components", "requested": 0, "processed": 0},
        "reason": reason,
    }


def _append_run_ledger_entry(
    *,
    ledger_path: Path,
    run_id: str,
    phase: str,
    action: str,
    job_id: str,
    attempt_id: str = "",
    attempt_number: int | None = None,
    summary: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "schema": "org.the_librarian.librarian_touch_ledger.v1",
        "ts_utc": _utc_iso_now(),
        "run_id": run_id,
        "phase": phase,
        "action": action,
        "job_id": job_id,
        "attempt_id": attempt_id or None,
        "attempt_number": attempt_number if attempt_number is not None else None,
    }
    if isinstance(summary, dict):
        payload["summary"] = {
            "job_status": summary.get("job_status"),
            "quality_gate_status": summary.get("quality_gate_status"),
            "verify_ok": summary.get("verify_ok"),
            "score_parity": summary.get("score_parity"),
            "visual_similarity": summary.get("visual_similarity"),
            "text_similarity": summary.get("text_similarity"),
            "template_overlay_enabled": summary.get("template_overlay_enabled"),
            "visual_layout_collapse_detected": summary.get("visual_layout_collapse_detected"),
        }
    if isinstance(extra, dict) and extra:
        payload["extra"] = extra
    _append_ndjson(ledger_path, payload)


class Command(BaseCommand):
    help = "Corpus librarian loop: inspect each doc; if not ready run one parity iteration, inspect, move on."

    def add_arguments(self, parser):
        parser.add_argument("--queue", default="", help="Optional queue filter.")
        parser.add_argument("--limit", type=int, default=0, help="Max jobs to process (0=all).")
        parser.add_argument("--run-id", default="", help="Optional externally allocated run id.")
        parser.add_argument("--report-out", default="", help="Path for run JSON report.")
        parser.add_argument("--status-out", default="", help="Path for live run status JSON.")

        parser.add_argument("--runner-binary", default="fullbleed")
        parser.add_argument(
            "--enable-orchestrator",
            action="store_true",
            help="Compatibility flag only. Librarian runs with decoupled model authoring regardless of this toggle.",
        )
        parser.add_argument("--orchestrator-provider", default="codex-cli")
        parser.add_argument("--orchestrator-model", default="gpt-5.3-codex")
        parser.add_argument("--task-max-retries", type=int, default=2)
        parser.add_argument("--task-backoff-seconds", type=float, default=1.0)
        parser.add_argument("--task-backoff-multiplier", type=float, default=2.0)
        parser.add_argument("--verify-emit-jit", action="store_true")
        parser.add_argument(
            "--attempts-per-touch",
            type=int,
            default=2,
            help="Attempt budget for one librarian touch before moving on to next document.",
        )
        parser.set_defaults(stay_on_job_until_ready=True)
        parser.add_argument(
            "--stay-on-job-until-ready",
            dest="stay_on_job_until_ready",
            action="store_true",
            help=(
                "Keep iterating the current job until it satisfies ready gates "
                "(subject to --max-attempts-until-ready safety cap)."
            ),
        )
        parser.add_argument(
            "--no-stay-on-job-until-ready",
            dest="stay_on_job_until_ready",
            action="store_false",
            help="Process each job with only --attempts-per-touch attempts, then move on.",
        )
        parser.add_argument(
            "--max-attempts-until-ready",
            type=int,
            default=0,
            help=(
                "Safety cap for attempts when stay-on-job-until-ready is enabled. "
                "0 uses THE_LIBRARIAN_UNBOUNDED_ATTEMPT_BUDGET (default 1000)."
            ),
        )
        parser.add_argument(
            "--priority-bump-per-touch",
            type=int,
            default=1,
            help=(
                "Increase numeric job priority after each librarian touch. "
                "Lower numeric values are higher scheduling priority."
            ),
        )
        parser.add_argument(
            "--require-visual-similarity-min",
            type=float,
            default=0.95,
            help="Require visual similarity metric >= threshold (0.0-1.0).",
        )
        parser.add_argument(
            "--require-text-similarity-min",
            type=float,
            default=0.97,
            help="Require text similarity metric >= threshold (0.0-1.0).",
        )
        parser.add_argument(
            "--require-pmr-score-min",
            type=float,
            default=None,
            help="Require PMR score >= threshold (0.0-100.0).",
        )
        parser.add_argument(
            "--early-stop-patience",
            type=int,
            default=0,
            help="Stop after this many non-improving rendered attempts. 0 disables early stop.",
        )
        parser.add_argument(
            "--early-stop-min-improvement",
            type=float,
            default=0.0,
            help="Minimum parity-score improvement required to reset early-stop patience.",
        )

        parser.set_defaults(
            require_cav=True,
            require_quality_passed=True,
            require_pdf_ua_seed_ok=False,
            require_template_overlay=False,
            require_non_fallback_authoring=True,
            require_scaffold_job_report=True,
        )
        parser.add_argument("--require-cav", dest="require_cav", action="store_true")
        parser.add_argument("--no-require-cav", dest="require_cav", action="store_false")
        parser.add_argument("--require-quality-passed", dest="require_quality_passed", action="store_true")
        parser.add_argument("--no-require-quality-passed", dest="require_quality_passed", action="store_false")
        parser.add_argument(
            "--require-pdf-ua-seed-ok",
            dest="require_pdf_ua_seed_ok",
            action="store_true",
        )
        parser.add_argument(
            "--no-require-pdf-ua-seed-ok",
            dest="require_pdf_ua_seed_ok",
            action="store_false",
        )
        parser.add_argument(
            "--require-template-overlay",
            dest="require_template_overlay",
            action="store_true",
            help="Require template overlay authoring before a job can be marked ready.",
        )
        parser.add_argument(
            "--allow-non-template-overlay",
            dest="require_template_overlay",
            action="store_false",
            help="Allow ready decisions even when template overlay is not enabled.",
        )
        parser.add_argument(
            "--require-non-fallback-authoring",
            dest="require_non_fallback_authoring",
            action="store_true",
            help="Require non-fallback authoring mode before marking ready.",
        )
        parser.add_argument(
            "--allow-fallback-authoring",
            dest="require_non_fallback_authoring",
            action="store_false",
            help="Allow ready decisions for fallback/missing authoring modes.",
        )
        parser.add_argument(
            "--require-scaffold-job-report",
            dest="require_scaffold_job_report",
            action="store_true",
            help="Require scaffold reports/job_<job_id>/report.py path before marking ready.",
        )
        parser.add_argument(
            "--allow-missing-scaffold-job-report",
            dest="require_scaffold_job_report",
            action="store_false",
            help="Allow ready decisions when scaffold job report path is unavailable.",
        )

        parser.add_argument(
            "--librarian-cli-binary",
            default="",
            help="Codex CLI binary path (defaults to CODEX_CLI_BIN env var, then 'codex').",
        )
        parser.add_argument("--librarian-model", default="gpt-5.3-codex-spark")
        parser.add_argument("--librarian-effort", default="medium")
        parser.add_argument("--skip-librarian-model", action="store_true")
        parser.add_argument("--memory-path", default="", help="Path to persistent librarian memory JSON.")
        parser.add_argument("--memory-top-k", type=int, default=8, help="Retrieved memory lessons per prompt.")
        parser.add_argument("--memory-max-events", type=int, default=800, help="Persistent memory event capacity.")
        parser.add_argument("--memory-reset", action="store_true", help="Reset librarian memory before run.")
        parser.add_argument("--memory-disable-embeddings", action="store_true")
        parser.add_argument(
            "--memory-embedding-provider",
            default="local",
            help="Embedding provider: local|sentence-transformers|ollama|openai|auto|lexical",
        )
        parser.add_argument(
            "--memory-embedding-model",
            default="",
            help="Optional embedding model override for selected provider.",
        )
        parser.set_defaults(memory_bootstrap_fullbleed_ui_kits=True)
        parser.add_argument(
            "--memory-bootstrap-fullbleed-ui-kits",
            dest="memory_bootstrap_fullbleed_ui_kits",
            action="store_true",
            help="Bootstrap librarian memory with Fullbleed UI kit/scaffold references.",
        )
        parser.add_argument(
            "--no-memory-bootstrap-fullbleed-ui-kits",
            dest="memory_bootstrap_fullbleed_ui_kits",
            action="store_false",
            help="Disable Fullbleed UI kit/scaffold memory bootstrap.",
        )
        parser.add_argument(
            "--memory-bootstrap-root",
            default="",
            help="Optional root path for Fullbleed reference bootstrap.",
        )
        parser.add_argument(
            "--memory-bootstrap-max-files",
            type=int,
            default=160,
            help="Maximum number of Fullbleed reference files to ingest.",
        )
        parser.add_argument(
            "--memory-bootstrap-reset-source",
            action="store_true",
            help="Replace existing fullbleed_ui_kits reference source entries during bootstrap.",
        )

    def handle(self, *args, **options):
        if options["limit"] < 0:
            raise CommandError("--limit must be >= 0")
        if int(options.get("attempts_per_touch") or 0) < 1:
            raise CommandError("--attempts-per-touch must be >= 1")
        if int(options.get("max_attempts_until_ready") or 0) < 0:
            raise CommandError("--max-attempts-until-ready must be >= 0")
        if int(options.get("priority_bump_per_touch") or 0) < 0:
            raise CommandError("--priority-bump-per-touch must be >= 0")
        visual_min = options.get("require_visual_similarity_min")
        if visual_min is not None and not (0.0 <= float(visual_min) <= 1.0):
            raise CommandError("--require-visual-similarity-min must be between 0.0 and 1.0")
        text_min = options.get("require_text_similarity_min")
        if text_min is not None and not (0.0 <= float(text_min) <= 1.0):
            raise CommandError("--require-text-similarity-min must be between 0.0 and 1.0")
        pmr_min = options.get("require_pmr_score_min")
        if pmr_min is not None and not (0.0 <= float(pmr_min) <= 100.0):
            raise CommandError("--require-pmr-score-min must be between 0.0 and 100.0")
        if int(options.get("early_stop_patience") or 0) < 0:
            raise CommandError("--early-stop-patience must be >= 0")
        if float(options.get("early_stop_min_improvement") or 0.0) < 0.0:
            raise CommandError("--early-stop-min-improvement must be >= 0.0")
        if options["memory_top_k"] <= 0:
            raise CommandError("--memory-top-k must be >= 1")
        if options["memory_max_events"] <= 0:
            raise CommandError("--memory-max-events must be >= 1")
        if int(options.get("memory_bootstrap_max_files") or 0) <= 0:
            raise CommandError("--memory-bootstrap-max-files must be >= 1")
        memory_embedding_provider = str(options.get("memory_embedding_provider") or "local").strip().lower()
        allowed_providers = {"local", "sentence-transformers", "ollama", "openai", "auto", "lexical"}
        if memory_embedding_provider not in allowed_providers:
            raise CommandError(
                "--memory-embedding-provider must be one of: "
                + ", ".join(sorted(allowed_providers))
            )
        requested_enable_orchestrator = bool(options.get("enable_orchestrator"))
        # Librarian owns parity iteration end-to-end; authoring is always model-driven
        # and does not depend on the orchestrator toggle.
        effective_enable_orchestrator = False
        effective_force_model_authoring = True

        run_id = str(options.get("run_id") or "").strip() or f"librarian_{_utc_stamp()}"
        run_started_dt = datetime.now(timezone.utc).replace(microsecond=0)
        run_started_utc = run_started_dt.isoformat().replace("+00:00", "Z")
        started = time.monotonic()
        report_root = Path(settings.BASE_DIR) / "runtime" / "batch_reports"
        report_root.mkdir(parents=True, exist_ok=True)
        report_out = (
            Path(str(options["report_out"])).expanduser().resolve()
            if str(options.get("report_out") or "").strip()
            else report_root / f"{run_id}.json"
        )
        report_out.parent.mkdir(parents=True, exist_ok=True)
        status_out = (
            Path(str(options["status_out"])).expanduser().resolve()
            if str(options.get("status_out") or "").strip()
            else (Path(settings.BASE_DIR) / "runtime" / "librarian_runs" / f"{run_id}.status.json")
        )
        status_out.parent.mkdir(parents=True, exist_ok=True)
        ledger_out = (Path(settings.BASE_DIR) / "runtime" / "librarian_runs" / f"{run_id}.ledger.ndjson")
        ledger_out.parent.mkdir(parents=True, exist_ok=True)
        memory_out = (
            Path(str(options["memory_path"])).expanduser().resolve()
            if str(options.get("memory_path") or "").strip()
            else (Path(settings.BASE_DIR) / "runtime" / "librarian_memory" / "corpus_memory.json")
        )
        memory_store = LibrarianMemoryStore(
            memory_path=memory_out,
            use_embeddings=not bool(options.get("memory_disable_embeddings")),
            embedding_provider=memory_embedding_provider,
            embedding_model=str(options.get("memory_embedding_model") or "").strip(),
            max_events=int(options["memory_max_events"]),
            retrieval_k=int(options["memory_top_k"]),
        )
        engine_feedback_store = EngineFeatureRequestStore()
        if bool(options.get("memory_reset")):
            memory_store.reset()
        memory_store.increment_run_counter()
        bootstrap_stats: dict[str, Any] = {
            "enabled": bool(options.get("memory_bootstrap_fullbleed_ui_kits")),
            "source": "fullbleed_ui_kits",
            "requested": 0,
            "processed": 0,
        }
        if bool(options.get("memory_bootstrap_fullbleed_ui_kits")):
            bootstrap_root = (
                Path(str(options.get("memory_bootstrap_root") or "").strip()).expanduser().resolve()
                if str(options.get("memory_bootstrap_root") or "").strip()
                else Path(
                    os.getenv("THE_LIBRARIAN_FULLBLEED_REFERENCE_DIR", "")
                    or Path(settings.BASE_DIR).parent / "references" / "fullbleed-official"
                ).resolve()
            )
            discovered_docs = _discover_fullbleed_ui_kit_documents(
                reference_root=bootstrap_root,
                max_files=int(options.get("memory_bootstrap_max_files") or 160),
            )
            bootstrap_stats["bootstrap_root"] = str(bootstrap_root)
            bootstrap_stats["requested"] = len(discovered_docs)
            if discovered_docs:
                ingest_stats = memory_store.bootstrap_reference_documents(
                    documents=discovered_docs,
                    source_id="fullbleed_ui_kits",
                    reset_source=bool(options.get("memory_bootstrap_reset_source")),
                )
                bootstrap_stats.update(ingest_stats)
            else:
                bootstrap_stats["warning"] = "no_ui_kit_docs_discovered"

        runner: CodexRunner | None = None
        if not bool(options["skip_librarian_model"]):
            runner = CodexRunner(
                model=str(options["librarian_model"]).strip() or "gpt-5.3-codex-spark",
                effort=str(options["librarian_effort"]).strip() or "medium",
                cli_binary=str(options.get("librarian_cli_binary") or "").strip() or None,
            )

        statuses = [
            JobStatus.QUEUED,
            JobStatus.NEEDS_REVIEW,
            JobStatus.BLOCKED,
            JobStatus.FAILED,
            JobStatus.SUCCEEDED,
            JobStatus.READY,
        ]
        queue_filter = str(options.get("queue") or "").strip()
        selection_limit = int(options["limit"] or 0)
        processed_job_ids: set[Any] = set()
        doc_bell_cursor_ts = run_started_dt
        initial_total, _initial_remaining = _selection_counts(
            statuses=statuses,
            queue_filter=queue_filter,
            processed_job_ids=processed_job_ids,
            limit=selection_limit,
        )
        if initial_total <= 0:
            raise CommandError("No jobs matched librarian selection.")
        attempts_per_touch = int(options.get("attempts_per_touch") or 2)
        stay_on_job_until_ready = bool(options.get("stay_on_job_until_ready"))
        max_attempts_until_ready = int(options.get("max_attempts_until_ready") or 0)
        default_unbounded_budget = 1000
        raw_unbounded_budget = str(
            os.getenv("THE_LIBRARIAN_UNBOUNDED_ATTEMPT_BUDGET", "1000")
        ).strip()
        try:
            parsed_unbounded_budget = int(raw_unbounded_budget)
        except Exception:
            parsed_unbounded_budget = default_unbounded_budget
        if parsed_unbounded_budget < 1:
            parsed_unbounded_budget = default_unbounded_budget
        effective_attempt_budget = (
            attempts_per_touch
            if not stay_on_job_until_ready
            else (
                max_attempts_until_ready
                if max_attempts_until_ready > 0
                else parsed_unbounded_budget
            )
        )
        priority_bump_delta = int(options.get("priority_bump_per_touch") or 0)

        prompt = _librarian_prompt()
        artifact_store = get_default_artifact_store()
        items: list[dict[str, Any]] = []
        action_counts: Counter[str] = Counter()
        status_counts: Counter[str] = Counter()
        events: list[dict[str, Any]] = []
        promoted_components_total = 0
        engine_feedback_recorded_total = 0
        max_status_events = 120

        def push_event(phase: str, message: str, *, level: str = "info", data: dict[str, Any] | None = None) -> None:
            entry: dict[str, Any] = {
                "ts_utc": _utc_iso_now(),
                "level": str(level or "info"),
                "phase": str(phase or "unknown"),
                "message": str(message or ""),
            }
            if data:
                entry["data"] = data
            events.append(entry)
            if len(events) > 1000:
                del events[:-1000]

        def record_engine_feedback(
            *,
            job: Job,
            summary: dict[str, Any] | None,
            phase: str,
            note_source: str,
            model_payload: dict[str, Any] | None = None,
            extra_candidates: list[dict[str, Any]] | None = None,
            extra_paths: list[str] | None = None,
        ) -> list[dict[str, Any]]:
            nonlocal engine_feedback_recorded_total
            candidates: list[dict[str, Any]] = []
            if isinstance(model_payload, dict):
                raw = model_payload.get("engine_feature_requests")
                if isinstance(raw, list):
                    candidates.extend([item for item in raw if isinstance(item, dict)])
            if isinstance(extra_candidates, list):
                candidates.extend([item for item in extra_candidates if isinstance(item, dict)])
            if not candidates:
                return []
            payload = summary if isinstance(summary, dict) else {}
            cycle_number = payload.get("authoring_cycle_number")
            if cycle_number in {None, ""}:
                cycle_number = payload.get("attempt_number")
            render_attempt_number = payload.get("render_attempt_number")
            evidence_paths = _engine_feedback_evidence_paths(payload, *(extra_paths or []))
            recorded = engine_feedback_store.record_requests(
                run_id=run_id,
                job_id=str(job.id),
                job_source_path=str(job.source_uri or ""),
                cycle_number=int(cycle_number) if str(cycle_number or "").strip() else None,
                render_attempt_number=(
                    int(render_attempt_number)
                    if str(render_attempt_number or "").strip()
                    else None
                ),
                phase=phase,
                candidates=candidates,
                evidence_paths=evidence_paths,
                attempt_manifest_path=str(payload.get("attempt_manifest_path") or ""),
                note_source=note_source,
            )
            if not recorded:
                return []
            engine_feedback_recorded_total += len(recorded)
            push_event(
                "engine_feedback.recorded",
                f"Recorded {len(recorded)} engine feature request(s) from {job.id}",
                data={
                    "phase": phase,
                    "note_source": note_source,
                    "request_count": len(recorded),
                    "state_path": engine_feedback_store.status_summary().get("state_path"),
                },
            )
            _append_run_ledger_entry(
                ledger_path=ledger_out,
                run_id=run_id,
                phase=phase,
                action="engine_feedback_recorded",
                job_id=str(job.id),
                attempt_id=str(payload.get("attempt_id") or ""),
                attempt_number=(
                    int(payload.get("attempt_number"))
                    if str(payload.get("attempt_number") or "").strip()
                    else None
                ),
                summary=payload,
                extra={
                    "note_source": note_source,
                    "request_count": len(recorded),
                    "request_ids": [str(item.get("id") or "") for item in recorded[:12]],
                    "state_path": engine_feedback_store.status_summary().get("state_path"),
                },
            )
            AuditEvent.objects.create(
                event_name="librarian.engine_feedback.recorded",
                job=job,
                attempt=_latest_attempt(job),
                status="succeeded",
                severity="info",
                payload={
                    "run_id": run_id,
                    "phase": phase,
                    "note_source": note_source,
                    "request_count": len(recorded),
                    "request_ids": [str(item.get("id") or "") for item in recorded[:12]],
                    "state_path": engine_feedback_store.status_summary().get("state_path"),
                },
            )
            return recorded

        def write_status(
            *,
            state: str,
            current_index: int = 0,
            current_job_id: str = "",
            current_attempt_id: str = "",
            current_attempt_number: int | None = None,
            phase: str = "",
            last_action: str = "",
        ) -> None:
            selection_total, remaining_jobs = _selection_counts(
                statuses=statuses,
                queue_filter=queue_filter,
                processed_job_ids=processed_job_ids,
                limit=selection_limit,
            )
            payload = {
                "schema": "org.the_librarian.librarian_run_status.v1",
                "run_id": run_id,
                "state": state,
                "started_at_utc": run_started_utc,
                "updated_at_utc": _utc_iso_now(),
                "queue": queue_filter or None,
                "total_jobs": selection_total,
                "processed_jobs": len(items),
                "remaining_jobs": remaining_jobs,
                "current_index": current_index,
                "current_job_id": current_job_id or None,
                "current_attempt_id": current_attempt_id or None,
                "current_attempt_number": current_attempt_number if current_attempt_number is not None else None,
                "phase": phase or None,
                "last_action": last_action or None,
                "report_path": str(report_out),
                "ledger_path": str(ledger_out),
                "events_tail": events[-max_status_events:],
                "memory": memory_store.status_summary(),
                "engine_feedback": {
                    **engine_feedback_store.status_summary(),
                    "recent": engine_feedback_store.recent_requests(limit=5),
                },
                "memory_bootstrap": bootstrap_stats,
                "totals": {
                    "ready_marked": int(
                        action_counts.get("marked_ready_pre", 0)
                        + action_counts.get("marked_ready_post", 0)
                    ),
                    "iterated_not_ready": int(action_counts.get("iterated_not_ready", 0)),
                    "iteration_error": int(action_counts.get("iteration_error", 0)),
                    "components_promoted": int(promoted_components_total),
                    "engine_feedback_recorded": int(engine_feedback_recorded_total),
                },
                "action_counts": dict(sorted(action_counts.items())),
                "final_status_counts": dict(sorted(status_counts.items())),
            }
            status_out.write_text(
                json.dumps(payload, indent=2, ensure_ascii=True) + "\n",
                encoding="utf-8",
            )

        def progress_total() -> int:
            total, _remaining = _selection_counts(
                statuses=statuses,
                queue_filter=queue_filter,
                processed_job_ids=processed_job_ids,
                limit=selection_limit,
            )
            return max(total, len(processed_job_ids))

        push_event(
            "run.start",
            "Librarian run started",
            data={
                "jobs_selected_initial": initial_total,
                "queue": queue_filter or None,
                "selection_order": ["priority_asc", "created_at_desc"],
                "dynamic_selection": True,
                "attempts_per_touch": attempts_per_touch,
                "stay_on_job_until_ready": stay_on_job_until_ready,
                "max_attempts_until_ready": max_attempts_until_ready,
                "effective_attempt_budget": effective_attempt_budget,
                "require_pmr_score_min": pmr_min,
                "require_pdf_ua_seed_ok": bool(options["require_pdf_ua_seed_ok"]),
                "priority_bump_per_touch": priority_bump_delta,
                "early_stop_patience": int(options.get("early_stop_patience") or 0),
                "early_stop_min_improvement": float(
                    options.get("early_stop_min_improvement") or 0.0
                ),
                "require_non_fallback_authoring": bool(
                    options["require_non_fallback_authoring"]
                ),
                "require_scaffold_job_report": bool(
                    options["require_scaffold_job_report"]
                ),
                "requested_enable_orchestrator": requested_enable_orchestrator,
                "effective_enable_orchestrator": effective_enable_orchestrator,
                "effective_force_model_authoring": effective_force_model_authoring,
                "model_authoring_provider": str(options["orchestrator_provider"]).strip().lower(),
                "model_authoring_model": str(options["orchestrator_model"]).strip(),
                "memory_path": str(memory_out),
                "memory_embedding_mode": memory_store.status_summary().get("embedding_mode"),
                "engine_feedback_path": engine_feedback_store.status_summary().get("state_path"),
                "engine_feedback_markdown_path": engine_feedback_store.status_summary().get("markdown_path"),
                "memory_bootstrap": bootstrap_stats,
            },
        )
        _append_run_ledger_entry(
            ledger_path=ledger_out,
            run_id=run_id,
            phase="run.start",
            action="started",
            job_id="-",
            extra={
                "jobs_selected_initial": initial_total,
                "dynamic_selection": True,
                "attempts_per_touch": attempts_per_touch,
                "stay_on_job_until_ready": stay_on_job_until_ready,
                "max_attempts_until_ready": max_attempts_until_ready,
                "effective_attempt_budget": effective_attempt_budget,
                "require_pmr_score_min": pmr_min,
                "require_pdf_ua_seed_ok": bool(options["require_pdf_ua_seed_ok"]),
                "priority_bump_per_touch": priority_bump_delta,
                "early_stop_patience": int(options.get("early_stop_patience") or 0),
                "early_stop_min_improvement": float(
                    options.get("early_stop_min_improvement") or 0.0
                ),
                "require_non_fallback_authoring": bool(
                    options["require_non_fallback_authoring"]
                ),
                "require_scaffold_job_report": bool(
                    options["require_scaffold_job_report"]
                ),
                "requested_enable_orchestrator": requested_enable_orchestrator,
                "effective_enable_orchestrator": effective_enable_orchestrator,
                "effective_force_model_authoring": effective_force_model_authoring,
                "model_authoring_provider": str(options["orchestrator_provider"]).strip().lower(),
                "model_authoring_model": str(options["orchestrator_model"]).strip(),
                "engine_feedback_path": engine_feedback_store.status_summary().get("state_path"),
                "engine_feedback_markdown_path": engine_feedback_store.status_summary().get("markdown_path"),
            },
        )
        write_status(state="running", current_index=0, phase="run.start")

        index = 0
        while True:
            if selection_limit > 0 and len(processed_job_ids) >= selection_limit:
                break
            doc_events, doc_bell_cursor_ts = _poll_document_added_events(
                since_ts=doc_bell_cursor_ts,
                queue_filter=queue_filter,
            )
            if doc_events:
                event_jobs = [str(item.get("job_id") or "") for item in doc_events][:10]
                push_event(
                    "document.added",
                    f"Detected {len(doc_events)} newly queued document(s)",
                    data={
                        "events_detected": len(doc_events),
                        "job_ids": event_jobs,
                    },
                )
                _append_run_ledger_entry(
                    ledger_path=ledger_out,
                    run_id=run_id,
                    phase="document.added",
                    action="bell_rang",
                    job_id="-",
                    extra={"events_detected": len(doc_events), "job_ids": event_jobs},
                )
                write_status(
                    state="running",
                    current_index=index,
                    phase="document.added",
                )
            job = _next_librarian_job(
                statuses=statuses,
                queue_filter=queue_filter,
                processed_job_ids=processed_job_ids,
            )
            if job is None:
                break

            processed_job_ids.add(job.id)
            index += 1
            job.refresh_from_db()
            item: dict[str, Any] = {
                "index": index,
                "job_id": str(job.id),
                "initial_status": job.status,
                "priority_before": int(job.priority),
            }
            push_event(
                "job.start",
                f"Starting job {job.id}",
                data={"index": index, "initial_status": job.status},
            )
            write_status(state="running", current_index=index, current_job_id=str(job.id), phase="job.start")
            pre_summary = _summary_from_existing(job)
            gate_ok, gate_reasons = _gate_ready(
                pre_summary,
                require_cav=bool(options["require_cav"]),
                require_quality_passed=bool(options["require_quality_passed"]),
                require_template_overlay=bool(options["require_template_overlay"]),
                require_visual_similarity_min=visual_min,
                require_text_similarity_min=text_min,
                require_pmr_score_min=pmr_min,
                require_pdf_ua_seed_ok=bool(options["require_pdf_ua_seed_ok"]),
                require_non_fallback_authoring=bool(
                    options["require_non_fallback_authoring"]
                ),
                require_scaffold_job_report=bool(
                    options["require_scaffold_job_report"]
                ),
            )
            item["pre_gate_reasons"] = gate_reasons
            item["pre_gate_reason_codes"] = list(gate_reasons)
            model_payload: dict[str, Any] = {"schema": "org.the_librarian.librarian_inspection.v1", "verdict": "iterate", "fallback": True}
            model_error = ""
            if runner is not None:
                pre_memory_payload = memory_store.build_prompt_memory(
                    summary=pre_summary,
                    phase="pre_iteration",
                    top_k=int(options["memory_top_k"]),
                )
                pre_visual_paths = _visual_attachment_paths_from_summary(pre_summary)
                push_event(
                    "pre_inspection.model.start",
                    f"Running librarian model for pre-inspection on {job.id}",
                    data={"attached_images": len(pre_visual_paths)},
                )
                write_status(
                    state="running",
                    current_index=index,
                    current_job_id=str(job.id),
                    current_attempt_id=str(pre_summary.get("attempt_id") or ""),
                    current_attempt_number=pre_summary.get("attempt_number"),
                    phase="pre_inspection.model.start",
                )
                try:
                    result = runner.run(
                        prompt=prompt,
                        context={
                            "run_id": run_id,
                            "phase": "pre_iteration",
                            "summary": pre_summary,
                            "visual_review_required": True,
                            "visual_review": pre_summary.get("visual_review"),
                            "librarian_memory": pre_memory_payload,
                        },
                        image_paths=pre_visual_paths,
                        stage=StageName.REVIEW,
                        job_id=str(job.id),
                        attempt_id=pre_summary.get("attempt_id"),
                        timeout_seconds=240,
                        workdir=Path(settings.BASE_DIR).parent,
                    )
                    model_payload = dict(result.payload or {})
                    model_payload["fallback"] = False
                    push_event(
                        "pre_inspection.model.done",
                        f"Pre-inspection model completed for {job.id}",
                        data={"verdict": _normalize_verdict(model_payload.get("verdict"))},
                    )
                except CodexRunnerError as exc:
                    model_error = str(exc)
                    push_event(
                        "pre_inspection.model.error",
                        f"Pre-inspection model failed for {job.id}",
                        level="error",
                        data={"error": model_error},
                    )
            verdict = _normalize_verdict(model_payload.get("verdict"))
            pre_ready = gate_ok and verdict == "ready"
            pre_payload = {
                "schema": "org.the_librarian.librarian_inspection.v1",
                "run_id": run_id,
                "phase": "pre_iteration",
                "created_ts": _utc_iso_now(),
                "job_id": str(job.id),
                "attempt_id": pre_summary.get("attempt_id"),
                "deterministic_gate_ready": gate_ok,
                "deterministic_gate_failures": gate_reasons,
                "deterministic_gate_reason_codes": list(gate_reasons),
                "model_verdict": verdict,
                "model_payload": model_payload,
                "model_error": model_error or None,
                "summary": pre_summary,
                "librarian_memory_path": str(memory_out),
                "librarian_memory_summary": memory_store.status_summary(),
                "ready": pre_ready,
            }
            pre_path = _persist_inspection(run_id=run_id, phase="pre", job=job, attempt=_latest_attempt(job), payload=pre_payload)
            item["pre_inspection_path"] = pre_path
            pre_engine_feedback = record_engine_feedback(
                job=job,
                summary=pre_summary,
                phase="pre_iteration",
                note_source="librarian_pre_inspection",
                model_payload=model_payload,
                extra_paths=[pre_path],
            )
            item["pre_engine_feedback_count"] = len(pre_engine_feedback)
            push_event(
                "pre_inspection.result",
                f"Pre-inspection result for {job.id}: {'ready' if pre_ready else 'iterate'}",
                data={
                    "gate_ok": gate_ok,
                    "reason_codes": gate_reasons,
                    "model_verdict": verdict,
                    "inspection_path": pre_path,
                },
            )
            _append_run_ledger_entry(
                ledger_path=ledger_out,
                run_id=run_id,
                phase="pre_iteration",
                action="inspection",
                job_id=str(job.id),
                attempt_id=str(pre_summary.get("attempt_id") or ""),
                attempt_number=pre_summary.get("attempt_number"),
                summary=pre_summary,
                extra={
                    "gate_ok": bool(gate_ok),
                    "reason_codes": gate_reasons,
                    "model_verdict": verdict,
                    "inspection_path": pre_path,
                    "ready": bool(pre_ready),
                },
            )
            AuditEvent.objects.create(
                event_name="librarian.inspection",
                job=job,
                attempt=_latest_attempt(job),
                status="succeeded",
                severity="info",
                payload={
                    "run_id": run_id,
                    "phase": "pre_iteration",
                    "ready": pre_ready,
                    "inspection_path": pre_path,
                    "reason_codes": gate_reasons,
                    "model_verdict": verdict,
                },
            )

            if pre_ready:
                mark_job_ready(job=job, reason="Librarian pre-inspection passed.", actor="librarian_codex")
                job.refresh_from_db()
                promotion_stats = _promote_components_from_attempt(
                    run_id=run_id,
                    job=job,
                    attempt=_latest_attempt(job),
                    summary=pre_summary,
                    memory_store=memory_store,
                )
                bumped_before, bumped_after = _bump_job_priority(
                    job=job,
                    delta=priority_bump_delta,
                    run_id=run_id,
                    phase="pre_iteration",
                    action="marked_ready_pre",
                )
                item["action"] = "marked_ready_pre"
                item["final_status"] = job.status
                item["priority_before"] = bumped_before
                item["priority_after"] = bumped_after
                item["decision_reason_codes"] = list(gate_reasons)
                item["component_promotion"] = promotion_stats
                items.append(item)
                action_counts[item["action"]] += 1
                status_counts[job.status] += 1
                promoted_count = int(promotion_stats.get("promoted_count") or 0)
                if promoted_count > 0:
                    promoted_components_total += promoted_count
                    push_event(
                        "component.promotion",
                        f"Promoted {promoted_count} component(s) from {job.id}",
                        data={
                            "promoted_count": promoted_count,
                            "promotions_run_path": promotion_stats.get("promotions_run_path"),
                        },
                    )
                push_event(
                    "decision.ready.pre",
                    f"Job {job.id} marked ready from pre-inspection",
                    data={
                        "status": job.status,
                        "priority_before": bumped_before,
                        "priority_after": bumped_after,
                    },
                )
                _append_run_ledger_entry(
                    ledger_path=ledger_out,
                    run_id=run_id,
                    phase="pre_iteration",
                    action="marked_ready_pre",
                    job_id=str(job.id),
                    attempt_id=str(pre_summary.get("attempt_id") or ""),
                    attempt_number=pre_summary.get("attempt_number"),
                    summary=pre_summary,
                    extra={
                        "priority_before": bumped_before,
                        "priority_after": bumped_after,
                        "component_promotion": promotion_stats,
                        "reason_codes": gate_reasons,
                    },
                )
                memory_store.record_event(
                    run_id=run_id,
                    job_id=str(job.id),
                    phase="pre_iteration",
                    action=item["action"],
                    summary=pre_summary,
                    gate_failures=gate_reasons,
                    model_verdict=verdict,
                    note="Ready without iteration",
                )
                write_status(
                    state="running",
                    current_index=index,
                    current_job_id=str(job.id),
                    current_attempt_id=str(pre_summary.get("attempt_id") or ""),
                    current_attempt_number=pre_summary.get("attempt_number"),
                    phase="decision.ready.pre",
                    last_action=item["action"],
                )
                self.stdout.write(f"[{index}/{progress_total()}] {job.id} -> marked_ready_pre")
                continue

            push_event(
                "iteration.start",
                f"Starting parity iteration for {job.id}",
                data={
                    "attempts_per_touch": attempts_per_touch,
                    "stay_on_job_until_ready": stay_on_job_until_ready,
                    "max_attempts_until_ready": max_attempts_until_ready,
                    "effective_attempt_budget": effective_attempt_budget,
                },
            )
            write_status(
                state="running",
                current_index=index,
                current_job_id=str(job.id),
                current_attempt_id=str(pre_summary.get("attempt_id") or ""),
                current_attempt_number=pre_summary.get("attempt_number"),
                phase="iteration.start",
            )
            _append_run_ledger_entry(
                ledger_path=ledger_out,
                run_id=run_id,
                phase="iteration",
                action="start",
                job_id=str(job.id),
                attempt_id=str(pre_summary.get("attempt_id") or ""),
                attempt_number=pre_summary.get("attempt_number"),
                summary=pre_summary,
                extra={
                    "attempts_per_touch": attempts_per_touch,
                    "stay_on_job_until_ready": stay_on_job_until_ready,
                    "max_attempts_until_ready": max_attempts_until_ready,
                    "effective_attempt_budget": effective_attempt_budget,
                    "require_pmr_score_min": pmr_min,
                    "require_pdf_ua_seed_ok": bool(options["require_pdf_ua_seed_ok"]),
                    "early_stop_patience": int(options.get("early_stop_patience") or 0),
                    "early_stop_min_improvement": float(
                        options.get("early_stop_min_improvement") or 0.0
                    ),
                },
            )
            if str(job.next_stage or "") not in {
                StageName.INGEST,
                StageName.ANALYSIS,
                StageName.VERIFY,
            }:
                set_job_checkpoint(
                    job=job,
                    next_stage=StageName.INGEST,
                    blocked_reason="",
                    status=JobStatus.RUNNING,
                )
                push_event(
                    "iteration.reset_checkpoint",
                    f"Resetting checkpoint to ingest for {job.id}",
                    data={"previous_next_stage": pre_summary.get("job_next_stage")},
                )
            try:
                summary = execute_phase0_with_attempt_budget(
                    job=job,
                    source_path=resolve_local_source_path(job.source_uri),
                    runner_binary=options["runner_binary"],
                    artifact_store=artifact_store,
                    skip_fullbleed=False,
                    enforce_compliance=False,
                    compliance_warn_needs_review=False,
                    enable_orchestrator=effective_enable_orchestrator,
                    force_model_authoring=effective_force_model_authoring,
                    orchestrator_provider=str(options["orchestrator_provider"]).strip().lower(),
                    orchestrator_model=str(options["orchestrator_model"]).strip(),
                    max_retries=options["task_max_retries"],
                    backoff_seconds=options["task_backoff_seconds"],
                    backoff_multiplier=options["task_backoff_multiplier"],
                    max_attempts=effective_attempt_budget,
                    require_cav=bool(options["require_cav"]),
                    require_quality_passed=bool(options["require_quality_passed"]),
                    require_visual_similarity_min=visual_min,
                    require_text_similarity_min=text_min,
                    require_pmr_score_min=pmr_min,
                    require_pdf_ua_seed_ok=bool(options["require_pdf_ua_seed_ok"]),
                    verify_emit_jit=bool(options["verify_emit_jit"]),
                    early_stop_patience=int(options.get("early_stop_patience") or 0),
                    early_stop_min_improvement=float(
                        options.get("early_stop_min_improvement") or 0.0
                    ),
                )
                refreshed_summary = _summary_from_existing(job)
                summary["visual_review"] = refreshed_summary.get("visual_review", {})
                summary["visual_review_available"] = bool(
                    refreshed_summary.get("visual_review_available")
                )
                summary["visual_layout_collapse_detected"] = bool(
                    refreshed_summary.get("visual_layout_collapse_detected")
                )
                if summary.get("template_overlay_enabled") is None:
                    summary["template_overlay_enabled"] = refreshed_summary.get(
                        "template_overlay_enabled"
                    )
            except Exception as exc:
                job.refresh_from_db()
                bumped_before, bumped_after = _bump_job_priority(
                    job=job,
                    delta=priority_bump_delta,
                    run_id=run_id,
                    phase="iteration",
                    action="iteration_error",
                )
                item["action"] = "iteration_error"
                item["iteration_error"] = str(exc)
                item["final_status"] = job.status
                item["priority_before"] = bumped_before
                item["priority_after"] = bumped_after
                iteration_error_feedback = record_engine_feedback(
                    job=job,
                    summary=pre_summary,
                    phase="iteration",
                    note_source="iteration_error_heuristic",
                    extra_candidates=_heuristic_engine_feedback_candidates_from_error(str(exc)),
                )
                item["iteration_engine_feedback_count"] = len(iteration_error_feedback)
                items.append(item)
                action_counts[item["action"]] += 1
                status_counts[job.status] += 1
                memory_store.record_event(
                    run_id=run_id,
                    job_id=str(job.id),
                    phase="iteration",
                    action=item["action"],
                    summary=pre_summary,
                    gate_failures=["iteration_error"],
                    model_verdict="iterate",
                    note=str(exc),
                )
                push_event(
                    "iteration.error",
                    f"Iteration failed for {job.id}",
                    level="error",
                    data={
                        "error": str(exc),
                        "status": job.status,
                        "priority_before": bumped_before,
                        "priority_after": bumped_after,
                    },
                )
                _append_run_ledger_entry(
                    ledger_path=ledger_out,
                    run_id=run_id,
                    phase="iteration",
                    action="error",
                    job_id=str(job.id),
                    attempt_id=str(pre_summary.get("attempt_id") or ""),
                    attempt_number=pre_summary.get("attempt_number"),
                    summary=pre_summary,
                    extra={
                        "error": str(exc),
                        "priority_before": bumped_before,
                        "priority_after": bumped_after,
                    },
                )
                write_status(
                    state="running",
                    current_index=index,
                    current_job_id=str(job.id),
                    phase="iteration.error",
                    last_action=item["action"],
                )
                self.stderr.write(self.style.ERROR(f"[{index}/{progress_total()}] {job.id} -> iteration_error: {exc}"))
                continue

            push_event(
                "iteration.done",
                f"Iteration completed for {job.id}",
                data={
                    "attempt_id": summary.get("attempt_id"),
                    "attempt_number": summary.get("attempt_number"),
                    "job_status": summary.get("job_status"),
                    "visual_layout_collapse_detected": bool(
                        summary.get("visual_layout_collapse_detected")
                    ),
                },
            )
            _append_run_ledger_entry(
                ledger_path=ledger_out,
                run_id=run_id,
                phase="iteration",
                action="done",
                job_id=str(job.id),
                attempt_id=str(summary.get("attempt_id") or ""),
                attempt_number=summary.get("attempt_number"),
                summary=summary,
            )
            post_gate_ok, post_gate_reasons = _gate_ready(
                summary,
                require_cav=bool(options["require_cav"]),
                require_quality_passed=bool(options["require_quality_passed"]),
                require_template_overlay=bool(options["require_template_overlay"]),
                require_visual_similarity_min=visual_min,
                require_text_similarity_min=text_min,
                require_pmr_score_min=pmr_min,
                require_pdf_ua_seed_ok=bool(options["require_pdf_ua_seed_ok"]),
                require_non_fallback_authoring=bool(
                    options["require_non_fallback_authoring"]
                ),
                require_scaffold_job_report=bool(
                    options["require_scaffold_job_report"]
                ),
            )
            item["post_gate_reasons"] = post_gate_reasons
            item["post_gate_reason_codes"] = list(post_gate_reasons)
            post_verdict = "iterate"
            post_model_payload: dict[str, Any] = {"schema": "org.the_librarian.librarian_inspection.v1", "verdict": "iterate", "fallback": True}
            post_model_error = ""
            if runner is not None:
                post_memory_payload = memory_store.build_prompt_memory(
                    summary=summary,
                    phase="post_iteration",
                    top_k=int(options["memory_top_k"]),
                )
                post_visual_paths = _visual_attachment_paths_from_summary(summary)
                push_event(
                    "post_inspection.model.start",
                    f"Running librarian model for post-inspection on {job.id}",
                    data={"attached_images": len(post_visual_paths)},
                )
                write_status(
                    state="running",
                    current_index=index,
                    current_job_id=str(job.id),
                    current_attempt_id=str(summary.get("attempt_id") or ""),
                    current_attempt_number=summary.get("attempt_number"),
                    phase="post_inspection.model.start",
                )
                try:
                    result = runner.run(
                        prompt=prompt,
                        context={
                            "run_id": run_id,
                            "phase": "post_iteration",
                            "summary": summary,
                            "visual_review_required": True,
                            "visual_review": summary.get("visual_review"),
                            "librarian_memory": post_memory_payload,
                        },
                        image_paths=post_visual_paths,
                        stage=StageName.REVIEW,
                        job_id=str(job.id),
                        attempt_id=summary.get("attempt_id"),
                        timeout_seconds=240,
                        workdir=Path(settings.BASE_DIR).parent,
                    )
                    post_model_payload = dict(result.payload or {})
                    post_model_payload["fallback"] = False
                    push_event(
                        "post_inspection.model.done",
                        f"Post-inspection model completed for {job.id}",
                        data={"verdict": _normalize_verdict(post_model_payload.get("verdict"))},
                    )
                except CodexRunnerError as exc:
                    post_model_error = str(exc)
                    push_event(
                        "post_inspection.model.error",
                        f"Post-inspection model failed for {job.id}",
                        level="error",
                        data={"error": post_model_error},
                    )
            post_verdict = _normalize_verdict(post_model_payload.get("verdict"))
            post_ready = post_gate_ok and post_verdict == "ready"
            post_payload = {
                "schema": "org.the_librarian.librarian_inspection.v1",
                "run_id": run_id,
                "phase": "post_iteration",
                "created_ts": _utc_iso_now(),
                "job_id": str(job.id),
                "attempt_id": summary.get("attempt_id"),
                "deterministic_gate_ready": post_gate_ok,
                "deterministic_gate_failures": post_gate_reasons,
                "deterministic_gate_reason_codes": list(post_gate_reasons),
                "model_verdict": post_verdict,
                "model_payload": post_model_payload,
                "model_error": post_model_error or None,
                "summary": summary,
                "librarian_memory_path": str(memory_out),
                "librarian_memory_summary": memory_store.status_summary(),
                "ready": post_ready,
            }
            post_path = _persist_inspection(run_id=run_id, phase="post", job=job, attempt=_latest_attempt(job), payload=post_payload)
            item["post_inspection_path"] = post_path
            post_engine_feedback = record_engine_feedback(
                job=job,
                summary=summary,
                phase="post_iteration",
                note_source="librarian_post_inspection",
                model_payload=post_model_payload,
                extra_paths=[post_path],
            )
            item["post_engine_feedback_count"] = len(post_engine_feedback)
            push_event(
                "post_inspection.result",
                f"Post-inspection result for {job.id}: {'ready' if post_ready else 'iterate'}",
                data={
                    "gate_ok": post_gate_ok,
                    "reason_codes": post_gate_reasons,
                    "model_verdict": post_verdict,
                    "inspection_path": post_path,
                },
            )
            _append_run_ledger_entry(
                ledger_path=ledger_out,
                run_id=run_id,
                phase="post_iteration",
                action="inspection",
                job_id=str(job.id),
                attempt_id=str(summary.get("attempt_id") or ""),
                attempt_number=summary.get("attempt_number"),
                summary=summary,
                extra={
                    "gate_ok": bool(post_gate_ok),
                    "reason_codes": post_gate_reasons,
                    "model_verdict": post_verdict,
                    "inspection_path": post_path,
                    "ready": bool(post_ready),
                },
            )
            AuditEvent.objects.create(
                event_name="librarian.inspection",
                job=job,
                attempt=_latest_attempt(job),
                status="succeeded",
                severity="info",
                payload={
                    "run_id": run_id,
                    "phase": "post_iteration",
                    "ready": post_ready,
                    "inspection_path": post_path,
                    "reason_codes": post_gate_reasons,
                    "model_verdict": post_verdict,
                },
            )
            if post_ready:
                mark_job_ready(job=job, reason="Librarian post-inspection passed.", actor="librarian_codex")
                job.refresh_from_db()
                item["action"] = "marked_ready_post"
                promotion_stats = _promote_components_from_attempt(
                    run_id=run_id,
                    job=job,
                    attempt=_latest_attempt(job),
                    summary=summary,
                    memory_store=memory_store,
                )
                push_event(
                    "decision.ready.post",
                    f"Job {job.id} marked ready after iteration",
                    data={"status": job.status},
                )
            else:
                job.refresh_from_db()
                item["action"] = "iterated_not_ready"
                promotion_stats = _deferred_component_promotion("post_iteration_not_ready")
                push_event(
                    "decision.iterate.post",
                    f"Job {job.id} remains not ready after iteration",
                    data={"status": job.status},
                )
            promoted_count = int(promotion_stats.get("promoted_count") or 0)
            if promoted_count > 0:
                promoted_components_total += promoted_count
                push_event(
                    "component.promotion",
                    f"Promoted {promoted_count} component(s) from {job.id}",
                    data={
                        "promoted_count": promoted_count,
                        "promotions_run_path": promotion_stats.get("promotions_run_path"),
                    },
                )
            bumped_before, bumped_after = _bump_job_priority(
                job=job,
                delta=priority_bump_delta,
                run_id=run_id,
                phase="post_iteration",
                action=item["action"],
            )
            item["final_status"] = job.status
            item["attempt_id"] = summary.get("attempt_id")
            item["attempt_number"] = summary.get("attempt_number")
            item["quality_gate_status"] = summary.get("quality_gate_status")
            item["score_parity"] = summary.get("score_parity")
            item["visual_similarity"] = summary.get("visual_similarity")
            item["text_similarity"] = summary.get("text_similarity")
            item["template_overlay_enabled"] = summary.get("template_overlay_enabled")
            item["decision_reason_codes"] = list(post_gate_reasons)
            item["visual_layout_collapse_detected"] = bool(
                summary.get("visual_layout_collapse_detected")
            )
            visual_review = summary.get("visual_review")
            if isinstance(visual_review, dict):
                item["visual_paired_page_count"] = int(
                    visual_review.get("paired_page_count") or 0
                )
            item["component_promotion"] = promotion_stats
            item["priority_before"] = bumped_before
            item["priority_after"] = bumped_after
            items.append(item)
            action_counts[item["action"]] += 1
            status_counts[job.status] += 1
            memory_store.record_event(
                run_id=run_id,
                job_id=str(job.id),
                phase="post_iteration",
                action=item["action"],
                summary=summary,
                gate_failures=post_gate_reasons,
                model_verdict=post_verdict,
                note="post-iteration decision",
            )
            write_status(
                state="running",
                current_index=index,
                current_job_id=str(job.id),
                current_attempt_id=str(summary.get("attempt_id") or ""),
                current_attempt_number=summary.get("attempt_number"),
                phase=f"decision.{item['action']}",
                last_action=item["action"],
            )
            _append_run_ledger_entry(
                ledger_path=ledger_out,
                run_id=run_id,
                phase="post_iteration",
                action=item["action"],
                job_id=str(job.id),
                attempt_id=str(summary.get("attempt_id") or ""),
                attempt_number=summary.get("attempt_number"),
                summary=summary,
                extra={
                    "priority_before": bumped_before,
                    "priority_after": bumped_after,
                    "component_promotion": promotion_stats,
                    "reason_codes": post_gate_reasons,
                },
            )
            self.stdout.write(f"[{index}/{progress_total()}] {job.id} -> {item['action']} ({job.status})")

        report = {
            "schema": "org.the_librarian.librarian_run_report.v1",
            "run_id": run_id,
            "started_at_utc": run_started_utc,
            "finished_at_utc": _utc_iso_now(),
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "selection": {
                "queue": queue_filter or None,
                "limit": int(options["limit"] or 0),
                "dynamic_selection": True,
                "jobs_selected_initial": initial_total,
            },
            "runtime_options": {
                "requested_enable_orchestrator": requested_enable_orchestrator,
                "effective_enable_orchestrator": effective_enable_orchestrator,
                "effective_force_model_authoring": effective_force_model_authoring,
                "model_authoring_provider": str(options["orchestrator_provider"]).strip().lower(),
                "model_authoring_model": str(options["orchestrator_model"]).strip(),
                "orchestrator_provider": str(options["orchestrator_provider"]).strip().lower(),
                "orchestrator_model": str(options["orchestrator_model"]).strip(),
                "require_cav": bool(options["require_cav"]),
                "require_quality_passed": bool(options["require_quality_passed"]),
                "require_template_overlay": bool(options["require_template_overlay"]),
                "require_non_fallback_authoring": bool(
                    options["require_non_fallback_authoring"]
                ),
                "require_scaffold_job_report": bool(
                    options["require_scaffold_job_report"]
                ),
                "require_visual_similarity_min": visual_min,
                "require_text_similarity_min": text_min,
                "require_pmr_score_min": pmr_min,
                "require_pdf_ua_seed_ok": bool(options["require_pdf_ua_seed_ok"]),
                "attempts_per_touch": attempts_per_touch,
                "stay_on_job_until_ready": stay_on_job_until_ready,
                "max_attempts_until_ready": max_attempts_until_ready,
                "effective_attempt_budget": effective_attempt_budget,
                "early_stop_patience": int(options.get("early_stop_patience") or 0),
                "early_stop_min_improvement": float(
                    options.get("early_stop_min_improvement") or 0.0
                ),
                "priority_bump_per_touch": priority_bump_delta,
                "selection_order": ["priority_asc", "created_at_desc"],
                "librarian_model_enabled": runner is not None,
                "librarian_model": str(options["librarian_model"]).strip() if runner is not None else None,
                "librarian_effort": str(options["librarian_effort"]).strip() if runner is not None else None,
                "librarian_memory_path": str(memory_out),
                "librarian_memory_top_k": int(options["memory_top_k"]),
                "librarian_memory_embeddings_enabled": not bool(options.get("memory_disable_embeddings")),
                "librarian_memory_embedding_provider": memory_embedding_provider,
                "librarian_memory_embedding_model": str(options.get("memory_embedding_model") or "").strip() or None,
                "librarian_memory_bootstrap_fullbleed_ui_kits": bool(
                    options.get("memory_bootstrap_fullbleed_ui_kits")
                ),
                "librarian_memory_bootstrap_root": bootstrap_stats.get("bootstrap_root"),
                "librarian_memory_bootstrap_max_files": int(options.get("memory_bootstrap_max_files") or 0),
                "ledger_path": str(ledger_out),
                "engine_feedback_path": engine_feedback_store.status_summary().get("state_path"),
                "engine_feedback_ledger_path": engine_feedback_store.status_summary().get("ledger_path"),
                "engine_feedback_markdown_path": engine_feedback_store.status_summary().get("markdown_path"),
                "scaffold_library_root": str(_scaffold_library_root()),
            },
            "totals": {
                "processed": len(items),
                "ready_marked": int(action_counts.get("marked_ready_pre", 0) + action_counts.get("marked_ready_post", 0)),
                "iterated_not_ready": int(action_counts.get("iterated_not_ready", 0)),
                "iteration_error": int(action_counts.get("iteration_error", 0)),
                "components_promoted": int(promoted_components_total),
                "engine_feedback_recorded": int(engine_feedback_recorded_total),
            },
            "action_counts": dict(sorted(action_counts.items())),
            "final_status_counts": dict(sorted(status_counts.items())),
            "events_tail": events[-max_status_events:],
            "memory_summary": memory_store.status_summary(),
            "engine_feedback_summary": engine_feedback_store.status_summary(),
            "engine_feedback_recent": engine_feedback_store.recent_requests(limit=20),
            "memory_bootstrap": bootstrap_stats,
            "memory_handoff": memory_store.data.get("handoff") or {},
            "documents": items,
        }
        report_out.write_text(json.dumps(report, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
        push_event(
            "run.completed",
            "Librarian run completed",
            data={
                "processed": len(items),
                "ready_marked": int(action_counts.get("marked_ready_pre", 0) + action_counts.get("marked_ready_post", 0)),
                "iterated_not_ready": int(action_counts.get("iterated_not_ready", 0)),
                "iteration_error": int(action_counts.get("iteration_error", 0)),
                "components_promoted": int(promoted_components_total),
                "engine_feedback_recorded": int(engine_feedback_recorded_total),
            },
        )
        _append_run_ledger_entry(
            ledger_path=ledger_out,
            run_id=run_id,
            phase="run.completed",
            action="completed",
            job_id="-",
            extra={
                "processed": len(items),
                "ready_marked": int(action_counts.get("marked_ready_pre", 0) + action_counts.get("marked_ready_post", 0)),
                "iterated_not_ready": int(action_counts.get("iterated_not_ready", 0)),
                "iteration_error": int(action_counts.get("iteration_error", 0)),
                "components_promoted": int(promoted_components_total),
            },
        )
        write_status(
            state="completed",
            current_index=len(processed_job_ids),
            phase="run.completed",
            last_action="completed",
        )
        self.stdout.write(self.style.SUCCESS("Librarian pass complete"))
        self.stdout.write(f"report_json={report_out}")
        self.stdout.write(
            "processed="
            f"{report['totals']['processed']} ready_marked={report['totals']['ready_marked']} "
            f"iterated_not_ready={report['totals']['iterated_not_ready']} "
            f"components_promoted={report['totals']['components_promoted']}"
        )
