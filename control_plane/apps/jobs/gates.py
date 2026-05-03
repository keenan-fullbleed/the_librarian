from __future__ import annotations

from typing import Any


TEXT_SIMILARITY_MIN = 0.97
VISUAL_SIMILARITY_MIN = 0.95
VISUAL_SIMILARITY_MIN_TEMPLATE_OVERLAY = 0.945
INK_COVERAGE_RATIO_MIN_TEMPLATE_OVERLAY = 0.30
A11Y_ISSUE_BUDGET = 0

_FAIL_PENALTY = {
    "blocker": 35.0,
    "major": 20.0,
    "minor": 10.0,
    "info": 0.0,
}
_WARN_PENALTY = {
    "blocker": 20.0,
    "major": 10.0,
    "minor": 4.0,
    "info": 0.0,
}


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _clamp_score(value: float) -> float:
    return max(0.0, min(100.0, round(value, 2)))


def _get_nested(payload: dict[str, Any], *path: str) -> Any:
    current: Any = payload
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _extract_similarity(verify_payload: dict[str, Any], axis: str) -> float | None:
    if axis == "text":
        candidates = [
            _get_nested(verify_payload, "metrics", "text_similarity"),
            _get_nested(verify_payload, "parity", "text_similarity"),
            verify_payload.get("text_similarity"),
        ]
    else:
        candidates = [
            _get_nested(verify_payload, "metrics", "visual_similarity"),
            _get_nested(verify_payload, "metrics", "ssim"),
            _get_nested(verify_payload, "parity", "visual_similarity"),
            _get_nested(verify_payload, "parity", "ssim"),
            verify_payload.get("visual_similarity"),
            verify_payload.get("ssim"),
        ]
    for raw in candidates:
        value = _to_float(raw)
        if value is not None:
            return value
    return None


def _extract_a11y_issue_count(verify_payload: dict[str, Any]) -> int | None:
    a11y_obj = verify_payload.get("a11y")
    if isinstance(a11y_obj, dict):
        explicit = _to_int(a11y_obj.get("issue_count"))
        if explicit is not None:
            return max(explicit, 0)
        issues = _as_list(a11y_obj.get("issues"))
        if issues:
            return len(issues)

    for key in ("a11y_issue_count", "accessibility_issue_count"):
        explicit = _to_int(verify_payload.get(key))
        if explicit is not None:
            return max(explicit, 0)

    for key in ("a11y_issues", "accessibility_issues"):
        issues = _as_list(verify_payload.get(key))
        if issues:
            return len(issues)
    return None


def _extract_page_count(payload: dict[str, Any], keys: list[tuple[str, ...]]) -> int | None:
    for path in keys:
        if len(path) == 1:
            raw = payload.get(path[0])
        else:
            raw = _get_nested(payload, *path)
        value = _to_int(raw)
        if value is not None and value > 0:
            return value
    return None


def _extract_source_page_count(
    analysis_payload: dict[str, Any] | None, verify_payload: dict[str, Any]
) -> int | None:
    source_from_verify = _extract_page_count(
        verify_payload,
        [
            ("source_page_count",),
            ("source", "page_count"),
            ("analysis", "inspect", "page_count"),
        ],
    )
    if source_from_verify is not None:
        return source_from_verify

    if not isinstance(analysis_payload, dict):
        return None
    inspect_obj = analysis_payload.get("inspect")
    if isinstance(inspect_obj, dict):
        source_from_analysis = _to_int(inspect_obj.get("page_count"))
        if source_from_analysis is not None and source_from_analysis > 0:
            return source_from_analysis
    return None


def _extract_output_page_count(verify_payload: dict[str, Any]) -> int | None:
    return _extract_page_count(
        verify_payload,
        [
            ("output_page_count",),
            ("inspect", "page_count"),
            ("verify_output", "page_count"),
        ],
    )


def _extract_cav_generated(analysis_payload: dict[str, Any] | None) -> bool | None:
    if not isinstance(analysis_payload, dict):
        return None
    authoring = analysis_payload.get("authoring")
    if isinstance(authoring, dict) and "cav_generated" in authoring:
        return bool(authoring.get("cav_generated"))
    return None


