"""
Daily multi-channel compliance, brand-certification & pre-shift readiness watchdog.

1. Flips active `AmbassadorDocument` rows past `expires_on` to `status=expired`.
2. Finds every active `AmbassadorDocument` expiring within N days (default 14)
   and notifies the BA via Push (if mobile push device active), Email, and Quo SMS
   (respecting `sms_opt_out`, placeholder emails, and outbound suppression).
3. Finds every active `BrandCertification` expiring within N days OR needing
   re-certification (`quiz_version < hub.quiz_version` for an upcoming booked shift)
   and emails/SMSes the BA with their direct `/training/<code>` renewal link.
4. Scans approved `AmbassadorEvent` rows for upcoming non-cancelled events
   starting within `--readiness-hours` (default 72, `0` to skip), runs batched
   `compute_ba_shift_readiness` per tenant, deduplicates per `(ambassador_id, event_id)`
   via `AuditLogEntry(kind="readiness_nudge")` + cache, and sends one concise
   Email + Quo SMS listing exact missing items and how to finish them.

Each notice is written down before it is sent (``utils.send_once``): expiry
notices once a day, readiness nudges once per shift, however often this runs.
A nudge that got no answer from the mail service is sent again by the next run.

Zero DB migrations. Best-effort per recipient so one bad contact never aborts the run.
"""

from __future__ import annotations

import html as html_lib
import logging
from contextlib import nullcontext
from datetime import timedelta

from django.core.cache import cache
from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from utils.ambassador_sign_in import PAPERWORK_HELP, SUPPORT_TEXT_NUMBER
from utils.mailer import may_have_gone_out
from utils.send_once import claim, not_sure, ops_day, release, sending

logger = logging.getLogger(__name__)


def where_to_finish(lead: str, url: str) -> str:
    """The training page, which needs no login. For the rest they text us."""
    return f"{lead}: {url}" if url else PAPERWORK_HELP


def _plain_to_html(body: str) -> str:
    paragraphs = [p.strip() for p in (body or "").split("\n\n") if p.strip()]
    if not paragraphs:
        return "<p></p>"
    return "".join(
        f"<p>{html_lib.escape(p).replace(chr(10), '<br/>')}</p>" for p in paragraphs
    )


def _send_expiry_email(
    to_email: str,
    subject: str,
    body: str,
    *,
    context: str = "document_expiry",
    nudge=None,
) -> bool:
    """True when the email went out. An expiry notice comes back the next day,
    so there it is also True when nobody knows. A nudge does not: its entry
    (``nudge``) then says so, and the next run sends it again."""
    from utils.email_suppression import is_email_suppressed
    from utils.mailer import Envelope, Mailer, is_placeholder_recipient_email
    from utils.outbound import block_if_suppressed

    clean = (to_email or "").strip()
    if not clean or is_placeholder_recipient_email(clean):
        return False
    if is_email_suppressed(clean):
        return False
    if block_if_suppressed("email", f"{context}:{clean}"):
        return False

    class _ComplianceNoticeMailer(Mailer):
        def envelope(self) -> Envelope:
            return Envelope(
                to_emails=[clean],
                subject=subject[:240],
                html=_plain_to_html(body),
            )

    try:
        with sending(nudge) if nudge is not None else nullcontext():
            res = _ComplianceNoticeMailer().send_now()
        return res is not False and res is not None
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s email failed", context, exc_info=True)
        if nudge is not None and may_have_gone_out(exc):
            not_sure(nudge)
            return False
        return may_have_gone_out(exc)


def _send_expiry_sms(
    phone: str,
    body: str,
    *,
    ambassador=None,
    context: str = "document_expiry",
) -> bool:
    from ambassadors.shift_sms import (
        normalize_us_phone,
        quo_says_opted_out,
        send_quo_sms,
        sms_configured,
    )
    from utils.outbound import block_if_suppressed

    if not sms_configured():
        return False
    if ambassador is not None and getattr(ambassador, "sms_opt_out", False):
        return False
    e164 = normalize_us_phone(phone or "")
    if not e164:
        return False
    if block_if_suppressed("sms", f"{context}:{e164}"):
        return False
    try:
        res = send_quo_sms(e164, body)
        if not res.ok and quo_says_opted_out(res.detail or ""):
            if ambassador is not None and not getattr(ambassador, "sms_opt_out", False):
                ambassador.sms_opt_out = True
                ambassador.save(update_fields=["sms_opt_out"])
        return bool(res.ok)
    except Exception:  # noqa: BLE001
        logger.warning("%s sms failed to=%s", context, e164, exc_info=True)
        return False


