import strawberry_django
import strawberry
from strawberry.relay import Node
from asgiref.sync import sync_to_async

from . import models
from tenants.types import SparkUserType
from events.types import Event, Location
from utils.graphql.ba_privacy import BaPrivate, MarksBaUser
from utils.stored_links import BA_PROFILE_FOLDERS, healed_link, profile_file_url

# Contact details, home location and files: staff and the ambassador
# themselves only (see utils/graphql/ba_privacy.py). A new field here that
# holds personal data needs the same guard; test_ba_privacy lists them all.
_ba_private = BaPrivate()
_ba_private_text = BaPrivate("")


@strawberry_django.type(models.FileType)
class FileType(Node):
    uuid: str
    name: str
    extension: str | None
    created_at: str
    updated_at: str


@strawberry_django.type(models.Ambassador)
class Ambassador(Node):
    uuid: str
    rating: int
    address: str | None = strawberry_django.field(extensions=[_ba_private])
    phone: str | None = strawberry_django.field(extensions=[_ba_private])
    about_me: str | None = strawberry_django.field(extensions=[_ba_private])
    bio: str = strawberry_django.field(extensions=[_ba_private_text])
    college: str = strawberry_django.field(extensions=[_ba_private_text])
    in_college: bool = strawberry_django.field(extensions=[BaPrivate(False)])
    coordinates: list[float] = strawberry_django.field(
        extensions=[BaPrivate(lambda _: [])]
    )
    is_active: bool
    location: Location | None = strawberry_django.field(extensions=[_ba_private])
    t_shirt_size: str | None = strawberry_django.field(extensions=[_ba_private])
    user: SparkUserType = strawberry_django.field(extensions=[MarksBaUser()])
    created_at: str
    updated_at: str

    @strawberry.field
    def last_worked_market(self) -> str | None:
        """"City, ST" of this BA's most recent approved shift on or before
        today, e.g. "Austin, TX" — the roster's market line for BAs whose
        only contact is a phone (walk-up stub identities have a synthetic
        email that must never be shown).

        Read ONLY from the ``_lw_location`` / ``_lw_state`` annotations the
        ambassadors list adds when this field is selected
        (:func:`ambassadors.services.annotate_last_worked`); never queries,
        so selecting it can't N+1. None when not annotated or never worked.
        """
        city = self.__dict__.get("_lw_location") or ""
        state = self.__dict__.get("_lw_state") or ""
        label = ", ".join(p for p in (city.strip(), state.strip()) if p)
        return label or None

    @strawberry.field
    def last_worked_tenant(self) -> str | None:
        """Brand name of that same most recent shift. Annotation-only, like
        :meth:`last_worked_market`; for a brand caller the annotation is
        scoped to the caller's own tenant, so it never names another brand.
        """
        name = self.__dict__.get("_lw_tenant")
        return (name or "").strip() or None

    @strawberry.field(extensions=[_ba_private])
    def headshot_url(self) -> str | None:
        """Public (non-signed) URL for the BA headshot blob, or None."""
        blob = self.__dict__.get("headshot")
        if blob is None:
            try:
                blob = getattr(self, "headshot", None)
            except Exception:
                return None
        return profile_file_url(blob)

    @strawberry.field(extensions=[_ba_private])
    def resume_url(self) -> str | None:
        """Public (non-signed) URL for the BA résumé blob, or None."""
        blob = self.__dict__.get("resume")
        if blob is None:
            try:
                blob = getattr(self, "resume", None)
            except Exception:
                return None
        return profile_file_url(blob)

    @strawberry.field
    async def is_favorited(self, info: strawberry.Info) -> bool:
        """Whether this BA is on the CALLER'S tenant favorites roster.

        Lets BA lists render the star without a second round-trip. Scoped
        to the caller's OWN tenant (a client can only ever see their own
        brand's favorite state). Resolved lazily — this only runs when the
        field is explicitly selected, so existing ambassador-list queries
        are untouched. A pre-annotated ``_is_favorited`` on the row (set by
        a future list-level annotation) is honored when present to avoid an
        N+1. Never raises: returns ``False`` for an unauthenticated/
        tenant-less caller or on any error.
        """
        annotated = self.__dict__.get("_is_favorited")
        if annotated is not None:
            return bool(annotated)

        amb_pk = getattr(self, "id", None) or getattr(self, "pk", None)
        if not amb_pk:
            return False

        def _check() -> bool:
            from jobs.models import TenantFavoriteAmbassador

            request = getattr(info.context, "request", None)
            user = getattr(request, "user", None) if request else None
            if not user or not getattr(user, "is_authenticated", False):
                return False
            try:
                tenant = user.get_tenant() if hasattr(user, "get_tenant") else None
            except Exception:
                tenant = None
            tenant_id = getattr(tenant, "id", None)
            if not tenant_id:
                return False
            return TenantFavoriteAmbassador.objects.filter(
                tenant_id=tenant_id, ambassador_id=amb_pk
            ).exists()

        try:
            return await sync_to_async(_check)()
        except Exception:
            return False


