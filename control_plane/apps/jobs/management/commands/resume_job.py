from __future__ import annotations

import json
import uuid

from django.core.management.base import BaseCommand, CommandError

from apps.jobs.models import Job
from apps.jobs.services import resume_job


class Command(BaseCommand):
    help = "Resume a failed/blocked/needs_review job by re-queueing from its checkpoint."

    def add_arguments(self, parser):
        parser.add_argument("--job-id", required=True, help="Job UUID to resume.")
        parser.add_argument(
            "--next-stage",
            default="",
            help="Optional explicit resume checkpoint (ingest|analysis|verify).",
        )

    def handle(self, *args, **options):
        try:
            job_id = uuid.UUID(str(options["job_id"]))
        except ValueError as exc:
            raise CommandError(f"Invalid --job-id: {options['job_id']!r}") from exc

        try:
            job = Job.objects.get(id=job_id)
        except Job.DoesNotExist as exc:
            raise CommandError(f"Job not found: {job_id}") from exc

        next_stage = options["next_stage"].strip() or None
        try:
            resumed = resume_job(job=job, next_stage=next_stage)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        payload = {
            "job_id": str(resumed.id),
            "status": resumed.status,
            "next_stage": resumed.next_stage,
            "blocked_reason": resumed.blocked_reason,
        }
        self.stdout.write(self.style.SUCCESS("Job resumed"))
        self.stdout.write(json.dumps(payload, indent=2))

