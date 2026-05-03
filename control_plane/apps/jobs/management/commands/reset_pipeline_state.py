from __future__ import annotations

import json
import shutil
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from apps.jobs.models import (
    Artifact,
    Attempt,
    AuditEvent,
    Issue,
    Job,
    JobStatus,
    StageName,
    Task,
)
from apps.jobs.services import cleanup_attempt_runtime_artifacts


class Command(BaseCommand):
    help = (
        "Reset pipeline process state so selected jobs start from zero: "
        "delete attempts/tasks/artifacts/issues/audit events, reset job status/stage, "
        "and clear runtime outputs."
    )

    def add_arguments(self, parser):
        parser.add_argument("--queue", default="", help="Optional queue filter (default: all queues).")
        parser.add_argument(
            "--keep-librarian-memory",
            action="store_true",
            help="Do not clear runtime/librarian_memory.",
        )
        parser.add_argument(
            "--keep-engine-feedback",
            action="store_true",
            help="Preserve runtime/engine_feedback (default behavior).",
        )
        parser.add_argument(
            "--reset-engine-feedback",
            action="store_true",
            help="Also clear runtime/engine_feedback.",
        )
        parser.add_argument(
            "--yes",
            action="store_true",
            help="Confirm destructive reset.",
        )

    def handle(self, *args, **options):
        if not bool(options.get("yes")):
            raise CommandError("This command is destructive. Re-run with --yes to continue.")

        queue = str(options.get("queue") or "").strip()
        keep_librarian_memory = bool(options.get("keep_librarian_memory"))
        keep_engine_feedback = bool(options.get("keep_engine_feedback"))
        reset_engine_feedback = bool(options.get("reset_engine_feedback"))
        if keep_engine_feedback and reset_engine_feedback:
            raise CommandError(
                "--keep-engine-feedback and --reset-engine-feedback are mutually exclusive."
            )

        jobs_qs = Job.objects.all()
        if queue:
            jobs_qs = jobs_qs.filter(queue=queue)
        job_ids = list(jobs_qs.values_list("id", flat=True))

        attempt_qs = Attempt.objects.filter(job_id__in=job_ids)
        attempts = list(attempt_qs.select_related("job").order_by("job_id", "attempt_number"))
        task_qs = Task.objects.filter(attempt__job_id__in=job_ids)
        artifact_qs = Artifact.objects.filter(attempt__job_id__in=job_ids)
        issue_qs = Issue.objects.filter(attempt__job_id__in=job_ids)
        audit_qs = AuditEvent.objects.filter(
            Q(job_id__in=job_ids)
            | Q(attempt__job_id__in=job_ids)
            | Q(task__attempt__job_id__in=job_ids)
        )

        counts = {
            "jobs_selected": len(job_ids),
            "attempts_deleted": len(attempts),
            "tasks_deleted": int(task_qs.count()),
            "artifacts_deleted": int(artifact_qs.count()),
            "issues_deleted": int(issue_qs.count()),
            "audit_events_deleted": int(audit_qs.count()),
        }
        cleanup_stats = []
        for attempt in attempts:
            cleanup_stats.append(
                cleanup_attempt_runtime_artifacts(
                    job=attempt.job,
                    attempt=attempt,
                    include_job_local=True,
                )
            )

        with transaction.atomic():
            audit_qs.delete()
            attempt_qs.delete()
            counts["jobs_reset"] = int(
                jobs_qs.update(
                    status=JobStatus.QUEUED,
                    next_stage=StageName.INGEST,
                    blocked_reason="",
                    current_attempt=None,
                    best_attempt=None,
                    metadata={},
                )
            )

        runtime_root = Path(settings.BASE_DIR) / "runtime"
        runtime_targets = []
        if not queue:
            runtime_targets.extend(
                [
                    runtime_root / "batch_reports",
                    runtime_root / "librarian_runs",
                ]
            )
            if not keep_librarian_memory:
                runtime_targets.append(runtime_root / "librarian_memory")
        if reset_engine_feedback:
            runtime_targets.append(runtime_root / "engine_feedback")

        for job_id in job_ids:
            event_path = runtime_root / "events" / f"job_{job_id}.ndjson"
            if event_path.exists():
                try:
                    event_path.unlink()
                except PermissionError as exc:
                    raise CommandError(
                        "Could not clear runtime path due to file lock: "
                        f"{event_path}. Stop active worker/librarian/orchestrator processes and retry."
                    ) from exc

        job_runtime_targets: list[Path] = []
        scaffold_root = Path(settings.BASE_DIR) / "runtime" / "scaffold_library"
        for job_id in job_ids:
            job_id_text = str(job_id)
            job_runtime_targets.extend(
                [
                    runtime_root / "jobs" / f"job_{job_id_text}",
                    runtime_root / "artifacts" / "jobs" / job_id_text,
                    scaffold_root / "reports" / f"job_{job_id_text}",
                    scaffold_root / "job_inputs" / f"job_{job_id_text}",
                ]
            )

        job_runtime_deleted: list[str] = []
        for path in job_runtime_targets:
            if not path.exists():
                continue
            try:
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                job_runtime_deleted.append(str(path))
            except PermissionError as exc:
                raise CommandError(
                    "Could not clear runtime path due to file lock: "
                    f"{path}. Stop active worker/librarian/orchestrator processes and retry."
                ) from exc

        cleared_runtime_paths: list[str] = []
        for path in runtime_targets:
            if path.exists():
                try:
                    shutil.rmtree(path)
                except PermissionError as exc:
                    raise CommandError(
                        "Could not clear runtime path due to file lock: "
                        f"{path}. Stop active worker/librarian/orchestrator processes and retry."
                    ) from exc
            path.mkdir(parents=True, exist_ok=True)
            cleared_runtime_paths.append(str(path))

        result = {
            "schema": "org.the_librarian.pipeline_reset.v1",
            "queue": queue or None,
            "keep_librarian_memory": keep_librarian_memory,
            "keep_engine_feedback": keep_engine_feedback or not reset_engine_feedback,
            "reset_engine_feedback": reset_engine_feedback,
            "counts": counts,
            "attempt_cleanup": {
                "attempts_processed": len(cleanup_stats),
                "manifest_backed": sum(1 for item in cleanup_stats if item.get("used_manifest")),
                "deleted_path_count": sum(int(item.get("deleted_count") or 0) for item in cleanup_stats),
                "failed_path_count": sum(int(item.get("failed_count") or 0) for item in cleanup_stats),
            },
            "job_runtime_cleanup": {
                "deleted_path_count": len(job_runtime_deleted),
                "deleted_paths": job_runtime_deleted[:50],
            },
            "attempt_cleanup_samples": cleanup_stats[:10],
            "runtime_paths_cleared": cleared_runtime_paths,
        }
        self.stdout.write(self.style.SUCCESS("Pipeline state reset complete"))
        self.stdout.write(json.dumps(result, indent=2, ensure_ascii=True))
