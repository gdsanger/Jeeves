from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("jeeves_context", "0008_matter_agira_project"),
    ]

    operations = [
        migrations.AddField(
            model_name="source",
            name="contexts_set_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="Etiketten gesetzt am"),
        ),
    ]
