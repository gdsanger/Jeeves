"""BGE-M3 runs in Ollama on our own box (ADR 0021): booked at 0 EUR."""

import datetime
from decimal import Decimal

from django.db import migrations


def seed(apps, schema_editor):
    ModelPrice = apps.get_model("jeeves_ai", "ModelPrice")
    ModelPrice.objects.get_or_create(
        provider="embeddings",
        model="bge-m3",
        valid_from=datetime.date(2026, 12, 1),
        defaults={
            "currency": "EUR",
            "input_per_mtok": Decimal(0),
            "note": "Self-hosted Ollama, no per-token cost",
        },
    )


class Migration(migrations.Migration):
    dependencies = [("jeeves_ai", "0002_seed_prices")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