@strawberry_django.type(models.AmbassadorPhoto)
class AmbassadorPhotoType(Node):
    """One event/work photo in a BA's TALENT profile gallery."""

    uuid: str
    caption: str
    ambassador_id: strawberry.ID
    created_at: str

    @strawberry.field
    def image_url(self) -> str | None:
        """Public (non-signed) URL for the photo blob."""
        blob = self.__dict__.get("image")
        if blob is None:
            try:
                blob = getattr(self, "image", None)
            except Exception:
                return None
        return profile_file_url(blob)


@strawberry_django.type(models.AmbassadorEvent)
class AmbassadorEventType(Node):
    uuid: str
    is_approved: bool
    ambassador: Ambassador
    event: Event
    tenant_id: strawberry.ID
    event_id: strawberry.ID
    created_at: str
    updated_at: str
    # Day-before confirmation stamps (null until set) — the /request/view
    # roster derives its chip from the pair: confirmed ✓ / asked-but-
    # silent ⏳ / not asked yet (plain ACCEPTED). Same source of truth as
    # the send_shift_confirmations cron + confirmShift mutation.
    confirmation_requested_at: str | None
    confirmed_at: str | None


@strawberry.type
class MyEarningsStats:
    """Lightweight per-BA earnings snapshot used by the mobile Earnings
    tab. No dollar figures: Spark doesn't own the payroll system. We
    surface a real shift count and the hour estimate so the BA can
    sanity-check their Wingspan/Gusto payouts.
    """

    # Number of approved AmbassadorEvent rows whose event.date falls
    # within the window.
    shifts_count: int
    # Sum of (event.end_time - event.start_time) across those shifts,
    # expressed as decimal hours. None when no shifts are eligible.
    hours_estimate: float | None
    # The lookback window the numbers were computed over.
    within_days: int
    # APPROVED hours: the subset of the above whose recap has been APPROVED
    # (legacy Recap or CustomRecap with approved=True for the BA on that
    # event). This is the "your hours are locked in" number the BA sees once
    # an admin approves their recap — scheduled length, per Kyle's model.
    # `approved_shifts_count` is how many of the completed shifts are
    # recap-approved; `approved_hours` is their summed scheduled length.
    approved_shifts_count: int = 0
    approved_hours: float | None = None


@strawberry.type
class EarningsShiftRow:
    """One completed shift in the BA's earnings breakdown (#194).

    Sourced entirely from AmbassadorEvent + Event — data the BA already
    owns. Deliberately carries NO fabricated dollars: Spark does not own
    payroll (Wingspan does, keyed only by contractor email with no link
    back to a specific shift), so `gross` is always None and
    `payment_status` is always "not_available" until a real payment->shift
    join exists. The mobile UI renders hours/blocks (real) and a neutral
    "Paid via Wingspan" status pill instead of inventing a number.
    """

    # Stable id for React keys / future payment correlation.
    ambassador_event_uuid: strawberry.ID
    event_uuid: strawberry.ID
    # Human label: Event.name, falling back to retailer name.
    venue: str
    # ISO date of the shift (Event.date), e.g. "2026-05-20".
    date: str | None
    start_time: str | None  # ISO datetime
    end_time: str | None    # ISO datetime
    state_code: str | None
    # Decimal hours for THIS shift (end - start). None if either bound
    # is missing. Same math as myEarningsStats, per-row.
    hours: float | None
    # Whole-block proxy used in field-marketing scheduling: ceil(hours/4),
    # min 1 when hours>0. None when hours is None. Pure presentation.
    blocks: int | None
    # ALWAYS None today — see class docstring. Typed so the field can be
    # populated later without a schema change.
    gross: float | None
    # ALWAYS "not_available" today. Enum-ish string the UI maps to a pill:
    # not_available | pending | paid. Kept forward-compatible.
    payment_status: str
    # WORKED hours from the BA's actual clock-in→clock-out on this shift
    # (Attendance). None when they never clocked a full pair. `estimated_hours`
    # True means `worked_hours` fell back to the scheduled length (no clock
    # pair) — the UI shows an "~" so the BA knows it's not their real punch.
    worked_hours: float | None = None
    estimated_hours: bool = False
    # The BA's booked hourly rate for this shift (AmbassadorJob.rate). None
    # when no rate was booked → no estimated pay is shown for the row.
    rate: float | None = None
    # ESTIMATED pay = worked_hours × rate. Honest label, distinct from `gross`
    # (a confirmed Wingspan payout, which Spark still can't see): this is "on
    # track to earn," not "paid." None when hours or rate is missing.
    estimated_pay: float | None = None


