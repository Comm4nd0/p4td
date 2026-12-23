"""Gallery and incident media move out of the public media folder.

The storage change needs no database change; what matters is the files. This
*copies* them from MEDIA_ROOT to PRIVATE_MEDIA_ROOT under the same names, so
the new code finds every file the moment it starts while the old container —
still serving during a deploy's migrate step, and what a rollback goes back
to — goes on finding its own. ``manage.py privatise_media --apply`` then
removes the public copies, once the new version is up.
"""
import os
import shutil

from django.conf import settings
from django.db import migrations, models

import api.private_media


def copy_files(apps, schema_editor):
    for model_name in ('Photo', 'IncidentMedia'):
        model = apps.get_model('api', model_name)
        for names in model.objects.values_list('file', 'thumbnail').iterator():
            for name in filter(None, names):
                source = os.path.join(str(settings.MEDIA_ROOT), name)
                target = os.path.join(str(settings.PRIVATE_MEDIA_ROOT), name)
                if os.path.exists(target) or not os.path.isfile(source):
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copy2(source, f'{target}.partial')
                os.replace(f'{target}.partial', target)


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0114_fortnightly_start_date'),
    ]

    operations = [
        migrations.AlterField(
            model_name='photo',
            name='file',
            field=models.FileField(max_length=150, storage=api.private_media.signed_media_storage, upload_to='dog_photos/'),
        ),
        migrations.AlterField(
            model_name='photo',
            name='thumbnail',
            field=models.ImageField(blank=True, max_length=150, null=True, storage=api.private_media.signed_media_storage, upload_to='dog_photos/thumbnails/'),
        ),
        migrations.AlterField(
            model_name='incidentmedia',
            name='file',
            field=models.FileField(max_length=150, storage=api.private_media.signed_media_storage, upload_to='incidents/'),
        ),
        migrations.AlterField(
            model_name='incidentmedia',
            name='thumbnail',
            field=models.ImageField(blank=True, max_length=150, null=True, storage=api.private_media.signed_media_storage, upload_to='incidents/thumbnails/'),
        ),
        migrations.RunPython(copy_files, migrations.RunPython.noop),
    ]
