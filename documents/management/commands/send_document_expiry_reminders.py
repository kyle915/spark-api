"""
Daily multi-channel compliance & brand-certification expiry watchdog for ambassadors.

1. Flips active `AmbassadorDocument` rows past `expires_on` to `status=expired`.
2. Finds every active `AmbassadorDocument` expiring within N days (default 14)
   and notifies the BA via Push (if mobile push device active), Email, and Quo SMS
   (respecting `sms_opt_out`, placeholder emails, and outbound suppression).
3. Finds every active `BrandCertification` expiring within N days OR needing
   re-certification (`quiz_version < hub.quiz_version` for an upcoming booked shift)
   and emails/SMSes the BA with their direct `/training/<code>` renewal link.

Zero DB migrations. Best-effort per recipient so one bad contact never aborts the run.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

logger = logging.getLogger(__name__)


def _send_expiry_email(to_email: str, subject: str, body: str) -> bool:
    from utils.mailer import Envelope, Mailer, is_placeholder_recipient_email
    from utils.outbound import block_if_suppressed

    clean = (to_email or "").strip()
    if not clean or is_placeholder_recipient_email(clean):
        return False
    if block_if_suppressed("email", clean, context="document_expiry"):
        return False
    try:
        Mailer().send_now(
            Envelope(
                to_emails=[clean],
                subject=subject,
                text_body=body,
                template="documents.expiry_reminder",
            )
        )
        return True
    except Exception:  # noqa: BLE001
        logger.warning("document expiry email failed to=%s", clean, exc_info=True)
        return False


def _send_expiry_sms(phone: str, body: str, *, ambassador=None) -> bool:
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
    if block_if_suppressed("sms", e164, context="document_expiry"):
        return False
    try:
        res = send_quo_sms(e164, body)
        if not res.ok and quo_says_opted_out(res.detail or ""):
            if ambassador is not None and not getattr(ambassador, "sms_opt_out", False):
                ambassador.sms_opt_out = True
                ambassador.save(update_fields=["sms_opt_out"])
        return bool(res.ok)
    except Exception:  # noqa: BLE001
        logger.warning("document expiry sms failed to=%s", e164, exc_info=True)
        return False


class Command(BaseCommand):
    help = (
        "Notify BAs (Push + Email + SMS) about compliance documents and brand "
        "certifications expiring within N days. Best-effort; run once daily."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=14,
            help="Look-ahead window in days (default 14).",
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
        dry = bool(opts["dry_run"])
        today = timezone.now().date()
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

        if not expiring_docs and not expiring_certs and not stale_certs:
            self.stdout.write(
                f"No documents or certifications expiring in the next {days}d. "
                f"(marked {expired_count} expired)"
            )
            return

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

        doc_sent = 0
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

                delivered = False
                if uid and uid in device_user_ids:
                    try:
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
                        delivered = True
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "document expiry push failed user=%s", uid, exc_info=True
                        )

                if _send_expiry_email(
                    email,
                    f"[Spark] {title}",
                    (
                        f"Hi {ba_name},\n\n"
                        f"{body}\n\n"
                        "Please upload your renewed credential in Spark before your next shift "
                        "so your eligibility stays active.\n"
                    ),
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
            except Exception:  # noqa: BLE001
                logger.warning(
                    "document expiry notify failed amb=%s", amb_id, exc_info=True
                )

        # Notify BAs for expiring or outdated BrandCertifications with direct /training/<code> link.
        cert_sent = 0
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

                delivered = False
                if uid and uid in device_user_ids:
                    try:
                        _send_push_to_user_sync(
                            uid,
                            title=f"{brand_name} certification",
                            body=msg,
                            data={"screen": "profile", "type": "brand_cert_expiry"},
                        )
                        delivered = True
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
            except Exception:  # noqa: BLE001
                logger.warning(
                    "brand cert expiry notify failed cert=%s", cert.id, exc_info=True
                )

        self.stdout.write(
            f"document expiry: notified {doc_sent} BA(s) for compliance docs and "
            f"{cert_sent} BA(s) for brand certifications within {days}d; "
            f"marked {expired_count} expired."
        )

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
                f"Your {name} expires {when}. Renew and re-upload to keep your shift eligibility active.",
            )
        return (
            "Documents expiring soon",
            f"{len(docs)} of your compliance documents expire soon. Review and renew them in Spark.",
        )
