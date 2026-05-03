from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from django.conf import settings


ENGINE_FEEDBACK_SCHEMA = "org.the_librarian.engine_feature_requests.v1"
ENGINE_FEEDBACK_OBSERVATION_SCHEMA = "org.the_librarian.engine_feature_request_observation.v1"

ENGINE_FEEDBACK_CATEGORIES = {
    "authoring_api_gap",
    "layout_capability_gap",
    "asset_image_gap",
    "bootstrap_css_gap",
    "font_typography_gap",
    "table_semantics_gap",
    "form_control_gap",
    "observability_gap",
    "performance_gap",
    "docs_or_discoverability_gap",
}

ENGINE_FEEDBACK_SEVERITIES = {"low", "medium", "high"}
_SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3}

_NON_ENGINE_PATTERNS = [
    r"\bsyntaxerror\b",
    r"\binvalid[_\-\s]?authored[_\-\s]?python\b",
    r"\bunterminated string\b",
    r"\bunmatched\b",
    r"\bline continuation\b",
    r"\bcodex\b",
    r"\borchestrator\b",
    r"\blibrarian\b",
    r"\bdashboard\b",
    r"\bqueue\b",
    r"\bprompt\b",
    r"\bstale workspace\b",
    r"\bcontrol plane\b",
    r"\bmodel-authored python\b",
    r"\binvalid python\b",
]

_ENGINE_SIGNAL_PATTERNS = [
    r"\bfullbleed\b",
    r"\bengine\b",
    r"\bbootstrap\b",
    r"\bcss\b",
    r"\bfont\b",
    r"\btypography\b",
    r"\bimage\b",
    r"\blogo\b",
    r"\bfigure\b",
    r"\bsvg\b",
    r"\basset\b",
    r"\btable\b",
    r"\bform\b",
    r"\bcheckbox\b",
    r"\bsignature\b",
    r"\bpmr\b",
    r"\bpdf/ua\b",
    r"\breading order\b",
    r"\btrace\b",
    r"\bverify\b",
    r"\bobservability\b",
    r"\brender(?:er|ing)?\b",
    r"\blayout\b",
    r"\bcompose\b",
    r"\bfinalize\b",
    r"\bscaffold\b",
    r"\bexample\b",
    r"\breference\b",
]


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _truncate_text(value: Any, max_chars: int = 1200) -> str:
    text = str(value or "").strip()
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def _normalize_line(value: Any, *, max_chars: int = 240) -> str:
    text = re.sub(r"\s+", " ", str(value or "").strip())
    return _truncate_text(text, max_chars=max_chars)


