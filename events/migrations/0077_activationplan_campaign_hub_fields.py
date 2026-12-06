# Generated manually to match ActivationPlan campaign hub fields.

import django.contrib.postgres.fields
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("events", "0076_product_archive_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="activationplan",
            name="activation_types",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.CharField(max_length=32),
                blank=True,
                default=list,
                size=None,
            ),
        ),
        migrations.AddField(
            model_name="activationplan",
            name="budget_dollars",
            field=models.DecimalField(
                blank=True, decimal_places=2, max_digits=12, null=True
            ),
        ),
        migrations.AddField(
            model_name="activationplan",
            name="focus_retailers",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.CharField(max_length=120),
                blank=True,
                default=list,
                size=None,
            ),
        ),
        migrations.AddField(
            model_name="activationplan",
            name="focus_skus",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.CharField(max_length=120),
                blank=True,
                default=list,
                size=None,
            ),
        ),
        migrations.AddField(
            model_name="activationplan",
            name="stage",
            field=models.CharField(blank=True, default="active", max_length=24),
        ),
        migrations.AddField(
            model_name="activationplan",
            name="target_cases",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="activationplan",
            name="target_samples",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="activationplan",
            name="target_units_sold",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
    ]
