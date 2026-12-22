from uuid6 import uuid7

from django.db import models
from django.db.models.functions import Lower
from django.conf import settings
from django.contrib.postgres.fields import ArrayField

from tenants.models import Tenant
from events.models import Client, Event, Location, TimeZone
from ambassadors.managers import (
    AmbassadorManager,
    AmbassadorInvitationManager,
    AmbassadorReviewManager,
    SkillManager,
    AmbassadorSkillManager,
    AmbassadorGroupManager,
    UserGroupManager,
)
from utils.models import Asyncable


class FileType(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=100, null=False)
    extension = models.CharField(max_length=10, null=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="files_types_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="files_types_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class Ambassador(Asyncable, models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    rating = models.IntegerField(default=0)
    address = models.TextField(null=True)
    phone = models.CharField(max_length=100, null=True)
    # Shift texts (pre-shift reminder, missing-recap reminders). True once
    # the person asked not to be texted; no shift text is sent after that.
    sms_opt_out = models.BooleanField(default=False)
    about_me = models.TextField(null=True)
    # BA TALENT profile fields (#talent). `bio` is the BA-authored
    # free-text blurb shown on the admin profile pop-up + mobile "You"
    # screen. It coexists with the legacy `about_me`: the BA self-edit
    # mutation keeps both in sync (writes to bio, mirrors to about_me)
    # so older surfaces that still read about_me don't go blank.
    bio = models.TextField(blank=True, default="")
    # School the BA attends / attended. Indexed because the talent
    # search filters on it (college=__icontains) for campus staffing.
    college = models.CharField(max_length=255, blank=True, default="", db_index=True)
    # "Currently attending" — the searchable flag admins use to pull
    # the in-college student pool for campus activations.
    in_college = models.BooleanField(default=False)
    # GCS blob PATH (not a signed URL) for the BA's headshot — single,
    # uploaded via the getUploadUrl→PUT flow then stored here. Served
    # via utils.gcs.public_url. Mirrors documents.AmbassadorDocument.file.
    headshot = models.CharField(max_length=1024, blank=True, default="")
    # GCS blob PATH for the BA's résumé (PDF), single. Same convention.
    resume = models.CharField(max_length=1024, blank=True, default="")
    coordinates = ArrayField(
        models.FloatField(),
        size=2,
        default=list,
    )
    is_active = models.BooleanField(default=False)
    location = models.ForeignKey(
        Location, on_delete=models.RESTRICT, null=True, related_name="ambassador"
    )
    t_shirt_size = models.CharField(max_length=100, null=True)

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassadors_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    objects = AmbassadorManager()

    class Meta:
        indexes = [
            models.Index(fields=["is_active"]),
            models.Index(fields=["user", "is_active"]),
        ]


class AmbassadorInvitation(Asyncable, models.Model):
    """Model to track ambassador invitations sent by clients or spark-admins."""

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    email = models.EmailField(null=False)
    token = models.CharField(max_length=255, unique=True, null=False)
    expires_at = models.DateTimeField(null=False)
    is_used = models.BooleanField(default=False)
    used_at = models.DateTimeField(null=True)

    # Who created the invitation (client or spark-admin)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_invitations_sent",
    )

    # Tenant for which the ambassador is being invited
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_invitations",
    )

    # The ambassador created from this invitation (if used)
    ambassador = models.ForeignKey(
        "Ambassador",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invitation",
    )
    # If the user is invited to a specific job, we need to ensure that.
    job = models.ForeignKey(
        "jobs.Job",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invitations",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_invitations_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassador_invitations_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    objects = AmbassadorInvitationManager()

    class Meta:
        indexes = [
            models.Index(fields=["email", "is_used"]),
            models.Index(fields=["email", "is_used", "expires_at"]),
            models.Index(fields=["token"]),
            models.Index(fields=["expires_at"]),
        ]

    @property
    def accept_url(self):
        return f"{settings.AMBASSADOR_FRONTEND_URL}/invitations/?token={self.token}"

    def is_usable(self, raise_exception: bool = False):
        from django.utils import timezone

        now = timezone.now()
        message: str = ""
        if self.expires_at <= now:
            message = "This invitation has expired."
        if self.is_used:
            message = "This invitation has already been used."

        if raise_exception and message:
            raise ValueError(message)
        return message == ""


class AmbassadorReview(Asyncable, models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    review = models.TextField(null=True)
    score = models.IntegerField(null=True)

    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassadors_reviews",
    )

    client = models.ForeignKey(
        Client,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassadors_reviews",
    )

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassadors_reviews",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_reviews_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassadors_reviews_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    objects = AmbassadorReviewManager()

    class Meta:
        verbose_name = "Ambassador Review"
        verbose_name_plural = "Ambassador Reviews"
        unique_together = ("ambassador", "client")


class AmbassadorEvent(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    is_approved = models.BooleanField(default=False)

    # How this booking came to exist. "walkup" rows are self-serve clock-ins
    # created from an event code (see Event.walkup_code) with NO prior
    # assignment; a walk-up by a brand-new account stays is_approved=False
    # (pending admin review) and is excluded from KPI/payroll rollups until an
    # admin confirms it. Everything created before this field existed is
    # "admin". Purely descriptive for the non-walkup values today.
    SOURCE_ADMIN = "admin"
    SOURCE_APPLY = "apply"
    SOURCE_CLAIM = "claim"
    SOURCE_ASSIGN = "assign"
    SOURCE_WALKUP = "walkup"
    SOURCE_CHOICES = [
        (SOURCE_ADMIN, "Admin"),
        (SOURCE_APPLY, "Applied"),
        (SOURCE_CLAIM, "Claimed open shift"),
        (SOURCE_ASSIGN, "Assigned"),
        (SOURCE_WALKUP, "Walk-up"),
    ]
    source = models.CharField(
        max_length=16,
        choices=SOURCE_CHOICES,
        default=SOURCE_ADMIN,
        db_index=True,
    )

    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_events",
    )
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_events",
    )
    event = models.ForeignKey(
        Event,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_events",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_events_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassadors_events_updated_by",
    )

    # Cron dedup stamps. The "your shift starts soon" activation reminder,
    # the "don't forget your recap" nudge, and the "pre-shift checklist" push
    # are all fired by wall-clock crons (events/management/commands/
    # send_activation_reminders.py + send_pre_shift_checklists.py +
    # recaps/management/commands/send_recap_nudges.py, hit via
    # /internal/cron/…), NOT by an RQ scheduler — there's no rqscheduler
    # running in prod. Each cron stamps the matching field the first time it
    # sends so a shift is reminded / nudged exactly once, no matter how often
    # the cron runs.
    activation_reminder_sent_at = models.DateTimeField(null=True, blank=True)
    recap_nudge_sent_at = models.DateTimeField(null=True, blank=True)
    pre_shift_checklist_sent_at = models.DateTimeField(null=True, blank=True)
    # Activation autopilot escalation stage for booked-but-never-signed-in
    # BAs: 0=none, 1=welcome/reset email sent as the shift approached. Kept
    # per-booking so a BA is emailed once per shift, not every cron run.
    activation_nudge_stage = models.PositiveSmallIntegerField(default=0)

    # Day-before confirmation flow ("confirm you're in") — same cron→stamp
    # pattern as the reminders above (send_shift_confirmations command):
    #   confirmation_requested_at — the T-24h confirm push went out
    #   confirmed_at              — BA tapped confirm, or arrived/clocked in
    #                               (showing up IS confirming)
    #   unconfirmed_alerted_at    — the morning-of "still unconfirmed" alert
    #                               email to the Ignite team included this row
    #   no_show_alerted_at        — the after-start "never clocked in" no-show
    #                               alert (BA nudge + Ignite email) fired for it
    confirmation_requested_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    unconfirmed_alerted_at = models.DateTimeField(null=True, blank=True)
    no_show_alerted_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["event", "is_approved"],
                name="amb_ev_event_approved_idx",
            ),
            models.Index(
                fields=["ambassador", "is_approved"],
                name="amb_ev_amb_approved_idx",
            ),
        ]


