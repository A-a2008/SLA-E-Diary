from django.db import migrations

from main.constants import CONSUMER_COURTS


def mark_consumer_unsupported(apps, schema_editor):
    Case = apps.get_model('main', 'Case')
    Case.objects.filter(
        court__in=CONSUMER_COURTS,
        cnr__isnull=False,
    ).exclude(cnr='').update(ecourts_status='unsupported')


def unmark_consumer(apps, schema_editor):
    Case = apps.get_model('main', 'Case')
    Case.objects.filter(
        court__in=CONSUMER_COURTS,
        ecourts_status='unsupported',
    ).update(ecourts_status='pending')


class Migration(migrations.Migration):

    dependencies = [
        ('main', '0031_judge_on_leave'),
    ]

    operations = [
        migrations.RunPython(mark_consumer_unsupported, unmark_consumer),
    ]
