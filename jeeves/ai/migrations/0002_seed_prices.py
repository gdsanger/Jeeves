"""Seed the price table with the Claude list prices as of 2026-12 (USD per 1M tokens).

Cache writes are priced at 1.25x input (5-minute cache), cache reads at 0.05x / 0.1x input.
Haiku 5.5 prompts above 100K tokens cost more ($0.50 / $2.50); the table books the base
price, which underestimates such calls. Embedding prices depend on the host and are entered by hand once it is chosen.
"""

import datetime
from decimal import Decimal

from django.db import migrations

VALID_FROM = datetime.date(2026, 12, 1)
PRICES = [
    # model, input, output, cache read, cache write
    ("claude-opus-5-5", "4.00", "20.00", "0.20", "5.00"),
    ("claude-sonnet-5-5", "2.00", "10.00", "0.10", "2.50"),
    ("claude-haiku-5-5", "0.10", "0.50", "0.01", "0.125"),
]


def seed(apps, schema_editor):
    ModelPrice = apps.get_model("jeeves_ai", "ModelPrice")
    for model, inp, out, cread, cwrite in PRICES:
        ModelPrice.objects.get_or_create(
            provider="anthropic",
            model=model,
            valid_from=VALID_FROM,
            defaults={
                "currency": "USD",
                "input_per_mtok": Decimal(inp),
                "output_per_mtok": Decimal(out),
                "cache_read_per_mtok": Decimal(cread),
                "cache_write_per_mtok": Decimal(cwrite),
                "note": "List price 2026-12, seeded",
            },
        )


class Migration(migrations.Migration):
    dependencies = [("jeeves_ai", "0001_initial")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
