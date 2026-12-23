"""Regression tests for the 2026-11 security review."""
import io
import os
import shutil
import subprocess
import tempfile
import unittest

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image
from rest_framework.test import APIClient

from api.models import DayOffRequest, Dog, Photo

PASSWORD = 'Str0ng!Passw0rd'
PLAIN_STATIC = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}


def _png(name='photo.png'):
    buf = io.BytesIO()
    Image.new('RGB', (20, 20), 'red').save(buf, 'PNG')
    return SimpleUploadedFile(name, buf.getvalue(), content_type='image/png')


@override_settings(STORAGES=PLAIN_STATIC)
class SummernoteRoutesTests(TestCase):
    def test_editor_id_cannot_carry_script(self):
        response = self.client.get('/summernote/editor/x=1;alert(document.domain);(function(){})/')
        self.assertEqual(response.status_code, 404)

    def test_editor_is_not_public(self):
        response = self.client.get('/summernote/editor/id_body/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/admin/login/', response['Location'])

    def test_editor_still_serves_staff(self):
        User.objects.create_user('admin', password=PASSWORD, is_staff=True)
        self.client.login(username='admin', password=PASSWORD)
        response = self.client.get('/summernote/editor/id_body/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'initSummernote_id_body();')


class SignUpEmailTests(TestCase):
    def setUp(self):
        cache.clear()
        self.api = APIClient()

    def _sign_up(self, **extra):
        body = {'password': 'An0ther!Passw0rd', 'first_name': 'X', 'accept_privacy': True, **extra}
        return self.api.post('/auth/users/', body, format='json')

    def test_email_is_required(self):
        response = self._sign_up(username='sarah@p4td.test')
        self.assertEqual(response.status_code, 400)
        self.assertIn('email', response.data)

    def test_cannot_shadow_an_email_sign_in(self):
        User.objects.create_user('sarah', email='sarah@p4td.test', password=PASSWORD, is_staff=True)
        self._sign_up(username='sarah@p4td.test')
        self._sign_up(username='sarah@p4td.test', email='')
        login = self.api.post('/auth/token/login/', {'username': 'sarah@p4td.test', 'password': PASSWORD})
        self.assertEqual(login.status_code, 200)

    def test_email_matching_an_existing_username_is_refused(self):
        User.objects.create_user('Legacy@P4TD.test', password=PASSWORD)
        response = self._sign_up(username='legacy@p4td.test', email='legacy@p4td.test')
        self.assertEqual(response.status_code, 400)

    def test_normal_sign_up_still_works(self):
        response = self._sign_up(username='new@p4td.test', email='new@p4td.test')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(User.objects.get(email='new@p4td.test').username, 'new@p4td.test')


class MediaFilenameTests(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media, PRIVATE_MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)
        self.owner = User.objects.create_user('o@x.test', email='o@x.test', password=PASSWORD)
        self.dog = Dog.objects.create(name='Rex', owner=self.owner)
        self.api = APIClient()
        self.api.force_authenticate(self.owner)

    def _post_video(self, name='VID_20261130_101500.mp4', content=b'not really a video'):
        upload = SimpleUploadedFile(name, content, content_type='video/mp4')
        return self.api.post('/api/photos/', {
            'dog': self.dog.id, 'media_type': 'VIDEO', 'file': upload,
            'taken_at': '2026-11-30T10:00:00Z'}, format='multipart')

    def test_video_is_not_stored_under_the_uploaded_name(self):
        response = self._post_video()
        self.assertEqual(response.status_code, 201, response.data)
        stored = Photo.objects.get().file.name
        self.assertNotIn('VID_20261130', stored)
        self.assertRegex(stored, r'^dog_photos/[0-9a-f]{32}\.mp4$')

    def test_client_cannot_supply_a_thumbnail(self):
        photo_id = self._post_video().data['id']
        response = self.api.patch(f'/api/photos/{photo_id}/', {'thumbnail': _png('chosen-name.png')}, format='multipart')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Photo.objects.get().thumbnail)

    def test_replacing_a_photo_file_re_encodes_it(self):
        response = self.api.post('/api/photos/', {
            'dog': self.dog.id, 'media_type': 'PHOTO', 'file': _png(),
            'taken_at': '2026-11-30T10:00:00Z'}, format='multipart')
        self.assertEqual(response.status_code, 201, response.data)
        response = self.api.patch(
            f"/api/photos/{response.data['id']}/", {'file': _png('holiday-at-12-high-st.png')}, format='multipart')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertRegex(Photo.objects.get().file.name, r'^dog_photos/[0-9a-f]{32}\.jpg$')

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg not installed')
    def test_real_video_still_gets_a_thumbnail(self):
        path = os.path.join(self.media, 'src.mp4')
        subprocess.run(['ffmpeg', '-f', 'lavfi', '-i', 'color=c=blue:s=64x64:d=1', '-pix_fmt', 'yuv420p', '-y', path],
                       capture_output=True, check=True)
        with open(path, 'rb') as handle:
            response = self._post_video(content=handle.read())
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(Photo.objects.get().thumbnail)


class DayOffIsStaffOnlyTests(TestCase):
    def test_client_cannot_file_a_day_off(self):
        owner = User.objects.create_user('o@x.test', email='o@x.test', password=PASSWORD)
        api = APIClient()
        api.force_authenticate(owner)
        response = api.post('/api/day-off-requests/', {'date': '2027-01-05'}, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(DayOffRequest.objects.count(), 0)
        self.assertEqual(api.get('/api/day-off-requests/my_requests/').status_code, 403)

    def test_staff_still_can(self):
        staff = User.objects.create_user('s', password=PASSWORD, is_staff=True)
        api = APIClient()
        api.force_authenticate(staff)
        response = api.post('/api/day-off-requests/', {'date': '2027-01-05'}, format='json')
        self.assertEqual(response.status_code, 201)
