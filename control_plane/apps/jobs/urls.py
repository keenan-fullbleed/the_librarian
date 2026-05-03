from django.urls import path

from . import views


urlpatterns = [
    path("api/jobs", views.JobListCreateAPIView.as_view(), name="api-jobs-list-create"),
    path("api/jobs/<uuid:id>", views.JobDetailAPIView.as_view(), name="api-jobs-detail"),
    path("api/jobs/<uuid:id>/resume", views.JobResumeAPIView.as_view(), name="api-jobs-resume"),
    path("api/jobs/<uuid:id>/review/start", views.JobReviewStartAPIView.as_view(), name="api-jobs-review-start"),
    path("api/jobs/<uuid:id>/review/submit", views.JobReviewSubmitAPIView.as_view(), name="api-jobs-review-submit"),
    path("api/artifacts/<uuid:id>/download", views.ArtifactDownloadAPIView.as_view(), name="api-artifacts-download"),
    path("", views.queue_view, name="queue"),
    path("jobs/enqueue", views.enqueue_job_view, name="job-enqueue"),
    path("jobs/fresh-start", views.pipeline_fresh_start_view, name="pipeline-fresh-start"),
    path("jobs/engine-feedback", views.engine_feedback_view, name="engine-feedback"),
    path("jobs/engine-feedback/clear", views.engine_feedback_clear_view, name="engine-feedback-clear"),
    path(
        "jobs/engine-feedback/export/<str:fmt>",
        views.engine_feedback_export_view,
        name="engine-feedback-export",
    ),
    path("jobs/librarian/start", views.librarian_start_view, name="librarian-start"),
    path("jobs/librarian/stop", views.librarian_stop_view, name="librarian-stop"),
    path("jobs/librarian/status", views.librarian_status_view, name="librarian-status"),
    path("jobs/<uuid:job_id>/actions/<str:action>", views.job_action_view, name="job-action"),
    path("jobs/<uuid:job_id>", views.job_detail_view, name="job-detail"),
]