class AmbassadorFile(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=100, null=False)
    url = models.CharField(max_length=2048, null=True)
    main_resume = models.BooleanField(default=False)
    profile_pic = models.BooleanField(default=False)
    is_public = models.BooleanField(default=False)

    file_type = models.ForeignKey(
        FileType,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassadors_files",
    )
    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_files",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_files_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassadors_files_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class AmbassadorPhoto(models.Model):
    """An event/work photo a BA adds to their TALENT profile gallery.

    Multiple per ambassador (unlike the single `Ambassador.headshot`).
    `image` stores the GCS blob PATH — same getUploadUrl→PUT convention
    as the headshot/résumé and documents.AmbassadorDocument.file —
    served to admins/clients via utils.gcs.public_url. Uploaded by the
    BA from the mobile "You" screen; shown in the web profile pop-up
    gallery.
    """

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.CASCADE,
        null=False,
        related_name="photos",
    )
    # GCS blob path (not a signed URL).
    image = models.CharField(max_length=1024, null=False)
    caption = models.CharField(max_length=255, blank=True, default="")

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassador_photos_created_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["ambassador", "-created_at"]),
        ]

    def __str__(self) -> str:
        return f"photo {self.ambassador_id} {self.image[:32]}"


class AmbassadorTrait(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_traits",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_traits",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_traits_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassadors_traits_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class Skill(Asyncable, models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=50)

    class Meta:
        constraints = [
            # Case-insensitive uniqueness — the DB-level guard behind the
            # dedupe_skills cleanup (createTenant duplicated the global
            # defaults per tenant until #772). If this migration fails on an
            # environment, run `manage.py dedupe_skills --execute` first.
            models.UniqueConstraint(
                Lower("name"),
                name="ambassadors_skill_name_ci_unique",
            )
        ]

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="skill_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="skill_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    objects = SkillManager()


class AmbassadorSkill(Asyncable, models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_skills",
    )
    skill = models.ForeignKey(
        Skill,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_skills",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_skills_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassadors_skills_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    objects = AmbassadorSkillManager()

    class Meta:
        unique_together = ("ambassador", "skill")


class AmbassadorNote(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    note = models.TextField(null=False)

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_notes",
    )
    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_notes",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassadors_notes_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassadors_notes_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class AmbassadorWorkHistory(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_work_histories",
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_work_histories_user",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_work_histories_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambandassador_work_histories_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class AmbassadorEducation(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_educations",
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambasador_educations_user",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_educations_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambasador_educations_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class People(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=100, null=False)

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.RESTRICT,
        null=False,
        related_name="people",
    )
    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.RESTRICT,
        null=False,
        related_name="people",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="people_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="people_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class EventJob(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=50)
    description = models.TextField(null=True)
    rate = models.DecimalField(max_digits=14, decimal_places=4)
    code = models.CharField(max_length=100)
    address = models.CharField(max_length=255)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)

    location = models.ForeignKey(
        Location, on_delete=models.RESTRICT, null=False, related_name="event_jobs"
    )

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.RESTRICT,
        null=False,
        related_name="event_jobs",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="event_jobs_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="event_jobs_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class PeopleJob(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    confirmed = models.BooleanField(default=False)

    people = models.ForeignKey(
        People,
        on_delete=models.RESTRICT,
        null=False,
        related_name="people_jobs",
    )
    event_job = models.ForeignKey(
        EventJob, on_delete=models.RESTRICT, null=False, related_name="people_jobs"
    )

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.RESTRICT,
        null=False,
        related_name="people_jobs",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="people_jobs_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="people_jobs_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class Review(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    description = models.TextField(null=True)
    rate = models.DecimalField(max_digits=14, decimal_places=4)

    people = models.ForeignKey(
        People,
        on_delete=models.RESTRICT,
        null=False,
        related_name="reviews",
    )

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.RESTRICT,
        null=False,
        related_name="reviews",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="reviews_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="reviews_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class AttendanceType(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=50, null=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="attendance_types_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="attendance_types_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class AttendanceStatus(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=50, null=True)

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.RESTRICT,
        null=True,
        related_name="attendance_status",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="attendance_status_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="attendance_status_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class Source(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=255)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="source_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="source_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class Attendance(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    clock_time = models.DateTimeField()
    coordinates = ArrayField(models.FloatField(), size=2, null=True)

    ambassador = models.ForeignKey(
        Ambassador, on_delete=models.RESTRICT, null=True, related_name="attendance"
    )

    job = models.ForeignKey(
        "jobs.Job", on_delete=models.RESTRICT, null=True, related_name="attendance"
    )

    event = models.ForeignKey(
        Event, on_delete=models.RESTRICT, null=True, related_name="attendance"
    )

    attendace_type = models.ForeignKey(
        AttendanceType, on_delete=models.RESTRICT, null=True, related_name="attendance"
    )

    attendance_status = models.ForeignKey(
        AttendanceStatus,
        on_delete=models.RESTRICT,
        null=True,
        related_name="attendance",
    )

    source = models.ForeignKey(
        Source,
        on_delete=models.RESTRICT,
        null=True,
        related_name="attendance",
    )

    timezone = models.ForeignKey(
        TimeZone,
        on_delete=models.RESTRICT,
        null=True,
        related_name="attendance",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="attendance_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="attendance_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["event", "-clock_time"],
                name="amb_att_ev_clock_desc_idx",
            ),
        ]


# Models Related to the Ambassador Groups
class GroupType(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=255)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="group_types_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="group_types_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


class AmbassadorGroup(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=255)
    description = models.TextField(null=True)
    private = models.BooleanField(default=False)
    group_type = models.ForeignKey(
        GroupType,
        on_delete=models.RESTRICT,
        null=False,
        related_name="groups",
    )

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.RESTRICT,
        null=False,
        related_name="groups",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="groups_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="groups_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    objects = AmbassadorGroupManager()

    def __str__(self):
        return self.name


class AmbassadorGroupJob(models.Model):
    """Pivot table to store explicit group-job assignment."""

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    group = models.ForeignKey(
        AmbassadorGroup,
        on_delete=models.RESTRICT,
        null=False,
        related_name="job_links",
    )
    job = models.ForeignKey(
        "jobs.Job",
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_group_links",
    )
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_group_links",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_group_jobs_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassador_group_jobs_updated_by",
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["group", "job"],
                name="unique_ambassador_group_job",
            )
        ]


class UserGroup(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="user_groups",
    )
    group = models.ForeignKey(
        AmbassadorGroup,
        on_delete=models.RESTRICT,
        null=False,
        related_name="members",
    )
    # ambassador is optional because it will be set when the user accepts the invite.
    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="ambassador_groups",
    )

    objects = UserGroupManager()

    def __str__(self):
        return f"{self.user.username} - {self.group.name}"