@strawberry.type
class MyEarningsBreakdown:
    """Per-shift earnings breakdown for the mobile Earnings tab (#194).

    Header totals (shift count, hours) intentionally mirror
    MyEarningsStats so the screen can show one consistent summary, then
    list the rows that make it up.
    """

    within_days: int
    shifts_count: int
    hours_total: float | None
    # True the moment Spark can show a real per-shift dollar figure /
    # payment status. False today so the UI shows the honest Wingspan
    # explainer instead of empty money columns.
    payments_available: bool
    # Sum of WORKED hours (real clock punches, scheduled fallback) across the
    # rows. Distinct from hours_total (scheduled). None when no rows.
    worked_hours_total: float | None = None
    # Sum of ESTIMATED pay (worked_hours × booked rate) across rows that HAVE a
    # rate. None when no row has a booked rate. `estimated_pay_available` is the
    # UI gate: show the pay column only when at least one shift has a rate.
    estimated_pay_total: float | None = None
    estimated_pay_available: bool = False
    rows: list[EarningsShiftRow]


@strawberry.type
class MyRatingRecent:
    """One recent star rating, BA-facing (#197). `event_name` is the gig
    the rating was about (null for a general, non-gig rating)."""

    score: int
    comment: str | None
    created_at: str
    event_name: str | None


@strawberry.type
class MyRatingSummary:
    """BA-facing ratings + reliability snapshot for the mobile Profile
    card (#197). Read-only; computed live off AmbassadorRating +
    Attendance(clock_in) + Recap. No dollar / PII leakage.
    """

    # ---- ratings ----
    average: float            # mean of ALL ratings (admin + client), 1dp; 0.0 when none
    count: int                # total number of ratings counted into `average`
    recent: list[MyRatingRecent]   # newest 5

    # ---- reliability streak ----
    # Consecutive most-recent completed shifts with an on-time clock-in
    # (clock_time <= start_time + 10m grace) AND a filed recap.
    current_streak: int
    best_streak: int          # longest such run in history (scan-bounded)
    # Did the single most recent completed shift pass the on-time test?
    # None when the BA has no completed shifts yet.
    last_shift_on_time: bool | None


@strawberry.type
class ShiftProduct:
    """One product the BA will be repping on a shift, surfaced on the
    mobile shift-detail "BRAND & PRODUCTS" card. Sourced from
    RequestProduct -> Product on the event's parent Request. Read-only:
    admins manage products in the existing request flows.
    """

    # The events.Product id — used as `productId` when the BA submits
    # per-SKU sampled quantities (recap productSamples).
    id: strawberry.ID
    name: str
    # Public (non-signed) URL for the product image, via utils.gcs
    # public_url — same resolution the web Product type uses. None when
    # the product has no image uploaded.
    image_url: str | None = None


@strawberry.type
class ShiftContext:
    """Brand / project / product context for a single shift, shown on the
    mobile shift-detail screen next to the pre-shift briefing (#191).

    Purely additive read-only display: every field is derived from the
    event's parent Request (Request.client / client_name, Request.notes,
    and RequestProduct -> Product). The editable surfaces stay where they
    already are — admins edit brand + products in the request flows, and
    the free-form shift text is the existing briefing builder. Resolves
    gracefully to null fields + an empty product list when the event has
    no request attached.
    """

    # Request.client.name, falling back to Request.client_name. None when
    # neither is set.
    brand_name: str | None = None
    products: list[ShiftProduct] = strawberry.field(default_factory=list)
    # Request.notes — free-form project notes. None / empty when unset.
    project_notes: str | None = None
    # GPS mileage tracker — when track_mileage is True the mobile shift
    # screen shows a Start/Stop "Track mileage" control (rate in $/mile).
    # event_uuid is what the start/stop/breadcrumb mutations key on.
    track_mileage: bool = False
    mileage_rate: float | None = None
    event_uuid: str | None = None


@strawberry.type
class FileTypeDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    file_type: FileType | None = None


@strawberry_django.type(models.AmbassadorInvitation)
class AmbassadorInvitationType(Node):
    uuid: str
    email: str
    token: str
    expires_at: str
    is_used: bool
    used_at: str | None
    invited_by_id: strawberry.ID
    tenant_id: strawberry.ID
    ambassador_id: strawberry.ID | None
    created_at: str
    updated_at: str


