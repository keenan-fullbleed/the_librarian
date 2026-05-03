
from __future__ import annotations

import csv
import json
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.jobs.services import (
    execute_phase0_with_attempt_budget,
    enqueue_job,
    get_default_artifact_store,
    mark_attempt_failed,
)
from apps.jobs.storage import file_sha256

DEFAULT_MANIFEST_PATH = (
    Path(settings.BASE_DIR)
    .parent
    .joinpath("data", "raw-docs", "sample-corpus", "manifest.json")
)

ACCEPTANCE_PROFILE_TARGETS: dict[str, int] = {
    "sanity5": 5,
    "mixed25": 25,
    "authoring_sanity_3": 3,
    "authoring_hardening_10": 10,
    "overnight_hardening_25": 25,
}

PASSED_JOB_STATUSES = {"succeeded", "ready"}

SCAFFOLD_FALLBACK_AUTHORING_MODES = {
    "primary_scaffold",
    "deterministic_scaffold_extracted",
    "scaffold_job_report",
}

GENERIC_FALLBACK_AUTHORING_MODES = {
    "",
    "not_generated",
    "error",
    "skip_fullbleed",
    "template_emergency",
    "deterministic_extracted",
} | SCAFFOLD_FALLBACK_AUTHORING_MODES


def _utc_iso_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _coerce_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return None


def _coerce_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def _coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _ensure_pdf_path(candidate: Path) -> Path:
    if candidate.suffix.lower() != ".pdf":
        raise FileNotFoundError(f"Expected .pdf source, got {candidate.name}")
    if not candidate.exists():
        raise FileNotFoundError(f"Source PDF missing: {candidate}")
    return candidate.resolve()


def _page_bucket(entry: dict[str, Any]) -> str:
    pages = _coerce_int(entry.get("pages"))
    if pages is None:
        return "unknown"
    if pages <= 1:
        return "1"
    if pages <= 3:
        return "2_3"
    if pages <= 10:
        return "4_10"
    return "11_plus"


def _scanned_bucket(entry: dict[str, Any]) -> str:
    scanned = _coerce_bool(entry.get("scanned_likely"))
    if scanned is True:
        return "scanned"
    if scanned is False:
        return "digital"
    return "unknown"


def _acceptance_profile_description(profile: str) -> str:
    if profile == "sanity5":
        return "5-document sanity sample optimized for diversity across type/scan/page characteristics."
    if profile == "mixed25":
        return "25-document mixed sample optimized for broader corpus coverage."
    if profile == "authoring_sanity_3":
        return "3-document authoring sanity sample for verify reachability and operator inspection."
    if profile == "authoring_hardening_10":
        return "10-document authoring hardening sample for syntax, materialization, and verify reachability."
    if profile == "overnight_hardening_25":
        return "25-document overnight hardening sample for contamination and retry-behavior validation."
    return ""


def _select_acceptance_profile_entries(
    entries: list[dict[str, Any]],
    *,
    profile: str,
    target_size: int,
) -> list[dict[str, Any]]:
    if not entries:
        return []
    target = int(max(target_size, 1))
    if len(entries) <= target:
        return list(entries)

    remaining = list(entries)
    selected: list[dict[str, Any]] = []
    seen: dict[str, set[str]] = {
        "doc_type": set(),
        "source_repository": set(),
        "scope_tier": set(),
        "page_bucket": set(),
        "scanned_bucket": set(),
    }

    def _entry_dims(entry: dict[str, Any]) -> dict[str, str]:
        return {
            "doc_type": str(entry.get("doc_type") or "").strip().lower() or "unknown",
            "source_repository": str(entry.get("source_repository") or "").strip().lower() or "unknown",
            "scope_tier": str(entry.get("scope_tier") or "").strip().lower() or "unknown",
            "page_bucket": _page_bucket(entry),
            "scanned_bucket": _scanned_bucket(entry),
        }

    while remaining and len(selected) < target:
        best_idx = 0
        best_score = -1.0
        for idx, entry in enumerate(remaining):
            dims = _entry_dims(entry)
            novelty_score = 0.0
            for name, value in dims.items():
                if value not in seen[name]:
                    novelty_score += 1.0
            if dims["scanned_bucket"] == "scanned" and "scanned" not in seen["scanned_bucket"]:
                novelty_score += 0.25
            if dims["page_bucket"] in {"4_10", "11_plus"} and dims["page_bucket"] not in seen["page_bucket"]:
                novelty_score += 0.15
            if novelty_score > best_score:
                best_idx = idx
                best_score = novelty_score
        chosen = remaining.pop(best_idx)
        selected.append(chosen)
        dims = _entry_dims(chosen)
        for name, value in dims.items():
            seen[name].add(value)

    return selected