class PushDevice(models.Model):
    """A registered Expo push token for a user device.

    A user may have many devices (phone + tablet, multiple installs). The
    token is unique per install — re-registering with the same token is
    idempotent (we just bump `updated_at` + the device metadata).

    `is_active` is flipped off when the Expo push relay tells us the
    token is invalid (DeviceNotRegistered receipt). The mobile client
    overwrites the row by re-registering on next launch.
    """

    PLATFORM_CHOICES = (
        ("ios", "iOS"),
        ("android", "Android"),
        ("web", "Web"),
    )

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=False,
        related_name="push_devices",
    )
    token = models.CharField(max_length=255, unique=True, db_index=True)
    platform = models.CharField(max_length=20, choices=PLATFORM_CHOICES)
    device_name = models.CharField(max_length=255, null=True, blank=True)
    app_version = models.CharField(max_length=40, null=True, blank=True)

    is_active = models.BooleanField(default=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["user", "is_active"]),
        ]

    def __str__(self):
        return f"{self.user_id}:{self.platform}:{self.token[:12]}…"


class LocationPing(models.Model):
    """A single GPS reading from a BA's mobile app during an active shift.

    The spark-mobile activation tracker pings here every 2 minutes (or
    on 50m movement, whichever comes first) while the BA is inside the
    activation window — from clock-in through clock-out + 15 min grace.

    Used by the web admin "Today, on the ground" map to render live BA
    pins, and by ops to retro-audit whether a BA was actually on-site
    during the shift.
    """

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.CASCADE,
        null=False,
        related_name="location_pings",
    )
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        null=False,
        related_name="location_pings",
    )

    lat = models.FloatField()
    lng = models.FloatField()
    accuracy_meters = models.FloatField(null=True, blank=True)
    # ISO-ish timestamp from the device when the GPS reading was taken.
    # Separate from created_at (server clock) so we can compute
    # "freshness" without trusting the server time.
    recorded_at = models.DateTimeField(db_index=True)

    SOURCE_CHOICES = (
        ("foreground", "Foreground"),
        ("background", "Background"),
        ("clock_in", "Clock-in"),
        ("clock_out", "Clock-out"),
    )
    source = models.CharField(
        max_length=20, choices=SOURCE_CHOICES, default="background"
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    class Meta:
        indexes = [
            # "latest ping per BA in the last N minutes" is the hot query.
            models.Index(fields=["ambassador", "-recorded_at"]),
            models.Index(fields=["event", "-recorded_at"]),
        ]

    def __str__(self):
        return f"ping {self.ambassador_id}@{self.event_id} {self.recorded_at}"


class MileageSession(models.Model):
    """One BA-tracked driving trip for a gig — a single Start -> Stop.

    A BA can log MULTIPLE sessions per event (drive out, drive back,
    store-to-store); each is its own row and the per-gig total is the sum of
    completed sessions' `total_miles`. The GPS trail hangs off
    `MileageBreadcrumb`; `total_miles` is the haversine sum over those points,
    computed on stop. Only created when the event has `track_mileage=True`.

    Reimbursement = total_miles * rate_per_mile, where the rate is snapshotted
    from the event at stop time so later rate edits don't rewrite history.
    Separate from LocationPing (clock-in presence) on purpose — this is the
    drive, not on-site attendance.
    """

    STATUS_ACTIVE = "active"
    STATUS_COMPLETED = "completed"
    STATUS_CANCELED = "canceled"
    STATUS_CHOICES = (
        (STATUS_ACTIVE, "Active"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_CANCELED, "Canceled"),
    )

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="mileage_sessions",
    )
    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.CASCADE,
        null=False,
        related_name="mileage_sessions",
    )
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        null=False,
        related_name="mileage_sessions",
    )

    status = models.CharField(
        max_length=12, choices=STATUS_CHOICES,
        default=STATUS_ACTIVE, db_index=True,
    )
    # auto_now_add doubles as the start time — a session row is created the
    # moment the BA taps Start.
    started_at = models.DateTimeField(auto_now_add=True, editable=False)
    ended_at = models.DateTimeField(null=True, blank=True)

    # Great-circle miles summed across this session's breadcrumbs, set on
    # stop. Null while active.
    total_miles = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
    )
    # $/mile snapshot at stop (from Event.mileage_rate). Null = miles-only.
    # 3 decimals to match Event.mileage_rate (e.g. $0.725/mile).
    rate_per_mile = models.DecimalField(
        max_digits=6, decimal_places=3, null=True, blank=True,
    )
    reimbursement_amount = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
    )

    # Road-snapped route from OSRM map-matching, set on stop: an ordered list
    # of [lat, lng] points following the streets driven ("where they drove").
    # Null/empty when matching was unavailable and we fell back to the raw
    # GPS trail. route_source records which path total_miles came from:
    # "osrm" (matched road distance) or "gps" (haversine over breadcrumbs).
    route = models.JSONField(null=True, blank=True)
    route_source = models.CharField(max_length=12, blank=True, default="")

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["ambassador", "event", "status"]),
            models.Index(fields=["event", "-started_at"]),
        ]

    def __str__(self):
        return f"mileage {self.ambassador_id}@{self.event_id} {self.status}"