@strawberry.type
class PublicAmbassadorCreationResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador: Ambassador | None = None
    activation_token: str | None = None


@strawberry.type
class AmbassadorInvitationResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    invitation: AmbassadorInvitationType | None = None


@strawberry.type
class AcceptInvitationResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador: Ambassador | None = None
    activation_token: str | None = None


@strawberry.type
class ApproveAmbassadorResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador: Ambassador | None = None


@strawberry.type
class DisableAmbassadorResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador: Ambassador | None = None


@strawberry.type
class RegenerateAmbassadorPasswordResult:
    ambassador_id: strawberry.ID | None = None
    email: str | None = None
    success: bool
    message: str


@strawberry.type
class RegenerateAmbassadorPasswordsResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    results: list[RegenerateAmbassadorPasswordResult] | None = None


@strawberry.type
class CreateAmbassadorResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador: Ambassador | None = None


@strawberry.type
class UpdateAmbassadorResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador: Ambassador | None = None


@strawberry.type
class DeleteInvitationResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None


@strawberry_django.type(models.AmbassadorReview)
class AmbassadorReviewType(Node):
    uuid: str
    review: str | None
    score: int | None
    ambassador_id: strawberry.ID | None
    client_id: strawberry.ID | None
    tenant_id: strawberry.ID | None
    created_at: str
    updated_at: str


@strawberry.type
class CreateAmbassadorReviewResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador_review: AmbassadorReviewType | None = None


@strawberry.type
class UpdateAmbassadorReviewResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador_review: AmbassadorReviewType | None = None


@strawberry.type
class DeleteAmbassadorReviewResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None


@strawberry_django.type(models.AmbassadorRating)
class AmbassadorRatingType(Node):
    """A single 1-5 star rating left for a BA on a gig.

    `by_client` distinguishes a client-submitted rating from an Ignite
    admin one — the query layer uses it to hide client ratings from
    other clients. `rater_name` is a convenience for the UI timeline.
    """

    uuid: str
    score: int
    comment: str | None
    by_client: bool
    ambassador_id: strawberry.ID
    event_id: strawberry.ID | None
    tenant_id: strawberry.ID | None
    created_at: str
    updated_at: str

    @strawberry.field
    async def rater_name(self) -> str:
        """Display name of whoever left the rating (first+last, else email)."""

        def _name(obj):
            u = obj.created_by
            if u is None:
                return ""
            full = " ".join(
                filter(None, [getattr(u, "first_name", ""), getattr(u, "last_name", "")])
            ).strip()
            return full or getattr(u, "email", "") or ""

        return await sync_to_async(_name)(self)


@strawberry.type
class RateAmbassadorResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador_rating: AmbassadorRatingType | None = None
    # Recomputed BA-level aggregate so the UI can update the star
    # average without a refetch. `ambassador_average` is the mean of
    # all ratings (admin + client); `ambassador_rating_count` is the
    # total number of ratings counted into it.
    ambassador_average: float = 0.0
    ambassador_rating_count: int = 0


@strawberry_django.type(models.AmbassadorNote)
class AmbassadorNoteType(Node):
    uuid: str
    note: str
    ambassador_id: strawberry.ID
    tenant_id: strawberry.ID
    created_by_id: strawberry.ID
    updated_by_id: strawberry.ID | None
    created_at: str
    updated_at: str


@strawberry.type
class CreateAmbassadorNoteResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador_note: AmbassadorNoteType | None = None


@strawberry.type
class UpdateAmbassadorNoteResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador_note: AmbassadorNoteType | None = None


@strawberry.type
class DeleteAmbassadorNoteResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None


@strawberry_django.type(models.Skill)
class SkillType(Node):
    uuid: str
    name: str
    created_at: str
    updated_at: str


@strawberry.type
class CreateSkillResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    skill: SkillType | None = None


@strawberry.type
class UpdateSkillResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    skill: SkillType | None = None


@strawberry.type
class DeleteSkillResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None


@strawberry_django.type(models.AmbassadorSkill)
class AmbassadorSkillType(Node):
    uuid: str
    ambassador_id: strawberry.ID
    skill_id: strawberry.ID
    skill: SkillType
    created_at: str
    updated_at: str


@strawberry.type
class CreateAmbassadorSkillResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador_skill: AmbassadorSkillType | None = None


@strawberry.type
class DeleteAmbassadorSkillResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None


