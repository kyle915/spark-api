from django.urls import path

from .brand_kit_studio import (
    brand_kit_studio_ideal_setup_view,
    brand_kit_studio_pitch_cover_view,
    brand_kit_studio_revert_sku_packshot_view,
    brand_kit_studio_shelf_concept_view,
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
        "sku-packshot/revert",
        brand_kit_studio_revert_sku_packshot_view,
        name="brand-kit-studio-sku-packshot-revert",
    ),
    path(
        "ideal-setup",
        brand_kit_studio_ideal_setup_view,
        name="brand-kit-studio-ideal-setup",
    ),
    path(
        "pitch-cover",
        brand_kit_studio_pitch_cover_view,
        name="brand-kit-studio-pitch-cover",
    ),
    path(
        "shelf-concept",
        brand_kit_studio_shelf_concept_view,
        name="brand-kit-studio-shelf-concept",
    ),
]