class MileageBreadcrumb(models.Model):
    """A single GPS point in a MileageSession's trail. The mobile app pushes
    these (batched) while a session is active; `total_miles` is the haversine
    sum over the ordered points."""

    id = models.BigAutoField(primary_key=True)
    session = models.ForeignKey(
        MileageSession,
        on_delete=models.CASCADE,
        null=False,
        related_name="breadcrumbs",
    )
    lat = models.FloatField()
    lng = models.FloatField()
    accuracy_meters = models.FloatField(null=True, blank=True)
    # Device clock when the reading was taken — ordering key for the trail.
    recorded_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    class Meta:
        ordering = ["recorded_at", "id"]
        indexes = [
            models.Index(fields=["session", "recorded_at"]),
        ]

    def __str__(self):
        return f"crumb {self.session_id} {self.recorded_at}"


class AmbassadorRating(models.Model):
    """A 1-5 star rating (with optional comment) for a BA's work on a gig.

    Both Ignite admins and client users can rate. The `by_client` flag
    is captured at create time from the rater's role and drives
    visibility: client-authored ratings are surfaced only to Ignite
    (admins see everything; a client sees only the ratings they wrote).
    The `rateAmbassador` mutation recomputes the rounded mean of *all*
    ratings into the denormalized `Ambassador.rating` after each write.

    `event` is the gig the rating is about. Nullable so a general,
    non-gig rating from the BA detail page is still possible; the
    unique constraint keeps one rating per (ambassador, event, rater)
    so re-rating updates rather than stacks.
    """

    SCORE_MIN = 1
    SCORE_MAX = 5

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.CASCADE,
        null=False,
        related_name="ratings",
    )
    event = models.ForeignKey(
        Event,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ambassador_ratings",
    )
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_ratings",
    )

    score = models.IntegerField()  # 1-5
    comment = models.TextField(null=True, blank=True)
    # True when the rater is a client (vs Ignite admin). Set at create
    # time; never trust the client to flip it.
    by_client = models.BooleanField(default=False)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="ambassador_ratings_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="ambassador_ratings_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            # One rating per rater per ambassador per gig. (Two NULL
            # events from the same rater are allowed by Postgres, which
            # is fine — a rater can leave at most one gig-less rating
            # in practice and the UI upserts.)
            models.UniqueConstraint(
                fields=["ambassador", "event", "created_by"],
                name="uniq_ambassador_rating_per_gig_per_rater",
            ),
        ]
        indexes = [
            models.Index(fields=["ambassador", "-created_at"]),
            models.Index(fields=["event"]),
            models.Index(fields=["tenant", "by_client"]),
        ]

    def __str__(self):
        return f"rating {self.score}★ ba={self.ambassador_id} ev={self.event_id}"