@strawberry_django.type(models.AmbassadorFile)
class AmbassadorFileType(Node):
    uuid: str
    name: str
    main_resume: bool
    profile_pic: bool
    is_public: bool
    ambassador_id: strawberry.ID
    file_type: FileType | None
    created_at: str
    updated_at: str

    @strawberry_django.field(name="url", only=["url"])
    def file_url(self) -> str | None:
        """The saved address; one in our own store becomes a fresh link."""
        return healed_link(getattr(self, "url", None), BA_PROFILE_FOLDERS, durable=False)


@strawberry_django.type(models.AmbassadorTrait)
class AmbassadorTraitType(Node):
    uuid: str
    ambassador_id: strawberry.ID
    user_id: strawberry.ID
    created_at: str
    updated_at: str


@strawberry_django.type(models.AmbassadorWorkHistory)
class AmbassadorWorkHistoryType(Node):
    uuid: str
    ambassador_id: strawberry.ID
    user_id: strawberry.ID
    created_at: str
    updated_at: str


@strawberry.type
class AmbassadorProfile:
    ambassador: Ambassador
    reviews: list[AmbassadorReviewType]
    files: list[AmbassadorFileType]
    traits: list[AmbassadorTraitType]
    skills: list[AmbassadorSkillType]
    notes: list[AmbassadorNoteType]
    work_history: list[AmbassadorWorkHistoryType]


@strawberry.type
class UpsertAmbassadorProfileResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    profile: AmbassadorProfile | None = None


@strawberry.type
class BaSelfProfileType:
    """The authenticated BA's own profile, as the mobile app reads/writes
    it (me { ambassador { ... } } and updateBaProfile.ambassador).

    Field names are the camelCase contract the mobile client already
    speaks. city/state/zip are resolved from the BA's Location where one
    exists (state.code, location.zip); city has no column so it's None
    unless the app stored it elsewhere. `about` mirrors `bio`.
    """

    id: strawberry.ID
    first_name: str | None = None
    last_name: str | None = None
    phone: str | None = None
    address: str | None = None
    city: str | None = None
    state: str | None = None
    zip: str | None = None
    shirt_size: str | None = None
    about: str | None = None
    bio: str = ""
    college: str = ""
    in_college: bool = False
    headshot_url: str | None = None
    resume_url: str | None = None
    photos: list[AmbassadorPhotoType] = strawberry.field(default_factory=list)
    # True once the BA has the essentials filled (name + phone + address).
    # Drives the "finish setup" nudge on the mobile profile AND the
    # onboarding gate that routes to CreateProfileScreen on login. Must
    # match what mobile onboarding actually REQUIRES: bio is an optional
    # field there ("A short bio (optional)"), so requiring it here left
    # every BA who skipped it stuck re-onboarding on each login — the
    # flag never flipped true. Keep this in lockstep with the mobile
    # CreateProfileScreen required-field set.
    profile_complete: bool = False

    @classmethod
    def from_ambassador(cls, ambassador, photos=None) -> "BaSelfProfileType":
        user = getattr(ambassador, "user", None)
        location = getattr(ambassador, "location", None)
        state_obj = getattr(location, "state", None) if location else None
        bio = ambassador.bio or (ambassador.about_me or "")
        first = (getattr(user, "first_name", None) if user else None) or None
        last = (getattr(user, "last_name", None) if user else None) or None
        phone = ambassador.phone or None
        address = ambassador.address or None
        complete = bool(first and phone and address)
        return cls(
            id=strawberry.ID(str(ambassador.id)),
            first_name=first,
            last_name=last,
            phone=phone,
            address=address,
            city=None,
            state=getattr(state_obj, "code", None) if state_obj else None,
            zip=getattr(location, "zip", None) if location else None,
            shirt_size=ambassador.t_shirt_size or None,
            about=bio or None,
            bio=bio,
            college=ambassador.college or "",
            in_college=bool(ambassador.in_college),
            headshot_url=profile_file_url(ambassador.headshot),
            resume_url=profile_file_url(ambassador.resume),
            photos=photos or [],
            profile_complete=complete,
        )


@strawberry.type
class UpdateBaProfileResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador: BaSelfProfileType | None = None


@strawberry.type
class GigHistoryRow:
    """One past/assigned gig in a BA's history, aggregated from
    AmbassadorEvent -> Event (+ Request/Retailer/State). This is the
    "ambassador-events aggregation" the web talent page was waiting on.

    Read-only display shape — every field derives from data the system
    already owns. Mirrors the EarningsShiftRow aggregation precedent.
    """

    ambassador_event_uuid: strawberry.ID
    event_uuid: strawberry.ID
    # Brand / client the gig was for: Request.client.name, falling back
    # to Request.client_name, then the event's retailer name. None when
    # none resolves.
    brand_name: str | None = None
    # Human venue label: Event.name, falling back to the retailer name.
    venue: str | None = None
    city: str | None = None
    state_code: str | None = None
    # ISO date of the gig (Event.date), e.g. "2026-05-20".
    date: str | None = None
    # Whether the BA's roster row was approved (assigned/worked) vs a
    # pending application.
    is_approved: bool = False
    # "worked" when the gig date is in the past and approved; otherwise
    # "upcoming" (approved, future) or "pending" (not approved).
    status: str = "pending"


