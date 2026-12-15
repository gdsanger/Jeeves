"""Prices per request for services that are not models (ADR 0087); Brave web search seeded."""

import datetime
from decimal import Decimal

from django.db import migrations, models


def seed(apps, schema_editor):
    ModelPrice = apps.get_model("jeeves_ai", "ModelPrice")
    ModelPrice.objects.get_or_create(
        provider="brave",
        model="web-search",
        valid_from=datetime.date(2026, 12, 1),
        defaults={
            "currency": "USD",
            "input_per_mtok": Decimal(0),
            "per_request": Decimal("0.005"),
            "note": "Brave Search API, 5 USD per 1,000 requests (5 USD free credit a month)",
        },
    )


class Migration(migrations.Migration):
    dependencies = [("jeeves_ai", "0004_aicall_agent_kind")]

    operations = [
        migrations.AddField(
            model_name="modelprice",
            name="per_request",
            field=models.DecimalField(
                decimal_places=6, default=0, max_digits=10, verbose_name="Preis je Aufruf"
            ),
        ),
        migrations.AlterField(
            model_name="aicall",
            name="kind",
            field=models.CharField(
                choices=[
                    ("complete", "Text"),
                    ("structured", "Strukturiert"),
                    ("embed", "Embedding"),
                    ("agent", "Agenten-Sitzung"),
                    ("service", "Dienst-Aufruf"),
                ],
                max_length=12,
                verbose_name="Art",
            ),
        ),
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