class ShiftExtensionRequest(models.Model):
    """A BA's in-shift request for more activation time.

    Created from the mobile app mid-shift (`requestExtension`). On
    create we push + email the assigned RMM and Spark admins so they can
    approve/deny; the mobile app reads `status` / `approved_minutes`
    back. Tenant is reached via `event.tenant` (no denormalized FK).
    """

    STATUS_PENDING = "pending"
    STATUS_APPROVED = "approved"
    STATUS_DENIED = "denied"

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        null=True,
        related_name="extension_requests",
    )
    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.CASCADE,
        null=True,
        related_name="extension_requests",
    )

    minutes_requested = models.PositiveIntegerField(default=0)
    reason = models.TextField(blank=True, default="")
    status = models.CharField(max_length=16, default=STATUS_PENDING)
    approved_minutes = models.PositiveIntegerField(null=True, blank=True)
    # When the BA hit "send" on their device (may differ from created_at
    # if the request was queued offline).
    requested_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="extension_requests_created_by",
    )
    # Who approved/denied it + when (null while pending). resolved_by is null
    # when the decision came from the one-click email link (no logged-in user).
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="extension_requests_resolved_by",
    )
    # The admin's note when approving/declining (required at the UI layer).
    # Shown to the BA in the decision push.
    decision_reason = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["event", "status"]),
            models.Index(fields=["status", "-created_at"]),
        ]

    def __str__(self):
        return (
            f"extension {self.minutes_requested}min "
            f"ba={self.ambassador_id} ev={self.event_id} [{self.status}]"
        )


class PushNotification(models.Model):
    """An in-app record of a push notification sent to a user.

    Push delivery through Expo is fire-and-forget and leaves no history, so a
    BA who swipes a notification away loses it. We log every push here (per
    user) when ``send_push_to_user`` fires — independent of whether a device
    was actually reachable — so the mobile Notifications inbox can show the
    history and deep-link from ``data``.
    """

    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_notifications",
    )
    title = models.CharField(max_length=255)
    body = models.TextField(blank=True, default="")
    # The push `data` payload (screen / ids) used for in-app deep-linking.
    data = models.JSONField(null=True, blank=True)
    # Coarse category for grouping / iconography, derived from `data` at send
    # time (e.g. "shift_offer", "recap_nudge", "chat", "payment").
    kind = models.CharField(max_length=64, blank=True, default="")
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"]),
            models.Index(fields=["user", "read_at"]),
        ]

    def __str__(self):
        return f"PushNotification(user={self.user_id} {self.title!r})"


