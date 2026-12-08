from django.urls import path

from staffing.rescue import PublicRescueClaimView, PublicRescueDetailView

urlpatterns = [
    path(
        "rescue/<str:token>",
        PublicRescueDetailView.as_view(),
        name="public-noshow-rescue-detail",
    ),
    path(
        "rescue/<str:token>/claim",
        PublicRescueClaimView.as_view(),
        name="public-noshow-rescue-claim",
    ),
]
