from django.db import migrations, models
from django.utils import timezone
from datetime import timedelta


def backfill_fortnightly_start_dates(apps, schema_editor):
    Dog = apps.get_model('api', 'Dog')
    IntakeDog = apps.get_model('api', 'IntakeDog')

    dogs = Dog.objects.filter(
        schedule_type='fortnightly', fortnightly_start_date__isnull=True,
    ).only('id', 'created_at')
    for dog in dogs.iterator():
        created = dog.created_at
        created_date = timezone.localtime(created).date() if timezone.is_aware(created) else created.date()
        anchor = created_date - timedelta(days=created_date.weekday())
        Dog.objects.filter(pk=dog.pk).update(fortnightly_start_date=anchor)

    intake_dogs = IntakeDog.objects.filter(
        schedule_type='fortnightly', fortnightly_start_date__isnull=True,
    ).select_related('request').only('id', 'request__created_at')
    for dog in intake_dogs.iterator():
        created = dog.request.created_at
        created_date = timezone.localtime(created).date() if timezone.is_aware(created) else created.date()
        anchor = created_date - timedelta(days=created_date.weekday())
        IntakeDog.objects.filter(pk=dog.pk).update(fortnightly_start_date=anchor)


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0113_dog_licence_details_reminders'),
    ]

    operations = [
        migrations.AddField(
            model_name='dog',
            name='fortnightly_start_date',
            field=models.DateField(
                blank=True,
                help_text='The first attendance week for a fortnightly schedule; the selected weekdays repeat every other week from this week.',
                null=True,
            ),
        ),
        migrations.AddField(
            model_name='intakedog',
            name='fortnightly_start_date',
            field=models.DateField(
                blank=True,
                help_text='The first attendance week for a fortnightly schedule.',
                null=True,
            ),
        ),
        migrations.RunPython(backfill_fortnightly_start_dates, migrations.RunPython.noop),
    ]