class PushPreference(models.Model):
    """Per-user push notification opt-outs, by category.

    A *missing* row means "everything on" — the default for every user who
    never visits the Notifications settings screen. Only discretionary
    categories are represented here; transactional pushes (you got booked,
    your shift was cancelled, an applicant decision, …) are never gated and
    always send. ``send_push_to_user`` consults this row after writing the
    in-app inbox record, so muting a category silences the push banner
    without dropping the history.

    Category → which pushes it gates (see ``ambassadors.push._push_category``):
      * shift_offers — "New shift offered" invites
      * reminders    — activation reminders, recap nudges, pre-shift checklist
      * chat         — new chat messages
      * pay          — payment-sent notifications
      * gigs         — nearby/new-gig marketplace alerts
    """

    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_preference",
    )
    shift_offers = models.BooleanField(default=True)
    reminders = models.BooleanField(default=True)
    chat = models.BooleanField(default=True)
    pay = models.BooleanField(default=True)
    gigs = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"PushPreference(user={self.user_id})"


class OpenShift(models.Model):
    """A booked shift a BA dropped that's now claimable by another eligible BA
    — the self-serve half of shift-swap. Created by ``release_my_shift`` when a
    BA releases an approved booking; an eligible BA can then claim it from the
    mobile "Open shifts" board, which instantly books them (a new approved
    AmbassadorEvent) without admin involvement.

    One row == one freed slot. ``my_open_shifts`` only ever surfaces rows that
    are unclaimed AND whose event is still in the future, so stale rows simply
    fall out of view once the event passes (no cleanup job needed). Claiming
    stamps ``claimed_by``/``claimed_at`` under ``select_for_update`` so two BAs
    racing for the same slot can't both win.
    """

    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="open_shifts",
    )
    released_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="open_shifts_released",
    )
    claimed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="open_shifts_claimed",
    )
    claimed_at = models.DateTimeField(null=True, blank=True)
    # When the "an open shift opened up" alert was fanned out to eligible BAs
    # (set by the send_open_shift_alerts cron). Null = not yet alerted; the
    # cron only ever alerts a row once, so a drop pings eligible BAs exactly
    # once without an inline fan-out in the drop request path.
    notified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["claimed_at"]),
            models.Index(fields=["event"]),
            models.Index(fields=["notified_at"]),
        ]

    def __str__(self):
        state = "claimed" if self.claimed_at else "open"
        return f"OpenShift(event={self.event_id} {state})"


class ReferralCode(models.Model):
    """One stable invite code per user — the referrer side of the BA
    referral program. Created lazily the first time a BA opens "Invite
    friends" (``myReferralCode``); shared as plain text ("join with my
    code SPK-XXXX") and typed into the sign-up form by the friend."""

    id = models.BigAutoField(primary_key=True)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="referral_code",
    )
    code = models.CharField(max_length=12, unique=True)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    def __str__(self):
        return f"ReferralCode({self.code} → user={self.user_id})"


class AmbassadorReferral(models.Model):
    """One referred signup, tracked invite → signup → first completed shift.

    Created at signup when the new user enters a valid referral code.
    ``first_shift_completed_at`` is stamped by the clock-out flow the first
    time the referred BA completes a shift (and the referrer gets a push).
    The referred side is a OneToOne — a user can only ever be referred once,
    which also makes the first-shift stamp naturally idempotent. Bonus
    payout itself stays manual (Wingspan); this table tells Ignite who
    earned it.
    """

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    referrer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="referrals_made",
    )
    referred = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="referral_source",
    )
    # Snapshot of the code as typed at signup (codes are per-referrer and
    # stable, but the snapshot keeps history honest if codes ever rotate).
    code_used = models.CharField(max_length=12)

    signed_up_at = models.DateTimeField(auto_now_add=True, editable=False)
    first_shift_completed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        stage = "completed" if self.first_shift_completed_at else "signed-up"
        return (
            f"AmbassadorReferral({self.referrer_id} → {self.referred_id}, "
            f"{stage})"
        )


class PayableMileageClaim(models.Model):
    """Feel Free payable mileage for one BA + event + shift.

    Distinct from GPS ``MileageSession`` (odometer breadcrumbs). This is an
    itinerary the BA enters before filing the recap: yes/no started at the
    market storage unit, then ordered sampling stops via Places. Payable
    miles = Storage→stops when started_from_storage, else stops-only.
    Written into the recap's Mileage custom field on submit.
    """

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="payable_mileage_claims",
    )
    ambassador = models.ForeignKey(
        "ambassadors.Ambassador",
        on_delete=models.CASCADE,
        related_name="payable_mileage_claims",
    )
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="payable_mileage_claims",
    )
    shift_label = models.CharField(max_length=64, blank=True, default="")

    started_from_storage = models.BooleanField(default=False)
    storage_market = models.CharField(max_length=255, blank=True, default="")
    storage_address = models.CharField(max_length=512, blank=True, default="")
    storage_lat = models.FloatField(null=True, blank=True)
    storage_lng = models.FloatField(null=True, blank=True)

    stops = models.JSONField(default=list, blank=True)

    payable_miles = models.DecimalField(
        max_digits=8, decimal_places=2, default=0
    )
    route = models.JSONField(null=True, blank=True)
    route_source = models.CharField(max_length=16, blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["ambassador", "event", "shift_label"],
                name="uniq_payable_mileage_ba_event_shift",
            )
        ]
        indexes = [
            models.Index(fields=["event", "-created_at"], name="amb_paymile_event_idx"),
            models.Index(fields=["ambassador", "-created_at"], name="amb_paymile_ba_idx"),
        ]

    def __str__(self):
        return (
            f"payable-miles {self.ambassador_id}@{self.event_id} "
            f"{self.payable_miles}mi"
        )