def _normalize_block(value: Any, *, max_chars: int = 1200) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    return _truncate_text(text, max_chars=max_chars)


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _atomic_write_ndjson(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    lines = [json.dumps(record, ensure_ascii=True) for record in records if isinstance(record, dict)]
    tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    tmp.replace(path)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _default_state_path() -> Path:
    return Path(settings.BASE_DIR) / "runtime" / "engine_feedback" / "engine_feature_requests.json"


def engine_feedback_root() -> Path:
    return _default_state_path().parent


def _sidecar_path(base_path: Path, suffix: str, extension: str) -> Path:
    stem = base_path.stem or base_path.name
    return base_path.with_name(f"{stem}.{suffix}{extension}")


def _normalize_category(raw: Any, combined_text: str) -> str:
    text = _normalize_line(raw, max_chars=80).lower().replace(" ", "_").replace("-", "_")
    if text in ENGINE_FEEDBACK_CATEGORIES:
        return text
    combined = combined_text.lower()
    if any(token in combined for token in ("image", "logo", "figure", "svg", "asset")):
        return "asset_image_gap"
    if any(token in combined for token in ("bootstrap", "css utility", "css class", "css support")):
        return "bootstrap_css_gap"
    if any(token in combined for token in ("font", "typography", "kerning", "leading", "line-height", "text metric")):
        return "font_typography_gap"
    if any(token in combined for token in ("table", "rowheader", "columnheader", "thead", "tbody")):
        return "table_semantics_gap"
    if any(token in combined for token in ("checkbox", "radio", "fieldset", "legend", "signature", "form control", "field grid")):
        return "form_control_gap"
    if any(token in combined for token in ("reading order", "trace", "observability", "page image", "verify image", "pmr", "pdf/ua", "a11y verify")):
        return "observability_gap"
    if any(token in combined for token in ("slow", "performance", "timeout", "throughput")):
        return "performance_gap"
    if any(token in combined for token in ("docs", "discover", "example", "reference", "scaffold", "usage")):
        return "docs_or_discoverability_gap"
    if any(token in combined for token in ("primitive", "component", "api", "authoring helper")):
        return "authoring_api_gap"
    return "layout_capability_gap"


def _normalize_severity(raw: Any, combined_text: str) -> str:
    text = _normalize_line(raw, max_chars=32).lower()
    if text in ENGINE_FEEDBACK_SEVERITIES:
        return text
    combined = combined_text.lower()
    if any(token in combined for token in ("blocked parity", "cannot reach", "cannot produce", "hard stop", "prevents parity")):
        return "high"
    if any(token in combined for token in ("awkward", "difficult", "friction", "workaround", "limitation", "unexpected")):
        return "medium"
    return "low"


def _contains_non_engine_signal(text: str) -> bool:
    lowered = text.lower()
    return any(re.search(pattern, lowered) for pattern in _NON_ENGINE_PATTERNS)


def _contains_engine_signal(text: str) -> bool:
    lowered = text.lower()
    return any(re.search(pattern, lowered) for pattern in _ENGINE_SIGNAL_PATTERNS)


def _normalize_paths(values: list[Any] | None, *, limit: int = 16) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for item in values or []:
        text = str(item or "").strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        paths.append(text)
        if len(paths) >= limit:
            break
    return paths


def _candidate_payload(candidate: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    title = _normalize_line(candidate.get("title") or candidate.get("name") or "")
    summary = _normalize_block(candidate.get("summary") or candidate.get("reason") or candidate.get("details") or "")
    expected_behavior = _normalize_block(candidate.get("expected_behavior") or candidate.get("expected") or "")
    actual_behavior = _normalize_block(candidate.get("actual_behavior") or candidate.get("actual") or "")
    blocked = _normalize_block(candidate.get("why_it_blocked_parity") or candidate.get("blocked_by") or "")
    suggested = _normalize_block(candidate.get("suggested_engine_feature") or candidate.get("feature_request") or "")
    workaround_attempted = _normalize_block(candidate.get("workaround_attempted") or "")
    workaround_outcome = _normalize_block(candidate.get("workaround_outcome") or "")

    combined_text = " ".join(
        part
        for part in [
            title,
            summary,
            expected_behavior,
            actual_behavior,
            blocked,
            suggested,
            workaround_attempted,
            workaround_outcome,
            _normalize_line(candidate.get("category") or ""),
        ]
        if part
    ).strip()
    if not combined_text:
        return None, ""
    if _contains_non_engine_signal(combined_text):
        return None, combined_text
    if not _contains_engine_signal(combined_text) and not str(candidate.get("category") or "").strip():
        return None, combined_text

    category = _normalize_category(candidate.get("category"), combined_text)
    severity = _normalize_severity(candidate.get("severity"), combined_text)
    normalized = {
        "category": category,
        "severity": severity,
        "title": title or _normalize_line(category.replace("_", " ").title()),
        "summary": summary or _normalize_block(combined_text, max_chars=700),
        "expected_behavior": expected_behavior,
        "actual_behavior": actual_behavior,
        "why_it_blocked_parity": blocked,
        "suggested_engine_feature": suggested,
        "workaround_attempted": workaround_attempted,
        "workaround_outcome": workaround_outcome,
        "confidence": float(candidate.get("confidence") or 0.0) if str(candidate.get("confidence") or "").strip() else None,
    }
    return normalized, combined_text


def _dedupe_key(payload: dict[str, Any]) -> str:
    parts = [
        str(payload.get("category") or "").strip().lower(),
        _slugify(str(payload.get("title") or "")),
        _slugify(str(payload.get("expected_behavior") or ""))[:60],
        _slugify(str(payload.get("actual_behavior") or ""))[:60],
        _slugify(str(payload.get("suggested_engine_feature") or ""))[:60],
    ]
    digest = hashlib.sha256("||".join(parts).encode("utf-8")).hexdigest()
    return digest[:20]


class EngineFeatureRequestStore:
    def __init__(self, *, state_path: Path | None = None) -> None:
        self.state_path = Path(state_path or _default_state_path())
        self.ledger_path = _sidecar_path(self.state_path, "ledger", ".ndjson")
        self.markdown_path = self.state_path.with_suffix(".md")
        self.data = self._load_state()
        self._observations = self._load_ledger()

    def _initial_payload(self) -> dict[str, Any]:
        return {
            "schema": ENGINE_FEEDBACK_SCHEMA,
            "created_at_utc": _utc_iso_now(),
            "updated_at_utc": _utc_iso_now(),
            "storage": {
                "state_path": str(self.state_path),
                "ledger_path": str(self.ledger_path),
                "markdown_path": str(self.markdown_path),
            },
            "aggregate": {
                "request_count": 0,
                "observation_count": 0,
                "open_count": 0,
                "reviewed_count": 0,
                "dismissed_count": 0,
                "categories": {},
                "severities": {},
            },
            "requests": [],
        }

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return self._initial_payload()
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return self._initial_payload()
        if not isinstance(payload, dict):
            return self._initial_payload()
        payload.setdefault("schema", ENGINE_FEEDBACK_SCHEMA)
        payload.setdefault("aggregate", {})
        payload.setdefault("requests", [])
        payload.setdefault("storage", {})
        return payload

    def _load_ledger(self) -> list[dict[str, Any]]:
        if not self.ledger_path.exists():
            return []
        records: list[dict[str, Any]] = []
        try:
            for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    records.append(parsed)
        except Exception:
            return []
        return records

    def reset(self) -> None:
        self.data = self._initial_payload()
        self._observations = []
        self.save()

    def _requests(self) -> list[dict[str, Any]]:
        requests = self.data.get("requests")
        if not isinstance(requests, list):
            requests = []
            self.data["requests"] = requests
        return requests

    def _recompute_aggregate(self) -> None:
        requests = [item for item in self._requests() if isinstance(item, dict)]
        aggregate = self.data.get("aggregate")
        if not isinstance(aggregate, dict):
            aggregate = {}
            self.data["aggregate"] = aggregate
        categories: dict[str, int] = {}
        severities: dict[str, int] = {}
        open_count = 0
        reviewed_count = 0
        dismissed_count = 0
        for item in requests:
            category = str(item.get("category") or "").strip()
            severity = str(item.get("severity") or "").strip()
            status = str(item.get("status") or "open").strip()
            if category:
                categories[category] = int(categories.get(category, 0)) + 1
            if severity:
                severities[severity] = int(severities.get(severity, 0)) + 1
            if status == "reviewed":
                reviewed_count += 1
            elif status == "dismissed":
                dismissed_count += 1
            else:
                open_count += 1
        aggregate.update(
            {
                "request_count": len(requests),
                "observation_count": len(self._observations),
                "open_count": open_count,
                "reviewed_count": reviewed_count,
                "dismissed_count": dismissed_count,
                "categories": dict(sorted(categories.items())),
                "severities": dict(sorted(severities.items())),
            }
        )

    def _render_markdown(self) -> str:
        requests = sorted(
            [item for item in self._requests() if isinstance(item, dict)],
            key=lambda item: (
                -int(item.get("times_seen") or 0),
                str(item.get("last_seen_utc") or ""),
                str(item.get("title") or ""),
            ),
        )
        lines = [
            "# Engine Feature Requests",
            "",
            f"- Updated: {self.data.get('updated_at_utc') or '-'}",
            f"- Requests: {self.data.get('aggregate', {}).get('request_count') or 0}",
            f"- Observations: {self.data.get('aggregate', {}).get('observation_count') or 0}",
            "",
        ]
        if not requests:
            lines.append("No engine feature requests recorded yet.")
            lines.append("")
            return "\n".join(lines)

        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in requests:
            category = str(item.get("category") or "uncategorized").strip() or "uncategorized"
            grouped.setdefault(category, []).append(item)

        for category in sorted(grouped.keys()):
            lines.append(f"## {category}")
            lines.append("")
            for item in grouped[category]:
                lines.append(f"### {item.get('title') or 'Untitled'}")
                lines.append("")
                lines.append(f"- Severity: {item.get('severity') or 'medium'}")
                lines.append(f"- Status: {item.get('status') or 'open'}")
                lines.append(f"- Seen: {item.get('times_seen') or 1}")
                lines.append(f"- First seen: {item.get('first_seen_utc') or '-'}")
                lines.append(f"- Last seen: {item.get('last_seen_utc') or '-'}")
                sample_jobs = item.get("sample_job_ids") or []
                if sample_jobs:
                    lines.append(f"- Sample jobs: {', '.join(str(v) for v in sample_jobs[:6])}")
                summary = str(item.get("summary") or "").strip()
                if summary:
                    lines.append("")
                    lines.append(summary)
                expected = str(item.get("expected_behavior") or "").strip()
                actual = str(item.get("actual_behavior") or "").strip()
                blocked = str(item.get("why_it_blocked_parity") or "").strip()
                suggested = str(item.get("suggested_engine_feature") or "").strip()
                if expected:
                    lines.extend(["", f"- Expected: {expected}"])
                if actual:
                    lines.extend(["- Actual: {0}".format(actual)])
                if blocked:
                    lines.extend(["- Parity impact: {0}".format(blocked)])
                if suggested:
                    lines.extend(["- Suggested engine feature: {0}".format(suggested)])
                evidence_paths = item.get("latest_evidence_paths") or []
                if evidence_paths:
                    lines.append("- Evidence:")
                    for path in evidence_paths[:6]:
                        lines.append(f"  - {path}")
                lines.append("")
        return "\n".join(lines)

    def save(self) -> None:
        self.data["updated_at_utc"] = _utc_iso_now()
        storage = self.data.get("storage")
        if not isinstance(storage, dict):
            storage = {}
            self.data["storage"] = storage
        storage["state_path"] = str(self.state_path)
        storage["ledger_path"] = str(self.ledger_path)
        storage["markdown_path"] = str(self.markdown_path)
        self._recompute_aggregate()
        _atomic_write_json(self.state_path, self.data)
        _atomic_write_ndjson(self.ledger_path, self._observations)
        _atomic_write_text(self.markdown_path, self._render_markdown())

    def status_summary(self) -> dict[str, Any]:
        aggregate = self.data.get("aggregate") if isinstance(self.data.get("aggregate"), dict) else {}
        return {
            "state_path": str(self.state_path),
            "ledger_path": str(self.ledger_path),
            "markdown_path": str(self.markdown_path),
            "request_count": int(aggregate.get("request_count") or 0),
            "observation_count": int(aggregate.get("observation_count") or 0),
            "open_count": int(aggregate.get("open_count") or 0),
            "categories": dict(aggregate.get("categories") or {}),
            "severities": dict(aggregate.get("severities") or {}),
        }

    def recent_requests(self, *, limit: int = 12) -> list[dict[str, Any]]:
        requests = sorted(
            [item for item in self._requests() if isinstance(item, dict)],
            key=lambda item: (
                str(item.get("last_seen_utc") or ""),
                int(item.get("times_seen") or 0),
            ),
            reverse=True,
        )
        return requests[: max(int(limit or 0), 0)]

    def record_requests(
        self,
        *,
        run_id: str,
        job_id: str,
        job_source_path: str,
        cycle_number: int | None,
        render_attempt_number: int | None,
        phase: str,
        candidates: list[dict[str, Any]] | None,
        evidence_paths: list[str] | None = None,
        attempt_manifest_path: str = "",
        note_source: str = "librarian",
    ) -> list[dict[str, Any]]:
        if not isinstance(candidates, list):
            return []
        requests = self._requests()
        request_by_key: dict[str, dict[str, Any]] = {}
        for item in requests:
            if not isinstance(item, dict):
                continue
            key = str(item.get("dedupe_key") or "").strip()
            if key:
                request_by_key[key] = item

        normalized_paths = _normalize_paths(evidence_paths, limit=16)
        recorded: list[dict[str, Any]] = []
        now = _utc_iso_now()
        for raw in candidates:
            if not isinstance(raw, dict):
                continue
            payload, combined_text = _candidate_payload(raw)
            if payload is None:
                continue
            dedupe_key = _dedupe_key(payload)
            existing = request_by_key.get(dedupe_key)
            if existing is None:
                existing = {
                    "id": uuid.uuid4().hex,
                    "dedupe_key": dedupe_key,
                    "category": payload["category"],
                    "severity": payload["severity"],
                    "status": "open",
                    "title": payload["title"],
                    "summary": payload["summary"],
                    "expected_behavior": payload["expected_behavior"],
                    "actual_behavior": payload["actual_behavior"],
                    "why_it_blocked_parity": payload["why_it_blocked_parity"],
                    "suggested_engine_feature": payload["suggested_engine_feature"],
                    "workaround_attempted": payload["workaround_attempted"],
                    "workaround_outcome": payload["workaround_outcome"],
                    "first_seen_utc": now,
                    "last_seen_utc": now,
                    "times_seen": 0,
                    "sample_job_ids": [],
                    "latest_job_id": None,
                    "latest_phase": None,
                    "latest_cycle_number": None,
                    "latest_render_attempt_number": None,
                    "latest_attempt_manifest_path": None,
                    "latest_evidence_paths": [],
                }
                requests.append(existing)
                request_by_key[dedupe_key] = existing
            existing["last_seen_utc"] = now
            existing["times_seen"] = int(existing.get("times_seen") or 0) + 1
            if _SEVERITY_RANK.get(str(payload["severity"]), 0) > _SEVERITY_RANK.get(str(existing.get("severity") or "low"), 0):
                existing["severity"] = payload["severity"]
            for field in (
                "summary",
                "expected_behavior",
                "actual_behavior",
                "why_it_blocked_parity",
                "suggested_engine_feature",
                "workaround_attempted",
                "workaround_outcome",
            ):
                if not str(existing.get(field) or "").strip() and str(payload.get(field) or "").strip():
                    existing[field] = payload[field]
            sample_job_ids = existing.get("sample_job_ids")
            if not isinstance(sample_job_ids, list):
                sample_job_ids = []
                existing["sample_job_ids"] = sample_job_ids
            if job_id and job_id not in sample_job_ids:
                sample_job_ids.append(job_id)
                if len(sample_job_ids) > 12:
                    del sample_job_ids[:-12]
            existing["latest_job_id"] = job_id or None
            existing["latest_phase"] = phase or None
            existing["latest_cycle_number"] = cycle_number if cycle_number is not None else None
            existing["latest_render_attempt_number"] = (
                render_attempt_number if render_attempt_number is not None else None
            )
            existing["latest_attempt_manifest_path"] = attempt_manifest_path or None
            latest_paths = existing.get("latest_evidence_paths")
            if not isinstance(latest_paths, list):
                latest_paths = []
            existing["latest_evidence_paths"] = _normalize_paths(
                list(latest_paths) + normalized_paths,
                limit=16,
            )

            observation = {
                "schema": ENGINE_FEEDBACK_OBSERVATION_SCHEMA,
                "id": uuid.uuid4().hex,
                "ts_utc": now,
                "request_id": existing["id"],
                "dedupe_key": dedupe_key,
                "run_id": run_id,
                "job_id": job_id,
                "job_source_path": job_source_path,
                "cycle_number": cycle_number,
                "render_attempt_number": render_attempt_number,
                "phase": phase,
                "note_source": note_source,
                "category": payload["category"],
                "severity": payload["severity"],
                "title": payload["title"],
                "summary": payload["summary"],
                "expected_behavior": payload["expected_behavior"],
                "actual_behavior": payload["actual_behavior"],
                "why_it_blocked_parity": payload["why_it_blocked_parity"],
                "suggested_engine_feature": payload["suggested_engine_feature"],
                "workaround_attempted": payload["workaround_attempted"],
                "workaround_outcome": payload["workaround_outcome"],
                "attempt_manifest_path": attempt_manifest_path or None,
                "evidence_paths": normalized_paths,
                "combined_text": _truncate_text(combined_text, 1000),
            }
            confidence = payload.get("confidence")
            if confidence is not None:
                observation["confidence"] = confidence
            self._observations.append(observation)
            recorded.append(dict(existing))

        if recorded:
            self.save()
        return recorded
