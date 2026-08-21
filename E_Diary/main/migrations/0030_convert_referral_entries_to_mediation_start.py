# Data migration: convert existing "Case referred to Karnataka Mediation Centre."
# mediation-type DiaryEntry rows into the new mediation_start type, and
# back-populate Case.mediation_referred_date from the referral entry's previous_date.

from django.db import migrations
import datetime


def convert_referral_entries(apps, schema_editor):
    DiaryEntry = apps.get_model('main', 'DiaryEntry')
    Case = apps.get_model('main', 'Case')
    EntryClassification = apps.get_model('payments', 'EntryClassification')
    EntryChargeItem = apps.get_model('payments', 'EntryChargeItem')

    # Locate referral entries still typed as 'mediation'
    referrals = DiaryEntry.objects.filter(
        entry_type='mediation',
        business__icontains='Case referred to Karnataka Mediation Centre',
    )
    referral_ids = list(referrals.values_list('id', flat=True))
    for entry in referrals:
        entry.entry_type = 'mediation_start'
        if entry.stage and 'Mediation' in entry.stage and 'Started' not in entry.stage:
            entry.stage = 'Mediation Started'
        entry.save(update_fields=['entry_type', 'stage'])

        # Back-fill case.mediation_referred_date from the entry's previous_date
        case = Case.objects.filter(pk=entry.case_id).first()
        if case and case.mediation_referred_date is None:
            try:
                ref_date = datetime.datetime.strptime(str(entry.previous_date), '%Y-%m-%d').date()
                case.mediation_referred_date = ref_date
                case.save(update_fields=['mediation_referred_date'])
            except (ValueError, TypeError):
                pass

    # Remove stale payment classifications/charge items that were auto-attached
    # to these referral entries before the entry_type change (referral is not
    # billable work — it is a pure tracking marker).
    stale = EntryClassification.objects.filter(diary_entry_id__in=referral_ids)
    EntryChargeItem.objects.filter(entry_classification__in=stale).delete()
    stale.delete()


def reverse_convert(apps, schema_editor):
    DiaryEntry = apps.get_model('main', 'DiaryEntry')
    referrals = DiaryEntry.objects.filter(
        entry_type='mediation_start',
        business__icontains='referred to Karnataka Mediation',
    )
    for entry in referrals:
        entry.entry_type = 'mediation'
        if entry.stage and 'Started' in entry.stage:
            entry.stage = 'Mediation'
        entry.save(update_fields=['entry_type', 'stage'])


class Migration(migrations.Migration):

    dependencies = [
        ('main', '0029_add_mediation_start_entry_type'),
        ('payments', '0007_multi_client_invoice'),
    ]

    operations = [
        migrations.RunPython(convert_referral_entries, reverse_convert),
    ]