class SamplingStop(models.Model):
    """One place a roaming BA actually sampled, logged in the moment.

    Feel Free's crew works a MARKET (Austin) and moves between spots all
    shift. The event is keyed on the market, so the individual spots need
    their own record — and it has to be captured as it happens, not typed
    from memory into the recap at the end (which is what made the old
    free-text answer so vague).

    Deliberately NOT a LocationPing: a ping is passive telemetry that only
    lands while the page is foregrounded, whereas a stop is an explicit "I
    worked here" the BA tapped. Each stop is ALSO mirrored to LocationPing
    (source="stop") so it plots on the admin map and the per-event trail with
    no new admin surface.
    """

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    ambassador = models.ForeignKey(
        "ambassadors.Ambassador",
        on_delete=models.CASCADE,
        null=False,
        related_name="sampling_stops",
    )
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        null=False,
        related_name="sampling_stops",
    )

    # Where. lat/lng come from the device; `address` is the reverse-geocoded
    # street address (Photon, best-effort) and `name` is whatever the BA typed
    # ("Whole Foods patio"). Either may be blank — the coordinates are the
    # thing we can always trust.
    lat = models.FloatField(null=True, blank=True)
    lng = models.FloatField(null=True, blank=True)
    address = models.CharField(max_length=512, blank=True, default="")
    name = models.CharField(max_length=255, blank=True, default="")

    recorded_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    class Meta:
        indexes = [
            models.Index(fields=["event", "recorded_at"]),
            models.Index(fields=["ambassador", "-recorded_at"]),
        ]

    def __str__(self):
        return f"stop {self.ambassador_id}@{self.event_id} {self.recorded_at}"


class WalkupRecapDraft(models.Model):
    """Answers typed into a walk-up recap before Submit.

    Not a recap. ``save_walkup_recap_draft`` writes only this row. It does
    not set ``submitted_at`` or ``approved``, and it does not send mail.
    ``custom_recap`` / ``legacy_recap`` point at an empty clock-out stub
    when one exists; a filed recap is never linked and never updated.
    """

    id = models.BigAutoField(primary_key=True)
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="walkup_recap_drafts",
    )
    ambassador = models.ForeignKey(
        "ambassadors.Ambassador",
        on_delete=models.CASCADE,
        related_name="walkup_recap_drafts",
    )
    scope = models.CharField(max_length=16, default="shift")
    payload = models.JSONField(default=dict, blank=True)
    custom_recap = models.ForeignKey(
        "recaps.CustomRecap",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="walkup_drafts",
    )
    legacy_recap = models.ForeignKey(
        "recaps.Recap",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="walkup_drafts",
    )
    updated_at = models.DateTimeField(auto_now=True)
    # Stamped by the draft-stuck reminder cron after its single email, so
    # a draft is reminded once no matter how often the cron runs.
    reminder_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["event", "ambassador", "scope"],
                name="uniq_walkup_recap_draft_scope",
            )
        ]

    def __str__(self):
        return f"walkup-draft {self.ambassador_id}@{self.event_id} {self.scope}"


class ShiftSms(models.Model):
    """One shift text to one ambassador about one event.

    The row is written BEFORE the provider call and is unique per
    (kind, ambassador, event), so a cron run that overlaps another, or
    retries after a timeout, can never text the same person twice about the
    same thing. A failed send keeps its row. ``failed`` is final; ``retry``
    is a failure that looked temporary (network, 5xx, 429) and a later run
    may try again while the text is still due, ``attempts`` counting every
    try (see ``ambassadors.shift_sms.MAX_SEND_ATTEMPTS``).
    """

    KIND_PRE_SHIFT = "pre_shift"
    KIND_RECAP_DUE = "recap_due"
    KIND_RECAP_MORNING = "recap_morning"
    KIND_CHOICES = (
        (KIND_PRE_SHIFT, "Shift starts soon"),
        (KIND_RECAP_DUE, "Recap not in after the shift"),
        (KIND_RECAP_MORNING, "Recap still missing next morning"),
    )

    STATUS_PENDING = "pending"
    STATUS_SENT = "sent"
    STATUS_FAILED = "failed"
    STATUS_RETRY = "retry"

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    ambassador = models.ForeignKey(
        Ambassador, on_delete=models.CASCADE, related_name="shift_sms"
    )
    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name="shift_sms"
    )
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="shift_sms"
    )
    to_number = models.CharField(max_length=20)
    body = models.TextField()
    status = models.CharField(max_length=10, default=STATUS_PENDING)
    provider_id = models.CharField(max_length=64, blank=True, default="")
    error = models.TextField(blank=True, default="")
    attempts = models.PositiveSmallIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["kind", "ambassador", "event"],
                name="uq_shift_sms_kind_ambassador_event",
            ),
        ]
        indexes = [models.Index(fields=["created_at"])]



