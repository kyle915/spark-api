from django.urls import path

from .resend_webhooks import resend_webhook_view

urlpatterns = [
    path("resend", resend_webhook_view, name="resend-webhook"),
    path("resend/", resend_webhook_view, name="resend-webhook-slash"),
]
