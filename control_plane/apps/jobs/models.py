import uuid

from django.conf import settings
from django.db import models


class JobStatus(models.TextChoices):
    QUEUED = "queued", "Queued"
    RUNNING = "running", "Running"
    BLOCKED = "blocked", "Blocked"
    NEEDS_REVIEW = "needs_review", "Needs Review"
    SUCCEEDED = "succeeded", "Succeeded"
    READY = "ready", "Ready"
    FAILED = "failed", "Failed"
    CANCELED = "canceled", "Canceled"


class AttemptStatus(models.TextChoices):
    RUNNING = "running", "Running"
    SUCCEEDED = "succeeded", "Succeeded"
    FAILED = "failed", "Failed"
    NEEDS_REVIEW = "needs_review", "Needs Review"
    CANCELED = "canceled", "Canceled"


class StageName(models.TextChoices):
    INGEST = "ingest", "Ingest"
    ANALYSIS = "analysis", "Analysis"
    TRANSCRIPTION = "transcription", "Transcription"
    COMPOSE = "compose", "Compose"
    RENDER = "render", "Render"
    VERIFY = "verify", "Verify"
    PARITY = "parity", "Parity"
    REVIEW = "review", "Review"
    PUBLISH = "publish", "Publish"
    ORCHESTRATION = "orchestration", "Orchestration"


class TaskStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    SUCCEEDED = "succeeded", "Succeeded"
    FAILED = "failed", "Failed"
    RETRYING = "retrying", "Retrying"
    SKIPPED = "skipped", "Skipped"


class SeverityLevel(models.TextChoices):
    BLOCKER = "blocker", "Blocker"
    MAJOR = "major", "Major"
    MINOR = "minor", "Minor"
    INFO = "info", "Info"


class JobPolicy(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=128)
    version = models.CharField(max_length=32, default="1.0.0")
    is_active = models.BooleanField(default=True)
    config = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["name", "version"], name="uq_job_policy_name_version"
            )
        ]
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.name}@{self.version}"


class Job(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    external_id = models.CharField(max_length=128, blank=True, null=True)
    source_uri = models.TextField()
    source_sha256 = models.CharField(max_length=64, blank=True)
    status = models.CharField(
        max_length=24, choices=JobStatus.choices, default=JobStatus.QUEUED
    )
    next_stage = models.CharField(
        max_length=24, choices=StageName.choices, default=StageName.INGEST
    )
    blocked_reason = models.TextField(blank=True)
    priority = models.IntegerField(default=100)
    queue = models.CharField(max_length=64, default="default")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_jobs",
    )
    policy = models.ForeignKey(
        JobPolicy, on_delete=models.SET_NULL, null=True, blank=True, related_name="jobs"
    )
    current_attempt = models.ForeignKey(
        "Attempt",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    best_attempt = models.ForeignKey(
        "Attempt",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["status", "queue", "priority"]),
            models.Index(fields=["status", "next_stage"]),
            models.Index(fields=["created_at"]),
            models.Index(fields=["external_id"]),
        ]
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Job<{self.id}>[{self.status}]"


class Attempt(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="attempts")
    attempt_number = models.PositiveIntegerField(default=1)
    status = models.CharField(
        max_length=24, choices=AttemptStatus.choices, default=AttemptStatus.RUNNING
    )
    stage = models.CharField(
        max_length=24, choices=StageName.choices, default=StageName.INGEST
    )
    score_total = models.FloatField(null=True, blank=True)
    score_parity = models.FloatField(null=True, blank=True)
    score_a11y = models.FloatField(null=True, blank=True)
    model_set_id = models.CharField(max_length=128, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    compute_ms = models.BigIntegerField(default=0)
    llm_tokens_in = models.BigIntegerField(default=0)
    llm_tokens_out = models.BigIntegerField(default=0)
    cost_estimate = models.DecimalField(
        max_digits=12, decimal_places=4, null=True, blank=True
    )
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["job", "attempt_number"], name="uq_attempt_job_number"
            )
        ]
        indexes = [
            models.Index(fields=["job", "attempt_number"]),
            models.Index(fields=["status", "stage"]),
        ]
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Attempt<{self.id}> #{self.attempt_number} [{self.status}]"


class Task(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name="tasks")
    name = models.CharField(max_length=128)
    idempotency_key = models.CharField(max_length=191, blank=True)
    stage = models.CharField(max_length=24, choices=StageName.choices)
    status = models.CharField(
        max_length=24, choices=TaskStatus.choices, default=TaskStatus.PENDING
    )
    retry_count = models.PositiveIntegerField(default=0)
    max_retries = models.PositiveIntegerField(default=0)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    worker_id = models.CharField(max_length=128, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=64, blank=True)
    error_message = models.TextField(blank=True)
    metrics = models.JSONField(default=dict, blank=True)
    result_payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["attempt", "idempotency_key"],
                condition=models.Q(idempotency_key__gt=""),
                name="uq_task_attempt_idempotency_key",
            )
        ]
        indexes = [
            models.Index(fields=["attempt", "stage", "status"]),
            models.Index(fields=["status", "created_at"]),
            models.Index(fields=["attempt", "idempotency_key"]),
        ]
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Task<{self.id}> {self.name} [{self.status}]"


class Artifact(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    attempt = models.ForeignKey(
        Attempt, on_delete=models.CASCADE, related_name="artifacts"
    )
    kind = models.CharField(max_length=48)
    stage = models.CharField(max_length=24, choices=StageName.choices)
    path = models.TextField()
    sha256 = models.CharField(max_length=64)
    bytes = models.BigIntegerField(default=0)
    mime = models.CharField(max_length=127, blank=True)
    schema_id = models.CharField(max_length=128, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["attempt", "path"], name="uq_artifact_attempt_path"
            )
        ]
        indexes = [
            models.Index(fields=["attempt", "stage", "kind"]),
            models.Index(fields=["sha256"]),
        ]
        ordering = ["created_at"]

    def __str__(self) -> str:
        return f"Artifact<{self.id}> {self.kind}:{self.path}"


class Issue(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    attempt = models.ForeignKey(
        Attempt, on_delete=models.CASCADE, related_name="issues"
    )
    issue_type = models.CharField(max_length=64)
    severity = models.CharField(max_length=16, choices=SeverityLevel.choices)
    location = models.JSONField(default=dict, blank=True)
    message = models.TextField()
    rule_id = models.CharField(max_length=128, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["attempt", "severity"]),
            models.Index(fields=["issue_type", "severity"]),
        ]
        ordering = ["created_at"]

    def __str__(self) -> str:
        return f"Issue<{self.id}> {self.issue_type}:{self.severity}"


class AuditEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event_ts = models.DateTimeField(auto_now_add=True)
    event_name = models.CharField(max_length=128)
    actor = models.CharField(max_length=128, blank=True)
    job = models.ForeignKey(
        Job, on_delete=models.CASCADE, related_name="events", null=True, blank=True
    )
    attempt = models.ForeignKey(
        Attempt,
        on_delete=models.CASCADE,
        related_name="events",
        null=True,
        blank=True,
    )
    task = models.ForeignKey(
        Task, on_delete=models.CASCADE, related_name="events", null=True, blank=True
    )
    status = models.CharField(max_length=24, blank=True)
    severity = models.CharField(max_length=16, blank=True)
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["event_ts"]),
            models.Index(fields=["event_name", "status"]),
            models.Index(fields=["job", "attempt"]),
        ]
        ordering = ["-event_ts"]

    def __str__(self) -> str:
        return f"AuditEvent<{self.id}> {self.event_name}"

# Create your models here.