def _collect_summary_artifact_paths(summary: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()

    def _maybe_add(raw: Any) -> None:
        text = str(raw or "").strip()
        if not text or text in seen:
            return
        try:
            candidate = Path(text)
        except Exception:
            return
        if not candidate.exists():
            return
        seen.add(text)
        paths.append(text)

    for key, value in summary.items():
        if isinstance(value, list) and (
            key.endswith("_paths") or key.endswith("_artifact_paths")
        ):
            for item in value:
                _maybe_add(item)
        elif isinstance(value, (str, Path)) and (
            key.endswith("_path") or key.endswith("_artifact_path")
        ):
            _maybe_add(value)
    return paths


def _derive_acceptance_failure_labels(document: dict[str, Any]) -> list[str]:
    labels: set[str] = set()
    job_status = str(document.get("job_status") or "").strip().lower()
    passed = job_status in PASSED_JOB_STATUSES
    authoring_mode = str(document.get("authoring_mode") or "").strip().lower()
    output_pdf_path = str(document.get("output_pdf_path") or "").strip()
    artifact_path_count = int(_coerce_int(document.get("artifact_path_count")) or 0)
    source_page_count = _coerce_int(document.get("source_page_count"))
    output_page_count = _coerce_int(document.get("output_page_count"))
    visual_similarity = _coerce_float(document.get("visual_similarity"))

    if passed and not output_pdf_path:
        labels.add("passed_without_output_pdf")
    if passed and authoring_mode in SCAFFOLD_FALLBACK_AUTHORING_MODES:
        labels.add("scaffold_fallback_marked_passed")
    elif passed and authoring_mode in GENERIC_FALLBACK_AUTHORING_MODES:
        labels.add("fallback_authoring_marked_passed")
    if (
        passed
        and source_page_count is not None
        and output_page_count is not None
        and source_page_count != output_page_count
    ):
        labels.add("page_count_mismatch_marked_passed")
    if passed and visual_similarity is not None and visual_similarity < 0.9:
        labels.add("low_visual_similarity_marked_passed")
    if not passed and artifact_path_count <= 0:
        labels.add("failure_without_actionable_artifacts")

    return sorted(labels)


def _load_manifest_entries(manifest_path: Path) -> list[dict[str, Any]]:
    if not manifest_path.exists():
        raise CommandError(f"Manifest does not exist: {manifest_path}")

    suffix = manifest_path.suffix.lower()
    if suffix == ".json":
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise CommandError(f"Manifest JSON is invalid: {manifest_path}") from exc
        if not isinstance(payload, list):
            raise CommandError("Manifest JSON must be a list of document objects.")
        entries: list[dict[str, Any]] = []
        for idx, item in enumerate(payload):
            if isinstance(item, dict):
                entries.append(dict(item))
            else:
                raise CommandError(
                    f"Manifest JSON entry at index {idx} is not an object."
                )
        return entries

    if suffix == ".csv":
        with manifest_path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            return [dict(row) for row in reader]

    raise CommandError("Manifest must be .json or .csv")


def _resolve_source_pdf(*, entry: dict[str, Any], corpus_root: Path) -> Path:
    explicit = str(entry.get("source_pdf_path") or entry.get("local_path") or "").strip()
    if explicit:
        explicit_path = Path(explicit).expanduser()
        if not explicit_path.is_absolute():
            explicit_path = (corpus_root / explicit_path).resolve()
        if explicit_path.exists():
            return _ensure_pdf_path(explicit_path)

    rel = str(entry.get("relative_path") or "").strip()
    if rel:
        return _ensure_pdf_path((corpus_root / rel).resolve())

    file_name = str(entry.get("file_name") or "").strip()
    source_repo = str(entry.get("source_repository") or "").strip()
    if file_name and source_repo:
        return _ensure_pdf_path((corpus_root / "files" / source_repo / file_name).resolve())
    if file_name:
        return _ensure_pdf_path((corpus_root / "files" / file_name).resolve())

    doc_id = str(entry.get("doc_id") or "").strip() or "<unknown>"
    raise FileNotFoundError(
        f"Manifest entry {doc_id} has no relative_path/file_name/source_pdf_path"
    )

def _load_quality_gate_failures(summary: dict[str, Any]) -> list[str]:
    path_text = str(summary.get("quality_gate_artifact_path") or "").strip()
    if not path_text:
        return []
    path = Path(path_text)
    if not path.exists():
        return []

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    gate_results = payload.get("gate_results")
    if not isinstance(gate_results, list):
        return []

    failures: list[str] = []
    for item in gate_results:
        if not isinstance(item, dict):
            continue
        gate_name = str(item.get("gate_name") or "").strip()
        status = str(item.get("status") or "").strip().lower()
        if not gate_name or not status:
            continue
        if status in {"pass", "passed", "ok"}:
            continue
        failures.append(gate_name)

    deduped: list[str] = []
    seen: set[str] = set()
    for name in failures:
        if name in seen:
            continue
        seen.add(name)
        deduped.append(name)
    return deduped


def _derive_failure_labels(
    summary: dict[str, Any],
    *,
    require_cav: bool,
    require_quality_passed: bool,
    require_visual_similarity_min: float | None,
    require_text_similarity_min: float | None,
    require_pmr_score_min: float | None,
    require_pdf_ua_seed_ok: bool,
) -> list[str]:
    labels: set[str] = set()

    job_status = str(summary.get("job_status") or "").strip().lower()
    if job_status and job_status != "succeeded":
        labels.add(f"job_status:{job_status}")

    if bool(summary.get("attempt_budget_exhausted")):
        labels.add("attempt_budget_exhausted")

    if summary.get("error"):
        labels.add("attempt_exception")

    if not bool(summary.get("verify_ok")):
        labels.add("verify_not_ok")

    quality_status = str(summary.get("quality_gate_status") or "").strip().lower()
    if quality_status and quality_status != "passed":
        labels.add(f"quality_gate:{quality_status}")

    if summary.get("orchestrator_error"):
        labels.add("orchestrator_error")

    blocked_reason = (
        str(summary.get("orchestrator_authoring_blocked_reason") or "").strip().lower()
    )
    if blocked_reason:
        labels.add(f"orchestrator_blocked:{blocked_reason}")

    authoring_mode = str(summary.get("authoring_mode") or "").strip().lower()
    if authoring_mode and authoring_mode not in {
        "orchestrator_model",
        "librarian_model",
        "skip_fullbleed",
    }:
        labels.add(f"authoring_mode:{authoring_mode}")

    if require_cav and not bool(summary.get("cav_generated")):
        labels.add("missing_cav")

    if require_quality_passed and quality_status != "passed":
        labels.add("required_quality_not_passed")

    visual_similarity = _coerce_float(summary.get("visual_similarity"))
    if require_visual_similarity_min is not None and (
        visual_similarity is None or visual_similarity < require_visual_similarity_min
    ):
        labels.add("visual_similarity_below_threshold")

    text_similarity = _coerce_float(summary.get("text_similarity"))
    if require_text_similarity_min is not None and (
        text_similarity is None or text_similarity < require_text_similarity_min
    ):
        labels.add("text_similarity_below_threshold")

    pmr_score = _coerce_float(summary.get("pmr_score"))
    if require_pmr_score_min is not None and (
        pmr_score is None or pmr_score < require_pmr_score_min
    ):
        labels.add("pmr_score_below_threshold")

    if require_pdf_ua_seed_ok and not bool(summary.get("pdf_ua_seed_ok")):
        labels.add("pdf_ua_seed_not_ok")

    if not labels and job_status != "succeeded":
        labels.add("unclassified_failure")

    return sorted(labels)


def _matches_selection(
    *,
    entry: dict[str, Any],
    doc_ids: set[str],
    doc_types: set[str],
    repositories: set[str],
    scope_tiers: set[str],
    scanned_only: bool,
    unscanned_only: bool,
    min_pages: int | None,
    max_pages: int | None,
) -> bool:
    doc_id = str(entry.get("doc_id") or "").strip()
    doc_type = str(entry.get("doc_type") or "").strip().lower()
    source_repository = str(entry.get("source_repository") or "").strip().lower()
    scope_tier = str(entry.get("scope_tier") or "").strip().lower()

    if doc_ids and doc_id not in doc_ids:
        return False
    if doc_types and doc_type not in doc_types:
        return False
    if repositories and source_repository not in repositories:
        return False
    if scope_tiers and scope_tier not in scope_tiers:
        return False

    scanned = _coerce_bool(entry.get("scanned_likely"))
    if scanned_only and scanned is not True:
        return False
    if unscanned_only and scanned is not False:
        return False

    pages = _coerce_int(entry.get("pages"))
    if min_pages is not None and (pages is None or pages < min_pages):
        return False
    if max_pages is not None and (pages is None or pages > max_pages):
        return False

    return True


class Command(BaseCommand):
    help = (
        "Run or enqueue a manifest-driven corpus batch and emit aggregate "
        "failure reports for iteration loops."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--manifest",
            default=str(DEFAULT_MANIFEST_PATH),
            help="Path to corpus manifest (.json or .csv).",
        )
        parser.add_argument(
            "--corpus-root",
            default="",
            help="Corpus root directory. Defaults to manifest parent.",
        )
        parser.add_argument(
            "--report-out",
            default="",
            help="Path for JSON batch report output.",
        )
        parser.add_argument(
            "--report-csv-out",
            default="",
            help="Path for CSV per-document report output.",
        )
        parser.add_argument(
            "--enqueue-only",
            action="store_true",
            help="Queue jobs but do not run phase-0 execution.",
        )
        parser.add_argument(
            "--stop-on-error",
            action="store_true",
            help="Stop batch immediately on first per-document execution error.",
        )
        parser.add_argument("--queue", default="bulk")
        parser.add_argument("--priority", type=int, default=100)
        parser.add_argument("--limit", type=int, default=0)
        parser.add_argument("--offset", type=int, default=0)
        parser.add_argument(
            "--acceptance-profile",
            default="",
            choices=["", "sanity5", "mixed25", "authoring_sanity_3", "authoring_hardening_10", "overnight_hardening_25"],
            help="Named acceptance-harness profile to run against a diverse sample.",
        )
        parser.add_argument(
            "--acceptance-enforce",
            action="store_true",
            help="Exit non-zero when acceptance assertions fail.",
        )
        parser.add_argument("--doc-id", action="append", default=[])
        parser.add_argument("--doc-type", action="append", default=[])
        parser.add_argument("--source-repository", action="append", default=[])
        parser.add_argument("--scope-tier", action="append", default=[])
        parser.add_argument("--scanned-only", action="store_true")
        parser.add_argument("--unscanned-only", action="store_true")
        parser.add_argument("--min-pages", type=int, default=None)
        parser.add_argument("--max-pages", type=int, default=None)

        parser.add_argument(
            "--runner-binary",
            default="fullbleed",
            help="Fullbleed CLI executable name/path (default: fullbleed).",
        )
        parser.add_argument(
            "--skip-fullbleed",
            action="store_true",
            help="Skip Fullbleed invocation and mark attempts as succeeded for smoke testing.",
        )
        parser.add_argument(
            "--enforce-compliance",
            action="store_true",
            help="Fail analysis stage if fullbleed compliance reports ok=false.",
        )
        parser.add_argument(
            "--compliance-warn-needs-review",
            action="store_true",
            help="Route job to needs_review when compliance returns ok=false.",
        )
        parser.add_argument(
            "--enable-orchestrator",
            action="store_true",
            help="Enable model orchestrator planning task between analysis and verify.",
        )
        parser.add_argument(
            "--orchestrator-provider",
            default="codex-cli",
            help=(
                "Orchestrator provider: codex-cli (default), codex/openai aliases, "
                "or claude-cli/claude-api/claude-auto."
            ),
        )
        parser.add_argument(
            "--orchestrator-model",
            default="gpt-5.3-codex",
            help="Model alias/name for orchestration planning (default: gpt-5.3-codex).",
        )
        parser.add_argument(
            "--task-max-retries",
            type=int,
            default=2,
            help="Maximum retries per fullbleed task before marking attempt failed.",
        )
        parser.add_argument(
            "--task-backoff-seconds",
            type=float,
            default=1.0,
            help="Initial exponential backoff in seconds between task retries.",
        )
        parser.add_argument(
            "--task-backoff-multiplier",
            type=float,
            default=2.0,
            help="Exponential multiplier for task retry backoff.",
        )
        parser.add_argument(
            "--max-attempts",
            type=int,
            default=1,
            help="Maximum end-to-end attempts per document before stopping.",
        )
        parser.add_argument(
            "--require-cav",
            action="store_true",
            help="Require model-authored CAV inputs; otherwise retry until attempt budget is exhausted.",
        )
        parser.add_argument(
            "--require-quality-passed",
            action="store_true",
            help="Require quality_gate_status=passed; otherwise retry until attempt budget is exhausted.",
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
            "--require-pdf-ua-seed-ok",
            action="store_true",
            help="Require PDF/UA seed verification gate to return ok=true.",
        )
        parser.add_argument(
            "--verify-emit-jit",
            action="store_true",
            help="Emit verify JIT diagnostic output (off by default; enable for failures/debugging).",
        )
        parser.add_argument(
            "--early-stop-patience",
            type=int,
            default=0,
            help="Stop retries early after N consecutive attempts without parity score improvement (0 disables).",
        )
        parser.add_argument(
            "--early-stop-min-improvement",
            type=float,
            default=0.0,
            help="Minimum parity score improvement (0-100 scale) to reset early-stop patience.",
        )

    def handle(self, *args, **options):
        if options["scanned_only"] and options["unscanned_only"]:
            raise CommandError("--scanned-only and --unscanned-only cannot both be set")
        if options["limit"] < 0:
            raise CommandError("--limit must be >= 0")
        if options["offset"] < 0:
            raise CommandError("--offset must be >= 0")
        if options["min_pages"] is not None and options["min_pages"] < 0:
            raise CommandError("--min-pages must be >= 0")
        if options["max_pages"] is not None and options["max_pages"] < 0:
            raise CommandError("--max-pages must be >= 0")
        if (
            options["min_pages"] is not None
            and options["max_pages"] is not None
            and options["min_pages"] > options["max_pages"]
        ):
            raise CommandError("--min-pages cannot be greater than --max-pages")
        if options["task_max_retries"] < 0:
            raise CommandError("--task-max-retries must be >= 0")
        if options["task_backoff_seconds"] < 0:
            raise CommandError("--task-backoff-seconds must be >= 0")
        if options["task_backoff_multiplier"] < 1.0:
            raise CommandError("--task-backoff-multiplier must be >= 1.0")
        if options["max_attempts"] < 1:
            raise CommandError("--max-attempts must be >= 1")
        if options["early_stop_patience"] < 0:
            raise CommandError("--early-stop-patience must be >= 0")
        if options["early_stop_min_improvement"] < 0:
            raise CommandError("--early-stop-min-improvement must be >= 0")
        acceptance_profile = str(options.get("acceptance_profile") or "").strip().lower()
        if acceptance_profile and acceptance_profile not in ACCEPTANCE_PROFILE_TARGETS:
            raise CommandError(
                "--acceptance-profile must be one of: "
                "sanity5, mixed25, authoring_sanity_3, authoring_hardening_10, overnight_hardening_25"
            )

        visual_min = options.get("require_visual_similarity_min")
        if visual_min is not None and not (0.0 <= float(visual_min) <= 1.0):
            raise CommandError("--require-visual-similarity-min must be between 0.0 and 1.0")
        text_min = options.get("require_text_similarity_min")
        if text_min is not None and not (0.0 <= float(text_min) <= 1.0):
            raise CommandError("--require-text-similarity-min must be between 0.0 and 1.0")
        pmr_min = options.get("require_pmr_score_min")
        if pmr_min is not None and not (0.0 <= float(pmr_min) <= 100.0):
            raise CommandError("--require-pmr-score-min must be between 0.0 and 100.0")

        manifest_path = Path(str(options["manifest"])).expanduser().resolve()
        corpus_root_raw = str(options.get("corpus_root") or "").strip()
        if corpus_root_raw:
            corpus_root = Path(corpus_root_raw).expanduser().resolve()
        else:
            corpus_root = manifest_path.parent

        entries = _load_manifest_entries(manifest_path)

        doc_ids = {
            str(item).strip()
            for item in options.get("doc_id") or []
            if str(item).strip()
        }
        doc_types = {
            str(item).strip().lower()
            for item in options.get("doc_type") or []
            if str(item).strip()
        }
        repositories = {
            str(item).strip().lower()
            for item in options.get("source_repository") or []
            if str(item).strip()
        }
        scope_tiers = {
            str(item).strip().lower()
            for item in options.get("scope_tier") or []
            if str(item).strip()
        }

        selected_entries = [
            entry
            for entry in entries
            if _matches_selection(
                entry=entry,
                doc_ids=doc_ids,
                doc_types=doc_types,
                repositories=repositories,
                scope_tiers=scope_tiers,
                scanned_only=bool(options["scanned_only"]),
                unscanned_only=bool(options["unscanned_only"]),
                min_pages=options.get("min_pages"),
                max_pages=options.get("max_pages"),
            )
        ]

        offset = int(options["offset"])
        if offset:
            selected_entries = selected_entries[offset:]
        limit = int(options["limit"])
        acceptance_target_size = 0
        if acceptance_profile:
            acceptance_target_size = ACCEPTANCE_PROFILE_TARGETS[acceptance_profile]
            if limit > 0:
                acceptance_target_size = min(acceptance_target_size, limit)
            selected_entries = _select_acceptance_profile_entries(
                selected_entries,
                profile=acceptance_profile,
                target_size=acceptance_target_size,
            )
        elif limit:
            selected_entries = selected_entries[:limit]

        if not selected_entries:
            raise CommandError("Selection produced zero documents.")

        stamp = _utc_stamp()
        batch_id = f"batch_{stamp}"
        report_root = Path(settings.BASE_DIR) / "runtime" / "batch_reports"
        report_root.mkdir(parents=True, exist_ok=True)

        report_out_raw = str(options.get("report_out") or "").strip()
        if report_out_raw:
            report_out = Path(report_out_raw).expanduser().resolve()
        else:
            report_out = report_root / f"{batch_id}.json"
        report_out.parent.mkdir(parents=True, exist_ok=True)

        csv_out_raw = str(options.get("report_csv_out") or "").strip()
        if csv_out_raw:
            report_csv_out = Path(csv_out_raw).expanduser().resolve()
        else:
            report_csv_out = report_out.with_suffix(".csv")
        report_csv_out.parent.mkdir(parents=True, exist_ok=True)

        artifact_store = get_default_artifact_store()

        status_counts: Counter[str] = Counter()
        failure_counts: Counter[str] = Counter()
        quality_gate_fail_counts: Counter[str] = Counter()
        acceptance_failure_counts: Counter[str] = Counter()
        failure_examples: dict[str, list[str]] = {}
        gate_examples: dict[str, list[str]] = {}
        acceptance_examples: dict[str, list[str]] = {}

        run_started_monotonic = time.monotonic()
        run_started_utc = _utc_iso_now()
        documents: list[dict[str, Any]] = []

        enqueue_only = bool(options["enqueue_only"])

        for index, entry in enumerate(selected_entries, start=1):
            doc_id = str(entry.get("doc_id") or "").strip() or f"INDEX_{index:04d}"
            source_repository = str(entry.get("source_repository") or "").strip()
            doc_type = str(entry.get("doc_type") or "").strip()
            scope_tier = str(entry.get("scope_tier") or "").strip()

            try:
                source_path = _resolve_source_pdf(entry=entry, corpus_root=corpus_root)
                source_sha = file_sha256(source_path)
            except Exception as exc:
                summary = {
                    "job_id": None,
                    "job_status": "source_missing",
                    "verify_ok": False,
                    "quality_gate_status": None,
                    "error": str(exc),
                    "attempt_budget_exhausted": False,
                    "attempts_executed": 0,
                }
                failure_labels = ["source_missing"]
                gate_failures: list[str] = []
                status_key = "source_missing"
                source_path = None
                duration_seconds = 0.0
                if options["stop_on_error"]:
                    raise CommandError(
                        f"Batch aborted on {doc_id}: {exc}"
                    ) from exc
            else:
                job = enqueue_job(
                    source_uri=source_path.as_uri(),
                    source_sha256=source_sha,
                    priority=options["priority"],
                    queue=options["queue"],
                    metadata={
                        "launcher": "manage.py run_corpus_batch",
                        "batch_id": batch_id,
                        "doc_id": doc_id,
                    },
                )

                doc_started_monotonic = time.monotonic()
                if enqueue_only:
                    summary = {
                        "job_id": str(job.id),
                        "job_status": "queued",
                        "verify_ok": None,
                        "quality_gate_status": None,
                        "attempt_budget_exhausted": False,
                        "attempts_executed": 0,
                    }
                else:
                    try:
                        summary = execute_phase0_with_attempt_budget(
                            job=job,
                            source_path=source_path,
                            runner_binary=options["runner_binary"],
                            artifact_store=artifact_store,
                            skip_fullbleed=bool(options["skip_fullbleed"]),
                            enforce_compliance=bool(options["enforce_compliance"]),
                            compliance_warn_needs_review=bool(
                                options["compliance_warn_needs_review"]
                            ),
                            enable_orchestrator=bool(options["enable_orchestrator"]),
                            orchestrator_provider=str(
                                options["orchestrator_provider"]
                            )
                            .strip()
                            .lower(),
                            orchestrator_model=str(options["orchestrator_model"]).strip(),
                            max_retries=options["task_max_retries"],
                            backoff_seconds=options["task_backoff_seconds"],
                            backoff_multiplier=options["task_backoff_multiplier"],
                            max_attempts=options["max_attempts"],
                            require_cav=bool(options["require_cav"]),
                            require_quality_passed=bool(options["require_quality_passed"]),
                            require_visual_similarity_min=visual_min,
                            require_text_similarity_min=text_min,
                            require_pmr_score_min=pmr_min,
                            require_pdf_ua_seed_ok=bool(options["require_pdf_ua_seed_ok"]),
                            verify_emit_jit=bool(options["verify_emit_jit"]),
                            early_stop_patience=options["early_stop_patience"],
                            early_stop_min_improvement=options[
                                "early_stop_min_improvement"
                            ],
                        )
                    except Exception as exc:
                        latest_attempt = job.attempts.order_by("-created_at").first()
                        if latest_attempt is not None and latest_attempt.status == "running":
                            mark_attempt_failed(job, latest_attempt, message=str(exc))
                        summary = {
                            "job_id": str(job.id),
                            "job_status": "failed",
                            "verify_ok": False,
                            "quality_gate_status": None,
                            "error": str(exc),
                            "attempt_budget_exhausted": False,
                            "attempts_executed": 0,
                        }
                        if options["stop_on_error"]:
                            raise CommandError(
                                f"Batch aborted on {doc_id}: {exc}"
                            ) from exc

                duration_seconds = round(time.monotonic() - doc_started_monotonic, 3)
                failure_labels = []
                gate_failures = []
                if not enqueue_only:
                    failure_labels = _derive_failure_labels(
                        summary,
                        require_cav=bool(options["require_cav"]),
                        require_quality_passed=bool(options["require_quality_passed"]),
                        require_visual_similarity_min=visual_min,
                        require_text_similarity_min=text_min,
                        require_pmr_score_min=pmr_min,
                        require_pdf_ua_seed_ok=bool(options["require_pdf_ua_seed_ok"]),
                    )
                    gate_failures = _load_quality_gate_failures(summary)

                status_key = str(summary.get("job_status") or "unknown").strip().lower()

            status_counts[status_key] += 1
            artifact_paths = _collect_summary_artifact_paths(summary)
            if not enqueue_only and status_key not in {"succeeded", "ready"}:
                labels_for_count = failure_labels or ["unclassified_failure"]
                for label in labels_for_count:
                    failure_counts[label] += 1
                    examples = failure_examples.setdefault(label, [])
                    if doc_id not in examples and len(examples) < 5:
                        examples.append(doc_id)
                for gate_name in gate_failures:
                    quality_gate_fail_counts[gate_name] += 1
                    gate_doc_examples = gate_examples.setdefault(gate_name, [])
                    if doc_id not in gate_doc_examples and len(gate_doc_examples) < 5:
                        gate_doc_examples.append(doc_id)

            document_result = {
                "index": index,
                "doc_id": doc_id,
                "source_repository": source_repository,
                "doc_type": doc_type,
                "scope_tier": scope_tier,
                "source_pdf_path": str(source_path) if source_path is not None else None,
                "job_id": summary.get("job_id"),
                "job_status": summary.get("job_status"),
                "verify_ok": summary.get("verify_ok"),
                "quality_gate_status": summary.get("quality_gate_status"),
                "attempts_executed": summary.get("attempts_executed"),
                "attempt_budget_exhausted": summary.get("attempt_budget_exhausted"),
                "score_parity": summary.get("score_parity"),
                "visual_similarity": summary.get("visual_similarity"),
                "text_similarity": summary.get("text_similarity"),
                "pmr_score": summary.get("pmr_score"),
                "pdf_ua_seed_ok": summary.get("pdf_ua_seed_ok"),
                "cav_generated": summary.get("cav_generated"),
                "authoring_mode": summary.get("authoring_mode"),
                "orchestrator_ok": summary.get("orchestrator_ok"),
                "orchestrator_error": summary.get("orchestrator_error")
                or summary.get("error"),
                "orchestrator_authoring_blocked_reason": summary.get(
                    "orchestrator_authoring_blocked_reason"
                ),
                "job_blocked_reason": summary.get("job_blocked_reason"),
                "quality_gate_artifact_path": summary.get("quality_gate_artifact_path"),
                "output_pdf_path": summary.get("output_pdf_path"),
                "source_page_count": summary.get("source_page_count"),
                "output_page_count": summary.get("output_page_count"),
                "scaffold_job_report_path": summary.get("scaffold_job_report_path"),
                "authoring_report_py_artifact_path": summary.get(
                    "authoring_report_py_artifact_path"
                ),
                "authoring_report_run_artifact_path": summary.get(
                    "authoring_report_run_artifact_path"
                ),
                "artifact_path_count": len(artifact_paths),
                "artifact_path_samples": artifact_paths[:8],
                "failure_labels": failure_labels,
                "quality_gate_failures": gate_failures,
                "duration_seconds": duration_seconds,
            }
            acceptance_failure_labels = []
            if acceptance_profile:
                acceptance_failure_labels = _derive_acceptance_failure_labels(
                    document_result
                )
                for label in acceptance_failure_labels:
                    acceptance_failure_counts[label] += 1
                    examples = acceptance_examples.setdefault(label, [])
                    if doc_id not in examples and len(examples) < 5:
                        examples.append(doc_id)
            document_result["acceptance_failure_labels"] = acceptance_failure_labels
            documents.append(document_result)
            self.stdout.write(
                f"[{index}/{len(selected_entries)}] {doc_id} -> {status_key}"
            )

        elapsed_seconds = round(time.monotonic() - run_started_monotonic, 3)
        run_finished_utc = _utc_iso_now()

        known_statuses = {
            "queued",
            "running",
            "succeeded",
            "ready",
            "needs_review",
            "failed",
            "blocked",
            "source_missing",
        }
        other_status_count = sum(
            count for status, count in status_counts.items() if status not in known_statuses
        )
        processed = len(documents)
        succeeded = int(status_counts.get("succeeded", 0))
        ready = int(status_counts.get("ready", 0))
        passed_total = succeeded + ready

        totals = {
            "manifest_entries": len(entries),
            "selected_entries": len(selected_entries),
            "processed": processed,
            "enqueue_only": enqueue_only,
            "succeeded": succeeded,
            "ready": ready,
            "needs_review": int(status_counts.get("needs_review", 0)),
            "failed": int(status_counts.get("failed", 0)),
            "blocked": int(status_counts.get("blocked", 0)),
            "queued": int(status_counts.get("queued", 0)),
            "source_missing": int(status_counts.get("source_missing", 0)),
            "other_status": int(other_status_count),
            "failure_rate": (
                round((processed - passed_total) / processed, 6)
                if processed > 0 and not enqueue_only
                else 0.0
            ),
        }

        failure_groups = [
            {
                "label": label,
                "count": count,
                "example_doc_ids": failure_examples.get(label, []),
            }
            for label, count in failure_counts.most_common()
        ]
        quality_gate_failures = [
            {
                "gate_name": gate_name,
                "count": count,
                "example_doc_ids": gate_examples.get(gate_name, []),
            }
            for gate_name, count in quality_gate_fail_counts.most_common()
        ]
        acceptance_failures = [
            {
                "label": label,
                "count": count,
                "example_doc_ids": acceptance_examples.get(label, []),
            }
            for label, count in acceptance_failure_counts.most_common()
        ]
        acceptance_total_failures = int(sum(acceptance_failure_counts.values()))

        report_payload = {
            "schema": "org.the_librarian.batch_run_report.v1",
            "batch_id": batch_id,
            "started_at_utc": run_started_utc,
            "finished_at_utc": run_finished_utc,
            "elapsed_seconds": elapsed_seconds,
            "manifest_path": str(manifest_path),
            "corpus_root": str(corpus_root),
            "selection": {
                "doc_ids": sorted(doc_ids),
                "doc_types": sorted(doc_types),
                "source_repositories": sorted(repositories),
                "scope_tiers": sorted(scope_tiers),
                "scanned_only": bool(options["scanned_only"]),
                "unscanned_only": bool(options["unscanned_only"]),
                "min_pages": options.get("min_pages"),
                "max_pages": options.get("max_pages"),
                "offset": int(options["offset"]),
                "limit": int(options["limit"]),
                "acceptance_profile": acceptance_profile or None,
                "acceptance_profile_target": acceptance_target_size or None,
            },
            "runtime_options": {
                "queue": options["queue"],
                "priority": int(options["priority"]),
                "enqueue_only": enqueue_only,
                "runner_binary": options["runner_binary"],
                "skip_fullbleed": bool(options["skip_fullbleed"]),
                "enable_orchestrator": bool(options["enable_orchestrator"]),
                "orchestrator_provider": str(options["orchestrator_provider"]).strip().lower(),
                "orchestrator_model": str(options["orchestrator_model"]).strip(),
                "task_max_retries": int(options["task_max_retries"]),
                "task_backoff_seconds": float(options["task_backoff_seconds"]),
                "task_backoff_multiplier": float(options["task_backoff_multiplier"]),
                "max_attempts": int(options["max_attempts"]),
                "require_cav": bool(options["require_cav"]),
                "require_quality_passed": bool(options["require_quality_passed"]),
                "require_visual_similarity_min": visual_min,
                "require_text_similarity_min": text_min,
                "require_pmr_score_min": pmr_min,
                "require_pdf_ua_seed_ok": bool(options["require_pdf_ua_seed_ok"]),
                "verify_emit_jit": bool(options["verify_emit_jit"]),
                "early_stop_patience": int(options["early_stop_patience"]),
                "early_stop_min_improvement": float(
                    options["early_stop_min_improvement"]
                ),
                "acceptance_enforce": bool(options["acceptance_enforce"]),
            },
            "totals": totals,
            "status_counts": dict(sorted(status_counts.items())),
            "failure_groups": failure_groups,
            "quality_gate_failures": quality_gate_failures,
            "acceptance": {
                "enabled": bool(acceptance_profile),
                "profile": acceptance_profile or None,
                "description": _acceptance_profile_description(acceptance_profile),
                "selected_target": acceptance_target_size or None,
                "selected_count": len(selected_entries),
                "assertions_failed": acceptance_total_failures,
                "passed": acceptance_total_failures == 0,
                "failures": acceptance_failures,
            },
            "documents": documents,
        }

        report_out.write_text(
            json.dumps(report_payload, indent=2, ensure_ascii=True) + "\n",
            encoding="utf-8",
        )

        csv_headers = [
            "index",
            "doc_id",
            "source_repository",
            "doc_type",
            "scope_tier",
            "source_pdf_path",
            "job_id",
            "job_status",
            "verify_ok",
            "quality_gate_status",
            "attempts_executed",
            "attempt_budget_exhausted",
            "score_parity",
            "visual_similarity",
            "text_similarity",
            "pmr_score",
            "pdf_ua_seed_ok",
            "cav_generated",
            "authoring_mode",
            "orchestrator_ok",
            "orchestrator_error",
            "orchestrator_authoring_blocked_reason",
            "job_blocked_reason",
            "quality_gate_artifact_path",
            "quality_gate_failures",
            "failure_labels",
            "acceptance_failure_labels",
            "duration_seconds",
        ]
        with report_csv_out.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=csv_headers)
            writer.writeheader()
            for item in documents:
                row = dict(item)
                row["quality_gate_failures"] = ";".join(
                    str(name) for name in item.get("quality_gate_failures") or []
                )
                row["failure_labels"] = ";".join(
                    str(name) for name in item.get("failure_labels") or []
                )
                row["acceptance_failure_labels"] = ";".join(
                    str(name) for name in item.get("acceptance_failure_labels") or []
                )
                writer.writerow({key: row.get(key) for key in csv_headers})

        self.stdout.write(self.style.SUCCESS("Corpus batch run complete"))
        self.stdout.write(f"report_json={report_out}")
        self.stdout.write(f"report_csv={report_csv_out}")
        self.stdout.write(
            f"processed={processed} succeeded={succeeded} ready={ready} "
            f"failed={totals['failed']} needs_review={totals['needs_review']}"
        )
        if acceptance_profile:
            self.stdout.write(
                f"acceptance_profile={acceptance_profile} assertions_failed={acceptance_total_failures}"
            )
            if bool(options["acceptance_enforce"]) and acceptance_total_failures > 0:
                raise CommandError(
                    f"Acceptance profile {acceptance_profile} failed with {acceptance_total_failures} assertion(s)."
                )