@strawberry.type
class AmbassadorBrandCertType:
    id: strawberry.ID
    tenant_id: strawberry.ID
    tenant_name: str
    quiz_version: int
    current_version: int
    status: str  # "certified" | "needs_recert"
    certified_at: str
    expires_at: str | None = None
    score_correct: int = 0
    score_total: int = 0


@strawberry.type
class AmbassadorProfileDetail:
    """Full BA profile for the admin/client pop-up (clients schema).

    Tenant-scoped at the resolver: an admin only opens BAs reachable in
    their active tenant. Carries the contact PII (email + phone) the
    admin needs to reach the BA — this is the tenant's own roster, an
    expected disclosure. Stats (rating / on-time / jobs) are computed
    live, reusing the same reliability math as the mobile rating card.
    """

    ambassador: Ambassador
    # ---- identity / contact ----
    full_name: str
    email: str | None = None
    phone: str | None = None
    # ---- profile content ----
    bio: str = ""
    college: str = ""
    in_college: bool = False
    headshot_url: str | None = None
    resume_url: str | None = None
    photos: list[AmbassadorPhotoType] = strawberry.field(default_factory=list)
    gig_history: list[GigHistoryRow] = strawberry.field(default_factory=list)
    brand_certifications: list[AmbassadorBrandCertType] = strawberry.field(default_factory=list)
    # ---- stats ----
    # Mean of ALL ratings (admin + client), 1dp; 0.0 when none.
    rating_average: float = 0.0
    rating_count: int = 0
    # Total approved gigs (all-time) — the "JOBS" stat on the card.
    jobs_count: int = 0
    # Share of completed shifts with an on-time clock-in, 0-100; None
    # when the BA has no completed shifts to measure.
    on_time_rate: float | None = None
    # ---- reliability (completed vs dropped, + claimed) ----
    # Dependability score 0-100, or None when the BA has no shift history
    # yet (label "New"). Computed by ambassadors.reliability: completed +
    # claimed shifts over completed + claimed + dropped. Same signal used to
    # order open-shift alerts most-reliable-first.
    reliability_score: int | None = None
    reliability_label: str = "New"
    completed_shifts: int = 0
    dropped_shifts: int = 0
    claimed_shifts: int = 0


@strawberry_django.type(models.AttendanceType)
class AttendanceType(Node):
    uuid: str
    name: str
    slug: str | None
    created_at: str
    updated_at: str


@strawberry.type
class AttendanceTypeDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    attendance_type: AttendanceType | None = None


@strawberry_django.type(models.AttendanceStatus)
class AttendanceStatus(Node):
    uuid: str
    name: str
    slug: str | None
    tenant_id: strawberry.ID | None
    created_at: str
    updated_at: str


@strawberry.type
class AttendanceStatusDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    attendance_status: AttendanceStatus | None = None


@strawberry_django.type(models.Source)
class Source(Node):
    uuid: str
    name: str
    created_at: str
    updated_at: str


@strawberry.type
class SourceDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    source: Source | None = None


@strawberry_django.type(models.Attendance)
class Attendance(Node):
    uuid: str
    clock_time: str
    coordinates: list[float] | None = strawberry_django.field(
        only=["coordinates", "ambassador_id"],
        extensions=[BaPrivate(owner="ambassador_id")],
    )
    ambassador_id: strawberry.ID | None
    job_id: strawberry.ID | None
    event_id: strawberry.ID | None
    attendace_type_id: strawberry.ID | None
    attendace_type: AttendanceType | None
    attendance_status_id: strawberry.ID | None
    attendance_status: AttendanceStatus | None
    source_id: strawberry.ID | None
    timezone_id: strawberry.ID | None
    created_at: str
    updated_at: str

    @strawberry.field
    async def ambassador(self) -> Ambassador | None:
        """Return the ambassador who submitted the attendance."""
        return await sync_to_async(lambda obj: obj.ambassador)(self)

    @strawberry.field(extensions=[BaPrivate(owner="ambassador_id")])
    async def geofence_mismatch_miles(self) -> float | None:
        """Miles beyond the venue geofence threshold when clocked in out of bounds."""
        def _calc(obj):
            from ambassadors.geofence import geofence_mismatch_miles as _calc_mismatch

            ev = getattr(obj, "event", None) if getattr(obj, "event_id", None) else None
            return _calc_mismatch(getattr(obj, "coordinates", None), ev)

        return await sync_to_async(_calc)(self)


