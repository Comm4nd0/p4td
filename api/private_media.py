"""Gallery and incident media: private files behind short-lived signed links.

A dog's gallery is where staff photograph vaccination cards and medical notes,
and an incident's photos show injuries. Both used to sit under ``MEDIA_ROOT``,
which Caddy serves to anyone who has the link, for ever, signed in or not.
They now live under ``PRIVATE_MEDIA_ROOT`` beside the vaccination certificates.

Unlike a certificate, these files are shown by an image or video widget that
is handed a URL and fetches it with no login header, and app versions already
on people's phones will go on doing exactly that. So the *link* is the
credential, and it runs out:

* the API only puts a link in a response the caller was allowed to read (the
  owner/staff-scoped querysets behind ``photos/`` and ``incidents/``);
* a link is signed with ``SECRET_KEY`` and names one file, so it can be
  neither guessed nor pointed at another file;
* it stops working one to two ``LINK_WINDOW_SECONDS`` after it was made. The
  expiry is rounded to a window, not counted from "now", so the URL stays the
  same all day and the app's image cache (keyed on the URL) still works.

Certificates keep their stricter, login-only download (api/certificates.py):
``ALLOWED_PREFIXES`` means a link can never be made for, or used on, one.
"""

import os
import re
import time

from django.core import signing
from django.core.exceptions import SuspiciousFileOperation
from django.http import FileResponse, HttpResponse, HttpResponseNotFound, StreamingHttpResponse
from django.urls import reverse
from django.views.decorators.http import require_safe

from .certificates import PrivateMediaStorage

#: Folders under PRIVATE_MEDIA_ROOT a signed link may reach. Nothing else.
ALLOWED_PREFIXES = ('dog_photos/', 'incidents/')

#: A link lasts between one and two of these.
LINK_WINDOW_SECONDS = 24 * 60 * 60

#: What each stored extension is served as (api/validators.py decides what may
#: be uploaded). Spelt out because the slim production image has no
#: /etc/mime.types; anything else goes out as bytes no browser will render.
CONTENT_TYPES = {
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png',
    '.gif': 'image/gif', '.webp': 'image/webp',
    '.mp4': 'video/mp4', '.m4v': 'video/mp4', '.mov': 'video/quicktime',
    '.webm': 'video/webm', '.avi': 'video/x-msvideo', '.mkv': 'video/x-matroska',
    '.3gp': 'video/3gpp',
}

_SALT = 'api.private_media'
_CHUNK = 256 * 1024
_RANGE = re.compile(r'^bytes=(\d*)-(\d*)$')


def _is_allowed(name):
    return name.startswith(ALLOWED_PREFIXES) and '..' not in name.split('/')


def signed_media_url(name, now=None):
    """The link for one stored file, good until the end of the next window."""
    name = str(name).replace('\\', '/')
    if not _is_allowed(name):
        raise ValueError(f'No link can be made for {name!r}.')
    window = int((time.time() if now is None else now) // LINK_WINDOW_SECONDS)
    token = signing.Signer(salt=_SALT).sign_object(
        {'n': name, 'e': (window + 2) * LINK_WINDOW_SECONDS})
    # The file name on the end is for whoever fetches it (players and the
    # share sheet go by the extension); only the token is trusted.
    return reverse('private-media', args=[token, os.path.basename(name)])


class SignedMediaStorage(PrivateMediaStorage):
    """Private storage whose ``url()`` is a signed, expiring link."""

    def url(self, name):
        return signed_media_url(name)


_storage = None


def signed_media_storage():
    """Storage callable for the models, so migrations record this reference
    rather than an absolute path (see ``certificates.private_storage``)."""
    global _storage
    if _storage is None:
        _storage = SignedMediaStorage()
    return _storage


def _byte_range(header, size):
    """``(start, end)`` inclusive for a single-range header, ``None`` to send
    the whole file, or ``False`` when the range cannot be satisfied."""
    match = _RANGE.match((header or '').strip())
    if not match or match.groups() == ('', ''):
        return None
    first, last = match.groups()
    if first == '':
        length = int(last)
        if length == 0 or size == 0:
            return False
        return max(size - length, 0), size - 1
    start = int(first)
    if start >= size:
        return False
    end = min(int(last), size - 1) if last else size - 1
    return None if end < start else (start, end)


def _read_range(handle, start, length):
    with handle:
        handle.seek(start)
        while length > 0:
            data = handle.read(min(_CHUNK, length))
            if not data:
                return
            length -= len(data)
            yield data


@require_safe
def private_media(request, token, filename):
    """Serve the file a signed link names.

    A plain Django view with no login: image and video widgets send none, and
    the signature is the authority. Byte ranges are answered because iOS will
    not play a video from a server that ignores them.
    """
    try:
        claim = signing.Signer(salt=_SALT).unsign_object(token)
        name, expires = str(claim['n']), int(claim['e'])
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        return HttpResponseNotFound('Not found.')
    if expires <= time.time() or not _is_allowed(name):
        return HttpResponseNotFound('This link has expired.')

    try:
        handle = signed_media_storage().open(name, 'rb')
    except (FileNotFoundError, IsADirectoryError, SuspiciousFileOperation):
        return HttpResponseNotFound('Not found.')

    size = handle.size
    content_type = CONTENT_TYPES.get(
        os.path.splitext(name)[1].lower(), 'application/octet-stream')

    span = _byte_range(request.headers.get('Range'), size)
    if span is False:
        handle.close()
        response = HttpResponse(status=416)
        response['Content-Range'] = f'bytes */{size}'
    elif span is None:
        response = FileResponse(handle, content_type=content_type)
    else:
        start, end = span
        response = StreamingHttpResponse(
            _read_range(handle, start, end - start + 1), status=206, content_type=content_type)
        response['Content-Length'] = str(end - start + 1)
        response['Content-Range'] = f'bytes {start}-{end}/{size}'
    response['Accept-Ranges'] = 'bytes'
    # Kept by the phone that asked, for no longer than the link itself could
    # last, and never by a shared cache.
    response['Cache-Control'] = f'private, max-age={LINK_WINDOW_SECONDS}'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Content-Security-Policy'] = "default-src 'none'; sandbox"
    response['X-Robots-Tag'] = 'noindex'
    return response
