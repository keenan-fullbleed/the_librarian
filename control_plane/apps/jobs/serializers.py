from rest_framework import serializers

from .models import Artifact, Attempt, Issue, Job, JobPolicy, Task


class JobPolicySerializer(serializers.ModelSerializer):
    class Meta:
        model = JobPolicy
        fields = ("id", "name", "version", "is_active", "config", "created_at")


class ArtifactSerializer(serializers.ModelSerializer):
    class Meta:
        model = Artifact
        fields = (
            "id",
            "kind",
            "stage",
            "path",
            "sha256",
            "bytes",
            "mime",
            "schema_id",
            "metadata",
            "created_at",
        )


class IssueSerializer(serializers.ModelSerializer):
    class Meta:
        model = Issue
        fields = (
            "id",
            "issue_type",
            "severity",
            "location",
            "message",
            "rule_id",
            "metadata",
            "created_at",
        )


class TaskSerializer(serializers.ModelSerializer):
    class Meta:
        model = Task
        fields = (
            "id",
            "name",
            "stage",
            "status",
            "idempotency_key",
            "retry_count",
            "max_retries",
            "next_retry_at",
            "worker_id",
            "started_at",
            "ended_at",
            "error_code",
            "error_message",
            "metrics",
            "result_payload",
            "created_at",
            "updated_at",
        )


class AttemptSerializer(serializers.ModelSerializer):
    tasks = TaskSerializer(many=True, read_only=True)
    artifacts = ArtifactSerializer(many=True, read_only=True)
    issues = IssueSerializer(many=True, read_only=True)

    class Meta:
        model = Attempt
        fields = (
            "id",
            "attempt_number",
            "status",
            "stage",
            "score_total",
            "score_parity",
            "score_a11y",
            "model_set_id",
            "started_at",
            "ended_at",
            "compute_ms",
            "llm_tokens_in",
            "llm_tokens_out",
            "cost_estimate",
            "metadata",
            "created_at",
            "tasks",
            "artifacts",
            "issues",
        )


class JobListSerializer(serializers.ModelSerializer):
    policy_name = serializers.CharField(source="policy.name", read_only=True)

    class Meta:
        model = Job
        fields = (
            "id",
            "external_id",
            "source_uri",
            "status",
            "next_stage",
            "blocked_reason",
            "priority",
            "queue",
            "policy",
            "policy_name",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "created_at", "updated_at")


class JobCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Job
        fields = (
            "id",
            "external_id",
            "source_uri",
            "source_sha256",
            "priority",
            "queue",
            "policy",
            "metadata",
            "status",
            "next_stage",
            "blocked_reason",
            "created_at",
        )
        read_only_fields = ("id", "status", "next_stage", "blocked_reason", "created_at")

    def create(self, validated_data):
        return Job.objects.create(
            status="queued",
            next_stage="ingest",
            blocked_reason="",
            **validated_data,
        )


class JobDetailSerializer(serializers.ModelSerializer):
    policy = JobPolicySerializer(read_only=True)
    attempts = AttemptSerializer(many=True, read_only=True)

    class Meta:
        model = Job
        fields = (
            "id",
            "external_id",
            "source_uri",
            "source_sha256",
            "status",
            "next_stage",
            "blocked_reason",
            "priority",
            "queue",
            "metadata",
            "policy",
            "current_attempt",
            "best_attempt",
            "created_at",
            "updated_at",
            "attempts",
        )