def _extract_warning_count(verify_payload: dict[str, Any]) -> int:
    warnings = 0
    for key in ("warnings", "risk_flags"):
        warnings += len(_as_list(verify_payload.get(key)))
    metrics_warnings = _to_int(_get_nested(verify_payload, "metrics", "warning_count"))
    if metrics_warnings is not None and metrics_warnings > warnings:
        warnings = metrics_warnings
    return max(warnings, 0)


def _extract_ink_coverage_metrics(
    verify_payload: dict[str, Any],
) -> tuple[float | None, float | None, float | None]:
    source_ink = _to_float(_get_nested(verify_payload, "metrics", "source_ink_coverage"))
    output_ink = _to_float(_get_nested(verify_payload, "metrics", "output_ink_coverage"))
    ink_ratio = _to_float(_get_nested(verify_payload, "metrics", "ink_coverage_ratio"))
    return source_ink, output_ink, ink_ratio


def _extract_authoring_integrity_info(
    verify_payload: dict[str, Any],
) -> tuple[bool, list[str], str | None]:
    integrity_obj = (
        verify_payload.get("authoring_integrity")
        if isinstance(verify_payload.get("authoring_integrity"), dict)
        else {}
    )
    suspected = bool(integrity_obj.get("metric_gaming_suspected"))
    reason_codes = [
        str(code).strip()
        for code in _as_list(integrity_obj.get("reason_codes"))
        if str(code).strip()
    ]
    artifact_path = str(integrity_obj.get("artifact_path") or "").strip() or None
    return suspected, reason_codes[:8], artifact_path