@strawberry.type
class AttendanceDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    attendance: Attendance | None = None


@strawberry_django.type(models.GroupType)
class GroupType(Node):
    uuid: str
    name: str
    created_at: str
    updated_at: str


@strawberry.type
class GroupTypeResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    group_type: GroupType | None = None


@strawberry_django.type(models.UserGroup)
class UserGroup(Node):
    uuid: str
    user: SparkUserType = strawberry_django.field(extensions=[MarksBaUser()])
    ambassador: Ambassador | None


@strawberry_django.type(models.AmbassadorGroup)
class AmbassadorGroup(Node):
    uuid: str
    name: str
    description: str | None
    private: bool
    group_type: GroupType
    tenant_id: strawberry.ID
    created_at: str
    updated_at: str
    members: list[UserGroup]


@strawberry.type
class AmbassadorGroupResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador_group: AmbassadorGroup | None = None


@strawberry.type
class AddAmbassadorsToGroupResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    members: list[UserGroup] | None = None


@strawberry.type
class RegisterPushTokenResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class OAuthTokenType:
    """Mirrors the gqlauth TokenType shape mobile expects."""

    token: str
    refresh_token: str | None = None


@strawberry.type
class OAuthUserType:
    uuid: strawberry.ID
    email: str
    first_name: str | None = None
    last_name: str | None = None


@strawberry.type
class InviteAmbassadorToShiftResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    ambassador_event_uuid: strawberry.ID | None = None


@strawberry.type
class CancelShiftInviteResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    # The deleted row's uuid, echoed back so the front-end can update
    # its local cache without re-fetching the roster.
    ambassador_event_uuid: strawberry.ID | None = None


@strawberry.type
class RespondToShiftOfferResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    accepted: bool = False


@strawberry.type
class BulkInviteResponse:
    """Result of a bulk shift-invite.

    `invited` counts BAs for whom a fresh AmbassadorEvent was created
    (and the offer push fired); `skipped` counts those that were already
    invited or hit a per-BA error. `success` is True when at least one
    BA was newly invited.
    """

    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    invited: int = 0
    skipped: int = 0


@strawberry.type
class ShiftOfferDetails:
    """Slim shape for the mobile ShiftOfferScreen — just what the
    BA needs to decide. Avoids pulling the full AmbassadorEvent /
    Event graph when most of it isn't shown."""

    ambassador_event_uuid: strawberry.ID
    event_uuid: strawberry.ID
    event_name: str
    venue: str | None
    address: str | None
    date: str | None
    start_time: str | None
    end_time: str | None
    state_code: str | None
    is_approved: bool
    # [latitude, longitude] from Event.coordinates. None when the
    # event hasn't been geocoded yet (admin can still see the address
    # on the card; map view falls back to address-only). Mobile uses
    # this on ShiftDetailScreen to drop a venue pin + launch the
    # native maps app with directions. Defaulted so existing callsites
    # (myPendingOffers, single shift-offer lookup) don't need to pass
    # them — only my_upcoming_shifts populates them today.
    latitude: float | None = None
    longitude: float | None = None
    # Pre-formatted, human-readable date/time labels in the EVENT's
    # timezone (the venue's local time), so the mobile client renders
    # them verbatim instead of converting the raw datetimes against the
    # device clock — which showed a NY 10:30 PM shift as 5:30 AM on a CA
    # phone. Formatting is DST-aware via utils.tz.apply_dst_aware_offset
    # (same helper the email/recap formatters use); falls back to
    # server/local time when the event has no resolvable timezone.
    # Emitted as camelCase: dateLabel / startLabel / endLabel. Examples:
    #   date_label  → "Tue, May 28"
    #   start_label → "10:15 PM"
    #   end_label   → "10:30 PM"
    # Defaulted so existing callsites (shift_offer, my_pending_offers)
    # that don't populate them keep working unchanged.
    date_label: str | None = None
    start_label: str | None = None
    end_label: str | None = None
    # ISO timestamp of the BA's latest clock-in for this event (active
    # shifts only) — lets the app show clocked-in state + "File recap"
    # instead of re-offering Clock in after every reload.
    clocked_in_at: str | None = None
    # Day-before confirmation state (AmbassadorEvent stamps, ISO 8601).
    # Mobile shows the "Confirm you're in" button when requested-but-not-
    # confirmed and the green confirmed chip once stamped. Defaulted so
    # callsites that don't populate them (pending offers, single-offer
    # lookup) keep working unchanged.
    confirmation_requested_at: str | None = None
    confirmed_at: str | None = None