class CheckinProgramChange(models.Model):
    """A BA switched their own walk-in shift to another program.

    Written by ``ambassadors.program_change.change_checkin_program`` from the
    public check-in page ("Wrong program? Change it"). One row per switch, so
    staff can see who moved the shift, from what, to what and when. The event
    and booking are changed in place; clock-ins, booking and GPS are not.
    """

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="checkin_program_changes"
    )
    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name="checkin_program_changes"
    )
    ambassador = models.ForeignKey(
        Ambassador, on_delete=models.CASCADE, related_name="checkin_program_changes"
    )
    from_event_type = models.ForeignKey(
        "events.EventType",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    to_event_type = models.ForeignKey(
        "events.EventType",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # Names copied at the time of the switch, so the note still reads right
    # after a program is renamed or removed.
    from_name = models.CharField(max_length=255, blank=True, default="")
    to_name = models.CharField(max_length=255, blank=True, default="")
    from_template_id = models.IntegerField(null=True, blank=True)
    to_template_id = models.IntegerField(null=True, blank=True)
    old_event_name = models.CharField(max_length=255, blank=True, default="")
    new_event_name = models.CharField(max_length=255, blank=True, default="")
    store_name = models.CharField(max_length=255, blank=True, default="")
    # What happened to the BA's unsent answers: counts plus the field names
    # that had no home on the new form.
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    class Meta:
        indexes = [
            models.Index(
                fields=["event", "ambassador", "-created_at"],
                name="ambassadors_event_i_cpc_idx",
            ),
        ]

    def __str__(self):
        return (
            f"program-change {self.ambassador_id}@{self.event_id} "
            f"{self.from_name} -> {self.to_name}"
        )


class CheckinStoreChange(models.Model):
    """A BA moved their own walk-in shift to the store they are really at.

    Written by ``ambassadors.store_change.change_checkin_store`` from the
    public check-in page ("Wrong store? Fix it"). One row per move, so staff
    can see who moved the shift, from where, to where, what GPS said and
    whether the BA overrode a far-away warning. The event is changed in
    place; clock-ins, booking, GPS pings and mileage are not.
    """

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="checkin_store_changes"
    )
    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name="checkin_store_changes"
    )
    ambassador = models.ForeignKey(
        Ambassador, on_delete=models.CASCADE, related_name="checkin_store_changes"
    )
    # Addresses and store names copied at the time of the move, so the note
    # still reads right after a retailer is renamed or merged.
    from_address = models.TextField(blank=True, default="")
    to_address = models.TextField(blank=True, default="")
    from_store_name = models.CharField(max_length=255, blank=True, default="")
    to_store_name = models.CharField(max_length=255, blank=True, default="")
    store_number = models.CharField(max_length=64, blank=True, default="")
    from_retailer = models.ForeignKey(
        "events.Retailer",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    to_retailer = models.ForeignKey(
        "events.Retailer",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # True when this move created ``to_retailer`` (a store Spark had never
    # seen). Unverified until staff review it from the Walk-ups card.
    created_retailer = models.BooleanField(default=False)
    old_event_name = models.CharField(max_length=255, blank=True, default="")
    new_event_name = models.CharField(max_length=255, blank=True, default="")
    # The phone's GPS fix used to verify the move (null when location was off).
    gps_latitude = models.FloatField(null=True, blank=True)
    gps_longitude = models.FloatField(null=True, blank=True)
    gps_accuracy_m = models.FloatField(null=True, blank=True)
    # Where the chosen address is (geocoded), and how far that is from GPS.
    place_latitude = models.FloatField(null=True, blank=True)
    place_longitude = models.FloatField(null=True, blank=True)
    distance_km = models.FloatField(null=True, blank=True)
    # The address was far from GPS and the BA said "I'm sure".
    far_override = models.BooleanField(default=False)
    # gps (reverse-geocoded), search (picked from known stores) or typed.
    address_source = models.CharField(max_length=16, blank=True, default="")
    # The page's per-attempt key, so a retry or double tap is one move.
    request_key = models.CharField(max_length=64, blank=True, default="")
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)

    class Meta:
        indexes = [
            models.Index(
                fields=["event", "ambassador", "-created_at"],
                name="ambassadors_event_i_csc_idx",
            ),
        ]

    def __str__(self):
        return (
            f"store-change {self.ambassador_id}@{self.event_id} "
            f"{self.from_address} -> {self.to_address}"
        )
