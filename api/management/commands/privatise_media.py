import filecmp
import os
import shutil

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from api.models import IncidentMedia, Photo


class Command(BaseCommand):
    help = (
        'Finish moving gallery and incident media out of the public media folder '
        '(migration 0115 only copied it). For every file the database points at: '
        'make sure the private copy exists and is identical, then remove the '
        'public one. Lists by default; --apply does it. Safe to run again.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Copy and remove, rather than list.')

    def handle(self, *args, **options):
        apply = options['apply']
        copied = removed = 0
        missing, different = [], []

        for name in sorted(self._names()):
            public = os.path.join(str(settings.MEDIA_ROOT), name)
            private = os.path.join(str(settings.PRIVATE_MEDIA_ROOT), name)
            if not os.path.isfile(public):
                if not os.path.isfile(private):
                    missing.append(name)
                continue
            if not os.path.isfile(private):
                # Uploaded by the old container between the migration and the
                # swap to the new one.
                copied += 1
                if apply:
                    os.makedirs(os.path.dirname(private), exist_ok=True)
                    shutil.copy2(public, f'{private}.partial')
                    os.replace(f'{private}.partial', private)
            elif not filecmp.cmp(public, private, shallow=False):
                different.append(name)
                continue
            removed += 1
            if apply:
                if not filecmp.cmp(public, private, shallow=False):
                    raise CommandError(f'{name}: the private copy does not match; nothing more removed.')
                os.remove(public)

        verb = '' if apply else 'would be '
        self.stdout.write(f'{copied} file(s) {verb}copied, {removed} public file(s) {verb}removed.')
        for name in missing:
            self.stdout.write(f'  on neither side: {name}')
        for name in different:
            self.stdout.write(f'  copies differ, left alone: {name}')
        for name in self._strays():
            # Nothing in the database points at these, so they are not this
            # command's to delete — but they are still public.
            self.stdout.write(f'  still public, no record of it: {name}')
        if different:
            raise CommandError(f'{len(different)} file(s) need looking at by hand.')

    @staticmethod
    def _names():
        names = set()
        for model in (Photo, IncidentMedia):
            for row in model.objects.values_list('file', 'thumbnail').iterator():
                names.update(name for name in row if name)
        return names

    def _strays(self):
        known = self._names()
        root = str(settings.MEDIA_ROOT)
        for folder in ('dog_photos', 'incidents'):
            for path, _, files in os.walk(os.path.join(root, folder)):
                for filename in sorted(files):
                    name = os.path.relpath(os.path.join(path, filename), root).replace(os.sep, '/')
                    if name not in known:
                        yield name
