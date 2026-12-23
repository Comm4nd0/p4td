from rest_framework import viewsets, mixins, status as drf_status
from rest_framework.response import Response
from rest_framework.decorators import action, api_view, permission_classes as perm_classes, throttle_classes
from rest_framework.permissions import IsAuthenticated, IsAdminUser, AllowAny, BasePermission, SAFE_METHODS
from rest_framework.throttling import AnonRateThrottle, ScopedRateThrottle
from rest_framework.parsers import MultiPartParser, FormParser
from django.contrib.auth.models import User
from django.core.mail import send_mail, EmailMessage
from django.conf import settings
from django.db.models import Prefetch, Q, Sum
from decimal import Decimal
from .pagination import FeedPagination, OptInPagination
from .dog_changes import acting_as, log_change, log_activity, snapshot as dog_snapshot, diff as dog_diff, snapshot_fields, diff_fields
from .activity import ActivityLogMixin, person
from .models import Dog, Photo, UserProfile, DateChangeRequest, DateChangeRequestHistory, GroupMedia, MediaReaction, Comment, BoardingRequest, BoardingRequestHistory, DeviceToken, DailyDogAssignment, DogWeekdayPickup, PasswordResetOTP, DogProfileChangeRequest, IntakeRequest, IntakeDog, DogLinkRequest, VaccinationCertificate
from .serializers import DogSerializer, PhotoSerializer, UserProfileSerializer, DateChangeRequestSerializer, GroupMediaSerializer, OwnerDetailSerializer, CommentSerializer, BoardingRequestSerializer, DeviceTokenSerializer, DailyDogAssignmentSerializer, DogWeekdayPickupSerializer, RequestPasswordResetSerializer, VerifyOTPSerializer, ResetPasswordSerializer, ChangePasswordSerializer, ChangeEmailSerializer, ContactInquirySerializer, PublicContactInquirySerializer, DogProfileChangeRequestSerializer, IntakeRequestSerializer, DogLinkRequestSerializer
from website.models import ContactInquiry

import calendar
import logging

logger = logging.getLogger(__name__)

# Dog fields an owner may propose to change via a profile-change request. Used
# both when building the request and when applying it on approval, so the
# approval step can re-enforce the whitelist (defense in depth — B19).
OWNER_EDITABLE_DOG_FIELDS = ['name', 'food_instructions', 'medical_notes', 'registered_vet', 'address', 'postcode', 'access_instructions', 'contact_number', 'emergency_contact_number', 'daycare_days', 'schedule_type', 'fortnightly_start_date', 'preferred_dropoff_time', 'sex', 'date_of_birth', 'last_vaccination_date', 'last_flea_treatment_date', 'last_worm_treatment_date', 'consents', 'enrichment_plan']
#: Of those, the ones a client must keep filled in: when a dog is hurt or a
#: pickup goes wrong, staff can only act if a number is on file. Enforced on
#: owner edits here (a change request may not blank them) and on the booking
#: form (IntakeRequestSerializer). Staff are deliberately exempt — a dog moved
#: over from the paper book often arrives without them, so the app warns a
#: staff member instead of refusing the save.
CLIENT_REQUIRED_DOG_FIELDS = ('contact_number', 'emergency_contact_number')


def dog_listing_queryset():
    """Dog queryset with everything DogSerializer renders already loaded.

    Shared so that every endpoint returning dogs gets the same constant query
    count. In particular `future_removed_assignments` (and likewise
    `future_active_assignments`, for `assigned_dates`) must be prefetched:
    without it, DogSerializer.get_cancelled_dates falls through to a per-dog
    query, which is ~30 extra round-trips on the staff dashboard's hottest
    endpoint (unassigned_dogs) — it built its own queryset and missed this.
    """
    removed_assignments = Prefetch(
        'daily_assignments',
        queryset=DailyDogAssignment.objects.filter(
            status='REMOVED', date__gte=timezone.localdate()
        ).only('id', 'dog_id', 'date', 'status'),
        to_attr='future_removed_assignments',
    )
    active_assignments = Prefetch(
        'daily_assignments',
        queryset=DailyDogAssignment.objects.filter(
            date__gte=timezone.localdate()
        # `booking` is read by `DogSerializer.get_assigned_dates`; left out
        # of `only()` it is one query per row, and a 500 on any row a schedule
        # edit has just released.
        ).exclude(status='REMOVED').only('id', 'dog_id', 'date', 'status', 'booking'),
        to_attr='future_active_assignments',
    )
    certificates = Prefetch(
        'vaccination_certificates',
        queryset=VaccinationCertificate.objects.only('id', 'dog_id', 'vaccination_date', 'created_at'),
    )
    return Dog.objects.select_related('owner__profile').prefetch_related(
        'vaccinations', 'additional_owners__profile', removed_assignments,
        active_assignments, certificates, 'alternative_addresses',
        pending_profile_changes_prefetch(),
    )


def pending_profile_changes_prefetch():
    """The dog's undecided owner profile changes, as
    ``Dog.licence_details_state`` reads them (``pending_profile_changes``)."""
    return Prefetch(
        'profile_change_requests',
        queryset=DogProfileChangeRequest.objects.filter(status='PENDING')
        .only('id', 'dog_id', 'proposed_changes', 'created_at').order_by('created_at'),
        to_attr='pending_profile_changes',
    )


def _truthy(value):
    """Interpret a JSON/form flag from a client that may send a bool or a string."""
    return str(value).lower() in ('1', 'true', 'yes')


def _user_owns_dog(user, dog):
    """True when ``user`` may act on ``dog`` — primary owner, co-owner, or staff.

    Mirrors the ``Q(owner=user) | Q(additional_owners=user)`` scoping used by
    every owner-facing ``get_queryset``. ``get_queryset`` only limits which rows
    a caller may *read*; this is the check for what they may write.
    """
    if user.is_staff:
        return True
    if dog is None:
        return False
    if dog.owner_id == user.id:
        return True
    return dog.additional_owners.filter(id=user.id).exists()


def _require_dog_access(user, dog, message):
    """Raise PermissionDenied unless ``user`` may act on ``dog``."""
    if not _user_owns_dog(user, dog):
        from rest_framework.exceptions import PermissionDenied
        raise PermissionDenied(message)


def _staff_has_flag(user, flag):
    """True when ``user`` holds the ``UserProfile`` capability ``flag``.
    Superusers always pass; everyone else must be staff with the flag set."""
    if user.is_superuser:
        return True
    return bool(user.is_staff and getattr(getattr(user, 'profile', None), flag, False))


def _require_staff_flag(user, flag, message):
    """Raise PermissionDenied unless ``user`` holds ``flag`` (see above)."""
    if not _staff_has_flag(user, flag):
        from rest_framework.exceptions import PermissionDenied
        raise PermissionDenied(message)


def _bad_request(message):
    """A 400 whose body is ``{"detail": message}``, raised from anywhere."""
    from rest_framework.exceptions import ValidationError
    return ValidationError({'detail': message})


def _parse_id(value, name):
    """``value`` as a positive int, or a 400 naming the parameter. Client ids
    reach ``.get(id=...)``/``.filter(...)`` raw otherwise, and a non-numeric
    one is a ValueError — a 500 — rather than a bad request."""
    if isinstance(value, bool):
        raise _bad_request(f'{name} must be a whole number.')
    try:
        return int(value)
    except (TypeError, ValueError):
        raise _bad_request(f'{name} must be a whole number.')


def _parse_iso_date(value, default=None):
    """A YYYY-MM-DD string as a date (``default`` when empty), or a 400.
    Anything that isn't a string is refused too: ``date.fromisoformat`` raises
    TypeError on a number, which the ValueError handlers never caught."""
    from datetime import date as date_cls
    if value in (None, ''):
        return default
    try:
        return date_cls.fromisoformat(value)
    except (TypeError, ValueError):
        raise _bad_request('Invalid date format. Use YYYY-MM-DD.')


def _uk(d):
    """A date as the log writes it."""
    return d.strftime('%d/%m/%Y') if d else ''


def _date_request_desc(instance):
    """'extra day for Buddy on 01/10/2026' — the noun phrase every
    date-change log line is built on."""
    dog = instance.dog.name
    if instance.request_type == 'ADD_DAY':
        return f'extra day for {dog} on {_uk(instance.new_date)}'
    if instance.request_type == 'CANCEL':
        return f'cancellation for {dog} on {_uk(instance.original_date)}'
    return f'date change for {dog} from {_uk(instance.original_date)} to {_uk(instance.new_date)}'


def _log_boarding(instance, actor, action, summary, changes=None):
    """A boarding entry is about its dogs: linked to the dog when there is
    exactly one, named after all of them otherwise."""
    dogs = list(instance.dogs.all())
    log_activity(
        'BOOKINGS', ', '.join(d.name for d in dogs) or person(instance.owner),
        action=action, summary=summary, actor=actor,
        dog=dogs[0] if len(dogs) == 1 else None, changes=changes,
    )


def _boarding_desc(instance):
    dogs = ', '.join(d.name for d in instance.dogs.all())
    return f'boarding {_uk(instance.start_date)}–{_uk(instance.end_date)} for {dogs}'


def _log_assignment(assignment, actor, summary, action='ASSIGNED'):
    log_change(assignment.dog, category='SCHEDULE', action=action, actor=actor, summary=summary)


def _notify_late_change(dog, days, actor):
    """Tell the day's team about a change the 18:00 summary has missed —
    ``notifications.notify_late_schedule_change``, once per affected date."""
    from .notifications import notify_late_schedule_change
    for day in sorted({d for d in days if d is not None}):
        notify_late_schedule_change(dog, day, actor=actor)


def _boarding_day_role(day, span):
    """Where ``day`` falls in a stay spanning ``span`` (start, end) — arrival,
    departure, a night in between — or None outside it (or with no stay)."""
    if span is None or not (span[0] <= day <= span[1]):
        return None
    return 'START' if day == span[0] else 'END' if day == span[1] else 'MID'


def _notify_boarding_late_change(old_span, old_dog_ids, new_span, new_dog_ids, actor):
    """A booked stay moved, appeared or went away: push the team about each
    dog whose today or tomorrow now looks different (arriving, leaving,
    boarding, or not boarding any more) once the 18:00 summary has gone.
    Pass a span only for an *approved* stay — anything else books nothing."""
    from datetime import timedelta
    from django.utils import timezone
    from .scheduling import is_late_change_day

    today = timezone.localdate()
    late_days = [d for d in (today, today + timedelta(days=1)) if is_late_change_day(d)]
    if not late_days:
        return
    old_dog_ids, new_dog_ids = set(old_dog_ids), set(new_dog_ids)
    for dog in Dog.objects.filter(id__in=old_dog_ids | new_dog_ids):
        before = old_span if dog.id in old_dog_ids else None
        after = new_span if dog.id in new_dog_ids else None
        days = [d for d in late_days if _boarding_day_role(d, before) != _boarding_day_role(d, after)]
        if days:
            _notify_late_change(dog, days, actor)


def _date_request_days(instance):
    """The dates an approved date-change request changes."""
    days = []
    if instance.request_type in ('CANCEL', 'CHANGE'):
        days.append(instance.original_date)
    if instance.request_type in ('ADD_DAY', 'CHANGE'):
        days.append(instance.new_date)
    return days


def _apply_schedule_change(
    dog, old_daycare_days, old_schedule_type, old_fortnightly_start_date, *, actor,
):
    """After a dog's ``daycare_days``/``schedule_type`` were saved: release the
    weekdays it no longer comes on — roster entry *and* the future days already
    booked from it (``scheduling.release_dropped_weekdays``). A dog that became
    ad hoc loses every regular weekday; otherwise only the dropped ones. Shared
    by the staff edit and an approved owner change request."""
    from .scheduling import release_dropped_weekdays

    old_days = {int(d) for d in (old_daycare_days or [])}
    new_days = {int(d) for d in (dog.daycare_days or [])}
    if old_schedule_type != 'ad_hoc' and dog.schedule_type == 'ad_hoc':
        # The roster must be empty for an ad-hoc dog, whatever its old days said.
        DogWeekdayPickup.objects.filter(dog=dog).delete()
        release_dropped_weekdays(dog, old_days, actor=actor)
        return
    release_dropped_weekdays(dog, old_days - new_days, actor=actor)
    if (
        old_schedule_type != dog.schedule_type
        or old_fortnightly_start_date != dog.fortnightly_start_date
    ):
        from .scheduling import release_unscheduled_regular_assignments
        release_unscheduled_regular_assignments(dog, actor=actor)


def _validate_proposed_dog_changes(dog, proposed, context):
    """Hold an owner's proposed dog changes to ``DogSerializer``'s rules.

    Returns ``(stored, validated)``: ``stored`` is the JSON-safe dict kept on
    the change request (``daycare_days`` normalised to sorted ints),
    ``validated`` the typed values to put on the dog. Raises DRF's
    ValidationError (a 400) when a value would not be accepted from staff
    either. Used when the request is made and again when it is approved, so a
    row written before this check existed can't reach ``dog.save()`` unchecked.
    """
    from rest_framework import serializers as drf_serializers

    proposed = {f: v for f, v in proposed.items() if f in OWNER_EDITABLE_DOG_FIELDS}
    if not proposed:
        return {}, {}
    fields = DogSerializer(context=context).fields
    stored = {}
    for name, value in proposed.items():
        field = fields.get(name)
        if field is None:
            continue
        # "Cleared" arrives as '' or null depending on the client; give each
        # column the empty value it can hold.
        if value is None and not field.allow_null:
            value = ''
        elif value == '' and isinstance(field, drf_serializers.DateField) and field.allow_null:
            value = None
        stored[name] = value
    serializer = DogSerializer(dog, data=stored, partial=True, context=context)
    serializer.is_valid(raise_exception=True)
    validated = dict(serializer.validated_data)
    if 'daycare_days' in validated:
        stored['daycare_days'] = list(validated['daycare_days'])
    # Stored as the cleaned {key: bool}, whether it came as JSON or as the
    # JSON text of a multipart body, so the review screen has one shape.
    if 'consents' in validated:
        stored['consents'] = validated['consents']
    return stored, validated


_WEEKDAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']


def _compute_date_change_is_charged(request_type, original_date):
    """Late-change fee rule, computed server-side so an owner can't dodge it by
    sending is_charged=false (B2). Mirrors the app: a CANCEL/CHANGE is charged
    when the original date is within one month of today; ADD_DAY is never
    charged."""
    if request_type == 'ADD_DAY' or not original_date:
        return False
    from datetime import date, timedelta
    from django.utils import timezone
    today = timezone.localdate()
    # One month from today, matching the Flutter DateTime(y, m + 1, d) rollover.
    y, m, d = today.year, today.month + 1, today.day
    y += (m - 1) // 12
    m = (m - 1) % 12 + 1
    one_month_later = date(y, m, 1) + timedelta(days=d - 1)
    return original_date < one_month_later


class DeviceTokenViewSet(viewsets.ModelViewSet):
    serializer_class = DeviceTokenSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return DeviceToken.objects.filter(user=self.request.user)

    def create(self, request, *args, **kwargs):
        # Check if token already exists
        token = request.data.get('token')
        if token:
            existing = DeviceToken.objects.filter(token=token).first()
            if existing:
                # If it belongs to a different user, reassign it
                if existing.user != request.user:
                    existing.user = request.user
                # Determine device_type from request if available and not set
                device_type = request.data.get('device_type')
                if device_type and existing.device_type != device_type:
                    existing.device_type = device_type
                # Always save, even when nothing changed: the app re-registers
                # on every launch and prune_device_tokens keeps tokens alive by
                # updated_at, so a no-op re-registration must still refresh the
                # timestamp or live devices get pruned after 90 days.
                existing.save()

                # Return the existing token with 200 OK
                serializer = self.get_serializer(existing)
                return Response(serializer.data)

        # Otherwise create new
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=False, methods=['post'])
    def deregister(self, request):
        """Remove this device's token on logout so the device stops receiving
        the logged-out user's notifications. Scoped to the caller's own tokens;
        a token that was already reassigned to another account is left alone."""
        token = request.data.get('token')
        if not token:
            return Response({'detail': 'token is required'}, status=400)
        deleted, _ = DeviceToken.objects.filter(token=token, user=request.user).delete()
        return Response({'deleted': bool(deleted)})
from django.utils import timezone
from django.core.files.base import ContentFile
import io
from PIL import Image
import os
import tempfile
import subprocess
import uuid

from rest_framework.exceptions import ValidationError as DRFValidationError


class ImageProcessingError(DRFValidationError):
    """Raised when an upload cannot be decoded or re-encoded as an image.

    These helpers used to swallow the failure and return the *original* file
    unchanged, which stored the raw upload under its attacker-chosen filename in
    a publicly-served media directory. Subclassing DRF's ValidationError makes
    every one of the ~12 call sites return 400 instead, with no per-site
    handling.
    """

    def __init__(self, reason=''):
        logger.warning('Rejected an unprocessable image upload: %s', reason)
        super().__init__({'file': ["That file couldn't be read as an image."]})


def _decode_upload(image_file):
    """Open an upload as a Pillow image, oriented per its EXIF data."""
    from PIL import ImageOps
    from .validators import MAX_IMAGE_UPLOAD_BYTES, MAX_IMAGE_UPLOAD_PIXELS
    try:
        # Every image upload comes through here, so this is where the two
        # limits live: bytes on the wire, and pixels once decoded. A file
        # under a megabyte can declare a canvas that decodes to half a
        # gigabyte, and Image.open only reads the header — so check the
        # declared size before anything (exif_transpose, convert) loads it.
        size = getattr(image_file, 'size', None)
        if size is not None and size > MAX_IMAGE_UPLOAD_BYTES:
            raise ValueError(f'upload is {size} bytes, over the {MAX_IMAGE_UPLOAD_BYTES} limit')
        image_file.seek(0)
        img = Image.open(image_file)
        if img.width * img.height > MAX_IMAGE_UPLOAD_PIXELS:
            raise ValueError(
                f'image is {img.width}x{img.height}, over the {MAX_IMAGE_UPLOAD_PIXELS} pixel limit')
        img = ImageOps.exif_transpose(img)
        # JPEG can only encode RGB/L/CMYK, so normalise everything else —
        # palette, transparency, 16-bit greyscale — rather than letting save()
        # fail later and fall back to storing the raw upload.
        if img.mode not in ('RGB', 'L', 'CMYK'):
            img = img.convert('RGB')
        return img
    except Exception as exc:
        raise ImageProcessingError(str(exc)) from exc


def _encode_jpeg(img, size, quality, name):
    im = img.copy()
    if im.width > size[0] or im.height > size[1]:
        im.thumbnail(size, Image.Resampling.LANCZOS)
    out = io.BytesIO()
    try:
        im.save(out, format='JPEG', quality=quality, optimize=True)
    except Exception as exc:
        raise ImageProcessingError(str(exc)) from exc
    out.seek(0)
    return ContentFile(out.read(), name=name)


def process_image(image_file, max_size=(1280, 1280), quality=85):
    """Resize and compress an image, returning a JPEG ContentFile.

    Raises ImageProcessingError if the upload isn't a decodable image.
    """
    img = _decode_upload(image_file)
    # Random filename so stored media URLs aren't guessable from the original
    # name (partial mitigation for I3 — full auth-gating is a separate
    # coordinated change). Applied on every path, so a file can never reach
    # disk under its uploaded name.
    return _encode_jpeg(img, max_size, quality, f'{uuid.uuid4().hex}.jpg')


def process_image_pair(image_file, main_size=(1280, 1280), thumb_size=(400, 400), main_quality=85, thumb_quality=70):
    """Decode an image once and return (main, thumbnail) ContentFiles.

    Avoids decoding the original a second time just to build the thumbnail (B31).
    Raises ImageProcessingError if the upload isn't a decodable image.
    """
    img = _decode_upload(image_file)
    base_name = uuid.uuid4().hex
    return (
        _encode_jpeg(img, main_size, main_quality, f'{base_name}.jpg'),
        _encode_jpeg(img, thumb_size, thumb_quality, f'{base_name}_thumb.jpg'),
    )


def randomise_upload_name(upload):
    """Give an upload stored as-is (a video) a random name, keeping only its
    already-validated extension. Photos get this from process_image; videos
    were written under whatever name the client sent, and /media/ is public,
    so ``incidents/VID_20261130_101500.mp4`` could be found by guessing."""
    if upload is not None and getattr(upload, 'name', None):
        ext = os.path.splitext(upload.name)[1].lower()
        upload.name = f'{uuid.uuid4().hex}{ext}'
    return upload


def prepare_media_fields(validated_data, instance=None):
    """Turn an uploaded ``file`` in ``validated_data`` into what is stored:
    a re-encoded photo with its thumbnail, or a randomly named video with a
    first-frame thumbnail. Shared by create and update, so a PATCH can't put
    a raw upload on disk under the client's filename."""
    upload = validated_data.get('file')
    if not upload:
        return
    media_type = validated_data.get('media_type', getattr(instance, 'media_type', None) or 'PHOTO')
    if media_type == 'VIDEO':
        thumb = generate_video_thumbnail(upload)
        if thumb:
            validated_data['thumbnail'] = thumb
        randomise_upload_name(upload)
    elif media_type == 'PHOTO':
        # Decode once, derive both the resized photo and its thumbnail (B31)
        validated_data['file'], validated_data['thumbnail'] = process_image_pair(upload)


def generate_video_thumbnail(file_obj):
    """Generate a thumbnail image from a video file.

    Extracts the first frame using FFmpeg, scales it to max 400px wide while
    keeping the original aspect ratio, and returns a ContentFile ready to be
    saved to an ImageField.  Returns None on any failure so uploads are never
    blocked by thumbnail issues.

    IMPORTANT: resets file_obj's read pointer to 0 before returning so that
    Django can still save the original video file afterwards.
    """
    try:
        if not file_obj:
            return None

        # Determine a proper temp-file suffix from the original filename
        original_name = getattr(file_obj, 'name', '') or ''
        ext = os.path.splitext(original_name)[1].lower() or '.mp4'

        # Write the uploaded video to a temp file so FFmpeg can read it
        if hasattr(file_obj, 'seek'):
            file_obj.seek(0)

        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp_video:
            if hasattr(file_obj, 'read'):
                # In 1 MB pieces: a video may be 200 MB, and read() with no
                # size put the whole of it in memory per upload.
                while True:
                    piece = file_obj.read(1024 * 1024)
                    if not piece:
                        break
                    tmp_video.write(piece)
            else:
                for chunk in file_obj.chunks():
                    tmp_video.write(chunk)
            tmp_video_path = tmp_video.name

        # Reset the file pointer so Django can save the video file later
        if hasattr(file_obj, 'seek'):
            file_obj.seek(0)

        thumb_path = tempfile.mktemp(suffix='.jpg')
        try:
            # Extract the very first frame (works for any video length)
            # and scale to max 400px wide, keeping aspect ratio.
            # -2 ensures the height is divisible by 2 (required by many codecs).
            result = subprocess.run([
                'ffmpeg',
                '-nostdin',
                # The upload is only *named* a video. Without this a playlist
                # or concat script inside it can make ffmpeg open other files
                # or URLs; with it, the one local file is all it may read.
                '-protocol_whitelist', 'file',
                '-i', tmp_video_path,
                '-vframes', '1',
                '-vf', 'scale=400:-2',
                '-y',
                thumb_path,
            ], capture_output=True, timeout=30, text=True)

            if os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 0:
                with open(thumb_path, 'rb') as f:
                    return ContentFile(f.read(), name='thumbnail.jpg')
            else:
                print(f"FFmpeg failed to generate thumbnail (rc={result.returncode})")
                if result.stderr:
                    print(f"FFmpeg stderr: {result.stderr[:500]}")
                return None
        finally:
            for p in (tmp_video_path, thumb_path):
                try:
                    if os.path.exists(p):
                        os.unlink(p)
                except OSError:
                    pass
    except FileNotFoundError:
        print("FFmpeg not found – install it to enable video thumbnails: sudo apt-get install ffmpeg")
        return None
    except Exception as e:
        print(f"Error generating video thumbnail: {e}")
        return None


class UserProfileViewSet(mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet):
    serializer_class = UserProfileSerializer
    permission_classes = [IsAuthenticated]

    def get_object(self):
        # Always return the profile of the current user
        return self.request.user.profile

    def list(self, request, *args, **kwargs):
        # Override list to return current user's profile (singleton pattern)
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    def create(self, request, *args, **kwargs):
        # Use create endpoint for PATCH/PUT since we're using list route
        return self.partial_update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        # Process profile photo upload if present
        if 'profile_photo' in serializer.validated_data:
            image_file = serializer.validated_data['profile_photo']
            if image_file:
                processed_image = process_image(image_file, max_size=(800, 800))
                serializer.validated_data['profile_photo'] = processed_image

        serializer.save()
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def get_owner(self, request):
        """Staff-only endpoint to get a specific owner's profile: GET /profile/get_owner/?user_id=<id>"""
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only staff can view owner profiles")

        user_id = request.query_params.get('user_id')
        if not user_id:
            return Response({'detail': 'user_id query parameter required'}, status=400)

        try:
            profile = UserProfile.objects.get(user_id=_parse_id(user_id, 'user_id'))
        except UserProfile.DoesNotExist:
            return Response({'detail': 'User profile not found'}, status=404)

        serializer = OwnerDetailSerializer(profile)
        return Response(serializer.data)

    @action(detail=False, methods=['post'])
    def update_owner(self, request):
        """Staff-only endpoint to update an owner's profile: POST /profile/update_owner/?user_id=<id>"""
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only staff can update owner profiles")

        user_id = request.query_params.get('user_id')
        if not user_id:
            return Response({'detail': 'user_id query parameter required'}, status=400)

        try:
            profile = UserProfile.objects.select_related('user').get(user_id=_parse_id(user_id, 'user_id'))
        except UserProfile.DoesNotExist:
            return Response({'detail': 'User profile not found'}, status=404)

        # This is the client-details editor. A colleague's phone and address
        # are HR data, which belongs to whoever manages staff.
        if profile.user.is_staff and profile.user_id != request.user.id:
            _require_staff_flag(
                request.user, 'can_manage_staff',
                "Only staff who manage staff can change another staff member's details.")

        client_fields = {'phone_number': 'Phone', 'address': 'Address'}
        before = snapshot_fields(profile, client_fields)
        # Names are read-only on OwnerDetailSerializer, so only these two
        # fields can differ.
        serializer = OwnerDetailSerializer(profile, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        profile.refresh_from_db()
        changes = diff_fields(before, snapshot_fields(profile, client_fields), client_fields)
        name = person(profile.user)
        if changes:
            log_activity(
                'CLIENTS', name, action='UPDATED', actor=request.user, changes=changes,
                summary=f"Updated {name}'s details: " + ', '.join(c['label'].lower() for c in changes),
            )
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def get_owners(self, request):
        """Staff-only endpoint to get list of all owners: GET /profile/get_owners/"""
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only staff can view owner list")

        # Name order, so the app's owner search reads naturally before anything
        # is typed; accounts with no name sort by their username (the email).
        profiles = UserProfile.objects.select_related('user').order_by(
            'user__first_name', 'user__last_name', 'user__username')
        from .serializers import UserSummarySerializer
        serializer = UserSummarySerializer(profiles, many=True, context={'request': request})
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def list_staff_permissions(self, request):
        """Superuser-only endpoint to list staff members and their permissions: GET /profile/list_staff_permissions/"""
        if not request.user.is_superuser:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only superusers can manage staff permissions")

        from .serializers import StaffPermissionsSerializer
        profiles = UserProfile.objects.filter(user__is_staff=True).select_related('user').order_by('user__first_name', 'user__username')
        serializer = StaffPermissionsSerializer(profiles, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['post'])
    def update_staff_permissions(self, request):
        """Superuser-only endpoint to update a staff member's permissions: POST /profile/update_staff_permissions/?user_id=<id>"""
        if not request.user.is_superuser:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only superusers can manage staff permissions")

        user_id = request.query_params.get('user_id')
        if not user_id:
            return Response({'detail': 'user_id query parameter required'}, status=400)

        try:
            profile = UserProfile.objects.select_related('user').get(user_id=_parse_id(user_id, 'user_id'))
        except UserProfile.DoesNotExist:
            return Response({'detail': 'User profile not found'}, status=404)

        if not profile.user.is_staff:
            return Response({'detail': 'Target user is not a staff member'}, status=400)

        from .serializers import StaffPermissionsSerializer
        flag_fields = {
            'can_assign_dogs': 'Assign dogs', 'can_add_feed_media': 'Post to feed',
            'can_manage_requests': 'Manage requests', 'can_reply_queries': 'Reply to queries',
            'can_manage_staff': 'Manage staff', 'can_view_inquiries': 'View enquiries',
            'can_manage_vehicles': 'Manage vehicles', 'can_manage_payments': 'Manage payments',
            'can_manage_boarding': 'Manage boarding', 'can_manage_compliance': 'Manage compliance',
            'receives_business_alerts': 'Business alerts',
        }
        before = snapshot_fields(profile, flag_fields)
        serializer = StaffPermissionsSerializer(profile, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        profile.refresh_from_db()
        changes = diff_fields(before, snapshot_fields(profile, flag_fields), flag_fields)
        if changes:
            name = person(profile.user)
            log_activity(
                'STAFF', name, action='UPDATED', actor=request.user, changes=changes,
                summary=f"Changed {name}'s permissions: " + ', '.join(c['label'].lower() for c in changes),
            )
        return Response(serializer.data)

class DogViewSet(viewsets.ModelViewSet):
    serializer_class = DogSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = OptInPagination

    def get_permissions(self):
        # Only staff can create or delete dogs
        if self.action in ('create', 'destroy'):
            return [IsAdminUser()]
        return super().get_permissions()

    def get_queryset(self):
        # Staff can see all dogs, Clients see dogs they own or co-own.
        # select_related/prefetch the owner profiles the serializer renders so a
        # kennel listing stays at a constant query count (B5).
        # Deterministic order (name, then id as a tie-breaker) so opt-in
        # pagination can't drop or duplicate rows across pages — Dog has no
        # Meta.ordering of its own (B6).
        base = dog_listing_queryset().order_by('name', 'id')
        if self.request.user.is_staff:
            return base.all()
        from django.db.models import Q
        return base.filter(
            Q(owner=self.request.user) | Q(additional_owners=self.request.user)
        ).distinct()

    @action(detail=False, methods=['get'])
    def calendar(self, request):
        """Owner self-serve calendar.

        GET /api/dogs/calendar/?start=YYYY-MM-DD&end=YYYY-MM-DD

        For each day in the range: which of the caller's dogs attend (daycare
        or boarding), closures, capacity/fullness, plus the caller's pending
        requests and waitlist entries. Range defaults to today -> today+60
        and is capped at 92 days.
        """
        from collections import defaultdict
        from datetime import date as date_cls, timedelta
        from django.db.models import Q
        from .models import WaitlistEntry
        from .scheduling import ScheduleIndex, daterange

        today = timezone.localdate()
        try:
            start = (
                date_cls.fromisoformat(request.query_params['start'])
                if 'start' in request.query_params else today
            )
            end = (
                date_cls.fromisoformat(request.query_params['end'])
                if 'end' in request.query_params else start + timedelta(days=60)
            )
        except ValueError:
            return Response({'detail': 'Invalid date format. Use YYYY-MM-DD.'}, status=400)
        if end < start:
            return Response({'detail': 'end must not be before start.'}, status=400)
        if (end - start).days > 92:
            return Response({'detail': 'Date range too large (max 92 days).'}, status=400)

        my_dog_rows = list(
            Dog.objects.filter(Q(owner=request.user) | Q(additional_owners=request.user))
            .distinct().values('id', 'name')
        )
        my_dogs = [{'id': d['id'], 'name': d['name']} for d in my_dog_rows]
        my_dog_ids = {d['id'] for d in my_dogs}
        name_by_id = {d['id']: d['name'] for d in my_dogs}
        index = ScheduleIndex(start, end)

        # The approved stay behind each boarding day, so the app can say
        # "1 night" rather than leave two coloured days to read as two nights.
        stay_by_dog_day = {}
        stay_rows = BoardingRequest.objects.filter(
            status='APPROVED', dogs__id__in=my_dog_ids,
            start_date__lte=end, end_date__gte=start,
        ).values_list('dogs__id', 'start_date', 'end_date')
        for dog_id, b_start, b_end in stay_rows:
            if dog_id not in my_dog_ids:
                continue
            stay = {
                'start': b_start.isoformat(),
                'end': b_end.isoformat(),
                'nights': (b_end - b_start).days,
            }
            for day in daterange(max(b_start, start), min(b_end, end)):
                stay_by_dog_day[(dog_id, day)] = stay

        pending_by_date = defaultdict(list)
        pending_rows = DateChangeRequest.objects.filter(
            dog_id__in=my_dog_ids, status='PENDING',
        ).filter(
            Q(original_date__range=(start, end)) | Q(new_date__range=(start, end))
        ).values('id', 'dog_id', 'request_type', 'original_date', 'new_date')
        for row in pending_rows:
            marker = {'id': row['id'], 'dog_id': row['dog_id'], 'request_type': row['request_type']}
            if row['original_date'] and start <= row['original_date'] <= end:
                pending_by_date[row['original_date']].append(marker)
            if row['new_date'] and start <= row['new_date'] <= end and row['new_date'] != row['original_date']:
                pending_by_date[row['new_date']].append(marker)

        waitlist_by_date = defaultdict(list)
        for entry in WaitlistEntry.objects.filter(dog_id__in=my_dog_ids, date__range=(start, end)):
            waitlist_by_date[entry.date].append(
                {'id': entry.id, 'dog_id': entry.dog_id, 'status': entry.status}
            )

        days = []
        for day in daterange(start, end):
            attending = index.attending_dog_ids(day)
            boarding = index.boarding_dog_ids(day)
            closure = index.closure(day)
            info = index.capacity_info(day)
            days.append({
                'date': day.isoformat(),
                'dogs': [
                    {
                        'id': dog_id,
                        'name': name_by_id[dog_id],
                        'boarding': dog_id in boarding,
                        # Booked on a weekday that isn't one of the dog's
                        # regular days — an extra day, drawn in its own colour.
                        'extra': (
                            dog_id not in boarding
                            and dog_id not in index.regular_dog_ids(day)
                        ),
                        'boarding_stay': (
                            stay_by_dog_day.get((dog_id, day)) if dog_id in boarding else None
                        ),
                    }
                    for dog_id in sorted(my_dog_ids & attending)
                ],
                'closure': (
                    {'closure_type': closure.closure_type, 'reason': closure.reason}
                    if closure else None
                ),
                'is_full': info['is_full'],
                'spots_left': info['spots_left'],
                'capacity': info['capacity'],
                'pending_requests': pending_by_date.get(day, []),
                'waitlist': waitlist_by_date.get(day, []),
            })

        return Response({
            'start': start.isoformat(),
            'end': end.isoformat(),
            'dogs': my_dogs,
            'days': days,
        })

    @action(detail=True, methods=['get'], url_path='past-attendance')
    def past_attendance(self, request, pk=None):
        """Dates the dog actually attended before today.

        GET /api/dogs/{id}/past-attendance/?from=YYYY-MM-DD

        Attendance is the roster history invoicing bills from: every
        DailyDogAssignment whose status is not REMOVED — a day a staff member
        was assigned the dog counts whether or not it was a regular day. The
        range defaults to the last 12 months, how far back the profile
        calendar scrolls. Staff see any dog; owners and co-owners their own
        (``get_object`` is scoped), the same days ``dogs/calendar/`` already
        shows them. ``removed`` lists the days staff took the dog off, which
        the calendar marks as cancelled alongside approved cancellations (those
        leave no row).
        """
        from datetime import date as date_cls, timedelta

        dog = self.get_object()
        today = timezone.localdate()
        since = today - timedelta(days=366)
        if 'from' in request.query_params:
            try:
                since = date_cls.fromisoformat(request.query_params['from'])
            except ValueError:
                return Response({'detail': 'Invalid date format. Use YYYY-MM-DD.'}, status=400)

        dates = (
            dog.daily_assignments
            .filter(date__gte=since, date__lt=today)
            .exclude(status='REMOVED')
            .order_by('date')
            .values_list('date', flat=True)
        )
        removed = (
            dog.daily_assignments
            .filter(date__gte=since, date__lt=today, status='REMOVED')
            .order_by('date')
            .values_list('date', flat=True)
        )
        return Response({
            'dates': [d.isoformat() for d in dates],
            'removed': [d.isoformat() for d in removed],
        })

    @action(detail=True, methods=['get'], url_path='invoice-coverage')
    def invoice_coverage(self, request, pk=None):
        """Payment managers only: which invoice charges each of the dog's days.

        GET /api/dogs/{id}/invoice-coverage/

        ``{"dates": {"YYYY-MM-DD": {invoice, period_label, xero_invoice_number,
        status, status_display, is_overdue}}}`` — one entry per date on any
        non-VOID invoice line for the dog, whichever invoice carries it (the
        dog's own or its owner's). The profile calendar marks those days and
        names the invoice on a long-press; a day on no invoice is absent.
        """
        if not _user_can_manage_payments(request.user):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Only staff who manage payments can see invoice coverage.')
        from .models import InvoiceLine

        dog = self.get_object()
        today = timezone.localdate()
        lines = (
            InvoiceLine.objects.filter(dog=dog, is_adjustment=False)
            .exclude(invoice__status='VOID')
            .select_related('invoice')
            .order_by('invoice_id', 'id')
        )
        dates = {}
        for line in lines:
            invoice = line.invoice
            info = {
                'invoice': invoice.id,
                'period_label': invoice.period_label,
                'xero_invoice_number': invoice.xero_invoice_number,
                'status': invoice.status,
                'status_display': invoice.get_status_display(),
                'is_overdue': bool(
                    invoice.status in ('SENT', 'PART_PAID')
                    and invoice.due_date is not None and invoice.due_date < today
                ),
            }
            for day in line.attendance_dates:
                dates[day] = info
        return Response({'dates': dates})

    @action(detail=False, methods=['post'])
    def bulk_import(self, request):
        """Staff-only endpoint to bulk import dog names.
        Accepts: {"names": ["Buddy", "Max", "Luna"], "owner": 1}
        Owner is optional."""
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only staff can bulk import dogs.")
        names = request.data.get('names', [])
        owner_id = request.data.get('owner')

        if not names:
            return Response({'detail': 'names list is required'}, status=400)
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            return Response({'detail': 'names must be a list of dog names'}, status=400)

        owner = None
        if owner_id:
            from django.contrib.auth.models import User
            try:
                owner = User.objects.get(id=_parse_id(owner_id, 'owner'))
            except User.DoesNotExist:
                return Response({'detail': 'Owner not found'}, status=404)

        created = []
        skipped = []
        for name in names:
            name = name.strip()
            if not name:
                continue
            existing = Dog.objects.filter(name=name)
            if owner:
                existing = existing.filter(owner=owner)
            else:
                existing = existing.filter(owner__isnull=True)
            if existing.exists():
                skipped.append(name)
                continue
            with acting_as(request.user):
                dog = Dog.objects.create(name=name, owner=owner)
            created.append({'id': dog.id, 'name': dog.name})

        return Response({
            'created': created,
            'skipped': skipped,
        }, status=201)

    def perform_create(self, serializer):
        # Only staff create dogs (get_permissions), and the owner is optional:
        # most of the client book isn't on the app, so a dog created without one
        # stays ownerless until Link My Dog or a staff edit gives it one. The
        # creator is never made the owner — that put staff accounts on dogs.
        self._handle_image_upload(serializer)
        if not _user_can_manage_payments(self.request.user):
            for field in ('daily_rate', 'boarding_rate'):
                serializer.validated_data.pop(field, None)
        # The change log credits the creation to whoever is signed in.
        with acting_as(self.request.user):
            dog = serializer.save()
        self._maybe_geocode(dog)

    def update(self, request, *args, **kwargs):
        """Override update to route non-staff edits through the approval workflow."""
        instance = self.get_object()

        if not request.user.is_staff:
            return self._create_change_request(request, instance)

        # Staff: apply changes directly via the normal DRF path
        return super().update(request, *args, **kwargs)

    def _create_change_request(self, request, dog):
        """Build a DogProfileChangeRequest from the incoming PATCH data."""
        # Fields an owner may propose to change (shared whitelist, also re-checked
        # at approval time).
        ALLOWED_FIELDS = OWNER_EDITABLE_DOG_FIELDS

        proposed_changes = {}
        for field in ALLOWED_FIELDS:
            if field in request.data:
                new_val = request.data[field]
                # Parse daycare_days from JSON string if needed
                if field == 'daycare_days' and isinstance(new_val, str):
                    import json as _json
                    try:
                        new_val = _json.loads(new_val)
                    except (ValueError, TypeError):
                        pass
                old_val = getattr(dog, field)
                # Normalize for comparison
                if field == 'consents':
                    from .consents import clean_consents
                    try:
                        new_val = clean_consents(new_val)
                    except ValueError:
                        pass  # left as sent; validation below refuses it
                    if new_val != (old_val or {}):
                        proposed_changes[field] = new_val
                elif field == 'daycare_days':
                    old_val = list(old_val or [])
                    if isinstance(new_val, list):
                        new_val_cmp = sorted(new_val)
                        old_val_cmp = sorted(old_val)
                    else:
                        new_val_cmp = new_val
                        old_val_cmp = old_val
                    if new_val_cmp != old_val_cmp:
                        proposed_changes[field] = new_val
                else:
                    # Treat empty string / None as equivalent
                    old_norm = (old_val or '').strip() if isinstance(old_val, str) else old_val
                    new_norm = (new_val or '').strip() if isinstance(new_val, str) else new_val
                    if old_norm != new_norm:
                        proposed_changes[field] = new_val

        # Handle image upload / deletion
        proposed_image = None
        delete_image = False
        if 'profile_image' in request.FILES:
            proposed_image = request.FILES['profile_image']
            # Process image the same way we do for direct updates
            proposed_image = process_image(proposed_image, max_size=(800, 800))
        elif 'profile_image' in request.data and request.data['profile_image'] == '':
            delete_image = True

        valid_dropoff = {''} | {key for key, _ in Dog.PREFERRED_DROPOFF_TIME_CHOICES}
        if proposed_changes.get('preferred_dropoff_time', '') not in valid_dropoff:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'preferred_dropoff_time': 'Not a valid choice.'})

        # Every proposed value is held to the rules a staff edit of the same
        # field is: what is stored here is written straight onto the dog when
        # staff approve, so a malformed daycare_days or date must be refused
        # now, while the owner can still correct it.
        proposed_changes, _validated = _validate_proposed_dog_changes(
            dog, proposed_changes, self.get_serializer_context())

        # A client may change a contact number but never clear one.
        missing = {
            field: 'This is required.'
            for field in CLIENT_REQUIRED_DOG_FIELDS
            if field in proposed_changes and not str(proposed_changes[field] or '').strip()
        }
        if missing:
            from rest_framework.exceptions import ValidationError
            raise ValidationError(missing)

        # Don't create a request if nothing actually changed
        if not proposed_changes and not proposed_image and not delete_image:
            # Return the current dog as-is (nothing to approve)
            serializer = self.get_serializer(dog)
            return Response(serializer.data, status=200)

        change_request = DogProfileChangeRequest.objects.create(
            dog=dog,
            requested_by=request.user,
            proposed_changes=proposed_changes,
            proposed_image=proposed_image,
            delete_image=delete_image,
        )

        # Notify staff about the pending change
        try:
            from .notifications import send_staff_notification
            owner_name = request.user.first_name or request.user.username
            title = "Dog Profile Change Request"
            body = f"{owner_name} wants to update {dog.name}'s profile."
            data = {
                'type': 'dog_profile_change',
                'id': str(change_request.id),
                'click_action': 'FLUTTER_NOTIFICATION_CLICK',
            }
            send_staff_notification(title, body, data, permission='can_manage_requests')
        except Exception as e:
            print(f"Failed to send push notification: {e}")

        from .serializers import DogProfileChangeRequestSerializer
        result = DogProfileChangeRequestSerializer(change_request, context={'request': request}).data
        return Response(
            {
                'detail': 'Your changes have been submitted for approval.',
                'change_request': result,
            },
            status=202,
        )

    def perform_update(self, serializer):
        self._handle_image_upload(serializer)

        # Transport default fields and is_spayed are staff-only; the per-dog
        # billing rates are for payment managers only. Strip what the caller
        # may not set from validated_data.
        if not self.request.user.is_staff:
            for field in ('owner_brings_default', 'owner_collects_default',
                          'owner_brings_default_time', 'owner_collects_default_time',
                          'is_spayed'):
                serializer.validated_data.pop(field, None)
        if not _user_can_manage_payments(self.request.user):
            for field in ('daily_rate', 'boarding_rate'):
                serializer.validated_data.pop(field, None)

        # Attach the requesting user so the care-instructions signal can
        # include who made the change in the staff notification.
        serializer.instance._changed_by = self.request.user

        # Capture prior values so we can clean up the persistent pickup roster
        # when the dog's schedule changes.
        dog = serializer.instance
        old_daycare_days = list(dog.daycare_days or [])
        old_schedule_type = dog.schedule_type
        old_fortnightly_start_date = dog.fortnightly_start_date

        serializer.save()

        dog.refresh_from_db()
        # Refresh cached pickup coordinates if the address changed.
        self._maybe_geocode(dog)
        _apply_schedule_change(
            dog, old_daycare_days, old_schedule_type,
            old_fortnightly_start_date, actor=self.request.user,
        )

    @staticmethod
    def _unspayed_males_queryset():
        """Male dogs over a year old not yet marked neutered. Dogs with no
        recorded date_of_birth are excluded because their age is unknown."""
        cutoff = timezone.localdate() - timezone.timedelta(days=365)
        return Dog.objects.filter(
            sex='M',
            is_spayed=False,
            date_of_birth__isnull=False,
            date_of_birth__lte=cutoff,
        ).order_by('name')

    @staticmethod
    def _vaccinations_overdue_queryset():
        """Dogs whose last vaccination date is more than a year ago. Dogs with
        no date at all are not flagged — unknown is not the same as overdue."""
        cutoff = timezone.localdate() - timezone.timedelta(days=Dog.VACCINATION_VALID_DAYS)
        return Dog.objects.filter(last_vaccination_date__lt=cutoff).order_by('name')

    @staticmethod
    def _certificates_missing():
        """``(dog, status, needed_since)`` for every dog without a certificate
        evidencing a vaccination in the last year. Decided in Python over the
        prefetched certificates — the client book is a few hundred rows."""
        today = timezone.localdate()
        rows = []
        for dog in Dog.objects.prefetch_related(
                'vaccination_certificates', 'additional_owners').order_by('name'):
            status, since = dog.certificate_state(today)
            if status != Dog.CERTIFICATE_OK:
                rows.append((dog, status, since))
        return rows

    @staticmethod
    def _details_missing():
        """``(dog, owed)`` for every dog still owing licence details
        (``Dog.licence_details_state``) — what the owner is being chased for."""
        rows = []
        for dog in Dog.objects.prefetch_related(
                'additional_owners', pending_profile_changes_prefetch()).order_by('name'):
            owed, _pending = dog.licence_details_state()
            if owed:
                rows.append((dog, owed))
        return rows

    @staticmethod
    def _dashboard_dog_summary(request, dog):
        return {
            'id': dog.id,
            'name': dog.name,
            'profile_image': (
                request.build_absolute_uri(dog.profile_image.url)
                if dog.profile_image else None
            ),
        }

    @action(detail=True, methods=['post'])
    def remind_certificate(self, request, pk=None):
        """Staff-only: push the dog's owners to add a vaccination certificate
        now, the same message the daily cadence sends. 400 when nobody on the
        app owns the dog (staff phone those). Logged on the dog's trail."""
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Staff only.')
        dog = self.get_object()
        status, _since = dog.certificate_state()
        if status == Dog.CERTIFICATE_OK:
            return Response({'detail': f'{dog.name} has a current certificate on file.'}, status=400)
        from .notifications import notify_certificate_needed
        sent = notify_certificate_needed(dog, status)
        if not sent:
            return Response(
                {'detail': f'Nobody on the app owns {dog.name} — give the owner a call instead.'},
                status=400)
        Dog.objects.filter(pk=dog.pk).update(certificate_reminder_last_sent=timezone.localdate())
        log_change(dog, action='VACCINATION', actor=request.user,
                   summary='Sent the owner a reminder to add a vaccination certificate')
        return Response({'sent': sent})

    @action(detail=True, methods=['post'])
    def remind_details(self, request, pk=None):
        """Staff-only: push the dog's owners to fill in the licence details
        they still owe, the same message the daily cadence sends. 400 when
        nothing is owed or nobody on the app owns the dog."""
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Staff only.')
        dog = self.get_object()
        owed, _pending = dog.licence_details_state()
        if not owed:
            return Response({'detail': f'Nothing is missing from {dog.name}\'s details.'}, status=400)
        from .notifications import notify_details_needed
        sent = notify_details_needed(dog, owed)
        if not sent:
            return Response(
                {'detail': f'Nobody on the app owns {dog.name} — give the owner a call instead.'},
                status=400)
        Dog.objects.filter(pk=dog.pk).update(details_reminder_last_sent=timezone.localdate())
        log_change(dog, action='MESSAGE', actor=request.user,
                   summary='Sent the owner a reminder to fill in the licence details')
        return Response({'sent': sent})

    @action(detail=False, methods=['get'])
    def unspayed_males(self, request):
        """Staff-only: list male dogs over 1 year old that are not yet spayed.

        Superseded by ``health_flags`` (which returns this list and more in one
        call) but kept for app versions that still ask for it.
        """
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Staff only.")

        qs = self._unspayed_males_queryset()
        return Response({
            'count': qs.count(),
            'dogs': [self._dashboard_dog_summary(request, d) for d in qs],
        })

    @action(detail=False, methods=['get'])
    def health_flags(self, request):
        """Staff-only: every dog whose health paperwork needs a word with the
        owner, for the dashboard's single "Dog health to confirm" row.

        Three lists — neutered status to confirm (the old unspayed_males),
        vaccinations more than a year old, and dogs with no current
        certificate on file (``certificates_missing``, each row saying
        MISSING or EXPIRED, since when, when the owner was last reminded and
        whether ``remind_certificate`` can reach anyone) — plus a grand
        total. Add a list here rather than a dashboard row when the next one
        comes along.
        """
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Staff only.")

        unspayed = [self._dashboard_dog_summary(request, d) for d in self._unspayed_males_queryset()]
        overdue = []
        for dog in self._vaccinations_overdue_queryset():
            summary = self._dashboard_dog_summary(request, dog)
            summary['last_vaccination_date'] = dog.last_vaccination_date.isoformat()
            overdue.append(summary)
        certificates = []
        for dog, status, since in self._certificates_missing():
            summary = self._dashboard_dog_summary(request, dog)
            summary['certificate_status'] = status
            summary['certificate_needed_since'] = since.isoformat()
            summary['certificate_reminder_last_sent'] = (
                dog.certificate_reminder_last_sent.isoformat()
                if dog.certificate_reminder_last_sent else None)
            summary['can_remind'] = bool(dog.owner_id) or bool(dog.additional_owners.all())
            certificates.append(summary)
        details = []
        for dog, owed in self._details_missing():
            summary = self._dashboard_dog_summary(request, dog)
            summary['missing_details'] = owed
            summary['details_reminder_last_sent'] = (
                dog.details_reminder_last_sent.isoformat()
                if dog.details_reminder_last_sent else None)
            summary['can_remind'] = bool(dog.owner_id) or bool(dog.additional_owners.all())
            details.append(summary)
        old_lists = len(unspayed) + len(overdue) + len(certificates)
        return Response({
            # ``count`` stays the total of the lists older app versions show;
            # ``total`` adds ``details_missing``, which only newer ones list.
            'count': old_lists,
            'total': old_lists + len(details),
            'unspayed_males': {'count': len(unspayed), 'dogs': unspayed},
            'vaccinations_overdue': {'count': len(overdue), 'dogs': overdue},
            'certificates_missing': {'count': len(certificates), 'dogs': certificates},
            'details_missing': {'count': len(details), 'dogs': details},
        })

    def destroy(self, request, *args, **kwargs):
        """Staff-only endpoint to delete a dog and clean up associated data."""
        dog = self.get_object()
        dog_name = dog.name
        dog_id = dog.id

        # Delete associated media files from storage
        if dog.profile_image:
            dog.profile_image.delete(save=False)
        for photo in dog.photos.all():
            if photo.file:
                photo.file.delete(save=False)
            if photo.thumbnail:
                photo.thumbnail.delete(save=False)
        # Certificates live under private-media/, which no orphan sweep ever
        # walks — if they don't go here, they stay forever.
        for certificate in dog.vaccination_certificates.all():
            if certificate.file:
                certificate.file.delete(save=False)

        dog._audit_actor = request.user  # names the deleter in the change log
        dog.delete()
        return Response({'detail': f'{dog_name} has been deleted.', 'id': dog_id}, status=200)

    @action(detail=True, methods=['post'])
    def assign(self, request, pk=None):
        """Staff-only endpoint to assign a dog to a user.
        Accepts: {"owner": <user_id>} and/or {"additional_owners": [<user_id>, ...]}
        Pass owner as null to remove the primary owner.
        Pass additional_owners to replace the full list of additional owners."""
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only staff can assign dogs to users.")

        dog = self.get_object()
        from django.contrib.auth.models import User

        if 'owner' in request.data:
            owner_id = request.data.get('owner')
            if owner_id is None:
                dog.owner = None
            else:
                try:
                    owner = User.objects.get(id=_parse_id(owner_id, 'owner'))
                except User.DoesNotExist:
                    return Response({'detail': 'Owner not found.'}, status=404)
                dog.owner = owner
            dog._audit_actor = request.user
            dog.save()

        if 'additional_owners' in request.data:
            if hasattr(request.data, 'getlist'):  # form-encoded: one value per id
                additional_owner_ids = request.data.getlist('additional_owners')
            else:
                additional_owner_ids = request.data.get('additional_owners') or []
            if not isinstance(additional_owner_ids, list):
                return Response({'detail': 'additional_owners must be a list of user ids.'}, status=400)
            additional_owner_ids = [_parse_id(i, 'additional_owners') for i in additional_owner_ids]
            additional_owners = User.objects.filter(id__in=additional_owner_ids)
            if len(additional_owners) != len(additional_owner_ids):
                return Response({'detail': 'One or more additional owners not found.'}, status=404)
            # M2M writes bypass the Dog save signals, so log this one by hand.
            from .serializers import owner_display_name
            before = sorted(owner_display_name(u) for u in dog.additional_owners.all())
            dog.additional_owners.set(additional_owners)
            after = sorted(owner_display_name(u) for u in dog.additional_owners.all())
            if before != after:
                log_change(
                    dog,
                    action='OWNER_CHANGED',
                    actor=request.user,
                    summary='Updated co-owners',
                    changes=[{
                        'field': 'additional_owners',
                        'label': 'Co-owners',
                        'old': ', '.join(before),
                        'new': ', '.join(after),
                    }],
                )

        serializer = self.get_serializer(dog)
        return Response(serializer.data)

    def _handle_image_upload(self, serializer):
        if 'profile_image' in serializer.validated_data:
            image_file = serializer.validated_data['profile_image']
            if image_file:
                # Resize profile images to max 800x800
                processed_image = process_image(image_file, max_size=(800, 800))
                serializer.validated_data['profile_image'] = processed_image

    def _maybe_geocode(self, dog):
        """Best-effort refresh of the dog's cached pickup coordinates after a
        save. Blocks only briefly — the postcode lookup is bounded by a short
        provider timeout — and failures are swallowed so a save is never lost.
        Cron (geocode_dogs) is the backstop for any address it couldn't reach (B32)."""
        try:
            from .geocoding import geocode_dog
            geocode_dog(dog)
        except Exception as e:
            print(f"Geocoding failed for dog {getattr(dog, 'id', '?')}: {e}")

class DogProfileChangeRequestViewSet(viewsets.ReadOnlyModelViewSet):
    """View and manage dog profile change requests.

    Owners see requests for their own dogs.  Staff see all requests and can
    approve or reject them via the ``/approve/`` and ``/reject/`` actions.
    """
    serializer_class = DogProfileChangeRequestSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = DogProfileChangeRequest.objects.select_related(
            'dog', 'requested_by', 'reviewed_by',
        )
        if self.request.user.is_staff:
            status = self.request.query_params.get('status')
            if status:
                qs = qs.filter(status=status.upper())
            return qs
        from django.db.models import Q
        return qs.filter(
            Q(dog__owner=self.request.user) | Q(dog__additional_owners=self.request.user)
        ).distinct()

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only staff can approve change requests.")
        # The app only offers this screen to staff who manage requests.
        _require_staff_flag(
            request.user, 'can_manage_requests',
            'You do not have permission to manage requests.')

        from django.db import transaction
        from rest_framework.exceptions import ValidationError
        from .serializers import owner_display_name

        change_request = self.get_object()
        replaced_image = None
        # One transaction, with the request row locked: the dog, the roster
        # release and the request's status land together or not at all, and a
        # second approver (two phones, a double tap) waits here and then finds
        # the request already decided instead of applying it twice.
        with transaction.atomic():
            change_request = (
                DogProfileChangeRequest.objects.select_for_update().get(pk=change_request.pk)
            )
            if change_request.status != 'PENDING':
                return Response(
                    {'detail': f'Request is already {change_request.get_status_display().lower()}.'},
                    status=400,
                )

            dog = change_request.dog
            # Captured before the proposed values land on the instance: the roster
            # release below compares old with new, and reading them afterwards
            # made a schedule change look like no change at all.
            old_daycare_days = list(dog.daycare_days or [])
            old_schedule_type = dog.schedule_type
            old_fortnightly_start_date = dog.fortnightly_start_date

            # Apply proposed text/JSON field changes. Re-enforce the whitelist here
            # so a malformed/stale proposed_changes can never write a field an owner
            # was never allowed to edit, e.g. owner (B19) — and re-validate the
            # values, so nothing reaches the dog that a staff edit would refuse.
            try:
                _stored, validated = _validate_proposed_dog_changes(
                    dog, change_request.proposed_changes or {}, self.get_serializer_context())
            except ValidationError as exc:
                problems = '; '.join(
                    f"{field}: {' '.join(str(m) for m in (msgs if isinstance(msgs, (list, tuple)) else [msgs]))}"
                    for field, msgs in exc.detail.items()
                ) if isinstance(exc.detail, dict) else str(exc.detail)
                return Response(
                    {'detail': f"This request can't be applied as it stands ({problems}). "
                               'Reject it and ask the owner to send it again.'},
                    status=400,
                )
            for field, value in validated.items():
                if hasattr(dog, field):
                    setattr(dog, field, value)

            # Apply image changes. The old file is removed once the change has
            # committed, so a rolled-back approval never leaves the dog pointing
            # at a deleted image.
            if change_request.delete_image or change_request.proposed_image:
                if dog.profile_image:
                    replaced_image = (dog.profile_image.storage, dog.profile_image.name)
                dog.profile_image = (
                    None if change_request.delete_image else change_request.proposed_image
                )

            # Attribute the change to the owner who requested it so the
            # care-instructions staff notification names them (not "A user").
            dog._changed_by = change_request.requested_by
            # ...while the change log credits the staff member who approved it,
            # and says whose request it was.
            dog._audit_actor = request.user
            dog._audit_source = 'OWNER_REQUEST'
            dog._audit_summary_prefix = (
                f"Approved {owner_display_name(change_request.requested_by)}'s request:"
            )
            dog.save()

            dog.refresh_from_db()
            _apply_schedule_change(
                dog, old_daycare_days, old_schedule_type,
                old_fortnightly_start_date, actor=request.user,
            )

            # Mark as approved
            change_request.status = 'APPROVED'
            change_request.reviewed_by = request.user
            change_request.reviewed_at = timezone.now()
            change_request.save()

        if replaced_image is not None:
            storage, name = replaced_image
            if name and name != (dog.profile_image.name if dog.profile_image else None):
                try:
                    storage.delete(name)
                except Exception as e:
                    print(f"Failed to delete replaced profile image: {e}")

        # Refresh cached pickup coordinates if an approved change altered the
        # address. Best-effort, bounded by the short provider timeout (B32) —
        # and outside the transaction, so a slow lookup never holds the lock.
        try:
            from .geocoding import geocode_dog
            geocode_dog(dog)
        except Exception as e:
            print(f"Geocoding failed for dog {getattr(dog, 'id', '?')}: {e}")

        # Notify the owner
        try:
            from .notifications import send_push_notification
            staff_name = request.user.first_name or request.user.username
            title = "Profile Update Approved"
            body = f"Your changes to {dog.name}'s profile have been approved by {staff_name}."
            data = {
                'type': 'dog_profile_change_approved',
                'id': str(change_request.id),
                'dog_id': str(dog.id),
                'click_action': 'FLUTTER_NOTIFICATION_CLICK',
            }
            send_push_notification(change_request.requested_by, title, body, data)
        except Exception as e:
            print(f"Failed to send push notification: {e}")

        serializer = self.get_serializer(change_request)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only staff can reject change requests.")
        _require_staff_flag(
            request.user, 'can_manage_requests',
            'You do not have permission to manage requests.')

        from django.db import transaction
        change_request = self.get_object()
        # Locked, like approve: a reject racing an approve must not both win.
        with transaction.atomic():
            change_request = (
                DogProfileChangeRequest.objects.select_for_update().get(pk=change_request.pk)
            )
            if change_request.status != 'PENDING':
                return Response(
                    {'detail': f'Request is already {change_request.get_status_display().lower()}.'},
                    status=400,
                )

            change_request.status = 'REJECTED'
            change_request.reviewed_by = request.user
            change_request.reviewed_at = timezone.now()
            change_request.save()
        log_change(
            change_request.dog, action='DENIED', actor=request.user, source='OWNER_REQUEST',
            summary=f"Rejected {person(change_request.requested_by)}'s profile change request",
        )

        # Clean up the proposed image file if any
        if change_request.proposed_image:
            change_request.proposed_image.delete(save=False)

        # Notify the owner
        try:
            from .notifications import send_push_notification
            staff_name = request.user.first_name or request.user.username
            title = "Profile Update Rejected"
            body = f"Your changes to {change_request.dog.name}'s profile were not approved."
            data = {
                'type': 'dog_profile_change_rejected',
                'id': str(change_request.id),
                'dog_id': str(change_request.dog.id),
                'click_action': 'FLUTTER_NOTIFICATION_CLICK',
            }
            send_push_notification(change_request.requested_by, title, body, data)
        except Exception as e:
            print(f"Failed to send push notification: {e}")

        serializer = self.get_serializer(change_request)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def pending_count(self, request):
        """Return the number of pending change requests (staff only)."""
        if not request.user.is_staff:
            return Response({'count': 0})
        count = DogProfileChangeRequest.objects.filter(status='PENDING').count()
        return Response({'count': count})


class PhotoViewSet(viewsets.ModelViewSet):
    serializer_class = PhotoSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        base = Photo.objects.select_related('dog').prefetch_related('comments__user')
        if self.request.user.is_staff:
            return base.all()
        from django.db.models import Q
        return base.filter(
            Q(dog__owner=self.request.user) | Q(dog__additional_owners=self.request.user)
        ).distinct()

    def perform_create(self, serializer):
        # Validate that user owns the dog or is staff
        _require_dog_access(
            self.request.user,
            serializer.validated_data['dog'],
            "You can only upload photos for your own dogs",
        )

        media_type = serializer.validated_data.get('media_type', 'PHOTO')
        prepare_media_fields(serializer.validated_data)

        instance = serializer.save()
        log_change(
            instance.dog,
            action='PHOTO',
            actor=self.request.user,
            summary=f"Added a {'video' if media_type == 'VIDEO' else 'photo'} to the gallery",
        )
        self._notify_owners_of_new_photo(instance)

    def perform_update(self, serializer):
        # get_queryset only decides which photos a caller may *fetch*. `dog` is
        # writable, so without this an owner could PATCH one of their own photos
        # onto someone else's dog: the image lands in a stranger's gallery and
        # leaves the uploader's queryset, so they can no longer see or delete it.
        _require_dog_access(
            self.request.user,
            serializer.validated_data.get('dog', serializer.instance.dog),
            "You can only move photos between your own dogs",
        )
        prepare_media_fields(serializer.validated_data, serializer.instance)
        serializer.save()

    def perform_destroy(self, instance):
        # Staff only. A dog's gallery is where staff photograph vaccination
        # cards and other medical paperwork, so a photo is a record the
        # business keeps — an owner deleting one destroys it for everybody.
        # Owners can still see their dog's gallery and add to it; taking one
        # back out is a staff decision. (Deleting the dog still clears them
        # all — see DogViewSet.destroy.)
        if not self.request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied(
                "Only staff can delete photos. Ask us to remove it for you.")

        # Remove the files too. DogViewSet.destroy already does this; deleting a
        # single photo did not, so its image and thumbnail stayed on disk
        # forever — and the prune_feed_media orphan sweep is a weekly backstop,
        # not a substitute.
        if instance.file:
            instance.file.delete(save=False)
        if instance.thumbnail:
            instance.thumbnail.delete(save=False)
        instance.delete()
        log_change(
            instance.dog,
            action='PHOTO',
            actor=self.request.user,
            summary=f"Removed a {'video' if instance.media_type == 'VIDEO' else 'photo'} from the gallery",
        )

    def _notify_owners_of_new_photo(self, instance):
        """Notify the dog's owner(s) when a new photo/video is added to their
        dog's gallery.

        The uploader is never notified about their own upload, and bulk uploads
        are de-duplicated: only the first item within a short window triggers a
        notification so owners are not spammed when staff add several photos at
        once (the gallery has no batch endpoint — each photo posts separately).
        """
        dog = instance.dog

        # Skip if another photo for this dog was added very recently — assume it
        # is part of the same batch and the owner has already been notified.
        recent_cutoff = timezone.now() - timezone.timedelta(minutes=30)
        if Photo.objects.filter(dog=dog, created_at__gte=recent_cutoff).exclude(id=instance.id).exists():
            return

        uploader_id = self.request.user.id
        recipients = []
        if dog.owner and dog.owner_id != uploader_id:
            recipients.append(dog.owner)
        for additional_owner in dog.additional_owners.all():
            if additional_owner.id != uploader_id:
                recipients.append(additional_owner)
        if not recipients:
            return

        word = 'video' if instance.media_type == 'VIDEO' else 'photo'
        title = f"New {word} of {dog.name}"
        body = f"A new {word} of {dog.name} has been added to their profile."
        data = {
            'type': 'dog_photo',
            'dog_id': str(dog.id),
            'photo_id': str(instance.id),
            'click_action': 'FLUTTER_NOTIFICATION_CLICK',
        }
        try:
            from .notifications import send_push_notification
            for recipient in recipients:
                send_push_notification(recipient, title, body, data, category='dog_updates')
        except Exception as e:
            print(f"Failed to send photo notification: {e}")

    @action(detail=True, methods=['post'])
    def comment(self, request, pk=None):
        photo = self.get_object()
        text = request.data.get('text')
        if not text:
            return Response({'detail': 'Text is required'}, status=400)
        
        Comment.objects.create(user=request.user, photo=photo, text=text)
        return Response(self.get_serializer(photo).data)

    @action(detail=False, methods=['get'])
    def by_dog(self, request):
        """Get all photos for a specific dog: /photos/by_dog/?dog_id=<id>"""
        dog_id = request.query_params.get('dog_id')
        if not dog_id:
            return Response({'detail': 'dog_id query parameter required'}, status=400)
        
        try:
            dog = Dog.objects.get(id=_parse_id(dog_id, 'dog_id'))
        except Dog.DoesNotExist:
            return Response({'detail': 'Dog not found'}, status=404)

        # Check permissions
        if dog.owner != request.user and not request.user.is_staff and not dog.additional_owners.filter(id=request.user.id).exists():
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("You can only view photos for your own dogs")
        
        photos = Photo.objects.filter(dog=dog).order_by('-created_at')
        serializer = self.get_serializer(photos, many=True)
        return Response(serializer.data)

class DateChangeRequestViewSet(viewsets.ModelViewSet):
    serializer_class = DateChangeRequestSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = OptInPagination

    def get_queryset(self):
        base = DateChangeRequest.objects.select_related('dog', 'dog__owner', 'approved_by')
        if self.request.user.is_staff:
            return self._filter_listing(base.all())
        from django.db.models import Q
        return self._filter_listing(base.filter(
            Q(dog__owner=self.request.user) | Q(dog__additional_owners=self.request.user)
        ).distinct())

    def _filter_listing(self, queryset):
        """Optional ``?status=`` and ``?dog=<id>`` on the list, so the staff
        badge needn't download every request ever made. Applied on top of the
        owner/staff scoping above — a filter can only narrow what the caller
        already sees — and to the list alone, so a detail route never 404s
        over a stray parameter. No parameter = the full list, as older app
        builds expect."""
        if self.action != 'list':
            return queryset
        status = self.request.query_params.get('status')
        if status:
            if status.upper() not in dict(DateChangeRequest.STATUS_CHOICES):
                raise _bad_request('status must be one of PENDING, APPROVED, DENIED.')
            queryset = queryset.filter(status=status.upper())
        dog = self.request.query_params.get('dog')
        if dog:
            queryset = queryset.filter(dog_id=_parse_id(dog, 'dog'))
        return queryset

    @action(detail=False, methods=['get'])
    def pending_count(self, request):
        """``{"count": n}`` — requests still waiting for a decision. Staff get
        the whole business's, an owner their own dogs'."""
        return Response({'count': self.get_queryset().filter(status='PENDING').count()})

    @staticmethod
    def _apply_approved_schedule_change(instance, past_added_by=None, may_free_past=True):
        """Apply the roster side-effects of approving a CANCEL/CHANGE request.

        Must run inside the approval transaction so the request can never end up
        APPROVED with a stale roster.

        * CANCEL/CHANGE free the original date: the assignment there is removed
          and the waitlist is processed.
        * ADD_DAY/CHANGE put the dog onto the new date. We deliberately do not
          assign a driver here — the dog shows up in the unassigned list for
          staff to pick a driver — but we must clear any stale REMOVED marker
          on the new date. Without that, the dog is treated as "already cancelled
          for this day" and would never surface anywhere (the approved addition
          would silently do nothing on the target day).

        Past dates get special handling (payment managers may correct billing
        history): freeing a past date never processes the waitlist (nobody can
        be offered a spot on a day that already happened), and adding a past
        day must create the attendance row directly — roster materialization
        deliberately never runs for past dates, so without the row the added
        day would be invisible to invoicing. ``past_added_by`` is the staff
        member recorded on such a row; when None (the change_status approval
        path, where a stale request may be approved after its date has passed)
        past additions are skipped rather than fabricating attendance.
        ``may_free_past`` is the mirror of that for the original date: False
        (an approver without ``can_manage_payments``) leaves a past day's
        attendance row alone, because the dog came in and the day is billed
        from that row — a cancellation nobody reviewed in time must not
        quietly take it off the invoice.
        """
        from datetime import date as date_cls
        from .scheduling import process_waitlist_for_date

        today = timezone.localdate()

        if instance.request_type in ('CANCEL', 'CHANGE') and instance.original_date:
            if instance.original_date >= today or may_free_past:
                DailyDogAssignment.objects.filter(
                    dog=instance.dog, date=instance.original_date,
                ).delete()
            if instance.original_date >= today:
                try:
                    process_waitlist_for_date(instance.original_date)
                except Exception as e:
                    print(f"Failed to process waitlist: {e}")

        if instance.request_type in ('ADD_DAY', 'CHANGE') and instance.new_date:
            # Clear a prior "removed from this day" marker so the addition takes
            # effect; the dog then surfaces in unassigned_dogs for the new date
            # (an approved ADD_DAY/CHANGE counts as an added day there). A dog
            # staff removed from a day can therefore be put back on it by
            # approving a new request for that same day.
            DailyDogAssignment.objects.filter(
                dog=instance.dog, date=instance.new_date, status='REMOVED',
            ).delete()
            # An approved request makes the day an extra day, even if the
            # board already had it as a regular one left over from a weekday
            # the dog has since dropped.
            DailyDogAssignment.objects.filter(
                dog=instance.dog, date=instance.new_date,
            ).update(booking=DailyDogAssignment.BOOKING_EXTRA)

        if (
            past_added_by is not None
            and instance.request_type in ('ADD_DAY', 'CHANGE')
            and instance.new_date and instance.new_date < today
        ):
            # UNASSIGNED = "attended, no staff member" — bills the day without
            # fabricating who drove the dog on a day that already happened.
            assignment, created = DailyDogAssignment.objects.get_or_create(
                dog=instance.dog, date=instance.new_date,
                defaults={'staff_member': past_added_by, 'status': 'UNASSIGNED',
                          'booking': DailyDogAssignment.BOOKING_EXTRA},
            )
            if not created and assignment.status == 'REMOVED':
                assignment.status = 'UNASSIGNED'
                assignment.staff_member = past_added_by
                assignment.save(update_fields=['status', 'staff_member', 'updated_at'])

    @staticmethod
    def _revert_approved_schedule_change(instance):
        """Undo what approving ``instance`` put on the board, when an approved
        request is set back to pending or denied.

        The request stops counting the moment it is no longer APPROVED
        (``scheduling.effective_change_actions`` reads approved rows only), so
        the day it cancelled is a booked day again by itself: the roster
        re-books a regular day the next time the date is looked at, and an
        earlier approved extra day resurfaces in ``unassigned_dogs``. What
        does not undo itself is the day it *added*: once staff have given the
        dog a driver there is a board row, and ``ScheduleIndex`` and invoicing
        count any row that isn't REMOVED. That row goes here — from today on
        only (a past day happened and is billing history), never a boarding
        row, and never one already in progress (collected / dropped off).
        A day that was booked only through Add Dog to Day, with no request
        behind it, and then cancelled by this request cannot be rebuilt — the
        row was deleted on approval and nothing else records it.
        """
        from .scheduling import process_waitlist_for_date

        today = timezone.localdate()
        if not (instance.request_type in ('ADD_DAY', 'CHANGE') and instance.new_date
                and instance.new_date >= today):
            return
        deleted, _ = DailyDogAssignment.objects.filter(
            dog=instance.dog, date=instance.new_date,
            booking=DailyDogAssignment.BOOKING_EXTRA, from_boarding=False,
            status__in=('ASSIGNED', 'UNASSIGNED'),
        ).delete()
        if deleted:
            try:
                process_waitlist_for_date(instance.new_date)
            except Exception as e:
                print(f"Failed to process waitlist: {e}")

    def _check_dog_and_dates(self, dog, original_date, new_date):
        """Ownership + past-date guards shared by create and update.

        These must run on *both* paths. `dog` is writable on the serializer and
        get_queryset only scopes reads, so without the update path an owner
        could PATCH their own pending request onto another customer's dog — and
        on approval `_apply_approved_schedule_change` would delete that
        customer's assignment — or move a date into the past to dodge the
        payments-manager gate.
        """
        _require_dog_access(
            self.request.user, dog, "You can only create requests for your own dogs")

        # Past dates are attendance history that feeds invoicing, so only staff
        # who can manage payments may touch them. Owners (and other staff) are
        # limited to today onwards.
        from django.utils import timezone
        today = timezone.localdate()
        if any(d and d < today for d in (original_date, new_date)):
            from rest_framework.exceptions import PermissionDenied
            if not self.request.user.is_staff:
                raise PermissionDenied("Dates in the past can't be changed. Contact the daycare if a past day looks wrong.")
            if not _user_can_manage_payments(self.request.user):
                raise PermissionDenied("Only staff who can manage payments can edit past dates.")

    def perform_update(self, serializer):
        instance = serializer.instance
        data = serializer.validated_data
        is_staff = self.request.user.is_staff
        what_changed = [
            field for field in ('dog', 'request_type', 'original_date', 'new_date')
            if field in data and data[field] != getattr(instance, field)
        ]
        # A decided request is a record of what was approved or denied, and an
        # APPROVED one is live: scheduling reads its dates straight off the row
        # (effective_change_actions). `status` is read-only here, so an owner
        # who moved the date of an approved request would have approved the
        # new day themselves — no staff decision, no capacity check.
        if instance.status != 'PENDING':
            from rest_framework.exceptions import PermissionDenied
            if not is_staff:
                raise PermissionDenied(
                    'This request has already been reviewed and can no longer be changed. '
                    'Send a new request instead.')
            if what_changed:
                raise PermissionDenied(
                    "A reviewed request's dog, type and dates can't be changed. "
                    'Set it back to pending first, or create a new request.')
        self._check_dog_and_dates(
            data.get('dog', instance.dog),
            data.get('original_date', instance.original_date),
            data.get('new_date', instance.new_date),
        )
        extra = {}
        if not is_staff and {'request_type', 'original_date'} & set(what_changed):
            # The late-change fee follows the date being given up, exactly as
            # on create — otherwise ask for a far-off day and move it closer.
            extra['is_charged'] = _compute_date_change_is_charged(
                data.get('request_type', instance.request_type),
                data.get('original_date', instance.original_date),
            )
        instance = serializer.save(**extra)
        log_change(instance.dog, category='BOOKINGS', action='UPDATED', actor=self.request.user,
                   summary=f'Updated {_date_request_desc(instance)}')

    def perform_destroy(self, instance):
        # Owners withdraw a request only while it is still waiting. Deleting
        # an approved cancellation would silently book the day again (and an
        # approved extra day would vanish from the record of what was agreed).
        if not self.request.user.is_staff and instance.status != 'PENDING':
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied(
                'This request has already been reviewed and can no longer be withdrawn. '
                'Contact the daycare if it needs changing.')
        verb = 'Deleted' if self.request.user.is_staff else 'Withdrew'
        log_change(instance.dog, category='BOOKINGS', action='DELETED', actor=self.request.user,
                   summary=f'{verb} {_date_request_desc(instance)}')
        instance.delete()

    def perform_create(self, serializer):
        dog = serializer.validated_data['dog']
        original_date = serializer.validated_data.get('original_date')
        new_date = serializer.validated_data.get('new_date')
        self._check_dog_and_dates(dog, original_date, new_date)

        from django.utils import timezone
        today = timezone.localdate()

        # Auto-approve any date change request created by staff — owner-created
        # requests stay PENDING and go through the normal approval workflow.
        if not self.request.user.is_staff:
            # Compute the late-change fee server-side; never trust the client (B2).
            instance = serializer.save(is_charged=_compute_date_change_is_charged(
                serializer.validated_data.get('request_type'),
                serializer.validated_data.get('original_date'),
            ))
            log_change(instance.dog, category='BOOKINGS', action='CREATED', actor=self.request.user,
                       summary=f'Requested {_date_request_desc(instance)}')
            return

        # Staff auto-approval puts the dog straight onto new_date. The capacity
        # check, approval, history row and original-date unassignment all run in
        # one transaction so a mid-way failure can't leave the request approved
        # without history or with a stale assignment (B11/B12). The transaction
        # is not a lock — see the note in change_status; capacity is a soft
        # limit and override_capacity is the supported way past it.
        request_type = serializer.validated_data.get('request_type')
        override = _truthy(self.request.data.get('override_capacity'))

        from django.db import transaction
        with transaction.atomic():
            # Past days already happened, so capacity is meaningless there —
            # only future additions compete for spots.
            if request_type in ('ADD_DAY', 'CHANGE') and new_date and new_date >= today:
                from .scheduling import capacity_check
                fits, info = capacity_check(new_date, dog_id=dog.id)
                if not fits and not override:
                    from rest_framework import serializers as drf_serializers
                    raise drf_serializers.ValidationError({
                        'detail': (
                            f"{new_date} is full ({info['booked']}/{info['capacity']} dogs). "
                            "Send override_capacity=true to add anyway."
                        ),
                        'code': 'capacity_full',
                    })

            instance = serializer.save(
                status='APPROVED',
                approved_by=self.request.user,
                approved_at=timezone.now(),
            )

            # Record history
            DateChangeRequestHistory.objects.create(
                request=instance,
                changed_by=self.request.user,
                from_status='PENDING',
                to_status='APPROVED',
            )

            # A CANCEL frees the original date; a CHANGE frees the original date
            # and moves the dog onto the new one (clearing any stale removal so
            # it lands in the unassigned list for the new date). Staff-created
            # additions of past days also materialize the attendance row here.
            self._apply_approved_schedule_change(instance, past_added_by=self.request.user)

        log_change(instance.dog, category='BOOKINGS', action='APPROVED', actor=self.request.user,
                   summary=f'Added {_date_request_desc(instance)}')
        _notify_late_change(instance.dog, _date_request_days(instance), self.request.user)

        # Notify dog owners (best-effort, after the transaction commits — a push
        # failure must never roll back the approval).
        try:
            from .notifications import send_push_notification
            if instance.request_type == 'ADD_DAY':
                title = "Additional Day Added"
                body = f"An additional day for {instance.dog.name} on {instance.new_date} has been added by staff."
            elif instance.request_type == 'CANCEL':
                title = "Day Cancelled"
                body = f"{instance.dog.name}'s day on {instance.original_date} has been cancelled by staff."
            else:  # CHANGE
                title = "Day Changed"
                body = (
                    f"{instance.dog.name}'s day has been changed from "
                    f"{instance.original_date} to {instance.new_date} by staff."
                )
            # 'date_change_request_update' is the type the app deep-links to
            # the requests screen; category 'bookings' honours the owner's
            # notification preferences.
            data = {
                'type': 'date_change_request_update',
                'id': str(instance.id),
                'click_action': 'FLUTTER_NOTIFICATION_CLICK',
            }
            if instance.dog.owner:
                send_push_notification(instance.dog.owner, title, body, data, category='bookings')
            for additional_owner in instance.dog.additional_owners.all():
                send_push_notification(additional_owner, title, body, data, category='bookings')
        except Exception as e:
            print(f"Failed to send push notification: {e}")

    @action(detail=True, methods=['post'])
    def change_status(self, request, pk=None):
        # Only staff may change status via this endpoint
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only staff can change request status")
        # The app shows Approve / Deny / Set Pending only to staff who manage
        # requests; the server holds the same line.
        _require_staff_flag(
            request.user, 'can_manage_requests',
            'You do not have permission to manage requests.')

        instance = self.get_object()
        new_status = request.data.get('status')
        if new_status not in dict(DateChangeRequest.STATUS_CHOICES).keys():
            return Response({'detail': 'Invalid status'}, status=400)

        if instance.status == new_status:
            return Response({'detail': 'Status unchanged'}, status=200)

        override = _truthy(request.data.get('override_capacity'))
        from django.db import transaction
        from django.utils import timezone
        from .models import DateChangeRequestHistory

        # Status change, original-date unassignment and the history row run in
        # one transaction, so a mid-way failure can't leave the request APPROVED
        # without history or with a stale assignment (B11/B12).
        #
        # NOTE: atomic() alone is NOT mutual exclusion. capacity_check is plain
        # SELECTs under READ COMMITTED and there is no constraint on
        # dogs-per-date, so two managers approving in the same second can both
        # read 19 < 20 and both pass. Capacity is a soft limit here by design
        # (override_capacity exists precisely to exceed it), so this is accepted
        # rather than fixed with an advisory lock — but do not read the
        # transaction as a guard against it.
        with transaction.atomic():
            # The row lock IS mutual exclusion for this one request: a second
            # manager pressing Approve at the same moment waits here, then
            # reads the status the first one wrote and stops, instead of
            # applying the roster change, the history row and the owner push
            # a second time.
            instance = DateChangeRequest.objects.select_for_update().get(pk=instance.pk)
            old_status = instance.status
            if old_status == new_status:
                return Response({'detail': 'Status unchanged'}, status=200)

            # No capacity check for dates that have already passed — approving a
            # stale request can't overbook a day that already happened.
            from datetime import date as date_cls
            if new_status == 'APPROVED' and instance.request_type in ('ADD_DAY', 'CHANGE') and instance.new_date and instance.new_date >= timezone.localdate():
                from .scheduling import capacity_check
                fits, info = capacity_check(instance.new_date, dog_id=instance.dog_id)
                if not fits and not override:
                    return Response({
                        'detail': (
                            f"{instance.new_date} is full ({info['booked']}/{info['capacity']} dogs). "
                            "Send override_capacity=true to approve anyway."
                        ),
                        'code': 'capacity_full',
                    }, status=400)

            if new_status == 'APPROVED':
                instance.approved_by = request.user
                instance.approved_at = timezone.now()
            instance.status = new_status
            # This endpoint sends its own, more detailed owner push below —
            # stop the status-change signal from sending a second one.
            instance._owner_push_handled = True
            instance.save()

            # Approving a CANCEL frees the original date; approving a CHANGE frees
            # the original date and moves the dog onto the new one (clearing any
            # stale removal so it lands in the unassigned list for the new date).
            # A past original date is attendance that happened and is billed:
            # only a payments manager's approval takes it off the board (the
            # same rule create and update apply to past dates).
            if new_status == 'APPROVED':
                self._apply_approved_schedule_change(
                    instance, may_free_past=_user_can_manage_payments(request.user))
            elif old_status == 'APPROVED':
                # Set Pending / Deny on an approved request takes the day it
                # added back off the board.
                self._revert_approved_schedule_change(instance)

            # History is recorded in the same transaction so an approval always
            # has its audit row (previously it could be skipped if notification
            # setup raised) (B12).
            DateChangeRequestHistory.objects.create(
                request=instance,
                changed_by=request.user,
                from_status=old_status,
                to_status=new_status,
            )

        log_change(
            instance.dog, category='BOOKINGS', actor=request.user,
            action={'APPROVED': 'APPROVED', 'DENIED': 'DENIED'}.get(new_status, 'STATUS'),
            summary=f'{new_status.title()} {_date_request_desc(instance)}',
        )
        # Approving changes the day; so does taking an approval back.
        if 'APPROVED' in (old_status, new_status):
            _notify_late_change(instance.dog, _date_request_days(instance), request.user)

        # Send push notification to all owners — after commit, best-effort.
        try:
            from .notifications import send_push_notification
            title = f"Request {new_status.title()}"
            if instance.request_type == 'ADD_DAY':
                body = f"Your additional day request for {instance.dog.name} on {instance.new_date} has been {new_status.lower()}."
            else:
                body = f"Your {instance.request_type.lower()} request for {instance.dog.name} on {instance.original_date} has been {new_status.lower()}."
            data = {
                'type': 'date_change_request_update',
                'id': str(instance.id),
                'click_action': 'FLUTTER_NOTIFICATION_CLICK',
            }
            if instance.dog.owner:
                send_push_notification(instance.dog.owner, title, body, data, category='bookings')
            for additional_owner in instance.dog.additional_owners.all():
                send_push_notification(additional_owner, title, body, data, category='bookings')
        except Exception as e:
            print(f"Failed to send push notification: {e}")

        serializer = self.get_serializer(instance)
        return Response(serializer.data)

class GroupMediaViewSet(viewsets.ModelViewSet):
    serializer_class = GroupMediaSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = FeedPagination

    def _feed_queryset(self):
        # Prefetch every relation the serializer touches so rendering a page of
        # feed items stays at a small, constant number of queries instead of
        # N+1 (uploader profile, comments + their authors, reactions, tags).
        # The current user's own reactions are prefetched into a separate
        # attribute so get_user_reaction() needs no extra per-item query.
        # No request-param filtering here, so it is safe to re-fetch a single
        # already-permitted item after a write (B26).
        user_reactions = Prefetch(
            'reactions',
            queryset=MediaReaction.objects.filter(user=self.request.user),
            to_attr='my_reactions',
        )
        return (
            GroupMedia.objects
            .select_related('uploaded_by', 'uploaded_by__profile')
            .prefetch_related('tagged_dogs', 'comments__user', 'reactions', user_reactions)
            # Deterministic tie-breaker so paging can't drop or duplicate rows
            # when several items share a created_at second (B30).
            .order_by('-created_at', '-id')
        )

    def get_queryset(self):
        qs = self._feed_queryset()
        # The feed is shared by every client, but sign-up is self-service, so
        # without this anyone who downloads the app can browse every dog's
        # photos before the business has ever heard of them. An account sees
        # the feed once it owns (or co-owns) a dog — i.e. once staff have
        # approved its booking form. Empty rather than 403 so the app's normal
        # "No posts yet" state covers it; get_object() inherits the gate, so
        # detail, react, comment and reaction_details close with it.
        if not self.request.user.is_staff and not Dog.objects.filter(
            Q(owner=self.request.user) | Q(additional_owners=self.request.user)
        ).exists():
            return qs.none()
        dog_id = self.request.query_params.get('dog_id')
        if dog_id:
            qs = qs.filter(tagged_dogs__id=_parse_id(dog_id, 'dog_id')).distinct()
        return qs

    def get_permissions(self):
        # Only staff can create, update, or delete; today_stats feeds the
        # staff dashboard and has no owner-facing use.
        if self.action in ['create', 'update', 'partial_update', 'destroy', 'today_stats']:
            return [IsAdminUser()]
        return [IsAuthenticated()]

    def perform_create(self, serializer):
        # Posting is for staff with can_add_feed_media — the app shows the
        # upload button to nobody else. Editing and deleting a post stay open
        # to every staff member, as the app offers them.
        _require_staff_flag(
            self.request.user, 'can_add_feed_media',
            'You do not have permission to post to the feed.')
        try:
            print(f"Creating GroupMedia for user: {self.request.user}")
            prepare_media_fields(serializer.validated_data)

            instance = serializer.save(uploaded_by=self.request.user)

        except Exception as e:
            import traceback
            traceback.print_exc()
            raise e

        try:
            from .notifications import notify_feed_post_tags
            notify_feed_post_tags(instance)
        except Exception as e:
            print(f"Failed to send feed post notification: {e}")

    def perform_update(self, serializer):
        prepare_media_fields(serializer.validated_data, serializer.instance)
        serializer.save()

    @action(detail=True, methods=['get'])
    def reaction_details(self, request, pk=None):
        media = self.get_object()
        reactions = MediaReaction.objects.filter(media=media).select_related('user')
        
        data = []
        for reaction in reactions:
            from .notifications import public_display_name
            user_name = public_display_name(reaction.user)
            data.append({
                'user_id': reaction.user.id,
                'user_name': user_name,
                'emoji': reaction.emoji
            })
            
        return Response(data)

    @action(detail=True, methods=['post'])
    def react(self, request, pk=None):
        media = self.get_object()
        emoji = request.data.get('emoji')
        
        if not emoji:
            return Response({'detail': 'Emoji is required'}, status=400)
        
        # Check if this exact reaction already exists for this user
        existing_reaction = MediaReaction.objects.filter(media=media, user=request.user, emoji=emoji).first()
        
        if existing_reaction:
            # If it exists, remove it (toggle off)
            existing_reaction.delete()
        else:
            # If user has any other reaction on this media, remove it (only one reaction per user/post)
            MediaReaction.objects.filter(media=media, user=request.user).delete()
            # Add the new reaction
            MediaReaction.objects.create(media=media, user=request.user, emoji=emoji)

        # Re-fetch so the response reflects the toggle instead of the stale
        # prefetched reactions on the original instance.
        media = self._feed_queryset().get(pk=media.pk)
        return Response(self.get_serializer(media).data)

    @action(detail=True, methods=['post'])
    def comment(self, request, pk=None):
        media = self.get_object()
        text = request.data.get('text')
        if not text:
            return Response({'detail': 'Text is required'}, status=400)

        comment = Comment.objects.create(user=request.user, group_media=media, text=text)

        # Notify post owner and previous commenters
        try:
            from .notifications import notify_post_comment
            notify_post_comment(comment, media)
        except Exception as e:
            print(f"Failed to send comment notification: {e}")

        # Re-fetch so the response includes the new comment instead of the
        # stale prefetched comments on the original instance.
        media = self._feed_queryset().get(pk=media.pk)
        return Response(self.get_serializer(media).data)

    @action(detail=False, methods=['get'])
    def today_stats(self, request):
        from django.utils import timezone
        today = timezone.localdate()
        qs = GroupMedia.objects.filter(created_at__date=today)
        return Response({
            'photos': qs.filter(media_type='PHOTO').count(),
            'videos': qs.filter(media_type='VIDEO').count(),
        })

class CommentViewSet(viewsets.GenericViewSet, mixins.DestroyModelMixin):
    queryset = Comment.objects.all()
    serializer_class = CommentSerializer
    permission_classes = [IsAuthenticated]

    def perform_destroy(self, instance):
        # Only allow deleting own comments or staff
        if instance.user == self.request.user or self.request.user.is_staff:
            instance.delete()
        else:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("You can only delete your own comments.")

def _user_can_manage_boarding(user):
    if user.is_superuser:
        return True
    return user.is_staff and getattr(getattr(user, 'profile', None), 'can_manage_boarding', False)


class BoardingRequestViewSet(viewsets.ModelViewSet):
    serializer_class = BoardingRequestSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = OptInPagination

    def get_queryset(self):
        # All staff keep read access — the day board and Boarding Tonight rely
        # on this data for care logistics. Managing requests (approve/deny/
        # edit/delete) additionally requires profile.can_manage_boarding.
        base = BoardingRequest.objects.select_related('owner', 'approved_by', 'change_requested_by').prefetch_related(
            'dogs', 'history__changed_by'
        )
        if self.request.user.is_staff:
            return self._filter_listing(base.all())
        # Co-owners see (and can amend) bookings for the dogs they co-own, not
        # only ones they personally created — otherwise a partner gets a 404 on
        # a booking for their own dog.
        from django.db.models import Q
        return self._filter_listing(base.filter(
            Q(owner=self.request.user) | Q(dogs__additional_owners=self.request.user)
        ).distinct())

    #: What every staff badge counts as pending: a request nobody has decided,
    #: or an approved stay whose owner is waiting on a date change
    #: (``BoardingRequest.has_pending_change``, as a query).
    _AWAITING_DECISION = Q(status='PENDING') | Q(
        status='APPROVED', requested_start_date__isnull=False, requested_end_date__isnull=False)

    def _filter_listing(self, queryset):
        """Optional ``?status=`` on the list, inside the scoping above and on
        the list only. ``PENDING`` means "awaiting a decision" (see above), so
        the list matches the badge; any other status is the plain column. No
        parameter = the full list, as older app builds expect."""
        if self.action != 'list':
            return queryset
        status = self.request.query_params.get('status')
        if not status:
            return queryset
        status = status.upper()
        if status not in dict(BoardingRequest.STATUS_CHOICES):
            raise _bad_request(
                'status must be one of ' + ', '.join(dict(BoardingRequest.STATUS_CHOICES)) + '.')
        if status == 'PENDING':
            return queryset.filter(self._AWAITING_DECISION)
        return queryset.filter(status=status)

    @action(detail=False, methods=['get'])
    def pending_count(self, request):
        """``{"count": n}`` — bookings awaiting a decision, by the same
        definition as ``?status=PENDING``. Staff get the whole business's,
        an owner their own."""
        return Response({'count': self.get_queryset().filter(self._AWAITING_DECISION).count()})

    def perform_destroy(self, instance):
        # Boarding managers can delete any booking (e.g. removing duplicates);
        # owners can only withdraw their own requests while they're still
        # PENDING — an approved booking must be denied/changed by a manager,
        # not silently deleted by the owner.
        if self.request.user.is_staff:
            if not _user_can_manage_boarding(self.request.user):
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied('You do not have permission to manage boarding requests.')
        elif instance.status != 'PENDING':
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Only staff can delete a booking that has been approved or denied.')
        # Release the daycare attendance this stay booked before the stay (and
        # its dog list) is gone — afterwards there is nothing left to derive it
        # from, and the rows would sit on the roster forever.
        was_booked = instance.status == 'APPROVED'
        span = (instance.start_date, instance.end_date)
        dog_ids = set(instance.dogs.values_list('id', flat=True))
        if was_booked:
            from .scheduling import clear_boarding_daycare_assignments
            try:
                clear_boarding_daycare_assignments(instance)
            except Exception as e:
                print(f"Failed to release boarding daycare attendance: {e}")
        verb = 'Deleted' if self.request.user.is_staff else 'Withdrew'
        _log_boarding(instance, self.request.user, 'DELETED', f'{verb} {_boarding_desc(instance)}')
        instance.delete()
        if was_booked:
            _notify_boarding_late_change(span, dog_ids, None, set(), self.request.user)

    def perform_update(self, serializer):
        # Owners can amend their own request only while it's still PENDING —
        # once a booking is approved/denied, changes go through a boarding
        # manager (who can edit any booking, e.g. to shift the dates of an
        # approved stay). Other staff are view-only.
        if self.request.user.is_staff:
            if not _user_can_manage_boarding(self.request.user):
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied('You do not have permission to manage boarding requests.')
        elif serializer.instance.status != 'PENDING':
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Only staff can edit a booking that has been approved or denied.')

        old_start = serializer.instance.start_date
        old_end = serializer.instance.end_date
        old_dog_ids = set(serializer.instance.dogs.values_list('id', flat=True))
        boarding_fields = {'start_date': 'Start', 'end_date': 'End', 'dogs': 'Dogs', 'special_instructions': 'Instructions', 'assigned_staff': 'Carer'}
        before = snapshot_fields(serializer.instance, boarding_fields)
        instance = serializer.save()
        changes = diff_fields(before, snapshot_fields(instance, boarding_fields), boarding_fields)
        if changes:
            _log_boarding(instance, self.request.user, 'UPDATED',
                          f'Updated {_boarding_desc(instance)}: ' + ', '.join(c['label'].lower() for c in changes),
                          changes=changes)

        # A manager editing the stay onto the dates the owner asked for has
        # answered that request; any other edit leaves it for review.
        if (
            instance.has_pending_change
            and instance.requested_start_date == instance.start_date
            and instance.requested_end_date == instance.end_date
        ):
            instance.clear_change_request()
            instance.save()

        self._move_boarding_attendance(instance, old_start, old_end, old_dog_ids)
        if instance.status == 'APPROVED':
            _notify_boarding_late_change(
                (old_start, old_end), old_dog_ids,
                (instance.start_date, instance.end_date), set(instance.dogs.values_list('id', flat=True)),
                self.request.user,
            )

        # Let the owner know when staff move the dates of their booking.
        if (
            self.request.user.is_staff
            and self.request.user != instance.owner
            and (instance.start_date != old_start or instance.end_date != old_end)
        ):
            self._notify_owner_dates_moved(instance)

    def _move_boarding_attendance(self, instance, old_start, old_end, old_dog_ids):
        """Moving the dates (or the dogs) of an approved stay moves its daycare
        attendance with it: days the stay no longer covers are released, days
        it still covers keep whatever progress they already have."""
        if not (
            instance.status == 'APPROVED'
            and (instance.start_date != old_start or instance.end_date != old_end
                 or set(instance.dogs.values_list('id', flat=True)) != old_dog_ids)
        ):
            return
        from .scheduling import (
            boarding_daycare_dates, clear_boarding_daycare_assignments,
            sync_boarding_daycare_assignments,
        )
        try:
            dropped = (
                set(boarding_daycare_dates(old_start, old_end))
                - set(boarding_daycare_dates(instance.start_date, instance.end_date))
            )
            # Dogs taken off the booking are cleared over the whole old
            # range; the remaining dogs only lose the days that went away.
            # (A dog dropped from one stay but still covered by another is
            # re-booked by materialize_boarding_for_date on the next load.)
            removed_dogs = old_dog_ids - set(instance.dogs.values_list('id', flat=True))
            if removed_dogs:
                from .models import DailyDogAssignment
                DailyDogAssignment.objects.filter(
                    dog_id__in=removed_dogs,
                    date__in=boarding_daycare_dates(old_start, old_end),
                    from_boarding=True,
                ).delete()
            if dropped:
                clear_boarding_daycare_assignments(instance, dates=sorted(dropped))
            sync_boarding_daycare_assignments(instance)
        except Exception as e:
            print(f"Failed to move boarding daycare attendance: {e}")

    def _notify_owner_dates_moved(self, instance):
        try:
            from .notifications import send_push_notification
            dogs = ', '.join(d.name for d in instance.dogs.all())
            body = (
                f"The dates for {dogs}'s boarding have been updated to "
                f"{instance.start_date.strftime('%d/%m/%Y')} - {instance.end_date.strftime('%d/%m/%Y')}."
            )
            send_push_notification(
                instance.owner,
                'Boarding Booking Updated',
                body,
                {
                    'type': 'boarding_request_update',
                    'id': str(instance.id),
                    'click_action': 'FLUTTER_NOTIFICATION_CLICK',
                },
                category='bookings',
            )
        except Exception as e:
            print(f"Failed to send push notification: {e}")

    def _resolve_assigned_staff(self, staff_id):
        """Resolve a staff user id to a User, or None. Ignores non-staff ids."""
        if staff_id in (None, ''):
            return None
        from django.contrib.auth.models import User
        try:
            return User.objects.get(pk=staff_id, is_staff=True)
        except (User.DoesNotExist, ValueError, TypeError):
            return None

    def _notify_owner_boarding_status(self, instance, new_status):
        # The single owner-facing status notification (the old model signal
        # duplicated this). Type 'boarding_request_update' is what the app
        # deep-links to the boarding requests screen; category 'bookings'
        # honours the owner's notification preferences.
        try:
            from .notifications import send_push_notification
            title = f"Boarding Request {new_status.title()}"
            body = f"Your boarding request for {', '.join([d.name for d in instance.dogs.all()])} has been {new_status.lower()}."
            data = {
                'type': 'boarding_request_update',
                'id': str(instance.id),
                'click_action': 'FLUTTER_NOTIFICATION_CLICK',
            }
            send_push_notification(instance.owner, title, body, data, category='bookings')
        except Exception as e:
            print(f"Failed to send push notification: {e}")

    def perform_create(self, serializer):
        # Ensure owner is set to current user (unless staff specifying owner)
        if self.request.user.is_staff and 'owner' in self.request.data:
            owner_id = self.request.data['owner']
            from django.contrib.auth.models import User
            owner = User.objects.filter(pk=_parse_id(owner_id, 'owner')).first()
            if owner is None:
                raise _bad_request('Owner not found.')
        else:
            owner = self.request.user

        # Auto-approve boarding requests created by boarding managers —
        # owner-created requests (and those from staff without the manage
        # flag, e.g. submitting on an owner's behalf) stay PENDING and go
        # through the normal approval workflow.
        if not _user_can_manage_boarding(self.request.user):
            instance = serializer.save(owner=owner)
            on_behalf = f' for {person(owner)}' if owner != self.request.user else ''
            _log_boarding(instance, self.request.user, 'CREATED', f'Requested {_boarding_desc(instance)}{on_behalf}')
            return

        from django.utils import timezone
        instance = serializer.save(
            owner=owner,
            status='APPROVED',
            approved_by=self.request.user,
            approved_at=timezone.now(),
            assigned_staff=self._resolve_assigned_staff(self.request.data.get('assigned_staff_id')),
        )
        BoardingRequestHistory.objects.create(
            request=instance,
            changed_by=self.request.user,
            from_status='PENDING',
            to_status='APPROVED',
        )
        self._sync_boarding_attendance(instance)
        _notify_boarding_late_change(
            None, set(), (instance.start_date, instance.end_date),
            set(instance.dogs.values_list('id', flat=True)), self.request.user,
        )
        self._notify_owner_boarding_status(instance, 'APPROVED')
        _log_boarding(instance, self.request.user, 'APPROVED', f'Booked {_boarding_desc(instance)} for {person(owner)}')

    def _sync_boarding_attendance(self, instance):
        """Book (or un-book) the stay's dogs into daycare for its weekdays.

        Best-effort: attendance is a convenience on top of the booking, so a
        failure here must never fail the approval the user actually asked for.
        """
        from .scheduling import clear_boarding_daycare_assignments, sync_boarding_daycare_assignments

        try:
            if instance.status == 'APPROVED':
                sync_boarding_daycare_assignments(instance)
            else:
                clear_boarding_daycare_assignments(instance)
        except Exception as e:
            print(f"Failed to sync boarding daycare attendance: {e}")

    @action(detail=True, methods=['post'])
    def change_status(self, request, pk=None):
        new_status = request.data.get('status')
        if new_status not in dict(BoardingRequest.STATUS_CHOICES).keys():
            return Response({'detail': 'Invalid status'}, status=400)

        # Cancelling a booked stay (the owner rang up, the dog isn't coming)
        # is routine front-desk work any staff member handles from the dog's
        # profile. Every other transition — approve/deny/reopen — stays with
        # boarding managers because it drives billing.
        if new_status == 'CANCELLED':
            if not request.user.is_staff:
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied('Only staff can cancel a boarding booking.')
        elif not _user_can_manage_boarding(request.user):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('You do not have permission to manage boarding requests.')

        instance = self.get_object()

        if instance.status == new_status:
             return Response({'detail': 'Status unchanged'}, status=200)

        from django.db import transaction
        from django.utils import timezone
        # The decision is taken under a lock on the booking and on its dogs:
        # two managers deciding the same request can't both apply it, and two
        # overlapping pending stays for one dog can't both pass the overlap
        # check below in the same second. Attendance, pushes and the log
        # follow once it has committed — they are best-effort and must not
        # hold the lock (or poison the transaction if one of them fails).
        with transaction.atomic():
            instance = BoardingRequest.objects.select_for_update().get(pk=instance.pk)
            old_status = instance.status
            if old_status == new_status:
                return Response({'detail': 'Status unchanged'}, status=200)
            dogs = list(
                Dog.objects.select_for_update()
                .filter(boarding_requests=instance).order_by('id')
            )

            if new_status == 'APPROVED':
                # Flag double bookings at approval time too: two separate pending
                # requests for the same dog can both pass creation validation, so
                # block approving one when it overlaps an already-approved booking.
                conflicts = []
                for dog in dogs:
                    clash = dog.boarding_requests.filter(
                        status='APPROVED',
                        start_date__lte=instance.end_date,
                        end_date__gte=instance.start_date,
                    ).exclude(pk=instance.pk).first()
                    if clash:
                        conflicts.append(
                            f"{dog.name} already has an approved boarding "
                            f"{clash.start_date.strftime('%d/%m/%Y')} to {clash.end_date.strftime('%d/%m/%Y')}"
                        )
                if conflicts:
                    return Response(
                        {'detail': '; '.join(conflicts) + ". Deny or amend the existing booking first."},
                        status=400,
                    )
                instance.approved_by = request.user
                instance.approved_at = timezone.now()
                # Optionally record who the dog boards with, supplied at approval time.
                assigned_staff = self._resolve_assigned_staff(request.data.get('assigned_staff_id'))
                if assigned_staff is not None:
                    instance.assigned_staff = assigned_staff
            instance.status = new_status
            # A date change only means something on an approved stay; once it is
            # denied, cancelled or reopened the owner's request is moot.
            if new_status != 'APPROVED' and instance.has_pending_change:
                instance.clear_change_request()
            instance.save()

            # Record history
            BoardingRequestHistory.objects.create(
                request=instance,
                changed_by=request.user,
                from_status=old_status,
                to_status=new_status,
            )

        # Approving books the stay into daycare; anything else (denied,
        # cancelled, re-opened to pending) takes those bookings back out.
        self._sync_boarding_attendance(instance)
        if 'APPROVED' in (old_status, new_status):
            span = (instance.start_date, instance.end_date)
            dog_ids = set(instance.dogs.values_list('id', flat=True))
            _notify_boarding_late_change(
                span if old_status == 'APPROVED' else None, dog_ids,
                span if new_status == 'APPROVED' else None, dog_ids,
                request.user,
            )

        self._notify_owner_boarding_status(instance, new_status)

        verb = {'APPROVED': 'Approved', 'DENIED': 'Denied', 'CANCELLED': 'Cancelled', 'PENDING': 'Reopened'}.get(new_status, new_status.title())
        _log_boarding(instance, request.user,
                      {'APPROVED': 'APPROVED', 'DENIED': 'DENIED'}.get(new_status, 'STATUS'),
                      f'{verb} {_boarding_desc(instance)} ({person(instance.owner)})')

        return Response(self.get_serializer(instance).data)

    @action(detail=True, methods=['post'])
    def assign_staff(self, request, pk=None):
        """Set or change which staff member a boarding dog stays with.

        Used from the dashboard's Boarding Tonight section to (re)assign the
        carer without touching the request's approval status. Pass
        ``assigned_staff_id`` (or null/empty to clear).
        """
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only staff can assign boarding staff")

        instance = self.get_object()
        staff_id = request.data.get('assigned_staff_id')
        if staff_id in (None, ''):
            instance.assigned_staff = None
        else:
            staff = self._resolve_assigned_staff(staff_id)
            if staff is None:
                return Response({'detail': 'Invalid staff member'}, status=400)
            instance.assigned_staff = staff
        instance.save(update_fields=['assigned_staff', 'updated_at'])
        carer = person(instance.assigned_staff) if instance.assigned_staff else None
        _log_boarding(instance, request.user, 'ASSIGNED',
                      f'{_boarding_desc(instance).capitalize()} now with {carer}' if carer
                      else f'Cleared the carer for {_boarding_desc(instance)}')
        return Response(self.get_serializer(instance).data)


    # --- Owner date-change requests on an approved stay ----------------------
    #
    # Owners amend a PENDING request directly (perform_update). Once a stay is
    # approved it drives daycare attendance and billing, so an owner who wants
    # to add or drop days asks instead: request_change records the proposed
    # dates on the booking, a boarding manager approves or denies them with
    # review_change, and nothing moves until they do. Only days after today
    # can change — a stay that has started keeps its arrival date.

    @staticmethod
    def _owner_change_error(instance, new_start, new_end, today):
        if instance.end_date < today:
            return 'This stay has already finished.'
        if new_start > new_end:
            return "The departure date can't be before the arrival date."
        if new_start == instance.start_date and new_end == instance.end_date:
            return 'Those are the dates already booked.'
        if new_start != instance.start_date:
            if instance.start_date <= today:
                return "The stay has already started, so the arrival date can't change."
            if new_start <= today:
                return 'The new arrival date must be after today.'
        if new_end != instance.end_date and new_end <= today:
            return 'The new departure date must be after today.'
        return None

    def _notify_boarding_managers(self, instance, title, body):
        try:
            from django.contrib.auth.models import User
            from .notifications import send_push_notification
            data = {
                'type': 'boarding_request',
                'id': str(instance.id),
                'click_action': 'FLUTTER_NOTIFICATION_CLICK',
            }
            # Uncategorised, like a new boarding request: a request waiting
            # on a manager is work, not something a manager can mute.
            managers = User.objects.filter(
                Q(is_superuser=True) | Q(is_staff=True, profile__can_manage_boarding=True)
            ).distinct()
            for user in managers:
                send_push_notification(user, title, body, data)
        except Exception as e:
            print(f"Failed to send push notification: {e}")

    @action(detail=True, methods=['post'])
    def request_change(self, request, pk=None):
        """Owner asks to move an approved stay's dates (``start_date``,
        ``end_date``, optional ``note``). Replaces any earlier pending ask."""
        if request.user.is_staff:
            return Response(
                {'detail': 'Staff edit the booking directly instead of requesting a change.'},
                status=400,
            )
        instance = self.get_object()
        if instance.status != 'APPROVED':
            return Response(
                {'detail': 'Only an approved booking can have a change requested — edit a pending request directly.'},
                status=400,
            )
        serializer = self.get_serializer(
            instance,
            data={'start_date': request.data.get('start_date'), 'end_date': request.data.get('end_date')},
            partial=True,
        )
        # Field parsing plus the overlap check against the dogs' other stays.
        serializer.is_valid(raise_exception=True)
        new_start = serializer.validated_data.get('start_date')
        new_end = serializer.validated_data.get('end_date')
        if new_start is None or new_end is None:
            return Response({'detail': 'Both start_date and end_date are required.'}, status=400)

        from django.utils import timezone
        from .serializers import owner_display_name
        error = self._owner_change_error(instance, new_start, new_end, timezone.localdate())
        if error:
            return Response({'detail': error}, status=400)

        instance.requested_start_date = new_start
        instance.requested_end_date = new_end
        instance.change_note = (request.data.get('note') or '').strip()
        instance.change_requested_by = request.user
        instance.change_requested_at = timezone.now()
        instance.save()

        _log_boarding(instance, request.user, 'UPDATED',
                      f'Asked to move {_boarding_desc(instance)} to {_uk(new_start)}–{_uk(new_end)}')
        self._notify_boarding_managers(
            instance,
            'Boarding Change Requested',
            f"{owner_display_name(request.user)} asked to change "
            f"{', '.join(d.name for d in instance.dogs.all())}'s boarding to "
            f"{new_start.strftime('%d/%m/%Y')} - {new_end.strftime('%d/%m/%Y')}.",
        )
        return Response(self.get_serializer(instance).data)

    @action(detail=True, methods=['post'])
    def withdraw_change(self, request, pk=None):
        """Owner takes back their pending date-change request."""
        if request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Staff review a change with review_change.')
        instance = self.get_object()
        if not instance.has_pending_change:
            return Response({'detail': 'There is no change request to withdraw.'}, status=400)
        instance.clear_change_request()
        instance.save()
        _log_boarding(instance, request.user, 'UPDATED',
                      f'Withdrew the change request for {_boarding_desc(instance)}')
        return Response(self.get_serializer(instance).data)

    @action(detail=True, methods=['post'])
    def review_change(self, request, pk=None):
        """Boarding manager approves (``decision=APPROVE``) or denies
        (``decision=DENY``, optional ``reason``) the owner's requested dates.
        Approving moves the stay exactly as an edit would — attendance follows."""
        if not _user_can_manage_boarding(request.user):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('You do not have permission to manage boarding requests.')
        instance = self.get_object()
        if not instance.has_pending_change:
            return Response({'detail': 'There is no change request to review.'}, status=400)
        decision = (request.data.get('decision') or '').upper()
        if decision not in ('APPROVE', 'DENY'):
            return Response({'detail': 'decision must be APPROVE or DENY.'}, status=400)

        from .notifications import send_push_notification
        dogs = ', '.join(d.name for d in instance.dogs.all())
        push_data = {
            'type': 'boarding_request_update',
            'id': str(instance.id),
            'click_action': 'FLUTTER_NOTIFICATION_CLICK',
        }
        asked = f'{_uk(instance.requested_start_date)}–{_uk(instance.requested_end_date)}'

        if decision == 'DENY':
            reason = (request.data.get('reason') or '').strip()
            instance.clear_change_request()
            instance.save()
            _log_boarding(instance, request.user, 'DENIED',
                          f'Declined the change to {asked} for {_boarding_desc(instance)} ({person(instance.owner)})'
                          + (f': {reason}' if reason else ''))
            try:
                body = f"Your requested change to {dogs}'s boarding wasn't approved — the booking stays {instance.start_date.strftime('%d/%m/%Y')} - {instance.end_date.strftime('%d/%m/%Y')}."
                if reason:
                    body += f' {reason}'
                send_push_notification(instance.owner, 'Boarding Change Declined', body, push_data, category='bookings')
            except Exception as e:
                print(f"Failed to send push notification: {e}")
            return Response(self.get_serializer(instance).data)

        # The ask may have gone stale while it waited (the asked-for arrival
        # is now in the past, or the stay has started) — apply the same rule
        # the owner was held to when asking.
        from django.utils import timezone
        stale = self._owner_change_error(
            instance, instance.requested_start_date, instance.requested_end_date, timezone.localdate(),
        )
        if stale:
            return Response(
                {'detail': f'{stale} Decline the request, or edit the booking directly.'},
                status=400,
            )

        # Validate the dates as an edit by this manager would be validated —
        # another stay may have been booked over them since the owner asked.
        old_start, old_end = instance.start_date, instance.end_date
        old_dog_ids = set(instance.dogs.values_list('id', flat=True))
        date_fields = {'start_date': 'Start', 'end_date': 'End'}
        before = snapshot_fields(instance, date_fields)
        serializer = self.get_serializer(
            instance,
            data={'start_date': instance.requested_start_date, 'end_date': instance.requested_end_date},
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()
        instance.clear_change_request()
        instance.save()
        self._move_boarding_attendance(instance, old_start, old_end, old_dog_ids)
        _notify_boarding_late_change(
            (old_start, old_end), old_dog_ids, (instance.start_date, instance.end_date), old_dog_ids, request.user,
        )
        _log_boarding(instance, request.user, 'APPROVED',
                      f'Approved the owner\'s change: {dogs} now boarding {_uk(instance.start_date)}–{_uk(instance.end_date)} '
                      f'(was {_uk(old_start)}–{_uk(old_end)}, {person(instance.owner)})',
                      changes=diff_fields(before, snapshot_fields(instance, date_fields), date_fields))
        try:
            send_push_notification(
                instance.owner, 'Boarding Change Approved',
                f"{dogs}'s boarding is now {instance.start_date.strftime('%d/%m/%Y')} - {instance.end_date.strftime('%d/%m/%Y')}.",
                push_data, category='bookings',
            )
        except Exception as e:
            print(f"Failed to send push notification: {e}")
        return Response(self.get_serializer(instance).data)

def _is_birthday(born, day):
    """Whether ``day`` is the birthday of a dog born on ``born``. A dog is
    not having a birthday on the day it is born, and 29 February is kept on
    the 28th in a year that has no 29th."""
    if born is None or day.year <= born.year:
        return False
    if (born.month, born.day) == (day.month, day.day):
        return True
    return (
        (born.month, born.day) == (2, 29)
        and (day.month, day.day) == (2, 28)
        and not calendar.isleap(day.year)
    )


class DailyDogAssignmentViewSet(viewsets.ModelViewSet):
    serializer_class = DailyDogAssignmentSerializer
    permission_classes = [IsAdminUser]

    def get_queryset(self):
        queryset = DailyDogAssignment.objects.select_related(
            'dog', 'dog__owner', 'dog__owner__profile', 'staff_member',
            'pickup_address', 'dropoff_address',
        ).prefetch_related(
            'dog__additional_owners', 'dog__additional_owners__profile',
            'dog__alternative_addresses',
        )
        date = self.request.query_params.get('date')
        if date:
            queryset = queryset.filter(date=_parse_iso_date(date))
        staff_id = self.request.query_params.get('staff_member')
        if staff_id:
            queryset = queryset.filter(staff_member_id=_parse_id(staff_id, 'staff_member'))
        return queryset

    # The plain create / PATCH / DELETE routes reach the same rows as the
    # assign, reassign, unassign and mark_removed actions, so they are held to
    # the same permission. The app only ever uses the actions.
    _GENERIC_WRITE_DENIED = 'You do not have permission to assign dogs.'

    def perform_update(self, serializer):
        _require_staff_flag(self.request.user, 'can_assign_dogs', self._GENERIC_WRITE_DENIED)
        # update_status, mark_removed and unassign all gate past-day billing
        # edits on can_manage_payments. The generic PATCH route reaches the same
        # rows, so it has to enforce the same rule — otherwise any staff member
        # could quietly un-bill a past day with
        # `PATCH /daily-assignments/<id>/ {"status": "REMOVED"}`.
        instance = serializer.instance
        data = serializer.validated_data
        # A row is one dog's attendance on one day, and that pair is what is
        # billed. Moving it — PATCH a past row onto a future date — would take
        # the past day off the invoice without ever touching `status`, so the
        # pair is fixed once the row exists: remove this day, add the other.
        for field, label in (('dog', 'dog'), ('date', 'date')):
            if field in data and data[field] != getattr(instance, field):
                raise _bad_request(
                    f"An assignment's {label} can't be changed. Remove this day and add the other instead.")
        new_status = data.get('status', instance.status)
        self._require_payments_permission_for_past_billing_change(
            instance.date, instance.status, new_status)
        old_status = instance.status
        instance = serializer.save()
        self._log_removed_or_restored(instance, old_status)
        if instance.status == 'REMOVED' and old_status != 'REMOVED':
            self._offer_freed_spot(instance.date)

    def perform_destroy(self, instance):
        _require_staff_flag(self.request.user, 'can_assign_dogs', self._GENERIC_WRITE_DENIED)
        # Deleting a past row removes the day from the invoice just as surely as
        # marking it REMOVED does, so it needs the same permission.
        self._require_payments_permission_for_past_billing_change(
            instance.date, instance.status, 'REMOVED')
        _log_assignment(instance, self.request.user,
                        f"Deleted {instance.dog.name}'s attendance for {_uk(instance.date)}", action='DELETED')
        instance.delete()

    def _log_removed_or_restored(self, assignment, old_status):
        """Pickup/drop-off progress is not logged (it happens every day for
        every dog); whether the dog is on the day at all is."""
        if old_status == assignment.status or 'REMOVED' not in (old_status, assignment.status):
            return
        if assignment.status == 'REMOVED':
            summary = f'Removed {assignment.dog.name} from {_uk(assignment.date)}'
        else:
            summary = f'Put {assignment.dog.name} back on {_uk(assignment.date)}'
        _log_assignment(assignment, self.request.user, summary, action='STATUS')
        _notify_late_change(assignment.dog, [assignment.date], self.request.user)

    @staticmethod
    def _offer_freed_spot(target_date):
        """A dog came off ``target_date``: let the waitlist know. Never for a
        past day — nobody can be offered a spot on a day that has happened."""
        if target_date < timezone.localdate():
            return
        try:
            from .scheduling import process_waitlist_for_date
            process_waitlist_for_date(target_date)
        except Exception as e:
            print(f"Failed to process waitlist: {e}")

    def _require_payments_permission_for_past_billing_change(self, when, old_status, new_status):
        from django.utils import timezone
        if when >= timezone.localdate():
            return
        if 'REMOVED' not in (old_status, new_status) or old_status == new_status:
            return
        if _user_can_manage_payments(self.request.user):
            return
        from rest_framework.exceptions import PermissionDenied
        raise PermissionDenied(
            'Only staff who can manage payments can change whether a past day is billed.')

    def _boarding_context(self, target_date):
        # Compute the sets of dogs boarding on target_date and its neighbours
        # once, so the serializer answers is_boarding / boarding_first_day /
        # boarding_last_day (and the needs_pickup / needs_dropoff legs derived
        # from them) with set lookups instead of queries per row (B7).
        from datetime import timedelta

        def boarding_ids(d):
            return set(
                BoardingRequest.objects.filter(
                    status='APPROVED',
                    start_date__lte=d,
                    end_date__gte=d,
                ).values_list('dogs__id', flat=True)
            )

        ctx = self.get_serializer_context()
        ctx['boarding_dog_ids'] = boarding_ids(target_date)
        # Nights, not neighbouring days: "prev" is the dogs that slept at the
        # carer's last night, "next" the ones sleeping there tonight. A stay
        # that ended yesterday, or one starting tomorrow, is a different stay
        # with a night at home in between.
        from .scheduling import overnight_boarding_dog_ids
        ctx['boarding_prev_dog_ids'] = overnight_boarding_dog_ids(target_date - timedelta(days=1))
        ctx['boarding_next_dog_ids'] = overnight_boarding_dog_ids(target_date)
        return ctx

    def _roster_context(self, target_date):
        """The boarding sets plus each dog's ``scheduling.day_changes`` kinds,
        so every roster row can carry its EXTRA DAY / transport badge."""
        from .scheduling import day_changes
        ctx = self._boarding_context(target_date)
        kinds = {}
        for change in day_changes(target_date):
            kinds.setdefault(change['dog_id'], []).append(change['kind'])
        ctx['day_change_kinds'] = kinds
        return ctx

    def perform_create(self, serializer):
        _require_staff_flag(self.request.user, 'can_assign_dogs', self._GENERIC_WRITE_DENIED)
        # A new row on a past day is attendance invoicing will charge (or,
        # created REMOVED, a day it will not): billing history, which is the
        # payment managers' — the rule assign_dogs and mark_removed apply.
        when = serializer.validated_data['date']
        if when < timezone.localdate() and not _user_can_manage_payments(self.request.user):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied(
                'Only staff who can manage payments can add attendance to a past day.')
        instance = serializer.save()
        who = person(instance.staff_member) if instance.staff_member else 'nobody'
        _log_assignment(instance, self.request.user,
                        f'Assigned {instance.dog.name} to {who} for {_uk(instance.date)}')

    def _parse_date(self, request):
        """Parse a date from query params, defaulting to today.

        The daycare calendar can be viewed/edited arbitrarily far into the
        future, so no upper bound is enforced on the requested date.
        """
        from datetime import date
        date_str = request.query_params.get('date')
        if date_str:
            try:
                target = date.fromisoformat(date_str)
            except ValueError:
                return None, Response({'detail': 'Invalid date format. Use YYYY-MM-DD.'}, status=400)
            return target, None
        return timezone.localdate(), None

    @staticmethod
    def _cancelled_dog_ids_for_date(target_date, dog_ids=None):
        """Dog ids that should be REMOVED from the roster for ``target_date``.

        A dog is cancelled for a date if its most recently approved request
        for that date is a CANCEL whose original_date matches, or a CHANGE
        moving *away* from that date — a CHANGE is a cancel of the old date
        plus an add of the new date. A later approved ADD_DAY/CHANGE-to for
        the same date supersedes the cancellation (the dog was added back).
        """
        from .scheduling import effective_change_actions
        _, cancels_by_date = effective_change_actions(
            target_date, target_date, dog_ids=dog_ids,
        )
        return cancels_by_date.get(target_date, set())

    @staticmethod
    def _added_dogs_for_date(target_date):
        """Dogs that should be ADDED to the roster for ``target_date``.

        Covers APPROVED ADD_DAY requests (new_date matches) and APPROVED
        CHANGE requests moving *to* that date — unless a later approved
        CANCEL/CHANGE-away for the same date supersedes the addition.
        """
        from .scheduling import effective_change_actions
        adds_by_date, _ = effective_change_actions(target_date, target_date)
        return Dog.objects.filter(id__in=adds_by_date.get(target_date, set()))

    def _materialize_roster_for_date(self, target_date):
        """Create any missing DailyDogAssignment rows for ``target_date`` from
        the persistent DogWeekdayPickup roster, plus any dog boarding that day.

        Returns the number of newly created rows. Skips:
          * CLOSED closure days
          * ad-hoc dogs (defensive — they should never have roster entries)
          * dogs whose weekly or fortnightly schedule excludes this date
          * dogs with an APPROVED CANCEL DateChangeRequest for this date
          * dogs that already have a DailyDogAssignment for this date

        Dogs whose owner handles BOTH legs of transport (owner_brings_default
        AND owner_collects_default) need no driver, so they are booked to the
        ``P4TD`` house account like a boarding dog — with or without a roster
        entry. Dogs the owner only brings OR only collects go to their roster
        driver, who runs the other leg.
        """
        from .models import ClosureDay
        from datetime import date as date_cls

        # Never fabricate roster history for past dates. Staff can now scroll
        # back on the dashboard to review earlier days, and those should show
        # the assignments that actually existed — not new ones materialized
        # retroactively from the current weekday roster.
        if target_date < timezone.localdate():
            return 0

        if ClosureDay.objects.filter(date=target_date, closure_type='CLOSED').exists():
            return 0

        # Dogs boarding today are in daycare today, booked under the house
        # "P4TD" account (see api.scheduling). Done here as well as at approval
        # time so stays approved before this existed — and dogs added to a stay
        # afterwards — still turn up on the day's roster.
        from .scheduling import house_staff_account, materialize_boarding_for_date
        boarding_created = materialize_boarding_for_date(target_date)

        weekday = target_date.isoweekday()
        from .scheduling import (
            ScheduleIndex, is_regular_day, release_unscheduled_regular_assignments,
        )
        regular_ids = ScheduleIndex(target_date, target_date).regular_dog_ids(target_date)

        # Clear rows created under the former fortnightly=weekly behavior as
        # soon as staff open that future date. Schedule changes also purge
        # stale rows immediately; this handles pre-existing records lazily.
        if target_date > timezone.localdate():
            stale_dogs = {
                row.dog_id: row.dog
                for row in DailyDogAssignment.objects.filter(
                    date=target_date,
                    booking=DailyDogAssignment.BOOKING_REGULAR,
                    from_boarding=False,
                    status__in=('ASSIGNED', 'UNASSIGNED'),
                ).select_related('dog')
                if not is_regular_day(row.dog, target_date)
            }
            for dog in stale_dogs.values():
                release_unscheduled_regular_assignments(dog)

        roster_entries = list(
            DogWeekdayPickup.objects
            .filter(weekday=weekday, dog_id__in=regular_ids)
            .select_related('dog', 'staff_member')
        )
        # (dog, roster entry or None) per dog id. Dogs the owner drives both
        # ways attend without a driver, so a missing roster entry must not
        # keep them off the day — unassigned_dogs deliberately hides them
        # too, so nothing else would ever book them in. Filtered in Python:
        # the set is tiny and JSONField ``contains`` is not portable.
        candidates = {entry.dog_id: (entry.dog, entry) for entry in roster_entries}
        owner_driven = (
            Dog.objects
            .filter(owner_brings_default=True, owner_collects_default=True)
            .filter(id__in=regular_ids)
        )
        for dog in owner_driven:
            candidates.setdefault(dog.id, (dog, None))
        if not candidates:
            return boarding_created

        existing_dog_ids = set(
            DailyDogAssignment.objects
            .filter(date=target_date, dog_id__in=list(candidates))
            .values_list('dog_id', flat=True)
        )
        cancelled_dog_ids = set(
            self._cancelled_dog_ids_for_date(target_date, dog_ids=list(candidates))
        )

        house = house_staff_account()
        from .scheduling import effective_change_actions
        adds_by_date, _ = effective_change_actions(target_date, target_date, dog_ids=list(candidates))
        added_ids = adds_by_date.get(target_date, set())
        to_create = []
        for dog, entry in candidates.values():
            if dog.id not in regular_ids:
                continue
            if dog.id in existing_dog_ids or dog.id in cancelled_dog_ids:
                continue
            if dog.owner_brings_default and dog.owner_collects_default:
                # No staff route touches this dog, but it still *attends*, and
                # attendance is what billing reads (billing.attendance_for_month
                # counts DailyDogAssignment rows). Book it to the P4TD house
                # account, as a boarding dog is: it shows on the day's board
                # under P4TD — which is what staff were doing by hand every
                # week, because an UNASSIGNED row is hidden from `today` and
                # the dog is hidden from unassigned_dogs, so the day looked as
                # if it had never been booked — and stays off every driver's
                # list. With no house account fall back to UNASSIGNED, which
                # billing and capacity still see.
                staff = house if house is not None else (entry.staff_member if entry else None)
                status = 'ASSIGNED' if house is not None else 'UNASSIGNED'
            else:
                staff, status = entry.staff_member, 'ASSIGNED'
            to_create.append(DailyDogAssignment(
                dog=dog,
                staff_member=staff,
                date=target_date,
                status=status,
                sort_order=entry.sort_order if entry else 0,
                booking=(DailyDogAssignment.BOOKING_EXTRA if dog.id in added_ids
                         else DailyDogAssignment.BOOKING_REGULAR),
            ))

        if not to_create:
            return boarding_created

        DailyDogAssignment.objects.bulk_create(to_create, ignore_conflicts=True)
        return boarding_created + len(to_create)

    @action(detail=False, methods=['get'])
    def today(self, request):
        """Get all assignments for a date. Accepts optional ?date=YYYY-MM-DD, defaults to today."""
        target_date, error = self._parse_date(request)
        if error:
            return error
        self._materialize_roster_for_date(target_date)
        assignments = self.get_queryset().filter(date=target_date).exclude(status__in=['REMOVED', 'UNASSIGNED'])
        serializer = self.get_serializer(assignments, many=True, context=self._roster_context(target_date))
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def my_assignments(self, request):
        """Get current staff member's assignments for a date. Accepts optional ?date=YYYY-MM-DD."""
        target_date, error = self._parse_date(request)
        if error:
            return error
        self._materialize_roster_for_date(target_date)
        assignments = self.get_queryset().filter(
            staff_member=request.user, date=target_date
        ).exclude(status__in=['REMOVED', 'UNASSIGNED'])
        serializer = self.get_serializer(assignments, many=True, context=self._roster_context(target_date))
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def compatibility_conflicts(self, request):
        """List pairs of incompatible dogs attending daycare on a given date.

        Two dogs are incompatible when at least one negative COMPATIBILITY
        DogNote links them. A note naming ``extra_dogs`` is about a group —
        fine in any smaller combination — and is reported only when every
        dog in it is in, as one conflict whose ``dogs`` lists them all
        (``dog_a``/``dog_b`` are its two lowest ids, for apps before
        1.12.51). Each pair or group that is in on the day is reported once
        with a ``scope``:

        * ``SAME_GROUP`` — the dogs are all booked to the same driver, so they
          share a pickup and drop-off run as well as the day.
        * ``SAME_DAY`` — the dogs are in the daycare on the same day but under
          different drivers (or one has no driver yet, or is brought in by its
          owner / boarding under the house account). The pickup groups are
          separate, but the groups mix once everyone is at the daycare, so the
          pair still needs watching.

        Accepts optional ``?date=YYYY-MM-DD`` (defaults to today) and
        ``?scope=group|all``. The default, ``group``, returns only SAME_GROUP
        pairs — the behaviour app versions before 1.12.5 were built against.
        ``all`` returns both kinds.
        """
        from django.db.models import Q
        from .models import DogNote, ConflictAcknowledgement
        from .scheduling import HOUSE_STAFF_USERNAME

        target_date, error = self._parse_date(request)
        if error:
            return error
        scope = (request.query_params.get('scope') or 'group').lower()
        if scope not in ('group', 'all'):
            return Response(
                {'detail': "scope must be 'group' or 'all'."},
                status=drf_status.HTTP_400_BAD_REQUEST,
            )
        self._materialize_roster_for_date(target_date)

        # Everything attending the day. UNASSIGNED rows are dogs that are
        # coming in but have no driver yet — they are still in the building,
        # so they count for the same-day check.
        assignments = (
            self.get_queryset()
            .filter(date=target_date)
            .exclude(status='REMOVED')
            .select_related('dog', 'staff_member')
        )
        assignment_by_dog = {a.dog_id: a for a in assignments}

        def is_house(user):
            return user is not None and (
                (user.username or '').lower() == HOUSE_STAFF_USERNAME
                or (user.first_name or '').lower() == HOUSE_STAFF_USERNAME
            )

        def staff_name(user):
            if user is None:
                return None
            return user.first_name or user.username

        def group_key(assignment):
            """The pickup group a dog rides in, or None when it doesn't ride
            with a driver at all (no driver yet, or on the house account)."""
            user = assignment.staff_member
            if user is None or assignment.status == 'UNASSIGNED' or is_house(user):
                return None
            return user.id

        negative_notes = (
            DogNote.objects.filter(note_type='COMPATIBILITY', is_positive=False)
            .filter(~Q(related_dog=None))
            .filter(dog_id__in=assignment_by_dog, related_dog_id__in=assignment_by_dog)
            .select_related('dog', 'related_dog')
            .prefetch_related('extra_dogs')
        )
        # Keyed by the sorted ids of every dog the note names: a pair for an
        # ordinary note, the whole group for one with extra_dogs. A group
        # counts only when all of it is in.
        incompat = {}
        for note in negative_notes:
            ids = note.group_dog_ids()
            if any(i not in assignment_by_dog for i in ids):
                continue
            incompat.setdefault(tuple(sorted(ids)), []).append(note)

        # Who has already acknowledged which pair or group today, so the app
        # can spotlight only the conflicts nobody has looked at yet.
        acks = {
            (ack.dog_a_id, ack.dog_b_id, ack.group_key): ack
            for ack in ConflictAcknowledgement.objects.filter(date=target_date)
            .select_related('acknowledged_by')
        }

        conflicts = []
        for dog_ids, notes in incompat.items():
            dog_a_id, dog_b_id = dog_ids[0], dog_ids[1]
            a_assignment = assignment_by_dog[dog_a_id]
            b_assignment = assignment_by_dog[dog_b_id]
            a_group = group_key(a_assignment)
            same_group = a_group is not None and all(
                group_key(assignment_by_dog[i]) == a_group for i in dog_ids
            )
            if not same_group and scope == 'group':
                continue
            shared_staff = a_assignment.staff_member if same_group else None
            ack = acks.get((dog_a_id, dog_b_id, ConflictAcknowledgement.key_for(dog_ids)))
            conflicts.append({
                'dogs': [
                    {
                        'id': i,
                        'name': assignment_by_dog[i].dog.name,
                        'staff_id': assignment_by_dog[i].staff_member_id,
                        'staff_name': staff_name(assignment_by_dog[i].staff_member),
                    }
                    for i in dog_ids
                ],
                'acknowledged_by_name': staff_name(ack.acknowledged_by) if ack else None,
                'acknowledged_at': ack.acknowledged_at.isoformat() if ack else None,
                'scope': 'SAME_GROUP' if same_group else 'SAME_DAY',
                'staff_member_id': shared_staff.id if shared_staff else None,
                'staff_member_name': staff_name(shared_staff) or '',
                'dog_a_id': dog_a_id,
                'dog_a_name': a_assignment.dog.name,
                'dog_a_staff_id': a_assignment.staff_member_id,
                'dog_a_staff_name': staff_name(a_assignment.staff_member),
                'dog_b_id': dog_b_id,
                'dog_b_name': b_assignment.dog.name,
                'dog_b_staff_id': b_assignment.staff_member_id,
                'dog_b_staff_name': staff_name(b_assignment.staff_member),
                'reasons': [n.text for n in notes],
            })

        conflicts.sort(key=lambda c: (
            c['scope'] != 'SAME_GROUP',
            c['staff_member_name'].lower(),
            c['dog_a_name'].lower(),
        ))
        return Response({'date': target_date.isoformat(), 'conflicts': conflicts})

    @action(detail=False, methods=['post'])
    def acknowledge_conflict(self, request):
        """Record that a staff member has seen a grouping conflict and is
        handling it. Body: ``date`` (optional, defaults to today), ``dog_a``
        and ``dog_b`` (the pair, either way round), or ``dogs`` (every id of a
        group conflict, any order). Idempotent: a conflict already
        acknowledged for the day keeps its first acknowledger. Any staff
        member can do it — it is a "someone has this" flag for the whole
        team, and the dashboard stops spotlighting the pair once set.
        """
        from .models import ConflictAcknowledgement

        target_date, error = self._parse_date(request)
        if error:
            return error
        group = request.data.get('dogs')
        try:
            if group:
                ids = sorted({int(i) for i in group})
                if len(ids) != len(group):
                    raise ValueError
            else:
                ids = list(ConflictAcknowledgement.pair(request.data.get('dog_a'), request.data.get('dog_b')))
        except (TypeError, ValueError):
            return Response({'detail': 'dog_a and dog_b (or dogs) are required.'}, status=drf_status.HTTP_400_BAD_REQUEST)
        if len(set(ids)) < 2:
            return Response({'detail': 'dog_a and dog_b must differ.'}, status=drf_status.HTTP_400_BAD_REQUEST)
        dogs = {d.id: d for d in Dog.objects.filter(id__in=ids)}
        if len(dogs) != len(ids):
            return Response({'detail': 'Dog not found.'}, status=drf_status.HTTP_404_NOT_FOUND)
        dog_a_id, dog_b_id = ids[0], ids[1]

        ack, created = ConflictAcknowledgement.objects.get_or_create(
            date=target_date, dog_a=dogs[dog_a_id], dog_b=dogs[dog_b_id],
            group_key=ConflictAcknowledgement.key_for(ids),
            defaults={'acknowledged_by': request.user},
        )
        if created:
            names = [dogs[i].name for i in ids]
            joined = f'{", ".join(names[:-1])} and {names[-1]}'
            log_activity(
                'SCHEDULE', ' & '.join(names), action='STATUS',
                actor=request.user,
                summary=f'Acknowledged the grouping conflict between {joined} for {_uk(target_date)}',
            )
        by = ack.acknowledged_by
        return Response({
            'date': target_date.isoformat(),
            'dog_a_id': dog_a_id,
            'dog_b_id': dog_b_id,
            'dogs': ids,
            'acknowledged_by_name': (by.first_name or by.username) if by else None,
            'acknowledged_at': ack.acknowledged_at.isoformat(),
        }, status=drf_status.HTTP_201_CREATED if created else drf_status.HTTP_200_OK)

    def _changes_payload(self, target_date, user):
        """``scheduling.day_changes`` for the viewer: each change says whether
        it is on their run (``mine``), whether it landed after the 18:00
        summary for the day (``late``) and whether they have confirmed it."""
        from .models import ScheduleChangeAcknowledgement
        from .scheduling import change_involves, changes_cutoff, day_changes

        cutoff = changes_cutoff(target_date)
        acked = set(
            ScheduleChangeAcknowledgement.objects
            .filter(date=target_date, staff_member=user)
            .values_list('dog_id', 'kind')
        )
        changes = []
        for change in day_changes(target_date):
            changed_at = change['changed_at']
            changes.append({
                **change,
                'changed_at': changed_at.isoformat() if changed_at else None,
                'mine': change_involves(change, user.id),
                'late': bool(changed_at and changed_at > cutoff),
                'acknowledged': (change['dog_id'], change['kind']) in acked,
            })
        return {
            'date': target_date.isoformat(),
            'weekday': target_date.strftime('%A'),
            'summary_sent_at': cutoff.isoformat(),
            'changes': changes,
        }

    @action(detail=False, methods=['get'])
    def changes(self, request):
        """How ``?date=`` (default today) differs from the dogs' routine —
        extra days, cancellations, transport overrides, boarding edges — see
        ``scheduling.day_changes``. Feeds the dashboard's Changes section, the
        badges and "not today" cards on a driver's list, and the spotlight
        that asks a driver to confirm a late change to their run."""
        target_date, error = self._parse_date(request)
        if error:
            return error
        self._materialize_roster_for_date(target_date)
        return Response(self._changes_payload(target_date, request.user))

    @action(detail=False, methods=['post'])
    def acknowledge_changes(self, request):
        """The signed-in staff member has seen changes to their run. Body:
        ``date`` (default today) and optionally ``changes`` —
        ``[{"dog": id, "kind": "CANCELLED"}, ...]``; without it, every late
        change on their run that day. Per person and idempotent. Returns the
        refreshed ``changes/`` payload."""
        from .models import ScheduleChangeAcknowledgement
        from .scheduling import change_involves, changes_cutoff, day_changes

        target_date = _parse_iso_date(request.data.get('date'), default=timezone.localdate())

        current = day_changes(target_date)
        wanted = request.data.get('changes')
        if wanted is None:
            cutoff = changes_cutoff(target_date)
            pairs = {
                (c['dog_id'], c['kind']) for c in current
                if change_involves(c, request.user.id)
                and c['changed_at'] and c['changed_at'] > cutoff
            }
        else:
            try:
                pairs = {(int(item['dog']), str(item['kind'])) for item in wanted}
            except (TypeError, ValueError, KeyError):
                return Response({'detail': 'changes must be a list of {dog, kind}.'}, status=400)
            known = {(c['dog_id'], c['kind']) for c in current}
            pairs &= known
        for dog_id, kind in pairs:
            ScheduleChangeAcknowledgement.objects.get_or_create(
                date=target_date, dog_id=dog_id, kind=kind, staff_member=request.user,
            )
        return Response(self._changes_payload(target_date, request.user))

    @action(detail=False, methods=['get'])
    def photo_tagging(self, request):
        """How many of the day's dogs have been tagged in feed media posted
        that day, and which dogs still need tagging.

        A dog counts as tagged when any GroupMedia created on the given local
        date tags it — regardless of who posted. Accepts optional
        ?date=YYYY-MM-DD (defaults to today).
        """
        target_date, error = self._parse_date(request)
        if error:
            return error
        self._materialize_roster_for_date(target_date)

        assignments = (
            self.get_queryset()
            .filter(date=target_date)
            .exclude(status__in=['REMOVED', 'UNASSIGNED'])
        )
        by_dog = {a.dog_id: a for a in assignments}

        # __date evaluates in the current (Europe/London) timezone, so "posted
        # today" matches what staff see on the feed.
        tagged_ids = set(
            GroupMedia.objects.filter(
                created_at__date=target_date,
                tagged_dogs__in=by_dog.keys(),
            ).values_list('tagged_dogs', flat=True)
        )

        untagged = []
        for dog_id, a in by_dog.items():
            if dog_id in tagged_ids:
                continue
            image = a.dog.profile_image
            untagged.append({
                'dog_id': dog_id,
                'dog_name': a.dog.name,
                'dog_profile_image': request.build_absolute_uri(image.url) if image else None,
                'staff_member_id': a.staff_member_id,
                # Null on a day whose driver's account has since been deleted,
                # or an arrival nobody claimed before it was marked collected.
                'staff_member_name': (
                    (a.staff_member.first_name or a.staff_member.username)
                    if a.staff_member else ''),
            })
        untagged.sort(key=lambda d: (d['staff_member_name'].lower(), d['dog_name'].lower()))
        return Response({
            'date': target_date.isoformat(),
            'total': len(by_dog),
            'tagged': len(by_dog) - len(untagged),
            'untagged': untagged,
        })

    @action(detail=False, methods=['get'])
    def birthdays(self, request):
        """The dogs in on a day whose birthday it is, so the team remembers
        the photo. Accepts optional ?date=YYYY-MM-DD (defaults to today).

        "In" means on the board that day (any assignment that isn't REMOVED)
        or boarding (an approved stay covering the date — weekends have no
        board rows). A dog born on 29 February has its birthday on the 28th in
        a year without one. ``photographed`` is the same test as
        ``photo_tagging/``: tagged in feed media posted that day.
        """
        from .models import BoardingRequest
        from .scheduling import house_staff_account

        target_date, error = self._parse_date(request)
        if error:
            return error
        self._materialize_roster_for_date(target_date)

        staff_by_dog = {}
        rows = (
            DailyDogAssignment.objects
            .filter(date=target_date, dog__date_of_birth__isnull=False)
            .exclude(status='REMOVED')
            .select_related('staff_member')
        )
        for row in rows:
            staff_by_dog[row.dog_id] = row.staff_member
        boarding_ids = set(
            BoardingRequest.objects.filter(
                status='APPROVED', start_date__lte=target_date, end_date__gte=target_date,
            ).values_list('dogs__id', flat=True)
        ) - {None}

        dogs = [
            dog for dog in Dog.objects.filter(
                pk__in=set(staff_by_dog) | boarding_ids, date_of_birth__isnull=False)
            if _is_birthday(dog.date_of_birth, target_date)
        ]
        photographed = set(
            GroupMedia.objects.filter(
                created_at__date=target_date, tagged_dogs__in=[d.pk for d in dogs],
            ).values_list('tagged_dogs', flat=True)
        ) if dogs else set()

        house_account = house_staff_account() if dogs else None
        birthdays = []
        for dog in sorted(dogs, key=lambda d: d.name.lower()):
            staff = staff_by_dog.get(dog.pk)
            house = staff is not None and house_account is not None and staff.pk == house_account.pk
            birthdays.append({
                'dog_id': dog.pk,
                'dog_name': dog.name,
                'dog_profile_image': (
                    request.build_absolute_uri(dog.profile_image.url)
                    if dog.profile_image else None),
                'age': target_date.year - dog.date_of_birth.year,
                'boarding': dog.pk in boarding_ids,
                'staff_member_name': (
                    '' if staff is None or house
                    else (staff.first_name or staff.username)),
                'photographed': dog.pk in photographed,
            })
        return Response({'date': target_date.isoformat(), 'birthdays': birthdays})

    # ---- Owner handovers ----------------------------------------------
    # Dogs the owner brings in the morning or collects in the evening are on
    # no driver's route, so nobody was responsible for being there when the
    # owner arrived. One OwnerHandoverDuty row per (date, leg) names who is;
    # the dashboard shows each leg's dog count in red until it has one.

    def _owner_handover_status(self, target_date, request):
        from .models import OwnerHandoverDuty

        ctx = self._boarding_context(target_date)
        boarding = ctx['boarding_dog_ids']
        prev_ids = ctx['boarding_prev_dog_ids']
        next_ids = ctx['boarding_next_dog_ids']

        # Not get_queryset(): that also honours ?staff_member=, and a duty
        # covers the whole day. UNASSIGNED rows stay in — a dog whose owner
        # does both legs is materialised that way and is exactly what this
        # counts. Only REMOVED means the dog isn't coming.
        assignments = (
            DailyDogAssignment.objects
            .filter(date=target_date)
            .exclude(status='REMOVED')
            .select_related('dog')
        )

        def entry(a, when):
            image = a.dog.profile_image
            return {
                'dog_id': a.dog_id,
                'dog_name': a.dog.name,
                'dog_profile_image': request.build_absolute_uri(image.url) if image else None,
                'time': when.strftime('%H:%M') if when else None,
            }

        drop_off, collection = [], []
        for a in assignments:
            is_boarding = a.dog_id in boarding
            # Mid-stay a boarding dog sleeps at the carer's: the owner only
            # hands it over on the first day and takes it back on the last.
            if a.effective_owner_brings and (not is_boarding or a.dog_id not in prev_ids):
                drop_off.append(entry(a, a.effective_owner_brings_time))
            if a.effective_owner_collects and (not is_boarding or a.dog_id not in next_ids):
                collection.append(entry(a, a.effective_owner_collects_time))
        for dogs in (drop_off, collection):
            dogs.sort(key=lambda d: (d['time'] is None, d['time'] or '', d['dog_name'].lower()))

        duties = {
            d.leg: d for d in OwnerHandoverDuty.objects
            .filter(date=target_date).select_related('staff_member')
        }

        def leg(code, dogs):
            duty = duties.get(code)
            staff = duty.staff_member if duty else None
            return {
                'leg': code,
                'count': len(dogs),
                'dogs': dogs,
                'staff_member_id': staff.id if staff else None,
                'staff_member_name': (staff.first_name or staff.username) if staff else None,
            }

        return {
            'date': target_date.isoformat(),
            'drop_off': leg(OwnerHandoverDuty.LEG_DROP_OFF, drop_off),
            'collection': leg(OwnerHandoverDuty.LEG_COLLECTION, collection),
        }

    @action(detail=False, methods=['get', 'post'])
    def owner_handovers(self, request):
        """GET: the day's owner drop-offs and owner collections — how many
        dogs, which, at what time — and the staff member on each leg.
        Accepts optional ?date=YYYY-MM-DD (defaults to today).

        POST: put a staff member on one leg for a day. Body: ``date``
        (optional, defaults to today), ``leg`` (``DROP_OFF`` | ``COLLECTION``),
        ``staff_member_id`` (a staff user, or null to clear). Any staff member
        may set it — like ``assign_to_me`` — so whoever is in first can claim
        it. Returns the same payload as GET.
        """
        from datetime import date as date_cls
        from .models import OwnerHandoverDuty

        if request.method == 'GET':
            target_date, error = self._parse_date(request)
            if error:
                return error
            self._materialize_roster_for_date(target_date)
            return Response(self._owner_handover_status(target_date, request))

        target_date = _parse_iso_date(request.data.get('date'), default=timezone.localdate())

        leg = request.data.get('leg')
        if not isinstance(leg, str) or leg not in dict(OwnerHandoverDuty.LEG_CHOICES):
            return Response({'detail': 'leg must be DROP_OFF or COLLECTION.'}, status=400)

        staff_member_id = request.data.get('staff_member_id')
        staff = None
        if staff_member_id not in (None, ''):
            staff = User.objects.filter(
                pk=_parse_id(staff_member_id, 'staff_member_id'), is_staff=True).first()
            if staff is None:
                return Response({'detail': 'staff_member_id must be a staff member.'}, status=400)

        duty, _ = OwnerHandoverDuty.objects.get_or_create(date=target_date, leg=leg)
        previous = duty.staff_member
        duty.staff_member = staff
        duty.assigned_by = request.user
        duty.save()

        self._materialize_roster_for_date(target_date)
        payload = self._owner_handover_status(target_date, request)
        leg_label = 'owner drop-offs' if leg == OwnerHandoverDuty.LEG_DROP_OFF else 'owner collections'
        count = payload['drop_off' if leg == OwnerHandoverDuty.LEG_DROP_OFF else 'collection']['count']
        if staff is not None:
            summary = f"Put {person(staff)} on {leg_label} for {_uk(target_date)} ({count} dogs)"
        else:
            summary = f"Took {person(previous) if previous else 'nobody'} off {leg_label} for {_uk(target_date)}"
        log_activity(
            'SCHEDULE', person(staff or previous) if (staff or previous) else leg_label,
            action='ASSIGNED', summary=summary, actor=request.user,
        )
        return Response(payload)

    @action(detail=True, methods=['post'])
    def update_status(self, request, pk=None):
        """Update the status of an assignment."""
        assignment = self.get_object()
        new_status = request.data.get('status')
        valid_statuses = dict(DailyDogAssignment.STATUS_CHOICES).keys()
        if not isinstance(new_status, str) or new_status not in valid_statuses:
            return Response({'detail': 'Invalid status'}, status=400)
        # On past rows, moving into or out of REMOVED changes whether the day
        # is billed — that's a billing-history edit reserved for payment
        # managers (same rule as the dog calendar and mark_removed).
        from datetime import date as date_cls
        if (
            assignment.date < timezone.localdate()
            and 'REMOVED' in (new_status, assignment.status)
            and new_status != assignment.status
            and not _user_can_manage_payments(request.user)
        ):
            return Response({'detail': 'Only staff who can manage payments can change whether a past day is billed.'}, status=403)
        # Taking a dog off a day is mark_removed's job and needs its
        # permission; this route is how drivers record collected / dropped
        # off, which stays open to every staff member.
        if (
            new_status == 'REMOVED' and assignment.status != 'REMOVED'
            and not _staff_has_flag(request.user, 'can_assign_dogs')
        ):
            return Response({'detail': 'You do not have permission to remove dogs from a day.'}, status=403)
        previous_status = assignment.status
        assignment.status = new_status
        assignment.save()
        self._log_removed_or_restored(assignment, previous_status)
        if new_status == 'REMOVED' and previous_status != 'REMOVED':
            self._offer_freed_spot(assignment.date)
        try:
            from .notifications import notify_dog_status
            notify_dog_status(assignment, previous_status)
        except Exception as e:
            print(f"Failed to send dog status notification: {e}")
        return Response(self.get_serializer(assignment).data)

    @action(detail=True, methods=['patch'], url_path='transport')
    def set_transport(self, request, pk=None):
        """Staff sets owner_brings / owner_collects / times for this assignment.

        Requires can_assign_dogs or can_manage_requests.
        Accepts any subset of: owner_brings, owner_collects,
        owner_brings_time, owner_collects_time, pickup_address,
        dropoff_address. Times accept HH:MM or HH:MM:SS. The two addresses are
        ids of the dog's alternative addresses (DogAddress) to collect from /
        take home to on this day only. Explicit null clears a field (back to
        the dog's default); absent keys leave the field unchanged.
        """
        try:
            profile = request.user.profile
        except AttributeError:
            return Response({'detail': 'Staff permission required.'}, status=403)
        if not (profile.can_assign_dogs or profile.can_manage_requests):
            return Response({'detail': 'Staff permission required.'}, status=403)

        from .models import ClosureDay
        assignment = self.get_object()

        if ClosureDay.objects.filter(date=assignment.date, closure_type='CLOSED').exists():
            return Response({'detail': 'Cannot set transport on a closure day.'}, status=400)

        bool_fields = ('owner_brings', 'owner_collects')
        time_fields = ('owner_brings_time', 'owner_collects_time')
        transport_fields = {
            'owner_brings': 'Owner brings', 'owner_collects': 'Owner collects',
            'owner_brings_time': 'Drop-off time', 'owner_collects_time': 'Pick-up time',
            'pickup_address': 'Pickup address', 'dropoff_address': 'Drop-off address',
        }
        before = snapshot_fields(assignment, transport_fields)

        for field in ('pickup_address', 'dropoff_address'):
            if field not in request.data:
                continue
            value = request.data[field]
            if value in (None, ''):
                setattr(assignment, field, None)
                continue
            address = assignment.dog.alternative_addresses.filter(pk=value).first() \
                if str(value).isdigit() else None
            if address is None:
                return Response({field: "Not one of this dog's addresses."}, status=400)
            setattr(assignment, field, address)

        for field in bool_fields:
            if field in request.data:
                value = request.data[field]
                if value is None or isinstance(value, bool):
                    setattr(assignment, field, value)
                else:
                    return Response({field: 'Must be true, false, or null.'}, status=400)

        for field in time_fields:
            if field in request.data:
                value = request.data[field]
                if value is None or value == '':
                    setattr(assignment, field, None)
                    continue
                from datetime import datetime
                parsed = None
                for fmt in ('%H:%M:%S', '%H:%M'):
                    try:
                        parsed = datetime.strptime(value, fmt).time()
                        break
                    except (TypeError, ValueError):
                        continue
                if parsed is None:
                    return Response({field: 'Must be HH:MM or HH:MM:SS.'}, status=400)
                setattr(assignment, field, parsed)

        assignment.save()
        changes = diff_fields(before, snapshot_fields(assignment, transport_fields), transport_fields)
        if changes:
            log_change(assignment.dog, category='SCHEDULE', action='UPDATED', actor=request.user, changes=changes,
                       summary=f'Updated transport for {assignment.dog.name} on {_uk(assignment.date)}: '
                               + ', '.join(c['label'].lower() for c in changes))
            _notify_late_change(assignment.dog, [assignment.date], request.user)
        return Response(self.get_serializer(assignment).data)

    @action(detail=False, methods=['get'])
    def unassigned_dogs(self, request):
        """Get dogs scheduled for a date that have no assignment yet.
        Accepts optional ?date=YYYY-MM-DD, defaults to today."""
        target_date, error = self._parse_date(request)
        if error:
            return error

        # Return empty list if the business is fully closed on this date
        from .models import ClosureDay
        if ClosureDay.objects.filter(date=target_date, closure_type='CLOSED').exists():
            return Response([])

        # Lazily materialize the persistent weekday roster so rostered dogs
        # do not show up as "unassigned".
        self._materialize_roster_for_date(target_date)

        # Reuse the shared prefetch set — building a bespoke queryset here is
        # what made cancelled_dates fall back to a query per dog.
        unassigned = dog_listing_queryset().filter(
            id__in=self._unassigned_dog_ids(target_date)
        )
        serializer = DogSerializer(unassigned, many=True, context={'request': request})
        return Response(serializer.data)

    def _unassigned_dog_ids(self, target_date):
        """Ids (a queryset) of the dogs attending ``target_date`` that still
        need a driver. The one definition behind both ``unassigned_dogs`` (the
        list staff see) and ``auto_assign`` (what gets a driver), so the
        button can never act on a dog the list doesn't show. Call
        ``_materialize_roster_for_date`` first."""
        from .scheduling import ScheduleIndex
        # Exact scheduled dates account for each dog's fortnightly anchor.
        daycare_dogs = Dog.objects.filter(
            id__in=ScheduleIndex(target_date, target_date).regular_dog_ids(target_date)
        )

        # Dogs with approved boarding that spans the target date
        boarding_dogs = Dog.objects.filter(
            boarding_requests__status='APPROVED',
            boarding_requests__start_date__lte=target_date,
            boarding_requests__end_date__gte=target_date,
        )

        # Dogs explicitly added for the target date: approved ADD_DAY requests
        # (covers ad-hoc dogs) and approved CHANGE requests moving to this date.
        add_day_dogs = self._added_dogs_for_date(target_date)

        # Dogs removed for the target date: approved CANCEL requests and
        # approved CHANGE requests moving away from this date.
        cancelled_dog_ids = self._cancelled_dog_ids_for_date(target_date)

        # Combine daycare + boarding + additional days, exclude cancelled
        scheduled_dogs = (daycare_dogs | boarding_dogs | add_day_dogs).exclude(
            id__in=cancelled_dog_ids
        ).distinct()

        # This list means "attending but still needs a driver". A dog whose
        # owner handles both legs by default never does — it is materialized
        # UNASSIGNED purely so billing can see the attendance (see
        # _materialize_roster_for_date), and surfacing it here would leave a
        # permanent, un-actionable warning on the dashboard.
        scheduled_dogs = scheduled_dogs.exclude(
            owner_brings_default=True, owner_collects_default=True)

        # Exclude dogs that already have an assignment for this date,
        # including REMOVED (staff explicitly cancelled the dog for this
        # day) — but NOT UNASSIGNED, which means "attending, no staff member
        # yet" and is exactly what this list is for.
        assigned_or_removed_dog_ids = DailyDogAssignment.objects.filter(
            date=target_date
        ).exclude(status='UNASSIGNED').values_list('dog_id', flat=True)

        return (
            scheduled_dogs.exclude(id__in=assigned_or_removed_dog_ids)
            .values_list('id', flat=True)
        )

    @action(detail=False, methods=['post'])
    def assign_to_me(self, request):
        """Assign one or more dogs to the current staff member.
        Accepts optional 'date' in body (YYYY-MM-DD), defaults to today.

        Also writes a persistent DogWeekdayPickup entry for recurring dogs so
        the assignment repeats forever until explicitly changed. If a roster
        entry for (dog, weekday) already exists pointing at a different staff
        member, only the single-day assignment is created and the roster is
        left alone (use ``reassign`` with scope=from_now_on to change it).
        """
        target_date = _parse_iso_date(request.data.get('date'), default=timezone.localdate())
        return self._assign_dogs_for_date(
            request, request.data.get('dog_ids', []), request.user, target_date)

    def _assign_dogs_for_date(self, request, dog_ids, target_staff, target_date):
        """Put ``dog_ids`` on ``target_staff``'s list for ``target_date`` —
        the whole of ``assign_to_me`` and ``assign_dogs`` once each has
        decided who the driver is and whether the caller may name them."""
        from django.db import transaction

        if not dog_ids:
            return Response({'detail': 'dog_ids is required'}, status=400)
        if not isinstance(dog_ids, list):
            return Response({'detail': 'dog_ids must be a list of dog ids'}, status=400)
        dog_ids = [_parse_id(dog_id, 'dog_ids') for dog_id in dog_ids]

        # Nobody attends on a CLOSED closure day — refuse rather than create
        # assignments roster materialisation would never produce (B14).
        from .models import ClosureDay
        if ClosureDay.objects.filter(date=target_date, closure_type='CLOSED').exists():
            return Response({'detail': 'The daycare is closed on that date.'}, status=400)

        from .scheduling import is_regular_day
        weekday = target_date.isoweekday()
        is_past = target_date < timezone.localdate()
        created = []
        newly_in = []  # rows that put the dog on the day, not just named a driver
        skipped = []
        for dog_id in dog_ids:
            try:
                dog = Dog.objects.get(id=dog_id)
            except Dog.DoesNotExist:
                continue

            # A past day is billing history: recording who drove the dog on an
            # existing attended (UNASSIGNED) day is fine for any assigner, but
            # creating a new row — or reviving a REMOVED one — makes the day
            # billable, which is reserved for payment managers (same rule as
            # past edits on the dog calendar).
            if is_past:
                existing_row = DailyDogAssignment.objects.filter(dog=dog, date=target_date).first()
                changes_billing = existing_row is None or existing_row.status == 'REMOVED'
                if changes_billing and not _user_can_manage_payments(request.user):
                    skipped.append({'dog': dog.name, 'reason': 'Past day — only staff who manage payments can add attendance'})
                    continue

            # Silently upsert the persistent roster for recurring dogs, but
            # do not clobber an existing roster entry pointing elsewhere.
            # Never for past days: recording history must not rewrite who
            # picks the dog up every week from now on. And only on a weekday
            # the dog regularly comes: an extra day is a one-off, and a roster
            # entry for it would sit unused until the owner one day added
            # that weekday — and then silently decide the driver.
            if is_regular_day(dog, target_date) and not is_past:
                existing = DogWeekdayPickup.objects.filter(dog=dog, weekday=weekday).first()
                if existing is None:
                    DogWeekdayPickup.objects.create(
                        dog=dog,
                        weekday=weekday,
                        staff_member=target_staff,
                        created_by=request.user,
                    )

            # The row is read under a lock and decided on what it says then:
            # two drivers claiming the same unclaimed dog at once used to both
            # be told it was theirs, with the second save silently winning.
            with transaction.atomic():
                assignment, was_created = DailyDogAssignment.objects.select_for_update().get_or_create(
                    dog=dog,
                    date=target_date,
                    defaults={'staff_member': target_staff},
                )
                if was_created:
                    created.append(assignment)
                    if not is_regular_day(dog, target_date):
                        newly_in.append(assignment)
                elif assignment.status in ('REMOVED', 'UNASSIGNED') or assignment.staff_member_id is None:
                    # No driver on a row that is otherwise live (its driver's
                    # account was deleted, or an unclaimed arrival was marked
                    # collected): claimable, keeping the progress it has.
                    if assignment.status == 'REMOVED':
                        newly_in.append(assignment)
                    if assignment.status in ('REMOVED', 'UNASSIGNED'):
                        assignment.status = 'ASSIGNED'
                    assignment.staff_member = target_staff
                    assignment.save(update_fields=['status', 'staff_member', 'updated_at'])
                    created.append(assignment)
                else:
                    skipped.append({'dog': dog.name, 'reason': f'Already assigned to {assignment.staff_member.first_name or assignment.staff_member.username}'})

        for assignment in created:
            _log_assignment(assignment, request.user,
                            f'Assigned {assignment.dog.name} to {person(assignment.staff_member)} for {_uk(target_date)}')
        # A dog put on a day it doesn't normally come (or back on one it was
        # taken off) changes the routine; claiming a regular dog doesn't.
        for assignment in newly_in:
            _notify_late_change(assignment.dog, [target_date], request.user)
        serializer = self.get_serializer(created, many=True)
        data = serializer.data
        if skipped:
            return Response({'created': data, 'skipped': skipped}, status=200)
        return Response(data, status=201)

    @action(detail=False, methods=['post'])
    def assign_dogs(self, request):
        """Assign one or more dogs to a specified staff member.
        Accepts optional 'date' in body (YYYY-MM-DD), defaults to today.
        Requires can_assign_dogs permission.

        Also writes a persistent DogWeekdayPickup entry for recurring dogs so
        the assignment repeats forever until explicitly changed. If a roster
        entry for (dog, weekday) already exists pointing at a different staff
        member, only the single-day assignment is created and the roster is
        left alone (use ``reassign`` with scope=from_now_on to change it).
        """
        try:
            if not request.user.profile.can_assign_dogs:
                return Response({'detail': 'You do not have permission to assign dogs to other staff members.'}, status=403)
        except Exception:
            return Response({'detail': 'Permission check failed.'}, status=403)

        target_date = _parse_iso_date(request.data.get('date'), default=timezone.localdate())

        dog_ids = request.data.get('dog_ids', [])
        staff_member_id = request.data.get('staff_member_id')

        if not dog_ids:
            return Response({'detail': 'dog_ids is required'}, status=400)
        if not staff_member_id:
            return Response({'detail': 'staff_member_id is required'}, status=400)

        from django.contrib.auth.models import User
        try:
            target_staff = User.objects.get(
                id=_parse_id(staff_member_id, 'staff_member_id'), is_staff=True)
        except User.DoesNotExist:
            return Response({'detail': 'Staff member not found'}, status=404)

        # Same rules as assign_to_me from here on — one helper, so the two
        # can't drift: closure days, past-day billing, the weekly roster.
        return self._assign_dogs_for_date(request, dog_ids, target_staff, target_date)

    @action(detail=False, methods=['post'])
    def mark_removed(self, request):
        """Mark a dog as removed from a specific day without first creating
        a regular assignment. Used to skip a rostered dog (e.g. a daycare-day
        dog that won't be coming this particular day) directly from the
        unassigned list.

        Body:
          dog_id: int (required)
          date: str (YYYY-MM-DD, required)

        Creates a DailyDogAssignment with status='REMOVED' so the dog will
        not be re-materialised by ``_materialize_roster_for_date``. If a row
        already exists for (dog, date), it is updated to REMOVED.

        Requires can_assign_dogs permission.
        """
        try:
            if not request.user.profile.can_assign_dogs:
                return Response({'detail': 'You do not have permission to remove dogs from a day.'}, status=403)
        except Exception:
            return Response({'detail': 'Permission check failed.'}, status=403)

        dog_id = request.data.get('dog_id')
        date_str = request.data.get('date')
        if not dog_id:
            return Response({'detail': 'dog_id is required'}, status=400)
        if not date_str:
            return Response({'detail': 'date is required'}, status=400)
        target_date = _parse_iso_date(date_str)

        # Removing a past day takes it off the invoice — a billing-history
        # edit reserved for payment managers (same rule as the dog calendar).
        if target_date < timezone.localdate() and not _user_can_manage_payments(request.user):
            return Response({'detail': 'Only staff who can manage payments can remove past days.'}, status=403)

        try:
            dog = Dog.objects.get(id=_parse_id(dog_id, 'dog_id'))
        except Dog.DoesNotExist:
            return Response({'detail': 'Dog not found'}, status=404)

        assignment, _ = DailyDogAssignment.objects.get_or_create(
            dog=dog,
            date=target_date,
            defaults={'staff_member': request.user, 'status': 'REMOVED'},
        )
        if assignment.status != 'REMOVED':
            assignment.status = 'REMOVED'
            assignment.save(update_fields=['status', 'updated_at'])
        _log_assignment(assignment, request.user, f'Removed {dog.name} from {_uk(target_date)}', action='STATUS')
        _notify_late_change(dog, [target_date], request.user)

        # Removing a dog frees a spot — let the waitlist know. Not for past
        # days: nobody can be offered a spot on a day that already happened.
        self._offer_freed_spot(target_date)
        return Response(status=204)

    @action(detail=True, methods=['post'])
    def reassign(self, request, pk=None):
        """Reassign a dog to a different staff member.

        Body:
          staff_member_id: int (required)
          scope: 'just_this_day' | 'from_now_on' (optional, default 'just_this_day')

        ``just_this_day`` only touches the single assignment.
        ``from_now_on`` also updates the persistent weekday roster and
        cascades to future same-weekday assignments still in ASSIGNED status.

        Requires can_assign_dogs permission.
        """
        try:
            if not request.user.profile.can_assign_dogs:
                return Response({'detail': 'You do not have permission to reassign dogs.'}, status=403)
        except Exception:
            return Response({'detail': 'Permission check failed.'}, status=403)

        assignment = self.get_object()
        staff_member_id = request.data.get('staff_member_id')
        if not staff_member_id:
            return Response({'detail': 'staff_member_id is required'}, status=400)

        scope = request.data.get('scope', 'just_this_day')
        if scope not in ('just_this_day', 'from_now_on'):
            return Response({'detail': 'Invalid scope. Use just_this_day or from_now_on.'}, status=400)

        from django.contrib.auth.models import User
        try:
            new_staff = User.objects.get(
                id=_parse_id(staff_member_id, 'staff_member_id'), is_staff=True)
        except User.DoesNotExist:
            return Response({'detail': 'Staff member not found'}, status=404)

        previous = assignment.staff_member
        self._reassign_assignment(assignment, new_staff, scope, request.user)
        self._log_reassign(assignment, previous, new_staff, scope)

        return Response(self.get_serializer(assignment).data)

    def _log_reassign(self, assignment, previous, new_staff, scope):
        tail = f' and every {_WEEKDAY_NAMES[assignment.date.weekday()]} from now on' if scope == 'from_now_on' else ''
        _log_assignment(
            assignment, self.request.user,
            f'Moved {assignment.dog.name} from {person(previous) or "unassigned"} to {person(new_staff)} '
            f'for {_uk(assignment.date)}{tail}',
        )

    @staticmethod
    def _reassign_assignment(assignment, new_staff, scope, changed_by):
        """Point one assignment at ``new_staff``; the single- and bulk-reassign
        actions share this so a multi-dog move behaves exactly like doing each
        dog by hand. ``from_now_on`` also rewrites the dog's weekday roster
        entry and cascades to its future same-weekday rows still ASSIGNED —
        the regular ones. An extra day and a boarding day are one-offs with
        their own arrangements (a boarding dog sits under the house account),
        the same line ``scheduling.release_dropped_weekdays`` draws."""
        from .scheduling import is_regular_day

        assignment.staff_member = new_staff
        assignment.save()

        if scope == 'from_now_on':
            weekday = assignment.date.isoweekday()
            dog = assignment.dog
            if is_regular_day(dog, assignment.date):
                DogWeekdayPickup.objects.update_or_create(
                    dog=dog,
                    weekday=weekday,
                    defaults={'staff_member': new_staff, 'created_by': changed_by},
                )
            else:
                # Not a weekday the dog routinely comes: nothing to add to the
                # roster, but an entry already there follows the move.
                DogWeekdayPickup.objects.filter(dog=dog, weekday=weekday).update(staff_member=new_staff)
            DailyDogAssignment.objects.filter(
                dog=dog,
                date__gt=assignment.date,
                date__iso_week_day=weekday,
                status='ASSIGNED',
                booking=DailyDogAssignment.BOOKING_REGULAR,
                from_boarding=False,
            ).update(staff_member=new_staff)

    @action(detail=False, methods=['post'])
    def bulk_reassign(self, request):
        """Reassign several dogs to one staff member in a single call.

        Body:
          assignment_ids:  [int, ...] (required, non-empty)
          staff_member_id: int (required)
          scope:           'just_this_day' | 'from_now_on' (optional, default 'just_this_day')

        Backs the dashboard's "Reassign Dogs" quick action, where a manager
        picks any number of the day's dogs and hands them to another driver.
        Each row is moved exactly as ``reassign`` would move it (same scope
        semantics), all inside one transaction: an unknown assignment id
        fails the whole request with 404 rather than moving half the list.
        Rows already with the target staff member are left alone and
        reported under ``skipped`` so the app can say so.

        Requires can_assign_dogs permission.
        """
        try:
            if not request.user.profile.can_assign_dogs:
                return Response({'detail': 'You do not have permission to reassign dogs.'}, status=403)
        except Exception:
            return Response({'detail': 'Permission check failed.'}, status=403)

        assignment_ids = request.data.get('assignment_ids')
        if not isinstance(assignment_ids, list) or not assignment_ids:
            return Response({'detail': 'assignment_ids must be a non-empty list'}, status=400)
        try:
            assignment_ids = sorted({int(a) for a in assignment_ids})
        except (TypeError, ValueError):
            return Response({'detail': 'assignment_ids must be integers'}, status=400)

        staff_member_id = request.data.get('staff_member_id')
        if not staff_member_id:
            return Response({'detail': 'staff_member_id is required'}, status=400)

        scope = request.data.get('scope', 'just_this_day')
        if scope not in ('just_this_day', 'from_now_on'):
            return Response({'detail': 'Invalid scope. Use just_this_day or from_now_on.'}, status=400)

        from django.contrib.auth.models import User
        try:
            new_staff = User.objects.get(
                id=_parse_id(staff_member_id, 'staff_member_id'), is_staff=True)
        except User.DoesNotExist:
            return Response({'detail': 'Staff member not found'}, status=404)

        from django.db import transaction
        updated = []
        skipped = []
        with transaction.atomic():
            assignments = list(self.get_queryset().filter(id__in=assignment_ids))
            found_ids = {a.id for a in assignments}
            missing = [a for a in assignment_ids if a not in found_ids]
            if missing:
                return Response({'detail': f'Assignment(s) not found: {missing}'}, status=404)
            for assignment in assignments:
                if assignment.staff_member_id == new_staff.id:
                    skipped.append({
                        'assignment_id': assignment.id,
                        'dog': assignment.dog.name,
                        'reason': f'Already with {new_staff.first_name or new_staff.username}',
                    })
                    continue
                previous = assignment.staff_member
                self._reassign_assignment(assignment, new_staff, scope, request.user)
                self._log_reassign(assignment, previous, new_staff, scope)
                updated.append(assignment)

        return Response({
            'updated': self.get_serializer(updated, many=True).data,
            'skipped': skipped,
        })

    @action(detail=True, methods=['post'])
    def unassign(self, request, pk=None):
        """Unassign a dog (delete the assignment).

        Body:
          scope: 'just_this_day' | 'from_now_on' (optional, default 'just_this_day')

        ``just_this_day`` only deletes the single assignment — the persistent
        weekday roster stays intact, so next week's materialization will
        recreate the assignment.
        ``from_now_on`` also deletes the DogWeekdayPickup roster entry and
        purges future same-weekday assignments still in ASSIGNED status.

        Requires can_assign_dogs permission.
        """
        try:
            if not request.user.profile.can_assign_dogs:
                return Response({'detail': 'You do not have permission to unassign dogs.'}, status=403)
        except Exception:
            return Response({'detail': 'Permission check failed.'}, status=403)

        scope = request.data.get('scope', 'just_this_day')
        if scope not in ('just_this_day', 'from_now_on'):
            return Response({'detail': 'Invalid scope. Use just_this_day or from_now_on.'}, status=400)

        assignment = self.get_object()
        dog = assignment.dog
        assignment_date = assignment.date
        weekday = assignment_date.isoweekday()

        # from_now_on deletes this row outright; on a past date that erases
        # billed attendance, so it needs the payments permission. just_this_day
        # only flips to UNASSIGNED (still attended, still billed) — fine for
        # any assigner.
        from datetime import date as date_cls
        if scope == 'from_now_on' and assignment_date < timezone.localdate() and not _user_can_manage_payments(request.user):
            return Response({'detail': 'Only staff who can manage payments can delete past attendance.'}, status=403)

        if scope == 'from_now_on':
            _log_assignment(assignment, request.user,
                            f'Took {dog.name} off {_WEEKDAY_NAMES[assignment_date.weekday()]}s from {_uk(assignment_date)}',
                            action='DELETED')
            assignment.delete()
            DogWeekdayPickup.objects.filter(dog=dog, weekday=weekday).delete()
            # Regular days only, as scheduling.release_dropped_weekdays does:
            # an extra day booked on a later week (often with no request
            # behind it — Add Dog to Day) and a boarding day are not part of
            # the weekly routine being ended, and deleting one loses a booking
            # nothing else remembers.
            DailyDogAssignment.objects.filter(
                dog=dog,
                date__gt=assignment_date,
                date__iso_week_day=weekday,
                status='ASSIGNED',
                booking=DailyDogAssignment.BOOKING_REGULAR,
                from_boarding=False,
            ).delete()
        else:
            _log_assignment(assignment, request.user,
                            f'Unassigned {dog.name} for {_uk(assignment_date)}', action='STATUS')
            # Mark as UNASSIGNED instead of deleting so that
            # _materialize_roster_for_date does not re-create the row. The dog
            # is still attending this day (it surfaces in unassigned_dogs) —
            # this used to set REMOVED, which reads as "not coming today" and
            # made the dog vanish from the day board entirely.
            assignment.status = 'UNASSIGNED'
            assignment.save(update_fields=['status', 'updated_at'])

        return Response(status=204)

    @action(detail=False, methods=['get'])
    def suggested_assignments(self, request):
        """Get suggested staff member for each unassigned dog based on history.
        Prioritises the most recent assignment for the same day of the week
        (e.g. last Monday's assignments are suggested for this Monday), so that
        weekly rosters repeat by default.  Falls back to the overall most
        frequent staff member for dogs with no same-weekday history.
        Returns a mapping of dog_id -> {staff_member_id, staff_member_name, source}.
        Accepts optional ?date=YYYY-MM-DD, defaults to today."""
        target_date, error = self._parse_date(request)
        if error:
            return error
        return Response(self._suggested_staff_by_dog(target_date))

    #: How far back a driver suggestion looks. Both queries below used to read
    #: every assignment ever written, on each dashboard load; two months is
    #: the recent routine, and a dog away longer than that has no "usual"
    #: driver worth guessing.
    SUGGESTION_HISTORY_WEEKS = 8

    def _suggested_staff_by_dog(self, target_date):
        """``dog_id -> {staff_member_id, staff_member_name, source}`` from the
        last ``SUGGESTION_HISTORY_WEEKS`` of the board — behind both
        ``suggested_assignments`` and ``auto_assign``. Only people who are
        still staff are suggested."""
        from datetime import timedelta
        from django.db.models import Count
        from django.db.models.functions import ExtractIsoWeekDay

        day_number = target_date.isoweekday()  # Monday=1 … Sunday=7
        since = target_date - timedelta(weeks=self.SUGGESTION_HISTORY_WEEKS)
        # Days nobody drove (a boarding arrival still waiting for a driver, or
        # a day whose driver has since been deleted) teach nothing — and being
        # the most recent, they would otherwise shadow the last real one.
        history = DailyDogAssignment.objects.filter(
            date__gte=since, staff_member__isnull=False, staff_member__is_staff=True,
        )
        columns = ('dog_id', 'staff_member_id', 'staff_member__username', 'staff_member__first_name')

        suggestions = {}

        def offer(entry, source):
            if entry['dog_id'] not in suggestions:
                suggestions[entry['dog_id']] = {
                    'staff_member_id': entry['staff_member_id'],
                    'staff_member_name': entry['staff_member__first_name'] or entry['staff_member__username'],
                    'source': source,
                }

        # 1) Most recent same-weekday assignment per dog.
        same_weekday_history = (
            history
            .annotate(weekday=ExtractIsoWeekDay('date'))
            .filter(weekday=day_number)
            .exclude(date=target_date)
            .order_by('dog_id', '-date')
            .values(*columns)
        )
        for entry in same_weekday_history:
            offer(entry, 'same_weekday')

        # 2) Fallback: overall most-frequent staff member for remaining dogs
        fallback_history = (
            history
            .values(*columns)
            .annotate(times=Count('id'))
            .order_by('dog_id', '-times')
        )
        for entry in fallback_history:
            offer(entry, 'frequency')

        return suggestions

    @action(detail=False, methods=['post'])
    def auto_assign(self, request):
        """Auto-assign all unassigned dogs for a date based on history.
        Prioritises the most recent same-weekday assignment so that weekly
        rosters repeat by default.  Falls back to overall most-frequent staff
        member for dogs with no same-weekday history.
        Requires can_assign_dogs permission.
        Accepts optional 'date' in body (YYYY-MM-DD), defaults to today."""
        try:
            if not request.user.profile.can_assign_dogs:
                return Response({'detail': 'You do not have permission to assign dogs.'}, status=403)
        except Exception:
            return Response({'detail': 'Permission check failed.'}, status=403)

        from django.db import transaction

        target_date = _parse_iso_date(request.data.get('date'), default=timezone.localdate())

        # Nobody attends on a CLOSED closure day. Roster materialisation
        # already stands down then, which left every regular dog looking
        # "unassigned" — and this used to book the lot onto a closed day.
        from .models import ClosureDay
        if ClosureDay.objects.filter(date=target_date, closure_type='CLOSED').exists():
            return Response({'detail': 'The daycare is closed on that date.'}, status=400)

        # Materialize the persistent weekday roster first so auto_assign only
        # needs to fill in dogs that don't already have a default staff member.
        self._materialize_roster_for_date(target_date)

        # Exactly the dogs unassigned_dogs lists for the date.
        unassigned = Dog.objects.filter(id__in=self._unassigned_dog_ids(target_date))

        suggestions = self._suggested_staff_by_dog(target_date)
        staff_by_id = {
            user.id: user for user in User.objects.filter(
                id__in={s['staff_member_id'] for s in suggestions.values()}, is_staff=True)
        }

        # Same past-day rule as assign_dogs: naming the driver of a day the
        # dog attended is fine, but a new row on a past day is new billable
        # attendance, which only a payments manager may create.
        is_past = target_date < timezone.localdate()
        may_add_past_days = _user_can_manage_payments(request.user)
        attended_dog_ids = set()
        if is_past and not may_add_past_days:
            attended_dog_ids = set(
                DailyDogAssignment.objects
                .filter(date=target_date, status='UNASSIGNED')
                .values_list('dog_id', flat=True)
            )

        created = []
        skipped = []
        for dog in unassigned:
            suggestion = suggestions.get(dog.id)
            staff = staff_by_id.get(suggestion['staff_member_id']) if suggestion else None
            if staff is None:
                skipped.append(dog.id)
                continue
            if is_past and not may_add_past_days and dog.id not in attended_dog_ids:
                skipped.append(dog.id)
                continue
            with transaction.atomic():
                assignment, was_created = DailyDogAssignment.objects.select_for_update().get_or_create(
                    dog=dog,
                    date=target_date,
                    defaults={'staff_member': staff},
                )
                if was_created:
                    created.append(assignment)
                elif assignment.status == 'UNASSIGNED':
                    # Dog was unassigned for the day — revive the row rather
                    # than silently leaving it unassigned.
                    assignment.status = 'ASSIGNED'
                    assignment.staff_member = staff
                    assignment.save(update_fields=['status', 'staff_member', 'updated_at'])
                    created.append(assignment)

        if created:
            log_activity('SCHEDULE', f'Roster {_uk(target_date)}', action='ASSIGNED', actor=request.user,
                         summary=f'Auto-assigned {len(created)} dog(s) for {_uk(target_date)}: '
                                 + ', '.join(a.dog.name for a in created))
        serializer = self.get_serializer(created, many=True)
        return Response({
            'assigned': serializer.data,
            'skipped_dog_ids': skipped,
        }, status=201)

    @action(detail=False, methods=['post'])
    def swap_staff(self, request):
        """Bulk-swap one staff member's pickups to another.

        Body:
          from_staff_id: int (required)
          to_staff_id:   int (required)
          scope:         'just_this_day' | 'this_weekday_forever' | 'all_weekdays_forever'
          date:          'YYYY-MM-DD' (required unless scope='all_weekdays_forever')

        Swap moves ALL DailyDogAssignment rows owned by the source staff in
        the target window — including rows that originated from boarding or
        ADD_DAY requests — not just rows created from the roster. PICKED_UP
        dogs move too (keeping their status), so a run can be handed to
        another driver mid-day; only DROPPED_OFF rows (dogs already returned
        home) are left untouched.

        Requires can_assign_dogs permission.
        """
        try:
            if not request.user.profile.can_assign_dogs:
                return Response({'detail': 'You do not have permission to swap staff.'}, status=403)
        except Exception:
            return Response({'detail': 'Permission check failed.'}, status=403)

        from datetime import date as date_cls

        from_staff_id = request.data.get('from_staff_id')
        to_staff_id = request.data.get('to_staff_id')
        scope = request.data.get('scope')

        if not from_staff_id or not to_staff_id:
            return Response({'detail': 'from_staff_id and to_staff_id are required'}, status=400)
        # Normalise types before comparing so a mix of int/str ids can't slip
        # past the no-op guard and "swap" a staff member with themselves (B27).
        try:
            from_staff_id = int(from_staff_id)
            to_staff_id = int(to_staff_id)
        except (TypeError, ValueError):
            return Response({'detail': 'from_staff_id and to_staff_id must be integers'}, status=400)
        if from_staff_id == to_staff_id:
            return Response({'detail': 'from_staff_id and to_staff_id must differ'}, status=400)
        if scope not in ('just_this_day', 'this_weekday_forever', 'all_weekdays_forever'):
            return Response({
                'detail': 'scope must be one of just_this_day, this_weekday_forever, all_weekdays_forever',
            }, status=400)

        from django.contrib.auth.models import User
        try:
            from_staff = User.objects.get(id=from_staff_id, is_staff=True)
        except User.DoesNotExist:
            return Response({'detail': 'from_staff not found'}, status=404)
        try:
            to_staff = User.objects.get(id=to_staff_id, is_staff=True)
        except User.DoesNotExist:
            return Response({'detail': 'to_staff not found'}, status=404)

        target_date = None
        if scope != 'all_weekdays_forever':
            date_str = request.data.get('date')
            if not date_str:
                return Response({'detail': 'date is required for this scope'}, status=400)
            target_date = _parse_iso_date(date_str)

        from django.db import transaction
        roster_updated = 0
        assignments_updated = 0
        with transaction.atomic():
            # ASSIGNED and PICKED_UP both move: after the morning run every
            # dog is PICKED_UP, and the whole point of a mid-day swap is to
            # hand those dogs to another driver. Their status carries over.
            swappable = ('ASSIGNED', 'PICKED_UP')
            if scope == 'just_this_day':
                assignments_updated = DailyDogAssignment.objects.filter(
                    staff_member=from_staff,
                    date=target_date,
                    status__in=swappable,
                ).update(staff_member=to_staff)
            elif scope == 'this_weekday_forever':
                weekday = target_date.isoweekday()
                roster_updated = DogWeekdayPickup.objects.filter(
                    staff_member=from_staff,
                    weekday=weekday,
                ).update(staff_member=to_staff)
                assignments_updated = DailyDogAssignment.objects.filter(
                    staff_member=from_staff,
                    date__gte=target_date,
                    date__iso_week_day=weekday,
                    status__in=swappable,
                ).update(staff_member=to_staff)
            else:  # all_weekdays_forever
                roster_updated = DogWeekdayPickup.objects.filter(
                    staff_member=from_staff,
                ).update(staff_member=to_staff)
                assignments_updated = DailyDogAssignment.objects.filter(
                    staff_member=from_staff,
                    date__gte=timezone.localdate(),
                    status__in=swappable,
                ).update(staff_member=to_staff)

        when = {
            'just_this_day': f'for {_uk(target_date)}',
            'this_weekday_forever': f'every {_WEEKDAY_NAMES[target_date.weekday()]} from {_uk(target_date)}' if target_date else '',
            'all_weekdays_forever': 'for every day from now on',
        }[scope]
        log_activity('SCHEDULE', person(from_staff), action='ASSIGNED', actor=request.user,
                     summary=f"Handed {person(from_staff)}'s dogs to {person(to_staff)} {when} "
                             f'({assignments_updated} assignment(s))')
        return Response({
            'roster_rows_updated': roster_updated,
            'assignment_rows_updated': assignments_updated,
        })

    @action(detail=False, methods=['get'])
    def weekday_roster(self, request):
        """Return the persistent DogWeekdayPickup roster.

        Optional filters: ?weekday=<1-7>, ?staff_member_id=<id>.
        Used by the mobile swap-staff dialog to preview which dogs are affected.
        """
        qs = DogWeekdayPickup.objects.select_related('dog', 'staff_member').all()
        weekday = request.query_params.get('weekday')
        if weekday:
            try:
                qs = qs.filter(weekday=int(weekday))
            except ValueError:
                return Response({'detail': 'Invalid weekday'}, status=400)
        staff_id = request.query_params.get('staff_member_id')
        if staff_id:
            try:
                qs = qs.filter(staff_member_id=int(staff_id))
            except ValueError:
                return Response({'detail': 'Invalid staff_member_id'}, status=400)
        serializer = DogWeekdayPickupSerializer(qs, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def staff_members(self, request):
        """Get list of staff members for assignment dropdown."""
        from django.contrib.auth.models import User
        staff = User.objects.filter(is_staff=True).values(
            'id', 'username', 'first_name', 'profile__staff_color'
        )
        return Response([
            {
                'id': s['id'],
                'username': s['username'],
                'first_name': s['first_name'],
                'staff_color': s['profile__staff_color'] or '',
            }
            for s in staff
        ])

    @action(detail=False, methods=['post'])
    def reorder(self, request):
        """Persist custom sort order for assignments.

        Accepts: {"assignment_ids": [4, 7, 2, ...]}
        Sets sort_order = 0, 1, 2, ... in the given sequence.
        """
        assignment_ids = request.data.get('assignment_ids', [])
        if not isinstance(assignment_ids, list) or not assignment_ids:
            return Response({'detail': 'assignment_ids list is required.'}, status=400)
        assignment_ids = [_parse_id(a, 'assignment_ids') for a in assignment_ids]

        from django.db import transaction

        # Load the assignments so we can recover dog/staff/date for the
        # roster write-back (the payload is only ordered assignment ids).
        assignments = {
            a.id: a
            for a in DailyDogAssignment.objects.filter(
                id__in=assignment_ids
            ).select_related('dog')
        }
        ordered = [assignments[aid] for aid in assignment_ids if aid in assignments]

        with transaction.atomic():
            for position, a in enumerate(ordered):
                DailyDogAssignment.objects.filter(id=a.id).update(sort_order=position)
                # Remember this position on the persistent weekday roster so it
                # carries forward to future weeks. No-ops for dogs not on the
                # roster, or assignments reassigned to a non-roster staff member.
                DogWeekdayPickup.objects.filter(
                    dog_id=a.dog_id,
                    weekday=a.date.isoweekday(),
                    staff_member_id=a.staff_member_id,
                ).update(sort_order=position)

        return Response({'detail': 'Order saved.'})

    # ─── Route planning (api/routing.py) ─────────────────────────────────
    #
    # Suggestions only: optimise_route and plan_routes change nothing. The app
    # shows the result and saves an accepted order through reorder/, or an
    # accepted plan through apply_route_plan/.

    @staticmethod
    def _routing_error(exc):
        from .routing import RoutingNotConfigured
        status = 503 if isinstance(exc, RoutingNotConfigured) else 502
        return Response({'detail': str(exc)}, status=status)

    @staticmethod
    def _route_minutes(seconds):
        return round(seconds / 60)

    @staticmethod
    def _is_house_account(user):
        from .scheduling import HOUSE_STAFF_USERNAME
        return user is not None and HOUSE_STAFF_USERNAME in (
            (user.username or '').lower(), (user.first_name or '').lower())

    def _route_matrix(self, assignments):
        """Drive times between the base and every located dog in the day's
        ``assignments`` — at an alternative address when one is chosen for the
        day (``DailyDogAssignment.location``). Returns ``(matrix, stop_of)`` —
        ``stop_of`` maps dog id to its matrix index (the base is 0); unlocated
        dogs are left out."""
        from .routing import base_location, drive_times, point_of
        points = [base_location()]
        index_of_point = {points[0]: 0}
        stop_of = {}
        for assignment in assignments:
            point = point_of(*assignment.location)
            if point is None:
                continue
            if point not in index_of_point:
                index_of_point[point] = len(points)
                points.append(point)
            stop_of[assignment.dog_id] = index_of_point[point]
        return drive_times(points), stop_of

    @staticmethod
    def _current_run_seconds(assignments, stop_of, matrix):
        """The run as the list stands now, in its saved order."""
        from .routing import tour_seconds
        order = []
        for a in sorted(assignments, key=lambda a: (a.sort_order, a.dog.name)):
            stop = stop_of.get(a.dog_id)
            if stop is not None and stop not in order:
                order.append(stop)
        return tour_seconds(order, matrix)

    @action(detail=False, methods=['get'])
    def route_planning_status(self, request):
        """Whether Optimise route / Plan Routes are available, so the app can
        hide them on a server without an OpenRouteService key."""
        from .routing import is_configured
        return Response({'enabled': is_configured()})

    @action(detail=False, methods=['post'])
    def optimise_route(self, request):
        """Suggest the quickest order for one driver's dogs on a date, from
        and back to the daycare base. Saves nothing.

        ``?date=`` (default today); body ``staff_member_id`` (default the
        caller). Anyone may optimise their own list; another
        driver's needs ``can_assign_dogs``. Only dogs staff drive on at least
        one leg are routed — the same rows the app lets you drag.

        Returns ``assignment_ids`` in the suggested order (dogs with no
        location last, in their current order), ``current_minutes`` and
        ``optimised_minutes`` for the run, and ``unlocated`` dog names.
        """
        from .routing import RoutingError, best_order
        target_date, error = self._parse_date(request)
        if error:
            return error
        staff_id = request.data.get('staff_member_id') or request.user.id
        try:
            staff_id = int(staff_id)
        except (TypeError, ValueError):
            return Response({'detail': 'staff_member_id must be an integer.'}, status=400)
        if staff_id != request.user.id and not getattr(request.user.profile, 'can_assign_dogs', False):
            return Response({'detail': "You do not have permission to change another driver's route."}, status=403)

        rows = [
            a for a in DailyDogAssignment.objects.filter(date=target_date, staff_member_id=staff_id)
            .exclude(status__in=('REMOVED', 'UNASSIGNED'))
            .select_related('dog', 'pickup_address', 'dropoff_address')
            if a.needs_staff_pickup or a.needs_staff_dropoff
        ]
        if len(rows) < 2:
            return Response({'detail': 'There need to be at least two dogs on the run to optimise it.'}, status=400)
        try:
            matrix, stop_of = self._route_matrix(rows)
        except RoutingError as exc:
            return self._routing_error(exc)

        order, seconds = best_order({stop_of[a.dog_id] for a in rows if a.dog_id in stop_of}, matrix)
        position = {stop: n for n, stop in enumerate(order)}
        current = sorted(rows, key=lambda a: (a.sort_order, a.dog.name))
        suggested = sorted(
            current,
            key=lambda a: (a.dog_id not in stop_of, position.get(stop_of.get(a.dog_id), 0), current.index(a)),
        )
        return Response({
            'staff_member_id': staff_id,
            'date': target_date.isoformat(),
            'assignment_ids': [a.id for a in suggested],
            'dogs': [
                {'assignment_id': a.id, 'dog_id': a.dog_id, 'name': a.dog.name, 'located': a.dog_id in stop_of}
                for a in suggested
            ],
            'current_minutes': self._route_minutes(self._current_run_seconds(rows, stop_of, matrix)),
            'optimised_minutes': self._route_minutes(seconds),
            'unlocated': [a.dog.name for a in suggested if a.dog_id not in stop_of],
        })

    def _route_plan_day(self, target_date):
        """The day as Plan Routes sees it: ``(rows, waiting)`` — the day's
        assignment rows that staff drive on at least one leg (house account
        and REMOVED left out), and the dogs coming in that have no row yet,
        as unsaved rows so the same pickup/drop-off rules apply."""
        self._materialize_roster_for_date(target_date)
        rows = [
            a for a in DailyDogAssignment.objects.filter(date=target_date)
            .exclude(status='REMOVED').select_related('dog', 'staff_member', 'pickup_address', 'dropoff_address')
            if not self._is_house_account(a.staff_member)
            and (a.needs_staff_pickup or a.needs_staff_dropoff)
        ]
        from .scheduling import ScheduleIndex
        scheduled = Dog.objects.filter(
            id__in=ScheduleIndex(target_date, target_date).attending_dog_ids(target_date))
        has_row = DailyDogAssignment.objects.filter(date=target_date).values_list('dog_id', flat=True)
        waiting = [
            a for a in (DailyDogAssignment(dog=dog, date=target_date, status='UNASSIGNED')
                        for dog in scheduled.exclude(id__in=has_row))
            if a.needs_staff_pickup or a.needs_staff_dropoff
        ]
        return rows, waiting

    @staticmethod
    def _negative_groups(dog_ids):
        """Sets of dog ids that mustn't all share a van: every negative
        compatibility note (pair or group) whose dogs are all in ``dog_ids``."""
        from .models import DogNote
        dog_ids = set(dog_ids)
        notes = (
            DogNote.objects.filter(note_type='COMPATIBILITY', is_positive=False)
            .exclude(related_dog=None)
            .filter(dog_id__in=dog_ids, related_dog_id__in=dog_ids)
            .prefetch_related('extra_dogs')
        )
        groups = []
        for note in notes:
            ids = set(note.group_dog_ids())
            if ids <= dog_ids and ids not in groups:
                groups.append(ids)
        return groups

    @action(detail=False, methods=['get'])
    def route_plan_drivers(self, request):
        """Who Plan Routes can share the day between, for the app's driver
        picker: every active staff member, with their usual vehicle and its
        capacity, how many dogs they have on the day, and ``selected`` — due
        in that day (``working_staff_for_date``) or already holding dogs.
        Needs ``can_assign_dogs``. ``?date=`` as usual."""
        if not getattr(request.user.profile, 'can_assign_dogs', False):
            return Response({'detail': 'You do not have permission to assign dogs.'}, status=403)
        from .models import Vehicle
        from .scheduling import working_staff_for_date
        target_date, error = self._parse_date(request)
        if error:
            return error
        rows, _ = self._route_plan_day(target_date)
        holding = {}
        for a in rows:
            if a.staff_member_id and a.status != 'UNASSIGNED':
                holding[a.staff_member_id] = holding.get(a.staff_member_id, 0) + 1
        working = {u.id for u in working_staff_for_date(target_date)}
        vehicles = {}
        for v in Vehicle.objects.filter(usual_driver__isnull=False).exclude(status='OFF_ROAD').order_by('name'):
            vehicles.setdefault(v.usual_driver_id, v)
        staff = [
            u for u in User.objects.filter(is_staff=True, is_active=True).order_by('first_name', 'username')
            if not self._is_house_account(u)
        ]
        return Response([
            {
                'staff_member_id': u.id,
                'name': u.first_name or u.username,
                'vehicle_id': vehicles[u.id].id if u.id in vehicles else None,
                'vehicle_name': vehicles[u.id].name if u.id in vehicles else None,
                'capacity': vehicles[u.id].dog_capacity if u.id in vehicles else None,
                'dogs_now': holding.get(u.id, 0),
                'working': u.id in working,
                'selected': u.id in working or u.id in holding,
            }
            for u in staff
        ])

    @action(detail=False, methods=['post'])
    def plan_routes(self, request):
        """Suggest how to share the day's dogs between drivers, and the order
        of each run. Saves nothing.

        ``?date=``; body ``drivers`` — ``[{staff_member_id, capacity}]``
        (capacity null = no limit), normally from ``route_plan_drivers``.
        Every dog staff drive on the day is planned, including ones still
        waiting for a driver. A dog stays with its current driver unless
        moving it saves real driving (``routing.MOVE_PENALTY_SECONDS``);
        dogs already collected or returned, and dogs with no location, stay
        where they are. Dogs on a negative compatibility note are kept out of
        one van where that's possible. Every driver sent gets dogs, and one
        with none on the board an even share (``routing._minimum_dogs``), van
        size permitting. Needs ``can_assign_dogs``.
        """
        if not getattr(request.user.profile, 'can_assign_dogs', False):
            return Response({'detail': 'You do not have permission to assign dogs.'}, status=403)
        from .routing import PlanDog, PlanDriver, RoutingError, plan_routes
        target_date, error = self._parse_date(request)
        if error:
            return error

        raw = request.data.get('drivers')
        if not isinstance(raw, list) or not raw:
            return Response({'detail': 'drivers must be a non-empty list.'}, status=400)
        drivers = []
        try:
            for entry in raw:
                capacity = entry.get('capacity')
                capacity = int(capacity) if capacity not in (None, '') else None
                if capacity is not None and capacity < 1:
                    raise ValueError
                drivers.append(PlanDriver(int(entry['staff_member_id']), capacity))
        except (AttributeError, KeyError, TypeError, ValueError):
            return Response({'detail': 'Each driver needs a staff_member_id and a positive capacity or null.'}, status=400)
        if len({d.staff_id for d in drivers}) != len(drivers):
            return Response({'detail': 'A driver is listed twice.'}, status=400)
        names = {
            u.id: u.first_name or u.username
            for u in User.objects.filter(id__in=[d.staff_id for d in drivers], is_staff=True)
        }
        if len(names) != len(drivers):
            return Response({'detail': 'Staff member not found.'}, status=404)

        rows, waiting = self._route_plan_day(target_date)
        everyone = rows + waiting
        if not everyone:
            return Response({'detail': 'No dogs need driving on this day.'}, status=400)
        try:
            matrix, stop_of = self._route_matrix(everyone)
        except RoutingError as exc:
            return self._routing_error(exc)

        def current_driver(a):
            return a.staff_member_id if a.status != 'UNASSIGNED' else None

        plan_dogs = [
            PlanDog(
                assignment_id=a.dog_id,  # keyed by dog: waiting dogs have no row yet
                dog_id=a.dog_id,
                current_staff_id=current_driver(a),
                stop=stop_of.get(a.dog_id),
                pickup=a.needs_staff_pickup,
                dropoff=a.needs_staff_dropoff,
                pinned=a.status in ('PICKED_UP', 'DROPPED_OFF'),
            )
            for a in everyone
        ]
        plan = plan_routes(
            plan_dogs, drivers, matrix,
            conflicts=self._negative_groups(a.dog_id for a in everyone),
        )

        by_dog = {a.dog_id: a for a in everyone}
        staff_names = {a.staff_member_id: a.staff_member.first_name or a.staff_member.username
                       for a in rows if a.staff_member is not None}
        staff_names.update(names)
        routes = []
        for route in plan.routes:
            current_rows = [a for a in rows if current_driver(a) == route.staff_id]
            dogs = []
            for dog_id in route.assignment_ids:
                a = by_dog[dog_id]
                previous = current_driver(a)
                dogs.append({
                    'dog_id': dog_id,
                    'assignment_id': a.id,
                    'name': a.dog.name,
                    'located': dog_id in stop_of,
                    'pinned': a.status in ('PICKED_UP', 'DROPPED_OFF'),
                    'moved': previous != route.staff_id,
                    'from_staff_member_id': previous,
                    'from_staff_member_name': staff_names.get(previous) if previous else None,
                })
            routes.append({
                'staff_member_id': route.staff_id,
                'staff_member_name': names[route.staff_id],
                'capacity': route.capacity,
                'load': route.load,
                'minutes': self._route_minutes(route.seconds),
                'current_minutes': self._route_minutes(self._current_run_seconds(current_rows, stop_of, matrix)),
                'dogs': dogs,
            })
        return Response({
            'date': target_date.isoformat(),
            'routes': routes,
            'unplaced': [
                {'dog_id': dog_id, 'name': by_dog[dog_id].dog.name,
                 'reason': 'No location on file' if dog_id not in stop_of
                 else 'With a driver who is not on this plan'}
                for dog_id in plan.unplaced
            ],
            'conflicts': [sorted(by_dog[i].dog.name for i in group) for group in plan.conflicts],
            'over_capacity': [names[s] for s in plan.over_capacity],
            # The solver stopped at its time budget: the plan is complete
            # and usable, just not searched as far as it could have been.
            'timed_out': bool(getattr(plan, 'timed_out', False)),
        })

    @action(detail=False, methods=['post'])
    def apply_route_plan(self, request):
        """Put an accepted Plan Routes suggestion on the board.

        ``?date=``; body ``routes`` — ``[{staff_member_id, dog_ids}]`` with
        each run's dogs in visiting order. For this day only: each dog is
        moved to its driver as ``reassign`` would with ``just_this_day`` (a
        dog still waiting for a driver gets one), and the run's order is
        saved. The weekly roster is untouched. Dogs already collected or
        returned keep their driver. All in one transaction. Needs
        ``can_assign_dogs``.
        """
        if not getattr(request.user.profile, 'can_assign_dogs', False):
            return Response({'detail': 'You do not have permission to assign dogs.'}, status=403)
        target_date, error = self._parse_date(request)
        if error:
            return error
        routes = request.data.get('routes')
        if not isinstance(routes, list) or not routes:
            return Response({'detail': 'routes must be a non-empty list.'}, status=400)
        try:
            parsed = [(int(r['staff_member_id']), [int(d) for d in r['dog_ids']]) for r in routes]
        except (KeyError, TypeError, ValueError):
            return Response({'detail': 'Each route needs a staff_member_id and a list of dog_ids.'}, status=400)
        all_dogs = [d for _, dogs in parsed for d in dogs]
        if len(set(all_dogs)) != len(all_dogs):
            return Response({'detail': 'A dog is on more than one route.'}, status=400)
        staff = {u.id: u for u in User.objects.filter(id__in=[s for s, _ in parsed], is_staff=True)}
        if len(staff) != len({s for s, _ in parsed}):
            return Response({'detail': 'Staff member not found.'}, status=404)
        dogs = {d.id: d for d in Dog.objects.filter(id__in=all_dogs)}
        if len(dogs) != len(all_dogs):
            return Response({'detail': 'Dog not found.'}, status=404)

        from django.db import transaction
        moved, skipped = 0, []
        with transaction.atomic():
            existing = {
                # of=('self',): PostgreSQL won't lock the nullable side of the
                # staff_member outer join, and only the rows need locking.
                a.dog_id: a for a in DailyDogAssignment.objects.select_for_update(of=('self',))
                .filter(date=target_date, dog_id__in=all_dogs).select_related('dog', 'staff_member')
            }
            for staff_id, dog_ids in parsed:
                driver = staff[staff_id]
                for position, dog_id in enumerate(dog_ids):
                    a = existing.get(dog_id)
                    if a is None:
                        a = DailyDogAssignment.objects.create(
                            dog=dogs[dog_id], date=target_date, staff_member=driver,
                            status='ASSIGNED', sort_order=position)
                        _log_assignment(a, request.user,
                                        f'Assigned {a.dog.name} to {person(driver)} for {_uk(target_date)} (route plan)')
                        moved += 1
                        continue
                    if a.status == 'REMOVED':
                        skipped.append({'dog_id': dog_id, 'dog': a.dog.name, 'reason': 'Not coming in that day'})
                        continue
                    if a.status in ('PICKED_UP', 'DROPPED_OFF') and a.staff_member_id != staff_id:
                        skipped.append({'dog_id': dog_id, 'dog': a.dog.name, 'reason': 'Already on the move'})
                        continue
                    if a.status == 'UNASSIGNED' or a.staff_member_id != staff_id:
                        previous = a.staff_member if a.status != 'UNASSIGNED' else None
                        a.status = 'ASSIGNED' if a.status == 'UNASSIGNED' else a.status
                        self._reassign_assignment(a, driver, 'just_this_day', request.user)
                        self._log_reassign(a, previous, driver, 'just_this_day')
                        moved += 1
                    DailyDogAssignment.objects.filter(id=a.id).update(sort_order=position)
            log_activity('SCHEDULE', 'Route plan', action='ASSIGNED', actor=request.user,
                         summary=f'Applied a route plan for {_uk(target_date)} across '
                                 f'{len(parsed)} driver{"s" if len(parsed) != 1 else ""}: '
                                 f'{moved} dog{"s" if moved != 1 else ""} moved')
        return Response({'moved': moved, 'skipped': skipped})

    @action(detail=False, methods=['post'])
    def send_traffic_alert(self, request):
        """Send a traffic delay notification to owners on the requesting staff member's route."""
        alert_type = request.data.get('alert_type')
        if alert_type not in ('pickup', 'dropoff'):
            return Response({'detail': 'alert_type must be "pickup" or "dropoff"'}, status=400)

        target_date, error = self._parse_date(request)
        if error:
            return error

        detail_text = request.data.get('detail', '')
        dog_ids = request.data.get('dog_ids')
        from .notifications import send_traffic_alert
        send_traffic_alert(alert_type, target_date, staff_member=request.user, detail=detail_text, dog_ids=dog_ids)
        log_activity('COMMS', 'Traffic alert', action='MESSAGE', actor=request.user,
                     summary=f'Sent a {alert_type} traffic alert to owners on their route for {_uk(target_date)}'
                             + (f': {detail_text}' if detail_text else ''))
        return Response({'detail': 'Traffic alert sent successfully.'})


class SupportQueryViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    # A thread changes only through its actions (add_message, mark_read,
    # resolve, reopen). The generic PUT/PATCH/DELETE routes were live and
    # unguarded: an owner could delete a thread with the staff replies in it,
    # and any staff member could delete or retitle any client's thread, none
    # of it logged. The app has never called them.
    http_method_names = ['get', 'post', 'head', 'options']

    def get_serializer_class(self):
        from .serializers import SupportQuerySerializer, SupportQueryListSerializer
        if self.action == 'list':
            return SupportQueryListSerializer
        return SupportQuerySerializer

    def get_queryset(self):
        from django.db.models import Count, Max
        from .models import SupportQuery
        if self.action == 'list':
            # The list shows a count and the time of the last message, so ask
            # the database for those two numbers rather than loading every
            # message of every thread (and, for staff, every owner's dogs,
            # which the list never reads).
            queryset = SupportQuery.objects.select_related('owner').annotate(
                message_total=Count('messages'), last_message=Max('messages__created_at'))
            if self.request.user.is_staff:
                return queryset
            return queryset.filter(owner=self.request.user)
        queryset = SupportQuery.objects.prefetch_related('messages')
        if self.request.user.is_staff:
            # The detail serializer lists the owner's dogs for staff.
            return queryset.select_related('owner').prefetch_related('owner__dogs', 'owner__additional_dogs')
        return queryset.filter(owner=self.request.user)

    def perform_create(self, serializer):
        # Staff can create queries on behalf of an owner
        if self.request.user.is_staff and 'owner_id' in self.request.data:
            from django.contrib.auth.models import User
            try:
                owner = User.objects.get(id=self.request.data['owner_id'])
            except (User.DoesNotExist, ValueError, TypeError):
                from rest_framework.exceptions import ValidationError
                raise ValidationError({'owner_id': 'User not found'})
            query = serializer.save(owner=owner)
        else:
            query = serializer.save(owner=self.request.user)

        # Create initial message if provided
        initial_message = self.request.data.get('initial_message')
        if initial_message:
            from .models import SupportMessage
            SupportMessage.objects.create(
                query=query, sender=self.request.user, text=initial_message
            )

        # A new query from an owner is unread for staff
        if not self.request.user.is_staff:
            query.staff_has_unread = True
            query.save()
            try:
                from .notifications import notify_new_support_query
                notify_new_support_query(query)
            except Exception as e:
                print(f"Failed to send new query notification: {e}")
            summary = f"Sent a new Contact Staff message: '{query.subject}'"
        else:
            summary = f"Opened a Contact Staff thread for {person(query.owner)}: '{query.subject}'"
        log_activity('COMMS', person(query.owner), action='MESSAGE', actor=self.request.user, summary=summary)

    @action(detail=True, methods=['post'])
    def add_message(self, request, pk=None):
        """Add a message to a query thread."""
        from .models import SupportMessage, SupportQuery
        from .serializers import SupportQuerySerializer

        query = self.get_object()
        text = request.data.get('text')
        if not text:
            return Response({'detail': 'Text is required'}, status=400)

        user = request.user
        if user != query.owner:
            if not user.is_staff:
                return Response({'detail': 'You do not have permission to reply.'}, status=403)
            if not hasattr(user, 'profile') or not user.profile.can_reply_queries:
                return Response({'detail': 'You do not have permission to reply to queries.'}, status=403)

        SupportMessage.objects.create(query=query, sender=user, text=text)
        # Mark unread for the owner when staff replies, clear when owner replies
        # (and vice versa for the staff-side unread flag)
        if user.is_staff:
            query.has_unread_reply = True
            query.staff_has_unread = False
        else:
            query.has_unread_reply = False
            query.staff_has_unread = True
            # The staff badge counts OPEN threads awaiting a reply. A client
            # writing on a resolved thread is asking again, so it reopens —
            # otherwise the message was pushed once and then sat on no count.
            if query.status == 'RESOLVED':
                query.status = 'OPEN'
                query.resolved_by = None
                query.resolved_at = None
                log_activity('COMMS', person(query.owner), action='STATUS', actor=user,
                             summary=f"Reopened '{query.subject}' by sending a new message")
        query.save()  # Update updated_at timestamp
        try:
            from .notifications import notify_support_message
            notify_support_message(query, user)
        except Exception as e:
            print(f"Failed to send support message notification: {e}")
        log_activity(
            'COMMS', person(query.owner), action='MESSAGE', actor=user,
            summary=(f"Replied to {person(query.owner)}: '{query.subject}'" if user.is_staff
                     else f"Sent a message on '{query.subject}'"),
        )
        # Refresh from DB to clear prefetch cache and include the new message
        query.refresh_from_db()
        query = SupportQuery.objects.prefetch_related('messages').get(pk=query.pk)
        return Response(SupportQuerySerializer(query, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def mark_read(self, request, pk=None):
        """Mark a query as read by the owner.

        Staff opening a thread deliberately changes nothing: the Contact
        Staff badge counts threads awaiting a reply, and only a reply or a
        resolve clears it — otherwise a message opened, glanced at and
        closed would vanish from everyone's count and go unanswered.
        """
        from .serializers import SupportQuerySerializer
        query = self.get_object()
        if request.user == query.owner:
            query.has_unread_reply = False
            query.save()
        return Response(SupportQuerySerializer(query, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def resolve(self, request, pk=None):
        """Mark a query as resolved."""
        from .serializers import SupportQuerySerializer

        if not request.user.is_staff:
            return Response({'detail': 'Only staff can resolve queries.'}, status=403)

        query = self.get_object()
        from django.utils import timezone
        query.status = 'RESOLVED'
        query.resolved_by = request.user
        query.resolved_at = timezone.now()
        query.save()
        log_activity('COMMS', person(query.owner), action='STATUS', actor=request.user,
                     summary=f"Resolved {person(query.owner)}'s message '{query.subject}'")

        from .notifications import send_push_notification
        staff_name = request.user.first_name or request.user.username
        # Typed 'support_query_reply' (not a bespoke 'resolved' type) so tapping
        # the notification deep-links to the owner's queries screen in the app.
        send_push_notification(query.owner, "Query Resolved",
            f"Your query '{query.subject}' has been resolved by {staff_name}.",
            {'type': 'support_query_reply', 'id': str(query.id), 'click_action': 'FLUTTER_NOTIFICATION_CLICK'})

        return Response(SupportQuerySerializer(query, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def reopen(self, request, pk=None):
        """Reopen a resolved query."""
        from .serializers import SupportQuerySerializer

        query = self.get_object()
        if request.user != query.owner and not request.user.is_staff:
            return Response({'detail': 'You do not have permission to reopen this query.'}, status=403)

        query.status = 'OPEN'
        query.resolved_by = None
        query.resolved_at = None
        query.save()
        log_activity('COMMS', person(query.owner), action='STATUS', actor=request.user,
                     summary=f"Reopened {person(query.owner)}'s message '{query.subject}'")
        return Response(SupportQuerySerializer(query, context={'request': request}).data)

    @action(detail=False, methods=['get'])
    def unresolved_count(self, request):
        """Get count of queries with unread replies for badge display."""
        from .models import SupportQuery
        if request.user.is_staff:
            count = SupportQuery.objects.filter(status='OPEN', staff_has_unread=True).count()
        else:
            count = SupportQuery.objects.filter(owner=request.user, has_unread_reply=True).count()
        return Response({'count': count})


class ClosureDayViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    activity_category = 'SCHEDULE'
    activity_noun = 'closure on'
    activity_fields = {'closure_type': 'Type', 'reason': 'Reason', 'capacity_override': 'Capacity'}

    def activity_subject(self, obj):
        return _uk(obj.date)

    def get_queryset(self):
        from .models import ClosureDay
        queryset = ClosureDay.objects.all()
        # Optional date range filtering
        from_date = _date_param(self.request.query_params, 'from_date')
        to_date = _date_param(self.request.query_params, 'to_date')
        if from_date:
            queryset = queryset.filter(date__gte=from_date)
        if to_date:
            queryset = queryset.filter(date__lte=to_date)
        return queryset

    def get_serializer_class(self):
        from .serializers import ClosureDaySerializer
        return ClosureDaySerializer

    def get_permissions(self):
        if self.action in ('create', 'update', 'partial_update', 'destroy'):
            return [IsAdminUser()]
        return [IsAuthenticated()]

    def perform_create(self, serializer):
        closure = serializer.save(created_by=self.request.user)
        self.log_created(closure, f'Marked {_uk(closure.date)} as {closure.get_closure_type_display().lower()}'
                                  + (f': {closure.reason}' if closure.reason else ''))

    def perform_destroy(self, instance):
        target_date = instance.date
        self.log_deleted(instance, f'Removed the closure on {_uk(target_date)}')
        instance.delete()
        # Lifting a closure can free spots (or the whole day) — let the
        # waitlist know.
        try:
            from .scheduling import process_waitlist_for_date
            process_waitlist_for_date(target_date)
        except Exception as e:
            print(f"Failed to process waitlist: {e}")


class DogAddressViewSet(viewsets.ModelViewSet):
    """A dog's alternative pickup / drop-off addresses (``DogAddress``), up to
    ``DogAddress.MAX_PER_DOG`` on top of ``Dog.address``, which stays the
    default. Owners and co-owners manage their own dogs' (``?dog=<id>``);
    staff manage any. Nothing uses one until staff choose it for a leg of a
    day through ``daily-assignments/<id>/transport/``, so owners write here
    directly rather than through dog-profile-changes. An address still chosen
    for today or a later day can't be deleted.
    """
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        from .serializers import DogAddressSerializer
        return DogAddressSerializer

    def get_queryset(self):
        from .models import DogAddress
        base = DogAddress.objects.select_related('dog')
        dog_id = _int_param(self.request.query_params, 'dog')
        if dog_id:
            base = base.filter(dog_id=dog_id)
        if self.request.user.is_staff:
            return base
        return base.filter(
            Q(dog__owner=self.request.user) | Q(dog__additional_owners=self.request.user)
        ).distinct()

    @staticmethod
    def _geocode(address):
        # Best effort, like DogViewSet._maybe_geocode: a save is never lost to
        # the lookup, the map just pins the dog at base until it succeeds.
        try:
            from .geocoding import geocode_dog_address
            geocode_dog_address(address)
        except Exception as e:
            print(f"Geocoding failed for dog address {getattr(address, 'id', '?')}: {e}")

    def perform_create(self, serializer):
        address = serializer.save(created_by=self.request.user)
        self._geocode(address)
        log_change(address.dog, action='UPDATED', actor=self.request.user,
                   summary=f'Added alternative address: {address.display_name}')

    def perform_update(self, serializer):
        fields = {'label': 'Label', 'address': 'Address', 'postcode': 'Postcode',
                  'access_instructions': 'Pickup instructions'}
        before = snapshot_fields(serializer.instance, fields)
        address = serializer.save()
        self._geocode(address)
        changes = diff_fields(before, snapshot_fields(address, fields), fields)
        if changes:
            log_change(address.dog, action='UPDATED', actor=self.request.user, changes=changes,
                       summary=f'Updated alternative address: {address.display_name}')

    def destroy(self, request, *args, **kwargs):
        address = self.get_object()
        in_use = (
            DailyDogAssignment.objects
            .filter(Q(pickup_address=address) | Q(dropoff_address=address),
                    date__gte=timezone.localdate())
            .exclude(status='REMOVED')
            .order_by('date')
            .values_list('date', flat=True)
            .first()
        )
        if in_use is not None:
            return Response(
                {'detail': f'This address is booked for {_uk(in_use)}. '
                           'Change that day back to the usual address first.'},
                status=400)
        dog, name = address.dog, address.display_name
        address.delete()
        log_change(dog, action='UPDATED', actor=request.user,
                   summary=f'Removed alternative address: {name}')
        return Response(status=204)


class VaccinationRecordViewSet(viewsets.ModelViewSet):
    """Vaccination records for dogs. Staff write; owners read their dogs'.

    Filter with ?dog=<id>. Expiry reminders are sent by the daily
    send_vaccination_reminders management command.
    """
    permission_classes = [IsAuthenticated]
    pagination_class = OptInPagination

    def get_serializer_class(self):
        from .serializers import VaccinationRecordSerializer
        return VaccinationRecordSerializer

    def get_permissions(self):
        if self.action in ('create', 'update', 'partial_update', 'destroy'):
            return [IsAdminUser()]
        return [IsAuthenticated()]

    def get_queryset(self):
        from .models import VaccinationRecord
        from django.db.models import Q
        base = VaccinationRecord.objects.select_related('dog', 'created_by')
        dog_id = _int_param(self.request.query_params, 'dog')
        if dog_id:
            base = base.filter(dog_id=dog_id)
        if self.request.user.is_staff:
            return base
        return base.filter(
            Q(dog__owner=self.request.user) | Q(dog__additional_owners=self.request.user)
        ).distinct()

    # Recording a vaccination moves Dog.last_vaccination_date through a
    # queryset update (sync_dog_last_vaccination), which the Dog save signals
    # never see — so each write here logs itself, diffing the dog around it.
    def _log(self, dog, before, summary):
        dog.refresh_from_db()
        log_change(
            dog,
            action='VACCINATION',
            actor=self.request.user,
            summary=summary,
            changes=dog_diff(before, dog_snapshot(dog)),
        )

    @staticmethod
    def _describe(record):
        return f'{record.name} (given {record.date_administered:%d/%m/%Y}, expires {record.expiry_date:%d/%m/%Y})'

    def perform_create(self, serializer):
        dog = serializer.validated_data['dog']
        before = dog_snapshot(dog)
        instance = serializer.save(created_by=self.request.user)
        self._log(dog, before, f'Added vaccination: {self._describe(instance)}')

    def perform_update(self, serializer):
        old_expiry = serializer.instance.expiry_date
        dog = serializer.instance.dog
        before = dog_snapshot(dog)
        instance = serializer.save()
        if instance.expiry_date != old_expiry:
            # Renewal recorded — re-arm the reminder flags.
            instance.reminder_30_sent = False
            instance.reminder_7_sent = False
            instance.expired_notice_sent = False
            instance.save(update_fields=['reminder_30_sent', 'reminder_7_sent', 'expired_notice_sent'])
        self._log(dog, before, f'Updated vaccination: {self._describe(instance)}')

    def perform_destroy(self, instance):
        dog = instance.dog
        before = dog_snapshot(dog)
        summary = f'Removed vaccination: {self._describe(instance)}'
        instance.delete()
        self._log(dog, before, summary)


class VaccinationCertificateViewSet(mixins.CreateModelMixin, mixins.ListModelMixin,
                                    mixins.RetrieveModelMixin, mixins.DestroyModelMixin,
                                    viewsets.GenericViewSet):
    """Vaccination certificates: the vet's paperwork behind a dog's vaccination date.

    Filter with ?dog=<id>. Owners, co-owners and staff can list, fetch and
    download a dog's certificates and add new ones; a certificate can be
    removed by whoever uploaded it or by staff. There is no update — a
    certificate is replaced, not edited.

    The files are not under MEDIA_ROOT and have no URL. ``download`` is the
    only way to the bytes, and it runs through the same scoped queryset as
    everything else here. api/certificates.py explains why.
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]
    pagination_class = OptInPagination
    throttle_scope = 'certificate_upload'

    def get_serializer_class(self):
        from .serializers import VaccinationCertificateSerializer
        return VaccinationCertificateSerializer

    def get_throttles(self):
        # Uploads only. Reads keep the project default (anon throttling,
        # which never touches an authenticated caller).
        if self.action == 'create':
            from rest_framework.throttling import ScopedRateThrottle
            return [ScopedRateThrottle()]
        return super().get_throttles()

    def get_queryset(self):
        from .models import VaccinationCertificate
        from django.db.models import Q
        base = VaccinationCertificate.objects.select_related('dog', 'uploaded_by')
        dog_id = _int_param(self.request.query_params, 'dog')
        if dog_id:
            base = base.filter(dog_id=dog_id)
        if self.request.user.is_staff:
            return base
        return base.filter(
            Q(dog__owner=self.request.user) | Q(dog__additional_owners=self.request.user)
        ).distinct()

    def perform_create(self, serializer):
        from .certificates import MAX_CERTIFICATES_PER_DOG
        dog = serializer.validated_data['dog']
        # `dog` is any dog by primary key at this point; get_queryset only
        # scopes reads. Without this an owner could file paperwork against a
        # stranger's dog.
        _require_dog_access(
            self.request.user, dog, "You can only add certificates for your own dogs.")
        if dog.vaccination_certificates.count() >= MAX_CERTIFICATES_PER_DOG:
            raise DRFValidationError({'file': [
                f'{dog.name} already has {MAX_CERTIFICATES_PER_DOG} certificates on file. '
                'Remove an old one first.'
            ]})
        certificate = serializer.save(uploaded_by=self.request.user)
        log_change(dog, action='VACCINATION', actor=self.request.user,
                   summary='Uploaded a vaccination certificate')

    def perform_destroy(self, instance):
        user = self.request.user
        if not user.is_staff and instance.uploaded_by_id != user.id:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied(
                'Only staff can remove a certificate they filed. Ask us to remove it for you.')
        # The row going without the file would leave paperwork on disk with
        # nothing pointing at it — and nothing would ever sweep it up, since
        # the orphan pass (prune_feed_media) deliberately never walks
        # private-media/.
        if instance.file:
            instance.file.delete(save=False)
        log_change(instance.dog, action='VACCINATION', actor=user,
                   summary='Removed a vaccination certificate')
        instance.delete()

    @action(detail=True, methods=['get'])
    def download(self, request, pk=None):
        """Hand the bytes over, through the scoped queryset like every other read.

        Always an attachment, never inline, with nosniff and a deny-all CSP:
        the browser (or the app's HTTP client) gets a file to save or pass to
        a viewer, and nothing in it can run on this origin. The stored
        content type is the one we assigned at upload, never one echoed from
        a request.

        One gunicorn worker is held for the transfer. At 10 MB and this
        traffic that is fine; if it ever isn't, the upgrade is an internal
        redirect from Caddy, not a public URL.
        """
        from django.http import FileResponse
        from .certificates import download_filename

        certificate = self.get_object()
        try:
            handle = certificate.file.open('rb')
        except (FileNotFoundError, ValueError):
            logger.error('Vaccination certificate %s is missing its file on disk.', certificate.pk)
            return Response({'detail': 'That file is missing from the server.'}, status=404)

        response = FileResponse(
            handle,
            content_type=certificate.content_type or 'application/octet-stream',
            as_attachment=True,
            filename=download_filename(certificate),
        )
        response['X-Content-Type-Options'] = 'nosniff'
        response['Content-Security-Policy'] = "default-src 'none'; sandbox"
        response['Cache-Control'] = 'private, no-store'
        return response


class WaitlistEntryViewSet(mixins.CreateModelMixin, mixins.ListModelMixin,
                           mixins.DestroyModelMixin, viewsets.GenericViewSet):
    """Waitlist for full days. Owners join/leave for their own dogs;
    staff can list everything (filter with ?date=YYYY-MM-DD)."""
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        from .serializers import WaitlistEntrySerializer
        return WaitlistEntrySerializer

    def get_queryset(self):
        from .models import WaitlistEntry
        from django.db.models import Q
        base = WaitlistEntry.objects.select_related('dog')
        date_param = _date_param(self.request.query_params, 'date')
        if date_param:
            base = base.filter(date=date_param)
        if self.request.user.is_staff:
            return base
        return base.filter(
            Q(dog__owner=self.request.user) | Q(dog__additional_owners=self.request.user)
        ).distinct()

    def create(self, request, *args, **kwargs):
        from datetime import date as date_cls
        from .models import WaitlistEntry
        from .scheduling import ScheduleIndex

        dog_id = request.data.get('dog')
        date_str = request.data.get('date')
        if not dog_id or not date_str:
            return Response({'detail': 'dog and date are required.'}, status=400)
        try:
            target_date = date_cls.fromisoformat(str(date_str))
        except ValueError:
            return Response({'detail': 'Invalid date format. Use YYYY-MM-DD.'}, status=400)
        if target_date <= timezone.localdate():
            return Response({'detail': 'You can only join the waitlist for future dates.'}, status=400)

        try:
            dog = Dog.objects.get(id=dog_id)
        except (Dog.DoesNotExist, ValueError, TypeError):
            return Response({'detail': 'Dog not found.'}, status=404)
        is_owner = (
            dog.owner_id == request.user.id
            or dog.additional_owners.filter(id=request.user.id).exists()
        )
        if not is_owner and not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('You can only join the waitlist for your own dogs.')

        index = ScheduleIndex(target_date, target_date)
        closure = index.closure(target_date)
        if closure and closure.closure_type == 'CLOSED':
            return Response({'detail': 'The daycare is closed on that day.'}, status=400)
        if dog.id in index.attending_dog_ids(target_date):
            return Response({'detail': f'{dog.name} is already booked for that day.'}, status=400)

        entry, created = WaitlistEntry.objects.update_or_create(
            dog=dog, date=target_date,
            defaults={'requested_by': request.user, 'status': 'WAITING', 'notified_at': None},
        )
        serializer = self.get_serializer(entry)
        return Response(serializer.data, status=201 if created else 200)


class DogNoteViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAdminUser]

    def get_queryset(self):
        from django.db.models import Q
        from .models import DogNote
        queryset = (
            DogNote.objects.select_related('dog', 'related_dog', 'created_by')
            .prefetch_related('extra_dogs')
        )
        dog_id = _int_param(self.request.query_params, 'dog_id')
        if dog_id:
            # Compatibility notes describe a relationship between dogs and
            # should surface on every dog's profile they name.
            queryset = queryset.filter(
                Q(dog_id=dog_id)
                | Q(note_type='COMPATIBILITY', related_dog_id=dog_id)
                | Q(note_type='COMPATIBILITY', extra_dogs__id=dog_id)
            ).distinct()
        note_type = self.request.query_params.get('note_type')
        if note_type:
            queryset = queryset.filter(note_type=note_type)
        return queryset

    def get_serializer_class(self):
        from .serializers import DogNoteSerializer
        return DogNoteSerializer

    def perform_create(self, serializer):
        note = serializer.save(created_by=self.request.user)
        text = ' '.join(note.text.split())
        extra = list(note.extra_dogs.all())
        group = ''
        if extra:
            others = [note.related_dog.name] + [d.name for d in extra]
            group = f' (with {", ".join(others[:-1])} and {others[-1]}, not all together)'
        log_change(
            note.dog,
            action='NOTE',
            actor=self.request.user,
            summary=f'Added a {note.get_note_type_display().lower()} note{group}: {text}',
        )


class DogChangeLogViewSet(viewsets.ReadOnlyModelViewSet):
    """The activity log: who did what, and when — see ``DogChangeLog``.

    Staff-only: the diffs carry staff-written fields. ``?dog=<id>`` is one
    dog's trail (the profile's Change Log — only entries about that dog);
    no filter is the whole business's log the dashboard shows the latest
    few of, minus the categories the viewer may not read (``STAFF`` without
    ``can_manage_staff``, ``BILLING`` without ``can_manage_payments``).
    ``?limit=N`` (max 200) returns just the newest N as a bare list;
    ``?page=`` opts into the page envelope.

    Further filters, all combinable: ``?category=<CATEGORY>``,
    ``?actor=<user id>`` (or ``system`` for entries nobody signed in for),
    ``?action=<ACTION>``, and ``?from=`` / ``?to=`` as inclusive
    ``YYYY-MM-DD`` local dates. ``actors/`` lists who appears in the log,
    for the filter picker.
    """
    permission_classes = [IsAdminUser]
    pagination_class = OptInPagination

    def get_serializer_class(self):
        from .serializers import DogChangeLogSerializer
        return DogChangeLogSerializer

    def _visible(self, queryset):
        """Drop the categories this staff member may not read."""
        from .models import DogChangeLog
        user = self.request.user
        if user.is_superuser:
            return queryset
        profile = getattr(user, 'profile', None)
        hidden = [
            category for category, flag in DogChangeLog.RESTRICTED_CATEGORIES.items()
            if not (profile and getattr(profile, flag, False))
        ]
        return queryset.exclude(category__in=hidden) if hidden else queryset

    def get_queryset(self):
        from datetime import date as date_cls
        from rest_framework.exceptions import ValidationError
        from .models import DogChangeLog

        params = self.request.query_params
        queryset = self._visible(DogChangeLog.objects.select_related('dog', 'actor'))
        dog_id = _int_param(params, 'dog')
        if dog_id:
            queryset = queryset.filter(dog_id=dog_id)
        category = params.get('category')
        if category:
            queryset = queryset.filter(category=category)
        actor = params.get('actor')
        if actor == 'system':
            queryset = queryset.filter(actor__isnull=True)
        elif actor:
            queryset = queryset.filter(actor_id=_int_param(params, 'actor'))
        action_type = params.get('action')
        if action_type:
            queryset = queryset.filter(action=action_type)
        for param, lookup in (('from', 'created_at__date__gte'), ('to', 'created_at__date__lte')):
            raw = params.get(param)
            if not raw:
                continue
            try:
                queryset = queryset.filter(**{lookup: date_cls.fromisoformat(raw)})
            except ValueError:
                raise ValidationError({param: 'Use YYYY-MM-DD.'})
        return queryset

    @action(detail=False, methods=['get'])
    def actors(self, request):
        """Everyone who appears in the log, for the "changed by" filter:
        ``[{id, name}]`` by name, with ``{id: null, name: 'System'}`` last
        when unattributed entries exist."""
        from .models import DogChangeLog
        visible = self._visible(DogChangeLog.objects.all())
        rows = (
            visible.exclude(actor__isnull=True)
            .values('actor_id', 'actor_name')
            .distinct()
        )
        # An actor's snapshot name can vary over time (a rename); show one
        # row per person under their latest name.
        latest_name = {}
        for row in rows.order_by('actor_id', '-created_at'):
            latest_name.setdefault(row['actor_id'], row['actor_name'])
        people = sorted(
            ({'id': actor_id, 'name': name or 'Unknown'} for actor_id, name in latest_name.items()),
            key=lambda p: p['name'].lower(),
        )
        if visible.filter(actor__isnull=True).exists():
            people.append({'id': None, 'name': 'System'})
        return Response(people)

    def list(self, request, *args, **kwargs):
        limit = request.query_params.get('limit')
        if limit and 'page' not in request.query_params:
            try:
                limit = max(1, min(int(limit), 200))
            except ValueError:
                return Response({'detail': 'limit must be a number.'}, status=400)
            rows = self.filter_queryset(self.get_queryset())[:limit]
            return Response(self.get_serializer(rows, many=True).data)
        return super().list(request, *args, **kwargs)


class StaffAvailabilityViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    permission_classes = [IsAdminUser]
    activity_category = 'STAFF'
    activity_noun = 'availability for'
    activity_fields = {'day_of_week': 'Day', 'is_available': 'Available', 'note': 'Note'}

    def activity_subject(self, obj):
        return person(obj.staff_member)

    def _log_days(self, staff_member, rows):
        days = ', '.join(_WEEKDAY_NAMES[r.day_of_week - 1][:3] for r in sorted(rows, key=lambda r: r.day_of_week) if r.is_available)
        log_activity('STAFF', person(staff_member), action='UPDATED', actor=self.request.user,
                     summary=f"Set {person(staff_member)}'s working days to {days or 'none'}")

    def _can_manage_others(self):
        """Only staff managers may edit someone else's availability — the same
        rule the set_staff_availability action below enforces."""
        profile = getattr(self.request.user, 'profile', None)
        return bool(self.request.user.is_superuser or (profile and profile.can_manage_staff))

    def get_queryset(self):
        from .models import StaffAvailability
        queryset = StaffAvailability.objects.select_related('staff_member')
        staff_id = _int_param(self.request.query_params, 'staff_member')
        if staff_id:
            queryset = queryset.filter(staff_member_id=staff_id)
        # Everyone may *read* the rota — the day board and roster screens need
        # it. Writes are restricted below.
        if self.request.method in ('GET', 'HEAD', 'OPTIONS'):
            return queryset
        # A row saying a staff member is unavailable suppresses all their push
        # notifications (notifications._is_staff_working_today), so letting any
        # staff account PATCH a colleague's row is a real insider vector.
        if not self._can_manage_others():
            queryset = queryset.filter(staff_member=self.request.user)
        return queryset

    def get_serializer_class(self):
        from .serializers import StaffAvailabilitySerializer
        return StaffAvailabilitySerializer

    def perform_create(self, serializer):
        # staff_member is writable on the serializer, so pin it to the caller
        # unless they are allowed to manage other people's availability.
        target = serializer.validated_data.get('staff_member')
        if target is None or (target != self.request.user and not self._can_manage_others()):
            row = serializer.save(staff_member=self.request.user)
        else:
            row = serializer.save()
        self.log_created(row, f"Set {person(row.staff_member)}'s {_WEEKDAY_NAMES[row.day_of_week - 1]} availability to "
                              f"{'available' if row.is_available else 'not available'}")

    def perform_update(self, serializer):
        target = serializer.validated_data.get('staff_member', serializer.instance.staff_member)
        if target != self.request.user and not self._can_manage_others():
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Only staff managers can change someone else's availability.")
        before = self.activity_snapshot(serializer.instance)
        row = serializer.save()
        self.log_updated(row, before, f"Set {person(row.staff_member)}'s {_WEEKDAY_NAMES[row.day_of_week - 1]} availability to "
                                      f"{'available' if row.is_available else 'not available'}")

    @staticmethod
    def _apply_availability(staff_member, availability_data):
        """Upsert weekly availability rows for a staff member. Returns the
        saved objects."""
        from .models import StaffAvailability

        results = []
        for entry in availability_data:
            # Coerce defensively — a JSON client may send day_of_week/is_available
            # as strings, which would otherwise raise a TypeError 500 (B24),
            # or a list of something other than objects.
            if not isinstance(entry, dict):
                continue
            try:
                day = int(entry.get('day_of_week'))
            except (TypeError, ValueError):
                continue
            if day < 1 or day > 7:
                continue
            is_available = bool(entry.get('is_available', True))
            obj, _ = StaffAvailability.objects.update_or_create(
                staff_member=staff_member,
                day_of_week=day,
                defaults={
                    'is_available': is_available,
                    'is_available_daycare': is_available,
                    'is_available_boarding': False,
                    'note': entry.get('note', ''),
                },
            )
            results.append(obj)
        return results

    @action(detail=False, methods=['post'])
    def set_my_availability(self, request):
        """Set the current staff member's availability for multiple days at once.
        Accepts: {"availability": [{"day_of_week": 1, "is_available": true, "note": ""}, ...]}"""
        from .serializers import StaffAvailabilitySerializer

        availability_data = request.data.get('availability', [])
        if not availability_data:
            return Response({'detail': 'availability list is required'}, status=drf_status.HTTP_400_BAD_REQUEST)

        results = self._apply_availability(request.user, availability_data)
        self._log_days(request.user, results)
        serializer = StaffAvailabilitySerializer(results, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['post'])
    def set_staff_availability(self, request):
        """Set another staff member's weekly availability (staff managers only).
        Accepts: {"staff_member": <user id>, "availability": [{"day_of_week": 1,
        "is_available": true, "note": ""}, ...]}"""
        from .serializers import StaffAvailabilitySerializer

        profile = getattr(request.user, 'profile', None)
        if not (request.user.is_superuser or (profile and profile.can_manage_staff)):
            return Response({'detail': 'Not authorized to manage staff availability.'},
                            status=drf_status.HTTP_403_FORBIDDEN)

        try:
            staff_id = int(request.data.get('staff_member'))
        except (TypeError, ValueError):
            return Response({'detail': 'staff_member is required'}, status=drf_status.HTTP_400_BAD_REQUEST)

        try:
            staff_member = User.objects.get(pk=staff_id, is_staff=True)
        except User.DoesNotExist:
            return Response({'detail': 'Staff member not found'}, status=drf_status.HTTP_404_NOT_FOUND)

        availability_data = request.data.get('availability', [])
        if not availability_data:
            return Response({'detail': 'availability list is required'}, status=drf_status.HTTP_400_BAD_REQUEST)

        results = self._apply_availability(staff_member, availability_data)
        self._log_days(staff_member, results)
        serializer = StaffAvailabilitySerializer(results, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def my_availability(self, request):
        """Get the current staff member's availability."""
        from .models import StaffAvailability
        from .serializers import StaffAvailabilitySerializer

        availability = StaffAvailability.objects.filter(staff_member=request.user)
        serializer = StaffAvailabilitySerializer(availability, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def coverage(self, request):
        """Get a summary of staff coverage per day of week.
        Returns: {"1": {"available": ["Alice", "Bob"], "unavailable": ["Charlie"]}, ...}"""
        from .models import StaffAvailability
        from django.contrib.auth.models import User

        staff = User.objects.filter(is_staff=True)
        day_map = {1: 'Monday', 2: 'Tuesday', 3: 'Wednesday', 4: 'Thursday', 5: 'Friday', 6: 'Saturday', 7: 'Sunday'}

        # Pre-fetch all availability records
        all_availability = {}
        for a in StaffAvailability.objects.all():
            all_availability[(a.staff_member_id, a.day_of_week)] = a.is_available_daycare

        coverage = {}
        for day_num in range(1, 8):
            available = []
            unavailable = []
            for s in staff:
                name = s.first_name or s.username
                is_avail = all_availability.get((s.id, day_num), True)
                entry = {'id': s.id, 'name': name}
                if is_avail:
                    available.append(entry)
                else:
                    unavailable.append(entry)
            coverage[str(day_num)] = {
                'day_name': day_map[day_num],
                'available': available,
                'unavailable': unavailable,
            }

        return Response(coverage)

    @action(detail=False, methods=['get'], url_path=r'available_staff/(?P<date_str>[0-9-]+)')
    def available_staff(self, request, date_str=None):
        """Get staff members available for dog assignment on a specific date.

        "Available" here means *not on approved time off*. A staff member is
        excluded only if they have an APPROVED day-off request for the date.
        The weekly working-days pattern (StaffAvailability) deliberately does
        NOT grey staff out here — it only feeds the Team Coverage view and
        notification filtering. (A regular non-working day is not the same as
        booked time off, so it should not mark someone unavailable to assign.)
        """
        from .models import DayOffRequest
        from datetime import datetime

        try:
            target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return Response({'detail': 'Invalid date format. Use YYYY-MM-DD.'}, status=drf_status.HTTP_400_BAD_REQUEST)

        # Staff with an approved day-off request for this date are unavailable;
        # everyone else is available regardless of their weekly pattern.
        approved_off = set(
            DayOffRequest.objects.filter(date=target_date, status='APPROVED')
            .values_list('staff_member_id', flat=True)
        )

        available = []
        for s in User.objects.filter(is_staff=True):
            if s.id not in approved_off:
                name = s.first_name or s.username
                available.append({'id': s.id, 'name': name, 'username': s.username})

        return Response(available)

    @action(detail=False, methods=['get'])
    def team_off(self, request):
        """Approved staff time off within a date range, grouped by date.

        Visible to all staff (read-only) for the shared team calendar. Only
        approved day-off requests are returned, names only — pending/denied
        requests and reasons are never exposed here.

        Query params: start, end (YYYY-MM-DD).
        Returns: {"2026-06-14": ["Alice", "Bob"], ...}
        Dates with nobody off are omitted."""
        from .models import DayOffRequest
        from datetime import datetime, timedelta

        start_str = request.query_params.get('start')
        end_str = request.query_params.get('end')
        try:
            start = datetime.strptime(start_str, '%Y-%m-%d').date()
            end = datetime.strptime(end_str, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return Response(
                {'detail': 'start and end query params are required (YYYY-MM-DD).'},
                status=drf_status.HTTP_400_BAD_REQUEST,
            )

        if end < start:
            return Response({'detail': 'end must be on or after start.'}, status=drf_status.HTTP_400_BAD_REQUEST)
        if (end - start) > timedelta(days=100):
            return Response({'detail': 'Date range too large (max 100 days).'}, status=drf_status.HTTP_400_BAD_REQUEST)

        requests = (
            DayOffRequest.objects
            .filter(status='APPROVED', date__gte=start, date__lte=end)
            .select_related('staff_member')
            .order_by('date', 'staff_member__first_name')
        )

        result = {}
        for req in requests:
            name = req.staff_member.first_name or req.staff_member.username
            result.setdefault(req.date.isoformat(), []).append(name)

        return Response(result)


class DayOffRequestViewSet(viewsets.ModelViewSet):
    """ViewSet for day-off requests.
    Staff can create/view their own requests.
    Staff managers (``can_manage_staff``, or a superuser — the same rule as the
    rest of Staff Management, ``_is_staff_manager``) view all and approve/deny.
    A superuser without the flag used to see the pending count in Staff
    Management and get a 403 on everything that could act on it."""
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        from .models import DayOffRequest
        qs = DayOffRequest.objects.select_related('staff_member', 'reviewed_by')
        user = self.request.user
        if not user.is_staff:
            return qs.none()
        if _is_staff_manager(user):
            return qs.all()
        # Ordinary staff only see (and can touch) their own requests; this scopes
        # retrieve/update/destroy so private day-off reasons can't be read or
        # tampered with by enumerating ids (B4).
        return qs.filter(staff_member=user)

    def get_serializer_class(self):
        from .serializers import DayOffRequestSerializer
        return DayOffRequestSerializer

    def list(self, request):
        """List all day-off requests (staff with can_manage_staff permission)."""
        from .models import DayOffRequest
        if not _is_staff_manager(request.user):
            return Response({'detail': 'Not authorized'}, status=drf_status.HTTP_403_FORBIDDEN)

        queryset = DayOffRequest.objects.select_related('staff_member', 'reviewed_by').all()
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    def create(self, request):
        """Create a day-off request for the current user.
        Accepts: {"date": "2024-03-15", "reason": "optional"}
        For date ranges, the Flutter app creates one request per date, and
        sends the last one as ``range_end`` so the managers' push can name the
        whole span (``notify_new_day_off_request`` sends one push per burst)."""
        from .models import DayOffRequest
        from .serializers import DayOffRequestSerializer

        # Staff only. get_queryset hides everything from a client, but this
        # method never consults it: any signed-in client could file a "day
        # off", which pushed every manager and wrote to the STAFF log.
        if not request.user.is_staff:
            return Response({'detail': 'Not authorized'}, status=drf_status.HTTP_403_FORBIDDEN)

        date_str = request.data.get('date')
        if not date_str:
            return Response({'detail': 'date is required'}, status=drf_status.HTTP_400_BAD_REQUEST)

        from datetime import datetime
        try:
            target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return Response({'detail': 'Invalid date format. Use YYYY-MM-DD.'}, status=drf_status.HTTP_400_BAD_REQUEST)

        # Check for duplicate
        existing = DayOffRequest.objects.filter(
            staff_member=request.user,
            date=target_date,
            status__in=['PENDING', 'APPROVED'],
        ).first()
        if existing:
            return Response(
                {'detail': f'You already have a {existing.get_status_display().lower()} request for this date.'},
                status=drf_status.HTTP_400_BAD_REQUEST,
            )

        from django.db import IntegrityError
        try:
            obj = DayOffRequest.objects.create(
                staff_member=request.user,
                date=target_date,
                reason=request.data.get('reason', ''),
            )
        except IntegrityError:
            # Lost the race against a concurrent identical request; the DB
            # constraint (B16) is the backstop for the check above.
            return Response(
                {'detail': 'You already have an active request for this date.'},
                status=drf_status.HTTP_400_BAD_REQUEST,
            )
        log_activity('STAFF', person(request.user), action='CREATED', actor=request.user,
                     summary=f'Requested a day off on {_uk(target_date)}'
                             + (f': {obj.reason}' if obj.reason else ''))
        try:
            range_end = datetime.strptime(str(request.data.get('range_end') or ''), '%Y-%m-%d').date()
        except ValueError:
            range_end = None
        try:
            from .notifications import notify_new_day_off_request
            notify_new_day_off_request(obj, range_end=range_end)
        except Exception:
            logger.exception('Day-off request push failed')
        serializer = DayOffRequestSerializer(obj)
        return Response(serializer.data, status=drf_status.HTTP_201_CREATED)

    def perform_update(self, serializer):
        """Change the date or reason of a request that is still PENDING.

        ``get_queryset`` already limits who reaches this to the request's own
        staff member or a staff manager. Once a manager has decided, the
        request is fixed: an approved day off used to be movable to any other
        date by its holder with a plain PATCH, straight past the review —
        holiday used, the team calendar and who can be assigned dogs all
        followed it. A different day needs a new request.
        """
        from django.db import IntegrityError, transaction
        from rest_framework.exceptions import ValidationError
        from .models import DayOffRequest

        obj = serializer.instance
        if obj.status != 'PENDING':
            raise ValidationError({'detail': 'Only pending requests can be changed. '
                                             'Cancel it or ask for a new day instead.'})
        new_date = serializer.validated_data.get('date', obj.date)
        clash = DayOffRequest.objects.filter(
            staff_member=obj.staff_member, date=new_date, status__in=['PENDING', 'APPROVED'],
        ).exclude(pk=obj.pk).exists()
        if clash:
            raise ValidationError({'detail': 'There is already an active request for this date.'})
        old_date, old_reason = obj.date, obj.reason
        try:
            with transaction.atomic():
                obj = serializer.save()
        except IntegrityError:
            raise ValidationError({'detail': 'There is already an active request for this date.'})
        changes = []
        if obj.date != old_date:
            changes.append({'field': 'date', 'label': 'Date', 'old': _uk(old_date), 'new': _uk(obj.date)})
        if obj.reason != old_reason:
            changes.append({'field': 'reason', 'label': 'Reason', 'old': old_reason, 'new': obj.reason})
        if changes:
            whose = 'their' if obj.staff_member_id == self.request.user.id else f"{person(obj.staff_member)}'s"
            log_activity('STAFF', person(obj.staff_member), action='UPDATED', actor=self.request.user,
                         changes=changes,
                         summary=f'Changed {whose} day-off request for {_uk(old_date)}'
                                 + (f' to {_uk(obj.date)}' if obj.date != old_date else ''))

    def destroy(self, request, pk=None):
        """Cancel (delete) a pending day-off request. Only the owner can cancel."""
        from .models import DayOffRequest

        try:
            obj = DayOffRequest.objects.get(pk=pk)
        except DayOffRequest.DoesNotExist:
            return Response(status=drf_status.HTTP_404_NOT_FOUND)

        if obj.staff_member != request.user:
            return Response({'detail': 'Not authorized'}, status=drf_status.HTTP_403_FORBIDDEN)
        if obj.status != 'PENDING':
            return Response({'detail': 'Only pending requests can be cancelled.'}, status=drf_status.HTTP_400_BAD_REQUEST)

        log_activity('STAFF', person(request.user), action='DELETED', actor=request.user,
                     summary=f'Cancelled their day-off request for {_uk(obj.date)}')
        obj.delete()
        return Response(status=drf_status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['get'])
    def my_requests(self, request):
        """Get the current user's day-off requests."""
        from .models import DayOffRequest
        if not request.user.is_staff:
            return Response({'detail': 'Not authorized'}, status=drf_status.HTTP_403_FORBIDDEN)
        queryset = DayOffRequest.objects.filter(staff_member=request.user).select_related('reviewed_by')
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def pending_count(self, request):
        """``{count}`` of requests waiting on a manager — the dashboard's
        Action Items row. Staff who can't decide them get 0."""
        from .models import DayOffRequest
        if not _is_staff_manager(request.user):
            return Response({'count': 0})
        return Response({'count': DayOffRequest.objects.filter(status='PENDING').count()})

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        """Approve a day-off request (managers only)."""
        return self._review(request, pk, 'APPROVED')

    @action(detail=True, methods=['post'])
    def deny(self, request, pk=None):
        """Deny a day-off request (managers only)."""
        return self._review(request, pk, 'DENIED')

    def _review(self, request, pk, new_status):
        from .models import DayOffRequest
        from django.utils import timezone

        if not _is_staff_manager(request.user):
            return Response({'detail': 'Not authorized to review requests.'}, status=drf_status.HTTP_403_FORBIDDEN)

        try:
            obj = DayOffRequest.objects.select_related('staff_member', 'reviewed_by').get(pk=pk)
        except DayOffRequest.DoesNotExist:
            return Response(status=drf_status.HTTP_404_NOT_FOUND)

        if obj.status != 'PENDING':
            return Response({'detail': 'Only pending requests can be reviewed.'}, status=drf_status.HTTP_400_BAD_REQUEST)

        obj.status = new_status
        obj.reviewed_by = request.user
        obj.reviewed_at = timezone.now()
        obj.save()
        log_activity('STAFF', person(obj.staff_member), action=new_status, actor=request.user,
                     summary=f"{new_status.title()} {person(obj.staff_member)}'s day off on {_uk(obj.date)}")
        try:
            from .notifications import notify_day_off_decision
            notify_day_off_decision(obj)
        except Exception:
            logger.exception('Day-off decision push failed')

        serializer = self.get_serializer(obj)
        return Response(serializer.data)


@api_view(['GET', 'PATCH'])
@perm_classes([IsAuthenticated])
def daycare_settings(request):
    """Facility-wide settings.

    GET: any authenticated user (the app needs the capacity to render the
    calendar). PATCH: superusers or staff with can_manage_requests; accepts
    {"default_daily_capacity": <int or null>} where null/0 means unlimited.
    """
    from .models import DaycareSettings

    settings_obj = DaycareSettings.load()
    if request.method == 'PATCH':
        profile = getattr(request.user, 'profile', None)
        allowed = request.user.is_superuser or (
            request.user.is_staff and profile and profile.can_manage_requests
        )
        if not allowed:
            return Response({'detail': 'Not authorized to change settings.'}, status=403)
        previous_capacity = settings_obj.default_daily_capacity
        if 'default_daily_capacity' in request.data:
            value = request.data['default_daily_capacity']
            if value in (None, '', 0, '0'):
                settings_obj.default_daily_capacity = None
            else:
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    return Response({'default_daily_capacity': 'Must be a positive number or null.'}, status=400)
                if value < 1:
                    return Response({'default_daily_capacity': 'Must be a positive number or null.'}, status=400)
                settings_obj.default_daily_capacity = value
            settings_obj.save()
            if settings_obj.default_daily_capacity != previous_capacity:
                old, new = (str(v or 'unlimited') for v in (previous_capacity, settings_obj.default_daily_capacity))
                log_activity('SETTINGS', 'Daycare settings', action='UPDATED', actor=request.user,
                             summary=f'Changed the default daily capacity from {old} to {new}',
                             changes=[{'field': 'default_daily_capacity', 'label': 'Daily capacity', 'old': old, 'new': new}])
    return Response({'default_daily_capacity': settings_obj.default_daily_capacity})


# =============================================================================
# PASSWORD RESET & CHANGE VIEWS
# =============================================================================

# Per client IP and per target mailbox, and — unlike AnonRateThrottle, which
# these used to be — counted whether or not the request carries a token.
# Sign-up is self-service, so a throttle that exempts signed-in callers is one
# anybody can switch off. See api/throttles.py.
from .throttles import (  # noqa: E402
    ContactInquiryCreateThrottle,
    PasswordResetConfirmEmailThrottle,
    PasswordResetConfirmThrottle,
    PasswordResetRequestEmailThrottle,
    PasswordResetRequestThrottle,
)


def _user_for_reset_email(email):
    """Resolve the account a password-reset email belongs to, or None.

    Django's User.email carries no unique constraint, so duplicates and
    case-variants exist in the wild (and did in production when this was
    written). `User.objects.get()` would raise MultipleObjectsReturned — not
    caught by the DoesNotExist handlers — 500ing the request and locking *both*
    accounts out of password recovery permanently.

    When several accounts share an address the same person owns the mailbox, so
    picking one is safe; we pick the most recently used, falling back to the
    oldest, and log it so the duplicate can be cleaned up.
    """
    from django.db.models import F
    matches = list(
        User.objects.filter(email__iexact=email)
        .order_by(F('last_login').desc(nulls_last=True), 'id')[:2]
    )
    if not matches:
        return None
    if len(matches) > 1:
        logger.warning(
            'Password reset requested for %s, which matches multiple accounts; '
            'using the most recently active one. Merge or correct these accounts.',
            email,
        )
    return matches[0]


@api_view(['POST'])
@throttle_classes([PasswordResetRequestThrottle, PasswordResetRequestEmailThrottle])
@perm_classes([AllowAny])
def request_password_reset(request):
    """Step 1: User provides email, receives a 6-digit OTP."""
    serializer = RequestPasswordResetSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    email = serializer.validated_data['email']

    # Always return success to prevent email enumeration
    user = _user_for_reset_email(email)
    if user is not None:
        otp_obj = PasswordResetOTP.create_for_user(user)
        try:
            send_mail(
                subject='Paws4Thought - Password Reset Code',
                message=(
                    f'Hi {user.first_name or user.username},\n\n'
                    f'Your password reset code is: {otp_obj.otp}\n\n'
                    f'This code expires in 15 minutes.\n\n'
                    f'If you did not request this, please ignore this email.\n\n'
                    f'Paws4Thought Dogs'
                ),
                from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@paws4thoughtdogs.co.uk'),
                recipient_list=[user.email],
                fail_silently=False,
            )
        except Exception:
            # A send failure must not turn the deliberately-generic response
            # into a 500 — that would make this endpoint an email-enumeration
            # oracle (registered address 500s, unknown one 200s).
            logger.exception('Failed to send password reset email')

    return Response(
        {'detail': 'If an account with that email exists, a reset code has been sent.'},
        status=drf_status.HTTP_200_OK,
    )


@api_view(['POST'])
@throttle_classes([PasswordResetConfirmThrottle, PasswordResetConfirmEmailThrottle])
@perm_classes([AllowAny])
def verify_otp(request):
    """Step 2: User provides email + OTP, receives a temporary reset token.

    A wrong guess is counted against the account's live code, and the code is
    burnt at ``PasswordResetOTP.MAX_FAILED_ATTEMPTS`` — a six-digit code is
    only a secret while guesses are scarce, and the throttles alone leave that
    to how many addresses the guesser has. The count is on the code, under a
    row lock, so parallel guesses can't share one read of it. The reply is
    the same whether the code was wrong, expired or burnt.
    """
    import secrets
    from django.db import transaction

    serializer = VerifyOTPSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    email = serializer.validated_data['email']
    otp = serializer.validated_data['otp']

    user = _user_for_reset_email(email)
    if user is not None:
        with transaction.atomic():
            # create_for_user leaves at most one unused code per account.
            otp_obj = (
                PasswordResetOTP.objects.select_for_update()
                .filter(user=user, is_used=False)
                .order_by('-created_at').first()
            )
            if otp_obj and otp_obj.is_valid():
                if secrets.compare_digest(otp_obj.otp.encode(), otp.encode()):
                    reset_token = otp_obj.generate_reset_token()
                    return Response({'reset_token': reset_token}, status=drf_status.HTTP_200_OK)
                otp_obj.failed_attempts += 1
                if otp_obj.failed_attempts >= PasswordResetOTP.MAX_FAILED_ATTEMPTS:
                    otp_obj.is_used = True
                    logger.warning('Password reset code for user %s burnt after %s wrong guesses',
                                   user.pk, otp_obj.failed_attempts)
                otp_obj.save(update_fields=['failed_attempts', 'is_used'])

    return Response(
        {'detail': 'Invalid or expired code.'},
        status=drf_status.HTTP_400_BAD_REQUEST,
    )


@api_view(['POST'])
@throttle_classes([PasswordResetConfirmThrottle])
@perm_classes([AllowAny])
def reset_password(request):
    """Step 3: User provides reset_token + new_password to set their new password."""
    serializer = ResetPasswordSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    reset_token = serializer.validated_data['reset_token']
    new_password = serializer.validated_data['new_password']

    try:
        otp_obj = PasswordResetOTP.objects.get(reset_token=reset_token, is_used=False)
    except PasswordResetOTP.DoesNotExist:
        return Response(
            {'detail': 'Invalid or expired reset token.'},
            status=drf_status.HTTP_400_BAD_REQUEST,
        )

    if otp_obj.is_expired():
        return Response(
            {'detail': 'Reset token has expired. Please request a new code.'},
            status=drf_status.HTTP_400_BAD_REQUEST,
        )

    user = otp_obj.user
    user.set_password(new_password)
    user.save()

    # Mark OTP as used. Other outstanding codes need no handling here —
    # PasswordResetOTP.create_for_user already invalidates and prunes a user's
    # previous codes, so at most one unused row exists at any time.
    otp_obj.is_used = True
    otp_obj.save()

    # Invalidate existing sessions — same rule as change_password (B3). DRF
    # tokens never expire and there is no session list, so without this someone
    # recovering a compromised account would leave the attacker's token valid
    # indefinitely. The user re-authenticates with their new password.
    from rest_framework.authtoken.models import Token
    Token.objects.filter(user=user).delete()

    return Response(
        {'detail': 'Password has been reset successfully.'},
        status=drf_status.HTTP_200_OK,
    )


@api_view(['POST'])
@perm_classes([IsAuthenticated])
def change_password(request):
    """Change password for the currently authenticated user."""
    serializer = ChangePasswordSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    user = request.user
    # Require the current password so a borrowed session / leaked token can't be
    # used to silently take over the account (B3).
    if not user.check_password(serializer.validated_data['old_password']):
        return Response(
            {'detail': 'Current password is incorrect.'},
            status=drf_status.HTTP_400_BAD_REQUEST,
        )
    user.set_password(serializer.validated_data['new_password'])
    user.save()

    # Rotate the auth token so any other session using the old token is logged
    # out, and hand the new token back for the client to store.
    from rest_framework.authtoken.models import Token
    Token.objects.filter(user=user).delete()
    new_token = Token.objects.create(user=user)

    return Response(
        {'detail': 'Password changed successfully.', 'token': new_token.key},
        status=drf_status.HTTP_200_OK,
    )


@api_view(['POST'])
@perm_classes([IsAuthenticated])
def change_email(request):
    """Change the signed-in user's email address.

    The email is the login identifier and where password-reset codes go, so
    like change_password it needs the current password — a borrowed session
    must not be able to point the account at someone else's mailbox. The
    username follows the email when the two match (every account created in
    the app), so the person keeps signing in with the address they know;
    an account whose username is something else keeps it.
    """
    serializer = ChangeEmailSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    user = request.user
    if not user.check_password(serializer.validated_data['password']):
        return Response(
            {'detail': 'Current password is incorrect.'},
            status=drf_status.HTTP_400_BAD_REQUEST,
        )

    new_email = serializer.validated_data['new_email'].strip()
    if new_email.lower() == (user.email or '').lower():
        return Response(
            {'new_email': ['This is already your email address.']},
            status=drf_status.HTTP_400_BAD_REQUEST,
        )
    # Same rule as sign-up: one mailbox, one account, or the reset flow has
    # two candidates for a code. Usernames are emails too, so check both.
    taken = User.objects.exclude(pk=user.pk).filter(
        Q(email__iexact=new_email) | Q(username__iexact=new_email)
    ).exists()
    if taken:
        return Response(
            {'new_email': ['An account with this email address already exists.']},
            status=drf_status.HTTP_400_BAD_REQUEST,
        )

    update_fields = ['email']
    if user.username.lower() == (user.email or '').lower():
        user.username = new_email
        update_fields.append('username')
    user.email = new_email
    user.save(update_fields=update_fields)

    return Response(
        {'detail': 'Email address changed.', 'email': user.email, 'username': user.username},
        status=drf_status.HTTP_200_OK,
    )


@api_view(['POST'])
@perm_classes([IsAuthenticated])
def delete_account(request):
    """Permanently delete the currently authenticated user's account.

    Requires password confirmation. Dogs owned by this user are NOT deleted: a
    remaining co-owner is promoted to primary owner where one exists (B20), and
    any dog with no remaining owner keeps owner=NULL (SET_NULL on the FK) and is
    surfaced via the admin owner filter so it isn't silently orphaned.
    The user is also removed from any additional_owners M2M relationships.
    """
    password = request.data.get('password')
    if not password:
        return Response(
            {'detail': 'Password is required to confirm account deletion.'},
            status=drf_status.HTTP_400_BAD_REQUEST,
        )

    user = request.user
    if not user.check_password(password):
        return Response(
            {'detail': 'Incorrect password.'},
            status=drf_status.HTTP_400_BAD_REQUEST,
        )

    # A staff account is not its holder's to delete: it carries the business's
    # records about them and by them — pay history, appraisals, sickness,
    # training and DBS records, every reply they wrote to a client and every
    # feed post they uploaded all cascade from the user row. Leaving is a
    # manager's job (employment end date, permissions off).
    if user.is_staff or user.is_superuser:
        return Response(
            {'detail': 'Staff accounts cannot be deleted from the app. '
                       'Ask a manager to close your account.'},
            status=drf_status.HTTP_403_FORBIDDEN,
        )

    # All-or-nothing. Without the transaction, the co-owner promotion below
    # commits and *then* user.delete() can fail — leaving the customer with an
    # account they can still log into but whose dog now belongs to someone else.
    from django.db import transaction
    from django.db.models import ProtectedError

    with transaction.atomic():
        # Promote a remaining co-owner to primary owner so the dog doesn't become an
        # invisible, un-ownable orphan when its only owner deletes their account (B20).
        for dog in Dog.objects.filter(owner=user):
            next_owner = dog.additional_owners.exclude(id=user.id).first()
            if next_owner is not None:
                dog.owner = next_owner
                dog.additional_owners.remove(next_owner)
                dog.save(update_fields=['owner'])

        # Remove user from additional_owners on any dogs (M2M cleanup)
        for dog in Dog.objects.filter(additional_owners=user):
            dog.additional_owners.remove(user)

        # Boarding, while the stays still exist: an upcoming stay is called
        # off the normal way so its daycare days are released. One that has
        # already started is a record billing depends on (its days are charged
        # as nights, not daycare) and it cascades from the user row — so then
        # the account is emptied rather than deleted, like an invoiced one.
        if _release_boarding_for_departing_owner(user):
            _anonymise_user(user)
            return Response(
                {'detail': 'Account deleted successfully.'},
                status=drf_status.HTTP_200_OK,
            )

        # Delete the user — cascades to profile, tokens, reactions, comments, etc.
        # Any dog still owned only by this user keeps owner=NULL (SET_NULL).
        try:
            user.delete()
        except ProtectedError:
            # Invoice.customer and DogWeekdayPickup.staff_member are PROTECT, so
            # anyone who has ever been invoiced (or driven a weekday route)
            # cannot be hard-deleted — invoices are statutory records. Anonymise
            # instead: the account becomes unusable and carries no personal data,
            # which satisfies an erasure request without destroying the ledger.
            _anonymise_user(user)
            return Response(
                {'detail': 'Account deleted successfully.'},
                status=drf_status.HTTP_200_OK,
            )

    return Response(
        {'detail': 'Account deleted successfully.'},
        status=drf_status.HTTP_200_OK,
    )


def _release_boarding_for_departing_owner(user):
    """Call off the boarding an owner deleting their account still has ahead.

    A stay that hasn't started (and any request still pending) is CANCELLED
    the way ``BoardingRequestViewSet.change_status`` does it: any date-change
    ask dropped, the daycare days it booked released
    (``clear_boarding_daycare_assignments`` — only ``from_boarding`` rows),
    a history row, the activity log, and the late-change push when it was due
    today or tomorrow. Without this the stay row simply cascaded away with
    the user and left its dogs booked into daycare under the house account.

    Returns True when the owner has an approved stay that has already
    started. Those are left exactly as they are: the caller keeps the account
    row so they survive.
    """
    from .scheduling import clear_boarding_daycare_assignments

    today = timezone.localdate()
    started = False
    stays = BoardingRequest.objects.filter(owner=user, status__in=('PENDING', 'APPROVED')).prefetch_related('dogs')
    for stay in stays:
        if stay.status == 'APPROVED' and stay.start_date <= today:
            started = True
            continue
        old_status = stay.status
        stay.status = 'CANCELLED'
        if stay.has_pending_change:
            stay.clear_change_request()
        stay.save()
        clear_boarding_daycare_assignments(stay)
        BoardingRequestHistory.objects.create(
            request=stay, changed_by=user, from_status=old_status, to_status='CANCELLED')
        _log_boarding(stay, user, 'STATUS',
                      f'Cancelled {_boarding_desc(stay)}: the owner deleted their account')
        if old_status == 'APPROVED':
            dog_ids = set(stay.dogs.values_list('id', flat=True))
            try:
                _notify_boarding_late_change(
                    (stay.start_date, stay.end_date), dog_ids, None, dog_ids, user)
            except Exception:
                logger.exception('Failed to send the late-change push for boarding %s', stay.pk)
    return started


def _anonymise_user(user):
    """Strip personal data from an account that cannot be hard-deleted.

    Used when a user is referenced by records that must survive (invoices are
    kept for accounting; so is a boarding stay that has happened). The account
    is deactivated, credentials are made unusable, and every identifying field
    is cleared, so nothing personal remains and the user can never sign in
    again.

    What is kept is what the ledger needs and no more: the user row itself
    (invoices and stays hang off it), the profile's rates, billing mode and
    Xero contact id, and the *fact* of each booking form and link request
    that staff reviewed — who decided, when, and which dog it concerned.
    Everything else goes:

    * every way of reaching or signing in as the person — auth tokens, push
      device tokens (a push would otherwise keep arriving on their phone),
      the calendar feed, reset codes;
    * staff/superuser status;
    * ownership of dogs nobody else owns, which become ownerless exactly as a
      hard delete leaves them (``Dog.owner`` is SET_NULL) — so staff see a dog
      with no client rather than one belonging to "deleted-user-12", and it
      bills in its own name from then on;
    * the contact details and free text on reviewed booking forms and link
      requests, and any still-pending request outright (nothing was decided,
      so there is nothing to keep, and it would sit on the staff badge).
    """
    from rest_framework.authtoken.models import Token
    from .models import CalendarFeed

    Token.objects.filter(user=user).delete()
    DeviceToken.objects.filter(user=user).delete()
    CalendarFeed.objects.filter(user=user).delete()
    PasswordResetOTP.objects.filter(user=user).delete()
    user.username = f'deleted-user-{user.pk}'
    user.first_name = ''
    user.last_name = ''
    user.email = ''
    user.is_active = False
    user.is_staff = False
    user.is_superuser = False
    user.set_unusable_password()
    user.save(update_fields=[
        'username', 'first_name', 'last_name', 'email', 'is_active', 'is_staff',
        'is_superuser', 'password',
    ])

    profile = getattr(user, 'profile', None)
    if profile is not None:
        profile.address = ''
        profile.phone_number = ''
        if profile.profile_photo:
            profile.profile_photo.delete(save=False)
        profile.save(update_fields=['address', 'phone_number', 'profile_photo'])

    # delete_account has already promoted a co-owner where there was one, so
    # anything still owned here has nobody else.
    for dog in Dog.objects.filter(owner=user):
        dog.owner = None
        dog.save(update_fields=['owner'])
    for dog in Dog.objects.filter(additional_owners=user):
        dog.additional_owners.remove(user)

    for form in IntakeRequest.objects.filter(owner=user).prefetch_related('dogs'):
        for intake_dog in form.dogs.all():
            intake_dog.discard_certificate_file()
        if form.status == 'PENDING':
            form.delete()
            continue
        form.phone_number = ''
        form.emergency_contact_number = ''
        form.address = ''
        form.postcode = ''
        form.pickup_instructions = ''
        form.additional_info = ''
        form.save(update_fields=[
            'phone_number', 'emergency_contact_number', 'address', 'postcode',
            'pickup_instructions', 'additional_info',
        ])
    DogLinkRequest.objects.filter(owner=user, status='PENDING').delete()
    DogLinkRequest.objects.filter(owner=user).update(phone_number='', postcode='', notes='')
    DogProfileChangeRequest.objects.filter(requested_by=user, status='PENDING').delete()


# =============================================================================
# POSTCODE -> ADDRESS LOOKUP
# =============================================================================

# Postcode lookup + address geocoding live in api/geocoding.py (stdlib only,
# shared with the staff pickup map). Re-exported here for postcode_lookup below.
from .geocoding import (  # noqa: E402
    PostcodeLookupError,
    PostcodeNotFound,
    lookup_addresses,
)


from .throttles import PostcodeLookupThrottle  # noqa: E402

#: How long a postcode's address list is reused. Addresses barely change, and
#: every miss is a paid call to the provider.
POSTCODE_LOOKUP_CACHE_SECONDS = 24 * 60 * 60


@api_view(['GET'])
@throttle_classes([PostcodeLookupThrottle])
@perm_classes([IsAuthenticated])
def postcode_lookup(request):
    """Look up UK addresses for a postcode so the app can autofill a dog's
    registered-vet details.

    The provider API key lives server-side and is never shipped in the app: the
    Flutter client calls this endpoint, which proxies to the configured
    provider. Returns 503 when no key is configured, so the vet field degrades
    gracefully to a plain text box.

    Query param: ``postcode``.
    Response: ``{"postcode": "RG1 1AA", "addresses": [{"formatted": "...",
    "lines": [...], "postcode": "RG1 1AA"}, ...]}``.
    """
    postcode = (request.query_params.get('postcode') or '').strip()
    if not postcode:
        return Response(
            {'detail': 'A postcode query parameter is required.'},
            status=drf_status.HTTP_400_BAD_REQUEST,
        )

    api_key = getattr(settings, 'POSTCODE_LOOKUP_API_KEY', '')
    if not api_key:
        return Response(
            {'detail': 'Postcode lookup is not configured on the server.'},
            status=drf_status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    provider = getattr(settings, 'POSTCODE_LOOKUP_PROVIDER', 'getaddress').lower()
    # Only found addresses are cached: a miss or a provider error is retried,
    # so a typo corrected or an outage over is seen at once.
    from django.core.cache import cache
    cache_key = f"postcode_lookup:{provider}:{''.join(postcode.split()).upper()}"[:200]
    if all(ch.isalnum() for ch in ''.join(postcode.split())):
        cached = cache.get(cache_key)
        if cached is not None:
            return Response({'postcode': postcode.upper(), 'addresses': cached})
    else:
        cache_key = None
    try:
        if provider == 'getaddress':
            addresses = lookup_addresses(postcode, api_key)
            if cache_key and addresses:
                cache.set(cache_key, addresses, POSTCODE_LOOKUP_CACHE_SECONDS)
        else:
            return Response(
                {'detail': f'Unsupported postcode provider "{provider}".'},
                status=drf_status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
    except PostcodeNotFound:
        return Response(
            {'detail': 'No addresses found for that postcode.'},
            status=drf_status.HTTP_404_NOT_FOUND,
        )
    except PostcodeLookupError as exc:
        return Response({'detail': str(exc)}, status=drf_status.HTTP_502_BAD_GATEWAY)

    return Response({'postcode': postcode.upper(), 'addresses': addresses})


class InquiryViewerPermission(BasePermission):
    """Staff with can_view_inquiries. Enforced at has_permission so it also
    covers the @action routes, not just the ones that go through get_queryset."""

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated and user.is_staff):
            return False
        return bool(getattr(getattr(user, 'profile', None), 'can_view_inquiries', False))


class ContactInquiryViewSet(viewsets.ModelViewSet):
    """Staff-only access to website contact inquiries."""
    serializer_class = ContactInquirySerializer
    permission_classes = [InquiryViewerPermission]
    # 'post' is here only for the @action routes below (mark_read etc.), never
    # to create inquiries — the public form posts to submit_contact_inquiry.
    # While the viewset was IsAuthenticated, CreateModelMixin was live and never
    # consulted get_queryset, so any owner could POST blank rows that
    # push-notified every inquiry-managing staff member.
    http_method_names = ['get', 'delete', 'post']

    def create(self, request, *args, **kwargs):
        return Response(status=drf_status.HTTP_405_METHOD_NOT_ALLOWED)

    def get_queryset(self):
        return ContactInquiry.objects.all().order_by('-created_at')

    def _log(self, inquiry, action, summary):
        log_activity('COMMS', inquiry.name, action=action, actor=self.request.user, summary=summary)

    def perform_destroy(self, instance):
        self._log(instance, 'DELETED', f'Deleted the website enquiry from {instance.name}')
        instance.delete()

    @action(detail=True, methods=['post'])
    def mark_read(self, request, pk=None):
        inquiry = self.get_object()
        inquiry.is_read = True
        inquiry.save()
        self._log(inquiry, 'STATUS', f'Marked the website enquiry from {inquiry.name} as read')
        return Response(ContactInquirySerializer(inquiry).data)

    @action(detail=True, methods=['post'])
    def mark_unread(self, request, pk=None):
        inquiry = self.get_object()
        inquiry.is_read = False
        inquiry.save()
        self._log(inquiry, 'STATUS', f'Marked the website enquiry from {inquiry.name} as unread')
        return Response(ContactInquirySerializer(inquiry).data)

    @action(detail=True, methods=['post'])
    def mark_replied(self, request, pk=None):
        inquiry = self.get_object()
        inquiry.is_replied = True
        inquiry.is_read = True
        inquiry.save()
        self._log(inquiry, 'STATUS', f'Marked the website enquiry from {inquiry.name} as replied')
        return Response(ContactInquirySerializer(inquiry).data)

    @action(detail=True, methods=['post'])
    def mark_unreplied(self, request, pk=None):
        """Undo a Mark as replied pressed by mistake — the enquiry goes back
        on the badge. Leaves ``is_read`` alone: it has still been opened."""
        inquiry = self.get_object()
        inquiry.is_replied = False
        inquiry.save()
        self._log(inquiry, 'STATUS', f'Marked the website enquiry from {inquiry.name} as not replied')
        return Response(ContactInquirySerializer(inquiry).data)

    @action(detail=False, methods=['get'])
    def unread_count(self, request):
        """Enquiries nobody has replied to yet — the Website Inquiries badge.

        Counts ``is_replied``, not ``is_read``: opening an enquiry marks it
        read, and a badge that cleared on a glance would let an enquiry go
        unanswered. Only "Mark as replied" clears it. (The route keeps its
        old name for app versions that already call it.)
        """
        # Permission is handled by InquiryViewerPermission; this used to
        # dereference user.profile unguarded, which is an AttributeError 500 for
        # any user without one.
        return Response({'count': ContactInquiry.objects.filter(is_replied=False).count()})


# ContactInquiryCreateThrottle (api/throttles.py, imported above): enquiry
# submissions per client IP, counted for signed-in callers too.


@api_view(['POST'])
@throttle_classes([ContactInquiryCreateThrottle])
@perm_classes([AllowAny])
def submit_contact_inquiry(request):
    """Public enquiry form on the app's logged-out landing page.

    Mirrors the website contact form (website/views.py): a tripped honeypot
    looks successful but saves nothing, and a real submission reaches staff
    the same two ways — the notification email below and the push sent by the
    ContactInquiry post_save signal."""
    serializer = PublicContactInquirySerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    if (serializer.validated_data.get('website') or '').strip():
        return Response(
            {'detail': 'Thank you! Your message has been received.'},
            status=drf_status.HTTP_201_CREATED,
        )

    # A repeat of an enquiry already on file (the Send button pressed again
    # while the first was in flight) was received the first time: same reply,
    # nothing saved or sent. See ContactInquiry.DUPLICATE_WINDOW_MINUTES.
    if ContactInquiry.recent_duplicate(
        serializer.validated_data.get('email'), serializer.validated_data.get('message')
    ):
        return Response(
            {'detail': 'Thank you! Your message has been received.'},
            status=drf_status.HTTP_201_CREATED,
        )

    inquiry = serializer.save()
    recipient = getattr(settings, 'CONTACT_INQUIRY_EMAIL', settings.DEFAULT_FROM_EMAIL)
    try:
        EmailMessage(
            subject=f'New Contact Inquiry: {inquiry.get_service_display()}',
            body=(
                f'Name: {inquiry.name}\n'
                f'Email: {inquiry.email}\n'
                f'Service: {inquiry.get_service_display()}\n\n'
                f'Message:\n{inquiry.message}'
            ),
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[recipient],
            reply_to=[inquiry.email],
        ).send(fail_silently=True)
    except Exception:
        pass

    return Response(
        {'detail': 'Thank you! Your message has been received.'},
        status=drf_status.HTTP_201_CREATED,
    )


class IsStaffReadOrVehicleManager(BasePermission):
    """All staff can read; writes require profile.can_manage_vehicles
    (superusers always allowed)."""

    def has_permission(self, request, view):
        user = request.user
        if not (user.is_authenticated and user.is_staff):
            return False
        if request.method in SAFE_METHODS:
            return True
        if user.is_superuser:
            return True
        return getattr(getattr(user, 'profile', None), 'can_manage_vehicles', False)


def _user_can_manage_vehicles(user):
    if user.is_superuser:
        return True
    return getattr(getattr(user, 'profile', None), 'can_manage_vehicles', False)


class VehicleViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    """Fleet vehicles. All staff can view; users with can_manage_vehicles
    add/edit vehicles and update MOT/service/tax due dates. Date changes are
    recorded as maintenance history and re-arm the reminder flags (reminders
    are sent by the daily send_fleet_reminders management command)."""
    permission_classes = [IsStaffReadOrVehicleManager]
    activity_category = 'FLEET'
    activity_noun = 'vehicle'
    activity_fields = {
        'name': 'Name', 'registration': 'Registration', 'make': 'Make', 'model': 'Model',
        'status': 'Status', 'mot_due_date': 'MOT due', 'service_due_date': 'Service due',
        'tax_due_date': 'Tax due', 'notes': 'Notes',
        'dog_capacity': 'Dog capacity', 'usual_driver': 'Usual driver',
    }

    def activity_subject(self, obj):
        return f'{obj.name} ({obj.registration})' if obj.registration else obj.name

    def get_serializer_class(self):
        from .serializers import VehicleSerializer
        return VehicleSerializer

    def get_queryset(self):
        from .models import Vehicle
        return Vehicle.objects.select_related('usual_driver').prefetch_related('defects')

    def perform_create(self, serializer):
        image_file = serializer.validated_data.get('image')
        if image_file:
            serializer.validated_data['image'] = process_image(image_file, max_size=(1280, 1280))
        self.log_created(serializer.save())

    def perform_update(self, serializer):
        from .models import VehicleMaintenanceRecord

        image_file = serializer.validated_data.get('image')
        if image_file:
            serializer.validated_data['image'] = process_image(image_file, max_size=(1280, 1280))

        old_dates = {
            event: getattr(serializer.instance, f'{event}_due_date')
            for event in ('mot', 'service', 'tax')
        }
        before = self.activity_snapshot(serializer.instance)
        instance = serializer.save()
        self.log_updated(instance, before)

        maintenance_notes = self.request.data.get('maintenance_notes')
        for event, previous_due_date in old_dates.items():
            new_due_date = getattr(instance, f'{event}_due_date')
            if new_due_date != previous_due_date:
                VehicleMaintenanceRecord.objects.create(
                    vehicle=instance, event_type=event.upper(),
                    previous_due_date=previous_due_date, new_due_date=new_due_date,
                    notes=maintenance_notes, created_by=self.request.user,
                )

    @action(detail=True, methods=['get'])
    def history(self, request, pk=None):
        from .serializers import VehicleMaintenanceRecordSerializer
        vehicle = self.get_object()
        records = vehicle.maintenance_records.select_related('created_by')
        return Response(VehicleMaintenanceRecordSerializer(records, many=True).data)


class VehicleDefectViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    """Vehicle defect reports. Any staff member can report a defect (with
    photos) and attach more photos; only vehicle managers can edit, delete
    or change defect status."""
    permission_classes = [IsAdminUser]
    activity_category = 'FLEET'
    activity_noun = 'defect'
    activity_fields = {'title': 'Title', 'description': 'Description', 'severity': 'Severity', 'status': 'Status'}

    def activity_subject(self, obj):
        return f"'{obj.title}' on {obj.vehicle.name}"

    def get_serializer_class(self):
        from .serializers import VehicleDefectSerializer
        return VehicleDefectSerializer

    def get_permissions(self):
        if self.action in ('update', 'partial_update', 'destroy'):
            return [IsStaffReadOrVehicleManager()]
        return [IsAdminUser()]

    def get_queryset(self):
        from .models import VehicleDefect
        qs = VehicleDefect.objects.select_related('vehicle', 'reported_by', 'resolved_by').prefetch_related('images', 'comments__user')
        vehicle_id = _int_param(self.request.query_params, 'vehicle')
        if vehicle_id:
            qs = qs.filter(vehicle_id=vehicle_id)
        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param)
        return qs

    def _attach_images(self, defect):
        from .models import VehicleDefectImage
        for image_file in self.request.FILES.getlist('images'):
            VehicleDefectImage.objects.create(
                defect=defect,
                image=process_image(image_file, max_size=(1280, 1280)),
                thumbnail=process_image(image_file, max_size=(400, 400), quality=70),
            )

    def perform_create(self, serializer):
        defect = serializer.save(reported_by=self.request.user)
        self._attach_images(defect)
        self.log_created(defect, f"Reported defect '{defect.title}' on {defect.vehicle.name} "
                                 f'({defect.get_severity_display().lower()} severity)')

        try:
            from .notifications import send_staff_notification
            reporter = self.request.user.first_name or self.request.user.username
            send_staff_notification(
                f"New defect: {defect.vehicle.name}",
                f"{reporter} reported '{defect.title}' ({defect.get_severity_display()} severity)",
                {'type': 'vehicle_defect', 'id': str(defect.id), 'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
                permission='can_manage_vehicles',
                exclude_user=self.request.user,
            )
        except Exception as e:
            print(f"Failed to send defect notification: {e}")

    @action(detail=True, methods=['post'])
    def add_images(self, request, pk=None):
        defect = self.get_object()
        self._attach_images(defect)
        count = len(request.FILES.getlist('images'))
        if count:
            self.log(defect, 'PHOTO', f'Added {count} photo(s) to defect {self.activity_subject(defect)}')
        defect = self.get_queryset().get(pk=defect.pk)
        return Response(self.get_serializer(defect).data)

    @action(detail=True, methods=['post'])
    def change_status(self, request, pk=None):
        from .models import VehicleDefect
        from rest_framework.exceptions import PermissionDenied

        if not _user_can_manage_vehicles(request.user):
            raise PermissionDenied("Only vehicle managers can change defect status")

        defect = self.get_object()
        new_status = request.data.get('status')
        if new_status not in dict(VehicleDefect.STATUS_CHOICES).keys():
            return Response({'detail': 'Invalid status'}, status=400)

        old_status = defect.status
        if old_status == new_status:
            return Response(self.get_serializer(defect).data)

        defect.status = new_status
        if new_status == 'RESOLVED':
            defect.resolved_by = request.user
            defect.resolved_at = timezone.now()
        else:
            defect.resolved_by = None
            defect.resolved_at = None
        defect.save()
        self.log(defect, 'STATUS', f'Marked defect {self.activity_subject(defect)} as {defect.get_status_display().lower()}',
                 changes=[{'field': 'status', 'label': 'Status', 'old': dict(defect.STATUS_CHOICES).get(old_status, old_status),
                           'new': defect.get_status_display()}])

        if defect.reported_by and defect.reported_by != request.user:
            try:
                from .notifications import send_push_notification
                send_push_notification(
                    defect.reported_by,
                    "Defect update",
                    f"'{defect.title}' on {defect.vehicle.name} is now {defect.get_status_display()}.",
                    {'type': 'vehicle_defect', 'id': str(defect.id), 'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
                )
            except Exception as e:
                print(f"Failed to send defect status notification: {e}")

        return Response(self.get_serializer(defect).data)

    @action(detail=True, methods=['post'])
    def comment(self, request, pk=None):
        """Add a progress comment to a vehicle defect (any staff member)."""
        from .models import VehicleDefectComment
        defect = self.get_object()
        text = (request.data.get('text') or '').strip()
        if not text:
            return Response({'detail': 'Text is required'}, status=400)
        comment = VehicleDefectComment.objects.create(defect=defect, user=request.user, text=text)
        self.log(defect, 'COMMENT', f'Commented on defect {self.activity_subject(defect)}: {text}')
        try:
            from .notifications import notify_defect_comment
            notify_defect_comment(comment, defect, defect_type='vehicle')
        except Exception as e:
            print(f"Failed to send defect comment notification: {e}")
        defect = self.get_queryset().get(pk=defect.pk)
        return Response(self.get_serializer(defect).data)

    @action(detail=False, methods=['get'])
    def unresolved_count(self, request):
        from .models import VehicleDefect
        count = VehicleDefect.objects.exclude(status='RESOLVED').count()
        return Response({'count': count})


class FacilityDefectViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    """General site/facility defect reports (e.g. a broken gate). Any staff
    member can report a defect with photos and change its status."""
    permission_classes = [IsAdminUser]
    activity_category = 'DEFECT'
    activity_noun = 'defect'
    activity_fields = {'title': 'Title', 'location': 'Location', 'description': 'Description', 'severity': 'Severity', 'status': 'Status'}

    def activity_subject(self, obj):
        return f"'{obj.title}'" + (f' at {obj.location}' if obj.location else '')

    def get_serializer_class(self):
        from .serializers import FacilityDefectSerializer
        return FacilityDefectSerializer

    def get_queryset(self):
        from .models import FacilityDefect
        qs = FacilityDefect.objects.select_related('reported_by', 'resolved_by').prefetch_related('images', 'comments__user')
        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param)
        return qs

    def _attach_images(self, defect):
        from .models import FacilityDefectImage
        for image_file in self.request.FILES.getlist('images'):
            FacilityDefectImage.objects.create(
                defect=defect,
                image=process_image(image_file, max_size=(1280, 1280)),
                thumbnail=process_image(image_file, max_size=(400, 400), quality=70),
            )

    def perform_create(self, serializer):
        defect = serializer.save(reported_by=self.request.user)
        self._attach_images(defect)
        self.log_created(defect, f'Reported site defect {self.activity_subject(defect)} '
                                 f'({defect.get_severity_display().lower()} severity)')

        try:
            from .notifications import send_staff_notification
            reporter = self.request.user.first_name or self.request.user.username
            send_staff_notification(
                "New defect reported",
                f"{reporter} reported '{defect.title}' ({defect.get_severity_display()} severity)",
                {'type': 'facility_defect', 'id': str(defect.id), 'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
                exclude_user=self.request.user,
            )
        except Exception as e:
            print(f"Failed to send facility defect notification: {e}")

    @action(detail=True, methods=['post'])
    def add_images(self, request, pk=None):
        defect = self.get_object()
        self._attach_images(defect)
        count = len(request.FILES.getlist('images'))
        if count:
            self.log(defect, 'PHOTO', f'Added {count} photo(s) to defect {self.activity_subject(defect)}')
        defect = self.get_queryset().get(pk=defect.pk)
        return Response(self.get_serializer(defect).data)

    @action(detail=True, methods=['post'])
    def change_status(self, request, pk=None):
        from .models import FacilityDefect

        defect = self.get_object()
        new_status = request.data.get('status')
        if new_status not in dict(FacilityDefect.STATUS_CHOICES).keys():
            return Response({'detail': 'Invalid status'}, status=400)

        old_status = defect.status
        if old_status == new_status:
            return Response(self.get_serializer(defect).data)

        defect.status = new_status
        if new_status == 'RESOLVED':
            defect.resolved_by = request.user
            defect.resolved_at = timezone.now()
        else:
            defect.resolved_by = None
            defect.resolved_at = None
        defect.save()
        self.log(defect, 'STATUS', f'Marked defect {self.activity_subject(defect)} as {defect.get_status_display().lower()}',
                 changes=[{'field': 'status', 'label': 'Status', 'old': dict(defect.STATUS_CHOICES).get(old_status, old_status),
                           'new': defect.get_status_display()}])

        if defect.reported_by and defect.reported_by != request.user:
            try:
                from .notifications import send_push_notification
                send_push_notification(
                    defect.reported_by,
                    "Defect update",
                    f"'{defect.title}' is now {defect.get_status_display()}.",
                    {'type': 'facility_defect', 'id': str(defect.id), 'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
                )
            except Exception as e:
                print(f"Failed to send facility defect status notification: {e}")

        return Response(self.get_serializer(defect).data)

    @action(detail=True, methods=['post'])
    def comment(self, request, pk=None):
        """Add a progress comment to a facility defect (any staff member)."""
        from .models import FacilityDefectComment
        defect = self.get_object()
        text = (request.data.get('text') or '').strip()
        if not text:
            return Response({'detail': 'Text is required'}, status=400)
        comment = FacilityDefectComment.objects.create(defect=defect, user=request.user, text=text)
        self.log(defect, 'COMMENT', f'Commented on defect {self.activity_subject(defect)}: {text}')
        try:
            from .notifications import notify_defect_comment
            notify_defect_comment(comment, defect, defect_type='facility')
        except Exception as e:
            print(f"Failed to send facility defect comment notification: {e}")
        defect = self.get_queryset().get(pk=defect.pk)
        return Response(self.get_serializer(defect).data)

    @action(detail=False, methods=['get'])
    def unresolved_count(self, request):
        from .models import FacilityDefect
        count = FacilityDefect.objects.exclude(status='RESOLVED').count()
        return Response({'count': count})


class IncidentViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    """Staff-only incident log — scuffles, bites, injuries, escapes.

    ``permission_classes = [IsAdminUser]`` is the whole confidentiality story:
    owners get 403 on every route here, including the per-dog listing their own
    dog appears in. Nothing about an incident is surfaced through the
    owner-facing dog/feed serializers either, so an owner learns what happened
    from a conversation, not from the app.

    Filters: ``?dog=<id>`` (what the dog profile's "Incidents" link uses),
    ``?status=``, ``?severity=``, ``?type=``, ``?open=true``.
    """
    permission_classes = [IsAdminUser]
    activity_category = 'INCIDENT'
    activity_noun = 'incident'
    activity_fields = {
        'title': 'Title', 'incident_type': 'Type', 'severity': 'Severity', 'status': 'Status',
        'occurred_at': 'Occurred', 'location': 'Location', 'description': 'Description',
        'injuries': 'Injuries', 'action_taken': 'Action taken', 'vet_required': 'Vet required',
        'vet_details': 'Vet details', 'resolution_notes': 'Resolution notes',
    }

    def activity_subject(self, obj):
        return f"'{obj.title}'"

    def activity_dog(self, obj):
        entries = list(obj.dog_entries.select_related('dog'))
        return entries[0].dog if len(entries) == 1 else None

    def get_serializer_class(self):
        from .serializers import IncidentSerializer, IncidentSummarySerializer
        # Listing is a scan-and-tap-through view: the compact shape keeps a
        # year of incidents from dragging every photo and comment with it.
        if self.action == 'list':
            return IncidentSummarySerializer
        return IncidentSerializer

    def get_queryset(self):
        from .models import Incident

        qs = Incident.objects.select_related('reported_by', 'resolved_by')
        if self.action == 'list':
            qs = qs.prefetch_related('dog_entries__dog')
        else:
            qs = qs.prefetch_related(
                'media', 'comments__user', 'staff_present',
                'dog_entries__dog__owner',
            )
        params = self.request.query_params
        dog_id = _int_param(params, 'dog')
        if dog_id:
            qs = qs.filter(dog_entries__dog_id=dog_id)
        if params.get('status'):
            qs = qs.filter(status=params['status'])
        if params.get('severity'):
            qs = qs.filter(severity=params['severity'])
        if params.get('type'):
            qs = qs.filter(incident_type=params['type'])
        if params.get('open') == 'true':
            qs = qs.exclude(status='RESOLVED')
        # distinct() only matters for the dog filter's join, but it is cheap
        # and keeps every branch returning one row per incident.
        return qs.distinct()

    # ---- media ----

    def _media_type_for(self, upload, declared=None):
        """PHOTO unless the file looks like a video (or the client says so)."""
        import os as _os
        from .validators import ALLOWED_VIDEO_EXTENSIONS

        if declared in ('PHOTO', 'VIDEO'):
            return declared
        ext = _os.path.splitext(getattr(upload, 'name', '') or '')[1].lower()
        return 'VIDEO' if ext in ALLOWED_VIDEO_EXTENSIONS else 'PHOTO'

    def _attach_media(self, incident):
        """Store every uploaded file against the incident.

        Photos are resized and thumbnailed like the rest of the app; videos are
        stored as-is with a first-frame thumbnail (best-effort — a missing
        thumbnail must never lose the evidence). Uploads are validated first,
        so a rejected file 400s instead of landing on disk.
        """
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError
        from .models import IncidentMedia
        from .validators import validate_media_upload

        files = self.request.FILES.getlist('media') or self.request.FILES.getlist('images')
        declared = self.request.data.get('media_type') if hasattr(self.request.data, 'get') else None
        created = []
        for upload in files:
            media_type = self._media_type_for(upload, declared)
            try:
                validate_media_upload(upload, media_type)
            except DjangoValidationError as exc:
                raise DRFValidationError({'media': exc.messages})

            if media_type == 'VIDEO':
                thumbnail = generate_video_thumbnail(upload)
                stored = randomise_upload_name(upload)
            else:
                stored, thumbnail = process_image_pair(upload, main_size=(1600, 1600))

            created.append(IncidentMedia.objects.create(
                incident=incident,
                media_type=media_type,
                file=stored,
                thumbnail=thumbnail,
                uploaded_by=self.request.user,
            ))
        return created

    def perform_create(self, serializer):
        incident = serializer.save(reported_by=self.request.user)
        self._attach_media(incident)
        dogs = ', '.join(entry.dog.name for entry in incident.dog_entries.select_related('dog'))
        self.log_created(incident, f"Logged incident '{incident.title}' ({incident.get_severity_display().lower()})"
                                   + (f' — {dogs}' if dogs else ''))
        self._notify_new_incident(incident)

    def perform_destroy(self, instance):
        """Only a superuser can delete an incident.

        An incident is the contemporaneous account of something that went
        wrong — the thing an owner, a vet or an insurer may ask about months
        later. Any staff member can correct one (edit the write-up, add
        photos) or close it out; taking it off the books entirely is a
        deliberate, admin-level act.
        """
        if not self.request.user.is_superuser:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Only an administrator can delete an incident record.')
        self.log_deleted(instance)
        media = list(instance.media.all())
        instance.delete()
        self._delete_media_files(media)

    @staticmethod
    def _delete_media_files(media):
        """Remove the files behind rows that have gone: nothing sweeps
        incidents/, so a deleted photo of an injury stayed on disk."""
        for item in media:
            for stored in (item.file, item.thumbnail):
                if stored:
                    stored.delete(save=False)

    def _notify_new_incident(self, incident):
        """Tell the rest of the team. Staff-wide on purpose: whoever has the
        dogs next needs to know, not just the managers."""
        try:
            from .notifications import send_staff_notification
            reporter = self.request.user.first_name or self.request.user.username
            dogs = ', '.join(entry.dog.name for entry in incident.dog_entries.select_related('dog'))
            body = f"{reporter} logged '{incident.title}'"
            if dogs:
                body += f" — {dogs}"
            body += f" ({incident.get_severity_display().lower()})"
            send_staff_notification(
                'Incident logged',
                body,
                {'type': 'incident', 'id': str(incident.id), 'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
                exclude_user=self.request.user,
            )
        except Exception as e:
            print(f"Failed to send incident notification: {e}")

    @action(detail=True, methods=['post'])
    def add_media(self, request, pk=None):
        incident = self.get_object()
        created = self._attach_media(incident)
        if created:
            self.log(incident, 'PHOTO', f"Added {len(created)} file(s) to incident '{incident.title}'")
        incident = self.get_queryset().get(pk=incident.pk)
        return Response(self.get_serializer(incident).data)

    @action(detail=True, methods=['delete'], url_path='media/(?P<media_id>[0-9]+)')
    def delete_media(self, request, pk=None, media_id=None):
        incident = self.get_object()
        item = incident.media.filter(id=media_id).first()
        if item is None:
            return Response({'detail': 'Not found'}, status=404)
        item.delete()
        self._delete_media_files([item])
        self.log(incident, 'PHOTO', f"Removed a file from incident '{incident.title}'")
        incident = self.get_queryset().get(pk=incident.pk)
        return Response(self.get_serializer(incident).data)

    # ---- status / follow-up ----

    @action(detail=True, methods=['post'])
    def change_status(self, request, pk=None):
        from .models import Incident

        incident = self.get_object()
        new_status = request.data.get('status')
        if new_status not in dict(Incident.STATUS_CHOICES):
            return Response({'detail': 'Invalid status'}, status=400)

        notes = (request.data.get('resolution_notes') or '').strip()
        if incident.status == new_status and not notes:
            return Response(self.get_serializer(incident).data)

        old_status = incident.status
        incident.status = new_status
        if notes:
            incident.resolution_notes = notes
        if new_status == 'RESOLVED':
            incident.resolved_by = request.user
            incident.resolved_at = timezone.now()
        else:
            incident.resolved_by = None
            incident.resolved_at = None
        incident.save()
        self.log(
            incident, 'STATUS',
            f"Marked incident '{incident.title}' as {incident.get_status_display().lower()}" + (f': {notes}' if notes else ''),
            changes=[{'field': 'status', 'label': 'Status', 'old': dict(Incident.STATUS_CHOICES).get(old_status, old_status),
                      'new': incident.get_status_display()}] if old_status != new_status else None,
        )

        if incident.reported_by and incident.reported_by != request.user:
            try:
                from .notifications import send_push_notification
                send_push_notification(
                    incident.reported_by,
                    'Incident update',
                    f"'{incident.title}' is now {incident.get_status_display()}.",
                    {'type': 'incident', 'id': str(incident.id), 'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
                )
            except Exception as e:
                print(f"Failed to send incident status notification: {e}")

        incident = self.get_queryset().get(pk=incident.pk)
        return Response(self.get_serializer(incident).data)

    @action(detail=True, methods=['post'])
    def comment(self, request, pk=None):
        from .models import IncidentComment

        incident = self.get_object()
        text = (request.data.get('text') or '').strip()
        if not text:
            return Response({'detail': 'Text is required'}, status=400)
        IncidentComment.objects.create(incident=incident, user=request.user, text=text)
        self.log(incident, 'COMMENT', f"Commented on incident '{incident.title}': {text}")
        incident = self.get_queryset().get(pk=incident.pk)
        return Response(self.get_serializer(incident).data)

    @action(detail=True, methods=['post'])
    def owner_notified(self, request, pk=None):
        """Record that a dog's owner has been told (or un-record it).

        Body: ``{"dog": <dog id>, "notified": true}``. This only tracks the
        conversation staff had — no notification is sent to the owner from
        here, and nothing about the incident is exposed to them.
        """
        incident = self.get_object()
        dog_id = request.data.get('dog')
        entry = incident.dog_entries.filter(dog_id=dog_id).first()
        if entry is None:
            return Response({'detail': 'That dog is not on this incident.'}, status=404)
        notified = _truthy(request.data.get('notified', True))
        entry.owner_notified = notified
        entry.owner_notified_at = timezone.now() if notified else None
        entry.save(update_fields=['owner_notified', 'owner_notified_at'])
        self.log(incident, 'STATUS', dog=entry.dog,
                 summary=f"Recorded that {entry.dog.name}'s owner has {'' if notified else 'not '}been told about '{incident.title}'")
        incident = self.get_queryset().get(pk=incident.pk)
        return Response(self.get_serializer(incident).data)

    @action(detail=False, methods=['get'])
    def open_count(self, request):
        from .models import Incident
        return Response({'count': Incident.objects.exclude(status='RESOLVED').count()})


class IntakeRequestViewSet(viewsets.ModelViewSet):
    """The app's booking form: owners submit their contact details plus the
    dog(s) they want to enrol; staff approve (creating the Dog records) or
    deny. Owners can withdraw a submission while it's still pending."""
    serializer_class = IntakeRequestSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = OptInPagination
    http_method_names = ['get', 'post', 'delete', 'head', 'options']
    # Only the `certificate` action throttles (it names ScopedRateThrottle);
    # this is the bucket it shares with vaccination-certificates/.
    throttle_scope = 'certificate_upload'

    def get_queryset(self):
        base = IntakeRequest.objects.select_related('owner', 'reviewed_by').prefetch_related('dogs')
        if self.request.user.is_staff:
            return base.all()
        return base.filter(owner=self.request.user)

    def perform_create(self, serializer):
        instance = serializer.save(owner=self.request.user)

        # The form doubles as the owner's contact details, so mirror them onto
        # the profile — the profile is what staff screens read from. Pickup
        # instructions are not mirrored: they belong to the dogs the approval
        # creates (Dog.access_instructions).
        try:
            profile = instance.owner.profile
            changed = False
            for src, dest in (
                ('phone_number', 'phone_number'),
                ('address', 'address'),
            ):
                value = getattr(instance, src)
                if value and getattr(profile, dest) != value:
                    setattr(profile, dest, value)
                    changed = True
            if changed:
                profile.save()
        except UserProfile.DoesNotExist:
            pass

        # Tell managers there's a new booking form to review.
        try:
            from .notifications import notify_new_intake_request
            notify_new_intake_request(instance)
        except Exception as e:
            print(f"Failed to send push notification: {e}")
        self._log(instance, 'CREATED', f'Submitted a booking form for {self._dog_names(instance)}')

    @staticmethod
    def _dog_names(instance):
        return ', '.join(d.name for d in instance.dogs.all()) or 'no dogs'

    def _log(self, instance, action, summary):
        log_activity('COMMS', person(instance.owner), action=action, summary=summary,
                     actor=self.request.user, source='BOOKING_FORM')

    @action(detail=True, methods=['post'], parser_classes=[MultiPartParser, FormParser],
            throttle_classes=[ScopedRateThrottle])
    def certificate(self, request, pk=None):
        """Attach the vet's certificate to one dog on a pending booking form:
        multipart ``dog`` (the IntakeDog id) and ``file``, optionally
        ``vaccination_date``. The form is JSON, so the file follows it in its
        own request; the app sends one per dog straight after submitting.
        Same preparation and limits as ``vaccination-certificates/``; a second
        upload for the same dog replaces the first. Owner of the form or
        staff, while it is pending."""
        from .certificates import CertificateRejected, prepare_certificate, safe_original_filename
        instance = self.get_object()
        if instance.status != 'PENDING':
            return Response({'detail': 'This booking form has already been reviewed.'}, status=400)
        try:
            intake_dog = instance.dogs.get(pk=int(request.data.get('dog')))
        except (TypeError, ValueError, IntakeDog.DoesNotExist):
            return Response({'dog': ['Which dog on the form is this certificate for?']}, status=400)
        upload = request.FILES.get('file')
        if upload is None:
            return Response({'file': ['Attach a PDF or a photo of the certificate.']}, status=400)
        try:
            prepared = prepare_certificate(upload)
        except CertificateRejected as exc:
            return Response({'file': [str(exc)]}, status=400)
        vaccination_date = request.data.get('vaccination_date')
        if vaccination_date:
            from rest_framework.fields import DateField
            try:
                intake_dog.last_vaccination_date = DateField().to_internal_value(vaccination_date)
            except DRFValidationError as exc:
                return Response({'vaccination_date': exc.detail}, status=400)

        if intake_dog.certificate_file:
            intake_dog.certificate_file.delete(save=False)
        intake_dog.certificate_file.save(prepared.file.name, prepared.file, save=False)
        intake_dog.certificate_original_filename = safe_original_filename(getattr(upload, 'name', ''))
        intake_dog.certificate_content_type = prepared.content_type
        intake_dog.certificate_size_bytes = prepared.file.size
        intake_dog.save()
        self._log(instance, 'UPDATED',
                  f"Attached {intake_dog.name}'s vaccination certificate to their booking form")
        # Re-read: the instance's prefetched dogs predate the save.
        return Response(self.get_serializer(self.get_object()).data)

    def perform_destroy(self, instance):
        for intake_dog in instance.dogs.all():
            intake_dog.discard_certificate_file()
        # Owners can withdraw their own form only while it's pending; staff can
        # delete anything (e.g. clearing out duplicates).
        if not self.request.user.is_staff and instance.status != 'PENDING':
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Only staff can delete a booking form that has been reviewed.')
        dogs = self._dog_names(instance)
        self._log(instance, 'DELETED',
                  f"Deleted {person(instance.owner)}'s booking form for {dogs}" if self.request.user.is_staff
                  else f'Withdrew their booking form for {dogs}')
        instance.delete()

    @action(detail=False, methods=['get'])
    def pending_count(self, request):
        """How many booking forms and link requests await review — the app's
        Booking Forms badge beside the bell. Owners get 0 rather than a 403
        so the one call serves everyone."""
        if not request.user.is_staff:
            return Response({'count': 0})
        forms = IntakeRequest.objects.filter(status='PENDING').count()
        links = DogLinkRequest.objects.filter(status='PENDING').count()
        # One badge covers both ways a client asks for a dog on their
        # account — a new-dog booking form and a link-my-dog request — since
        # the same screen reviews both.
        return Response({'count': forms + links, 'booking_forms': forms, 'link_requests': links})

    def _notify_owner_status(self, instance, approved):
        try:
            from .notifications import send_push_notification
            dog_names = ', '.join(d.name for d in instance.dogs.all())
            if approved:
                title = 'Booking Form Approved'
                body = f"Welcome aboard! {dog_names} {'have' if instance.dogs.count() > 1 else 'has'} been added to daycare."
                without = [d.name for d in instance.dogs.all()
                           if d.created_dog_id and not d.created_dog.vaccination_certificates.exists()]
                if without:
                    body += (f" Please add {', '.join(without)}'s vaccination certificate in the app"
                             " — we need it for our licence records.")
            else:
                title = 'Booking Form Update'
                body = f"Your booking form for {dog_names} was not approved."
                if instance.denial_reason:
                    body += f" Reason: {instance.denial_reason}"
            data = {
                'type': 'intake_request_update',
                'id': str(instance.id),
                'click_action': 'FLUTTER_NOTIFICATION_CLICK',
            }
            send_push_notification(instance.owner, title, body, data, category='bookings')
        except Exception as e:
            print(f"Failed to send push notification: {e}")

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        """Approve a pending booking form, creating a Dog for each entry."""
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Only staff can approve booking forms')

        self.get_object()  # 404 and scoping, before any lock is taken

        # One transaction, with the form row locked and its status re-read
        # under the lock. Approval creates a Dog per entry, so two approvals
        # racing (a double tap, the app retrying a slow reply, two members of
        # staff) each used to pass the PENDING check and each create every
        # dog; and a failure part-way left some dogs created on a form still
        # PENDING, which the retry then duplicated.
        from django.db import transaction
        from django.utils import timezone
        filed = []
        with transaction.atomic():
            # Unjoined: PostgreSQL won't lock the nullable side of the
            # reviewed_by outer join that get_queryset() adds.
            instance = IntakeRequest.objects.select_for_update().get(pk=pk)
            if instance.status != 'PENDING':
                return Response({'detail': 'This booking form has already been reviewed.'}, status=400)

            for intake_dog in instance.dogs.all():
                with acting_as(request.user, 'BOOKING_FORM'):
                    dog = Dog.objects.create(
                        owner=instance.owner,
                        name=intake_dog.name,
                        sex=intake_dog.sex,
                        date_of_birth=intake_dog.date_of_birth,
                        is_spayed=intake_dog.is_spayed,
                        food_instructions=intake_dog.food_instructions or None,
                        medical_notes=intake_dog.medical_notes or None,
                        registered_vet=intake_dog.registered_vet or None,
                        address=instance.address or None,
                        postcode=instance.postcode,
                        access_instructions=instance.pickup_instructions or None,
                        contact_number=instance.phone_number,
                        emergency_contact_number=instance.emergency_contact_number,
                        daycare_days=intake_dog.daycare_days,
                        schedule_type=intake_dog.schedule_type,
                        fortnightly_start_date=intake_dog.fortnightly_start_date,
                        last_vaccination_date=intake_dog.last_vaccination_date,
                        last_flea_treatment_date=intake_dog.last_flea_treatment_date,
                        last_worm_treatment_date=intake_dog.last_worm_treatment_date,
                        consents=intake_dog.consents,
                        enrichment_plan=intake_dog.enrichment_plan,
                    )
                intake_dog.created_dog = dog
                intake_dog.save(update_fields=['created_dog'])
                if self._file_intake_certificate(intake_dog, dog):
                    filed.append(intake_dog)

            instance.status = 'APPROVED'
            instance.reviewed_by = request.user
            instance.reviewed_at = timezone.now()
            instance.save()
            self._log(instance, 'APPROVED', f"Approved {person(instance.owner)}'s booking form for {self._dog_names(instance)}")

        # Only once the approval has committed: deleting a file can't be
        # rolled back, and a form put back to PENDING must still have its
        # certificates to file next time.
        for intake_dog in filed:
            intake_dog.discard_certificate_file()

        instance = self.get_object()
        self._notify_owner_status(instance, approved=True)
        return Response(self.get_serializer(instance).data)

    def _file_intake_certificate(self, intake_dog, dog):
        """Turn the certificate attached to the form into the new dog's
        VaccinationCertificate (uploaded by the owner, dated from the form).
        Returns True when there was one; the caller then drops the intake
        copy (``discard_certificate_file``) after its transaction commits —
        private-media/ is never swept."""
        if not intake_dog.certificate_file:
            return False
        with intake_dog.certificate_file.open('rb') as source:
            content = ContentFile(source.read(), name=os.path.basename(intake_dog.certificate_file.name))
        certificate = VaccinationCertificate(
            dog=dog,
            vaccination_date=intake_dog.last_vaccination_date,
            original_filename=intake_dog.certificate_original_filename,
            content_type=intake_dog.certificate_content_type,
            size_bytes=intake_dog.certificate_size_bytes,
            uploaded_by=intake_dog.request.owner,
        )
        certificate.file.save(content.name, content, save=False)
        certificate.save()
        log_change(dog, action='VACCINATION', actor=self.request.user,
                   summary='Filed the vaccination certificate from the booking form')
        return True

    @action(detail=True, methods=['post'])
    def deny(self, request, pk=None):
        """Deny a pending booking form, optionally with a reason for the owner."""
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Only staff can deny booking forms')

        instance = self.get_object()
        if instance.status != 'PENDING':
            return Response({'detail': 'This booking form has already been reviewed.'}, status=400)

        from django.utils import timezone
        for intake_dog in instance.dogs.all():
            intake_dog.discard_certificate_file()
        instance.status = 'DENIED'
        instance.denial_reason = (request.data.get('reason') or '').strip()
        instance.reviewed_by = request.user
        instance.reviewed_at = timezone.now()
        instance.save()
        self._log(instance, 'DENIED', f"Denied {person(instance.owner)}'s booking form for {self._dog_names(instance)}"
                                      + (f': {instance.denial_reason}' if instance.denial_reason else ''))

        self._notify_owner_status(instance, approved=False)
        return Response(self.get_serializer(instance).data)


class DogLinkRequestViewSet(viewsets.ModelViewSet):
    """Link my dog: a client whose dog already comes to daycare asks for it
    to be attached to their account. Staff pick the matching Dog and approve
    (setting it as the owner, or adding a co-owner when the dog already has
    one) or deny. Owners can withdraw a request while it's still pending."""
    serializer_class = DogLinkRequestSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = OptInPagination
    http_method_names = ['get', 'post', 'delete', 'head', 'options']

    def get_queryset(self):
        base = DogLinkRequest.objects.select_related('owner', 'reviewed_by', 'dog')
        if self.request.user.is_staff:
            return base.all()
        return base.filter(owner=self.request.user)

    def perform_create(self, serializer):
        instance = serializer.save(owner=self.request.user)

        # The number is what staff will ring, so keep it on the profile too —
        # but only fill a gap; the booking form is the place that overwrites.
        try:
            profile = instance.owner.profile
            if instance.phone_number and not profile.phone_number:
                profile.phone_number = instance.phone_number
                profile.save(update_fields=['phone_number'])
        except UserProfile.DoesNotExist:
            pass

        try:
            from .notifications import notify_new_dog_link_request
            notify_new_dog_link_request(instance)
        except Exception as e:
            print(f"Failed to send push notification: {e}")
        self._log(instance, 'CREATED', f'Asked for {instance.dog_name} to be linked to their account')

    def _log(self, instance, action, summary, dog=None):
        log_activity('CLIENTS', person(instance.owner), action=action, summary=summary,
                     actor=self.request.user, dog=dog, source='LINK_REQUEST')

    def perform_destroy(self, instance):
        if not self.request.user.is_staff and instance.status != 'PENDING':
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Only staff can delete a link request that has been reviewed.')
        self._log(instance, 'DELETED',
                  f"Deleted {person(instance.owner)}'s link request for {instance.dog_name}" if self.request.user.is_staff
                  else f'Withdrew their link request for {instance.dog_name}')
        instance.delete()

    @action(detail=False, methods=['get'])
    def pending_count(self, request):
        """Link requests awaiting review. The badge uses intake-requests'
        pending_count, which already folds this in; this is for callers that
        want the one number."""
        if not request.user.is_staff:
            return Response({'count': 0})
        return Response({'count': DogLinkRequest.objects.filter(status='PENDING').count()})

    def _notify_owner_status(self, instance, approved):
        try:
            from .notifications import send_push_notification
            data = {
                'type': 'dog_link_request_update',
                'id': str(instance.id),
                'approved': 'true' if approved else 'false',
                'click_action': 'FLUTTER_NOTIFICATION_CLICK',
            }
            if approved:
                title = 'Dog Linked'
                body = f"{instance.dog.name} is now on your account."
                if instance.dog.certificate_state()[0] != Dog.CERTIFICATE_OK:
                    body += (f" Please add {instance.dog.name}'s vaccination certificate in the app"
                             " — we need it for our licence records.")
                data['dog_id'] = str(instance.dog_id)
            else:
                title = 'Link Request Update'
                body = f"We couldn't link {instance.dog_name} to your account."
                if instance.denial_reason:
                    body += f" Reason: {instance.denial_reason}"
            send_push_notification(instance.owner, title, body, data, category='bookings')
        except Exception as e:
            print(f"Failed to send push notification: {e}")

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        """Approve a pending link request against the dog staff chose
        (``dog``: a Dog id). An ownerless dog gets the client as its owner;
        a dog that already has one gets the client as a co-owner."""
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Only staff can approve link requests')

        self.get_object()  # 404 and scoping, before any lock is taken

        # Request and dog are locked and re-read together, so two approvals
        # at once can't both act on a PENDING request, and two requests for
        # one ownerless dog can't each make their client its owner.
        from django.db import transaction
        from django.utils import timezone
        with transaction.atomic():
            # Unjoined: PostgreSQL won't lock the nullable side of the outer
            # joins get_queryset() adds.
            instance = DogLinkRequest.objects.select_for_update().get(pk=pk)
            if instance.status != 'PENDING':
                return Response({'detail': 'This link request has already been reviewed.'}, status=400)

            try:
                dog = Dog.objects.select_for_update().get(pk=int(request.data.get('dog')))
            except (TypeError, ValueError, Dog.DoesNotExist):
                return Response({'dog': 'Choose which dog to link.'}, status=400)

            owner = instance.owner
            with acting_as(request.user, 'LINK_REQUEST'):
                if dog.owner_id is None:
                    dog.owner = owner
                    how = 'as owner'
                elif dog.owner_id == owner.id or dog.additional_owners.filter(pk=owner.pk).exists():
                    how = 'already linked'
                else:
                    dog.additional_owners.add(owner)
                    how = 'as co-owner'
                # Staff may have left the number blank; the client just gave it.
                if not dog.contact_number and instance.phone_number:
                    dog.contact_number = instance.phone_number
                dog.save()

            instance.status = 'APPROVED'
            instance.dog = dog
            instance.reviewed_by = request.user
            instance.reviewed_at = timezone.now()
            instance.save()
            self._log(instance, 'APPROVED', f"Linked {dog.name} to {person(owner)} ({how})", dog=dog)

        self._notify_owner_status(instance, approved=True)
        return Response(self.get_serializer(instance).data)

    @action(detail=True, methods=['post'])
    def deny(self, request, pk=None):
        """Deny a pending link request, optionally with a reason for the owner."""
        if not request.user.is_staff:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Only staff can deny link requests')

        instance = self.get_object()
        if instance.status != 'PENDING':
            return Response({'detail': 'This link request has already been reviewed.'}, status=400)

        from django.utils import timezone
        instance.status = 'DENIED'
        instance.denial_reason = (request.data.get('reason') or '').strip()
        instance.reviewed_by = request.user
        instance.reviewed_at = timezone.now()
        instance.save()
        self._log(instance, 'DENIED', f"Denied {person(instance.owner)}'s link request for {instance.dog_name}"
                                      + (f': {instance.denial_reason}' if instance.denial_reason else ''))

        self._notify_owner_status(instance, approved=False)
        return Response(self.get_serializer(instance).data)


# =============================================================================
# CUSTOMER PAYMENTS (monthly invoices + Xero)
# =============================================================================

class IsPaymentsManager(BasePermission):
    """Staff with profile.can_manage_payments (superusers always allowed)."""

    def has_permission(self, request, view):
        user = request.user
        if not (user.is_authenticated and user.is_staff):
            return False
        if user.is_superuser:
            return True
        return getattr(getattr(user, 'profile', None), 'can_manage_payments', False)


def _user_can_manage_payments(user):
    if user.is_superuser:
        return True
    return user.is_staff and getattr(getattr(user, 'profile', None), 'can_manage_payments', False)


#: The largest single amount any money field here takes — every one is a
#: DecimalField(max_digits=6, decimal_places=2) or an invoice line.
MAX_MONEY_AMOUNT = Decimal('9999.99')
#: An identical manual payment inside this window is taken for a repeat of
#: the same press (see InvoiceViewSet.record_payment).
PAYMENT_REPEAT_WINDOW_SECONDS = 60
#: How long an invoice may sit in SENDING before a void is allowed. A send is
#: a few seconds of Xero calls; one still SENDING after this was stranded by a
#: restart mid-push, and voiding is the only way out of that state.
SENDING_VOID_GRACE_MINUTES = 5


def _parse_money(value, *, allow_negative=False, maximum=MAX_MONEY_AMOUNT):
    """An amount of money from a request, or ``ValueError``.

    The one place a client-supplied amount becomes a ``Decimal``: finite
    (``Decimal('NaN')`` and ``'Infinity'`` both parse, then blow up on the
    first comparison or at the database), rounded half-up to pence, and
    within ``±maximum``. Negative only when the caller says so (a discount
    line). Every money endpoint goes through it so none of them can 500 on,
    or store, a value the next one would choke on.
    """
    from decimal import InvalidOperation, ROUND_HALF_UP

    if isinstance(value, bool) or value is None:
        raise ValueError('Enter a valid amount.')
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('Enter a valid amount.')
    if not amount.is_finite():
        raise ValueError('Enter a valid amount.')
    if abs(amount) > maximum:
        raise ValueError(f'Enter an amount up to £{maximum}.')
    amount = amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if amount < 0 and not allow_negative:
        raise ValueError('Enter a valid amount.')
    return amount


def _int_param(params, name):
    """An optional integer query parameter: None when absent, a 400 when it
    isn't a number — it used to reach the ORM as typed and 500 there."""
    raw = params.get(name)
    if raw in (None, ''):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        from rest_framework.exceptions import ValidationError
        raise ValidationError({name: 'Must be a whole number.'})


def _date_param(params, name):
    """An optional YYYY-MM-DD query parameter, on the same terms."""
    from datetime import date as date_cls
    raw = params.get(name)
    if raw in (None, ''):
        return None
    try:
        return date_cls.fromisoformat(raw)
    except (TypeError, ValueError):
        from rest_framework.exceptions import ValidationError
        raise ValidationError({name: 'Use YYYY-MM-DD.'})


class InvoiceViewSet(viewsets.ReadOnlyModelViewSet):
    """Monthly customer invoices.

    Owners list/retrieve their own sent invoices (drafts stay staff-side until
    reviewed) and fetch the online payment URL. Staff with can_manage_payments
    see everything and drive the workflow through actions — invoices are never
    free-form edited, so the base viewset is read-only.
    """
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        from .serializers import InvoiceSerializer
        return InvoiceSerializer

    def get_queryset(self):
        from .models import Invoice

        qs = Invoice.objects.select_related('customer__profile', 'billed_dog').prefetch_related('lines__dog', 'payments__recorded_by')
        if _user_can_manage_payments(self.request.user):
            params = self.request.query_params
            year, month = _int_param(params, 'year'), _int_param(params, 'month')
            customer = _int_param(params, 'customer')
            if year is not None:
                qs = qs.filter(period_year=year)
            if month is not None:
                qs = qs.filter(period_month=month)
            if params.get('status'):
                qs = qs.filter(status=params['status'].upper())
            if customer is not None:
                qs = qs.filter(customer_id=customer)
            return qs
        # Owners: own invoices only, and never unreviewed drafts.
        # SENDING is a draft that is mid-push to Xero — not yet the customer's.
        return qs.filter(customer=self.request.user).exclude(status__in=('DRAFT', 'SENDING'))

    def _require_manager(self):
        if not _user_can_manage_payments(self.request.user):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('You do not have permission to manage payments.')

    @staticmethod
    def _label(invoice):
        return f'invoice #{invoice.id} for {invoice.billed_name} ({invoice.period_label})'

    def _log(self, invoice, action, summary, changes=None):
        log_activity('BILLING', f'Invoice #{invoice.id} — {invoice.billed_name}', action=action,
                     summary=summary, actor=self.request.user, changes=changes)

    @staticmethod
    def _parse_period(request):
        try:
            year = int(request.data.get('year'))
            month = int(request.data.get('month'))
        except (TypeError, ValueError):
            return None, None
        if not (1 <= month <= 12) or not (2000 <= year <= 2100):
            return None, None
        return year, month

    @action(detail=False, methods=['post'])
    def generate(self, request):
        """Generate draft invoices for a month from attendance records.

        Optional ``customer`` (user id) restricts generation to one client,
        and ``dog`` (dog id) raises the month for one dog in the dog's name —
        the route for the customers who aren't on the app: the draft lands in
        Xero, where the business assigns the customer and sends it. Both
        single forms bypass billing mode; the bulk form only bills APP-mode
        customers and reports MANUAL ones in ``manual``. Drafts are raised in
        Xero as drafts when it is connected.
        """
        from . import billing
        from .models import Dog

        self._require_manager()
        year, month = self._parse_period(request)
        if year is None:
            return Response({'detail': 'Provide a valid year and month.'}, status=400)
        customer = None
        if request.data.get('customer'):
            try:
                customer = User.objects.get(pk=request.data['customer'])
            except (User.DoesNotExist, ValueError, TypeError):
                return Response({'customer': 'No such customer.'}, status=400)
        dog = None
        if request.data.get('dog'):
            try:
                dog = Dog.objects.get(pk=request.data['dog'])
            except (Dog.DoesNotExist, ValueError, TypeError):
                return Response({'dog': 'No such dog.'}, status=400)
        if customer is not None and dog is not None:
            return Response({'detail': 'Generate for a customer or a dog, not both.'}, status=400)
        created, skipped, manual = billing.generate_invoices_for_month(
            year, month, created_by=request.user, customer=customer, dog=dog)
        import calendar as _calendar
        period = f'{_calendar.month_name[month]} {year}'
        scope = f' for {person(customer)}' if customer else f' for {dog.name}' if dog else ''
        log_activity('BILLING', f'Invoices {period}', action='CREATED', actor=request.user,
                     summary=f'Generated {len(created)} draft invoice(s) for {period}{scope}'
                             + (f' ({skipped} skipped)' if skipped else ''))
        return Response({
            'created': len(created),
            'skipped': skipped,
            'manual': manual,
            'invoices': [inv.id for inv in created],
            'in_xero': sum(1 for inv in created if inv.xero_invoice_id),
        })

    @action(detail=True, methods=['post'])
    def send(self, request, pk=None):
        """Send a draft invoice: notify the owner and push to Xero."""
        from . import billing

        self._require_manager()
        invoice = self.get_object()
        if invoice.status != 'DRAFT':
            return Response({'detail': 'Only draft invoices can be sent.'}, status=400)
        try:
            billing.send_invoice(invoice, user=request.user)
        except billing.XeroSendFailed as exc:
            # The invoice is back in DRAFT — say so rather than reporting success
            # for something the customer will never receive.
            return Response({'detail': str(exc), 'code': 'xero_send_failed'}, status=502)
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=400)
        invoice.refresh_from_db()
        self._log(invoice, 'STATUS', f'Sent {self._label(invoice)}, £{invoice.total}')
        return Response(self.get_serializer(invoice).data)

    @action(detail=False, methods=['post'])
    def send_all(self, request):
        """Send every draft invoice for a period.

        Reports per-invoice outcomes. One customer's Xero failure must not abort
        the batch and leave the rest unsent with no record of how far it got.
        """
        from . import billing
        from .models import Invoice

        self._require_manager()
        year, month = self._parse_period(request)
        if year is None:
            return Response({'detail': 'Provide a valid year and month.'}, status=400)
        drafts = Invoice.objects.filter(status='DRAFT', period_year=year, period_month=month)
        sent = 0
        failed = []
        for invoice in drafts:
            try:
                billing.send_invoice(invoice, user=request.user)
                sent += 1
            except (billing.XeroSendFailed, ValueError) as exc:
                failed.append({
                    'invoice': invoice.id,
                    'customer': invoice.billed_name,
                    'detail': str(exc),
                })
        import calendar as _calendar
        period = f'{_calendar.month_name[month]} {year}'
        if sent or failed:
            log_activity('BILLING', f'Invoices {period}', action='STATUS', actor=request.user,
                         summary=f'Sent {sent} invoice(s) for {period}' + (f', {len(failed)} failed' if failed else ''))
        return Response({'sent': sent, 'failed': failed})

    @action(detail=True, methods=['post'])
    def regenerate(self, request, pk=None):
        """Rebuild a draft invoice's lines from current attendance data."""
        from . import billing

        self._require_manager()
        invoice = self.get_object()
        if invoice.status != 'DRAFT':
            return Response({'detail': 'Only draft invoices can be regenerated.'}, status=400)
        billing.regenerate_draft(invoice)
        self._log(invoice, 'UPDATED', f'Regenerated {self._label(invoice)}, now £{invoice.total}')
        return Response(self.get_serializer(invoice).data)

    @action(detail=True, methods=['post'])
    def record_payment(self, request, pk=None):
        """Record a manual payment (cash/bank transfer) against an invoice."""
        from decimal import Decimal, InvalidOperation
        from datetime import date as date_cls
        from . import billing
        from .models import PaymentRecord

        self._require_manager()
        invoice = self.get_object()
        if invoice.status in ('DRAFT', 'VOID'):
            return Response({'detail': 'Payments can only be recorded against sent invoices.'}, status=400)

        try:
            amount = _parse_money(request.data.get('amount'), maximum=Decimal('99999.99'))
        except ValueError:
            return Response({'amount': 'Enter a valid amount.'}, status=400)
        if amount <= 0:
            return Response({'amount': 'Amount must be greater than zero.'}, status=400)

        method = request.data.get('method', 'CASH')
        if method not in dict(PaymentRecord.METHOD_CHOICES):
            return Response({'method': 'Invalid payment method.'}, status=400)

        # Today in the UK, not UTC: for the first hour of a summer day the two
        # differ, and the payment would be dated yesterday.
        payment_date = timezone.localdate()
        if request.data.get('payment_date'):
            try:
                payment_date = date_cls.fromisoformat(str(request.data['payment_date']))
            except ValueError:
                return Response({'payment_date': 'Enter a valid date (YYYY-MM-DD).'}, status=400)

        # The invoice row is locked for the checks *and* the write, so two
        # requests can't both read the same balance. What is refused:
        #   * anything but SENT / PART_PAID — a PAID invoice has nothing left
        #     to pay, and SENDING is mid-push to Xero, where the payment
        #     would be stored but never reflected in the status;
        #   * more than is outstanding, which used to leave amount_paid above
        #     the total and the dashboard's outstanding figure negative;
        #   * the same amount by the same method from the same person within
        #     a minute — the double tap, or the app retrying a reply it timed
        #     out waiting for. Each repeat was a second PaymentRecord and a
        #     second payment in Xero. ``confirm_duplicate`` says it is real.
        from datetime import timedelta
        from django.db import transaction
        from .models import Invoice
        with transaction.atomic():
            invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
            if invoice.status not in ('SENT', 'PART_PAID'):
                return Response(
                    {'detail': 'This invoice is already paid in full.' if invoice.status == 'PAID'
                     else 'Payments can only be recorded against sent invoices.'},
                    status=400)
            paid = invoice.payments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
            outstanding = invoice.total - paid
            if amount > outstanding:
                return Response(
                    {'amount': f'Only £{outstanding:.2f} is outstanding on this invoice.',
                     'code': 'exceeds_balance', 'balance': f'{outstanding:.2f}'},
                    status=400)
            repeated = invoice.payments.filter(
                amount=amount, method=method, source='MANUAL', recorded_by=request.user,
                created_at__gte=timezone.now() - timedelta(seconds=PAYMENT_REPEAT_WINDOW_SECONDS),
            ).exists()
            if repeated and not _truthy(request.data.get('confirm_duplicate')):
                return Response(
                    {'detail': f'A £{amount:.2f} payment was recorded on this invoice a moment ago. '
                               'If this is a second payment, wait a minute and record it again.',
                     'code': 'duplicate_payment'},
                    status=400)
            billing.record_manual_payment(
                invoice, amount, method,
                payment_date=payment_date,
                recorded_by=request.user,
                notes=(request.data.get('notes') or '')[:255],
            )
        invoice.refresh_from_db()
        self._log(invoice, 'COMPLETED',
                  f'Recorded a £{amount:.2f} {dict(PaymentRecord.METHOD_CHOICES).get(method, method).lower()} payment '
                  f'against {self._label(invoice)}, now {invoice.get_status_display().lower()}')
        return Response(self.get_serializer(invoice).data)

    @action(detail=True, methods=['post'])
    def void(self, request, pk=None):
        """Void an invoice (any status except PAID).

        Best-effort mirrors the void into Xero. Xero refuses to void invoices
        that already have payments applied — the response says whether the
        Xero copy was voided so staff know if a manual credit is needed.
        """
        from . import xero
        from .models import XeroConnection

        self._require_manager()
        invoice = self.get_object()
        if invoice.status == 'PAID':
            return Response({'detail': 'A paid invoice cannot be voided.'}, status=400)
        # SENDING is send_invoice's claim on the row while it talks to Xero.
        # Voiding underneath it lost the race the other way round: the send
        # finished, wrote SENT over the VOID, and the customer was emailed an
        # invoice staff had just withdrawn. Wait for the send to land (it is
        # SENT or back to DRAFT within seconds) and void that. A claim older
        # than the grace period was abandoned by a restart and can go.
        if invoice.status == 'SENDING':
            from datetime import timedelta
            if invoice.updated_at > timezone.now() - timedelta(minutes=SENDING_VOID_GRACE_MINUTES):
                return Response(
                    {'detail': 'This invoice is being sent right now. Try again in a moment.',
                     'code': 'invoice_sending'},
                    status=409)
        # A PART_PAID invoice used to void freely. Because the period's unique
        # constraints and generate_invoices_for_month both ignore VOID rows, the
        # month could then be regenerated at full price while the payments that
        # had already been collected stayed attached to the dead invoice —
        # money vanishes from the totals and the customer is chased for the lot.
        # Require an explicit acknowledgement, and say how much is at stake.
        collected = invoice.payments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        if collected > 0 and not _truthy(request.data.get('confirm_discard_payments')):
            return Response(
                {
                    'detail': (
                        f'£{collected} has already been recorded against this invoice. '
                        'Voiding it will leave that payment attached to a void invoice — '
                        'raise a credit note or move the payment first. '
                        'Send confirm_discard_payments=true to void anyway.'
                    ),
                    'code': 'invoice_has_payments',
                    'amount_paid': str(collected),
                },
                status=400,
            )
        # A draft is DELETED in Xero rather than VOIDED — Xero refuses to
        # void an unapproved invoice.
        was_draft = invoice.status in ('DRAFT', 'SENDING')
        invoice.status = 'VOID'
        invoice.save(update_fields=['status', 'updated_at'])

        xero_voided = False
        xero_error = ''
        if invoice.xero_invoice_id and XeroConnection.load().is_connected:
            try:
                xero.void_invoice(invoice.xero_invoice_id, draft=was_draft)
                xero_voided = True
                invoice.xero_sync_error = ''
            except xero.XeroError as exc:
                xero_error = str(exc)
                invoice.xero_sync_error = f'Void failed in Xero: {exc}'
            invoice.save(update_fields=['xero_sync_error', 'updated_at'])

        self._log(invoice, 'STATUS', f'Voided {self._label(invoice)}'
                  + (' (also voided in Xero)' if xero_voided else f' (Xero: {xero_error})' if xero_error else ''))
        data = self.get_serializer(invoice).data
        data['xero_voided'] = xero_voided
        if xero_error:
            data['xero_void_error'] = xero_error
        return Response(data)

    @action(detail=True, methods=['post'])
    def add_line(self, request, pk=None):
        """Add a one-off charge or discount line to a draft invoice."""
        from decimal import Decimal, InvalidOperation
        from . import billing

        self._require_manager()
        invoice = self.get_object()
        try:
            amount = _parse_money(request.data.get('amount'), allow_negative=True)
        except ValueError as exc:
            return Response({'amount': str(exc)}, status=400)
        try:
            billing.add_adjustment(invoice, request.data.get('description', ''), amount)
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=400)
        invoice.refresh_from_db()
        self._log(invoice, 'UPDATED', f"Added a £{amount:.2f} line '{request.data.get('description', '')}' to {self._label(invoice)}")
        return Response(self.get_serializer(invoice).data)

    @action(detail=True, methods=['post'])
    def remove_line(self, request, pk=None):
        """Remove a staff-entered adjustment line from a draft invoice."""
        from . import billing

        self._require_manager()
        invoice = self.get_object()
        try:
            billing.remove_adjustment(invoice, request.data.get('line_id'))
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=400)
        invoice.refresh_from_db()
        self._log(invoice, 'UPDATED', f'Removed a line from {self._label(invoice)}')
        return Response(self.get_serializer(invoice).data)

    @action(detail=True, methods=['post'])
    def push_to_xero(self, request, pk=None):
        """Retry pushing an invoice to Xero after a failed/missing push (and,
        for a sent invoice, the follow-up Xero email if it hasn't gone out
        yet). A draft is raised in Xero as a draft."""
        from . import billing

        self._require_manager()
        invoice = self.get_object()
        if invoice.status in ('SENDING', 'VOID'):
            return Response({'detail': 'This invoice cannot be pushed to Xero.'}, status=400)
        if invoice.status == 'DRAFT':
            ok = billing.push_draft_to_xero(invoice)
        else:
            ok = billing.push_invoice_to_xero(invoice)
            if ok:
                billing.email_invoice_from_xero(invoice)
        invoice.refresh_from_db()
        if ok:
            self._log(invoice, 'UPDATED', f'Pushed {self._label(invoice)} to Xero')
        data = self.get_serializer(invoice).data
        data['pushed'] = ok
        return Response(data)

    @action(detail=False, methods=['post'])
    def sync_xero(self, request):
        """Pull payment status for open invoices back from Xero now."""
        from . import billing

        self._require_manager()
        counts = billing.sync_invoices_from_xero()
        return Response(counts)

    @action(detail=True, methods=['get'])
    def pay_url(self, request, pk=None):
        """The Xero online-invoice URL the owner pays through."""
        from . import xero
        from .models import XeroConnection

        invoice = self.get_object()  # queryset already scopes owners to their own
        if invoice.status in ('DRAFT', 'VOID', 'PAID'):
            return Response({'detail': 'Online payment is not available for this invoice.'}, status=404)
        if not invoice.xero_online_url and invoice.xero_invoice_id and XeroConnection.load().is_connected:
            try:
                invoice.xero_online_url = xero.get_online_invoice_url(invoice.xero_invoice_id)
                if invoice.xero_online_url:
                    invoice.save(update_fields=['xero_online_url', 'updated_at'])
            except xero.XeroError:
                pass
        if not invoice.xero_online_url:
            return Response({'detail': 'Online payment is not available for this invoice.'}, status=404)
        return Response({'url': invoice.xero_online_url})

    @action(detail=False, methods=['get'])
    def summary(self, request):
        """Aggregate stats for the staff payments dashboard, optionally
        filtered to one period via ?year=&month=."""
        from decimal import Decimal
        from django.db.models import Count, Q, Sum
        from django.utils import timezone
        from .models import Invoice

        self._require_manager()
        qs = Invoice.objects.exclude(status='VOID')
        params = request.query_params
        year, month = _int_param(params, 'year'), _int_param(params, 'month')
        if year is not None:
            qs = qs.filter(period_year=year)
        if month is not None:
            qs = qs.filter(period_month=month)
        # The UK date: due dates are UK dates, and for the first hour of a
        # summer day UTC is still on yesterday.
        today = timezone.localdate()
        agg = qs.aggregate(
            draft=Count('id', filter=Q(status='DRAFT')),
            sent=Count('id', filter=Q(status='SENT')),
            part_paid=Count('id', filter=Q(status='PART_PAID')),
            paid=Count('id', filter=Q(status='PAID')),
            overdue_count=Count('id', filter=Q(status__in=('SENT', 'PART_PAID'), due_date__lt=today)),
            total_billed=Sum('total', filter=~Q(status='DRAFT')),
            total_collected=Sum('amount_paid', filter=~Q(status='DRAFT')),
        )
        billed = agg['total_billed'] or Decimal('0.00')
        collected = agg['total_collected'] or Decimal('0.00')
        return Response({
            'draft': agg['draft'], 'sent': agg['sent'],
            'part_paid': agg['part_paid'], 'paid': agg['paid'],
            'overdue_count': agg['overdue_count'],
            'total_billed': billed, 'total_collected': collected,
            'total_outstanding': billed - collected,
        })


@api_view(['GET'])
@perm_classes([IsAuthenticated])
def xero_status(request):
    """Xero connection status for the superuser settings screen."""
    from . import xero
    from .models import XeroConnection

    if not request.user.is_superuser:
        return Response({'detail': 'Only superusers can manage the Xero connection.'}, status=403)
    conn = XeroConnection.load()
    return Response({
        'configured': xero.is_configured(),
        'connected': conn.is_connected,
        'tenant_name': conn.tenant_name,
        'connected_at': conn.connected_at,
        'redirect_uri': getattr(settings, 'XERO_REDIRECT_URI', ''),
    })


@api_view(['POST'])
@perm_classes([IsAuthenticated])
def xero_connect(request):
    """Start the one-time Xero consent flow; returns the URL to open in a
    browser. The redirect back lands on xero_callback."""
    from . import xero

    if not request.user.is_superuser:
        return Response({'detail': 'Only superusers can manage the Xero connection.'}, status=403)
    if not xero.is_configured() or not getattr(settings, 'XERO_REDIRECT_URI', ''):
        return Response({'detail': 'Set XERO_CLIENT_ID, XERO_CLIENT_SECRET and XERO_REDIRECT_URI on the server first.'}, status=400)
    return Response({'authorize_url': xero.build_authorize_url()})


@api_view(['GET'])
@perm_classes([AllowAny])
def xero_callback(request):
    """Xero's browser redirect after consent. Arrives with no app session, so
    the single-use state token stored by xero_connect authenticates it. Plain
    HTML response — this renders in the superuser's browser, not the app."""
    from django.http import HttpResponse
    from . import xero

    error = request.query_params.get('error')
    if error:
        return HttpResponse('<h3>Xero connection cancelled.</h3><p>You can close this window.</p>', status=400)
    code = request.query_params.get('code', '')
    state = request.query_params.get('state', '')
    if not code:
        return HttpResponse('<h3>Missing authorisation code.</h3>', status=400)
    from django.utils.html import escape
    try:
        tenant_name = xero.handle_callback(code, state)
    except xero.XeroError as exc:
        return HttpResponse(f'<h3>Xero connection failed.</h3><p>{escape(str(exc))}</p>', status=400)
    return HttpResponse(f'<h3>Xero connected to {escape(tenant_name)}.</h3><p>You can close this window and return to the app.</p>')


@api_view(['POST'])
@perm_classes([IsAuthenticated])
def xero_disconnect(request):
    """Forget the stored Xero connection."""
    from . import xero

    if not request.user.is_superuser:
        return Response({'detail': 'Only superusers can manage the Xero connection.'}, status=403)
    xero.disconnect()
    return Response({'detail': 'Xero disconnected.'})


@api_view(['GET', 'PATCH'])
@perm_classes([IsAuthenticated])
def billing_settings(request):
    """Standard billing prices, editable in-app by payment managers.

    GET/PATCH the daycare tiers (``day_care_price_1_day``,
    ``day_care_price_2_to_4_days``, ``day_care_price_5_days`` — chosen by how
    many days a week a dog is booked in), ``boarding_price_per_night`` and
    ``owner_transport_discount``. ``day_care_price`` is the legacy flat rate,
    still accepted for older app versions but no longer used by invoicing.
    Backed by the website ServicePricing singleton.
    """
    from decimal import Decimal, InvalidOperation
    from website.models import ServicePricing

    if not _user_can_manage_payments(request.user):
        return Response({'detail': 'You do not have permission to manage payments.'}, status=403)

    pricing = ServicePricing.load()
    price_fields = {
        'day_care_price': 'Daycare (legacy flat rate)', 'day_care_price_1_day': 'Daycare 1 day/week',
        'day_care_price_2_to_4_days': 'Daycare 2–4 days/week', 'day_care_price_5_days': 'Daycare 5 days/week',
        'boarding_price_per_night': 'Boarding per night', 'owner_transport_discount': 'Owner transport discount',
    }
    if request.method == 'PATCH':
        before = snapshot_fields(pricing, price_fields)
        updated = False
        for field in ('day_care_price', 'day_care_price_1_day', 'day_care_price_2_to_4_days',
                      'day_care_price_5_days', 'boarding_price_per_night', 'owner_transport_discount'):
            if field not in request.data:
                continue
            try:
                value = _parse_money(request.data[field])
            except ValueError:
                return Response({field: 'Enter a valid amount.'}, status=400)
            setattr(pricing, field, value)
            updated = True
        if updated:
            pricing.save()
            changes = diff_fields(before, snapshot_fields(pricing, price_fields), price_fields)
            if changes:
                log_activity('BILLING', 'Standard prices', action='UPDATED', actor=request.user, changes=changes,
                             summary='Changed standard prices: ' + ', '.join(c['label'].lower() for c in changes))
    return Response({
        'day_care_price': pricing.day_care_price,
        'day_care_price_1_day': pricing.day_care_price_1_day,
        'day_care_price_2_to_4_days': pricing.day_care_price_2_to_4_days,
        'day_care_price_5_days': pricing.day_care_price_5_days,
        'boarding_price_per_night': pricing.boarding_price_per_night,
        'owner_transport_discount': pricing.owner_transport_discount,
    })


def _customer_rate_payload(profile):
    return {
        'user_id': profile.user_id,
        'username': profile.user.username,
        'first_name': profile.user.first_name,
        'email': profile.user.email,
        'daycare_rate': profile.daycare_rate,
        'boarding_rate': profile.boarding_rate,
        'billing_mode': profile.billing_mode,
        'xero_contact_id': profile.xero_contact_id,
        'dog_names': sorted(d.name for d in profile.user.dogs.all()),
    }


@api_view(['GET', 'POST'])
@perm_classes([IsAuthenticated])
def customer_rates(request):
    """Per-customer billing rates (discounts), payment managers only.

    GET: every customer (non-staff user with dogs, plus anyone already given a
    rate), with their rates — blank means the standard price applies.
    POST ?user_id=<id> {"daycare_rate": "22.00", "boarding_rate": null}:
    set/clear a customer's rates (null or '' clears back to standard).
    POST also accepts {"billing_mode": "APP"|"MANUAL"} — MANUAL customers are
    invoiced by hand in Xero and skipped by monthly generation.
    """
    from decimal import Decimal, InvalidOperation
    from django.db.models import Q

    if not _user_can_manage_payments(request.user):
        return Response({'detail': 'You do not have permission to manage payments.'}, status=403)

    if request.method == 'GET':
        return Response([_customer_rate_payload(p) for p in _billable_customer_profiles()])

    user_id = request.query_params.get('user_id')
    if not user_id:
        return Response({'detail': 'user_id query parameter required'}, status=400)
    try:
        profile = UserProfile.objects.select_related('user').prefetch_related('user__dogs').get(user_id=user_id)
    except (UserProfile.DoesNotExist, ValueError):
        return Response({'detail': 'User profile not found'}, status=404)

    rate_fields = {'daycare_rate': 'Daycare rate', 'boarding_rate': 'Boarding rate', 'billing_mode': 'Billing mode'}
    before = snapshot_fields(profile, rate_fields)
    for field in ('daycare_rate', 'boarding_rate'):
        if field not in request.data:
            continue
        value = request.data[field]
        if value in (None, ''):
            setattr(profile, field, None)
            continue
        try:
            value = _parse_money(value)
        except ValueError:
            return Response({field: 'Enter a valid amount, or blank for the standard price.'}, status=400)
        setattr(profile, field, value)
    if 'billing_mode' in request.data:
        mode = request.data['billing_mode']
        if mode not in dict(UserProfile.BILLING_MODE_CHOICES):
            return Response({'billing_mode': 'Choose APP or MANUAL.'}, status=400)
        profile.billing_mode = mode
    profile.save()
    changes = diff_fields(before, snapshot_fields(profile, rate_fields), rate_fields)
    if changes:
        name = person(profile.user)
        log_activity('BILLING', name, action='UPDATED', actor=request.user, changes=changes,
                     summary=f"Changed {name}'s billing: " + ', '.join(c['label'].lower() for c in changes))
    return Response(_customer_rate_payload(profile))


def _billable_customer_profiles():
    """The same customer set the rates screen shows: non-staff users with dogs,
    plus anyone already given a per-customer rate."""
    from django.db.models import Q

    return (
        UserProfile.objects
        .filter(Q(user__dogs__isnull=False) | Q(daycare_rate__isnull=False) | Q(boarding_rate__isnull=False))
        .filter(user__is_staff=False)
        .select_related('user')
        .prefetch_related('user__dogs')
        .distinct()
        .order_by('user__first_name', 'user__username')
    )


def _contact_summary(contact):
    return {
        'contact_id': contact.get('ContactID', ''),
        'name': contact.get('Name', ''),
        'email': contact.get('EmailAddress', ''),
    }


@api_view(['GET'])
@perm_classes([IsAuthenticated])
def xero_contact_matches(request):
    """Match every billable customer against the org's existing Xero contacts.

    The go-live reconciliation step for the invoicing transition: customers
    were invoiced by hand in Xero for years, so their contacts already exist
    there — often under a different email or name spelling than their app
    account. Pushing an invoice against an unmatched customer would create a
    duplicate contact, so staff review this list and pin the right contact
    before flipping anyone to APP billing.

    One bulk contact fetch, matched locally per customer:
    ``pinned`` (ContactID stored), ``email``/``name`` (single confident
    match), ``ambiguous`` (several candidates), ``none``.
    """
    from . import xero

    if not _user_can_manage_payments(request.user):
        return Response({'detail': 'You do not have permission to manage payments.'}, status=403)
    from .models import XeroConnection
    if not XeroConnection.load().is_connected:
        return Response({'connected': False, 'customers': []})
    try:
        contacts = xero.fetch_all_contacts()
    except xero.XeroError as exc:
        return Response({'detail': f'Could not fetch Xero contacts: {exc}'}, status=502)

    by_id = {}
    by_email = {}
    by_name = {}
    for contact in contacts:
        by_id[contact.get('ContactID', '')] = contact
        email = (contact.get('EmailAddress') or '').strip().lower()
        if email:
            by_email.setdefault(email, []).append(contact)
        name = (contact.get('Name') or '').strip().lower()
        if name:
            by_name.setdefault(name, []).append(contact)

    customers = []
    for profile in _billable_customer_profiles():
        user = profile.user
        entry = _customer_rate_payload(profile)
        entry['match_status'] = 'none'
        entry['matched_contact'] = None
        entry['candidates'] = []

        if profile.xero_contact_id:
            entry['match_status'] = 'pinned'
            pinned = by_id.get(profile.xero_contact_id)
            entry['matched_contact'] = _contact_summary(pinned) if pinned else {
                'contact_id': profile.xero_contact_id, 'name': '', 'email': '',
            }
        else:
            display_name = f"{user.first_name} {user.last_name}".strip() or user.username
            email_hits = by_email.get((user.email or '').strip().lower(), []) if user.email else []
            name_hits = by_name.get(display_name.lower(), [])
            if len(email_hits) == 1:
                entry['match_status'] = 'email'
                entry['matched_contact'] = _contact_summary(email_hits[0])
            elif len(email_hits) > 1:
                entry['match_status'] = 'ambiguous'
                entry['candidates'] = [_contact_summary(c) for c in email_hits]
            elif len(name_hits) == 1:
                entry['match_status'] = 'name'
                entry['matched_contact'] = _contact_summary(name_hits[0])
            elif len(name_hits) > 1:
                entry['match_status'] = 'ambiguous'
                entry['candidates'] = [_contact_summary(c) for c in name_hits]
        customers.append(entry)
    return Response({'connected': True, 'customers': customers})


@api_view(['POST'])
@perm_classes([IsAuthenticated])
def xero_pin_contact(request):
    """Pin (or clear) a customer's Xero contact.

    {"user_id": 5, "contact_id": "..."} pins after verifying the contact
    exists in Xero; {"user_id": 5, "contact_id": ""} unpins (e.g. a stale pin
    whose contact was deleted in Xero), falling back to email/name matching
    on the next push.
    """
    from . import xero

    if not _user_can_manage_payments(request.user):
        return Response({'detail': 'You do not have permission to manage payments.'}, status=403)
    try:
        profile = UserProfile.objects.select_related('user').prefetch_related('user__dogs').get(
            user_id=request.data.get('user_id'))
    except (UserProfile.DoesNotExist, ValueError, TypeError):
        return Response({'detail': 'User profile not found'}, status=404)

    contact_id = (request.data.get('contact_id') or '').strip()
    contact = None
    if contact_id:
        try:
            contact = xero.get_contact(contact_id)
        except xero.XeroError as exc:
            return Response({'contact_id': f'Xero rejected this contact: {exc}'}, status=400)
    profile.xero_contact_id = contact_id
    profile.save(update_fields=['xero_contact_id'])

    payload = _customer_rate_payload(profile)
    payload['matched_contact'] = _contact_summary(contact) if contact else None
    return Response(payload)


@api_view(['GET'])
@perm_classes([IsAuthenticated])
def xero_contact_search(request):
    """Search Xero contacts by name/email fragment, for manual pinning when
    automatic matching finds nothing. GET ?q=<term>."""
    from . import xero

    if not _user_can_manage_payments(request.user):
        return Response({'detail': 'You do not have permission to manage payments.'}, status=403)
    term = (request.query_params.get('q') or '').strip()
    if len(term) < 2:
        return Response({'detail': 'Give at least two characters to search for.'}, status=400)
    try:
        contacts = xero.search_contacts(term)
    except xero.XeroError as exc:
        return Response({'detail': f'Xero contact search failed: {exc}'}, status=502)
    return Response({'contacts': [_contact_summary(c) for c in contacts[:25]]})


# ─── Roadworks ──────────────────────────────────────────────────────────────

@api_view(['GET'])
@perm_classes([IsAuthenticated])
def roadworks_for_date(request):
    """Roadworks disrupting the day's routes, with the staff they affect.

    One call serves all three surfaces that show this: the dashboard ring, the
    banner on a staff member's dog list, and the pickup map. Each item carries
    the staff and dog ids it was matched to, so the client filters locally
    rather than re-querying per staff member.

    Only staff see this — an owner has no route to be disrupted.

    Query param: ``date`` (YYYY-MM-DD, defaults to today).
    """
    from datetime import date as date_cls
    from django.utils import timezone
    from .roadworks import match_issues_to_routes

    if not request.user.is_staff:
        return Response({'detail': 'Staff only.'}, status=drf_status.HTTP_403_FORBIDDEN)

    raw_date = request.query_params.get('date')
    if raw_date:
        try:
            on_date = date_cls.fromisoformat(raw_date)
        except ValueError:
            return Response({'detail': 'date must be YYYY-MM-DD.'},
                            status=drf_status.HTTP_400_BAD_REQUEST)
    else:
        on_date = timezone.localdate()

    matches = match_issues_to_routes(on_date)

    # Worst first, so a client taking the top item shows the most severe.
    severity_rank = {'HIGH': 0, 'MEDIUM': 1, 'LOW': 2}
    items = sorted(
        matches.values(),
        key=lambda m: (severity_rank.get(m['issue'].severity, 3), m['issue'].street),
    )

    results = [{
        'id': m['issue'].id,
        'description': m['issue'].description,
        'street': m['issue'].street,
        'town': m['issue'].town,
        'latitude': m['issue'].latitude,
        'longitude': m['issue'].longitude,
        'start_date': m['issue'].start_date,
        'end_date': m['issue'].end_date,
        'severity': m['issue'].severity,
        'severity_label': m['issue'].get_severity_display(),
        'traffic_management': m['issue'].traffic_management,
        'affected_staff_ids': sorted(m['staff_ids']),
        'affected_dog_ids': sorted(m['dog_ids']),
    } for m in items]

    return Response({'date': on_date, 'results': results})


class SnsWebhookThrottle(AnonRateThrottle):
    """Generous throttle for the SNS webhook.

    The default 60/min anon rate is far too tight for a national roadworks
    feed, and throttling is actively harmful here: a 429 tells SNS the delivery
    failed, so it redelivers, which drives the rate higher still. This keeps a
    ceiling against outright flooding while leaving normal feed bursts alone.
    """
    scope = 'sns_webhook'


@api_view(['POST'])
@perm_classes([AllowAny])
@throttle_classes([SnsWebhookThrottle])
def street_manager_webhook(request):
    """Receive DfT Street Manager open-data events pushed over AWS SNS.

    Public by necessity — AWS posts here with no credential of ours. Trust comes
    entirely from the SNS signature check, so nothing in the body is read until
    `verify_message` has passed.

    Returns 200 for anything genuinely from our topic, including messages we
    choose to ignore: a non-2xx tells SNS to retry, and retrying an event we
    understood but didn't want is pointless.
    """
    from .sns import (
        SnsVerificationError, confirm_subscription, parse_message_body, verify_message,
    )
    from .roadwork_ingest import ingest_event, topic_arns

    allowed = topic_arns()
    if not allowed:
        # Refuse to run wide open: with no configured topic, any valid AWS SNS
        # message from any topic would be accepted.
        logger.warning('Street Manager webhook called but STREET_MANAGER_TOPIC_ARNS is unset')
        return Response({'detail': 'Not configured.'}, status=drf_status.HTTP_503_SERVICE_UNAVAILABLE)

    try:
        message = parse_message_body(request.body)
        verify_message(message, allowed_topic_arns=allowed)
    except SnsVerificationError as exc:
        logger.warning('Rejected SNS message: %s', exc)
        return Response({'detail': 'Invalid message.'}, status=drf_status.HTTP_403_FORBIDDEN)

    msg_type = message.get('Type')

    if msg_type == 'SubscriptionConfirmation':
        confirmed = confirm_subscription(message)
        logger.info('SNS subscription confirmation for %s: %s', message.get('TopicArn'), confirmed)
        return Response({'confirmed': confirmed})

    if msg_type != 'Notification':
        return Response({'ignored': msg_type})

    # SNS delivers at least once, and the topic is open data anyone can hold a
    # signed copy of: a MessageId seen inside the freshness window is not
    # applied twice. 200, so SNS doesn't retry it.
    from .sns import is_duplicate as _sns_is_duplicate
    if _sns_is_duplicate(message):
        return Response({'ignored': 'duplicate'})

    import json as _json
    try:
        event = _json.loads(message.get('Message') or '{}')
    except ValueError:
        logger.warning('SNS notification carried a non-JSON Message')
        return Response({'ignored': 'unparseable'})

    if not isinstance(event, dict):
        return Response({'ignored': 'unparseable'})

    try:
        outcome = ingest_event(event)
    except Exception:
        # A malformed record must not wedge the subscription in a retry loop.
        logger.exception('Failed to ingest Street Manager event')
        return Response({'ignored': 'error'})

    return Response({'result': outcome})


# --- Staff management (HR) ---

class IsStaffManager(BasePermission):
    """Staff members who hold can_manage_staff (or superusers).

    Gates the HR section: pay, employment details, appraisals, sickness and
    training records are visible only to managers — not to ordinary staff."""

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated and user.is_staff):
            return False
        profile = getattr(user, 'profile', None)
        return bool(user.is_superuser or (profile and profile.can_manage_staff))


def _is_staff_manager(user):
    profile = getattr(user, 'profile', None)
    return bool(user.is_staff and (user.is_superuser or (profile and profile.can_manage_staff)))


def _holiday_summary(staff_user, hr_record, year=None):
    """Holiday allowance vs. approved day-off days for a calendar year."""
    from .models import DayOffRequest

    year = year or timezone.localdate().year
    used = DayOffRequest.objects.filter(
        staff_member=staff_user, status='APPROVED',
        date__year=year,
    ).count()
    allowance = hr_record.holiday_allowance_days if hr_record else None
    remaining = None
    if allowance is not None:
        remaining = float(allowance) - used
    return {
        'year': year,
        'allowance_days': float(allowance) if allowance is not None else None,
        'used_days': used,
        'remaining_days': remaining,
    }


class StaffHRRecordViewSet(ActivityLogMixin,
                           viewsets.GenericViewSet,
                           mixins.ListModelMixin,
                           mixins.RetrieveModelMixin,
                           mixins.UpdateModelMixin):
    """Employment records, manager-only. Records are created lazily via
    `for_staff`, so there is no create route; no destroy either — an employee
    who leaves gets an employment_end_date, keeping the record."""

    permission_classes = [IsStaffManager]
    activity_category = 'STAFF'
    activity_noun = 'employment record for'
    activity_fields = {
        'job_title': 'Job title', 'employment_start_date': 'Start date', 'employment_end_date': 'End date',
        'holiday_allowance_days': 'Holiday allowance', 'emergency_contact_name': 'Emergency contact',
        'emergency_contact_phone': 'Emergency contact phone', 'emergency_contact_relationship': 'Emergency contact relationship',
        'manager_notes': 'Manager notes',
    }

    def activity_subject(self, obj):
        return person(obj.user)

    def get_queryset(self):
        from .models import StaffHRRecord
        return StaffHRRecord.objects.select_related('user')

    def get_serializer_class(self):
        from .serializers import StaffHRRecordSerializer
        return StaffHRRecordSerializer

    @action(detail=False, methods=['get'])
    def for_staff(self, request):
        """Get (creating if needed) the HR record for ?staff_member=<user id>,
        plus this year's holiday summary."""
        from .models import StaffHRRecord

        try:
            staff_id = int(request.query_params.get('staff_member'))
        except (TypeError, ValueError):
            return Response({'detail': 'staff_member query param is required'},
                            status=drf_status.HTTP_400_BAD_REQUEST)
        try:
            staff_user = User.objects.get(pk=staff_id, is_staff=True)
        except User.DoesNotExist:
            return Response({'detail': 'Staff member not found'}, status=drf_status.HTTP_404_NOT_FOUND)

        record, _ = StaffHRRecord.objects.get_or_create(user=staff_user)
        data = self.get_serializer(record).data
        data['holiday'] = _holiday_summary(staff_user, record)
        return Response(data)

    @action(detail=False, methods=['get'])
    def team_overview(self, request):
        """One row per staff member with everything the management screen's
        list needs: pay, holiday, sickness, meetings, appraisal, training
        and certification (DBS) status. The P4TD house account is skipped — it isn't an employee."""
        from .models import (
            StaffHRRecord, SicknessAbsence, StaffAppraisal, StaffMeeting,
            StaffTrainingRecord, DayOffRequest, StaffCertification,
        )
        from .scheduling import HOUSE_STAFF_USERNAME
        from django.db.models import Count, Q

        today = timezone.localdate()
        year = today.year
        staff = list(
            User.objects.filter(is_staff=True)
            .exclude(username__iexact=HOUSE_STAFF_USERNAME)
            .exclude(first_name__iexact=HOUSE_STAFF_USERNAME)
            .select_related('profile')
            .order_by('first_name', 'username')
        )
        records = {r.user_id: r for r in StaffHRRecord.objects.filter(user__in=staff)}

        holiday_used = dict(
            DayOffRequest.objects.filter(
                staff_member__in=staff, status='APPROVED', date__year=year,
            ).values_list('staff_member').annotate(n=Count('id'))
        )
        pending_requests = dict(
            DayOffRequest.objects.filter(staff_member__in=staff, status='PENDING')
            .values_list('staff_member').annotate(n=Count('id'))
        )
        off_sick = set(
            SicknessAbsence.objects.filter(
                staff_member__in=staff, start_date__lte=today,
            ).filter(Q(end_date__isnull=True) | Q(end_date__gte=today))
            .values_list('staff_member_id', flat=True)
        )
        expiring = dict(
            StaffTrainingRecord.objects.filter(
                staff_member__in=staff,
                expiry_date__isnull=False,
                expiry_date__lte=today + timezone.timedelta(days=60),
            ).values_list('staff_member').annotate(n=Count('id'))
        )
        certs_expiring = dict(
            StaffCertification.objects.filter(
                staff_member__in=staff,
                renewal_date__isnull=False,
                renewal_date__lte=today + timezone.timedelta(days=60),
            ).values_list('staff_member').annotate(n=Count('id'))
        )
        held_certs = {}
        for staff_id, cert_type in StaffCertification.objects.filter(
                staff_member__in=staff).values_list('staff_member_id', 'cert_type'):
            held_certs.setdefault(staff_id, set()).add(cert_type)
        latest_appraisals = {}
        for a in StaffAppraisal.objects.filter(staff_member__in=staff).order_by('appraisal_date'):
            latest_appraisals[a.staff_member_id] = a
        next_meetings = {}
        for m in (StaffMeeting.objects.filter(status='SCHEDULED', scheduled_for__gte=timezone.now())
                  .order_by('-scheduled_for').prefetch_related('attendees')):
            for u in m.attendees.all():
                next_meetings[u.id] = m  # descending order, so the last write is the soonest

        rows = []
        for s in staff:
            record = records.get(s.id)
            pay = record.current_pay_rate() if record else None
            appraisal = latest_appraisals.get(s.id)
            meeting = next_meetings.get(s.id)
            allowance = float(record.holiday_allowance_days) if record else None
            used = holiday_used.get(s.id, 0)
            profile = getattr(s, 'profile', None)
            photo = None
            if profile and profile.profile_photo:
                photo = request.build_absolute_uri(profile.profile_photo.url)
            rows.append({
                'staff_member': s.id,
                'name': s.first_name or s.username,
                'username': s.username,
                'profile_photo': photo,
                'job_title': record.job_title if record else '',
                'employment_start_date': record.employment_start_date if record else None,
                'employment_end_date': record.employment_end_date if record else None,
                'pay_type': pay.pay_type if pay else None,
                'pay_rate': str(pay.rate) if pay else None,
                'holiday': {
                    'year': year,
                    'allowance_days': allowance,
                    'used_days': used,
                    'remaining_days': (allowance - used) if allowance is not None else None,
                },
                'pending_day_off_requests': pending_requests.get(s.id, 0),
                'off_sick_today': s.id in off_sick,
                'training_expiring': expiring.get(s.id, 0),
                'certifications_expiring': certs_expiring.get(s.id, 0),
                # Required types (DBS) this person has nothing on file for.
                'missing_certifications': [
                    t for t in StaffCertification.REQUIRED_TYPES
                    if t not in held_certs.get(s.id, ())
                ],
                'last_appraisal_date': appraisal.appraisal_date if appraisal else None,
                'next_review_date': appraisal.next_review_date if appraisal else None,
                'next_meeting': {
                    'id': meeting.id,
                    'title': meeting.title,
                    'scheduled_for': meeting.scheduled_for,
                } if meeting else None,
            })
        return Response(rows)


class StaffPayRateViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    """Pay history, manager-only. ?staff_member=<id> filters one person."""

    permission_classes = [IsStaffManager]
    activity_category = 'STAFF'
    activity_noun = 'pay rate for'
    activity_fields = {'pay_type': 'Pay type', 'rate': 'Rate', 'effective_from': 'Effective from', 'note': 'Note'}

    def activity_subject(self, obj):
        return person(obj.staff_member)

    def get_queryset(self):
        from .models import StaffPayRate
        qs = StaffPayRate.objects.select_related('staff_member', 'created_by')
        staff_id = _int_param(self.request.query_params, 'staff_member')
        if staff_id:
            qs = qs.filter(staff_member_id=staff_id)
        return qs

    def get_serializer_class(self):
        from .serializers import StaffPayRateSerializer
        return StaffPayRateSerializer

    def perform_create(self, serializer):
        rate = serializer.save(created_by=self.request.user)
        self.log_created(rate, f"Set {person(rate.staff_member)}'s pay to £{rate.rate} "
                               f'({rate.get_pay_type_display().lower()}) from {_uk(rate.effective_from)}')


class StaffMeetingViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    """Meetings. Managers manage all; other staff see meetings they attend."""

    permission_classes = [IsAdminUser]
    activity_category = 'STAFF'
    activity_noun = 'meeting'
    activity_fields = {
        'title': 'Title', 'meeting_type': 'Type', 'scheduled_for': 'Scheduled for', 'location': 'Location',
        'status': 'Status', 'attendees': 'Attendees', 'agenda': 'Agenda', 'minutes': 'Minutes',
    }

    def activity_subject(self, obj):
        return f"'{obj.title}'"

    def get_permissions(self):
        if self.request.method not in SAFE_METHODS:
            return [IsStaffManager()]
        return super().get_permissions()

    def get_queryset(self):
        from .models import StaffMeeting
        qs = StaffMeeting.objects.prefetch_related('attendees').select_related('created_by')
        if not _is_staff_manager(self.request.user):
            qs = qs.filter(attendees=self.request.user)
        staff_id = _int_param(self.request.query_params, 'staff_member')
        if staff_id:
            qs = qs.filter(attendees__id=staff_id)
        return qs.distinct()

    def get_serializer_class(self):
        from .serializers import StaffMeetingSerializer
        return StaffMeetingSerializer

    def perform_create(self, serializer):
        meeting = serializer.save(created_by=self.request.user)
        attendees = ', '.join(person(u) for u in meeting.attendees.all())
        self.log_created(meeting, f"Scheduled {meeting.get_meeting_type_display().lower()} '{meeting.title}' "
                                  f"for {meeting.scheduled_for:%d/%m/%Y %H:%M}" + (f' with {attendees}' if attendees else ''))


class StaffAppraisalViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    """Appraisals. Managers draft and share; the staff member sees their own
    once shared, and can comment and acknowledge — not edit or delete."""

    permission_classes = [IsAdminUser]
    activity_category = 'STAFF'
    activity_noun = 'appraisal for'
    activity_fields = {
        'appraisal_date': 'Appraisal date', 'overall_rating': 'Rating', 'next_review_date': 'Next review',
        'status': 'Status', 'summary': 'Summary', 'strengths': 'Strengths',
        'areas_for_improvement': 'Areas for improvement', 'goals': 'Goals',
    }

    def activity_subject(self, obj):
        return person(obj.staff_member)

    def get_permissions(self):
        # acknowledge/comment are the staff member's own actions; everything
        # else that writes is manager-only.
        if self.action in ('acknowledge', 'comment'):
            return [IsAdminUser()]
        if self.request.method not in SAFE_METHODS:
            return [IsStaffManager()]
        return super().get_permissions()

    def get_queryset(self):
        from .models import StaffAppraisal
        qs = StaffAppraisal.objects.select_related('staff_member', 'appraiser')
        if not _is_staff_manager(self.request.user):
            qs = qs.filter(staff_member=self.request.user).exclude(status='DRAFT')
        staff_id = _int_param(self.request.query_params, 'staff_member')
        if staff_id:
            qs = qs.filter(staff_member_id=staff_id)
        return qs

    def get_serializer_class(self):
        from .serializers import StaffAppraisalSerializer
        return StaffAppraisalSerializer

    def perform_create(self, serializer):
        appraisal = serializer.save(appraiser=self.request.user)
        self.log_created(appraisal, f'Drafted an appraisal for {person(appraisal.staff_member)}')

    @action(detail=True, methods=['post'])
    def share(self, request, pk=None):
        """Share a draft appraisal with its staff member (manager-only —
        share is a POST, so the manager gate in get_permissions applies)."""
        from .notifications import send_push_notification

        appraisal = self.get_object()
        if appraisal.status != 'DRAFT':
            return Response({'detail': 'Only draft appraisals can be shared.'},
                            status=drf_status.HTTP_400_BAD_REQUEST)
        appraisal.status = 'SHARED'
        appraisal.shared_at = timezone.now()
        appraisal.save()
        self.log(appraisal, 'STATUS', f"Shared {person(appraisal.staff_member)}'s appraisal with them")
        send_push_notification(
            appraisal.staff_member,
            'Appraisal shared',
            'Your appraisal is ready to read in the app.',
            {'type': 'staff_appraisal', 'id': str(appraisal.id),
             'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
        )
        return Response(self.get_serializer(appraisal).data)

    @action(detail=True, methods=['post'])
    def comment(self, request, pk=None):
        """The appraised staff member adds/updates their own comments."""
        appraisal = self.get_object()
        if appraisal.staff_member != request.user:
            return Response({'detail': 'Only the appraised staff member can comment here.'},
                            status=drf_status.HTTP_403_FORBIDDEN)
        appraisal.staff_comments = str(request.data.get('staff_comments', ''))[:5000]
        appraisal.save()
        self.log(appraisal, 'COMMENT', f'{person(request.user)} commented on their appraisal')
        return Response(self.get_serializer(appraisal).data)

    @action(detail=True, methods=['post'])
    def acknowledge(self, request, pk=None):
        """The appraised staff member confirms they have read the appraisal."""
        appraisal = self.get_object()
        if appraisal.staff_member != request.user:
            return Response({'detail': 'Only the appraised staff member can acknowledge.'},
                            status=drf_status.HTTP_403_FORBIDDEN)
        if appraisal.status != 'SHARED':
            return Response({'detail': 'Only shared appraisals can be acknowledged.'},
                            status=drf_status.HTTP_400_BAD_REQUEST)
        if 'staff_comments' in request.data:
            appraisal.staff_comments = str(request.data.get('staff_comments', ''))[:5000]
        appraisal.status = 'ACKNOWLEDGED'
        appraisal.acknowledged_at = timezone.now()
        appraisal.save()
        self.log(appraisal, 'STATUS', f'{person(request.user)} acknowledged their appraisal')
        return Response(self.get_serializer(appraisal).data)


class SicknessAbsenceViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    """Sickness records. Managers manage all; staff can read their own."""

    permission_classes = [IsAdminUser]
    activity_category = 'STAFF'
    activity_noun = 'sickness record for'
    activity_fields = {'start_date': 'From', 'end_date': 'To', 'reason': 'Reason', 'notes': 'Notes'}

    def activity_subject(self, obj):
        return person(obj.staff_member)

    def get_permissions(self):
        if self.request.method not in SAFE_METHODS:
            return [IsStaffManager()]
        return super().get_permissions()

    def get_queryset(self):
        from .models import SicknessAbsence
        qs = SicknessAbsence.objects.select_related('staff_member', 'recorded_by')
        if not _is_staff_manager(self.request.user):
            qs = qs.filter(staff_member=self.request.user)
        staff_id = _int_param(self.request.query_params, 'staff_member')
        if staff_id:
            qs = qs.filter(staff_member_id=staff_id)
        return qs

    def get_serializer_class(self):
        from .serializers import SicknessAbsenceSerializer
        return SicknessAbsenceSerializer

    def perform_create(self, serializer):
        absence = serializer.save(recorded_by=self.request.user)
        self.log_created(absence, f'Recorded sickness for {person(absence.staff_member)} from {_uk(absence.start_date)}'
                                  + (f' to {_uk(absence.end_date)}' if absence.end_date else ''))


class StaffTrainingRecordViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    """Training/qualifications. Managers manage all; staff can read their own."""

    permission_classes = [IsAdminUser]
    activity_category = 'STAFF'
    activity_noun = 'training record for'
    activity_fields = {'name': 'Course', 'provider': 'Provider', 'completed_date': 'Completed', 'expiry_date': 'Expires', 'notes': 'Notes'}

    def activity_subject(self, obj):
        return person(obj.staff_member)

    def get_permissions(self):
        if self.request.method not in SAFE_METHODS:
            return [IsStaffManager()]
        return super().get_permissions()

    def get_queryset(self):
        from .models import StaffTrainingRecord
        qs = StaffTrainingRecord.objects.select_related('staff_member', 'created_by')
        if not _is_staff_manager(self.request.user):
            qs = qs.filter(staff_member=self.request.user)
        staff_id = _int_param(self.request.query_params, 'staff_member')
        if staff_id:
            qs = qs.filter(staff_member_id=staff_id)
        return qs

    def get_serializer_class(self):
        from .serializers import StaffTrainingRecordSerializer
        return StaffTrainingRecordSerializer

    def perform_create(self, serializer):
        record = serializer.save(created_by=self.request.user)
        self.log_created(record, f"Recorded training for {person(record.staff_member)}: {record.name}"
                                 + (f' (expires {_uk(record.expiry_date)})' if record.expiry_date else ''))


class StaffCertificationViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    """Certifications and checks (DBS). Managers manage all; staff can read
    their own. The certificate number is deliberately left out of the
    activity diff — the log is wider-read than the record."""

    permission_classes = [IsAdminUser]
    activity_category = 'STAFF'
    activity_noun = 'certification for'
    activity_fields = {
        'cert_type': 'Type', 'level': 'Level', 'issue_date': 'Issued',
        'renewal_date': 'Recheck due', 'on_update_service': 'Update Service', 'notes': 'Notes',
    }

    def activity_subject(self, obj):
        return person(obj.staff_member)

    def get_permissions(self):
        if self.request.method not in SAFE_METHODS:
            return [IsStaffManager()]
        return super().get_permissions()

    def get_queryset(self):
        from .models import StaffCertification
        qs = StaffCertification.objects.select_related('staff_member', 'created_by')
        if not _is_staff_manager(self.request.user):
            qs = qs.filter(staff_member=self.request.user)
        staff_id = _int_param(self.request.query_params, 'staff_member')
        if staff_id:
            qs = qs.filter(staff_member_id=staff_id)
        return qs

    def get_serializer_class(self):
        from .serializers import StaffCertificationSerializer
        return StaffCertificationSerializer

    def perform_create(self, serializer):
        cert = serializer.save(created_by=self.request.user)
        label = cert.get_cert_type_display()
        if cert.level:
            label += f' ({cert.get_level_display()})'
        self.log_created(cert, f"Recorded {label} for {person(cert.staff_member)}"
                               + (f' issued {_uk(cert.issue_date)}' if cert.issue_date else ''))


# --- Safety & compliance register ---

class IsComplianceManager(BasePermission):
    """Staff who hold can_manage_compliance (or superusers). Gates managing
    the register itself; recording a completed check is open to all staff."""

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated and user.is_staff):
            return False
        profile = getattr(user, 'profile', None)
        return bool(user.is_superuser or (profile and profile.can_manage_compliance))


class ComplianceCheckTypeViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    """The safety & compliance register: fire alarm tests, extinguisher
    servicing, first aid kits, licence/insurance renewals, and so on.

    All staff can read it (the person doing the Monday fire alarm test needs
    the list); adding/editing/removing checks needs can_manage_compliance."""

    permission_classes = [IsAdminUser]
    activity_category = 'COMPLIANCE'
    activity_noun = 'check'
    activity_fields = {'name': 'Name', 'category': 'Category', 'frequency': 'Frequency', 'description': 'Description', 'is_active': 'Active'}

    def activity_subject(self, obj):
        return f"'{obj.name}'"

    def get_permissions(self):
        if self.request.method not in SAFE_METHODS:
            return [IsComplianceManager()]
        return super().get_permissions()

    def get_queryset(self):
        from .models import ComplianceCheckType, ComplianceCheckLog

        qs = ComplianceCheckType.objects.prefetch_related(
            # Newest-first so the serializer's latest_logs[0] is the last done.
            Prefetch(
                'logs',
                queryset=ComplianceCheckLog.objects.order_by('-performed_on', '-id'),
                to_attr='latest_logs',
            )
        )
        if self.request.query_params.get('include_inactive') not in ('1', 'true'):
            # Inactive checks stay out of the list by default but individual
            # retrieves still work (the edit sheet reactivates them).
            if self.action == 'list':
                qs = qs.filter(is_active=True)
        return qs

    def get_serializer_class(self):
        from .serializers import ComplianceCheckTypeSerializer
        return ComplianceCheckTypeSerializer

    def perform_create(self, serializer):
        check = serializer.save(created_by=self.request.user)
        self.log_created(check, f"Added check '{check.name}' ({check.get_frequency_display().lower()})")


class ComplianceCheckLogViewSet(ActivityLogMixin, viewsets.ModelViewSet):
    """Completions of compliance checks. Any staff member can log one and
    read the history; editing or deleting a past log is manager-only (the
    register is an audit trail)."""

    permission_classes = [IsAdminUser]
    activity_category = 'COMPLIANCE'
    activity_noun = 'completion of'
    activity_fields = {'performed_on': 'Done on', 'result': 'Result', 'notes': 'Notes'}

    def activity_subject(self, obj):
        return f"'{obj.check_type.name}'"

    def get_permissions(self):
        if self.request.method not in SAFE_METHODS and self.action != 'create':
            return [IsComplianceManager()]
        return super().get_permissions()

    def get_queryset(self):
        from .models import ComplianceCheckLog
        qs = ComplianceCheckLog.objects.select_related('check_type', 'performed_by')
        check_id = _int_param(self.request.query_params, 'check_type')
        if check_id:
            qs = qs.filter(check_type_id=check_id)
        return qs

    def get_serializer_class(self):
        from .serializers import ComplianceCheckLogSerializer
        return ComplianceCheckLogSerializer

    def perform_create(self, serializer):
        entry = serializer.save(performed_by=self.request.user)
        self.log(entry, 'COMPLETED', f"Completed '{entry.check_type.name}' on {_uk(entry.performed_on)}: "
                                     f'{entry.get_result_display().lower()}' + (f' — {entry.notes}' if entry.notes else ''))
