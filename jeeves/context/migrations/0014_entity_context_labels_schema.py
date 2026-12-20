# Schema half of 0013: a separate migration, so the data step's pending triggers are
# committed before the index changes (PostgreSQL refuses them in one transaction).

from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("jeeves_context", "0013_entity_context_labels"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RemoveIndex(
            model_name="entity",
            name="jeeves_cont_on_beha_790522_idx",
        ),
        migrations.AddIndex(
            model_name="entity",
            index=models.Index(
                fields=["on_behalf_of", "kind"], name="jeeves_cont_on_beha_344653_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="entityidentifier",
            constraint=models.UniqueConstraint(
                condition=models.Q(("scheme", "email"), _negated=True),
                fields=("on_behalf_of", "scheme", "value"),
                name="entity_identifier_once",
            ),
        ),
        migrations.RemoveField(
            model_name="entityidentifier",
            name="context",
        ),
        migrations.RemoveField(
            model_name="entity",
            name="context",
        ),
    ]
