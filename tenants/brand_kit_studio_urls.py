from django.urls import path

from .brand_kit_studio import (
    brand_kit_studio_ideal_setup_view,
    brand_kit_studio_sku_packshot_view,
    brand_kit_studio_status_view,
)

urlpatterns = [
    path("status", brand_kit_studio_status_view, name="brand-kit-studio-status"),
    path(
        "sku-packshot",
        brand_kit_studio_sku_packshot_view,
        name="brand-kit-studio-sku-packshot",
    ),
    path(
        "ideal-setup",
        brand_kit_studio_ideal_setup_view,
        name="brand-kit-studio-ideal-setup",
    ),
]
