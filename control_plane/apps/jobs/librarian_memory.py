from __future__ import annotations

import json
import hashlib
import math
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _stable_counter_update(counter: dict[str, int], key: str, amount: int = 1) -> None:
    key_text = str(key or "").strip()
    if not key_text:
        return
    counter[key_text] = int(counter.get(key_text, 0)) + int(amount)


def _truncate_text(value: str, max_chars: int = 1200) -> str:
    text = str(value or "").strip()
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]+", str(text or "").lower()))


def _reference_priority(item: dict[str, Any]) -> int:
    path_text = str(item.get("path") or "").replace("\\", "/").lower()
    title_text = str(item.get("title") or "").replace("\\", "/").lower()
    category = str(item.get("category") or "").strip().lower()
    score = 0
    if "python/fullbleed/ui/accessibility.py" in path_text:
        score += 100
    if "python/fullbleed_cli/scaffold_templates/new/accessible/report.py" in path_text:
        score += 90
    if "python/fullbleed_cli/scaffold.py" in path_text:
        score += 84
    if "python/fullbleed_assets/bootstrap.min.css" in path_text:
        score += 82
    if "scaffold_templates/new/accessible/report.py" in path_text:
        score += 75
    if "scaffold_templates/new/accessible/readme.md" in path_text:
        score += 70
    if "/docs/cli.md" in path_text or title_text.endswith("docs/cli.md"):
        score += 60
    if "/docs/css-coverage.md" in path_text or title_text.endswith("docs/css-coverage.md"):
        score += 58
    if category in {"ui_accessibility", "scaffold", "ui_docs", "engine_assets"}:
        score += 20
    return score


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b):
        av = float(a)
        bv = float(b)
        dot += av * bv
        norm_a += av * av
        norm_b += bv * bv
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


def _compact_embedding(
    vector: list[float],
    *,
    max_dims: int = 256,
    precision: int = 6,
) -> list[float]:
    if not vector:
        return []
    limit = int(max(max_dims, 32))
    compacted: list[float] = []
    for value in vector[:limit]:
        compacted.append(round(float(value), precision))
    return compacted


def _sha256_text(value: str) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def _normalize_provider(provider: str) -> str:
    value = str(provider or "").strip().lower()
    if value in {"", "auto"}:
        return "auto"
    if value in {"local"}:
        return "local"
    if value in {"openai", "ollama", "lexical"}:
        return value
    if value in {"sentence-transformers", "sentence_transformers", "st"}:
        return "sentence-transformers"
    return "auto"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=True, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(path)


