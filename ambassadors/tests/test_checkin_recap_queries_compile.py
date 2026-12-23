"""The re-send and late-photo queries name fields that exist.

No database: each query is only turned into SQL, so a wrong field path fails in
under a second. ``test_checkin_recap_same_key.py`` runs them for real.
"""

from recaps.filed import custom_filed_q, legacy_filed_q
from recaps.models import (
    CheckinRecapSubmission,
    CustomFieldValue,
    CustomRecap,
    CustomRecapFile,
    Recap,
)


def test_resend_and_late_photo_queries_compile():
    own_recaps = CustomRecap.objects.filter(event_id=1, ambassador_id=2)
    old_answers = CustomFieldValue.objects.filter(custom_recap_id=3)
    kept = old_answers.filter(
        custom_field__custom_recap_template_id=4,
        custom_field__name__istartswith="Units sold: ",
    ).values_list("id", "custom_field_id")
    mine = CheckinRecapSubmission.objects.filter(ambassador_id=2)
    queries = [
        own_recaps.filter(id=3),
        own_recaps.filter(custom_filed_q()).filter(id__lt=3),
        kept,
        old_answers.exclude(id__in=[5, 6]),
        old_answers.values_list("custom_field_id", "value"),
        mine.filter(key="a-key"),
        CheckinRecapSubmission.objects.select_for_update().filter(pk=7),
        CustomRecapFile.objects.filter(custom_recap_id=3, url__in=["a.jpg"]),
        CustomRecap.objects.filter(co_activation_parent_id=3).select_related("tenant"),
        CustomRecap.objects.filter(custom_filed_q()),
        Recap.objects.filter(legacy_filed_q()),
    ]
    for qs in queries:
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert sql.startswith("SELECT")
