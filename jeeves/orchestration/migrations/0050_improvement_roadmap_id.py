from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('jeeves_orchestration', '0049_improvement_pull_deployment'),
    ]

    operations = [
        migrations.AddField(
            model_name='improvementproposal',
            name='roadmap_id',
            field=models.CharField(blank=True, default='', max_length=3, verbose_name='Roadmap-ID'),
        ),
        migrations.AddConstraint(
            model_name='improvementproposal',
            constraint=models.UniqueConstraint(
                condition=models.Q(('roadmap_id', ''), _negated=True),
                fields=('on_behalf_of', 'roadmap_id'),
                name='improvement_roadmap_id_once',
            ),
        ),
    ]
