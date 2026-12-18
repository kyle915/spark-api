"""Real American Beer: Torch-style workspace setup + reversible client preview seed.

Configures ``Real American Beer`` (tenant slug ``real-american-beer``) to mirror
Torch's full executive dashboard and execution architecture without copying any
Torch-specific emails, THC SKUs, or Torch portal routing:

  1. Workspace metrics & Brand Kit:
     - ``insights_trend_series = "sales"`` (Consumers sampled + Units sold)
     - ``activation_mix_includes_walkups = True``
     - Blank-only Brand Kit defaults (website, target MSRP, BA product notes,
       4 shopper FAQs) so Client Onboarding reaches 4/4.
  2. Walk-up execution types & Torch-parity templates (``RAB-MTC9BD`` NEVER reminted):
     - Retail Sampling     -> Real American Beer-Retail Sampling (existing 16 fields
       preserved; augmented with Dry demo?, People engaged, Sample format,
       conditional 4oz pours served, competitor feedback, Email Data Collection).
     - Event Activation    -> Real American Beer-Event Activation
     - Guerilla Activation -> Real American Beer · Guerilla Recap
     - Product Seeding     -> Real American Beer · Product Seeding Recap
     - ``checkin_program_picker`` ("What's your execution type?") + per-program
       ``checkin_photo_buckets``.
  3. Reversible client-review preview dataset (unless ``--skip-demo``):
     - Runs inside ``suppress_outbound()`` (zero emails, SMS, push, Sheets, tasks).
     - Hydrates any existing dummy recap (e.g. ``TEST RECAP — Real American Beer...``)
       into a clean, approved, photo-backed Columbus retail activation.
     - Seeds multi-week approved Retail, Event, Guerilla, and Seeding activations
       with branded preview photos, ShelfReadings, FieldMarketingEvent plans +
       PlanRecapLink actuals, upcoming Requests/Events, an active ActivationPlan,
       annual TenantGoal, reviewed TenantWeeklySummary + TenantWeeklyNarration,
       published BrandInsight recommendations, and Voice Mention tags.
     - Every seeded row is tagged under ``rab-preview.walkup.spark`` so
       ``--purge-demo --apply`` cleanly removes all preview data while preserving
       the tenant, ``RAB-MTC9BD``, Brand Kit, templates, and real data.

Idempotent. DRY-RUN by default; pass ``--apply`` to write.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from PIL import Image, ImageDraw, ImageFont

from ambassadors import checkin_web
from ambassadors.models import Ambassador
from brand_insights.models import BrandInsight
from consumer_mentions.models import MentionThemeVocabulary, RecapMentionTag
from consumer_mentions.vocabulary import (
    POLARITY_COMPLAINT,
    POLARITY_PRAISE,
    POLARITY_REQUEST,
    SOURCE_DEFAULT,
    SOURCE_FEEDBACK,
)
from events.event_confirmations import (
    PRODUCT_CATEGORY_SEPARATOR,
    catalog_product_options,
)
from events.market import resolve_geo_for_address
from events.models import (
    ActivationPlan,
    Event,
    EventType,
    FieldMarketingEvent,
    Product,
    ProductType,
    Request,
    RequestProduct,
    RequestStatus,
    RequestType,
    Retailer,
    SchedulingStatus,
    TimeZone,
)
from recaps import plan_metrics as pm
from recaps.field_conditions import FIELD_CONDITIONS_KEY
from recaps.management.commands.setup_torch_event_activation import (
    ACTIVATION_BUCKETS,
    COMPETITOR_FIELD,
    EMAIL_FIELDS,
    EMAIL_SECTION,
    EVENT_KIND_OPTS,
    EVENT_LABEL,
    POURS_CONDITION,
    POURS_SERVED,
    POURS_SERVED_FIELD,
    PRODUCTS_SAMPLED,
    SAMPLE_FORMAT,
    SAMPLE_FORMAT_FIELD,
    SAMPLE_QTY_LAYOUT,
    TRAFFIC_OPTS,
    Field,
    _match_field_type,
)
from recaps.management.commands.setup_torch_execution_types import (
    DROP_OFF_LOCATIONS_FIELD,
    GUERILLA_BUCKETS,
    GUERILLA_LABEL,
    GUERILLA_SECTION_ORDER,
    GUERILLA_SPOT_OPTS,
    PICKER_TITLE,
    RETAIL_POURS_SERVED,
    RETAIL_SAMPLE_FORMAT_OPTS,
    SEEDING_BUCKETS,
    SEEDING_LABEL,
    SEEDING_SECTION_ORDER,
    SEEDING_SPEC,
)
from recaps.models import (
    CustomField,
    CustomFieldValue,
    CustomRecap,
    CustomRecapFile,
    CustomRecapFieldType,
    CustomRecapProductSample,
    CustomRecapSalePerformance,
    CustomRecapTemplate,
    FileRecapCategory,
    FileType,
    PlanRecapLink,
    RecapSection,
    ShelfReading,
)
from recaps.mutations import _stamp_recap_approval
from recaps.products_sampled import (
    PRODUCTS_SAMPLED_FIELD,
    products_sampled_options_for_tenant,
)
from recaps.report_cache import invalidate_tenant_reports
from tenants.models import (
    Role,
    Tenant,
    TenantGoal,
    TenantWeeklyNarration,
    TenantWeeklySummary,
    normalize_shopper_faqs,
)
from utils import gcs
from utils.outbound import suppress_outbound
from utils.tz import resolve_zoneinfo
from utils.utils import ROLE_ID

logger = logging.getLogger(__name__)
User = get_user_model()

DEFAULT_TENANT_SLUG = "real-american-beer"
BRAND_NAME = "Real American Beer"
RETAIL_LABEL = "Retail Sampling"

RETAIL_TEMPLATE_NAME = "Real American Beer-Retail Sampling"
EVENT_TEMPLATE_NAME = "Real American Beer-Event Activation"
GUERILLA_TEMPLATE_NAME = "Real American Beer · Guerilla Recap"
SEEDING_TEMPLATE_NAME = "Real American Beer · Product Seeding Recap"

RAB_STYLES_FIELD = "Which Real American Beer styles were sampled?"
RAB_STYLES_OPTS = ["RAB Light", "RAB Zero (Non-Alcoholic)"]

DRY_DEMO_FIELD: Field = (
    "Dry demo? (no product tasted)",
    "select",
    False,
    ["No", "Yes"],
    "",
)
PEOPLE_ENGAGED_RETAIL_FIELD: Field = (
    "People engaged",
    "number",
    False,
    [],
    "People you talked with about Real American Beer, tasted or not",
)

RETAIL_BUCKETS: list[dict] = [
    {"name": "Table Set Up"},
    {"name": "Product Display"},
    {
        "name": "Consumer Sampling Pictures",
        "helper": "please try to upload 8+",
        "min": 8,
    },
    {"name": "Product Receipt"},
]

RAB_PICKER_OPTIONS: list[tuple[str, str, str]] = [
    (
        RETAIL_LABEL,
        "Retail",
        "In-store sampling demos at liquor, grocery, and convenience stores.",
    ),
    (
        EVENT_LABEL,
        "Event",
        "Festivals, concerts, sporting and community events — one venue.",
    ),
    (
        GUERILLA_LABEL,
        "Guerilla",
        "Street-team sampling — sidewalks, parks, campuses, outside bars.",
    ),
    (
        SEEDING_LABEL,
        "Seeding",
        "Dropping product off at accounts — not a sampling shift.",
    ),
]

DEFAULT_SKUS: tuple[str, ...] = (
    "RAB Light – 12 Pack",
    "RAB Zero – 6 Pack",
)

BRAND_WEBSITE_DEFAULT = "https://therealamericanbeer.com"
TARGET_MSRP_DEFAULT = Decimal("13.99")
BA_PRODUCT_NOTES_DEFAULT = (
    "Real American Beer — crisp, cold-filtered American-style lager crafted for easy "
    "drinkability on game day and in-store trial.\n"
    "• RAB Light (12-Pack cans): 4.2% ABV, clean golden malt finish, low bitterness, "
    "built for light-lager drinkers comparing against Michelob Ultra, Miller Lite, and Coors Light.\n"
    "• RAB Zero (6-Pack cans): 0.0% ABV non-alcoholic American lager delivering crisp "
    "classic beer flavor for designated drivers and sober-curious shoppers.\n"
    "• Serve ice-cold (34–38°F). Always verify 21+ ID before sampling RAB Light, keep cans "
    "chilled in branded cooler/ice tub, and point shoppers directly to the cold box or endcap."
)
SHOPPER_FAQS_DEFAULT: list[dict[str, str]] = [
    {
        "question": "What is the ABV and style of Real American Beer Light?",
        "answer": (
            "RAB Light is a 4.2% ABV crisp American-style light lager brewed for a clean, "
            "refreshing finish with zero heavy aftertaste."
        ),
    },
    {
        "question": "Do you have a non-alcoholic option?",
        "answer": (
            "Yes — RAB Zero is our 0.0% ABV non-alcoholic lager in 6-pack cans with the "
            "same crisp lager taste for game days or weeknights."
        ),
    },
    {
        "question": "What pack sizes and price points are available?",
        "answer": (
            "RAB Light is stocked in 12-pack cans (around $13.99 MSRP) and RAB Zero in "
            "6-pack cans (around $10.99 MSRP), depending on retailer promotions."
        ),
    },
    {
        "question": "Where can shoppers buy Real American Beer?",
        "answer": (
            "Available at participating regional grocery, liquor, and convenience chains "
            "including Total Wine & More, Kroger, H-E-B, and Publix — check the store cold box."
        ),
    },
]

DEMO_DOMAIN = "rab-preview.walkup.spark"
SEEDER_EMAIL = f"seeder@{DEMO_DOMAIN}"
SOURCE_LABEL = "Preview sample data"
BLOB_STEM = "rab-preview-"
PREVIEW_TAG = "rab-preview"

_EVENT_SECTION_ORDER = {
    "Event Details": 0,
    "Consumer Engagement": 1,
    EMAIL_SECTION: 2,
    "Feedback & Account Notes": 3,
    PRODUCTS_SAMPLED: 4,
}


def _norm(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def _rab_engagement_fields() -> list[Field]:
    return [
        (
            "How many TOTAL consumers did you sample?",
            "number",
            True,
            [],
            "People who actually tasted Real American Beer (21+ for RAB Light)",
        ),
        (
            "People engaged",
            "number",
            True,
            [],
            "People you talked with about Real American Beer, tasted or not",
        ),
        (
            "How many consumers were trying Real American Beer for the first time?",
            "number",
            True,
            [],
            "",
        ),
        (
            "How many consumers that were engaged with knew about "
            "Real American Beer product/brand?",
            "number",
            True,
            [],
            "",
        ),
        (
            "How many consumers would be willing to purchase Real American Beer "
            "at a store after tasting it?",
            "number",
            True,
            [],
            "",
        ),
    ]


def _rab_event_spec(product_opts: list[str]) -> list[tuple[str, list[Field]]]:
    return [
        (
            "Event Details",
            [
                ("What kind of event was it?", "select", True, list(EVENT_KIND_OPTS), ""),
                (
                    "Total Estimated Attendance",
                    "number",
                    True,
                    [],
                    "Best guess for the whole event, e.g. 2500",
                ),
                (
                    "Describe the traffic at your booth",
                    "select",
                    True,
                    list(TRAFFIC_OPTS),
                    "",
                ),
                (RAB_STYLES_FIELD, "multiselect", True, list(RAB_STYLES_OPTS), ""),
                SAMPLE_FORMAT,
                POURS_SERVED,
            ],
        ),
        ("Consumer Engagement", _rab_engagement_fields()),
        (EMAIL_SECTION, list(EMAIL_FIELDS)),
        (
            "Feedback & Account Notes",
            [
                (
                    "Demographics (general age, sex, ethnicities of consumers)",
                    "longtext",
                    True,
                    [],
                    "e.g. Mostly 25-45 sports & tailgate crowd, even male/female split",
                ),
                (
                    "Consumer Feedback",
                    "longtext",
                    True,
                    [],
                    "What people said about crispness, taste, RAB Light vs RAB Zero",
                ),
                (
                    "Quotes from Consumers",
                    "longtext",
                    True,
                    [],
                    '"Super crisp and cold — easy game-day beer." - male, ~32',
                ),
                (
                    "What were the top 5 frequently asked questions you received "
                    "from consumers?",
                    "longtext",
                    True,
                    [],
                    "e.g. What's the ABV? Where can I grab a 12-pack? Do you have NA?",
                ),
                (COMPETITOR_FIELD, "longtext", False, [], ""),
                ("Positive stories from the event", "longtext", False, [], ""),
                (
                    "Event organizer / venue feedback",
                    "longtext",
                    False,
                    [],
                    "Anything the organizer or venue staff said about Real American Beer",
                ),
                ("Anything you'd change or do differently?", "longtext", False, [], ""),
            ],
        ),
        (
            PRODUCTS_SAMPLED,
            [
                (
                    PRODUCTS_SAMPLED,
                    "multiselect",
                    True,
                    list(product_opts),
                    "Pick every SKU you sampled, then enter cans sampled for each",
                )
            ],
        ),
    ]


def _rab_guerilla_spec(product_opts: list[str]) -> list[tuple[str, list[Field]]]:
    return [
        (
            "Guerilla Details",
            [
                ("Where did you set up?", "select", True, list(GUERILLA_SPOT_OPTS), ""),
                ("Describe the foot traffic", "select", True, list(TRAFFIC_OPTS), ""),
                (RAB_STYLES_FIELD, "multiselect", True, list(RAB_STYLES_OPTS), ""),
                SAMPLE_FORMAT,
                POURS_SERVED,
            ],
        ),
        ("Consumer Engagement", _rab_engagement_fields()),
        (EMAIL_SECTION, list(EMAIL_FIELDS)),
        (
            "Feedback & Account Notes",
            [
                (
                    "Demographics (general age, sex, ethnicities of consumers)",
                    "longtext",
                    True,
                    [],
                    "e.g. Mostly 25-40 neighborhood bar & watch-party crowd",
                ),
                (
                    "Consumer Feedback",
                    "longtext",
                    True,
                    [],
                    "What people said about taste, RAB Light vs RAB Zero, packaging",
                ),
                (
                    "Quotes from Consumers",
                    "longtext",
                    True,
                    [],
                    '"Way smoother than I expected — grabbing a 12-pack." - female, ~29',
                ),
                (
                    "What were the top 5 frequently asked questions you received "
                    "from consumers?",
                    "longtext",
                    True,
                    [],
                    "e.g. Where is it stocked locally? How many calories?",
                ),
                (COMPETITOR_FIELD, "longtext", False, [], ""),
                ("Positive stories from the day", "longtext", False, [], ""),
                ("Anything you'd change or do differently?", "longtext", False, [], ""),
            ],
        ),
        (
            PRODUCTS_SAMPLED,
            [
                (
                    PRODUCTS_SAMPLED,
                    "multiselect",
                    True,
                    list(product_opts),
                    "Pick every SKU you sampled, then enter cans sampled for each",
                )
            ],
        ),
    ]


def _rab_seeding_spec() -> list[tuple[str, list[Field]]]:
    return [(section, list(fields)) for section, fields in SEEDING_SPEC]


# ── branded preview image generator ───────────────────────────────────────

_FONT_PATHS = (
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
)


def _font(size: int):
    for path in _FONT_PATHS:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _brand_photo_bytes(title: str, subtitle: str, bucket: str, index: int) -> bytes:
    """Render a crisp 1200x800 Real American Beer preview JPEG (Pillow-only)."""
    w, h = 1200, 800
    img = Image.new("RGB", (w, h), (20, 22, 15))
    draw = ImageDraw.Draw(img)
    for y in range(h):
        shade = 20 + int(24 * y / h)
        draw.line([(0, y), (w, y)], fill=(shade, shade + 2, max(12, shade - 4)))
    # Brand accent frame (warm gold + crisp white rule on RAB dark charcoal)
    gold = (212, 175, 55)
    cream = (245, 242, 232)
    muted = (178, 176, 166)
    draw.rectangle([34, 34, w - 34, h - 34], outline=gold, width=4)
    draw.rectangle([52, 52, w - 52, h - 52], outline=(62, 66, 54), width=2)

    # Top pill
    draw.rounded_rectangle([90, 82, 520, 134], radius=24, fill=(36, 40, 28), outline=gold, width=2)
    draw.text((305, 108), f"REAL AMERICAN BEER · {bucket.upper()[:24]}", fill=gold, font=_font(22), anchor="mm")

    # Stylized twin can / display illustration so cards look vivid in thumbnails
    if "receipt" in bucket.lower():
        draw.rounded_rectangle([w // 2 - 165, 190, w // 2 + 165, 560], radius=12, fill=(242, 240, 233))
        draw.text((w // 2, 235), "RETAIL RECEIPT", fill=(28, 30, 24), font=_font(26), anchor="mm")
        for i, yy in enumerate(range(280, 520, 34)):
            draw.line(
                [(w // 2 - 125, yy), (w // 2 + (125 if i % 2 == 0 else 55), yy)],
                fill=(135, 135, 125),
                width=5,
            )
    else:
        # Left can: RAB Light (gold/cream)
        draw.rounded_rectangle([380, 220, 560, 540], radius=28, fill=(238, 234, 220), outline=gold, width=5)
        draw.rectangle([384, 305, 556, 425], fill=(176, 36, 36))
        draw.text((470, 348), "RAB", fill=cream, font=_font(44), anchor="mm")
        draw.text((470, 396), "LIGHT", fill=gold, font=_font(26), anchor="mm")
        draw.text((470, 476), "12-PK · 4.2%", fill=(32, 34, 26), font=_font(20), anchor="mm")

        # Right can: RAB Zero (obsidian/gold)
        draw.rounded_rectangle([640, 220, 820, 540], radius=28, fill=(30, 34, 26), outline=gold, width=5)
        draw.rectangle([644, 305, 816, 425], fill=(20, 42, 74))
        draw.text((730, 348), "RAB", fill=cream, font=_font(44), anchor="mm")
        draw.text((730, 396), "ZERO 0.0%", fill=gold, font=_font(24), anchor="mm")
        draw.text((730, 476), "6-PK · NA", fill=cream, font=_font(20), anchor="mm")

    draw.text((w // 2, 622), title[:62], fill=cream, font=_font(38), anchor="mm")
    draw.text((w // 2, 672), subtitle[:78], fill=muted, font=_font(24), anchor="mm")
    draw.text(
        (w // 2, h - 68),
        f"Client Review Preview Photo {index} · {bucket}",
        fill=(140, 144, 132),
        font=_font(20),
        anchor="mm",
    )
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=84)
    return buf.getvalue()


@dataclass(frozen=True)
class RetailDemoSpec:
    key: str
    store_name: str
    store_number: str
    address: str
    coordinates: tuple[float, float]
    iana: str
    days_ago: int
    ba_first_name: str
    sampled: int
    engaged: int
    first_time: int
    brand_aware: int
    willing: int
    unwilling: int
    singles: int
    packs: int
    pours: int
    emails: int
    spend: str
    light_cans: int
    zero_cans: int
    demographics: str
    feedback: str
    positive: str
    decline_reason: str
    quote: str
    improve: str
    account_feedback: str
    competitor: str
    photos: tuple[tuple[str, int], ...]
    shelf_facings: int | None = None
    shelf_price: Decimal | None = None
    shelf_oos: str = ShelfReading.NO
    mention_themes: tuple[tuple[str, str, str, str], ...] = ()
    mention_brands: tuple[tuple[str, str], ...] = ()


RETAIL_SCENARIOS: tuple[RetailDemoSpec, ...] = (
    RetailDemoSpec(
        key="total-wine-tampa",
        store_name="Total Wine & More — Dale Mabry",
        store_number="TW-0412",
        address="1720 N Dale Mabry Hwy, Tampa, FL 33607",
        coordinates=(27.9574, -82.5059),
        iana="America/New_York",
        days_ago=2,
        ba_first_name="Jordan",
        sampled=148,
        engaged=175,
        first_time=114,
        brand_aware=62,
        willing=96,
        unwilling=18,
        singles=18,
        packs=46,
        pours=92,
        emails=34,
        spend="68.40",
        light_cans=42,
        zero_cans=18,
        demographics="Mostly 25-48 weekend shoppers, balanced male/female split, heavy tailgate & boat crowd.",
        feedback="RAB Light earned immediate praise for crisp, clean finish without sweetness; RAB Zero surprised Athletic Brewing drinkers.",
        positive="Three couples grabbed both a 12-pack of RAB Light and a 6-pack of RAB Zero for their Sunday watch party.",
        decline_reason="Already stocked up for the week or exclusively drinking spirits/wine today.",
        quote='"Super crisp and ice cold — honestly smoother than Michelob Ultra." - male, ~34',
        improve="Bring an extra sleeve of 4oz tasting cups for the 3-5pm rush.",
        account_feedback="Beverage manager asked for a second floor stack ahead of next weekend's games.",
        competitor="Michelob Ultra and Miller Lite — shoppers like crisp low-cal lagers and easy 12-pack pricing.",
        photos=(
            ("Table Set Up", 1),
            ("Product Display", 1),
            ("Consumer Sampling Pictures", 1),
            ("Product Receipt", 1),
        ),
        shelf_facings=6,
        shelf_price=Decimal("13.99"),
        shelf_oos=ShelfReading.NO,
        mention_themes=(
            ("crisp_drinkable", "Crisp & easy drinking", POLARITY_PRAISE, "Super crisp and ice cold — smoother than Michelob Ultra."),
            ("non_alc_option", "Loves RAB Zero NA option", POLARITY_PRAISE, "Glad to see a clean 0.0% lager alongside the light beer."),
        ),
        mention_brands=(("michelob_ultra", "Michelob Ultra"), ("miller_lite", "Miller Lite"), ("athletic_brewing", "Athletic Brewing")),
    ),
    RetailDemoSpec(
        key="heb-mueller-austin",
        store_name="H-E-B — Mueller Market",
        store_number="HEB-621",
        address="1801 E 51st St, Austin, TX 78723",
        coordinates=(30.3007, -97.7077),
        iana="America/Chicago",
        days_ago=5,
        ba_first_name="Maya",
        sampled=132,
        engaged=160,
        first_time=98,
        brand_aware=54,
        willing=88,
        unwilling=15,
        singles=14,
        packs=39,
        pours=80,
        emails=29,
        spend="61.20",
        light_cans=36,
        zero_cans=16,
        demographics="24-45 neighborhood grocery shoppers, young families and runners picking up weekend groceries.",
        feedback="Strong conversion right off the endcap; shoppers loved the patriotic can design and clean finish.",
        positive="Beer & wine lead pulled two extra cases from the backroom halfway through the shift.",
        decline_reason="Not buying alcohol on this trip or driving immediately after errands.",
        quote='"Finally a light beer with real crisp lager flavor and no weird aftertaste." - female, ~31',
        improve="Position table right beside the cold-box endcap earlier during setup.",
        account_feedback="Store manager wants Friday afternoon repeats through the end of the quarter.",
        competitor="Coors Light and Lone Star — shoppers care about cold-box visibility and sub-$15 12-pack value.",
        photos=(
            ("Table Set Up", 1),
            ("Product Display", 1),
            ("Consumer Sampling Pictures", 1),
            ("Product Receipt", 1),
        ),
        shelf_facings=5,
        shelf_price=Decimal("13.49"),
        shelf_oos=ShelfReading.NO,
        mention_themes=(
            ("great_value", "Good value", POLARITY_PRAISE, "Great price for a 12-pack compared to craft lagers."),
            ("likes_packaging", "Likes the packaging", POLARITY_PRAISE, "Eye-catching cans popped right off the endcap."),
        ),
        mention_brands=(("coors_light", "Coors Light"), ("lone_star", "Lone Star")),
    ),
    RetailDemoSpec(
        key="publix-winter-park",
        store_name="Publix — Winter Park Village",
        store_number="PUB-1088",
        address="440 N Orlando Ave, Winter Park, FL 32789",
        coordinates=(28.6001, -81.3652),
        iana="America/New_York",
        days_ago=9,
        ba_first_name="Devon",
        sampled=116,
        engaged=140,
        first_time=85,
        brand_aware=48,
        willing=74,
        unwilling=16,
        singles=12,
        packs=31,
        pours=72,
        emails=22,
        spend="54.00",
        light_cans=32,
        zero_cans=14,
        demographics="30-55 suburban grocery crowd, strong interest in both low-calorie and non-alcoholic options.",
        feedback="RAB Zero drove nearly a third of pack sales; shoppers asked if 12-packs of RAB Zero are coming soon.",
        positive="Cleared out the top shelf of RAB Light 12-packs by 4:30pm.",
        decline_reason="Shelf ran low on chilled 12-packs during the final hour.",
        quote='"My husband drinks light beer and I drink NA — grabbing both from one brand is awesome." - female, ~41',
        improve="Confirm backstock depth with receiver on Thursday before weekend demos.",
        account_feedback="Grocery manager flagged a reorder for Tuesday delivery after selling through front facings.",
        competitor="Michelob Ultra and Heineken 0.0 — shoppers want cold single/pack placement at eye level.",
        photos=(
            ("Table Set Up", 1),
            ("Product Display", 1),
            ("Consumer Sampling Pictures", 1),
            ("Product Receipt", 1),
        ),
        shelf_facings=4,
        shelf_price=Decimal("13.99"),
        shelf_oos=ShelfReading.YES,
        mention_themes=(
            ("non_alc_option", "Loves RAB Zero NA option", POLARITY_PRAISE, "My husband drinks light beer and I drink NA — grabbing both is awesome."),
            ("wants_zero_12pk", "Asked for RAB Zero 12-pack", POLARITY_REQUEST, "Multiple shoppers asked when RAB Zero comes in a 12-pack."),
        ),
        mention_brands=(("michelob_ultra", "Michelob Ultra"), ("heineken_00", "Heineken 0.0")),
    ),
    RetailDemoSpec(
        key="total-wine-tempe",
        store_name="Total Wine & More — Tempe Marketplace",
        store_number="TW-0904",
        address="2000 E Rio Salado Pkwy, Tempe, AZ 85281",
        coordinates=(33.4326, -111.9041),
        iana="America/Phoenix",
        days_ago=14,
        ba_first_name="Chloe",
        sampled=124,
        engaged=152,
        first_time=94,
        brand_aware=41,
        willing=82,
        unwilling=14,
        singles=16,
        packs=34,
        pours=76,
        emails=26,
        spend="58.75",
        light_cans=34,
        zero_cans=15,
        demographics="23-42 active patio & sports crowd near ASU / Tempe Marketplace.",
        feedback="High excitement when shoppers saw Real American Beer on display; chilled samples closed 40% of tasters.",
        positive="Two local bar owners stopped by and requested distributor contact info for draft/can placement.",
        decline_reason="Only shopping for spirits gifts or preferred IPA styles.",
        quote='"Clean, cold, crushable — instant patio beer." - male, ~28',
        improve="Keep QR email sign-up placard angled right beside the tasting cups.",
        account_feedback="Beer captain was impressed with the 50-unit shift and invited us back next month.",
        competitor="Coors Light and Modelo Especial — shoppers look for crisp refreshment in hot weather.",
        photos=(
            ("Table Set Up", 1),
            ("Product Display", 1),
            ("Consumer Sampling Pictures", 1),
            ("Product Receipt", 1),
        ),
        shelf_facings=6,
        shelf_price=Decimal("13.99"),
        shelf_oos=ShelfReading.NO,
        mention_themes=(
            ("crisp_drinkable", "Crisp & easy drinking", POLARITY_PRAISE, "Clean, cold, crushable — instant patio beer."),
            ("where_to_buy", "Asked where to buy", POLARITY_REQUEST, "Local bar owners asked which distributor carries RAB in Phoenix."),
        ),
        mention_brands=(("coors_light", "Coors Light"), ("modelo", "Modelo Especial")),
    ),
    RetailDemoSpec(
        key="kroger-short-north-prior",
        store_name="Kroger — Short North",
        store_number="KR-0815",
        address="1350 N High St, Columbus, OH 43201",
        coordinates=(39.9892, -83.0056),
        iana="America/New_York",
        days_ago=34,
        ba_first_name="Jordan",
        sampled=94,
        engaged=115,
        first_time=72,
        brand_aware=31,
        willing=58,
        unwilling=14,
        singles=10,
        packs=22,
        pours=54,
        emails=16,
        spend="46.50",
        light_cans=26,
        zero_cans=10,
        demographics="25-44 urban Kroger shoppers and Ohio State game-day commuters.",
        feedback="Great baseline trial across light-lager buyers; strong curiosity around brand story.",
        positive="Several shoppers came back down the aisle after texting friends about the tasting.",
        decline_reason="In a hurry before kickoff or buying wine for dinner.",
        quote='"Way cleaner finish than the big light beers I normally buy." - male, ~36',
        improve="Request endcap signage from the beverage lead 48 hours ahead.",
        account_feedback="Store lead liked the steady foot traffic and clean station teardown.",
        competitor="Miller Lite and Bud Light — price promo parity drives impulse switch.",
        photos=(("Table Set Up", 1), ("Product Display", 1), ("Product Receipt", 1)),
        shelf_facings=4,
        shelf_price=Decimal("13.99"),
        shelf_oos=ShelfReading.NO,
        mention_themes=(
            ("crisp_drinkable", "Crisp & easy drinking", POLARITY_PRAISE, "Way cleaner finish than the big light beers I normally buy."),
        ),
        mention_brands=(("miller_lite", "Miller Lite"), ("bud_light", "Bud Light")),
    ),
    RetailDemoSpec(
        key="specs-brodie-prior",
        store_name="Spec's Wines, Spirits & Finer Foods — Brodie Ln",
        store_number="SPC-019",
        address="4978 US-290, Austin, TX 78735",
        coordinates=(30.2336, -97.8195),
        iana="America/Chicago",
        days_ago=41,
        ba_first_name="Maya",
        sampled=88,
        engaged=108,
        first_time=66,
        brand_aware=29,
        willing=54,
        unwilling=13,
        singles=8,
        packs=19,
        pours=48,
        emails=14,
        spend="44.00",
        light_cans=24,
        zero_cans=10,
        demographics="28-52 South Austin liquor-store regulars stocking up for weekend BBQs.",
        feedback="Solid first wave in Austin; shoppers appreciated tasting both Light and Zero side-by-side.",
        positive="Two shoppers bought 2x 12-packs each after trying the 4oz cold pour.",
        decline_reason="Strictly bourbon/tequila shoppers on this visit.",
        quote='"Cold, crisp, no weird sweetness — I will definitely bring this to the BBQ." - male, ~42',
        improve="Bring branded ice bin liner so cans stay colder for the full 4-hour shift.",
        account_feedback="Beer manager asked to pair the next demo with a weekend stack.",
        competitor="Coors Light and Shiner Light Blonde — strong local loyalty, won over on taste.",
        photos=(("Table Set Up", 1), ("Consumer Sampling Pictures", 1), ("Product Receipt", 1)),
        shelf_facings=4,
        shelf_price=Decimal("13.99"),
        shelf_oos=ShelfReading.NO,
        mention_themes=(
            ("tailgate_ready", "Game-day & BBQ favorite", POLARITY_PRAISE, "I will definitely bring this to the BBQ."),
        ),
        mention_brands=(("coors_light", "Coors Light"), ("shiner", "Shiner Light Blonde")),
    ),
)

UPCOMING_ACTIVATIONS: tuple[dict, ...] = (
    {
        "key": "upcoming-total-wine-orlando",
        "name": "Total Wine & More — Millenia Plaza",
        "store_number": "TW-0428",
        "address": "4625 Millenia Plaza Way, Orlando, FL 32839",
        "coordinates": [28.4932, -81.4342],
        "iana": "America/New_York",
        "days_ahead": 4,
        "program": RETAIL_LABEL,
        "notes": "Weekend game-day sampling — feature RAB Light 12-pack & RAB Zero 6-pack chilled.",
    },
    {
        "key": "upcoming-kroger-dublin",
        "name": "Kroger Marketplace — Dublin",
        "store_number": "KR-0912",
        "address": "7625 Sawmill Rd, Dublin, OH 43016",
        "coordinates": [40.1194, -83.0906],
        "iana": "America/New_York",
        "days_ahead": 9,
        "program": RETAIL_LABEL,
        "notes": "Follow-up Columbus metro wave — coordinate cold-box endcap check with beer lead.",
    },
    {
        "key": "upcoming-heb-south-congress",
        "name": "H-E-B — South Congress",
        "store_number": "HEB-404",
        "address": "2400 S Congress Ave, Austin, TX 78704",
        "coordinates": [30.2389, -97.7524],
        "iana": "America/Chicago",
        "days_ahead": 14,
        "program": RETAIL_LABEL,
        "notes": "High-traffic Saturday sampling with QR consumer data capture tent card.",
    },
    {
        "key": "upcoming-total-wine-scottsdale",
        "name": "Total Wine & More — Scottsdale Quarter",
        "store_number": "TW-0911",
        "address": "16255 N Scottsdale Rd, Scottsdale, AZ 85254",
        "coordinates": [33.6331, -111.9248],
        "iana": "America/Phoenix",
        "days_ahead": 21,
        "program": RETAIL_LABEL,
        "notes": "Southwest wave expansion — pair RAB Light 12-pack and RAB Zero 6-pack side-by-side.",
    },
)


class Command(BaseCommand):
    help = (
        "Configure Real American Beer with Torch-style metrics, Field Marketing "
        "execution types, Brand Kit defaults, and reversible client-review preview data "
        "(dry-run by default; pass --apply to write)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--tenant",
            default=DEFAULT_TENANT_SLUG,
            help=f"Exact Tenant.slug or request_url_name (default {DEFAULT_TENANT_SLUG}).",
        )
        parser.add_argument("--apply", action="store_true", help="Write changes (default dry-run).")
        parser.add_argument(
            "--skip-demo",
            action="store_true",
            help="Run workspace/template/Brand Kit setup only; skip preview data seeding.",
        )
        parser.add_argument(
            "--purge-demo",
            action="store_true",
            help="Remove seeded preview rows while keeping setup, templates, Brand Kit, and real data.",
        )

    # ── resolution helpers ────────────────────────────────────────────────

    def _resolve_tenant(self, needle: str) -> Tenant:
        cleaned = (needle or DEFAULT_TENANT_SLUG).strip()
        for lookup in ("slug__iexact", "request_url_name__iexact"):
            matches = list(Tenant.objects.filter(**{lookup: cleaned}).order_by("id"))
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                ids = ", ".join(str(t.id) for t in matches)
                raise CommandError(f"{len(matches)} tenants match {cleaned!r} ({ids}).")
        raise CommandError(f"tenant-not-found: {cleaned}")

    def _resolve_creator(self):
        creator = (
            User.objects.filter(is_superuser=True).order_by("id").first()
            or User.objects.order_by("id").first()
        )
        if creator is None:
            raise CommandError("No user available to own created rows.")
        return creator

    def _field_type(self, kind: str, creator, apply: bool, cache: dict):
        if kind in cache:
            return cache[kind]
        found = next(
            (
                ft
                for ft in CustomRecapFieldType.objects.order_by("id")
                if _match_field_type(kind, (ft.name or "").lower())
            ),
            None,
        )
        if found is None and apply:
            found = CustomRecapFieldType.objects.create(name=kind, created_by=creator)
        cache[kind] = found
        return found

    def _timezone_row(self, iana: str) -> TimeZone | None:
        for row in TimeZone.objects.order_by("id"):
            zone = resolve_zoneinfo(row)
            if zone is not None and getattr(zone, "key", "") == iana:
                return row
        return None

    # ── Phase 1: Torch-parity workspace, Brand Kit, templates & walk-up ──

    def _configure_tenant_profile(self, tenant: Tenant, apply: bool) -> None:
        updates: dict[str, object] = {}
        if tenant.insights_trend_series != Tenant.TREND_SERIES_SALES:
            updates["insights_trend_series"] = Tenant.TREND_SERIES_SALES
        if not tenant.activation_mix_includes_walkups:
            updates["activation_mix_includes_walkups"] = True
        if not (tenant.brand_website_url or "").strip():
            updates["brand_website_url"] = BRAND_WEBSITE_DEFAULT
        if tenant.target_msrp is None:
            updates["target_msrp"] = TARGET_MSRP_DEFAULT
        if not (tenant.ba_product_notes or "").strip():
            updates["ba_product_notes"] = BA_PRODUCT_NOTES_DEFAULT
        if not normalize_shopper_faqs(getattr(tenant, "shopper_faqs", None)):
            updates["shopper_faqs"] = normalize_shopper_faqs(SHOPPER_FAQS_DEFAULT)

        if not updates:
            self.stdout.write("Tenant profile & Brand Kit: already configured.")
            return
        self.stdout.write(
            f"Tenant profile & Brand Kit: {'updating' if apply else 'would update'} "
            + ", ".join(sorted(updates))
        )
        if apply:
            for field, val in updates.items():
                setattr(tenant, field, val)
            tenant.save(update_fields=[*updates.keys()])

    def _ensure_products(self, tenant: Tenant, creator, apply: bool) -> dict[str, Product]:
        existing = {
            p.name: p
            for p in Product.objects.filter(tenant=tenant, is_archived=False).order_by("id")
        }
        ptype = ProductType.objects.filter(tenant=tenant).order_by("id").first()
        if ptype is None and apply:
            ptype = ProductType.objects.create(
                name="Beer", tenant=tenant, created_by=creator, updated_by=creator
            )
        for sku in DEFAULT_SKUS:
            if sku in existing:
                continue
            self.stdout.write(f"Product    : {'+' if apply else 'would add'} {sku!r}")
            if apply:
                existing[sku] = Product.objects.create(
                    name=sku,
                    product_type=ptype,
                    tenant=tenant,
                    created_by=creator,
                    updated_by=creator,
                )
        return existing

    def _ensure_programs(
        self, tenant: Tenant, creator, apply: bool
    ) -> tuple[dict[str, EventType | None], dict[str, RequestType | None]]:
        event_types: dict[str, EventType | None] = {}
        request_types: dict[str, RequestType | None] = {}
        for label in (RETAIL_LABEL, EVENT_LABEL, GUERILLA_LABEL, SEEDING_LABEL):
            et = EventType.objects.filter(tenant=tenant, name__iexact=label).order_by("id").first()
            if et is None:
                self.stdout.write(f"EventType  : {'+' if apply else 'would create'} {label!r}")
                if apply:
                    et = EventType.objects.create(name=label, tenant=tenant, created_by=creator)
            event_types[label] = et

            rt = RequestType.objects.filter(tenant=tenant, name__iexact=label).order_by("id").first()
            if rt is None:
                self.stdout.write(f"RequestType: {'+' if apply else 'would create'} {label!r}")
                if apply:
                    rt = RequestType.objects.create(name=label, tenant=tenant, created_by=creator)
            request_types[label] = rt
        return event_types, request_types

    def _ensure_photo_categories_and_buckets(self, tenant: Tenant, creator, apply: bool) -> None:
        by_norm: dict[str, FileRecapCategory] = {}
        for cat in FileRecapCategory.objects.filter(tenant=tenant).order_by("id"):
            by_norm.setdefault(_norm(cat.name), cat)

        all_buckets = [*RETAIL_BUCKETS, *ACTIVATION_BUCKETS, *SEEDING_BUCKETS]
        for spec in all_buckets:
            name = spec["name"]
            if _norm(name) in by_norm:
                continue
            self.stdout.write(f"Category   : {'+' if apply else 'would create'} {name!r}")
            if apply:
                by_norm[_norm(name)] = FileRecapCategory.objects.create(
                    name=name, tenant=tenant, created_by=creator
                )

        def _fmt(buckets: list[dict]) -> list[dict]:
            out = []
            for spec in buckets:
                row = {"name": spec["name"]}
                if spec.get("min"):
                    row["min"] = spec["min"]
                if spec.get("helper"):
                    row["helper"] = spec["helper"]
                out.append(row)
            return out

        current = tenant.checkin_photo_buckets if isinstance(tenant.checkin_photo_buckets, dict) else {}
        retail_entries = (
            list(current[RETAIL_LABEL])
            if isinstance(current.get(RETAIL_LABEL), list) and current[RETAIL_LABEL]
            else _fmt(RETAIL_BUCKETS)
        )
        merged = {
            **current,
            "default": retail_entries,
            RETAIL_LABEL: retail_entries,
            EVENT_LABEL: _fmt(ACTIVATION_BUCKETS),
            GUERILLA_LABEL: _fmt(GUERILLA_BUCKETS),
            SEEDING_LABEL: _fmt(SEEDING_BUCKETS),
        }
        if tenant.checkin_photo_buckets != merged:
            self.stdout.write(
                f"Buckets    : {'updated' if apply else 'would update'} keys={list(merged.keys())}"
            )
            if apply:
                tenant.checkin_photo_buckets = merged
                tenant.save(update_fields=["checkin_photo_buckets"])

    def _configure_walkup_picker(
        self, tenant: Tenant, event_types: dict[str, EventType | None], apply: bool
    ) -> None:
        retail_et = event_types.get(RETAIL_LABEL)
        offered = [et for et in (event_types[k] for k in (RETAIL_LABEL, EVENT_LABEL, GUERILLA_LABEL, SEEDING_LABEL)) if et is not None]
        picker = {
            "title": PICKER_TITLE,
            "options": [
                {"eventType": et_name, "label": label, "description": desc}
                for et_name, label, desc in RAB_PICKER_OPTIONS
            ],
        }
        self.stdout.write(
            f"Walk-up    : code={tenant.checkin_code or '(none)'} (preserved; never reminted) "
            f"· {len(RAB_PICKER_OPTIONS)} execution types"
        )
        if not apply:
            return
        changed_fields: list[str] = []
        if retail_et is not None and tenant.checkin_event_type_id != retail_et.id:
            tenant.checkin_event_type = retail_et
            changed_fields.append("checkin_event_type")
        if tenant.checkin_program_picker != picker:
            tenant.checkin_program_picker = picker
            changed_fields.append("checkin_program_picker")
        if changed_fields:
            tenant.save(update_fields=changed_fields)
        if offered:
            tenant.checkin_event_types.set(offered)

    def _upsert_field(
        self,
        template: CustomRecapTemplate | None,
        section: RecapSection | None,
        spec: Field,
        order: int,
        creator,
        apply: bool,
        cache: dict,
    ) -> None:
        name, kind, required, options, placeholder = spec
        if not apply or template is None or section is None:
            return
        ft = self._field_type(kind, creator, apply, cache)
        field = CustomField.objects.filter(custom_recap_template=template, name=name).first()
        if field is None:
            CustomField.objects.create(
                custom_recap_template=template,
                recap_section=section,
                name=name,
                custom_field_type=ft,
                required=required,
                options=list(options),
                placeholder=placeholder,
                order=order,
                created_by=creator,
            )
            return
        want = {
            "recap_section_id": section.id,
            "custom_field_type_id": ft.id,
            "required": required,
            "options": list(options),
            "placeholder": placeholder,
            "order": order,
        }
        changed = [k for k, v in want.items() if getattr(field, k) != v]
        if changed:
            for k in changed:
                setattr(field, k, want[k])
            field.save(update_fields=[*changed, "updated_at"])

    def _ensure_retail_template(
        self,
        tenant: Tenant,
        retail_et: EventType | None,
        creator,
        apply: bool,
        ft_cache: dict,
    ) -> CustomRecapTemplate | None:
        tpl = (
            CustomRecapTemplate.objects.filter(tenant=tenant, name=RETAIL_TEMPLATE_NAME)
            .order_by("id")
            .first()
        )
        if tpl is None and retail_et is not None:
            tpl = (
                CustomRecapTemplate.objects.filter(tenant=tenant, event_type=retail_et)
                .order_by("id")
                .first()
            )
        if tpl is None:
            self.stdout.write(
                f"Template   : {'+' if apply else 'would create'} {RETAIL_TEMPLATE_NAME!r}"
            )
            if not apply:
                return None
            tpl = CustomRecapTemplate.objects.create(
                tenant=tenant,
                name=RETAIL_TEMPLATE_NAME,
                event_type=retail_et,
                product_samples=True,
                sales_performance=True,
                layout={
                    **SAMPLE_QTY_LAYOUT,
                    FIELD_CONDITIONS_KEY: {POURS_SERVED_FIELD: dict(POURS_CONDITION)},
                },
                created_by=creator,
            )
        else:
            self.stdout.write(f"Template   : [{tpl.id}] {tpl.name!r} (preserving existing fields)")

        if not apply:
            return tpl

        # Keep existing template wired to Retail Sampling + Torch layout conditions
        layout = dict(tpl.layout) if isinstance(tpl.layout, dict) else {}
        conditions = dict(layout.get(FIELD_CONDITIONS_KEY) or {})
        conditions[POURS_SERVED_FIELD] = dict(POURS_CONDITION)
        want_layout = {**layout, **SAMPLE_QTY_LAYOUT, FIELD_CONDITIONS_KEY: conditions}
        tpl_changed: list[str] = []
        if retail_et is not None and tpl.event_type_id != retail_et.id:
            tpl.event_type = retail_et
            tpl_changed.append("event_type")
        if not tpl.product_samples:
            tpl.product_samples = True
            tpl_changed.append("product_samples")
        if not tpl.sales_performance:
            tpl.sales_performance = True
            tpl_changed.append("sales_performance")
        if tpl.layout != want_layout:
            tpl.layout = want_layout
            tpl_changed.append("layout")
        if tpl_changed:
            tpl.save(update_fields=[*tpl_changed, "updated_at"])

        fields = {
            f.name: f
            for f in CustomField.objects.filter(custom_recap_template=tpl).select_related(
                "recap_section"
            )
        }

        def _get_or_create_section(sec_name: str, default_order: int) -> RecapSection:
            existing_sec = next(
                (
                    f.recap_section
                    for f in fields.values()
                    if f.recap_section is not None and f.recap_section.name == sec_name
                ),
                None,
            )
            if existing_sec is not None:
                return existing_sec
            by_name = RecapSection.objects.filter(tenant=tenant, name=sec_name).order_by("id").first()
            if by_name is not None:
                return by_name
            return RecapSection.objects.create(
                tenant=tenant, name=sec_name, order=default_order, created_by=creator
            )

        engagement = _get_or_create_section("Consumer Engagement", 0)
        feedback_sec = _get_or_create_section("Feedback & Account Notes", 1)
        additional_sec = _get_or_create_section("Additional Insights", 2)
        products_sec = _get_or_create_section(PRODUCTS_SAMPLED, 3)

        # Ensure baseline retail fields exist if creating a fresh template in tests
        baseline_retail: list[tuple[RecapSection, Field, int]] = [
            (engagement, ("Total number of consumers sampled", "number", True, [], "Enter 0 on a dry demo (no product tasted)"), 10),
            (engagement, ("First Time consumers?", "number", True, [], ""), 30),
            (engagement, ("How many consumers that were engaged with knew about Real American Beer product/brand?", "number", True, [], ""), 40),
            (engagement, ("How many consumers would be willing to purchase the product after tasing it?", "number", True, [], ""), 50),
            (engagement, ("How many consumers would NOT be willing to purchase the product after tasing it?", "number", True, [], ""), 60),
            (engagement, ("How many single cans did consumers purchase?", "number", True, [], ""), 70),
            (engagement, ("How many packs did consumers purchase?", "number", True, [], ""), 80),
            (feedback_sec, ("Demographics (general age, sex, ethnicities of consumers)", "longtext", True, [], ""), 10),
            (feedback_sec, ("Consumer Feedback", "longtext", True, [], ""), 20),
            (feedback_sec, ("Positive stories from your sampling today", "longtext", True, [], ""), 30),
            (feedback_sec, ("Reasons to decline to purchase?", "longtext", True, [], ""), 40),
            (feedback_sec, ("Quotes from Consumers", "longtext", True, [], ""), 50),
            (feedback_sec, ("Anything you'd change or do differently?", "longtext", True, [], ""), 60),
            (feedback_sec, ("Account Feedback", "longtext", True, [], ""), 70),
            (additional_sec, ("Account Spend Amount", "number", True, [], ""), 10),
        ]
        for sec, spec, default_order in baseline_retail:
            if spec[0] not in fields:
                self._upsert_field(tpl, sec, spec, default_order, creator, True, ft_cache)

        # Refresh map after optional baseline creation
        fields = {
            f.name: f
            for f in CustomField.objects.filter(custom_recap_template=tpl).select_related(
                "recap_section"
            )
        }
        sampled_field = fields.get("Total number of consumers sampled")
        anchor_order = sampled_field.order if sampled_field is not None else 10

        # Torch-parity Retail additions (never overwrite existing field IDs)
        self._upsert_field(tpl, engagement, DRY_DEMO_FIELD, max(0, anchor_order - 1), creator, True, ft_cache)
        self._upsert_field(tpl, engagement, PEOPLE_ENGAGED_RETAIL_FIELD, anchor_order + 1, creator, True, ft_cache)
        retail_sample_format: Field = (
            SAMPLE_FORMAT_FIELD,
            "multiselect",
            True,
            list(RETAIL_SAMPLE_FORMAT_OPTS),
            SAMPLE_FORMAT[4],
        )
        self._upsert_field(tpl, engagement, retail_sample_format, anchor_order + 2, creator, True, ft_cache)
        self._upsert_field(tpl, engagement, RETAIL_POURS_SERVED, anchor_order + 3, creator, True, ft_cache)

        # Competitor question in Feedback & Account Notes
        feedback_max = max(
            (f.order for f in fields.values() if f.recap_section_id == feedback_sec.id),
            default=70,
        )
        self._upsert_field(
            tpl,
            feedback_sec,
            (COMPETITOR_FIELD, "longtext", False, [], ""),
            feedback_max + 10,
            creator,
            True,
            ft_cache,
        )

        # Email Data Collection section
        email_sec = next(
            (
                f.recap_section
                for f in fields.values()
                if f.recap_section is not None and f.recap_section.name == EMAIL_SECTION
            ),
            None,
        )
        if email_sec is None:
            email_sec = RecapSection.objects.create(
                tenant=tenant,
                name=EMAIL_SECTION,
                order=engagement.order,
                created_by=creator,
            )
        for idx, spec in enumerate(EMAIL_FIELDS):
            self._upsert_field(tpl, email_sec, spec, idx, creator, True, ft_cache)

        # Sync catalog options onto Products Sampled
        product_opts = products_sampled_options_for_tenant(tenant)
        if PRODUCTS_SAMPLED_FIELD in fields:
            ps_field = fields[PRODUCTS_SAMPLED_FIELD]
            if product_opts and list(ps_field.options or []) != list(product_opts):
                ps_field.options = list(product_opts)
                ps_field.save(update_fields=["options", "updated_at"])
        else:
            self._upsert_field(
                tpl,
                products_sec,
                (
                    PRODUCTS_SAMPLED_FIELD,
                    "multiselect",
                    True,
                    list(product_opts),
                    "Pick every SKU sampled, then enter cans sampled for each",
                ),
                0,
                creator,
                True,
                ft_cache,
            )
        return tpl

    def _ensure_field_template(
        self,
        *,
        tenant: Tenant,
        template_name: str,
        event_type: EventType | None,
        spec: list[tuple[str, list[Field]]],
        section_order: dict[str, int],
        product_samples: bool,
        include_pours_condition: bool,
        creator,
        apply: bool,
        ft_cache: dict,
    ) -> CustomRecapTemplate | None:
        wanted_layout: dict = dict(SAMPLE_QTY_LAYOUT) if product_samples else {}
        if include_pours_condition:
            wanted_layout[FIELD_CONDITIONS_KEY] = {POURS_SERVED_FIELD: dict(POURS_CONDITION)}

        tpl = CustomRecapTemplate.objects.filter(tenant=tenant, name=template_name).order_by("id").first()
        if tpl is None:
            self.stdout.write(f"Template   : {'+' if apply else 'would create'} {template_name!r}")
            if not apply:
                return None
            tpl = CustomRecapTemplate.objects.create(
                tenant=tenant,
                name=template_name,
                event_type=event_type,
                product_samples=product_samples,
                sales_performance=False,
                layout=dict(wanted_layout),
                created_by=creator,
            )
        else:
            self.stdout.write(f"Template   : [{tpl.id}] {tpl.name!r} (exists)")
            if not apply:
                return tpl
            changed: list[str] = []
            if event_type is not None and tpl.event_type_id != event_type.id:
                tpl.event_type = event_type
                changed.append("event_type")
            if tpl.product_samples != product_samples:
                tpl.product_samples = product_samples
                changed.append("product_samples")
            if tpl.sales_performance:
                tpl.sales_performance = False
                changed.append("sales_performance")
            layout = dict(tpl.layout) if isinstance(tpl.layout, dict) else {}
            merged_layout = {**layout, **wanted_layout}
            if layout != merged_layout:
                tpl.layout = merged_layout
                changed.append("layout")
            if changed:
                tpl.save(update_fields=[*changed, "updated_at"])

        for sec_name, fields in spec:
            order_val = section_order.get(sec_name, 99)
            sec_id = (
                CustomField.objects.filter(
                    custom_recap_template=tpl, recap_section__name=sec_name
                )
                .values_list("recap_section_id", flat=True)
                .first()
            )
            if sec_id:
                section = RecapSection.objects.get(id=sec_id)
                if section.order != order_val:
                    section.order = order_val
                    section.save(update_fields=["order", "updated_at"])
            else:
                section = RecapSection.objects.create(
                    tenant=tenant, name=sec_name, order=order_val, created_by=creator
                )
            for idx, field_spec in enumerate(fields):
                self._upsert_field(tpl, section, field_spec, idx, creator, True, ft_cache)
        return tpl

    # ── Phase 2: Preview Seeding (100% outbound-suppressed & reversible) ──

    def _ensure_seeder(self):
        user = User.objects.filter(email__iexact=SEEDER_EMAIL).first()
        if user is not None:
            return user
        role = Role.objects.filter(id=ROLE_ID.Ambassadors).first() or Role.objects.order_by("id").first()
        user = User(
            username=SEEDER_EMAIL,
            email=SEEDER_EMAIL,
            first_name="Spark",
            last_name="RAB Preview",
            role=role,
            is_active=False,
        )
        user.set_unusable_password()
        user.save()
        return user

    def _ensure_ba(self, first_name: str, seeder) -> Ambassador:
        email = f"ba.{first_name.lower()}@{DEMO_DOMAIN}"
        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            role = Role.objects.filter(id=ROLE_ID.Ambassadors).first() or seeder.role
            user = User(
                username=email,
                email=email,
                first_name=first_name,
                last_name="R.",
                role=role,
                is_active=False,
                created_by=seeder,
            )
            user.set_unusable_password()
            user.save()
        ambassador = Ambassador.objects.filter(user=user).first()
        if ambassador is None:
            ambassador = Ambassador.objects.create(
                user=user,
                coordinates=[],
                is_active=False,
                created_by=seeder,
                updated_by=seeder,
            )
        return ambassador

    def _ensure_image_file_type(self, seeder) -> FileType:
        existing = FileType.objects.filter(name__icontains="image").order_by("id").first()
        if existing is not None:
            return existing
        first = FileType.objects.order_by("id").first()
        if first is not None:
            return first
        return FileType.objects.create(name="image/jpeg", created_by=seeder)

    def _ensure_approved_status(self, tenant: Tenant, seeder) -> RequestStatus:
        status = RequestStatus.objects.get_by_slug("approved", tenant=tenant.id)
        if status is not None:
            return status
        status = RequestStatus.objects.filter(name__iexact="approved").order_by("id").first()
        if status is not None:
            return status
        return RequestStatus.objects.create(
            name="Approved", slug="approved", tenant=tenant, created_by=seeder
        )

    def _find_field(self, template: CustomRecapTemplate, *needles: str) -> CustomField | None:
        fields = list(CustomField.objects.filter(custom_recap_template=template))
        for needle in needles:
            exact = next((f for f in fields if f.name == needle), None)
            if exact is not None:
                return exact
        for needle in needles:
            low = needle.lower()
            hit = next((f for f in fields if low in (f.name or "").lower()), None)
            if hit is not None:
                return hit
        return None

    def _upload_preview_photo(
        self, event: Event, title: str, subtitle: str, bucket: str, idx: int, uploaded: list[str]
    ) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", bucket.lower()).strip("-") or "photo"
        blob = f"recap_files/checkin/{event.uuid}/{BLOB_STEM}{slug}-{idx}.jpg"
        data = _brand_photo_bytes(title, subtitle, bucket, idx)
        if getattr(settings, "GS_BUCKET_NAME", ""):
            gcs.upload_bytes(blob, data, content_type="image/jpeg")
        uploaded.append(blob)
        return blob

    def _catalog_option(self, options: list[str], sku: str) -> str:
        match = next(
            (
                opt
                for opt in options
                if opt == sku or opt.endswith(f"{PRODUCT_CATEGORY_SEPARATOR}{sku}")
            ),
            None,
        )
        return match or sku

    def _hydrate_existing_dummy_recap(
        self,
        tenant: Tenant,
        retail_tpl: CustomRecapTemplate,
        products: dict[str, Product],
        creator,
        seeder,
    ) -> CustomRecap | None:
        """Turn the existing TEST RECAP into a clean, approved, photo-backed Columbus activation."""
        candidate = (
            CustomRecap.objects.filter(tenant=tenant, archived_at__isnull=True)
            .exclude(ambassador__user__email__iendswith=f"@{DEMO_DOMAIN}")
            .select_related("event", "custom_recap_template")
            .order_by("id")
            .first()
        )
        if candidate is None:
            return None

        event = candidate.event
        raw_name = f"{getattr(event, 'name', '') or ''} {candidate.name or ''}"
        is_test_recap = any(
            marker in raw_name.lower() for marker in ("test recap", "delete after")
        ) or "100 test st" in (getattr(event, "address", "") or "").lower()
        if not is_test_recap:
            return candidate

        clean_name = "Kroger Marketplace — Brewery District (Columbus, OH)"
        clean_address = "1350 N High St, Columbus, OH 43201"
        if event is not None:
            event.name = clean_name
            event.address = clean_address
            event.coordinates = [39.9892, -83.0056]
            event.save(update_fields=["name", "address", "coordinates", "updated_at"])

        candidate.name = clean_name
        candidate.custom_recap_template = retail_tpl
        candidate.total_engagements = candidate.total_engagements or 118
        if not candidate.approved:
            _stamp_recap_approval(candidate, approved=True, actor=creator)
        if not candidate.submitted_at:
            candidate.submitted_at = timezone.now() - timedelta(days=1)
        if not candidate.approved_at:
            candidate.approved_at = timezone.now() - timedelta(hours=20)
        candidate.save()

        options = catalog_product_options(tenant)
        sampled_labels = [
            self._catalog_option(options, sku)
            for sku in DEFAULT_SKUS
            if sku in products
        ]
        defaults_by_needles: list[tuple[tuple[str, ...], str]] = [
            (("Dry demo? (no product tasted)",), "No"),
            (("Total number of consumers sampled",), "118"),
            (("People engaged",), "142"),
            (("Sample format",), json.dumps(["Full can", "4oz pour"])),
            (("4oz pours served",), "68"),
            (("First Time consumers?",), "89"),
            (("knew about Real American Beer",), "44"),
            (("would be willing to purchase",), "76"),
            (("would NOT be willing to purchase",), "14"),
            (("single cans did consumers purchase",), "14"),
            (("packs did consumers purchase",), "33"),
            (("Email addresses collected",), "24"),
            (("Collection method",), json.dumps(["QR code"])),
            (("Email collection notes",), "Tabletop QR sign-up card performed well next to chilled tasting tray."),
            (("Demographics",), "25-45 Columbus Kroger shoppers, strong game-day & light-lager audience."),
            (("Consumer Feedback",), "Shoppers highlighted the crisp finish on RAB Light and loved seeing RAB Zero in 6-packs."),
            (("Positive stories",), "Multiple shoppers picked up both a 12-pack of RAB Light and a 6-pack of RAB Zero."),
            (("Reasons to decline",), "Already stocked up for the week or shopping strictly for groceries."),
            (("Quotes from Consumers",), '"Super clean light beer — easy switch from my usual 12-pack." - male, ~33'),
            (("Anything you'd change",), "Set up closer to the cold-box entrance for higher pass-by traffic."),
            (("Account Feedback",), "Beer department lead noted strong pull-through and welcomed another weekend demo."),
            ((COMPETITOR_FIELD,), "Miller Lite and Michelob Ultra — crispness and cold-box price parity win the switch."),
            (("Account Spend Amount",), "52.50"),
            ((PRODUCTS_SAMPLED_FIELD,), json.dumps(sampled_labels)),
        ]
        existing_cfvs = {
            cfv.custom_field_id: cfv
            for cfv in CustomFieldValue.objects.filter(custom_recap=candidate)
        }
        for needles, fallback_val in defaults_by_needles:
            field = self._find_field(retail_tpl, *needles)
            if field is None:
                continue
            cfv = existing_cfvs.get(field.id)
            if cfv is None:
                CustomFieldValue.objects.create(
                    custom_recap=candidate,
                    custom_field=field,
                    value=fallback_val,
                    created_by=creator,
                    updated_by=creator,
                )
            elif not (cfv.value or "").strip():
                cfv.value = fallback_val
                cfv.updated_by = creator
                cfv.save(update_fields=["value", "updated_by", "updated_at"])

        if not CustomRecapProductSample.objects.filter(custom_recap=candidate).exists():
            for sku, qty in (("RAB Light – 12 Pack", 30), ("RAB Zero – 6 Pack", 14)):
                product = products.get(sku)
                if product is not None:
                    CustomRecapProductSample.objects.create(
                        custom_recap=candidate,
                        product=product,
                        quantity=qty,
                        created_by=creator,
                    )

        if not CustomRecapFile.objects.filter(custom_recap=candidate).exists() and event is not None:
            ftype = self._ensure_image_file_type(creator)
            cats = {
                _norm(c.name): c for c in FileRecapCategory.objects.filter(tenant=tenant)
            }
            uploaded: list[str] = []
            for idx, bucket in enumerate(
                ("Table Set Up", "Product Display", "Consumer Sampling Pictures", "Product Receipt"),
                start=1,
            ):
                blob = self._upload_preview_photo(
                    event,
                    clean_name,
                    "Columbus, OH · Retail Sampling",
                    bucket,
                    idx,
                    uploaded,
                )
                recap_file = CustomRecapFile.objects.create(
                    custom_recap=candidate,
                    name=f"{bucket} {idx}.jpg",
                    url=blob,
                    approved=True,
                    file_type=ftype,
                    file_recap_category=cats.get(_norm(bucket)),
                    created_by=seeder,
                    updated_by=seeder,
                )
                if bucket == "Product Display":
                    ShelfReading.objects.update_or_create(
                        custom_recap_file=recap_file,
                        defaults={
                            "status": ShelfReading.STATUS_READ,
                            "attempts": 1,
                            "product_on_shelf": ShelfReading.YES,
                            "facings": 5,
                            "price_tag_visible": ShelfReading.YES,
                            "price": Decimal("13.99"),
                            "out_of_stock_gap": ShelfReading.NO,
                        },
                    )
        self.stdout.write(f"Hydrated   : [{candidate.id}] {candidate.name!r}")
        return candidate

    def _seed_retail_activations(
        self,
        tenant: Tenant,
        retail_tpl: CustomRecapTemplate,
        retail_et: EventType,
        retail_rt: RequestType,
        approved_status: RequestStatus,
        products: dict[str, Product],
        activation_plan: ActivationPlan,
        creator,
        seeder,
        today: date,
    ) -> list[CustomRecap]:
        options = catalog_product_options(tenant)
        self._ensure_image_file_type(creator)
        recaps: list[CustomRecap] = []

        for spec in RETAIL_SCENARIOS:
            existing_req = (
                Request.objects.filter(
                    tenant=tenant,
                    name=spec.store_name,
                    created_by=seeder,
                    deleted_at__isnull=True,
                )
                .order_by("id")
                .first()
            )
            if existing_req is not None:
                existing_recap = (
                    CustomRecap.objects.filter(event__request=existing_req).order_by("id").first()
                )
                if existing_recap is not None:
                    recaps.append(existing_recap)
                continue

            day = today - timedelta(days=spec.days_ago)
            zone = ZoneInfo(spec.iana)
            start = datetime.combine(day, time(13, 0), tzinfo=zone)
            end = datetime.combine(day, time(17, 0), tzinfo=zone)
            geo = resolve_geo_for_address(spec.address)
            retailer = Retailer.objects.create(
                name=spec.store_name,
                address=spec.address[:100],
                store_contact="",
                location_id=getattr(geo, "location_id", None),
                tenant=tenant,
                created_by=seeder,
                updated_by=seeder,
            )
            req = Request.objects.create(
                name=spec.store_name,
                date=start,
                start_time=start,
                end_time=end,
                address=spec.address,
                coordinates=list(spec.coordinates),
                notes=f"[{PREVIEW_TAG}] Real American Beer client-review preview retail activation.",
                reviewed=True,
                scheduling_status=SchedulingStatus.ALREADY_SCHEDULED,
                store_number=spec.store_number,
                timezone=self._timezone_row(spec.iana),
                retailer=retailer,
                request_type=retail_rt,
                status=approved_status,
                activation_plan=activation_plan,
                tenant=tenant,
                created_by=seeder,
                updated_by=seeder,
                approved_by=seeder,
            )
            for sku in DEFAULT_SKUS:
                product = products.get(sku)
                if product is not None:
                    RequestProduct.objects.create(
                        request=req,
                        product=product,
                        tenant=tenant,
                        created_by=seeder,
                        updated_by=seeder,
                    )
            event = async_to_sync(Event.objects.from_request)(
                req, created_by=seeder, event_type=retail_et
            )
            ambassador = self._ensure_ba(spec.ba_first_name, seeder)

            sampled_labels = [
                self._catalog_option(options, sku) for sku in DEFAULT_SKUS if sku in products
            ]
            product_samples = []
            for sku, qty in (
                ("RAB Light – 12 Pack", spec.light_cans),
                ("RAB Zero – 6 Pack", spec.zero_cans),
            ):
                product = products.get(sku)
                if product is not None:
                    product_samples.append({"productId": str(product.id), "quantity": qty})

            field_pairs: list[tuple[tuple[str, ...], str]] = [
                (("Dry demo? (no product tasted)",), "No"),
                (("Total number of consumers sampled",), str(spec.sampled)),
                (("People engaged",), str(spec.engaged)),
                (("Sample format",), json.dumps(["Full can", "4oz pour"])),
                (("4oz pours served",), str(spec.pours)),
                (("First Time consumers?",), str(spec.first_time)),
                (("knew about Real American Beer",), str(spec.brand_aware)),
                (("would be willing to purchase",), str(spec.willing)),
                (("would NOT be willing to purchase",), str(spec.unwilling)),
                (("single cans did consumers purchase",), str(spec.singles)),
                (("packs did consumers purchase",), str(spec.packs)),
                (("Email addresses collected",), str(spec.emails)),
                (("Collection method",), json.dumps(["QR code"])),
                (("Email collection notes",), "Tabletop QR code captured shoppers right after tasting."),
                (("Demographics",), spec.demographics),
                (("Consumer Feedback",), spec.feedback),
                (("Positive stories",), spec.positive),
                (("Reasons to decline",), spec.decline_reason),
                (("Quotes from Consumers",), spec.quote),
                (("Anything you'd change",), spec.improve),
                (("Account Feedback",), spec.account_feedback),
                ((COMPETITOR_FIELD,), spec.competitor),
                (("Account Spend Amount",), spec.spend),
                ((PRODUCTS_SAMPLED_FIELD,), json.dumps(sampled_labels)),
            ]
            field_values = []
            for needles, val in field_pairs:
                field = self._find_field(retail_tpl, *needles)
                if field is not None:
                    field_values.append({"customFieldId": str(field.id), "value": val})

            buckets = {b["name"]: b["id"] for b in checkin_web.serialize_photo_buckets(event)}
            uploaded: list[str] = []
            files_payload = []
            for bucket_name, count in spec.photos:
                for i in range(1, count + 1):
                    blob = self._upload_preview_photo(
                        event,
                        spec.store_name,
                        f"{spec.address} · {spec.sampled} sampled · {spec.singles + spec.packs} sold",
                        bucket_name,
                        i,
                        uploaded,
                    )
                    files_payload.append(
                        {"blobName": blob, "category": str(buckets.get(bucket_name, ""))}
                    )

            recap = checkin_web.submit_checkin_recap(
                event=event,
                ambassador=ambassador,
                template=retail_tpl,
                field_values=field_values,
                files=files_payload,
                total_engagements=spec.sampled,
                product_samples=product_samples,
                store_name=spec.store_name,
                store_number=spec.store_number,
                source_label=SOURCE_LABEL,
            )
            _stamp_recap_approval(recap, approved=True, actor=seeder)
            recap.submitted_at = end + timedelta(minutes=25)
            recap.approved_at = end + timedelta(hours=2)
            recap.save(update_fields=["approved", "approved_by", "approved_at", "submitted_at", "updated_at"])

            # Mark preview files owned by seeder so purge can track them cleanly
            CustomRecapFile.objects.filter(custom_recap=recap).update(
                approved=True, created_by=seeder, updated_by=seeder
            )

            # Attach ShelfReading to the Product Display photo
            if spec.shelf_facings is not None:
                display_file = (
                    CustomRecapFile.objects.filter(
                        custom_recap=recap,
                        file_recap_category__name__iexact="Product Display",
                    )
                    .order_by("id")
                    .first()
                )
                if display_file is not None:
                    ShelfReading.objects.update_or_create(
                        custom_recap_file=display_file,
                        defaults={
                            "status": ShelfReading.STATUS_READ,
                            "attempts": 1,
                            "product_on_shelf": ShelfReading.YES,
                            "facings": spec.shelf_facings,
                            "price_tag_visible": ShelfReading.YES,
                            "price": spec.shelf_price,
                            "out_of_stock_gap": spec.shelf_oos,
                        },
                    )

            # Attach consumer mention tags for Voice Intelligence & Competitor Radar
            if spec.mention_themes or spec.mention_brands:
                source_digest = hashlib.sha256(
                    f"{PREVIEW_TAG}:{recap.id}:{spec.feedback}".encode()
                ).hexdigest()
                RecapMentionTag.objects.update_or_create(
                    tenant=tenant,
                    recap_key=f"C{recap.id}",
                    defaults={
                        "source_hash": source_digest,
                        "themes": [
                            {
                                "theme": t_key,
                                "label": t_label,
                                "polarity": t_pol,
                                "quote": t_quote,
                            }
                            for t_key, t_label, t_pol, t_quote in spec.mention_themes
                        ],
                        "brands": [
                            {"key": b_key, "name": b_name}
                            for b_key, b_name in spec.mention_brands
                        ],
                    },
                )

            recaps.append(recap)
            self.stdout.write(
                f"Retail     : + {spec.store_name} ({day.isoformat()}, sampled={spec.sampled}, sold={spec.singles + spec.packs})"
            )
        return recaps

    def _seed_field_marketing(
        self,
        tenant: Tenant,
        templates: dict[str, CustomRecapTemplate],
        event_types: dict[str, EventType],
        request_types: dict[str, RequestType],
        approved_status: RequestStatus,
        products: dict[str, Product],
        seeder,
        today: date,
    ) -> list[FieldMarketingEvent]:
        """Seed 4 current-month FieldMarketingEvent plans + 3 approved field recaps linked via PlanRecapLink."""
        month_first = today.replace(day=1)
        d_event = max(month_first, today - timedelta(days=10))
        d_guerilla = max(month_first, today - timedelta(days=6))
        d_seeding = max(month_first, today - timedelta(days=3))
        d_support = min(month_first.replace(day=28), max(today + timedelta(days=2), month_first))

        options = catalog_product_options(tenant)
        all_skus = [sku for sku in DEFAULT_SKUS if sku in products]
        sampled_labels = [self._catalog_option(options, sku) for sku in all_skus]
        light_prod = products.get("RAB Light – 12 Pack")
        zero_prod = products.get("RAB Zero – 6 Pack")

        plans_out: list[FieldMarketingEvent] = []

        # 1) Event Activation plan + linked Event Activation recap (Southeast — Tampa)
        ev_plan = (
            FieldMarketingEvent.objects.filter(
                tenant=tenant,
                name="Tampa Bay Tailgate & Fan Fest",
                created_by=seeder,
                deleted_at__isnull=True,
            )
            .order_by("id")
            .first()
        )
        if ev_plan is None:
            ev_zone = ZoneInfo("America/New_York")
            ev_start = datetime.combine(d_event, time(11, 0), tzinfo=ev_zone)
            ev_end = datetime.combine(d_event, time(18, 0), tzinfo=ev_zone)
            ev_req = Request.objects.create(
                name="Tampa Bay Tailgate & Fan Fest",
                date=ev_start,
                start_time=ev_start,
                end_time=ev_end,
                address="4201 N Dale Mabry Hwy, Tampa, FL 33607",
                coordinates=[27.9759, -82.5033],
                notes=f"[{PREVIEW_TAG}] Field marketing Event Activation preview.",
                reviewed=True,
                scheduling_status=SchedulingStatus.ALREADY_SCHEDULED,
                timezone=self._timezone_row("America/New_York"),
                request_type=request_types[EVENT_LABEL],
                status=approved_status,
                tenant=tenant,
                created_by=seeder,
                updated_by=seeder,
                approved_by=seeder,
            )
            for sku in DEFAULT_SKUS:
                product = products.get(sku)
                if product is not None:
                    RequestProduct.objects.create(
                        request=ev_req,
                        product=product,
                        tenant=tenant,
                        created_by=seeder,
                        updated_by=seeder,
                    )
            ev_plan = FieldMarketingEvent.objects.create(
                tenant=tenant,
                market="southeast",
                activity=FieldMarketingEvent.ACTIVITY_EVENT_ACTIVATION,
                name="Tampa Bay Tailgate & Fan Fest",
                starts_on=d_event,
                days=2,
                address="4201 N Dale Mabry Hwy, Tampa, FL 33607",
                notes="Stadium tailgate village sampling booth with cold pours and full-can giveaways.",
                sampling_format=FieldMarketingEvent.SAMPLING_POUR,
                sku_names=all_skus,
                needs_field_support=True,
                ambassador_count=3,
                support_times="11:00 AM – 6:00 PM",
                start_time=time(11, 0),
                end_time=time(18, 0),
                support_scope="10x10 sampling booth, cold pour station, QR consumer sign-ups",
                planned_full_cans=360,
                planned_pour_samples=1200,
                planned_emails=180,
                status=FieldMarketingEvent.STATUS_SUBMITTED,
                request=ev_req,
                created_by=seeder,
            )
            ev_event = async_to_sync(Event.objects.from_request)(
                ev_req, created_by=seeder, event_type=event_types[EVENT_LABEL]
            )
            ev_tpl = templates[EVENT_LABEL]
            ev_ba = self._ensure_ba("Jordan", seeder)
            ev_pairs = [
                (("What kind of event was it?",), "Sporting Event"),
                (("Total Estimated Attendance",), "4500"),
                (("Describe the traffic at your booth",), "High"),
                ((RAB_STYLES_FIELD,), json.dumps(RAB_STYLES_OPTS)),
                ((SAMPLE_FORMAT_FIELD,), json.dumps(["Full can", "4oz pour"])),
                ((POURS_SERVED_FIELD,), "1140"),
                (("How many TOTAL consumers did you sample?",), "380"),
                (("People engaged",), "490"),
                (("trying Real American Beer for the first time",), "295"),
                (("knew about Real American Beer",), "168"),
                (("willing to purchase Real American Beer",), "264"),
                (("Email addresses collected",), "164"),
                (("Collection method",), json.dumps(["QR code", "Tablet / sign-up form"])),
                (("Email collection notes",), "Game-day sweepstakes QR drove 164 verified sign-ups."),
                (("Demographics",), "25-48 tailgate fans, high energy group crowd."),
                (("Consumer Feedback",), "Cold 4oz pours drew steady lines all afternoon; RAB Zero was a huge hit with designated drivers."),
                (("Quotes from Consumers",), '"Best light beer pour in the tailgate lot today." - male, ~35'),
                (("top 5 frequently asked questions",), "Where can I buy 12-packs near Tampa? What is the ABV? Is RAB Zero really 0.0%?"),
                ((COMPETITOR_FIELD,), "Michelob Ultra and Bud Light — fans loved the crisp finish and cold cans."),
                (("Positive stories",), "Local radio tailgate tent shouted out Real American Beer twice during pre-game."),
                (("Event organizer",), "Venue ops invited Real American Beer back for the next home stand."),
                (("Anything you'd change",), "Bring a second ice chest for peak kickoff hour."),
                ((PRODUCTS_SAMPLED_FIELD,), json.dumps(sampled_labels)),
            ]
            ev_field_values = [
                {"customFieldId": str(f.id), "value": val}
                for needles, val in ev_pairs
                if (f := self._find_field(ev_tpl, *needles)) is not None
            ]
            ev_buckets = {b["name"]: b["id"] for b in checkin_web.serialize_photo_buckets(ev_event)}
            ev_uploaded: list[str] = []
            ev_files = [
                {
                    "blobName": self._upload_preview_photo(
                        ev_event,
                        "Tampa Bay Tailgate & Fan Fest",
                        "Southeast Field Activation · 380 sampled · 1,140 pours",
                        b_name,
                        i,
                        ev_uploaded,
                    ),
                    "category": str(ev_buckets.get(b_name, "")),
                }
                for i, b_name in enumerate(
                    ("Activation Set Up", "Consumer Sampling Pictures", "Consumer Sampling Pictures"),
                    start=1,
                )
            ]
            ev_samples = [
                {"productId": str(p.id), "quantity": q}
                for p, q in ((light_prod, 228), (zero_prod, 84))
                if p is not None
            ]
            ev_recap = checkin_web.submit_checkin_recap(
                event=ev_event,
                ambassador=ev_ba,
                template=ev_tpl,
                field_values=ev_field_values,
                files=ev_files,
                total_engagements=380,
                product_samples=ev_samples,
                source_label=SOURCE_LABEL,
            )
            _stamp_recap_approval(ev_recap, approved=True, actor=seeder)
            ev_recap.submitted_at = ev_end + timedelta(minutes=30)
            ev_recap.approved_at = ev_end + timedelta(hours=2)
            ev_recap.save(update_fields=["approved", "approved_by", "approved_at", "submitted_at", "updated_at"])
            CustomRecapFile.objects.filter(custom_recap=ev_recap).update(
                approved=True, created_by=seeder, updated_by=seeder
            )
            ev_metrics = pm.recap_metrics(ev_recap, pm.KIND_CUSTOM)
            PlanRecapLink.objects.update_or_create(
                custom_recap=ev_recap,
                defaults={
                    "plan": ev_plan,
                    "metric_keys": pm.default_keys(ev_recap, ev_metrics),
                    "auto": False,
                    "attached_by": seeder,
                },
            )
            self.stdout.write(f"Field Plan : + {ev_plan.name} (Event Activation + attached recap)")
        plans_out.append(ev_plan)

        # 2) Guerilla plan + linked Guerilla recap (Midwest — Columbus)
        g_plan = (
            FieldMarketingEvent.objects.filter(
                tenant=tenant,
                name="Columbus Brewery District Watch Party",
                created_by=seeder,
                deleted_at__isnull=True,
            )
            .order_by("id")
            .first()
        )
        if g_plan is None:
            g_zone = ZoneInfo("America/New_York")
            g_start = datetime.combine(d_guerilla, time(16, 0), tzinfo=g_zone)
            g_end = datetime.combine(d_guerilla, time(20, 0), tzinfo=g_zone)
            g_req = Request.objects.create(
                name="Columbus Brewery District Watch Party",
                date=g_start,
                start_time=g_start,
                end_time=g_end,
                address="505 S Front St, Columbus, OH 43215",
                coordinates=[39.9508, -83.0014],
                notes=f"[{PREVIEW_TAG}] Field marketing Guerilla Activation preview.",
                reviewed=True,
                scheduling_status=SchedulingStatus.ALREADY_SCHEDULED,
                timezone=self._timezone_row("America/New_York"),
                request_type=request_types[EVENT_LABEL],
                status=approved_status,
                tenant=tenant,
                created_by=seeder,
                updated_by=seeder,
                approved_by=seeder,
            )
            for sku in DEFAULT_SKUS:
                product = products.get(sku)
                if product is not None:
                    RequestProduct.objects.create(
                        request=g_req,
                        product=product,
                        tenant=tenant,
                        created_by=seeder,
                        updated_by=seeder,
                    )
            g_plan = FieldMarketingEvent.objects.create(
                tenant=tenant,
                market="midwest",
                activity=FieldMarketingEvent.ACTIVITY_GUERILLA,
                name="Columbus Brewery District Watch Party",
                starts_on=d_guerilla,
                days=1,
                address="505 S Front St, Columbus, OH 43215",
                notes="Street-team full-can blitz outside watch-party patios in the Brewery District.",
                sampling_format=FieldMarketingEvent.SAMPLING_FULL_CAN,
                sku_names=all_skus,
                needs_field_support=True,
                ambassador_count=2,
                support_times="4:00 PM – 8:00 PM",
                start_time=time(16, 0),
                end_time=time(20, 0),
                support_scope="2-person roving sampling team with branded backpacks & QR cards",
                planned_full_cans=288,
                planned_pour_samples=0,
                planned_emails=110,
                status=FieldMarketingEvent.STATUS_SUBMITTED,
                request=g_req,
                created_by=seeder,
            )
            g_event = async_to_sync(Event.objects.from_request)(
                g_req, created_by=seeder, event_type=event_types[GUERILLA_LABEL]
            )
            g_tpl = templates[GUERILLA_LABEL]
            g_ba = self._ensure_ba("Devon", seeder)
            g_pairs = [
                (("Where did you set up?",), "Outside a Bar / Venue"),
                (("Describe the foot traffic",), "High"),
                ((RAB_STYLES_FIELD,), json.dumps(RAB_STYLES_OPTS)),
                ((SAMPLE_FORMAT_FIELD,), json.dumps(["Full can"])),
                (("How many TOTAL consumers did you sample?",), "295"),
                (("People engaged",), "380"),
                (("trying Real American Beer for the first time",), "224"),
                (("knew about Real American Beer",), "112"),
                (("willing to purchase Real American Beer",), "210"),
                (("Email addresses collected",), "102"),
                (("Collection method",), json.dumps(["QR code"])),
                (("Email collection notes",), "QR sticker on can koozie drove fast opt-ins."),
                (("Demographics",), "23-38 pre-game patio crowd heading to watch parties."),
                (("Consumer Feedback",), "Cold full cans hit the spot right outside the bars; strong brand recognition."),
                (("Quotes from Consumers",), '"Way smoother than I expected — grabbing a 12-pack at Kroger." - female, ~29'),
                (("top 5 frequently asked questions",), "Which nearby Kroger has it? How many calories per can?"),
                ((COMPETITOR_FIELD,), "Miller Lite and Coors Light — loved our crispness and bold can look."),
                (("Positive stories",), "Two patio groups posted tagged stories right from the street corner."),
                (("Anything you'd change",), "Start 30 minutes earlier before kick-off wave peaks."),
                ((PRODUCTS_SAMPLED_FIELD,), json.dumps(sampled_labels)),
            ]
            g_field_values = [
                {"customFieldId": str(f.id), "value": val}
                for needles, val in g_pairs
                if (f := self._find_field(g_tpl, *needles)) is not None
            ]
            g_buckets = {b["name"]: b["id"] for b in checkin_web.serialize_photo_buckets(g_event)}
            g_uploaded: list[str] = []
            g_files = [
                {
                    "blobName": self._upload_preview_photo(
                        g_event,
                        "Columbus Brewery District Watch Party",
                        "Midwest Guerilla Blitz · 295 sampled · 276 full cans",
                        b_name,
                        i,
                        g_uploaded,
                    ),
                    "category": str(g_buckets.get(b_name, "")),
                }
                for i, b_name in enumerate(
                    ("Activation Set Up", "Consumer Sampling Pictures"), start=1
                )
            ]
            g_samples = [
                {"productId": str(p.id), "quantity": q}
                for p, q in ((light_prod, 204), (zero_prod, 72))
                if p is not None
            ]
            g_recap = checkin_web.submit_checkin_recap(
                event=g_event,
                ambassador=g_ba,
                template=g_tpl,
                field_values=g_field_values,
                files=g_files,
                total_engagements=295,
                product_samples=g_samples,
                source_label=SOURCE_LABEL,
            )
            _stamp_recap_approval(g_recap, approved=True, actor=seeder)
            g_recap.submitted_at = g_end + timedelta(minutes=20)
            g_recap.approved_at = g_end + timedelta(hours=2)
            g_recap.save(update_fields=["approved", "approved_by", "approved_at", "submitted_at", "updated_at"])
            CustomRecapFile.objects.filter(custom_recap=g_recap).update(
                approved=True, created_by=seeder, updated_by=seeder
            )
            g_metrics = pm.recap_metrics(g_recap, pm.KIND_CUSTOM)
            PlanRecapLink.objects.update_or_create(
                custom_recap=g_recap,
                defaults={
                    "plan": g_plan,
                    "metric_keys": pm.default_keys(g_recap, g_metrics),
                    "auto": False,
                    "attached_by": seeder,
                },
            )
            self.stdout.write(f"Field Plan : + {g_plan.name} (Guerilla + attached recap)")
        plans_out.append(g_plan)

        # 3) Product Seeding plan + linked Seeding recap (Texas — Austin)
        s_plan = (
            FieldMarketingEvent.objects.filter(
                tenant=tenant,
                name="Austin On-Premise & Bar Case Drops",
                created_by=seeder,
                deleted_at__isnull=True,
            )
            .order_by("id")
            .first()
        )
        if s_plan is None:
            s_zone = ZoneInfo("America/Chicago")
            s_start = datetime.combine(d_seeding, time(10, 0), tzinfo=s_zone)
            s_end = datetime.combine(d_seeding, time(15, 0), tzinfo=s_zone)
            s_plan = FieldMarketingEvent.objects.create(
                tenant=tenant,
                market="texas",
                activity=FieldMarketingEvent.ACTIVITY_PRODUCT_SEEDING,
                name="Austin On-Premise & Bar Case Drops",
                starts_on=d_seeding,
                days=1,
                address="601 E 6th St, Austin, TX 78701",
                notes="Seeded RAB Light & RAB Zero cases across 4 high-volume Austin sports bars.",
                sku_names=all_skus,
                needs_field_support=False,
                planned_emails=45,
                status=FieldMarketingEvent.STATUS_SUBMITTED,
                created_by=seeder,
            )
            s_event = Event.objects.create(
                name="Austin On-Premise & Bar Case Drops",
                date=s_start,
                start_time=s_start,
                end_time=s_end,
                address="601 E 6th St, Austin, TX 78701",
                coordinates=[30.2672, -97.7368],
                event_type=event_types[SEEDING_LABEL],
                tenant=tenant,
                created_by=seeder,
                updated_by=seeder,
            )
            s_tpl = templates[SEEDING_LABEL]
            s_ba = self._ensure_ba("Maya", seeder)
            drop_stops = [
                {
                    "placeName": "Lavaca Street Bar — Downtown",
                    "address": "405 Lavaca St, Austin, TX 78701",
                    "lat": 30.2674,
                    "lng": -97.7458,
                    "source": "places",
                    "skus": [
                        {"productId": str(light_prod.id), "productName": light_prod.name, "cases": 4} if light_prod else {},
                        {"productId": str(zero_prod.id), "productName": zero_prod.name, "cases": 2} if zero_prod else {},
                    ],
                },
                {
                    "placeName": "Haymaker Austin",
                    "address": "2310 Manor Rd, Austin, TX 78722",
                    "lat": 30.2856,
                    "lng": -97.7176,
                    "source": "places",
                    "skus": [
                        {"productId": str(light_prod.id), "productName": light_prod.name, "cases": 3} if light_prod else {},
                        {"productId": str(zero_prod.id), "productName": zero_prod.name, "cases": 2} if zero_prod else {},
                    ],
                },
                {
                    "placeName": "Bouldin Acres",
                    "address": "2027 S Lamar Blvd, Austin, TX 78704",
                    "lat": 30.2498,
                    "lng": -97.7689,
                    "source": "places",
                    "skus": [
                        {"productId": str(light_prod.id), "productName": light_prod.name, "cases": 4} if light_prod else {},
                        {"productId": str(zero_prod.id), "productName": zero_prod.name, "cases": 3} if zero_prod else {},
                    ],
                },
            ]
            for stop in drop_stops:
                stop["skus"] = [item for item in stop["skus"] if item]
            s_pairs = [
                ((DROP_OFF_LOCATIONS_FIELD,), json.dumps(drop_stops)),
                (("Account feedback",), "All 3 bar managers put RAB Light & RAB Zero straight into the front cooler for weekend games."),
                (("Total mileage",), "28.4"),
                (("Email addresses collected",), "38"),
                (("Collection method",), json.dumps(["Tablet / sign-up form"])),
                (("Email collection notes",), "Captured bartender & bar manager contacts for reorder follow-up."),
            ]
            s_field_values = [
                {"customFieldId": str(f.id), "value": val}
                for needles, val in s_pairs
                if (f := self._find_field(s_tpl, *needles)) is not None
            ]
            s_buckets = {b["name"]: b["id"] for b in checkin_web.serialize_photo_buckets(s_event)}
            s_uploaded: list[str] = []
            s_files = [
                {
                    "blobName": self._upload_preview_photo(
                        s_event,
                        "Austin On-Premise & Bar Case Drops",
                        "Texas Product Seeding · 18 cases across 3 venues",
                        "Drop-off Placement",
                        i,
                        s_uploaded,
                    ),
                    "category": str(s_buckets.get("Drop-off Placement", "")),
                }
                for i in (1, 2)
            ]
            s_recap = checkin_web.submit_checkin_recap(
                event=s_event,
                ambassador=s_ba,
                template=s_tpl,
                field_values=s_field_values,
                files=s_files,
                total_engagements=None,
                product_samples=[],
                source_label=SOURCE_LABEL,
            )
            _stamp_recap_approval(s_recap, approved=True, actor=seeder)
            s_recap.submitted_at = s_end + timedelta(minutes=25)
            s_recap.approved_at = s_end + timedelta(hours=2)
            s_recap.save(update_fields=["approved", "approved_by", "approved_at", "submitted_at", "updated_at"])
            CustomRecapFile.objects.filter(custom_recap=s_recap).update(
                approved=True, created_by=seeder, updated_by=seeder
            )
            s_metrics = pm.recap_metrics(s_recap, pm.KIND_CUSTOM)
            PlanRecapLink.objects.update_or_create(
                custom_recap=s_recap,
                defaults={
                    "plan": s_plan,
                    "metric_keys": pm.default_keys(s_recap, s_metrics),
                    "auto": False,
                    "attached_by": seeder,
                },
            )
            self.stdout.write(f"Field Plan : + {s_plan.name} (Product Seeding + attached recap)")
        plans_out.append(s_plan)

        # 4) Sales Support / Retail Check-In plan (Southwest — Phoenix)
        sup_plan = (
            FieldMarketingEvent.objects.filter(
                tenant=tenant,
                name="Phoenix Retail Buyer Check-In & Endcap Blitz",
                created_by=seeder,
                deleted_at__isnull=True,
            )
            .order_by("id")
            .first()
        )
        if sup_plan is None:
            sup_plan = FieldMarketingEvent.objects.create(
                tenant=tenant,
                market="southwest",
                activity=FieldMarketingEvent.ACTIVITY_SALES_SUPPORT,
                support_type=FieldMarketingEvent.SUPPORT_RETAIL_VISIT,
                name="Phoenix Retail Buyer Check-In & Endcap Blitz",
                starts_on=d_support,
                days=1,
                address="2000 E Rio Salado Pkwy, Tempe, AZ 85281",
                notes="Endcap display audit and distributor rep ride-along across Phoenix metro.",
                planned_emails=60,
                logged_emails=44,
                logged_at=timezone.now() - timedelta(hours=6),
                status=FieldMarketingEvent.STATUS_SUBMITTED,
                created_by=seeder,
            )
            self.stdout.write(f"Field Plan : + {sup_plan.name} (Sales Support)")
        plans_out.append(sup_plan)
        return plans_out

    def _seed_upcoming_and_planning(
        self,
        tenant: Tenant,
        event_types: dict[str, EventType],
        request_types: dict[str, RequestType],
        approved_status: RequestStatus,
        products: dict[str, Product],
        seeder,
        today: date,
    ) -> ActivationPlan:
        plan = (
            ActivationPlan.objects.filter(
                tenant=tenant,
                name="Winter Retail & Game Day Wave",
                created_by=seeder,
            )
            .order_by("id")
            .first()
        )
        if plan is None:
            plan = ActivationPlan.objects.create(
                name="Winter Retail & Game Day Wave",
                concept_brief=(
                    "Multi-market retail sampling and game-day field activation slate "
                    "driving RAB Light 12-pack pull-through and RAB Zero 6-pack trial."
                ),
                start_date=today - timedelta(days=45),
                end_date=today + timedelta(days=45),
                markets=["Midwest", "Southeast", "Texas", "Southwest"],
                activation_types=[
                    "retail",
                    "event_activation",
                    "field_sampling",
                    "product_seeding",
                ],
                stage="active",
                target_count=24,
                target_samples=2500,
                target_units_sold=750,
                target_cases=40,
                budget_dollars=Decimal("18500.00"),
                focus_retailers=["Total Wine & More", "Kroger", "H-E-B", "Publix"],
                focus_skus=list(DEFAULT_SKUS),
                tenant=tenant,
                created_by=seeder,
                updated_by=seeder,
            )
            self.stdout.write(f"Campaign   : + {plan.name!r}")

        for spec in UPCOMING_ACTIVATIONS:
            exists = Request.objects.filter(
                tenant=tenant,
                name=spec["name"],
                created_by=seeder,
                deleted_at__isnull=True,
            ).exists()
            if exists:
                continue
            day = today + timedelta(days=spec["days_ahead"])
            zone = ZoneInfo(spec["iana"])
            start = datetime.combine(day, time(13, 0), tzinfo=zone)
            end = datetime.combine(day, time(17, 0), tzinfo=zone)
            geo = resolve_geo_for_address(spec["address"])
            retailer = Retailer.objects.create(
                name=spec["name"],
                address=spec["address"][:100],
                store_contact="",
                location_id=getattr(geo, "location_id", None),
                tenant=tenant,
                created_by=seeder,
                updated_by=seeder,
            )
            req = Request.objects.create(
                name=spec["name"],
                date=start,
                start_time=start,
                end_time=end,
                address=spec["address"],
                coordinates=list(spec["coordinates"]),
                notes=f"[{PREVIEW_TAG}] {spec['notes']}",
                reviewed=True,
                scheduling_status=SchedulingStatus.ALREADY_SCHEDULED,
                store_number=spec["store_number"],
                timezone=self._timezone_row(spec["iana"]),
                retailer=retailer,
                request_type=request_types[spec["program"]],
                status=approved_status,
                activation_plan=plan,
                tenant=tenant,
                created_by=seeder,
                updated_by=seeder,
                approved_by=seeder,
            )
            for sku in DEFAULT_SKUS:
                product = products.get(sku)
                if product is not None:
                    RequestProduct.objects.create(
                        request=req,
                        product=product,
                        tenant=tenant,
                        created_by=seeder,
                        updated_by=seeder,
                    )
            async_to_sync(Event.objects.from_request)(
                req, created_by=seeder, event_type=event_types[spec["program"]]
            )
            self.stdout.write(f"Upcoming   : + {spec['name']} ({day.isoformat()})")

        if not TenantGoal.objects.filter(tenant=tenant, year=today.year).exists():
            TenantGoal.objects.create(
                tenant=tenant,
                year=today.year,
                target_consumers_reached=5000,
                target_samples_distributed=4000,
                target_products_sold=1200,
                target_total_engagements=6500,
            )
            self.stdout.write(f"Goal       : + {today.year} annual KPI goal")
        return plan

    def _seed_intelligence(self, tenant: Tenant, seeder, today: date) -> None:
        now = timezone.now()
        this_monday = today - timedelta(days=today.weekday())
        prev_monday = this_monday - timedelta(days=7)
        prev_sunday = this_monday - timedelta(days=1)

        # Weekly summary (reviewed so Client Home renders it immediately)
        summary_body = (
            "Real American Beer delivered strong multi-market momentum across recent retail "
            "sampling and field activations. Across 5 recent retail demos in Tampa, Austin, "
            "Winter Park, Tempe, and Columbus, ambassadors sampled 638 shoppers and converted "
            "254 units sold (39.8% average conversion), led by Total Wine & More — Dale Mabry "
            "(64 units sold, 43.2% conversion) and H-E-B — Mueller Market (53 units sold).\n\n"
            "On the field marketing side, Tampa Bay Tailgate & Fan Fest poured 1,140 cold 4oz "
            "samples and captured 164 consumer emails, while Columbus Brewery District Watch Party "
            "handed out 276 full cans and Austin on-premise drops seeded 18 cases across 3 venues.\n\n"
            "Shopper feedback consistently praised RAB Light's crisp finish against Michelob Ultra "
            "and Miller Lite, while RAB Zero drove strong incremental trial with designated drivers. "
            "Next priority: replenish front cold-box facings at Publix — Winter Park Village before "
            "the upcoming Orlando and Dublin retail wave."
        )
        TenantWeeklySummary.objects.update_or_create(
            tenant=tenant,
            period=TenantWeeklySummary.PERIOD_WEEK,
            week_start=prev_monday,
            defaults={
                "week_end": prev_sunday,
                "body": summary_body,
                "edited_body": "",
                "status": TenantWeeklySummary.STATUS_REVIEWED,
                "facts": {"seeded_by": PREVIEW_TAG, "retail_sampled": 638, "retail_units_sold": 254},
                "generated_at": now - timedelta(hours=12),
                "reviewed_by": seeder,
                "reviewed_at": now - timedelta(hours=10),
            },
        )

        # Weekly narration
        TenantWeeklyNarration.objects.update_or_create(
            tenant=tenant,
            week_start=prev_monday,
            defaults={
                "week_end": prev_sunday,
                "body": (
                    "Last week's Real American Beer shifts converted 39.8% of sampled shoppers "
                    "across 5 retail doors while field marketing delivered 1,140 pours, 276 full "
                    "cans, and 304 new consumer emails."
                ),
                "facts": {"seeded_by": PREVIEW_TAG, "filed_recaps": 8},
                "filed_recaps": 8,
                "source": "fallback",
            },
        )

        # 3 published BrandInsight recommendations
        insights = [
            (
                1,
                "top_store",
                f"store:{PREVIEW_TAG}-total-wine-tampa",
                "Total Wine & More — Dale Mabry",
                "Total Wine & More — Dale Mabry converted 64 units from 148 shoppers sampled (43.2%) — rebook another weekend shift ahead of the next game-day slate.",
                {"seeded_by": PREVIEW_TAG, "sampled": 148, "units_sold": 64, "conversion_pct": 43.2},
            ),
            (
                2,
                "restock_signal",
                f"store:{PREVIEW_TAG}-publix-winter-park",
                "Publix — Winter Park Village",
                "Shelf check flagged an out-of-stock gap at Publix — Winter Park Village after 43 units sold (37.1% conversion) — confirm Tuesday restock before booking a repeat demo.",
                {"seeded_by": PREVIEW_TAG, "sampled": 116, "units_sold": 43, "out_of_stock_gap": True},
            ),
            (
                3,
                "na_momentum",
                f"brand:{PREVIEW_TAG}-rab-zero",
                "RAB Zero – 6 Pack",
                "Shoppers repeatedly praised pairing RAB Zero (0.0% ABV) beside RAB Light 12-packs and asked for 12-pack NA availability — keep both SKUs chilled at every upcoming tasting.",
                {"seeded_by": PREVIEW_TAG, "sku": "RAB Zero – 6 Pack"},
            ),
        ]
        for rank, code, scope_key, subject, body, facts in insights:
            BrandInsight.objects.update_or_create(
                tenant=tenant,
                kind=BrandInsight.KIND_RECOMMENDATION,
                code=code,
                scope_key=scope_key,
                period_start=this_monday,
                defaults={
                    "period_end": today,
                    "rank": rank,
                    "subject": subject,
                    "template": body,
                    "body": body,
                    "source": BrandInsight.SOURCE_TEMPLATE,
                    "facts_text": body,
                    "facts": facts,
                    "status": BrandInsight.STATUS_PUBLISHED,
                    "generated_at": now - timedelta(hours=8),
                    "reviewed_by": seeder,
                    "reviewed_at": now - timedelta(hours=6),
                },
            )

        # Voice Mention Vocabulary (only if none exists)
        if not MentionThemeVocabulary.objects.filter(tenant=tenant).exists():
            MentionThemeVocabulary.objects.create(
                tenant=tenant,
                themes=[
                    {"key": "crisp_drinkable", "label": "Crisp & easy drinking", "polarity": POLARITY_PRAISE, "source": SOURCE_FEEDBACK},
                    {"key": "non_alc_option", "label": "Loves RAB Zero NA option", "polarity": POLARITY_PRAISE, "source": SOURCE_FEEDBACK},
                    {"key": "tailgate_ready", "label": "Game-day & BBQ favorite", "polarity": POLARITY_PRAISE, "source": SOURCE_FEEDBACK},
                    {"key": "great_value", "label": "Good value", "polarity": POLARITY_PRAISE, "source": SOURCE_DEFAULT},
                    {"key": "likes_packaging", "label": "Likes the packaging", "polarity": POLARITY_PRAISE, "source": SOURCE_DEFAULT},
                    {"key": "where_to_buy", "label": "Asked where to buy", "polarity": POLARITY_REQUEST, "source": SOURCE_DEFAULT},
                    {"key": "wants_zero_12pk", "label": "Asked for RAB Zero 12-pack", "polarity": POLARITY_REQUEST, "source": SOURCE_FEEDBACK},
                    {"key": "price_too_high", "label": "Price too high", "polarity": POLARITY_COMPLAINT, "source": SOURCE_DEFAULT},
                ],
            )
        self.stdout.write("Intel      : + weekly summary, narration, 3 recommendations, voice themes")

    # ── Phase 3: Purge Demo (strictly preview rows only) ──────────────────

    def _purge_demo(self, tenant: Tenant, creator, apply: bool) -> dict:
        demo_users = User.objects.filter(email__iendswith=f"@{DEMO_DOMAIN}")
        ambassadors = Ambassador.objects.filter(user__in=demo_users)
        recaps = CustomRecap.objects.filter(tenant=tenant, ambassador__in=ambassadors)
        fm_plans = FieldMarketingEvent.objects.filter(tenant=tenant, created_by__in=demo_users)
        events = Event.objects.filter(tenant=tenant, created_by__in=demo_users)
        requests = Request.objects.filter(tenant=tenant, created_by__in=demo_users)
        retailers = Retailer.objects.filter(tenant=tenant, created_by__in=demo_users)
        act_plans = ActivationPlan.objects.filter(tenant=tenant, created_by__in=demo_users)
        seeder_files = CustomRecapFile.objects.filter(
            custom_recap__tenant=tenant, created_by__in=demo_users
        )
        summaries = TenantWeeklySummary.objects.filter(tenant=tenant, reviewed_by__in=demo_users)
        narrations = TenantWeeklyNarration.objects.filter(
            tenant=tenant, facts__seeded_by=PREVIEW_TAG
        )
        insights = BrandInsight.objects.filter(
            tenant=tenant, scope_key__contains=PREVIEW_TAG
        )

        recap_ids = list(recaps.values_list("id", flat=True))
        recap_keys = [f"C{rid}" for rid in recap_ids]
        mention_tags = RecapMentionTag.objects.filter(tenant=tenant, recap_key__in=recap_keys)

        blobs: set[str] = set()
        for url in seeder_files.values_list("url", flat=True):
            name = str(url or "")
            if BLOB_STEM in name:
                blobs.add(name)

        counts = {
            "recaps": len(recap_ids),
            "field_plans": fm_plans.count(),
            "events": events.count(),
            "requests": requests.count(),
            "retailers": retailers.count(),
            "activation_plans": act_plans.count(),
            "preview_files": seeder_files.count(),
            "photo_blobs": len(blobs),
            "summaries": summaries.count(),
            "narrations": narrations.count(),
            "insights": insights.count(),
            "mention_tags": mention_tags.count(),
            "demo_users": demo_users.count(),
        }
        self.stdout.write(f"{'Purging' if apply else 'Would purge'} preview data: {counts}")
        if not apply:
            return counts

        with transaction.atomic():
            PlanRecapLink.objects.filter(plan__in=fm_plans).delete()
            PlanRecapLink.objects.filter(custom_recap_id__in=recap_ids).delete()
            ShelfReading.objects.filter(custom_recap_file__in=seeder_files).delete()
            seeder_files.delete()
            for model in (
                CustomFieldValue,
                CustomRecapProductSample,
                CustomRecapSalePerformance,
                CustomRecapFile,
            ):
                model.objects.filter(custom_recap_id__in=recap_ids).delete()
            CustomRecap.objects.filter(id__in=recap_ids).delete()
            mention_tags.delete()
            fm_plans.delete()
            Event.objects.filter(id__in=list(events.values_list("id", flat=True))).delete()
            req_ids = list(requests.values_list("id", flat=True))
            RequestProduct.objects.filter(request_id__in=req_ids).delete()
            Request.objects.filter(id__in=req_ids).delete()
            Retailer.objects.filter(id__in=list(retailers.values_list("id", flat=True))).delete()
            act_plans.delete()
            summaries.delete()
            narrations.delete()
            insights.delete()
            ambassadors.delete()
            for model in (
                CustomFieldValue,
                CustomRecapProductSample,
                CustomRecapSalePerformance,
                CustomRecap,
                FileType,
                RequestStatus,
                CustomRecapFieldType,
            ):
                concrete = {f.name for f in model._meta.concrete_fields}
                for attr in ("created_by", "updated_by", "approved_by"):
                    if attr in concrete:
                        model.objects.filter(**{f"{attr}__in": demo_users}).update(
                            **{attr: creator}
                        )
            demo_users.exclude(email__iexact=SEEDER_EMAIL).delete()
            demo_users.delete()

        if getattr(settings, "GS_BUCKET_NAME", ""):
            for blob in sorted(blobs):
                try:
                    gcs.delete_blob(blob)
                except Exception:  # noqa: BLE001
                    logger.warning("rab-preview purge: could not delete blob %s", blob)

        invalidate_tenant_reports(tenant.id)
        self.stdout.write(self.style.SUCCESS("Purged preview data cleanly."))
        return counts

    # ── Entry point ───────────────────────────────────────────────────────

    def handle(self, *args, **opts):
        apply = bool(opts["apply"])
        skip_demo = bool(opts["skip_demo"])
        purge_demo = bool(opts["purge_demo"])
        tenant = self._resolve_tenant(opts["tenant"])
        creator = self._resolve_creator()

        self.stdout.write("=" * 68)
        self.stdout.write(f"Tenant     : [{tenant.id}] {tenant.name!r} slug={tenant.slug!r}")
        self.stdout.write(
            f"Check-in   : {tenant.checkin_code or '(none)'} (preserved; never reminted)"
        )
        mode_label = "PURGE-DEMO" if purge_demo else ("SETUP-ONLY" if skip_demo else "SETUP+DEMO")
        self.stdout.write(
            f"Mode       : {mode_label} · {'APPLY (writing)' if apply else 'DRY-RUN (no writes)'}"
        )
        self.stdout.write("=" * 68)

        if purge_demo:
            self._purge_demo(tenant, creator=creator, apply=apply)
            return

        with suppress_outbound() as blocked:
            if apply:
                with transaction.atomic():
                    self._run_setup_and_seed(tenant, creator, apply=True, skip_demo=skip_demo)
                invalidate_tenant_reports(tenant.id)
            else:
                self._run_setup_and_seed(tenant, creator, apply=False, skip_demo=skip_demo)

        kinds: dict[str, int] = {}
        for entry in blocked:
            kind = entry.split(":", 1)[0]
            kinds[kind] = kinds.get(kind, 0) + 1
        self.stdout.write(f"Outbound suppressed: {kinds or 'none'}")
        if apply:
            self.stdout.write(
                self.style.SUCCESS(
                    f"DONE — Real American Beer [{tenant.id}] configured & ready for review."
                )
            )
        else:
            self.stdout.write(
                self.style.WARNING("DRY-RUN complete — nothing written. Re-run with --apply.")
            )

    def _run_setup_and_seed(
        self, tenant: Tenant, creator, *, apply: bool, skip_demo: bool
    ) -> None:
        self._configure_tenant_profile(tenant, apply)
        products = self._ensure_products(tenant, creator, apply)
        event_types, request_types = self._ensure_programs(tenant, creator, apply)
        self._ensure_photo_categories_and_buckets(tenant, creator, apply)
        self._configure_walkup_picker(tenant, event_types, apply)

        ft_cache: dict = {}
        product_opts = products_sampled_options_for_tenant(tenant)
        retail_tpl = self._ensure_retail_template(
            tenant, event_types.get(RETAIL_LABEL), creator, apply, ft_cache
        )
        event_tpl = self._ensure_field_template(
            tenant=tenant,
            template_name=EVENT_TEMPLATE_NAME,
            event_type=event_types.get(EVENT_LABEL),
            spec=_rab_event_spec(product_opts),
            section_order=_EVENT_SECTION_ORDER,
            product_samples=True,
            include_pours_condition=True,
            creator=creator,
            apply=apply,
            ft_cache=ft_cache,
        )
        guerilla_tpl = self._ensure_field_template(
            tenant=tenant,
            template_name=GUERILLA_TEMPLATE_NAME,
            event_type=event_types.get(GUERILLA_LABEL),
            spec=_rab_guerilla_spec(product_opts),
            section_order=GUERILLA_SECTION_ORDER,
            product_samples=True,
            include_pours_condition=True,
            creator=creator,
            apply=apply,
            ft_cache=ft_cache,
        )
        seeding_tpl = self._ensure_field_template(
            tenant=tenant,
            template_name=SEEDING_TEMPLATE_NAME,
            event_type=event_types.get(SEEDING_LABEL),
            spec=_rab_seeding_spec(),
            section_order=SEEDING_SECTION_ORDER,
            product_samples=False,
            include_pours_condition=False,
            creator=creator,
            apply=apply,
            ft_cache=ft_cache,
        )

        if skip_demo:
            self.stdout.write("Preview    : skipped (--skip-demo)")
            return
        if not apply:
            self.stdout.write(
                "Preview    : would hydrate existing dummy recap + seed 6 retail activations, "
                "4 field marketing plans (3 attached field recaps), 4 upcoming activations, "
                "1 active campaign plan, annual KPI goal, weekly summary, narration, "
                "3 published recommendations, and voice theme tags."
            )
            return

        seeder = self._ensure_seeder()
        approved_status = self._ensure_approved_status(tenant, creator)
        self._ensure_image_file_type(creator)
        today = timezone.localdate()

        self._hydrate_existing_dummy_recap(tenant, retail_tpl, products, creator, seeder)
        act_plan = self._seed_upcoming_and_planning(
            tenant, event_types, request_types, approved_status, products, seeder, today
        )
        self._seed_retail_activations(
            tenant,
            retail_tpl,
            event_types[RETAIL_LABEL],
            request_types[RETAIL_LABEL],
            approved_status,
            products,
            act_plan,
            creator,
            seeder,
            today,
        )
        self._seed_field_marketing(
            tenant,
            {
                EVENT_LABEL: event_tpl,
                GUERILLA_LABEL: guerilla_tpl,
                SEEDING_LABEL: seeding_tpl,
            },
            event_types,
            request_types,
            approved_status,
            products,
            seeder,
            today,
        )
        self._seed_intelligence(tenant, seeder, today)