class Command(BaseCommand):
    help = (
        "Notify BAs (Push + Email + SMS) about compliance documents and brand "
        "certifications expiring within N days, plus pre-shift missing readiness "
        "nudges for upcoming shifts. Best-effort; run once daily."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=14,
            help="Look-ahead window in days (default 14).",
        )
        parser.add_argument(
            "--readiness-hours",
            type=int,
            default=72,
            help=(
                "Look-ahead window in hours for pre-shift missing W-9 / ICA / "
                "cert readiness nudges (default 72; 0 to skip)."
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Log who would be notified, send nothing.",
        )

    def handle(self, *args, **opts):
        from academy.models import BrandCertification, TrainingHub
        from academy.readiness import public_training_url_for_code
        from ambassadors.models import PushDevice
        from ambassadors.push import _send_push_to_user_sync
        from documents import models as dm

        days = max(1, int(opts["days"]))
        readiness_hours = max(0, int(opts.get("readiness_hours", 72)))
        dry = bool(opts["dry_run"])
        now = timezone.now()
        today = now.date()
        notice_day = ops_day(now).isoformat()
        horizon = today + timedelta(days=days)

        # 1) Mark already-expired active docs as expired (housekeeping).
        newly_expired = dm.AmbassadorDocument.objects.filter(
            status=dm.DocumentStatus.ACTIVE,
            expires_on__isnull=False,
            expires_on__lt=today,
        )
        if not dry:
            expired_count = newly_expired.update(status=dm.DocumentStatus.EXPIRED)
        else:
            expired_count = newly_expired.count()

        # 2) Find compliance docs expiring within the window (today..horizon inclusive).
        expiring_docs = list(
            dm.AmbassadorDocument.objects.select_related("ambassador", "ambassador__user").filter(
                status=dm.DocumentStatus.ACTIVE,
                expires_on__isnull=False,
                expires_on__gte=today,
                expires_on__lte=horizon,
                ambassador__isnull=False,
            )
        )

        # 3) Find brand certifications expiring within window OR outdated quiz_version.
        expiring_certs = list(
            BrandCertification.objects.select_related(
                "tenant", "hub", "ambassador", "ambassador__user"
            ).filter(
                revoked_at__isnull=True,
                expires_at__isnull=False,
                expires_at__date__gte=today,
                expires_at__date__lte=horizon,
            )
        )

        # Also check outdated quiz_version certifications for active hubs with upcoming shifts.
        stale_certs: list[BrandCertification] = []
        active_hubs = {
            h.tenant_id: h
            for h in TrainingHub.objects.filter(is_active=True, quiz_version__gt=1)
        }
        if active_hubs:
            from ambassadors.models import AmbassadorEvent

            upcoming_amb_pairs = set(
                AmbassadorEvent.objects.filter(
                    tenant_id__in=list(active_hubs.keys()),
                    is_approved=True,
                    event__date__date__gte=today,
                    event__date__date__lte=horizon,
                ).values_list("tenant_id", "ambassador_id")
            )
            if upcoming_amb_pairs:
                seen_cert_ids = {c.id for c in expiring_certs}
                amb_ids = {aid for _, aid in upcoming_amb_pairs if aid}
                cand_certs = BrandCertification.objects.select_related(
                    "tenant", "hub", "ambassador", "ambassador__user"
                ).filter(
                    tenant_id__in=list(active_hubs.keys()),
                    ambassador_id__in=list(amb_ids),
                    revoked_at__isnull=True,
                )
                for c in cand_certs:
                    hub = active_hubs.get(c.tenant_id)
                    if (
                        hub is not None
                        and (c.tenant_id, c.ambassador_id) in upcoming_amb_pairs
                        and int(c.quiz_version or 1) < int(hub.quiz_version or 1)
                        and c.id not in seen_cert_ids
                    ):
                        stale_certs.append(c)
                        seen_cert_ids.add(c.id)

        doc_sent = 0
        cert_sent = 0
        if expiring_docs or expiring_certs or stale_certs:
            device_user_ids = set(
                PushDevice.objects.filter(is_active=True).values_list("user_id", flat=True)
            )

            # Group expiring compliance docs by ambassador id so web/walk-up BAs
            # without mobile push devices still receive Email + SMS reminders.
            by_amb: dict[int, tuple[object, list]] = {}
            for doc in expiring_docs:
                amb = getattr(doc, "ambassador", None)
                if amb is None:
                    continue
                bucket = by_amb.get(amb.id)
                if bucket is None:
                    by_amb[amb.id] = (amb, [doc])
                else:
                    bucket[1].append(doc)

            for amb_id, (amb, docs) in by_amb.items():
                try:
                    title, body = self._compose(docs, today)
                    user = getattr(amb, "user", None)
                    uid = getattr(user, "id", None) if user is not None else None
                    email = (getattr(user, "email", "") or "").strip()
                    phone = (getattr(amb, "phone", "") or "").strip()
                    ba_name = (
                        f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}"
                    ).strip() or "there"

                    if dry:
                        self.stdout.write(
                            f"[dry-run] doc amb={amb_id} user={uid} docs={len(docs)} :: {body}"
                        )
                        doc_sent += 1
                        continue

                    notice = claim("document_expiry", f"{amb_id}:{notice_day}")
                    if notice is None:
                        continue
                    delivered = False
                    if uid and uid in device_user_ids:
                        try:
                            delivered = bool(
                                _send_push_to_user_sync(
                                    uid,
                                    title=title,
                                    body=body,
                                    data={
                                        "screen": "profile",
                                        "type": "document_expiry",
                                        "count": len(docs),
                                    },
                                )
                            )
                        except Exception:  # noqa: BLE001
                            logger.warning(
                                "document expiry push failed user=%s", uid, exc_info=True
                            )

                    if _send_expiry_email(
                        email,
                        f"[Spark] {title}",
                        f"Hi {ba_name},\n\n{body}\n",
                    ):
                        delivered = True

                    if _send_expiry_sms(
                        phone,
                        f"Spark Compliance Reminder: {body}",
                        ambassador=amb,
                    ):
                        delivered = True

                    if delivered:
                        doc_sent += 1
                    else:
                        release(notice, "Nothing went out.")
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "document expiry notify failed amb=%s", amb_id, exc_info=True
                    )

            # Notify BAs for expiring or outdated BrandCertifications with direct /training/<code> link.
            for cert in expiring_certs + stale_certs:
                try:
                    amb = getattr(cert, "ambassador", None)
                    user = getattr(amb, "user", None) if amb is not None else None
                    uid = getattr(user, "id", None) if user is not None else None
                    email = (
                        (getattr(user, "email", "") if user else "") or cert.ba_email or ""
                    ).strip()
                    phone = ((getattr(amb, "phone", "") if amb else "") or cert.ba_phone or "").strip()
                    ba_name = (
                        (
                            f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}"
                        ).strip()
                        if user
                        else ""
                    ) or (cert.ba_name or "there")
                    brand_name = getattr(getattr(cert, "tenant", None), "name", "Spark Brand")
                    hub = getattr(cert, "hub", None) or active_hubs.get(cert.tenant_id)
                    train_url = (
                        public_training_url_for_code(hub.code)
                        if hub is not None and getattr(hub, "code", "")
                        else ""
                    )
                    is_stale = cert in stale_certs
                    if is_stale:
                        msg = (
                            f"{brand_name} updated its Brand Readiness quiz. "
                            f"Take the quick refresher before your upcoming shift"
                            f"{f': {train_url}' if train_url else '.'}"
                        )
                        subj = f"[Spark] {brand_name} readiness refresher needed"
                    else:
                        dleft = (cert.expires_at.date() - today).days if cert.expires_at else 0
                        when = (
                            "today"
                            if dleft <= 0
                            else f"in {dleft} day{'s' if dleft != 1 else ''}"
                        )
                        msg = (
                            f"Your {brand_name} certification expires {when}. "
                            f"Complete the quick renewal check here"
                            f"{f': {train_url}' if train_url else '.'}"
                        )
                        subj = f"[Spark] Your {brand_name} certification expires {when}"

                    if dry:
                        self.stdout.write(
                            f"[dry-run] cert id={cert.id} brand={brand_name} :: {msg}"
                        )
                        cert_sent += 1
                        continue

                    notice = claim(
                        "certificate_expiry",
                        f"{cert.id}:{notice_day}",
                        tenant_id=getattr(cert, "tenant_id", None),
                    )
                    if notice is None:
                        continue
                    delivered = False
                    if uid and uid in device_user_ids:
                        try:
                            delivered = bool(
                                _send_push_to_user_sync(
                                    uid,
                                    title=f"{brand_name} certification",
                                    body=msg,
                                    data={"screen": "profile", "type": "brand_cert_expiry"},
                                )
                            )
                        except Exception:  # noqa: BLE001
                            logger.warning(
                                "brand cert expiry push failed user=%s", uid, exc_info=True
                            )
                    if _send_expiry_email(email, subj, f"Hi {ba_name},\n\n{msg}\n"):
                        delivered = True
                    if _send_expiry_sms(phone, f"Spark: {msg}", ambassador=amb):
                        delivered = True
                    if delivered:
                        cert_sent += 1
                    else:
                        release(notice, "Nothing went out.")
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "brand cert expiry notify failed cert=%s", cert.id, exc_info=True
                    )

        # 4) Pre-shift missing W-9 / ICA / brand cert readiness nudges (deduped per shift).
        readiness_sent = self._send_readiness_nudges(
            readiness_hours=readiness_hours,
            dry=dry,
            now=now,
        )

        self.stdout.write(
            f"document expiry: notified {doc_sent} BA(s) for compliance docs, "
            f"{cert_sent} BA(s) for brand certifications within {days}d, and "
            f"{readiness_sent} BA shift readiness nudge(s) within {readiness_hours}h; "
            f"marked {expired_count} expired."
        )

    def _send_readiness_nudges(
        self,
        *,
        readiness_hours: int,
        dry: bool,
        now,
    ) -> int:
        if readiness_hours <= 0:
            return 0

        from academy.models import TrainingHub
        from academy.readiness import public_training_url_for_code
        from ambassadors.models import AmbassadorEvent
        from documents.readiness import (
            READINESS_NUDGE_KIND,
            compute_ba_shift_readiness,
            readiness_nudge_cache_key,
            readiness_nudge_operation,
        )
        from events.cancelled import active_event_q
        from utils.abuse.models import AuditLogEntry

        horizon = now + timedelta(hours=readiness_hours)
        upcoming_rows = list(
            AmbassadorEvent.objects.select_related(
                "event",
                "event__tenant",
                "event__state",
                "event__request",
                "event__request__state",
                "ambassador",
                "ambassador__user",
            )
            .filter(
                active_event_q("event__"),
                is_approved=True,
                event__isnull=False,
                ambassador__isnull=False,
            )
            .filter(
                Q(event__start_time__gt=now, event__start_time__lte=horizon)
                | Q(
                    event__start_time__isnull=True,
                    event__date__gt=now,
                    event__date__lte=horizon,
                )
            )
            .order_by("event__start_time", "event__date", "id")
        )
        if not upcoming_rows:
            return 0

        # Batch-deduplicate via cache + AuditLogEntry(kind="readiness_nudge").
        op_by_pair: dict[tuple[int, int], str] = {}
        cache_by_pair: dict[tuple[int, int], str] = {}
        for ae in upcoming_rows:
            pair = (int(ae.ambassador_id), int(ae.event_id))
            op_by_pair[pair] = readiness_nudge_operation(*pair)
            cache_by_pair[pair] = readiness_nudge_cache_key(*pair)

        cached_hits: set[str] = set()
        try:
            cached_map = cache.get_many(list(cache_by_pair.values()))
            cached_hits = {k for k, v in cached_map.items() if v}
        except Exception:  # noqa: BLE001
            cached_hits = set()

        already_nudged_ops = set(
            AuditLogEntry.objects.filter(
                kind=READINESS_NUDGE_KIND,
                operation__in=list(op_by_pair.values()),
                success=True,
            ).values_list("operation", flat=True)
        )

        # Group pending rows by (tenant_id, state_code) so readiness runs in batched calls.
        grouped: dict[tuple[int, str], list] = {}
        tenant_ids: set[int] = set()
        for ae in upcoming_rows:
            pair = (int(ae.ambassador_id), int(ae.event_id))
            if (
                op_by_pair[pair] in already_nudged_ops
                or cache_by_pair[pair] in cached_hits
            ):
                continue
            tid = int(ae.tenant_id or getattr(ae.event, "tenant_id", 0) or 0)
            if not tid:
                continue
            st_obj = getattr(ae.event, "state", None) or getattr(
                getattr(ae.event, "request", None), "state", None
            )
            st_code = (getattr(st_obj, "code", "") or "").strip().upper()
            grouped.setdefault((tid, st_code), []).append(ae)
            tenant_ids.add(tid)

        if not grouped:
            return 0

        # Batch-fetch active TrainingHub codes for direct training links.
        hub_code_by_tenant: dict[int, str] = {}
        for tid, code in (
            TrainingHub.objects.filter(tenant_id__in=sorted(tenant_ids), is_active=True)
            .order_by("id")
            .values_list("tenant_id", "code")
        ):
            if tid and code:
                hub_code_by_tenant.setdefault(int(tid), str(code))

        nudged = 0
        seen_pairs: set[tuple[int, int]] = set()

        for (tid, st_code), rows in grouped.items():
            amb_ids = sorted({int(ae.ambassador_id) for ae in rows if ae.ambassador_id})
            readiness_map = compute_ba_shift_readiness(
                amb_ids,
                tenant_id=tid,
                event_state=st_code or None,
            )
            hub_code = hub_code_by_tenant.get(tid, "")
            training_url = public_training_url_for_code(hub_code) if hub_code else ""

            for ae in rows:
                pair = (int(ae.ambassador_id), int(ae.event_id))
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)

                rd = readiness_map.get(int(ae.ambassador_id))
                if rd is None or not rd.missing_items:
                    continue

                amb = ae.ambassador
                user = getattr(amb, "user", None)
                email = (getattr(user, "email", "") or "").strip()
                phone = (getattr(amb, "phone", "") or "").strip()
                ba_name = (
                    f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}"
                ).strip() or "there"
                brand_name = (
                    getattr(getattr(ae.event, "tenant", None), "name", None)
                    or "Spark"
                ).strip()
                shift_name = (getattr(ae.event, "name", None) or "your upcoming shift").strip()[:100]
                missing_list = ", ".join(rd.missing_items)

                action_url = (
                    training_url
                    if (
                        training_url
                        and not rd.missing_ica
                        and not rd.missing_wingspan
                        and (rd.missing_brand_cert or rd.missing_docs)
                    )
                    else ""
                )
                extra_training = (
                    f"\nBrand readiness hub: {training_url}"
                    if training_url and action_url != training_url and (rd.missing_brand_cert or rd.missing_docs)
                    else ""
                )

                email_subject = f"[Spark] Action needed before your {brand_name} shift"
                email_body = (
                    f"Hi {ba_name},\n\n"
                    f"Before your upcoming {brand_name} shift ({shift_name}), please complete:\n"
                    f"- " + "\n- ".join(rd.missing_items) + "\n\n"
                    f"{where_to_finish('Complete onboarding here', action_url)}{extra_training}\n"
                )
                sms_body = (
                    f"Spark Shift Readiness ({brand_name} - {shift_name}): "
                    f"Please finish before your shift: {missing_list}. "
                    f"{where_to_finish('Complete here', action_url)}"
                )

                if dry:
                    self.stdout.write(
                        f"[dry-run] readiness amb={ae.ambassador_id} event={ae.event_id} "
                        f"missing=[{missing_list}] url={action_url}"
                    )
                    nudged += 1
                    continue

                nudge = claim(
                    READINESS_NUDGE_KIND,
                    op_by_pair[pair],
                    tenant_id=tid,
                    repeat_after_a_day=True,
                )
                if nudge is None:
                    continue
                channels: list[str] = []
                if _send_expiry_email(
                    email,
                    email_subject,
                    email_body,
                    context="readiness_nudge",
                    nudge=nudge,
                ):
                    channels.append("email")
                if _send_expiry_sms(
                    phone,
                    sms_body,
                    ambassador=amb,
                    context="readiness_nudge",
                ):
                    channels.append("sms")

                if not channels:
                    release(nudge, "Nothing went out.")
                else:
                    AuditLogEntry.objects.filter(pk=nudge.pk).update(
                        user_id=getattr(user, "pk", None),
                        user_email=email[:254],
                        params={
                            "ambassador_id": int(ae.ambassador_id),
                            "event_id": int(ae.event_id),
                            "missing_items": list(rd.missing_items),
                            "channels": channels,
                        },
                        detail=missing_list[:500],
                    )
                    try:
                        cache.set(cache_by_pair[pair], True, timeout=7 * 24 * 3600)
                    except Exception:  # noqa: BLE001
                        pass
                    nudged += 1

        return nudged

    @staticmethod
    def _compose(docs: list, today) -> tuple[str, str]:
        labels = {
            "government_id": "Government ID",
            "food_handler": "Food Handler Card",
            "alcohol_cert": "Alcohol Server Cert",
            "drivers_license": "Driver's License",
            "certification": "Certification",
            "other": "Document",
        }
        if len(docs) == 1:
            d = docs[0]
            name = d.title or labels.get(d.doc_type, "Document")
            try:
                dleft = (d.expires_on - today).days
            except Exception:
                dleft = None
            when = (
                "today"
                if dleft == 0
                else f"in {dleft} day{'s' if dleft != 1 else ''}"
                if dleft is not None
                else "soon"
            )
            return (
                "Document expiring soon",
                f"Your {name} expires {when}. Renew it to keep your shift eligibility "
                f"active, then text {SUPPORT_TEXT_NUMBER} and we'll tell you how to send it.",
            )
        return (
            "Documents expiring soon",
            f"{len(docs)} of your compliance documents expire soon. Renew them, then "
            f"text {SUPPORT_TEXT_NUMBER} and we'll tell you how to send them.",
        )
