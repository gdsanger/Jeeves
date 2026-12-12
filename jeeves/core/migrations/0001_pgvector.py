from pgvector.django import VectorExtension

from django.db import migrations


class Migration(migrations.Migration):
    """Enable pgvector once, before any app stores embeddings."""

    initial = True
    dependencies = []
    operations = [VectorExtension()]
