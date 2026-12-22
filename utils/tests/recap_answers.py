"""Answers for a recap whose saved text a test writes by hand.

A brand reads saved signals and tags only while the recap's answers still say
them, so such a recap needs an answer that does."""

from recaps import models


def add_answer(recap, value, *, question="Store notes"):
    by = recap.created_by
    template = recap.custom_recap_template
    field = models.CustomField.objects.filter(
        custom_recap_template=template, name=question
    ).first()
    if field is None:
        field = models.CustomField.objects.create(
            name=question,
            custom_recap_template=template,
            custom_field_type=models.CustomRecapFieldType.objects.create(
                name="Text", created_by=by
            ),
            recap_section=models.RecapSection.objects.create(
                name=question, tenant=recap.tenant, created_by=by
            ),
            created_by=by,
        )
    return models.CustomFieldValue.objects.create(
        custom_recap=recap, custom_field=field, value=value, created_by=by
    )


def add_signal_answer(recap):
    """One answer that says everything in ``recap.store_signals``."""
    said = [
        str(part)
        for bucket in (recap.store_signals or {}).values()
        if isinstance(bucket, dict)
        for key, part in bucket.items()
        if key != "flagged" and part
    ]
    return add_answer(recap, ". ".join(said))
