from __future__ import annotations

import json
import time

from django.core.management.base import BaseCommand, CommandError
from django.db.utils import OperationalError

from apps.jobs.models import AttemptStatus, JobStatus
from apps.jobs.services import (
    claim_next_queued_job,
    execute_phase0_with_attempt_budget,
    get_default_artifact_store,
    mark_attempt_failed,
    mark_job_failed,
    resolve_local_source_path,
)


def parse_queue_weights(raw: str) -> list[tuple[str, int]]:
    """
    Parse queue weight spec:
    "high:3,default:1,bulk:1" -> [("high", 3), ("default", 1), ("bulk", 1)]
    """
    entries = [part.strip() for part in (raw or "").split(",") if part.strip()]
    if not entries:
        raise CommandError("--queues must include at least one queue:weight entry")

    result: list[tuple[str, int]] = []
    for entry in entries:
        if ":" not in entry:
            raise CommandError(
                f"Invalid queue weight entry {entry!r}; expected format queue:weight"
            )
        queue, weight_text = entry.split(":", 1)
        queue = queue.strip()
        if not queue:
            raise CommandError(f"Invalid queue name in entry {entry!r}")
        try:
            weight = int(weight_text.strip())
        except ValueError as exc:
            raise CommandError(
                f"Invalid weight {weight_text!r} for queue {queue!r}; must be integer"
            ) from exc
        if weight <= 0:
            raise CommandError(
                f"Invalid weight {weight!r} for queue {queue!r}; must be > 0"
            )
        result.append((queue, weight))
    return result


def build_weighted_schedule(queue_weights: list[tuple[str, int]]) -> list[str]:
    schedule: list[str] = []
    for queue, weight in queue_weights:
        schedule.extend([queue] * weight)
    return schedule


class Command(BaseCommand):
    help = (
        "Run weighted multi-queue dispatcher for phase-0 execution "
        "(ingest -> analysis -> verify)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--queues",
            default="high:3,default:1,bulk:1",
            help="Weighted queue spec (e.g. high:3,default:1,bulk:1).",
        )
        parser.add_argument(
            "--once",
            action="store_true",
            help="Claim and process at most one job, then exit.",
        )
        parser.add_argument(
            "--max-jobs",
            type=int,
            default=0,
            help="Maximum jobs to process before exit (0 means unlimited).",
        )
        parser.add_argument(
            "--poll-seconds",
            type=float,
            default=2.0,
            help="Polling interval when no queued job is found.",
        )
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
            help="Maximum end-to-end attempts per claimed job before stopping.",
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
            default=None,
            help="Require visual similarity metric >= threshold (0.0-1.0).",
        )
        parser.add_argument(
            "--require-text-similarity-min",
            type=float,
            default=None,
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
        if options["max_jobs"] < 0:
            raise CommandError("--max-jobs must be >= 0")
        if options["poll_seconds"] < 0:
            raise CommandError("--poll-seconds must be >= 0")
        if options["task_max_retries"] < 0:
            raise CommandError("--task-max-retries must be >= 0")
        if options["task_backoff_seconds"] < 0:
            raise CommandError("--task-backoff-seconds must be >= 0")
        if options["task_backoff_multiplier"] < 1.0:
            raise CommandError("--task-backoff-multiplier must be >= 1.0")
        if options["max_attempts"] < 1:
            raise CommandError("--max-attempts must be >= 1")
        visual_min = options.get("require_visual_similarity_min")
        if visual_min is not None and not (0.0 <= float(visual_min) <= 1.0):
            raise CommandError("--require-visual-similarity-min must be between 0.0 and 1.0")
        text_min = options.get("require_text_similarity_min")
        if text_min is not None and not (0.0 <= float(text_min) <= 1.0):
            raise CommandError("--require-text-similarity-min must be between 0.0 and 1.0")
        pmr_min = options.get("require_pmr_score_min")
        if pmr_min is not None and not (0.0 <= float(pmr_min) <= 100.0):
            raise CommandError("--require-pmr-score-min must be between 0.0 and 100.0")
        if options["early_stop_patience"] < 0:
            raise CommandError("--early-stop-patience must be >= 0")
        if options["early_stop_min_improvement"] < 0:
            raise CommandError("--early-stop-min-improvement must be >= 0")

        queue_weights = parse_queue_weights(options["queues"])
        schedule = build_weighted_schedule(queue_weights)
        artifact_store = get_default_artifact_store()
        processed = 0
        failed = 0
        cursor = 0
        lock_contention = 0

        while True:
            if options["once"] and processed >= 1:
                break
            if options["max_jobs"] and processed >= options["max_jobs"]:
                break

            job = None
            selected_queue = ""
            for _ in range(len(schedule)):
                queue_name = schedule[cursor % len(schedule)]
                cursor += 1
                try:
                    candidate = claim_next_queued_job(queue=queue_name)
                except OperationalError as exc:
                    if "database is locked" in str(exc).lower():
                        lock_contention += 1
                        self.stderr.write(
                            self.style.WARNING(
                                "dispatcher queue claim transient lock contention; "
                                f"queue={queue_name} "
                                f"lock_contention={lock_contention}"
                            )
                        )
                        candidate = None
                    else:
                        raise
                if candidate is not None:
                    job = candidate
                    selected_queue = queue_name
                    break

            if job is None:
                if options["once"]:
                    break
                if options["max_jobs"] and processed >= options["max_jobs"]:
                    break
                time.sleep(float(options["poll_seconds"]))
                continue

            self.stdout.write(f"claimed job {job.id} on queue {selected_queue}")
            processed += 1
            try:
                summary = execute_phase0_with_attempt_budget(
                    job=job,
                    source_path=resolve_local_source_path(job.source_uri),
                    runner_binary=options["runner_binary"],
                    artifact_store=artifact_store,
                    skip_fullbleed=bool(options["skip_fullbleed"]),
                    enforce_compliance=bool(options["enforce_compliance"]),
                    compliance_warn_needs_review=bool(
                        options["compliance_warn_needs_review"]
                    ),
                    enable_orchestrator=bool(options["enable_orchestrator"]),
                    orchestrator_provider=str(options["orchestrator_provider"]).strip().lower(),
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
                    early_stop_min_improvement=options["early_stop_min_improvement"],
                )
                self.stdout.write(json.dumps(summary, indent=2))
            except Exception as exc:
                failed += 1
                attempt = job.attempts.order_by("-created_at").first()
                if attempt is not None and attempt.status == AttemptStatus.RUNNING:
                    mark_attempt_failed(job, attempt, message=str(exc))
                elif job.status not in {JobStatus.BLOCKED, JobStatus.FAILED}:
                    mark_job_failed(job=job, message=str(exc))
                self.stderr.write(self.style.ERROR(f"job {job.id} failed: {exc}"))

        self.stdout.write(
            self.style.SUCCESS(
                "dispatcher exit "
                f"queues={options['queues']} "
                f"processed={processed} failed={failed} "
                f"lock_contention={lock_contention}"
            )
        )
