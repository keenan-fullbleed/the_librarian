from django.contrib import admin

from .models import (
    Artifact,
    Attempt,
    AuditEvent,
    Issue,
    Job,
    JobPolicy,
    Task,
)


@admin.register(JobPolicy)
class JobPolicyAdmin(admin.ModelAdmin):
    list_display = ("name", "version", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "version")


@admin.register(Job)
class JobAdmin(admin.ModelAdmin):
    list_display = ("id", "status", "queue", "priority", "created_at")
    list_filter = ("status", "queue")
    search_fields = ("id", "external_id", "source_uri")
    readonly_fields = ("created_at", "updated_at")


@admin.register(Attempt)
class AttemptAdmin(admin.ModelAdmin):
    list_display = ("id", "job", "attempt_number", "stage", "status", "created_at")
    list_filter = ("status", "stage")
    search_fields = ("id", "job__id")


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    list_display = ("id", "attempt", "name", "stage", "status", "created_at")
    list_filter = ("status", "stage")
    search_fields = ("id", "name", "attempt__id")


@admin.register(Artifact)
class ArtifactAdmin(admin.ModelAdmin):
    list_display = ("id", "attempt", "kind", "stage", "bytes", "created_at")
    list_filter = ("kind", "stage")
    search_fields = ("id", "attempt__id", "path", "sha256")


@admin.register(Issue)
class IssueAdmin(admin.ModelAdmin):
    list_display = ("id", "attempt", "issue_type", "severity", "created_at")
    list_filter = ("issue_type", "severity")
    search_fields = ("id", "attempt__id", "rule_id")


@admin.register(AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):
    list_display = ("id", "event_ts", "event_name", "status", "severity")
    list_filter = ("event_name", "status", "severity")
    search_fields = ("id", "event_name", "job__id", "attempt__id")

# Register your models here.
