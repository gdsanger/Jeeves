# Fact embeddings and supersedes for similar facts (ADR 0050).

import django.db.models.deletion
import pgvector.django.vector
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("jeeves_core", "0001_pgvector"),
        ("jeeves_memory", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="fact",
            name="embedding",
            field=pgvector.django.vector.VectorField(
                blank=True, dimensions=1024, null=True
            ),
        ),
        migrations.AddField(
            model_name="fact",
            name="embedding_model",
            field=models.CharField(blank=True, max_length=100),
        ),
        migrations.AddField(
            model_name="fact",
            name="supersedes",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="superseded_by",
                to="jeeves_memory.fact",
                verbose_name="Ersetzt",
            ),
        ),
    ]
