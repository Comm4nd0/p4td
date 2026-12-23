"""Gallery and incident media are private, reached by signed links that expire."""
import io
import os
import shutil
import tempfile
import time
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Dog, Incident, IncidentMedia, Photo
from .private_media import LINK_WINDOW_SECONDS, signed_media_url

BODY = bytes(range(256)) * 4


class PrivateMediaCase(TestCase):
    def setUp(self):
        self.public = tempfile.mkdtemp()
        self.private = tempfile.mkdtemp()
        for folder in (self.public, self.private):
            self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.public, PRIVATE_MEDIA_ROOT=self.private)
        override.enable()
        self.addCleanup(override.disable)

        self.owner = User.objects.create_user('o@x.test', email='o@x.test', password='pw')
        self.staff = User.objects.create_user('staff', password='pw', is_staff=True)
        self.dog = Dog.objects.create(name='Rex', owner=self.owner)
        self.photo = Photo.objects.create(
            dog=self.dog, taken_at=timezone.now(), file=ContentFile(BODY, name='card.jpg'))
        self.anonymous = APIClient()

    def _path(self, root, name):
        return os.path.join(root, name)


class SignedLinkTests(PrivateMediaCase):
    def test_the_file_is_private_and_the_api_link_opens_it_without_a_login(self):
        self.assertTrue(os.path.exists(self._path(self.private, self.photo.file.name)))
        self.assertFalse(os.path.exists(self._path(self.public, self.photo.file.name)))
        self.assertEqual(self.anonymous.get(f'/media/{self.photo.file.name}').status_code, 404)

        api = APIClient()
        api.force_authenticate(self.owner)
        url = api.get(f'/api/photos/by_dog/?dog_id={self.dog.id}').data[0]['file']
        self.assertTrue(url.startswith('http://testserver/api/private-media/'), url)
        response = self.anonymous.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), BODY)
        self.assertEqual(response['Content-Type'], 'image/jpeg')
        self.assertIn('private', response['Cache-Control'])

    def test_incident_media_links_work_too(self):
        incident = Incident.objects.create(title='Scuffle', description='x', reported_by=self.staff)
        media = IncidentMedia.objects.create(incident=incident, file=ContentFile(BODY, name='gate.mp4'), media_type='VIDEO')
        api = APIClient()
        api.force_authenticate(self.staff)
        url = api.get(f'/api/incidents/{incident.id}/').data['media'][0]['file']
        response = self.anonymous.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'video/mp4')

        path = self._path(self.private, media.file.name)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(api.delete(f'/api/incidents/{incident.id}/media/{media.id}/').status_code, 200)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.anonymous.get(url).status_code, 404)

    def test_the_link_is_the_same_all_day_and_then_runs_out(self):
        start = 20_000 * LINK_WINDOW_SECONDS
        name = self.photo.file.name
        url = signed_media_url(name, now=start)
        self.assertEqual(url, signed_media_url(name, now=start + LINK_WINDOW_SECONDS - 1))
        self.assertNotEqual(url, signed_media_url(name, now=start + LINK_WINDOW_SECONDS))
        with patch('api.private_media.time.time', return_value=start + 2 * LINK_WINDOW_SECONDS - 1):
            self.assertEqual(self.anonymous.get(url).status_code, 200)
        with patch('api.private_media.time.time', return_value=start + 2 * LINK_WINDOW_SECONDS):
            self.assertEqual(self.anonymous.get(url).status_code, 404)

    def test_a_tampered_link_is_refused(self):
        url = signed_media_url(self.photo.file.name)
        token = url.split('/')[3]
        for bad in (token[:-1] + ('A' if token[-1] != 'A' else 'B'), 'x' + token, 'nonsense'):
            self.assertEqual(self.anonymous.get(f'/api/private-media/{bad}/card.jpg').status_code, 404)

    def test_no_link_can_reach_a_certificate_or_climb_out(self):
        from django.core import signing
        for name in ('vaccination_certificates/1/a.pdf', 'dog_photos/../vaccination_certificates/1/a.pdf', '/etc/passwd'):
            with self.assertRaises(ValueError):
                signed_media_url(name)
            # Even correctly signed, the view looks at the name again.
            token = signing.Signer(salt='api.private_media').sign_object({'n': name, 'e': time.time() + 60})
            self.assertEqual(self.anonymous.get(f'/api/private-media/{token}/a.pdf').status_code, 404)

    def test_byte_ranges_for_video_players(self):
        url = signed_media_url(self.photo.file.name)
        size = len(BODY)
        for header, start, end in (
            ('bytes=0-1', 0, 1), ('bytes=1000-', 1000, size - 1),
            ('bytes=-10', size - 10, size - 1), ('bytes=5-999999', 5, size - 1),
        ):
            response = self.anonymous.get(url, HTTP_RANGE=header)
            self.assertEqual(response.status_code, 206, header)
            self.assertEqual(response['Content-Range'], f'bytes {start}-{end}/{size}')
            self.assertEqual(int(response['Content-Length']), end - start + 1)
            self.assertEqual(b''.join(response.streaming_content), BODY[start:end + 1])
        self.assertEqual(self.anonymous.get(url, HTTP_RANGE=f'bytes={size}-').status_code, 416)
        self.assertEqual(self.anonymous.get(url, HTTP_RANGE='lines=1-2').status_code, 200)
        self.assertEqual(self.anonymous.post(url).status_code, 405)


class PrivatiseMediaTests(PrivateMediaCase):
    """The clean-up half of the move: migration 0115 copies, this removes."""

    def _publish(self, name, body=BODY):
        path = self._path(self.public, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as handle:
            handle.write(body)
        return path

    def _run(self, **options):
        out = io.StringIO()
        call_command('privatise_media', stdout=out, **options)
        return out.getvalue()

    def test_lists_by_default_and_removes_only_with_apply(self):
        public = self._publish(self.photo.file.name)
        self.assertIn('1 public file(s) would be removed', self._run())
        self.assertTrue(os.path.exists(public))
        self._run(apply=True)
        self.assertFalse(os.path.exists(public))
        self.assertTrue(os.path.exists(self._path(self.private, self.photo.file.name)))

    def test_a_file_the_migration_missed_is_copied_first(self):
        public = self._publish(self.photo.file.name)
        os.remove(self._path(self.private, self.photo.file.name))
        self._run(apply=True)
        self.assertFalse(os.path.exists(public))
        with open(self._path(self.private, self.photo.file.name), 'rb') as handle:
            self.assertEqual(handle.read(), BODY)

    def test_copies_that_differ_are_left_alone(self):
        public = self._publish(self.photo.file.name, b'something else')
        with self.assertRaises(CommandError):
            self._run(apply=True)
        self.assertTrue(os.path.exists(public))

    def test_a_file_with_no_record_is_reported_not_deleted(self):
        stray = self._publish('incidents/old.jpg')
        self.assertIn('incidents/old.jpg', self._run(apply=True))
        self.assertTrue(os.path.exists(stray))

    def test_the_migration_copies_and_leaves_the_public_file(self):
        from importlib import import_module
        from django.apps import apps
        public = self._publish(self.photo.file.name)
        private = self._path(self.private, self.photo.file.name)
        os.remove(private)
        import_module('api.migrations.0115_private_gallery_and_incident_media').copy_files(apps, None)
        self.assertTrue(os.path.exists(private))
        self.assertTrue(os.path.exists(public))
