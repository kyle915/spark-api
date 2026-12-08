"""Public (code-gated) academy URLs.

Mounted under the ``/api/public/`` prefix in ``config/urls.py`` — the same
group as request approval, receipts, recap reports and web check-in. No JWT;
the code in the path is the only credential.

* GET  /api/public/training/<code>                    → full shareable BA Brand Hub
* POST /api/public/training/<code>/question           → pre-shift AI Brand Coach Q&A
* POST /api/public/training/<code>/status             → BA certification & credential status
* POST /api/public/training/<code>/quiz-submit        → grade readiness check + issue cert
* POST /api/public/training/<code>/credentials/upload → upload compliance credential
"""
from django.urls import path

from academy import training_views

urlpatterns = [
    path(
        "training/<str:code>",
        training_views.public_training_hub,
        name="academy.public_training_hub",
    ),
    path(
        "training/<str:code>/question",
        training_views.public_training_question,
        name="academy.public_training_question",
    ),
    path(
        "training/<str:code>/status",
        training_views.public_training_status,
        name="academy.public_training_status",
    ),
    path(
        "training/<str:code>/quiz-submit",
        training_views.public_training_quiz_submit,
        name="academy.public_training_quiz_submit",
    ),
    path(
        "training/<str:code>/credentials/upload",
        training_views.public_training_credential_upload,
        name="academy.public_training_credential_upload",
    ),
    path(
        "training/<str:code>/realtime-token",
        training_views.public_training_realtime_token,
        name="academy.public_training_realtime_token",
    ),
]