@strawberry.type
class LocationPingType:
    """Slim shape — what the Today map actually renders."""

    uuid: strawberry.ID
    lat: float
    lng: float
    accuracy_meters: float | None
    recorded_at: str
    source: str
    ambassador_uuid: strawberry.ID
    ambassador_name: str
    event_uuid: strawberry.ID
    event_name: str


@strawberry.type
class LocationPingResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class MileageBreadcrumbType:
    """One GPS point on a mileage trip — for rendering the trail on a map."""

    lat: float
    lng: float
    accuracy_meters: float | None = None
    recorded_at: str | None = None


@strawberry.type
class MileageSessionType:
    """A BA's mileage trip for a gig (Start -> Stop). `breadcrumbs` is the
    ordered GPS trail; `total_miles` + `reimbursement_amount` are set on stop."""

    uuid: str
    status: str
    started_at: str | None = None
    ended_at: str | None = None
    total_miles: float | None = None
    rate_per_mile: float | None = None
    reimbursement_amount: float | None = None
    breadcrumb_count: int = 0
    # Who + which gig — populated on the admin viewer.
    ambassador_name: str | None = None
    ambassador_uuid: str | None = None
    event_uuid: str | None = None
    breadcrumbs: list[MileageBreadcrumbType] = strawberry.field(
        default_factory=list
    )
    # Road-snapped route from OSRM map-matching: ordered [lat, lng] points
    # following the streets driven ("where they drove"). Falls back to the
    # raw GPS trail when matching was unavailable. route_source is "osrm"
    # (matched road distance) or "gps" (haversine over breadcrumbs).
    route: list[list[float]] = strawberry.field(default_factory=list)
    route_source: str | None = None


@strawberry.type
class MileageSessionResponse:
    success: bool
    message: str
    session: MileageSessionType | None = None
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class EventMileageSummary:
    """Per-gig rollup across all BAs' completed trips — for the admin
    Job/Event view: total miles + total reimbursement + the sessions."""

    event_uuid: str
    total_miles: float = 0.0
    total_reimbursement: float = 0.0
    session_count: int = 0
    sessions: list[MileageSessionType] = strawberry.field(default_factory=list)
    # The gig's current mileage config, so the admin panel can render the
    # enable toggle + rate from this one query (no second lookup).
    track_mileage: bool = False
    mileage_rate: float | None = None


@strawberry.type
class OAuthSignInResponse:
    """Response for the mobile appleSignIn / googleSignIn mutations.

    Shape mirrors what the LoginScreen consumes:
        { token { token, refreshToken }, user { uuid, email, firstName, lastName } }
    Plus a ``success`` / ``message`` envelope so we can surface
    verification errors without throwing.
    """

    success: bool
    message: str
    token: OAuthTokenType | None = None
    user: OAuthUserType | None = None
    # True when no account matched the SSO email and the client asked us
    # not to auto-create (create_if_missing=false) — the app shows a
    # "were you invited? sign in with that email" prompt instead of
    # silently forking an empty duplicate account.
    new_account_required: bool = False
    is_new_account: bool = False
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class NotificationItem:
    """One row in the mobile Notifications inbox — a push we recorded for this
    BA. ``data_json`` is the original push payload (screen + ids) JSON-encoded
    so the client can deep-link the tap; ``kind`` is a coarse category for the
    row icon."""

    uuid: strawberry.ID
    title: str
    body: str
    kind: str
    data_json: str | None
    read: bool
    created_at: str


@strawberry.type
class PushPreferences:
    """The BA's per-category push opt-ins. True = send (the default). Mirrors
    the discretionary categories on the ``PushPreference`` model; transactional
    pushes are never gated and aren't represented here."""

    shift_offers: bool
    reminders: bool
    chat: bool
    pay: bool
    gigs: bool


@strawberry.type
class OpenShiftItem:
    """A dropped shift the current BA can claim from the "Open shifts" board.
    ``open_shift_uuid`` is the claimable OpenShift row (pass it to
    claimOpenShift), not the event uuid."""

    open_shift_uuid: strawberry.ID
    event_uuid: strawberry.ID
    event_name: str
    venue: str | None
    address: str | None
    start_time: str | None
    end_time: str | None
    state_code: str | None


@strawberry.type
class BaActivationRow:
    """One booked BA's activation state for the admin dashboard — has the
    person actually signed into the account we booked their shifts on?"""

    ambassador_uuid: strawberry.ID
    name: str
    email: str
    phone: str | None
    last_login: str | None
    signed_in: bool
    bookings: int
    next_shift: str | None


@strawberry.type
class ResendBaWelcomeResponse:
    success: bool
    message: str