def _atomic_write_json_list(path: Path, payload: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=True, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(path)


def _atomic_write_ndjson(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    lines = [
        json.dumps(record, ensure_ascii=True)
        for record in records
        if isinstance(record, dict)
    ]
    tmp_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    tmp_path.replace(path)


def _sidecar_path(base_path: Path, label: str, extension: str) -> Path:
    stem = base_path.stem or base_path.name
    return base_path.with_name(f"{stem}.{label}{extension}")


class OpenAIEmbeddingClient:
    provider = "openai"

    def __init__(
        self,
        *,
        api_key: str = "",
        model: str = "",
        base_url: str = "",
        timeout_seconds: int = 20,
    ) -> None:
        self.api_key = str(api_key or os.getenv("OPENAI_API_KEY", "")).strip()
        self.model = str(model or os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")).strip()
        self.base_url = str(base_url or os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")).strip().rstrip("/")
        self.timeout_seconds = int(max(timeout_seconds, 5))

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def embed_text(self, text: str) -> tuple[list[float] | None, str]:
        if not self.enabled:
            return None, "OPENAI_API_KEY not configured"
        value = _truncate_text(text, max_chars=8000)
        payload = {"model": self.model, "input": value}
        req = Request(
            f"{self.base_url}/embeddings",
            data=json.dumps(payload, ensure_ascii=True).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urlopen(req, timeout=self.timeout_seconds) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:
                detail = ""
            return None, _truncate_text(f"HTTP {exc.code}: {detail}", 600)
        except URLError as exc:
            return None, _truncate_text(str(exc), 600)
        except TimeoutError:
            return None, "timeout"
        except Exception as exc:  # pragma: no cover - defensive path
            return None, _truncate_text(str(exc), 600)

        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            return None, "invalid_json_response"
        data = parsed.get("data")
        if not isinstance(data, list) or not data:
            return None, "missing_data"
        first = data[0]
        if not isinstance(first, dict):
            return None, "invalid_data_item"
        vector = first.get("embedding")
        if not isinstance(vector, list) or not vector:
            return None, "missing_embedding"
        cleaned: list[float] = []
        try:
            for item in vector:
                cleaned.append(float(item))
        except Exception:
            return None, "invalid_embedding_values"
        return cleaned, ""


class OllamaEmbeddingClient:
    provider = "ollama"

    def __init__(
        self,
        *,
        model: str = "",
        base_url: str = "",
        timeout_seconds: int = 20,
    ) -> None:
        self.model = str(model or os.getenv("OLLAMA_EMBEDDING_MODEL", "nomic-embed-text")).strip()
        self.base_url = str(base_url or os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")).strip().rstrip("/")
        self.timeout_seconds = int(max(timeout_seconds, 5))

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.model)

    def _request_json(self, endpoint: str, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        req = Request(
            f"{self.base_url}{endpoint}",
            data=json.dumps(payload, ensure_ascii=True).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(req, timeout=self.timeout_seconds) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:
                detail = ""
            return None, _truncate_text(f"HTTP {exc.code}: {detail}", 600)
        except URLError as exc:
            return None, _truncate_text(str(exc), 600)
        except TimeoutError:
            return None, "timeout"
        except Exception as exc:  # pragma: no cover - defensive path
            return None, _truncate_text(str(exc), 600)

        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            return None, "invalid_json_response"
        if not isinstance(parsed, dict):
            return None, "invalid_json_payload"
        return parsed, ""

    @staticmethod
    def _extract_vector(parsed: dict[str, Any]) -> list[float] | None:
        embedding = parsed.get("embedding")
        if isinstance(embedding, list) and embedding:
            try:
                return [float(item) for item in embedding]
            except Exception:
                return None
        embeddings = parsed.get("embeddings")
        if isinstance(embeddings, list) and embeddings:
            first = embeddings[0]
            if isinstance(first, list) and first:
                try:
                    return [float(item) for item in first]
                except Exception:
                    return None
        return None

    def embed_text(self, text: str) -> tuple[list[float] | None, str]:
        if not self.enabled:
            return None, "ollama_not_configured"
        value = _truncate_text(text, max_chars=8000)
        for endpoint, payload in (
            ("/api/embed", {"model": self.model, "input": value}),
            ("/api/embeddings", {"model": self.model, "prompt": value}),
        ):
            parsed, error = self._request_json(endpoint, payload)
            if parsed is None:
                continue
            vector = self._extract_vector(parsed)
            if vector is not None:
                return vector, ""
            if not error:
                error = "missing_embedding"
        return None, "ollama_embedding_failed"


class SentenceTransformerEmbeddingClient:
    provider = "sentence-transformers"

    def __init__(self, *, model: str = "") -> None:
        self.model = str(model or os.getenv("LOCAL_EMBEDDING_MODEL", "all-MiniLM-L6-v2")).strip()
        self._encoder: Any = None
        self._import_error = ""

    @property
    def enabled(self) -> bool:
        if self._encoder is not None:
            return True
        try:
            import sentence_transformers  # noqa: F401
        except Exception as exc:
            self._import_error = _truncate_text(str(exc), 300)
            return False
        return True

    def _load_encoder(self) -> tuple[Any | None, str]:
        if self._encoder is not None:
            return self._encoder, ""
        try:
            from sentence_transformers import SentenceTransformer
        except Exception as exc:
            return None, _truncate_text(f"import_failed: {exc}", 300)
        try:
            self._encoder = SentenceTransformer(self.model)
        except Exception as exc:
            return None, _truncate_text(f"model_load_failed: {exc}", 300)
        return self._encoder, ""

    def embed_text(self, text: str) -> tuple[list[float] | None, str]:
        encoder, error = self._load_encoder()
        if encoder is None:
            return None, error or "sentence_transformers_unavailable"
        try:
            vector = encoder.encode([_truncate_text(text, max_chars=8000)], normalize_embeddings=True)[0]
        except Exception as exc:
            return None, _truncate_text(f"encode_failed: {exc}", 300)
        if vector is None:
            return None, "missing_embedding"
        try:
            return [float(item) for item in list(vector)], ""
        except Exception:
            return None, "invalid_embedding_values"


def build_default_knowledge_pack() -> dict[str, Any]:
    return {
        "schema": "org.the_librarian.librarian_knowledge_pack.v1",
        "name": "fullbleed_accessibility_and_parity_knowledge",
        "updated_at_utc": _utc_iso_now(),
        "provider_policy": {
            "llm_provider_preference": "openai",
            "embedding_provider_options": ["local", "ollama", "sentence-transformers", "openai", "lexical"],
            "notes": [
                "Use OpenAI models for librarian reasoning.",
                "Use local embeddings when available; fallback to lexical retrieval if embedding backends are unavailable.",
                "Retain deterministic gates as source of truth; model adjudication is supplemental.",
                "Use report.py plus reusable Python components/styles as the primary authoring path for every document touch.",
                "Treat generated html/css as outputs of report.py execution, not as the primary authored deliverable.",
                "Only use or extend primitives from fullbleed.ui.accessibility; do not invent a parallel component system when scaffold or python/fullbleed/ui/accessibility.py already covers the need.",
                "Creating new reusable components is allowed, but those components should be composed from fullbleed.ui.accessibility primitives and semantic HTML.",
                "Local Fullbleed references under references/fullbleed-official are part of the librarian's working knowledge and should be checked before authoring new primitives.",
                "Bootstrap 5.0.0 support is shipped in the engine/package snapshot, but the packaged 0.6.9 accessible scaffold may still require explicit vendoring or activation in report.py.",
            ],
        },
        "capabilities": [
            "Scaffold-first authoring via fullbleed accessible scaffold patterns and shared Python component libraries.",
            "Deterministic stage execution across inspect/analyze/verify tasks.",
            "Parity observability: text_similarity, visual_similarity, page coverage diagnostics.",
            "Accessibility observability: a11y verify, PMR, PDF/UA seed reports.",
            "Per-page source preview images and spot checks for text-and-look validation.",
            "Job-local report.py authoring that materializes document.generated.html/css and then hands off to verify.",
            "Verify-stage PDF/page-image artifacts for visual inspection and remediation loops.",
            "Machine-readable audit trail via artifacts, status JSON, and structured run events.",
            "Retry-aware orchestration with attempt feedback and metric-gap hints.",
            "Form parity micro-patterns: margin/type calibration, logo/title lockup tuning, signature-row geometry, and nowrap controls for short labels.",
            "Engine support includes broad Bootstrap 5.0.0 CSS coverage plus vendored fonts/assets, SVG/logo placement, figure/image usage, rendered page-image emission, and verify traces.",
            "Local Fullbleed usage references: accessibility scaffold template, python/fullbleed/ui/accessibility.py as the primary primitive vocabulary, python/fullbleed_cli/scaffold.py for Bootstrap asset defaults, and python/fullbleed_assets/bootstrap.min.css for shipped CSS support.",
        ],
        "limitations": [
            "Scanned PDFs can have sparse extractable text; deterministic text metrics may be unavailable.",
            "Visual similarity can drift from font substitution, rasterization differences, and page geometry shifts.",
            "Fallback scaffold output can preserve accessibility shape while losing visual parity and must not be treated as successful parity authoring.",
            "Label wrapping or signature-row width drift can materially lower visual parity even when text similarity is high.",
            "Missing CAV artifact or non-passed quality gate blocks ready state under strict policy.",
            "Verify-stage PDF/page-image artifacts do not exist until authoring/materialization succeeds; review inputs alone are insufficient to mark ready.",
            "Single-iteration passes may underfit hard documents without sufficient remediation cycles.",
            "LLM outputs can regress pagination or semantics if retry guidance is ignored.",
        ],
        "guardrails": [
            "Preserve one section per source page and stable reading order.",
            "Prefer semantic HTML structures (<dl>, <table>, heading hierarchy) over presentational div soup.",
            "Author through report.py and reusable Python components/styles first; do not treat raw HTML/CSS authoring as the primary remediation workflow.",
            "Use and extend fullbleed.ui.accessibility primitives first; create new reusable components only when the local scaffold or python/fullbleed/ui/accessibility.py does not already provide a suitable pattern.",
            "Do not approve fallback, untouched scaffold, or template-overlay-emergency outputs as parity-complete.",
            "Require verify-stage artifacts (output PDF plus rendered page images when available) before marking a job ready.",
            "Do not claim ready unless deterministic quality gates pass.",
            "Treat model verdict as advisory when deterministic gates disagree.",
            "Prioritize high-confidence remediations that improve both parity and accessibility metrics.",
            "When source/output images are available, run visual checks before approval: no top-left collapse, no clipped rows, no wrapped short headers that are single-line in source.",
            "If the source contains logos, figures, signatures, stamps, or other images, use supported engine asset/image placement features rather than silently omitting them.",
        ],
        "playbooks": [
            {
                "trigger": "quality_gate_not_passed",
                "action": "Harden semantics and print-safe CSS; verify tagged structure and role mapping.",
            },
            {
                "trigger": "cav_missing",
                "action": "Regenerate scaffold report.py/component authoring, then materialize document.generated.html/css via the report pipeline.",
            },
            {
                "trigger": "verify_not_ok",
                "action": "Inspect verify diagnostics and rendered page images, then patch report.py/component geometry before the next touch.",
            },
            {
                "trigger": "scaffold_job_report_missing",
                "action": "Recreate the job-local report.py scaffold bundle before attempting parity authoring again.",
            },
            {
                "trigger": "authoring_fallback_or_missing",
                "action": "Replace fallback output with explicit report.py and shared component/style authoring before continuing.",
            },
            {
                "trigger": "visual_layout_collapse_detected",
                "action": "Correct page scale, root/page wrapper sizing, and break discipline before trusting any parity score.",
            },
            {
                "trigger": "text_similarity_low",
                "action": "Preserve source wording/order per page; avoid summarization and normalize extraction alignment.",
            },
            {
                "trigger": "visual_similarity_low",
                "action": "Tighten page geometry, heading/list/table layout density, page-break discipline, and confirm whether source images/logos need supported asset placement.",
            },
            {
                "trigger": "form_layout_drift",
                "action": "Apply form parity sequence: calibrate @page margin/type scale, match logo/title lockup proportions, align signature/line-rule widths, enforce nowrap on short labels.",
            },
            {
                "trigger": "scan_likely_source",
                "action": "Use multimodal preview evidence with conservative assertions; flag uncertainty explicitly.",
            },
        ],
    }


class LibrarianMemoryStore:
    def __init__(
        self,
        *,
        memory_path: Path,
        use_embeddings: bool = True,
        embedding_provider: str = "",
        embedding_model: str = "",
        max_events: int = 800,
        retrieval_k: int = 8,
        openai_client: OpenAIEmbeddingClient | None = None,
        ollama_client: OllamaEmbeddingClient | None = None,
        sentence_client: SentenceTransformerEmbeddingClient | None = None,
    ) -> None:
        self.path = memory_path
        self.events_path = _sidecar_path(memory_path, "events", ".ndjson")
        self.index_path = _sidecar_path(memory_path, "index", ".json")
        self.max_events = int(max(max_events, 100))
        self.retrieval_k = int(max(retrieval_k, 1))
        self.use_embeddings = bool(use_embeddings)
        self.embedding_provider = _normalize_provider(
            embedding_provider or os.getenv("LIBRARIAN_MEMORY_EMBEDDING_PROVIDER", "local")
        )
        self.embedding_model_override = str(
            embedding_model or os.getenv("LIBRARIAN_MEMORY_EMBEDDING_MODEL", "")
        ).strip()

        openai_model_override = self.embedding_model_override if self.embedding_provider == "openai" else ""
        local_model_override = (
            self.embedding_model_override
            if self.embedding_provider in {"local", "ollama", "sentence-transformers", "auto"}
            else ""
        )

        self.openai_client = openai_client or OpenAIEmbeddingClient(model=openai_model_override)
        self.ollama_client = ollama_client or OllamaEmbeddingClient(model=local_model_override)
        self.sentence_client = sentence_client or SentenceTransformerEmbeddingClient(model=local_model_override)
        self.data: dict[str, Any] = self._load_or_init()
        self._events_cache: list[dict[str, Any]] = self._load_event_ledger()
        self._reference_docs_cache: list[dict[str, Any]] = self._load_reference_index()
        self._migrate_legacy_embedded_records()
        if not self.events_path.exists():
            self._save_event_ledger()
        if not self.index_path.exists():
            self._save_reference_index()

    def _initial_payload(self) -> dict[str, Any]:
        now = _utc_iso_now()
        return {
            "schema": "org.the_librarian.librarian_memory.v1",
            "created_at_utc": now,
            "updated_at_utc": now,
            "storage": {
                "state_path": str(self.path),
                "events_path": str(self.events_path),
                "index_path": str(self.index_path),
            },
            "knowledge_pack": build_default_knowledge_pack(),
            "aggregate": {
                "runs_seen": 0,
                "jobs_seen": 0,
                "actions": {},
                "gate_failures": {},
                "quality_statuses": {},
                "score_parity_sum": 0.0,
                "score_parity_count": 0,
                "score_parity_avg": None,
            },
            "handoff": {
                "updated_at_utc": now,
                "summary": "Memory initialized. No corpus observations yet.",
                "next_focus": [],
            },
            "embedding": {
                "provider_requested": self.embedding_provider,
                "provider_active": "lexical",
                "model_requested": self.embedding_model_override or None,
                "model_active": "",
                "enabled": bool(self.use_embeddings),
                "openai_api_key_present": bool(self.openai_client.enabled),
                "requests": 0,
                "failures": 0,
                "last_error": "",
                "mode_active": "lexical",
            },
        }

    def _load_or_init(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(payload, dict):
                    payload.setdefault("aggregate", {})
                    payload.setdefault("handoff", {})
                    payload.setdefault("embedding", {})
                    payload.setdefault("knowledge_pack", build_default_knowledge_pack())
                    payload.setdefault(
                        "storage",
                        {
                            "state_path": str(self.path),
                            "events_path": str(self.events_path),
                            "index_path": str(self.index_path),
                        },
                    )
                    return payload
            except Exception:
                pass
        payload = self._initial_payload()
        _atomic_write_json(self.path, payload)
        return payload

    def _load_event_ledger(self) -> list[dict[str, Any]]:
        if not self.events_path.exists():
            return []
        records: list[dict[str, Any]] = []
        try:
            for line in self.events_path.read_text(encoding="utf-8").splitlines():
                text = str(line or "").strip()
                if not text:
                    continue
                item = json.loads(text)
                if isinstance(item, dict):
                    records.append(item)
        except Exception:
            return []
        return records

    def _load_reference_index(self) -> list[dict[str, Any]]:
        if not self.index_path.exists():
            return []
        try:
            payload = json.loads(self.index_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        if not isinstance(payload, list):
            return []
        return [item for item in payload if isinstance(item, dict)]

    def _save_event_ledger(self) -> None:
        _atomic_write_ndjson(self.events_path, self._events_cache)

    def _save_reference_index(self) -> None:
        _atomic_write_json_list(self.index_path, self._reference_docs_cache)

    def _migrate_legacy_embedded_records(self) -> None:
        changed = False
        legacy_events = self.data.pop("events", None)
        if isinstance(legacy_events, list):
            merged_events = list(self._events_cache)
            seen_event_ids = {
                str(item.get("id") or "").strip()
                for item in merged_events
                if isinstance(item, dict)
            }
            for item in legacy_events:
                if not isinstance(item, dict):
                    continue
                event_id = str(item.get("id") or "").strip()
                if event_id and event_id in seen_event_ids:
                    continue
                merged_events.append(item)
                if event_id:
                    seen_event_ids.add(event_id)
            if len(merged_events) > self.max_events:
                merged_events = merged_events[-self.max_events :]
            if merged_events != self._events_cache:
                self._events_cache = merged_events
                self._save_event_ledger()
            changed = True

        legacy_refs = self.data.pop("reference_docs", None)
        if isinstance(legacy_refs, list):
            merged_refs = list(self._reference_docs_cache)
            seen_ref_keys = {
                (
                    str(item.get("source") or "").strip(),
                    str(item.get("path") or "").strip(),
                )
                for item in merged_refs
                if isinstance(item, dict)
            }
            for item in legacy_refs:
                if not isinstance(item, dict):
                    continue
                key = (
                    str(item.get("source") or "").strip(),
                    str(item.get("path") or "").strip(),
                )
                if key in seen_ref_keys:
                    continue
                merged_refs.append(item)
                seen_ref_keys.add(key)
            if merged_refs != self._reference_docs_cache:
                self._reference_docs_cache = merged_refs
                self._save_reference_index()
            changed = True

        if changed:
            self.save()

    def reset(self) -> None:
        self.data = self._initial_payload()
        self._events_cache = []
        self._reference_docs_cache = []
        self._save_event_ledger()
        self._save_reference_index()
        self.save()

    def save(self) -> None:
        self.data["updated_at_utc"] = _utc_iso_now()
        storage = self.data.get("storage")
        if not isinstance(storage, dict):
            storage = {}
            self.data["storage"] = storage
        storage["state_path"] = str(self.path)
        storage["events_path"] = str(self.events_path)
        storage["index_path"] = str(self.index_path)
        _atomic_write_json(self.path, self.data)

    def increment_run_counter(self) -> None:
        aggregate = self._aggregate()
        aggregate["runs_seen"] = int(aggregate.get("runs_seen", 0)) + 1
        self.save()

    def status_summary(self) -> dict[str, Any]:
        aggregate = self._aggregate()
        embedding = self._embedding_block()
        events = self._events()
        references = self._reference_docs()
        return {
            "path": str(self.path),
            "state_path": str(self.path),
            "events_path": str(self.events_path),
            "index_path": str(self.index_path),
            "jobs_seen": int(aggregate.get("jobs_seen", 0)),
            "runs_seen": int(aggregate.get("runs_seen", 0)),
            "events_count": len(events),
            "reference_docs_count": len(references),
            "score_parity_avg": aggregate.get("score_parity_avg"),
            "embedding_mode": str(embedding.get("mode_active") or "lexical"),
            "embedding_enabled": bool(embedding.get("enabled")),
            "embedding_provider_requested": str(embedding.get("provider_requested") or self.embedding_provider),
            "embedding_provider_active": str(embedding.get("provider_active") or "lexical"),
            "embedding_model_active": str(embedding.get("model_active") or ""),
            "embedding_openai_key_present": bool(embedding.get("openai_api_key_present")),
            "embedding_requests": int(embedding.get("requests", 0)),
            "embedding_failures": int(embedding.get("failures", 0)),
        }

    def _aggregate(self) -> dict[str, Any]:
        aggregate = self.data.get("aggregate")
        if not isinstance(aggregate, dict):
            aggregate = {}
            self.data["aggregate"] = aggregate
        aggregate.setdefault("actions", {})
        aggregate.setdefault("gate_failures", {})
        aggregate.setdefault("quality_statuses", {})
        return aggregate

    def _events(self) -> list[dict[str, Any]]:
        return self._events_cache

    def _reference_docs(self) -> list[dict[str, Any]]:
        return self._reference_docs_cache

    def _embedding_block(self) -> dict[str, Any]:
        block = self.data.get("embedding")
        if not isinstance(block, dict):
            block = {}
            self.data["embedding"] = block
        block.setdefault("provider_requested", self.embedding_provider)
        block.setdefault("provider_active", "lexical")
        block.setdefault("model_requested", self.embedding_model_override or None)
        block.setdefault("model_active", "")
        block.setdefault("enabled", bool(self.use_embeddings))
        block.setdefault("openai_api_key_present", bool(self.openai_client.enabled))
        block.setdefault("requests", 0)
        block.setdefault("failures", 0)
        block.setdefault("last_error", "")
        block.setdefault("mode_active", "lexical")
        return block

    def _provider_chain(self) -> list[str]:
        provider = _normalize_provider(self.embedding_provider)
        if provider == "lexical":
            return []
        if provider == "openai":
            return ["openai"]
        if provider == "ollama":
            return ["ollama"]
        if provider == "sentence-transformers":
            return ["sentence-transformers"]
        if provider == "local":
            return ["sentence-transformers", "ollama"]
        return ["sentence-transformers", "ollama", "openai"]

    def _provider_client(self, provider: str) -> Any | None:
        if provider == "openai":
            return self.openai_client
        if provider == "ollama":
            return self.ollama_client
        if provider == "sentence-transformers":
            return self.sentence_client
        return None

    def _embed_text(self, text: str) -> list[float] | None:
        block = self._embedding_block()
        block["enabled"] = bool(self.use_embeddings)
        block["provider_requested"] = self.embedding_provider
        block["model_requested"] = self.embedding_model_override or None
        block["openai_api_key_present"] = bool(self.openai_client.enabled)

        if not self.use_embeddings:
            block["mode_active"] = "lexical"
            block["provider_active"] = "lexical"
            block["model_active"] = ""
            return None

        providers = self._provider_chain()
        if not providers:
            block["mode_active"] = "lexical"
            block["provider_active"] = "lexical"
            block["model_active"] = ""
            return None

        block["requests"] = int(block.get("requests", 0)) + 1
        errors: list[str] = []
        for provider in providers:
            client = self._provider_client(provider)
            if client is None:
                errors.append(f"{provider}:missing_client")
                continue
            if not bool(getattr(client, "enabled", False)):
                errors.append(f"{provider}:unavailable")
                continue
            vector, error = client.embed_text(text)
            if vector is not None:
                block["mode_active"] = f"{provider}_embedding"
                block["provider_active"] = provider
                block["model_active"] = str(getattr(client, "model", "") or "")
                block["last_error"] = ""
                return _compact_embedding(vector)
            errors.append(f"{provider}:{error or 'failed'}")

        block["failures"] = int(block.get("failures", 0)) + 1
        block["last_error"] = _truncate_text("; ".join(errors) or "embedding_failed", 500)
        block["mode_active"] = "lexical"
        block["provider_active"] = "lexical"
        block["model_active"] = ""
        return None

    @staticmethod
    def _reference_doc_text(ref: dict[str, Any]) -> str:
        parts = [
            f"title={ref.get('title')}",
            f"path={ref.get('path')}",
            f"source={ref.get('source')}",
            f"category={ref.get('category')}",
            f"tags={','.join(ref.get('tags') or [])}",
            str(ref.get("text") or ""),
        ]
        return _truncate_text(" ".join(parts), max_chars=9000)

    def bootstrap_reference_documents(
        self,
        *,
        documents: list[dict[str, Any]],
        source_id: str = "fullbleed_ui_kits",
        reset_source: bool = False,
    ) -> dict[str, Any]:
        refs = self._reference_docs()
        source_text = str(source_id or "fullbleed_ui_kits").strip() or "fullbleed_ui_kits"
        existing_by_key: dict[str, dict[str, Any]] = {}
        for item in refs:
            if not isinstance(item, dict):
                continue
            path_text = str(item.get("path") or "").strip()
            if not path_text:
                continue
            item_source = str(item.get("source") or "").strip() or source_text
            key = f"{item_source}::{path_text}"
            existing_by_key[key] = item

        added = 0
        updated = 0
        unchanged = 0
        embedded = 0
        processed: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        for doc in documents:
            if not isinstance(doc, dict):
                continue
            path_text = str(doc.get("path") or "").strip()
            text_value = str(doc.get("text") or "").strip()
            if not path_text or not text_value:
                continue
            key = f"{source_text}::{path_text}"
            seen_keys.add(key)

            digest = _sha256_text(text_value)
            existing = existing_by_key.get(key)
            if existing is not None and str(existing.get("digest") or "") == digest:
                unchanged += 1
                processed.append(existing)
                continue

            now = _utc_iso_now()
            record: dict[str, Any] = dict(existing or {})
            if existing is None:
                added += 1
                record["id"] = uuid.uuid4().hex
                record["created_at_utc"] = now
            else:
                updated += 1

            tags_raw = doc.get("tags")
            tags: list[str] = []
            if isinstance(tags_raw, list):
                for tag in tags_raw:
                    text = str(tag or "").strip()
                    if text:
                        tags.append(text)
            record.update(
                {
                    "source": source_text,
                    "path": path_text,
                    "title": str(doc.get("title") or Path(path_text).name),
                    "category": str(doc.get("category") or "reference"),
                    "tags": tags[:12],
                    "digest": digest,
                    "updated_at_utc": now,
                    "text": _truncate_text(text_value, max_chars=12000),
                    "text_excerpt": _truncate_text(text_value, max_chars=900),
                }
            )
            vector = self._embed_text(self._reference_doc_text(record))
            if vector is not None:
                record["embedding"] = vector
                embedded += 1
            elif "embedding" in record:
                record.pop("embedding", None)
            processed.append(record)

        final_docs: list[dict[str, Any]] = []
        stale_preserved = 0
        for item in refs:
            if not isinstance(item, dict):
                continue
            path_text = str(item.get("path") or "").strip()
            item_source = str(item.get("source") or "").strip() or source_text
            key = f"{item_source}::{path_text}"
            if item_source != source_text:
                final_docs.append(item)
                continue
            if key in seen_keys:
                continue
            if not reset_source:
                final_docs.append(item)
                stale_preserved += 1
        final_docs.extend(processed)
        self._reference_docs_cache = final_docs
        self._save_reference_index()
        self.save()
        return {
            "source": source_text,
            "requested": len(documents),
            "processed": len(processed),
            "added": added,
            "updated": updated,
            "unchanged": unchanged,
            "embedded": embedded,
            "stale_preserved": stale_preserved,
            "total_reference_docs": len(final_docs),
        }

    @staticmethod
    def _event_query_text(summary: dict[str, Any], phase: str) -> str:
        fragments = [
            f"phase={phase}",
            f"job_status={summary.get('job_status')}",
            f"quality_gate_status={summary.get('quality_gate_status')}",
            f"verify_ok={summary.get('verify_ok')}",
            f"cav_generated={summary.get('cav_generated')}",
            f"score_parity={summary.get('score_parity')}",
        ]
        return " ".join(str(item) for item in fragments if item is not None)

    @staticmethod
    def _event_record_text(event: dict[str, Any]) -> str:
        pieces = [
            f"action={event.get('action')}",
            f"phase={event.get('phase')}",
            f"quality_gate_status={event.get('quality_gate_status')}",
            f"gate_failures={','.join(event.get('gate_failures') or [])}",
            f"model_verdict={event.get('model_verdict')}",
            f"score_parity={event.get('score_parity')}",
        ]
        note = str(event.get("note") or "").strip()
        if note:
            pieces.append(f"note={note}")
        return _truncate_text(" ".join(pieces), max_chars=1800)

    def _refresh_handoff(self) -> None:
        aggregate = self._aggregate()
        actions = aggregate.get("actions") if isinstance(aggregate.get("actions"), dict) else {}
        gate_failures = (
            aggregate.get("gate_failures")
            if isinstance(aggregate.get("gate_failures"), dict)
            else {}
        )
        top_actions = sorted(
            actions.items(),
            key=lambda item: (-int(item[1]), str(item[0])),
        )[:3]
        top_failures = sorted(
            gate_failures.items(),
            key=lambda item: (-int(item[1]), str(item[0])),
        )[:5]
        focus: list[str] = []
        for reason, count in top_failures:
            focus.append(f"{reason} ({count})")
        if not focus:
            focus.append("No dominant failure mode yet; continue broad sampling.")
        summary = (
            "Corpus memory active. Top actions="
            + ", ".join(f"{name}:{count}" for name, count in top_actions)
            + ". Top failure drivers="
            + ", ".join(focus[:3])
            + "."
        )
        self.data["handoff"] = {
            "updated_at_utc": _utc_iso_now(),
            "summary": summary,
            "next_focus": focus[:6],
        }

    def record_event(
        self,
        *,
        run_id: str,
        job_id: str,
        phase: str,
        action: str,
        summary: dict[str, Any],
        gate_failures: list[str],
        model_verdict: str,
        note: str = "",
    ) -> dict[str, Any]:
        aggregate = self._aggregate()
        events = self._events()

        aggregate["jobs_seen"] = int(aggregate.get("jobs_seen", 0)) + 1
        actions = aggregate.get("actions")
        if not isinstance(actions, dict):
            actions = {}
            aggregate["actions"] = actions
        _stable_counter_update(actions, action)

        quality_statuses = aggregate.get("quality_statuses")
        if not isinstance(quality_statuses, dict):
            quality_statuses = {}
            aggregate["quality_statuses"] = quality_statuses
        _stable_counter_update(quality_statuses, str(summary.get("quality_gate_status") or "unknown"))

        gate_counter = aggregate.get("gate_failures")
        if not isinstance(gate_counter, dict):
            gate_counter = {}
            aggregate["gate_failures"] = gate_counter
        for reason in gate_failures:
            _stable_counter_update(gate_counter, reason)

        parity = summary.get("score_parity")
        try:
            parity_value = float(parity)
        except (TypeError, ValueError):
            parity_value = None
        if parity_value is not None:
            aggregate["score_parity_sum"] = float(aggregate.get("score_parity_sum", 0.0)) + parity_value
            aggregate["score_parity_count"] = int(aggregate.get("score_parity_count", 0)) + 1
            count = int(aggregate.get("score_parity_count", 0))
            if count > 0:
                aggregate["score_parity_avg"] = round(float(aggregate.get("score_parity_sum", 0.0)) / float(count), 6)

        event: dict[str, Any] = {
            "id": uuid.uuid4().hex,
            "ts_utc": _utc_iso_now(),
            "run_id": run_id,
            "job_id": job_id,
            "phase": phase,
            "action": action,
            "model_verdict": model_verdict,
            "gate_failures": list(gate_failures),
            "quality_gate_status": summary.get("quality_gate_status"),
            "score_parity": summary.get("score_parity"),
            "verify_ok": bool(summary.get("verify_ok")),
            "cav_generated": bool(summary.get("cav_generated")),
            "note": _truncate_text(note, 400),
        }
        event["text"] = self._event_record_text(event)
        embedding = self._embed_text(str(event.get("text") or ""))
        if embedding is not None:
            event["embedding"] = embedding

        events.append(event)
        if len(events) > self.max_events:
            del events[:-self.max_events]
        self._refresh_handoff()
        self._save_event_ledger()
        self.save()
        return event

    def build_prompt_memory(
        self,
        *,
        summary: dict[str, Any],
        phase: str,
        top_k: int | None = None,
    ) -> dict[str, Any]:
        query_text = self._event_query_text(summary, phase=phase)
        events = self._events()
        references = self._reference_docs()
        limit = int(top_k or self.retrieval_k)
        if limit <= 0:
            limit = self.retrieval_k

        ranked: list[tuple[float, dict[str, Any]]] = []
        ranked_refs: list[tuple[float, dict[str, Any]]] = []
        query_embedding = self._embed_text(query_text)

        if query_embedding is not None:
            for item in events:
                vector = item.get("embedding")
                if not isinstance(vector, list):
                    continue
                try:
                    candidate = [float(v) for v in vector]
                except Exception:
                    continue
                score = _cosine_similarity(query_embedding, candidate)
                ranked.append((float(score), item))
            for item in references:
                vector = item.get("embedding")
                if not isinstance(vector, list):
                    continue
                try:
                    candidate = [float(v) for v in vector]
                except Exception:
                    continue
                score = _cosine_similarity(query_embedding, candidate)
                ranked_refs.append((float(score), item))
        else:
            query_tokens = _tokenize(query_text)
            for item in events:
                text = str(item.get("text") or "")
                tokens = _tokenize(text)
                if not query_tokens or not tokens:
                    score = 0.0
                else:
                    overlap = len(query_tokens.intersection(tokens))
                    score = float(overlap) / float(max(len(query_tokens), 1))
                ranked.append((score, item))
            for item in references:
                text = str(item.get("text") or "")
                tokens = _tokenize(text)
                if not query_tokens or not tokens:
                    score = 0.0
                else:
                    overlap = len(query_tokens.intersection(tokens))
                    score = float(overlap) / float(max(len(query_tokens), 1))
                ranked_refs.append((score, item))

        ranked.sort(key=lambda pair: (-float(pair[0]), str(pair[1].get("ts_utc") or "")), reverse=False)
        selected = [item for score, item in ranked if float(score) > 0.0][:limit]
        if not selected:
            selected = events[-limit:]

        compact_lessons: list[dict[str, Any]] = []
        for item in selected:
            compact_lessons.append(
                {
                    "ts_utc": item.get("ts_utc"),
                    "action": item.get("action"),
                    "phase": item.get("phase"),
                    "quality_gate_status": item.get("quality_gate_status"),
                    "gate_failures": item.get("gate_failures") or [],
                    "score_parity": item.get("score_parity"),
                    "text": _truncate_text(str(item.get("text") or ""), 420),
                }
            )

        ranked_refs.sort(key=lambda pair: (-float(pair[0]), str(pair[1].get("updated_at_utc") or "")), reverse=False)
        selected_refs = [item for score, item in ranked_refs if float(score) > 0.0][: max(2, min(limit, 6))]
        if not selected_refs:
            selected_refs = references[-max(2, min(limit, 6)) :]
        selected_ref_keys = {
            str(item.get("path") or "").strip().lower()
            for item in selected_refs
            if isinstance(item, dict)
        }
        priority_refs = sorted(
            [item for item in references if isinstance(item, dict) and _reference_priority(item) > 0],
            key=lambda item: (
                -_reference_priority(item),
                str(item.get("updated_at_utc") or ""),
                str(item.get("path") or ""),
            ),
        )
        for item in priority_refs:
            key = str(item.get("path") or "").strip().lower()
            if not key or key in selected_ref_keys:
                continue
            selected_refs.append(item)
            selected_ref_keys.add(key)
            if len(selected_refs) >= max(4, min(limit + 2, 8)):
                break

        reference_snippets: list[dict[str, Any]] = []
        for item in selected_refs:
            reference_snippets.append(
                {
                    "path": item.get("path"),
                    "title": item.get("title"),
                    "category": item.get("category"),
                    "tags": item.get("tags") or [],
                    "priority": _reference_priority(item),
                    "text_excerpt": _truncate_text(str(item.get("text_excerpt") or item.get("text") or ""), 700),
                }
            )

        block = self._embedding_block()
        memory_payload = {
            "schema": "org.the_librarian.librarian_memory_prompt.v1",
            "memory_path": str(self.path),
            "event_ledger_path": str(self.events_path),
            "retrieval_index_path": str(self.index_path),
            "knowledge_pack": self.data.get("knowledge_pack") or build_default_knowledge_pack(),
            "aggregate": self._aggregate(),
            "handoff": self.data.get("handoff") or {},
            "retrieval": {
                "query_text": _truncate_text(query_text, 400),
                "mode": block.get("mode_active"),
                "provider_requested": block.get("provider_requested"),
                "provider_active": block.get("provider_active"),
                "model_active": block.get("model_active"),
                "events_considered": len(events),
                "events_selected": len(compact_lessons),
                "references_considered": len(references),
                "references_selected": len(reference_snippets),
            },
            "lessons": compact_lessons,
            "reference_snippets": reference_snippets,
        }
        return memory_payload