def _gate(
    *,
    gate_name: str,
    status: str,
    severity: str,
    issue_count: int = 0,
    message: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = {
        "gate_name": gate_name,
        "status": status,
        "severity": severity,
        "issue_count": max(int(issue_count), 0),
    }
    if message:
        payload["message"] = str(message)
    if isinstance(details, dict) and details:
        payload["details"] = details
    return payload


def _score_penalty(gate_results: list[dict[str, Any]]) -> float:
    penalty = 0.0
    for gate in gate_results:
        status = str(gate.get("status") or "")
        if status not in {"warn", "fail"}:
            continue
        severity = str(gate.get("severity") or "major")
        count = _to_int(gate.get("issue_count")) or 1
        count = max(1, min(count, 3))
        if status == "fail":
            penalty += _FAIL_PENALTY.get(severity, _FAIL_PENALTY["major"]) * count
        else:
            penalty += _WARN_PENALTY.get(severity, _WARN_PENALTY["major"]) * count
    return penalty


def evaluate_quality_gates(
    *,
    analysis_payload: dict[str, Any] | None,
    verify_payload: dict[str, Any],
) -> dict[str, Any]:
    """
    Produces machine-readable quality gates and normalized scores (0-100).
    """
    gate_results: list[dict[str, Any]] = []
    template_overlay_enabled = bool(
        _get_nested(verify_payload, "observability", "verify_template_overlay_enabled")
        or verify_payload.get("template_overlay_enabled")
    )
    visual_similarity_min = (
        VISUAL_SIMILARITY_MIN_TEMPLATE_OVERLAY
        if template_overlay_enabled
        else VISUAL_SIMILARITY_MIN
    )

    verify_ok = bool(verify_payload.get("ok"))
    gate_results.append(
        _gate(
            gate_name="verify_payload_ok",
            status="pass" if verify_ok else "fail",
            severity="info" if verify_ok else "blocker",
            issue_count=0 if verify_ok else 1,
        )
    )

    compliance_ok: bool | None = None
    compliance_issue_count = 0
    if isinstance(analysis_payload, dict) and isinstance(
        analysis_payload.get("compliance"), dict
    ):
        compliance_obj = analysis_payload["compliance"]
        compliance_ok = bool(compliance_obj.get("ok"))
        compliance_issue_count = len(_as_list(compliance_obj.get("flags")))
        gate_results.append(
            _gate(
                gate_name="analysis_compliance_ok",
                status="pass" if compliance_ok else "warn",
                severity="info" if compliance_ok else "major",
                issue_count=compliance_issue_count,
            )
        )
    else:
        gate_results.append(
            _gate(
                gate_name="analysis_compliance_ok",
                status="skip",
                severity="info",
                issue_count=0,
            )
        )

    cav_generated = _extract_cav_generated(analysis_payload)
    if cav_generated is None:
        gate_results.append(
            _gate(
                gate_name="authoring_cav_generated",
                status="skip",
                severity="info",
                issue_count=0,
            )
        )
    else:
        gate_results.append(
            _gate(
                gate_name="authoring_cav_generated",
                status="pass" if cav_generated else "warn",
                severity="info" if cav_generated else "major",
                issue_count=0 if cav_generated else 1,
            )
        )

    (
        authoring_metric_gaming_suspected,
        authoring_metric_gaming_reason_codes,
        authoring_integrity_artifact_path,
    ) = _extract_authoring_integrity_info(verify_payload)
    if authoring_metric_gaming_suspected:
        gate_results.append(
            _gate(
                gate_name="authoring_metric_gaming",
                status="fail",
                severity="blocker",
                issue_count=max(len(authoring_metric_gaming_reason_codes), 1),
                message=(
                    "Authored output referenced runtime preview/page images or hid transcript "
                    "content in a way that can game parity metrics."
                ),
                details={
                    "reason_codes": authoring_metric_gaming_reason_codes,
                    "artifact_path": authoring_integrity_artifact_path,
                },
            )
        )
    else:
        gate_results.append(
            _gate(
                gate_name="authoring_metric_gaming",
                status="pass",
                severity="info",
                issue_count=0,
            )
        )

    source_page_count = _extract_source_page_count(analysis_payload, verify_payload)
    output_page_count = _extract_output_page_count(verify_payload)
    if source_page_count is None or output_page_count is None:
        gate_results.append(
            _gate(
                gate_name="page_count_parity",
                status="warn",
                severity="major",
                issue_count=1,
            )
        )
    else:
        page_delta = abs(source_page_count - output_page_count)
        gate_results.append(
            _gate(
                gate_name="page_count_parity",
                status="pass" if page_delta == 0 else "warn",
                severity="info" if page_delta == 0 else "major",
                issue_count=page_delta,
            )
        )

    warning_count = _extract_warning_count(verify_payload)
    gate_results.append(
        _gate(
            gate_name="verify_warnings_clear",
            status="pass" if warning_count == 0 else "warn",
            severity="info" if warning_count == 0 else "major",
            issue_count=warning_count,
        )
    )

    text_similarity = _extract_similarity(verify_payload, "text")
    if text_similarity is None:
        gate_results.append(
            _gate(
                gate_name="parity_text_similarity",
                status="skip",
                severity="info",
            )
        )
    else:
        text_ok = text_similarity >= TEXT_SIMILARITY_MIN
        gate_results.append(
            _gate(
                gate_name="parity_text_similarity",
                status="pass" if text_ok else "warn",
                severity="info" if text_ok else "major",
                issue_count=0 if text_ok else 1,
            )
        )

    visual_similarity = _extract_similarity(verify_payload, "visual")
    if visual_similarity is None:
        gate_results.append(
            _gate(
                gate_name="parity_visual_similarity",
                status="skip",
                severity="info",
            )
        )
    else:
        visual_ok = visual_similarity >= visual_similarity_min
        gate_results.append(
            _gate(
                gate_name="parity_visual_similarity",
                status="pass" if visual_ok else "warn",
                severity="info" if visual_ok else "major",
                issue_count=0 if visual_ok else 1,
            )
        )

    source_ink_coverage, output_ink_coverage, ink_coverage_ratio = _extract_ink_coverage_metrics(
        verify_payload
    )
    if template_overlay_enabled:
        if ink_coverage_ratio is None:
            gate_results.append(
                _gate(
                    gate_name="template_overlay_ink_coverage_ratio",
                    status="warn",
                    severity="major",
                    issue_count=1,
                )
            )
        else:
            # For sparse source pages, avoid over-penalizing sparse output.
            sparse_source = bool(
                source_ink_coverage is not None and source_ink_coverage <= 0.003
            )
            ratio_ok = bool(
                sparse_source or ink_coverage_ratio >= INK_COVERAGE_RATIO_MIN_TEMPLATE_OVERLAY
            )
            gate_results.append(
                _gate(
                    gate_name="template_overlay_ink_coverage_ratio",
                    status="pass" if ratio_ok else "fail",
                    severity="info" if ratio_ok else "blocker",
                    issue_count=0 if ratio_ok else 1,
                )
            )
    else:
        gate_results.append(
            _gate(
                gate_name="template_overlay_ink_coverage_ratio",
                status="skip",
                severity="info",
                issue_count=0,
            )
        )

    a11y_issue_count = _extract_a11y_issue_count(verify_payload)
    if a11y_issue_count is None:
        gate_results.append(
            _gate(
                gate_name="a11y_issue_budget",
                status="skip",
                severity="info",
            )
        )
    else:
        a11y_ok = a11y_issue_count <= A11Y_ISSUE_BUDGET
        gate_results.append(
            _gate(
                gate_name="a11y_issue_budget",
                status="pass" if a11y_ok else "warn",
                severity="info" if a11y_ok else "major",
                issue_count=max(a11y_issue_count - A11Y_ISSUE_BUDGET, 0),
            )
        )

    fail_count = sum(1 for g in gate_results if g["status"] == "fail")
    warn_count = sum(1 for g in gate_results if g["status"] == "warn")
    pass_count = sum(1 for g in gate_results if g["status"] == "pass")
    skip_count = sum(1 for g in gate_results if g["status"] == "skip")
    total_issue_count = sum(int(g.get("issue_count") or 0) for g in gate_results)

    if fail_count > 0:
        overall_status = "failed"
    elif warn_count > 0:
        overall_status = "needs_review"
    else:
        overall_status = "passed"

    parity_signals = [x for x in (text_similarity, visual_similarity) if x is not None]
    if parity_signals:
        parity_score = sum(parity_signals) / len(parity_signals) * 100.0
    elif source_page_count is not None and output_page_count is not None:
        page_ratio = min(source_page_count, output_page_count) / max(
            source_page_count,
            output_page_count,
        )
        parity_score = page_ratio * 100.0
    else:
        parity_score = 0.0

    if a11y_issue_count is None:
        a11y_score = 100.0
    else:
        a11y_score = max(0.0, 100.0 - (a11y_issue_count * 12.0))

    base_total = (parity_score * 0.65) + (a11y_score * 0.35)
    total_score = base_total - _score_penalty(gate_results)

    return {
        "overall_status": overall_status,
        "gate_results": gate_results,
        "scores": {
            "total": _clamp_score(total_score),
            "parity": _clamp_score(parity_score),
            "a11y": _clamp_score(a11y_score),
        },
        "summary": {
            "pass_count": pass_count,
            "warn_count": warn_count,
            "fail_count": fail_count,
            "skip_count": skip_count,
            "total_issue_count": total_issue_count,
        },
        "thresholds": {
            "text_similarity_min": TEXT_SIMILARITY_MIN,
            "visual_similarity_min": visual_similarity_min,
            "a11y_issue_budget": A11Y_ISSUE_BUDGET,
        },
        "signals": {
            "analysis_compliance_ok": compliance_ok,
            "authoring_cav_generated": cav_generated,
            "source_page_count": source_page_count,
            "output_page_count": output_page_count,
            "verify_warning_count": warning_count,
            "text_similarity": text_similarity,
            "visual_similarity": visual_similarity,
            "source_ink_coverage": source_ink_coverage,
            "output_ink_coverage": output_ink_coverage,
            "ink_coverage_ratio": ink_coverage_ratio,
            "a11y_issue_count": a11y_issue_count,
            "authoring_metric_gaming_suspected": authoring_metric_gaming_suspected,
            "authoring_metric_gaming_reason_codes": authoring_metric_gaming_reason_codes,
            "authoring_integrity_artifact_path": authoring_integrity_artifact_path,
        },
    }
