from rest_framework import serializers
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.db.models import Q
from djoser.serializers import UserCreateSerializer as DjoserUserCreateSerializer
from .models import Dog, Photo, UserProfile, DateChangeRequest, GroupMedia, MediaReaction, Comment, BoardingRequest, BoardingRequestHistory, DeviceToken, DailyDogAssignment, DogWeekdayPickup, SupportQuery, SupportMessage, ClosureDay, DogNote, StaffAvailability, DayOffRequest, DogProfileChangeRequest, VaccinationRecord, VaccinationCertificate, WaitlistEntry, Vehicle, VehicleMaintenanceRecord, VehicleDefect, VehicleDefectImage, VehicleDefectComment, FacilityDefect, FacilityDefectImage, FacilityDefectComment, IntakeRequest, IntakeDog, DogLinkRequest, Invoice, InvoiceLine, PaymentRecord, Incident, IncidentDog, IncidentMedia, IncidentComment, DogAddress


class RequestPasswordResetSerializer(serializers.Serializer):
    email = serializers.EmailField()


class VerifyOTPSerializer(serializers.Serializer):
    email = serializers.EmailField()
    otp = serializers.CharField(max_length=6, min_length=6)


class ResetPasswordSerializer(serializers.Serializer):
    reset_token = serializers.CharField()
    new_password = serializers.CharField(min_length=10)

    def validate_new_password(self, value):
        validate_password(value)
        return value


class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField()
    new_password = serializers.CharField(min_length=10)

    def validate_new_password(self, value):
        validate_password(value)
        return value

class ChangeEmailSerializer(serializers.Serializer):
    new_email = serializers.EmailField()
    password = serializers.CharField(write_only=True)


class DeviceTokenSerializer(serializers.ModelSerializer):
    class Meta:
        model = DeviceToken
        fields = ['id', 'token', 'device_type', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

def owner_display_name(user):
    """How staff see a client: full name when we have it, else the username.

    Usernames are email addresses, so this is what every staff-facing
    ``owner_name`` field carries. Never use it for anything one client sees of
    another — that is ``notifications.public_display_name`` (first name only).
    """
    if user is None:
        return None
    full = f"{user.first_name} {user.last_name}".strip()
    return full or user.username


class UserProfileSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    email = serializers.CharField(source='user.email', read_only=True)
    first_name = serializers.CharField(source='user.first_name', required=False, allow_blank=True)
    last_name = serializers.CharField(source='user.last_name', required=False, allow_blank=True)
    is_staff = serializers.BooleanField(source='user.is_staff', read_only=True)
    is_superuser = serializers.BooleanField(source='user.is_superuser', read_only=True)
    user_id = serializers.IntegerField(source='user.id', read_only=True)
    # Whether the server has a postcode-lookup provider configured, so the app
    # can show/hide the "look up postcode" button on the vet field accordingly.
    postcode_lookup_enabled = serializers.SerializerMethodField()
    # Legacy alias for app builds that predate the can_manage_staff rename.
    can_approve_timeoff = serializers.BooleanField(source='can_manage_staff', read_only=True)

    class Meta:
        model = UserProfile
        fields = ['user_id', 'username', 'first_name', 'last_name', 'email', 'address', 'phone_number', 'profile_photo', 'is_staff', 'is_superuser', 'can_assign_dogs', 'can_add_feed_media', 'can_manage_requests', 'can_reply_queries', 'can_manage_staff', 'can_approve_timeoff', 'can_view_inquiries', 'can_manage_vehicles', 'can_manage_payments', 'can_manage_boarding', 'can_manage_compliance', 'receives_business_alerts', 'daycare_rate', 'boarding_rate', 'notify_feed', 'notify_traffic', 'notify_bookings', 'notify_dog_updates', 'notify_messages', 'notify_schedule', 'postcode_lookup_enabled', 'staff_color', 'dashboard_layout']
        # Capability flags are assignable ONLY by a superuser via
        # update_staff_permissions. They must never be writable through this
        # self-service endpoint, or any authenticated user could PATCH their own
        # profile to grant themselves manager capabilities (privilege escalation).
        # Billing rates are likewise read-only here: customers see their own
        # price but only payment managers set it (via /api/customer-rates/).
        read_only_fields = [
            'can_assign_dogs', 'can_add_feed_media', 'can_manage_requests',
            'can_reply_queries', 'can_manage_staff', 'can_view_inquiries',
            'can_manage_vehicles', 'can_manage_payments', 'can_manage_boarding',
            'can_manage_compliance',
            'receives_business_alerts',
            'daycare_rate', 'boarding_rate',
        ]

    def get_postcode_lookup_enabled(self, obj):
        from django.conf import settings
        return bool(getattr(settings, 'POSTCODE_LOOKUP_API_KEY', ''))

    def validate_staff_color(self, value):
        import re
        if value and not re.fullmatch(r'#[0-9A-Fa-f]{6}', value):
            raise serializers.ValidationError('Colour must be in #RRGGBB format (or blank for automatic).')
        return value.upper()

    def validate_dashboard_layout(self, value):
        # Shape only: the section ids belong to the app, which ignores any it
        # doesn't know, so a new section needs no backend change.
        if (
            not isinstance(value, list)
            or len(value) > 50
            or not all(isinstance(item, str) and 0 < len(item) <= 50 for item in value)
        ):
            raise serializers.ValidationError('Layout must be a list of section ids.')
        return value

    def update(self, instance, validated_data):
        # Email (and therefore the username) is changed through
        # views.change_email, which asks for the password first.
        user_data = validated_data.pop('user', {})
        changed = []
        for field in ('first_name', 'last_name'):
            value = user_data.get(field)
            if value is not None:
                setattr(instance.user, field, value)
                changed.append(field)
        if changed:
            instance.user.save(update_fields=changed)

        return super().update(instance, validated_data)

class OwnerDetailSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    first_name = serializers.CharField(source='user.first_name', read_only=True)
    last_name = serializers.CharField(source='user.last_name', read_only=True)
    email = serializers.CharField(source='user.email', read_only=True)
    user_id = serializers.IntegerField(source='user.id', read_only=True)

    class Meta:
        model = UserProfile
        fields = ['user_id', 'username', 'first_name', 'last_name', 'email', 'address', 'phone_number']
        read_only_fields = ['user_id', 'username', 'first_name', 'last_name', 'email']

class UserSummarySerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    first_name = serializers.CharField(source='user.first_name', read_only=True)
    last_name = serializers.CharField(source='user.last_name', read_only=True)
    email = serializers.CharField(source='user.email', read_only=True)
    user_id = serializers.IntegerField(source='user.id', read_only=True)

    class Meta:
        model = UserProfile
        fields = ['user_id', 'username', 'first_name', 'last_name', 'email']


class StaffPermissionsSerializer(serializers.ModelSerializer):
    user_id = serializers.IntegerField(source='user.id', read_only=True)
    username = serializers.CharField(source='user.username', read_only=True)
    first_name = serializers.CharField(source='user.first_name', read_only=True)
    email = serializers.CharField(source='user.email', read_only=True)
    is_superuser = serializers.BooleanField(source='user.is_superuser', read_only=True)
    # Legacy alias for app builds that predate the can_manage_staff rename:
    # readable so old permission screens render, and writable so their toggle
    # still works (both names map to the same model field).
    can_approve_timeoff = serializers.BooleanField(source='can_manage_staff', required=False)

    class Meta:
        model = UserProfile
        fields = [
            'user_id', 'username', 'first_name', 'email', 'is_superuser',
            'can_assign_dogs', 'can_add_feed_media', 'can_manage_requests',
            'can_reply_queries', 'can_manage_staff', 'can_approve_timeoff',
            'can_view_inquiries',
            'can_manage_vehicles', 'can_manage_payments', 'can_manage_boarding',
            'can_manage_compliance',
            'receives_business_alerts',
        ]

class DogAddressSerializer(serializers.ModelSerializer):
    """An alternative pickup / drop-off address (``DogAddress``). The dog's own
    ``address`` is the default; these are chosen per day per leg through
    ``daily-assignments/<id>/transport/``."""
    display_name = serializers.CharField(read_only=True)

    class Meta:
        model = DogAddress
        fields = [
            'id', 'dog', 'label', 'address', 'postcode', 'access_instructions',
            'display_name', 'latitude', 'longitude', 'created_at', 'updated_at',
        ]
        read_only_fields = ['latitude', 'longitude', 'created_at', 'updated_at']

    def validate_address(self, value):
        if not (value or '').strip():
            raise serializers.ValidationError('Enter the address.')
        return value.strip()

    def validate_postcode(self, value):
        return (value or '').strip().upper()

    def validate(self, attrs):
        if self.instance is not None:
            # An address belongs to one dog for life.
            if 'dog' in attrs and attrs['dog'] != self.instance.dog:
                raise serializers.ValidationError({'dog': 'An address cannot be moved to another dog.'})
            return attrs
        dog = attrs.get('dog')
        request = self.context.get('request')
        if dog is not None and request is not None and not request.user.is_staff:
            owns = dog.owner_id == request.user.id or dog.additional_owners.filter(id=request.user.id).exists()
            if not owns:
                raise serializers.ValidationError({'dog': 'Invalid pk "%s" - object does not exist.' % dog.pk})
        if dog is not None and dog.alternative_addresses.count() >= DogAddress.MAX_PER_DOG:
            raise serializers.ValidationError(
                {'dog': f'A dog can have up to {DogAddress.MAX_PER_DOG} alternative addresses.'})
        return attrs


class DogAddressBriefSerializer(serializers.ModelSerializer):
    """The alternative addresses as a dog or a day's roster row carries them."""
    display_name = serializers.CharField(read_only=True)

    class Meta:
        model = DogAddress
        fields = ['id', 'label', 'address', 'postcode', 'access_instructions', 'display_name']


class DogSerializer(serializers.ModelSerializer):
    owner_details = serializers.SerializerMethodField()
    additional_owners_details = serializers.SerializerMethodField()
    vaccination_summary = serializers.SerializerMethodField()
    certificate_status = serializers.SerializerMethodField()
    certificate_needed_since = serializers.SerializerMethodField()
    missing_details = serializers.SerializerMethodField()
    details_awaiting_approval = serializers.SerializerMethodField()
    cancelled_dates = serializers.SerializerMethodField()
    assigned_dates = serializers.SerializerMethodField()
    # Managed through dog-addresses/, not by writing the dog.
    alternative_addresses = DogAddressBriefSerializer(many=True, read_only=True)

    #: Written by staff, about the dog, for staff: where it sits in the van and
    #: candid handling notes. The app already hides them from owners; the API
    #: must too, or anyone with their own token can read what staff wrote.
    #: Not in this list on purpose — daily_rate/boarding_rate (owners may see
    #: their own price; tested), is_spayed (owners supply it on the booking
    #: form) and access_instructions (the dog's pickup instructions, which the
    #: owner writes).
    STAFF_ONLY_READ_FIELDS = ('general_notes', 'van_placement')

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get('request')
        if request is not None and not request.user.is_staff:
            for field in self.STAFF_ONLY_READ_FIELDS:
                data.pop(field, None)
        return data

    class Meta:
        model = Dog
        fields = ['id', 'owner', 'owner_details', 'additional_owners', 'additional_owners_details', 'name', 'profile_image', 'food_instructions', 'medical_notes', 'registered_vet', 'address', 'postcode', 'contact_number', 'emergency_contact_number', 'access_instructions', 'alternative_addresses', 'van_placement', 'general_notes', 'daycare_days', 'schedule_type', 'fortnightly_start_date', 'owner_brings_default', 'owner_collects_default', 'owner_brings_default_time', 'owner_collects_default_time', 'preferred_dropoff_time', 'sex', 'date_of_birth', 'last_vaccination_date', 'vaccination_overdue', 'certificate_status', 'certificate_needed_since', 'missing_details', 'details_awaiting_approval', 'last_flea_treatment_date', 'last_worm_treatment_date', 'consents', 'enrichment_plan', 'is_spayed', 'daily_rate', 'boarding_rate', 'vaccination_summary', 'cancelled_dates', 'assigned_dates', 'latitude', 'longitude', 'geocode_source', 'created_at']
        read_only_fields = ['created_at', 'latitude', 'longitude', 'geocode_source', 'cancelled_dates', 'assigned_dates', 'alternative_addresses']
        extra_kwargs = {
            'owner': {'required': False},
            'additional_owners': {'required': False},
        }

    def get_owner_details(self, obj):
        if obj.owner is None:
            return None
        try:
            return OwnerDetailSerializer(obj.owner.profile).data
        except UserProfile.DoesNotExist:
            # Owner has no profile row — don't swallow other errors (B5).
            return None

    def get_additional_owners_details(self, obj):
        details = []
        for user in obj.additional_owners.all():
            try:
                details.append(OwnerDetailSerializer(user.profile).data)
            except UserProfile.DoesNotExist:
                pass
        return details

    def get_vaccination_summary(self, obj):
        records = list(obj.vaccinations.all())
        if not records:
            return None
        statuses = [r.status for r in records]
        return {
            'count': len(records),
            'expired': statuses.count('expired'),
            'expiring_soon': statuses.count('expiring_soon'),
            'next_expiry': min(r.expiry_date for r in records).isoformat(),
        }

    def _certificate_state(self, obj):
        # Cached per instance: both fields below read it, and a listing
        # already has the certificates prefetched (dog_listing_queryset).
        state = getattr(obj, '_certificate_state_cache', None)
        if state is None:
            state = obj.certificate_state()
            obj._certificate_state_cache = state
        return state

    def get_certificate_status(self, obj):
        """MISSING, EXPIRED or OK — whether the vet's certificate on file
        evidences a vaccination within the last year. The app nags the owner
        on anything but OK, so it is computed here, once, for every surface."""
        return self._certificate_state(obj)[0]

    def get_certificate_needed_since(self, obj):
        since = self._certificate_state(obj)[1]
        return since.isoformat() if since else None

    def _licence_details_state(self, obj):
        state = getattr(obj, '_licence_details_cache', None)
        if state is None:
            state = obj.licence_details_state()
            obj._licence_details_cache = state
        return state

    def get_missing_details(self, obj):
        """The licence details (``Dog.LICENCE_DETAIL_FIELDS``) the owner still
        owes — missing on the dog and not in a pending profile change. The
        app nags the owner while this is non-empty, like the certificate."""
        return self._licence_details_state(obj)[0]

    def get_details_awaiting_approval(self, obj):
        """Licence details the owner has sent in a profile change staff
        haven't decided yet."""
        return self._licence_details_state(obj)[1]

    def get_cancelled_dates(self, obj):
        """Upcoming dates the dog has been removed from for the day.

        A staff "remove from day" creates a REMOVED DailyDogAssignment without a
        matching cancellation request, so the recurring-schedule view on the dog
        profile would otherwise still show the dog as booked. Surfacing these
        dates lets the app drop them from the upcoming bookings, keeping the
        profile in step with the staff dashboard (which excludes REMOVED rows).

        Reads ``obj.future_removed_assignments`` when the viewset has prefetched
        it (avoids an N+1 in dog listings); otherwise falls back to a query.
        """
        prefetched = getattr(obj, 'future_removed_assignments', None)
        if prefetched is not None:
            rows = prefetched
        else:
            from django.utils import timezone
            rows = obj.daily_assignments.filter(
                status='REMOVED', date__gte=timezone.localdate()
            )
        return sorted({a.date.isoformat() for a in rows})

    def get_assigned_dates(self, obj):
        """Upcoming dates the dog is on the day's board (any non-REMOVED
        DailyDogAssignment), today onwards.

        Putting a dog on a day — assigning it to a staff member, Add Dog to
        Day — books it in exactly like an approved extra day: the roster,
        ``ScheduleIndex`` and invoicing all count the row. The app's profile
        calendar projects bookings from ``daycare_days`` and requests, so
        without these dates a day staff added by hand never showed there.

        Reads ``obj.future_active_assignments`` when the viewset has
        prefetched it; otherwise falls back to a query.
        """
        prefetched = getattr(obj, 'future_active_assignments', None)
        if prefetched is not None:
            rows = prefetched
        else:
            from django.utils import timezone
            rows = obj.daily_assignments.filter(
                date__gte=timezone.localdate()
            ).exclude(status='REMOVED')
        from django.utils import timezone
        from .scheduling import is_regular_day
        today = timezone.localdate()
        return sorted({
            a.date.isoformat()
            for a in rows
            if (
                a.date <= today
                or a.booking != DailyDogAssignment.BOOKING_REGULAR
                or is_regular_day(obj, a.date)
            )
        })

    #: Text columns that hold '' for "not given" and can't be null, but which
    #: the app's JSON create sends as null when left empty. Without this, a
    #: dog added with no photo was refused unless all three were filled in.
    NULL_MEANS_BLANK_FIELDS = ('postcode', 'contact_number', 'emergency_contact_number')

    def to_internal_value(self, data):
        nulled = [f for f in self.NULL_MEANS_BLANK_FIELDS if f in data and data[f] is None]
        if nulled:
            data = {**data, **{f: '' for f in nulled}}
        return super().to_internal_value(data)

    def validate_consents(self, value):
        from .consents import clean_consents
        try:
            return clean_consents(value)
        except ValueError as e:
            raise serializers.ValidationError(str(e))

    def validate_daycare_days(self, value):
        # Normalise to a sorted list of unique ints in 1-7 so downstream roster
        # logic (ExtractIsoWeekDay membership tests) can rely on the contents
        # instead of silently misbehaving on '1'/0/8/duplicates (B18).
        if isinstance(value, str):
            import json
            try:
                value = json.loads(value)
            except ValueError:
                raise serializers.ValidationError("Invalid JSON for daycare_days")
        if value in (None, ''):
            return []
        if not isinstance(value, (list, tuple)):
            raise serializers.ValidationError("daycare_days must be a list of day numbers (1-7).")
        normalised = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, (int, str)):
                raise serializers.ValidationError("daycare_days must contain whole day numbers 1-7.")
            try:
                day = int(item)
            except (TypeError, ValueError):
                raise serializers.ValidationError("daycare_days must contain whole day numbers 1-7.")
            if day < 1 or day > 7:
                raise serializers.ValidationError("daycare_days values must be between 1 (Mon) and 7 (Sun).")
            if day not in normalised:
                normalised.append(day)
        return sorted(normalised)

    def validate_fortnightly_start_date(self, value):
        if value is None:
            return None
        from datetime import timedelta
        return value - timedelta(days=value.weekday())

    def validate(self, attrs):
        from datetime import timedelta

        attrs = super().validate(attrs)
        # Don't block unrelated edits to older records that predate this
        # constraint, but any create or schedule edit must leave recurring
        # dogs with at least one weekday.
        schedule_changed = self.instance is None or any(
            field in attrs for field in ('daycare_days', 'schedule_type')
        )
        schedule_type = attrs.get(
            'schedule_type', getattr(self.instance, 'schedule_type', 'weekly')
        )
        daycare_days = attrs.get(
            'daycare_days', getattr(self.instance, 'daycare_days', [])
        )
        if schedule_changed and schedule_type != 'ad_hoc' and not daycare_days:
            raise serializers.ValidationError({
                'daycare_days': 'Choose at least one regular daycare day.'
            })
        start_date = attrs.get(
            'fortnightly_start_date',
            getattr(self.instance, 'fortnightly_start_date', None),
        )
        if schedule_type == 'fortnightly' and not start_date:
            # Older installed app builds do not send an anchor. Keep their
            # schedule writes valid by anchoring them to this attendance week.
            from django.utils import timezone
            start_date = timezone.localdate()
            start_date -= timedelta(days=start_date.weekday())
            attrs['fortnightly_start_date'] = start_date
        elif schedule_type != 'fortnightly':
            attrs['fortnightly_start_date'] = None
        return attrs

class CommentSerializer(serializers.ModelSerializer):
    user_name = serializers.SerializerMethodField()

    class Meta:
        model = Comment
        fields = ['id', 'user', 'user_name', 'text', 'created_at']
        read_only_fields = ['user', 'created_at']

    def get_user_name(self, obj):
        # Other clients see this: first name or a neutral label, never the
        # username (which is an email address).
        from .notifications import public_display_name
        return public_display_name(obj.user)

class PhotoSerializer(serializers.ModelSerializer):
    dog_name = serializers.CharField(source='dog.name', read_only=True)
    created_at = serializers.DateTimeField(read_only=True)
    comments = CommentSerializer(many=True, read_only=True)

    class Meta:
        model = Photo
        fields = ['id', 'dog', 'dog_name', 'media_type', 'file', 'thumbnail', 'taken_at', 'created_at', 'comments']
        # The thumbnail is made by the server from `file`; a client-sent one
        # was stored as uploaded, under the client's filename.
        read_only_fields = ['created_at', 'thumbnail']

    def validate(self, attrs):
        # `file` is a FileField (it has to accept video), so nothing validates
        # it by default — and its signed link is opened on the main domain with
        # no login, so an uploaded .html must never get as far as being stored.
        from .validators import validate_media_upload
        uploaded = attrs.get('file')
        if uploaded is not None:
            media_type = attrs.get(
                'media_type', getattr(self.instance, 'media_type', None) or 'PHOTO')
            validate_media_upload(uploaded, media_type)
        return super().validate(attrs)

class DateChangeRequestSerializer(serializers.ModelSerializer):
    dog_name = serializers.CharField(source='dog.name', read_only=True)
    dog_profile_image = serializers.SerializerMethodField()
    owner_name = serializers.SerializerMethodField()
    approved_by_name = serializers.CharField(source='approved_by.username', read_only=True)
    approved_at = serializers.DateTimeField(read_only=True)
    new_date_summary = serializers.SerializerMethodField()

    class Meta:
        model = DateChangeRequest
        fields = ['id', 'dog', 'dog_name', 'dog_profile_image', 'owner_name', 'request_type', 'original_date', 'new_date', 'status', 'is_charged', 'approved_by_name', 'approved_at', 'created_at', 'new_date_summary']
        read_only_fields = ['created_at', 'approved_by_name', 'approved_at', 'status']

    def get_owner_name(self, obj):
        return owner_display_name(obj.dog.owner)

    def get_dog_profile_image(self, obj):
        image = obj.dog.profile_image
        if not image:
            return None
        request = self.context.get('request')
        return request.build_absolute_uri(image.url) if request else image.url

    def get_new_date_summary(self, obj):
        """Staff-only snapshot of the day the dog is asking to be added to:
        dogs already booked in (and the capacity) plus the staff due to work
        it, minus the P4TD house account. This is what decides whether an
        additional day gets approved, so it rides along with every pending
        ADD_DAY/CHANGE request. Owners never see it (staffing is internal),
        and resolved requests skip it — the day has moved on since the
        decision, so the numbers would no longer mean anything.

        One ScheduleIndex per distinct date per response, cached on the
        serializer context so a list of requests for the same day costs one
        set of queries.
        """
        request = self.context.get('request')
        if request is None or not request.user.is_staff:
            return None
        if obj.status != 'PENDING' or obj.request_type not in ('ADD_DAY', 'CHANGE') or not obj.new_date:
            return None
        cache = self.context.setdefault('_new_date_summaries', {})
        if obj.new_date not in cache:
            from .scheduling import day_booking_summary
            cache[obj.new_date] = day_booking_summary(obj.new_date)
        return cache[obj.new_date]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        # Only staff can modify status, regular users can't. is_charged drives
        # the late-change fee and is computed server-side for owner requests, so
        # a non-staff client must not be able to set it (B2).
        if request and not request.user.is_staff:
            self.fields['status'].read_only = True
            self.fields['is_charged'].read_only = True

    def validate(self, data):
        # Enforce request_type/date coherence so an incoherent combo can't skip
        # the capacity guard or unassign a dog with nowhere to go (B25).
        request_type = data.get('request_type', getattr(self.instance, 'request_type', None))
        original_date = data.get('original_date', getattr(self.instance, 'original_date', None))
        new_date = data.get('new_date', getattr(self.instance, 'new_date', None))
        if request_type == 'ADD_DAY' and not new_date:
            raise serializers.ValidationError({'new_date': 'An additional-day request needs a new date.'})
        if request_type == 'CANCEL' and not original_date:
            raise serializers.ValidationError({'original_date': 'A cancellation needs an original date.'})
        if request_type == 'CHANGE':
            if not original_date or not new_date:
                raise serializers.ValidationError('A date change needs both an original and a new date.')
            if original_date == new_date:
                raise serializers.ValidationError({'new_date': 'The new date must differ from the original date.'})
        return data

class GroupMediaSerializer(serializers.ModelSerializer):
    uploaded_by_name = serializers.SerializerMethodField()
    uploaded_by_profile_photo = serializers.SerializerMethodField()
    reactions = serializers.SerializerMethodField()
    user_reaction = serializers.SerializerMethodField()
    comments = CommentSerializer(many=True, read_only=True)
    tagged_dogs = serializers.SerializerMethodField()
    tagged_dog_ids = serializers.PrimaryKeyRelatedField(
        queryset=Dog.objects.all(), many=True, required=False, source='tagged_dogs', write_only=True,
    )

    class Meta:
        model = GroupMedia
        fields = ['id', 'uploaded_by', 'uploaded_by_name', 'uploaded_by_profile_photo', 'media_type', 'file', 'thumbnail', 'caption', 'tagged_dogs', 'tagged_dog_ids', 'reactions', 'user_reaction', 'comments', 'created_at']
        read_only_fields = ['uploaded_by', 'created_at', 'thumbnail']

    def validate(self, attrs):
        # Same FileField exposure as PhotoSerializer. Staff-only, so lower risk,
        # but it writes to the same publicly-served media root.
        from .validators import validate_media_upload
        uploaded = attrs.get('file')
        if uploaded is not None:
            media_type = attrs.get(
                'media_type', getattr(self.instance, 'media_type', None) or 'PHOTO')
            validate_media_upload(uploaded, media_type)
        return super().validate(attrs)

    def get_uploaded_by_name(self, obj):
        from .notifications import public_display_name
        return public_display_name(obj.uploaded_by)

    def get_uploaded_by_profile_photo(self, obj):
        try:
            if obj.uploaded_by.profile.profile_photo:
                request = self.context.get('request')
                if request:
                    return request.build_absolute_uri(obj.uploaded_by.profile.profile_photo.url)
                return obj.uploaded_by.profile.profile_photo.url
        except Exception:
            pass
        return None

    def get_reactions(self, obj):
        # Count from the prefetched reactions in Python so a page of items costs
        # one query for all reactions instead of one COUNT query per item.
        counts = {}
        for reaction in obj.reactions.all():
            counts[reaction.emoji] = counts.get(reaction.emoji, 0) + 1
        return counts

    def get_user_reaction(self, obj):
        request = self.context.get('request')
        if not (request and request.user.is_authenticated):
            return None
        # The viewset prefetches the current user's reactions into `my_reactions`
        # (see GroupMediaViewSet.get_queryset) to avoid a per-item query.
        my_reactions = getattr(obj, 'my_reactions', None)
        if my_reactions is not None:
            return my_reactions[0].emoji if my_reactions else None
        # Fallback for callers that didn't prefetch (e.g. single-object actions).
        reaction = obj.reactions.filter(user=request.user).first()
        return reaction.emoji if reaction else None

    def get_tagged_dogs(self, obj):
        request = self.context.get('request')
        result = []
        for dog in obj.tagged_dogs.all():
            entry = {'id': dog.id, 'name': dog.name, 'profile_image': None}
            if dog.profile_image and request:
                entry['profile_image'] = request.build_absolute_uri(dog.profile_image.url)
            result.append(entry)
        return result

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get('request')
        if request:
            if instance.file:
                data['file'] = request.build_absolute_uri(instance.file.url)
            if instance.thumbnail:
                data['thumbnail'] = request.build_absolute_uri(instance.thumbnail.url)
        return data

class BoardingRequestHistorySerializer(serializers.ModelSerializer):
    changed_by_name = serializers.CharField(source='changed_by.username', read_only=True)

    class Meta:
        model = BoardingRequestHistory
        fields = ['id', 'changed_by', 'changed_by_name', 'from_status', 'to_status', 'changed_at']
        read_only_fields = ['id', 'changed_by', 'changed_by_name', 'from_status', 'to_status', 'changed_at']

class BoardingRequestSerializer(serializers.ModelSerializer):
    dog_names = serializers.SerializerMethodField()
    owner_name = serializers.SerializerMethodField()
    approved_by_name = serializers.CharField(source='approved_by.username', read_only=True)
    approved_at = serializers.DateTimeField(read_only=True)
    assigned_staff_name = serializers.SerializerMethodField()
    history = BoardingRequestHistorySerializer(many=True, read_only=True)
    dogs = serializers.PrimaryKeyRelatedField(many=True, queryset=Dog.objects.all())
    # The owner's pending request to move an approved stay's dates. Written
    # only through request_change/review_change/withdraw_change.
    has_pending_change = serializers.BooleanField(read_only=True)
    change_requested_by_name = serializers.SerializerMethodField()

    class Meta:
        model = BoardingRequest
        fields = ['id', 'owner', 'owner_name', 'dogs', 'dog_names', 'start_date', 'end_date', 'special_instructions', 'status', 'approved_by_name', 'approved_at', 'assigned_staff', 'assigned_staff_name', 'created_at', 'updated_at', 'history',
                  'has_pending_change', 'requested_start_date', 'requested_end_date', 'change_note', 'change_requested_by_name', 'change_requested_at']
        read_only_fields = ['owner', 'status', 'approved_by_name', 'approved_at', 'assigned_staff', 'assigned_staff_name', 'created_at', 'updated_at', 'history',
                            'requested_start_date', 'requested_end_date', 'change_note', 'change_requested_at']

    def get_change_requested_by_name(self, obj):
        # Staff see clients by full name; a co-owner sees the other owner by
        # first name only, like every other client-to-client surface.
        who = obj.change_requested_by
        if who is None:
            return None
        request = self.context.get('request')
        if request is not None and request.user.is_staff:
            return owner_display_name(who)
        from .notifications import public_display_name
        return public_display_name(who)

    def get_dog_names(self, obj):
        return [dog.name for dog in obj.dogs.all()]

    def get_assigned_staff_name(self, obj):
        s = obj.assigned_staff
        if not s:
            return None
        return s.first_name or s.username

    def get_owner_name(self, obj):
        return owner_display_name(obj.owner)

    def validate(self, data):
        # Fall back to the instance on partial updates so a PATCH that omits the
        # dates doesn't KeyError into a 500 (B28).
        start = data.get('start_date', getattr(self.instance, 'start_date', None))
        end = data.get('end_date', getattr(self.instance, 'end_date', None))
        if start and end and start > end:
            raise serializers.ValidationError("Start date must be before end date")

        # Flag duplicate bookings: the same dog can't board twice on the same
        # day, so reject any request whose dates overlap an existing PENDING
        # or APPROVED request for that dog. DENIED requests don't block.
        dogs = data.get('dogs')
        if dogs is None and self.instance is not None:
            dogs = self.instance.dogs.all()
        if start and end and dogs:
            conflicts = []
            for dog in dogs:
                clash = dog.boarding_requests.filter(
                    status__in=['PENDING', 'APPROVED'],
                    start_date__lte=end,
                    end_date__gte=start,
                )
                if self.instance is not None:
                    clash = clash.exclude(pk=self.instance.pk)
                clash = clash.first()
                if clash:
                    conflicts.append(
                        f"{dog.name} is already booked in for boarding "
                        f"{clash.start_date.strftime('%d/%m/%Y')} to {clash.end_date.strftime('%d/%m/%Y')} "
                        f"({clash.get_status_display().lower()})"
                    )
            if conflicts:
                raise serializers.ValidationError(
                    '; '.join(conflicts) + ". Please check the existing booking before adding another."
                )
        return data

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        if request and not request.user.is_staff:
            # Limit dog choices to dogs this user owns or co-owns.
            #
            # Two bugs fixed here at once:
            #
            # 1. `dogs` is declared with many=True, so self.fields['dogs'] is a
            #    ManyRelatedField *wrapper*. Assigning .queryset on the wrapper
            #    sets an attribute nothing reads — each pk is validated by
            #    child_relation. The scoping was therefore a no-op, and ANY
            #    authenticated owner could create a boarding request naming
            #    another customer's dog (whose name then appears in the
            #    response and on the staff board).
            # 2. It scoped on owner only. The app's dog picker lists co-owned
            #    dogs too (DogViewSet scopes on owner OR additional_owners), so
            #    once (1) is fixed a partner's valid choice would 400 as
            #    "Invalid pk" and they could not book boarding at all.
            owned = Dog.objects.filter(
                Q(owner=request.user) | Q(additional_owners=request.user)
            ).distinct()
            self.fields['dogs'].child_relation.queryset = owned

class DailyDogAssignmentSerializer(serializers.ModelSerializer):
    dog_name = serializers.CharField(source='dog.name', read_only=True)
    dog_profile_image = serializers.ImageField(source='dog.profile_image', read_only=True)
    # Cached coordinates for the staff map: an alternative address chosen for
    # the day (DailyDogAssignment.location), else the dog's own. Null when the
    # address has no postcode or couldn't be geocoded — the app pins it at base.
    latitude = serializers.SerializerMethodField()
    longitude = serializers.SerializerMethodField()
    staff_member_name = serializers.SerializerMethodField()
    owner_name = serializers.SerializerMethodField()
    owner_address = serializers.SerializerMethodField()
    owner_phone = serializers.SerializerMethodField()
    pickup_instructions = serializers.SerializerMethodField()
    is_boarding = serializers.SerializerMethodField()
    boarding_first_day = serializers.SerializerMethodField()
    boarding_last_day = serializers.SerializerMethodField()
    needs_pickup = serializers.SerializerMethodField()
    needs_dropoff = serializers.SerializerMethodField()
    effective_owner_brings = serializers.BooleanField(read_only=True)
    effective_owner_collects = serializers.BooleanField(read_only=True)
    effective_owner_brings_time = serializers.TimeField(read_only=True)
    effective_owner_collects_time = serializers.TimeField(read_only=True)
    day_changes = serializers.SerializerMethodField()
    # Alternative addresses chosen for this day's legs (null = the dog's own
    # address), and the dog's alternatives to choose from. Set through
    # transport/, which checks the address is this dog's — not this PATCH.
    alternative_addresses = DogAddressBriefSerializer(source='dog.alternative_addresses', many=True, read_only=True)
    pickup_address_text = serializers.CharField(read_only=True)
    dropoff_address_text = serializers.CharField(read_only=True)
    # The owner's "After 15:30" / "After 16:00" drop-off preference, so the
    # driver sees it on the pickup list. Blank = no preference.
    preferred_dropoff_time = serializers.CharField(source='dog.preferred_dropoff_time', read_only=True)

    class Meta:
        model = DailyDogAssignment
        fields = [
            'id', 'dog', 'dog_name', 'dog_profile_image', 'latitude', 'longitude',
            'staff_member', 'staff_member_name',
            'owner_name', 'owner_address', 'owner_phone', 'pickup_instructions',
            'date', 'status', 'is_boarding',
            'boarding_first_day', 'boarding_last_day',
            'needs_pickup', 'needs_dropoff',
            'owner_brings', 'owner_collects', 'owner_brings_time', 'owner_collects_time',
            'effective_owner_brings', 'effective_owner_collects',
            'effective_owner_brings_time', 'effective_owner_collects_time',
            'day_changes',
            'pickup_address', 'dropoff_address', 'alternative_addresses',
            'pickup_address_text', 'dropoff_address_text',
            'preferred_dropoff_time',
            'sort_order', 'created_at', 'updated_at',
        ]
        read_only_fields = ['created_at', 'updated_at', 'pickup_address', 'dropoff_address']

    def get_latitude(self, obj):
        return obj.location[0]

    def get_longitude(self, obj):
        return obj.location[1]

    def get_day_changes(self, obj):
        # How this dog's day differs from its routine (scheduling.day_changes
        # kinds: EXTRA, TRANSPORT, BOARDING_START, ...). Only the roster views
        # (today / my_assignments) compute it; elsewhere it is empty.
        return self.context.get('day_change_kinds', {}).get(obj.dog_id, [])

    def get_staff_member_name(self, obj):
        # Null once the staff member who drove this day has left and been
        # deleted — the attendance row survives them (SET_NULL), so the day is
        # still billed, just no longer attributed.
        user = obj.staff_member
        if user is None:
            return None
        if user.first_name:
            return user.first_name
        return user.username

    def get_owner_name(self, obj):
        return owner_display_name(obj.dog.owner)

    def get_owner_address(self, obj):
        # Pickup address lives on the dog, not the owner profile. On a day an
        # alternative address is used it says so in the text, so app builds
        # that only know this field still send the driver to the right house.
        home = obj.dog.address or ''
        if not obj.pickup_address_id and not obj.dropoff_address_id:
            return home or None
        pickup, dropoff = obj.pickup_address_text, obj.dropoff_address_text
        if obj.pickup_address_id == obj.dropoff_address_id:
            return f'TODAY: {obj.pickup_address.display_name}\n{pickup}'
        lines = []
        if obj.pickup_address_id:
            lines.append(f'PICK UP: {obj.pickup_address.display_name}\n{pickup}')
        else:
            lines.append(f'PICK UP: home\n{pickup}')
        if obj.dropoff_address_id:
            lines.append(f'DROP OFF: {obj.dropoff_address.display_name}\n{dropoff}')
        else:
            lines.append(f'DROP OFF: home\n{dropoff}')
        return '\n\n'.join(lines)

    def get_owner_phone(self, obj):
        # The dog's contact number first — it is the one staff ring by
        # default — falling back to the owner's own number.
        if obj.dog.contact_number:
            return obj.dog.contact_number
        try:
            return obj.dog.owner.profile.phone_number or None
        except Exception:
            return None

    def get_pickup_instructions(self, obj):
        # Per dog: the field name is kept for app builds that read it here.
        # An alternative address's own instructions come first on its day.
        own = obj.dog.access_instructions or ''
        extra = []
        seen = set()
        for address in (obj.pickup_address, obj.dropoff_address):
            if address is None or not address.access_instructions or address.id in seen:
                continue
            seen.add(address.id)
            extra.append(f'{address.display_name}: {address.access_instructions}')
        text = '\n\n'.join(extra + ([own] if own else []))
        return text or None

    def _boarding_on(self, obj, context_key, target_date):
        # When the view supplies the per-date boarding sets (computed once for
        # the whole roster via _boarding_context), use them instead of an
        # exists() query per row (B7). Single-object serializations fall back
        # to the model's per-row query.
        boarding = self.context.get(context_key)
        if boarding is not None:
            return obj.dog_id in boarding
        return BoardingRequest.objects.filter(
            dogs=obj.dog_id,
            status='APPROVED',
            start_date__lte=target_date,
            end_date__gte=target_date,
        ).exists()

    def get_is_boarding(self, obj):
        return self._boarding_on(obj, 'boarding_dog_ids', obj.date)

    def _overnight(self, obj, context_key, night):
        # Whether the dog sleeps at the carer's on ``night`` — the roster
        # views precompute it (see _boarding_context), one object asks.
        overnight = self.context.get(context_key)
        if overnight is not None:
            return obj.dog_id in overnight
        return obj._boards_overnight(night)

    def get_boarding_first_day(self, obj):
        from datetime import timedelta
        return self.get_is_boarding(obj) and not self._overnight(
            obj, 'boarding_prev_dog_ids', obj.date - timedelta(days=1))

    def get_boarding_last_day(self, obj):
        return self.get_is_boarding(obj) and not self._overnight(
            obj, 'boarding_next_dog_ids', obj.date)

    def get_needs_pickup(self, obj):
        # Staff collect the dog this morning: never when the owner brings it,
        # and for boarding dogs only on the first day of the stay (after that
        # the dog wakes up with the boarding staff member).
        if obj.effective_owner_brings:
            return False
        return not self.get_is_boarding(obj) or self.get_boarding_first_day(obj)

    def get_needs_dropoff(self, obj):
        # Staff return the dog home tonight: never when the owner collects it,
        # and for boarding dogs only on the last day of the stay (before that
        # it sleeps over with the boarding staff member).
        if obj.effective_owner_collects:
            return False
        return not self.get_is_boarding(obj) or self.get_boarding_last_day(obj)


class DogWeekdayPickupSerializer(serializers.ModelSerializer):
    dog_name = serializers.CharField(source='dog.name', read_only=True)
    staff_member_name = serializers.SerializerMethodField()

    class Meta:
        model = DogWeekdayPickup
        fields = [
            'id', 'dog', 'dog_name', 'weekday',
            'staff_member', 'staff_member_name',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['created_at', 'updated_at']

    def get_staff_member_name(self, obj):
        if obj.staff_member.first_name:
            return obj.staff_member.first_name
        return obj.staff_member.username


class SupportMessageSerializer(serializers.ModelSerializer):
    sender_name = serializers.SerializerMethodField()
    is_staff = serializers.BooleanField(source='sender.is_staff', read_only=True)

    class Meta:
        model = SupportMessage
        fields = ['id', 'query', 'sender', 'sender_name', 'is_staff', 'text', 'created_at']
        read_only_fields = ['id', 'sender', 'created_at', 'query']

    def get_sender_name(self, obj):
        if obj.sender.first_name:
            return obj.sender.first_name
        return obj.sender.username

class SupportQuerySerializer(serializers.ModelSerializer):
    owner_name = serializers.SerializerMethodField()
    owner_dogs = serializers.SerializerMethodField()
    messages = SupportMessageSerializer(many=True, read_only=True)
    resolved_by_name = serializers.CharField(source='resolved_by.username', read_only=True, default=None)
    last_message_at = serializers.SerializerMethodField()
    message_count = serializers.SerializerMethodField()

    class Meta:
        model = SupportQuery
        fields = [
            'id', 'owner', 'owner_name', 'owner_dogs', 'subject', 'status',
            'has_unread_reply', 'staff_has_unread', 'resolved_by_name', 'resolved_at',
            'messages', 'message_count', 'last_message_at',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'owner', 'owner_dogs', 'status', 'has_unread_reply', 'staff_has_unread', 'resolved_by_name', 'resolved_at', 'created_at', 'updated_at']

    def get_owner_name(self, obj):
        return owner_display_name(obj.owner)

    def get_owner_dogs(self, obj):
        """Staff-only: the dogs on the owner's account (owned or co-owned),
        so the conversation header can say who the thread is about and open
        the dog. Owners get null — they know their own dogs."""
        request = self.context.get('request')
        if not request or not request.user.is_staff:
            return None
        dogs = {dog.id: dog for dog in obj.owner.dogs.all()}
        for dog in obj.owner.additional_dogs.all():
            dogs.setdefault(dog.id, dog)
        return [
            {
                'id': dog.id,
                'name': dog.name,
                'profile_image': request.build_absolute_uri(dog.profile_image.url) if dog.profile_image else None,
            }
            for dog in sorted(dogs.values(), key=lambda dog: dog.name.lower())
        ]

    def get_last_message_at(self, obj):
        # Read from the prefetched messages cache instead of a fresh query/row (B29).
        msgs = list(obj.messages.all())
        if msgs:
            return max(m.created_at for m in msgs).isoformat()
        return obj.created_at.isoformat()

    def get_message_count(self, obj):
        return len(obj.messages.all())

class SupportQueryListSerializer(serializers.ModelSerializer):
    owner_name = serializers.SerializerMethodField()
    last_message_at = serializers.SerializerMethodField()
    message_count = serializers.SerializerMethodField()

    class Meta:
        model = SupportQuery
        fields = [
            'id', 'owner', 'owner_name', 'subject', 'status',
            'has_unread_reply', 'staff_has_unread', 'message_count', 'last_message_at',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'owner', 'status', 'has_unread_reply', 'staff_has_unread', 'created_at', 'updated_at']

    def get_owner_name(self, obj):
        return owner_display_name(obj.owner)

    def get_last_message_at(self, obj):
        # The list view annotates both numbers (SupportQueryViewSet.get_queryset)
        # so no message rows are loaded; anything else falls back to the
        # prefetched messages cache (B29).
        if hasattr(obj, 'message_total'):
            return (obj.last_message or obj.created_at).isoformat()
        msgs = list(obj.messages.all())
        if msgs:
            return max(m.created_at for m in msgs).isoformat()
        return obj.created_at.isoformat()

    def get_message_count(self, obj):
        if hasattr(obj, 'message_total'):
            return obj.message_total
        return len(obj.messages.all())


class ClosureDaySerializer(serializers.ModelSerializer):
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ClosureDay
        fields = ['id', 'date', 'closure_type', 'reason', 'capacity_override', 'created_by', 'created_by_name', 'created_at']
        read_only_fields = ['id', 'created_by', 'created_by_name', 'created_at']

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.first_name or obj.created_by.username
        return None


class VaccinationRecordSerializer(serializers.ModelSerializer):
    dog_name = serializers.CharField(source='dog.name', read_only=True)
    status = serializers.CharField(read_only=True)
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = VaccinationRecord
        fields = ['id', 'dog', 'dog_name', 'name', 'date_administered', 'expiry_date', 'notes', 'status', 'created_by_name', 'created_at']
        read_only_fields = ['id', 'created_by_name', 'created_at']

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.first_name or obj.created_by.username
        return None

    def validate(self, attrs):
        administered = attrs.get('date_administered', getattr(self.instance, 'date_administered', None))
        expiry = attrs.get('expiry_date', getattr(self.instance, 'expiry_date', None))
        if administered and expiry and expiry <= administered:
            raise serializers.ValidationError({'expiry_date': 'Expiry date must be after the date administered.'})
        return attrs


class VaccinationCertificateSerializer(serializers.ModelSerializer):
    dog_name = serializers.CharField(source='dog.name', read_only=True)
    uploaded_by_name = serializers.SerializerMethodField()
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = VaccinationCertificate
        fields = [
            'id', 'dog', 'dog_name', 'file', 'vaccination_date', 'original_filename',
            'content_type', 'size_bytes', 'uploaded_by', 'uploaded_by_name', 'download_url',
            'created_at',
        ]
        # uploaded_by is read-only and set from the request: the app compares it
        # with the signed-in user to know whether to offer "Remove".
        read_only_fields = ['id', 'original_filename', 'content_type', 'size_bytes',
                            'uploaded_by', 'created_at']
        # `file` is write-only. Serialising a FileField means calling .url,
        # and this storage has none (api/certificates.py); even if it did, a
        # path under private-media/ is a storage layout we never disclose.
        # The gated download URL is the only way out.
        extra_kwargs = {'file': {'write_only': True}}

    def get_uploaded_by_name(self, obj):
        if obj.uploaded_by:
            return obj.uploaded_by.first_name or obj.uploaded_by.username
        return None

    def get_download_url(self, obj):
        path = f'/api/vaccination-certificates/{obj.pk}/download/'
        request = self.context.get('request')
        return request.build_absolute_uri(path) if request else path

    def validate(self, attrs):
        """Swap the upload for the bytes we are prepared to keep.

        Everything stored is produced by prepare_certificate: a Pillow
        re-encode for images, inspected original bytes for a PDF. The
        client's filename and Content-Type are never trusted for anything
        but the display name, and that is sanitised.
        """
        from .certificates import CertificateRejected, prepare_certificate, safe_original_filename
        upload = attrs.get('file')
        if upload is not None:
            try:
                prepared = prepare_certificate(upload)
            except CertificateRejected as exc:
                raise serializers.ValidationError({'file': [str(exc)]})
            attrs['file'] = prepared.file
            attrs['content_type'] = prepared.content_type
            attrs['size_bytes'] = prepared.file.size
            attrs['original_filename'] = safe_original_filename(getattr(upload, 'name', ''))
        return super().validate(attrs)


class WaitlistEntrySerializer(serializers.ModelSerializer):
    dog_name = serializers.CharField(source='dog.name', read_only=True)

    class Meta:
        model = WaitlistEntry
        fields = ['id', 'dog', 'dog_name', 'date', 'status', 'created_at', 'notified_at']
        read_only_fields = ['id', 'status', 'created_at', 'notified_at']


class DogNoteSerializer(serializers.ModelSerializer):
    dog_name = serializers.CharField(source='dog.name', read_only=True)
    related_dog_name = serializers.CharField(source='related_dog.name', read_only=True, default=None)
    extra_dog_names = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = DogNote
        fields = ['id', 'dog', 'dog_name', 'related_dog', 'related_dog_name', 'extra_dogs', 'extra_dog_names', 'note_type', 'text', 'is_positive', 'created_by', 'created_by_name', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_by', 'created_by_name', 'created_at', 'updated_at']
        extra_kwargs = {'extra_dogs': {'required': False}}

    def get_extra_dog_names(self, obj):
        return [d.name for d in obj.extra_dogs.all()]

    def validate(self, attrs):
        """A group is a compatibility note with ``related_dog`` set plus the
        rest in ``extra_dogs``; nobody may appear in it twice."""
        extra = attrs.get('extra_dogs')
        if extra:
            note_type = attrs.get('note_type', getattr(self.instance, 'note_type', None))
            dog = attrs.get('dog', getattr(self.instance, 'dog', None))
            related = attrs.get('related_dog', getattr(self.instance, 'related_dog', None))
            if note_type != 'COMPATIBILITY' or related is None:
                raise serializers.ValidationError({
                    'extra_dogs': 'Only a compatibility note with a related dog can name more dogs.',
                })
            ids = [d.id for d in extra]
            if len(set(ids)) != len(ids) or {dog.id, related.id} & set(ids):
                raise serializers.ValidationError({'extra_dogs': 'Each dog can be in the group once.'})
        return attrs

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.first_name or obj.created_by.username
        return None


class StaffAvailabilitySerializer(serializers.ModelSerializer):
    staff_member_name = serializers.SerializerMethodField()
    day_name = serializers.SerializerMethodField()

    class Meta:
        model = StaffAvailability
        fields = ['id', 'staff_member', 'staff_member_name', 'day_of_week', 'day_name', 'is_available', 'is_available_daycare', 'is_available_boarding', 'note']
        read_only_fields = ['id', 'staff_member_name', 'day_name']

    def get_staff_member_name(self, obj):
        if obj.staff_member.first_name:
            return obj.staff_member.first_name
        return obj.staff_member.username

    def get_day_name(self, obj):
        day_map = {1: 'Monday', 2: 'Tuesday', 3: 'Wednesday', 4: 'Thursday', 5: 'Friday', 6: 'Saturday', 7: 'Sunday'}
        return day_map.get(obj.day_of_week, 'Unknown')


class DayOffRequestSerializer(serializers.ModelSerializer):
    staff_member_name = serializers.SerializerMethodField()
    reviewed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = DayOffRequest
        fields = [
            'id', 'staff_member', 'staff_member_name', 'date', 'reason',
            'status', 'reviewed_by', 'reviewed_by_name', 'reviewed_at', 'created_at',
        ]
        read_only_fields = ['id', 'staff_member', 'staff_member_name', 'status', 'reviewed_by', 'reviewed_by_name', 'reviewed_at', 'created_at']

    def get_staff_member_name(self, obj):
        if obj.staff_member.first_name:
            return obj.staff_member.first_name
        return obj.staff_member.username

    def get_reviewed_by_name(self, obj):
        if obj.reviewed_by:
            return obj.reviewed_by.first_name or obj.reviewed_by.username
        return None


class DogProfileChangeRequestSerializer(serializers.ModelSerializer):
    dog_name = serializers.CharField(source='dog.name', read_only=True)
    dog_profile_image = serializers.ImageField(source='dog.profile_image', read_only=True)
    requested_by_name = serializers.SerializerMethodField()
    reviewed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = DogProfileChangeRequest
        fields = [
            'id', 'dog', 'dog_name', 'dog_profile_image',
            'requested_by', 'requested_by_name',
            'proposed_changes', 'proposed_image', 'delete_image',
            'status', 'reviewed_by', 'reviewed_by_name', 'reviewed_at',
            'created_at',
        ]
        read_only_fields = [
            'id', 'requested_by', 'requested_by_name',
            # proposed_changes/image/delete are only ever built server-side from
            # a fixed whitelist; never accept them from the client (B19).
            'proposed_changes', 'proposed_image', 'delete_image',
            'status', 'reviewed_by', 'reviewed_by_name', 'reviewed_at',
            'created_at',
        ]

    def get_requested_by_name(self, obj):
        if obj.requested_by.first_name:
            return obj.requested_by.first_name
        return obj.requested_by.username

    def get_reviewed_by_name(self, obj):
        if obj.reviewed_by:
            return obj.reviewed_by.first_name or obj.reviewed_by.username
        return None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get('request')
        if request:
            if instance.proposed_image:
                data['proposed_image'] = request.build_absolute_uri(instance.proposed_image.url)
            if instance.dog.profile_image:
                data['dog_profile_image'] = request.build_absolute_uri(instance.dog.profile_image.url)
        return data


class ContactInquirySerializer(serializers.ModelSerializer):
    service_display = serializers.CharField(source='get_service_display', read_only=True)

    class Meta:
        from website.models import ContactInquiry
        model = ContactInquiry
        fields = ['id', 'name', 'email', 'service', 'service_display', 'message', 'is_read', 'is_replied', 'created_at']
        read_only_fields = ['id', 'name', 'email', 'service', 'service_display', 'message', 'created_at']


class PublicContactInquirySerializer(serializers.ModelSerializer):
    """Anonymous enquiries from the app's logged-out landing page. Unlike
    ContactInquirySerializer (staff read/manage), the content fields are
    writable; `website` is a honeypot mirroring the website contact form."""
    website = serializers.CharField(required=False, allow_blank=True, write_only=True)
    # The model field is an uncapped TextField; mirror the website form's limit.
    message = serializers.CharField(max_length=2000)

    class Meta:
        from website.models import ContactInquiry
        model = ContactInquiry
        fields = ['name', 'email', 'service', 'message', 'website']

    def create(self, validated_data):
        validated_data.pop('website', None)
        return super().create(validated_data)


# Current Privacy Policy version users must accept at sign-up. Bump this when
# the policy materially changes (matches the "Last updated" date on the page).
PRIVACY_POLICY_VERSION = '2026-12-24'


class UserCreateWithPrivacySerializer(DjoserUserCreateSerializer):
    """Djoser user-create serializer that also requires Privacy Policy
    acceptance and records when/which version was accepted on the profile."""

    accept_privacy = serializers.BooleanField(write_only=True, required=True)

    class Meta(DjoserUserCreateSerializer.Meta):
        # Include first/last name so they're saved at sign-up (djoser's default
        # create serializer omits them), plus our privacy acceptance flag.
        fields = tuple(DjoserUserCreateSerializer.Meta.fields) + (
            'first_name', 'last_name', 'accept_privacy',
        )
        # Other clients see each other by first name only (feed comments,
        # reactions), so an account needs one.
        # Email is required: User.email is blank=True, so the model serializer
        # made it optional, and a sign-up that left it out kept whatever
        # username it sent — including somebody else's email address, which
        # then shadowed that person's email sign-in (auth_backends.py).
        extra_kwargs = {
            'first_name': {'required': True, 'allow_blank': False},
            'email': {'required': True, 'allow_blank': False},
        }

    def validate_email(self, value):
        # Django's User.email has no unique constraint. Duplicates break the
        # password-reset flow (two accounts, one mailbox, an ambiguous code), so
        # reject them at sign-up rather than discovering it when someone can't
        # get back into their account.
        from django.contrib.auth.models import User as AuthUser
        if value and AuthUser.objects.filter(
                Q(email__iexact=value) | Q(username__iexact=value)).exists():
            raise serializers.ValidationError(
                'An account with this email address already exists.')
        return value

    def validate(self, attrs):
        # Remove our extra flag before djoser builds the User (User() has no
        # such kwarg), but require it to be explicitly true.
        accepted = attrs.pop('accept_privacy', False)
        if accepted is not True:
            raise serializers.ValidationError({
                'accept_privacy': 'You must accept the Privacy Policy to create an account.'
            })
        # People sign in with their email address, so the email *is* the
        # username. The app already sends them equal; make the server hold
        # the line for any other client.
        if attrs.get('email'):
            attrs['username'] = attrs['email']
        return super().validate(attrs)

    def create(self, validated_data):
        user = super().create(validated_data)
        # The post_save signal creates the profile; stamp the acceptance on it.
        from django.utils import timezone
        profile = user.profile
        profile.accepted_privacy_at = timezone.now()
        profile.accepted_privacy_version = PRIVACY_POLICY_VERSION
        profile.save(update_fields=['accepted_privacy_at', 'accepted_privacy_version'])
        return user


class VehicleMaintenanceRecordSerializer(serializers.ModelSerializer):
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = VehicleMaintenanceRecord
        fields = ['id', 'vehicle', 'event_type', 'previous_due_date', 'new_due_date', 'notes', 'created_by_name', 'created_at']
        read_only_fields = ['id', 'created_by_name', 'created_at']

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.first_name or obj.created_by.username
        return None


class VehicleDefectImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = VehicleDefectImage
        fields = ['id', 'image', 'thumbnail', 'created_at']
        read_only_fields = ['id', 'created_at']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get('request')
        if request:
            if instance.image:
                data['image'] = request.build_absolute_uri(instance.image.url)
            if instance.thumbnail:
                data['thumbnail'] = request.build_absolute_uri(instance.thumbnail.url)
        return data


class VehicleDefectCommentSerializer(serializers.ModelSerializer):
    user_name = serializers.SerializerMethodField()

    class Meta:
        model = VehicleDefectComment
        fields = ['id', 'user', 'user_name', 'text', 'created_at']
        read_only_fields = ['id', 'user', 'created_at']

    def get_user_name(self, obj):
        return obj.user.first_name or obj.user.username


class VehicleDefectSerializer(serializers.ModelSerializer):
    vehicle_name = serializers.CharField(source='vehicle.name', read_only=True)
    reported_by_name = serializers.SerializerMethodField()
    resolved_by_name = serializers.SerializerMethodField()
    images = VehicleDefectImageSerializer(many=True, read_only=True)
    comments = VehicleDefectCommentSerializer(many=True, read_only=True)

    class Meta:
        model = VehicleDefect
        fields = [
            'id', 'vehicle', 'vehicle_name', 'title', 'description', 'severity',
            'status', 'reported_by_name', 'resolved_by_name', 'resolved_at',
            'images', 'comments', 'created_at', 'updated_at',
        ]
        # Status changes only happen through the change_status action so they
        # always stamp resolved_by/resolved_at and notify the reporter.
        read_only_fields = ['id', 'status', 'resolved_at', 'created_at', 'updated_at']

    def get_reported_by_name(self, obj):
        if obj.reported_by:
            return obj.reported_by.first_name or obj.reported_by.username
        return None

    def get_resolved_by_name(self, obj):
        if obj.resolved_by:
            return obj.resolved_by.first_name or obj.resolved_by.username
        return None


class FacilityDefectImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = FacilityDefectImage
        fields = ['id', 'image', 'thumbnail', 'created_at']
        read_only_fields = ['id', 'created_at']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get('request')
        if request:
            if instance.image:
                data['image'] = request.build_absolute_uri(instance.image.url)
            if instance.thumbnail:
                data['thumbnail'] = request.build_absolute_uri(instance.thumbnail.url)
        return data


class FacilityDefectCommentSerializer(serializers.ModelSerializer):
    user_name = serializers.SerializerMethodField()

    class Meta:
        model = FacilityDefectComment
        fields = ['id', 'user', 'user_name', 'text', 'created_at']
        read_only_fields = ['id', 'user', 'created_at']

    def get_user_name(self, obj):
        return obj.user.first_name or obj.user.username


class FacilityDefectSerializer(serializers.ModelSerializer):
    reported_by_name = serializers.SerializerMethodField()
    resolved_by_name = serializers.SerializerMethodField()
    images = FacilityDefectImageSerializer(many=True, read_only=True)
    comments = FacilityDefectCommentSerializer(many=True, read_only=True)

    class Meta:
        model = FacilityDefect
        fields = [
            'id', 'title', 'location', 'description', 'severity',
            'status', 'reported_by_name', 'resolved_by_name', 'resolved_at',
            'images', 'comments', 'created_at', 'updated_at',
        ]
        # Status changes only happen through the change_status action so they
        # always stamp resolved_by/resolved_at and notify the reporter.
        read_only_fields = ['id', 'status', 'resolved_at', 'created_at', 'updated_at']

    def get_reported_by_name(self, obj):
        if obj.reported_by:
            return obj.reported_by.first_name or obj.reported_by.username
        return None

    def get_resolved_by_name(self, obj):
        if obj.resolved_by:
            return obj.resolved_by.first_name or obj.resolved_by.username
        return None


class VehicleSerializer(serializers.ModelSerializer):
    mot_status = serializers.CharField(read_only=True)
    service_status = serializers.CharField(read_only=True)
    tax_status = serializers.CharField(read_only=True)
    open_defect_count = serializers.SerializerMethodField()
    usual_driver = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.filter(is_staff=True), allow_null=True, required=False)
    usual_driver_name = serializers.SerializerMethodField()

    class Meta:
        model = Vehicle
        fields = [
            'id', 'name', 'registration', 'make', 'model', 'notes', 'image',
            'status', 'mot_due_date', 'service_due_date', 'tax_due_date', 'mot_status',
            'service_status', 'tax_status', 'open_defect_count', 'created_at', 'updated_at',
            'dog_capacity', 'usual_driver', 'usual_driver_name',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def get_usual_driver_name(self, obj):
        driver = obj.usual_driver
        return (driver.first_name or driver.username) if driver else None

    def get_open_defect_count(self, obj):
        # Count in Python from the prefetched defects to avoid a per-vehicle query
        return sum(1 for d in obj.defects.all() if d.status != 'RESOLVED')

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get('request')
        if request and instance.image:
            data['image'] = request.build_absolute_uri(instance.image.url)
        return data


class IntakeDogSerializer(serializers.ModelSerializer):
    """One dog on the booking form. ``certificate`` is a read-only summary of
    the vet's certificate attached through ``intake-requests/<id>/certificate/``
    (the form itself is JSON, so the file follows in its own request) — null
    until it arrives, which the review screen shows in red."""
    certificate = serializers.SerializerMethodField()

    class Meta:
        model = IntakeDog
        fields = [
            'id', 'name', 'sex', 'date_of_birth', 'is_spayed',
            'food_instructions', 'medical_notes', 'registered_vet',
            'daycare_days', 'schedule_type', 'fortnightly_start_date', 'last_vaccination_date',
            'last_flea_treatment_date', 'last_worm_treatment_date',
            'consents', 'enrichment_plan',
            'certificate', 'created_dog',
        ]
        read_only_fields = ['id', 'certificate', 'created_dog']

    def get_certificate(self, obj):
        if not obj.certificate_original_filename and not obj.certificate_file:
            return None
        return {
            'filename': obj.certificate_original_filename,
            'size_bytes': obj.certificate_size_bytes,
            'content_type': obj.certificate_content_type,
        }

    def validate_consents(self, value):
        from .consents import clean_consents
        try:
            return clean_consents(value)
        except ValueError as e:
            raise serializers.ValidationError(str(e))

    def validate_daycare_days(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError('daycare_days must be a list of day numbers (1-7).')
        for day in value:
            if isinstance(day, bool) or not isinstance(day, int) or day < 1 or day > 7:
                raise serializers.ValidationError('daycare_days must contain day numbers between 1 and 7.')
        return sorted(set(value))

    def validate_fortnightly_start_date(self, value):
        if value is None:
            return None
        from datetime import timedelta
        return value - timedelta(days=value.weekday())

    def validate(self, attrs):
        from datetime import timedelta

        attrs = super().validate(attrs)
        schedule_type = attrs.get('schedule_type', getattr(self.instance, 'schedule_type', 'weekly'))
        daycare_days = attrs.get('daycare_days', getattr(self.instance, 'daycare_days', []))
        if schedule_type != 'ad_hoc' and not daycare_days:
            raise serializers.ValidationError({
                'daycare_days': 'Choose at least one regular daycare day.'
            })
        start_date = attrs.get(
            'fortnightly_start_date',
            getattr(self.instance, 'fortnightly_start_date', None),
        )
        if schedule_type == 'fortnightly' and not start_date:
            # Older installed app builds do not send an anchor. Use the
            # current attendance week until they can choose one in the form.
            from django.utils import timezone
            start_date = timezone.localdate()
            start_date -= timedelta(days=start_date.weekday())
            attrs['fortnightly_start_date'] = start_date
        elif schedule_type != 'fortnightly':
            attrs['fortnightly_start_date'] = None
        return attrs


class IntakeRequestSerializer(serializers.ModelSerializer):
    """The app's booking form: owner contact details plus one or more dogs,
    written as nested IntakeDog rows in a single create."""
    dogs = IntakeDogSerializer(many=True)
    owner_name = serializers.SerializerMethodField()
    owner_email = serializers.SerializerMethodField()
    reviewed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = IntakeRequest
        fields = [
            'id', 'owner', 'owner_name', 'owner_email', 'phone_number',
            'emergency_contact_number',
            'address', 'postcode', 'pickup_instructions', 'additional_info',
            'status', 'denial_reason', 'reviewed_by_name', 'reviewed_at',
            'created_at', 'dogs',
        ]
        read_only_fields = [
            'id', 'owner', 'status', 'denial_reason', 'reviewed_by_name',
            'reviewed_at', 'created_at',
        ]
        # Only clients submit this form, and both numbers are copied onto
        # every dog it creates — the one place a client-required rule can be
        # enforced at creation, since clients never POST /api/dogs/ directly
        # (see views.CLIENT_REQUIRED_DOG_FIELDS).
        extra_kwargs = {
            'phone_number': {'required': True, 'allow_blank': False},
            'emergency_contact_number': {'required': True, 'allow_blank': False},
        }

    def get_owner_name(self, obj):
        return owner_display_name(obj.owner)

    def get_owner_email(self, obj):
        return obj.owner.email

    def get_reviewed_by_name(self, obj):
        if obj.reviewed_by:
            return obj.reviewed_by.first_name or obj.reviewed_by.username
        return None

    def validate_dogs(self, value):
        if not value:
            raise serializers.ValidationError('A booking form needs at least one dog.')
        return value

    def validate_postcode(self, value):
        return value.strip().upper()

    def create(self, validated_data):
        dogs_data = validated_data.pop('dogs')
        request = IntakeRequest.objects.create(**validated_data)
        IntakeDog.objects.bulk_create(
            IntakeDog(request=request, **dog_data) for dog_data in dogs_data
        )
        return request


def _digits(value):
    return ''.join(ch for ch in (value or '') if ch.isdigit())


def _postcode_key(value):
    return (value or '').replace(' ', '').upper()


def find_link_candidates(link_request, limit=8):
    """Existing dogs that might be the one a link request is about, best first.

    Every dog the requester doesn't already own is scored on the dog's name
    (exact, or one name containing the other), the postcode and the phone
    number (last nine digits, so "07700 900123" and "+44 7700 900123" agree).
    The dog table is a daycare's client book, a few hundred rows at most, so
    this scans it in Python rather than expressing digit-stripped phone
    matching in SQL. Returns ``(dog, matches)`` pairs; ``matches`` says which
    of name/postcode/phone agreed so staff can see why a dog is suggested.
    """
    owner = link_request.owner
    owned = set(Dog.objects.filter(Q(owner=owner) | Q(additional_owners=owner)).values_list('id', flat=True))
    name = link_request.dog_name.strip().lower()
    postcode = _postcode_key(link_request.postcode)
    phone = _digits(link_request.phone_number)
    phone_tail = phone[-9:] if len(phone) >= 9 else ''
    scored = []
    for dog in Dog.objects.select_related('owner').order_by('name'):
        if dog.id in owned:
            continue
        dog_name = dog.name.strip().lower()
        name_match = bool(name) and dog_name == name
        name_partial = bool(name) and not name_match and (name in dog_name or dog_name in name)
        postcode_match = bool(postcode) and _postcode_key(dog.postcode) == postcode
        phone_match = bool(phone_tail) and any(
            phone_tail in _digits(number) for number in (dog.contact_number, dog.emergency_contact_number))
        score = 3 * name_match + name_partial + 2 * postcode_match + 2 * phone_match
        if score:
            scored.append((score, dog, {'name': name_match, 'postcode': postcode_match, 'phone': phone_match}))
    scored.sort(key=lambda item: (-item[0], item[1].name.lower()))
    return [(dog, matches) for _, dog, matches in scored[:limit]]


class DogLinkRequestSerializer(serializers.ModelSerializer):
    """Link my dog: a client asks for a dog already on the books to be
    attached to their account. Staff see ``candidates`` — the existing dogs
    that match what the client gave, with why — and approve with one of
    them; owners always get ``null`` there, so the request can never be used
    to browse other people's dogs."""
    owner_name = serializers.SerializerMethodField()
    owner_email = serializers.SerializerMethodField()
    reviewed_by_name = serializers.SerializerMethodField()
    linked_dog_name = serializers.CharField(source='dog.name', read_only=True, default=None)
    candidates = serializers.SerializerMethodField()

    class Meta:
        model = DogLinkRequest
        fields = [
            'id', 'owner', 'owner_name', 'owner_email', 'dog_name', 'postcode',
            'phone_number', 'notes', 'status', 'denial_reason', 'dog',
            'linked_dog_name', 'reviewed_by_name', 'reviewed_at', 'created_at',
            'candidates',
        ]
        read_only_fields = [
            'id', 'owner', 'status', 'denial_reason', 'dog', 'reviewed_by_name',
            'reviewed_at', 'created_at',
        ]

    def get_owner_name(self, obj):
        return owner_display_name(obj.owner)

    def get_owner_email(self, obj):
        return obj.owner.email

    def get_reviewed_by_name(self, obj):
        if obj.reviewed_by:
            return obj.reviewed_by.first_name or obj.reviewed_by.username
        return None

    def validate_dog_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Tell us your dog's name.")
        return value

    def validate_postcode(self, value):
        return value.strip().upper()

    def get_candidates(self, obj):
        request = self.context.get('request')
        if not request or not request.user.is_staff or obj.status != 'PENDING':
            return None
        candidates = []
        for dog, matches in find_link_candidates(obj):
            image = dog.profile_image
            candidates.append({
                'id': dog.id,
                'name': dog.name,
                'profile_image': request.build_absolute_uri(image.url) if image else None,
                'postcode': dog.postcode,
                'owner_name': owner_display_name(dog.owner) if dog.owner_id else None,
                'matches': matches,
            })
        return candidates


class InvoiceLineSerializer(serializers.ModelSerializer):
    dog_name = serializers.SerializerMethodField()

    class Meta:
        model = InvoiceLine
        fields = ['id', 'dog', 'dog_name', 'description', 'quantity', 'unit_price', 'line_total', 'attendance_dates', 'is_adjustment']

    def get_dog_name(self, obj):
        return obj.dog.name if obj.dog else None


class PaymentRecordSerializer(serializers.ModelSerializer):
    recorded_by_name = serializers.SerializerMethodField()
    method_display = serializers.CharField(source='get_method_display', read_only=True)

    class Meta:
        model = PaymentRecord
        fields = ['id', 'amount', 'method', 'method_display', 'source', 'payment_date', 'recorded_by', 'recorded_by_name', 'notes', 'created_at']

    def get_recorded_by_name(self, obj):
        if obj.recorded_by:
            return obj.recorded_by.first_name or obj.recorded_by.username
        return None


class InvoiceSerializer(serializers.ModelSerializer):
    """Read serializer for invoices — all mutations happen through actions."""
    lines = InvoiceLineSerializer(many=True, read_only=True)
    payments = PaymentRecordSerializer(many=True, read_only=True)
    customer_details = serializers.SerializerMethodField()
    period_label = serializers.CharField(read_only=True)
    billed_name = serializers.CharField(read_only=True)
    is_overdue = serializers.BooleanField(read_only=True)
    has_online_payment = serializers.SerializerMethodField()
    balance = serializers.SerializerMethodField()
    in_xero = serializers.SerializerMethodField()

    class Meta:
        model = Invoice
        fields = [
            'id', 'customer', 'customer_details', 'billed_dog', 'billed_name',
            'period_year', 'period_month',
            'period_label', 'status', 'total', 'amount_paid', 'balance',
            'due_date', 'is_overdue', 'sent_at', 'paid_at',
            'xero_invoice_number', 'xero_sync_error', 'xero_emailed_at', 'has_online_payment',
            'in_xero', 'lines', 'payments', 'created_at',
        ]
        read_only_fields = fields

    def get_in_xero(self, obj):
        """Whether the invoice exists in Xero (as a draft while status is
        DRAFT, approved otherwise)."""
        return bool(obj.xero_invoice_id)

    def get_customer_details(self, obj):
        if obj.customer is None:
            return None
        try:
            return UserSummarySerializer(obj.customer.profile).data
        except UserProfile.DoesNotExist:
            return {'user_id': obj.customer.id, 'username': obj.customer.username,
                    'first_name': obj.customer.first_name, 'email': obj.customer.email}

    def get_has_online_payment(self, obj):
        return bool(obj.xero_online_url)

    def get_balance(self, obj):
        return obj.total - obj.amount_paid

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # xero_sync_error/xero_emailed_at are staff diagnostics — owners don't
        # need Xero plumbing details on their invoice.
        request = self.context.get('request')
        if request is not None and not request.user.is_staff:
            data.pop('xero_sync_error', None)
            data.pop('xero_emailed_at', None)
        return data


# =============================================================================
# INCIDENTS (staff-only)
# =============================================================================

class IncidentMediaSerializer(serializers.ModelSerializer):
    class Meta:
        model = IncidentMedia
        fields = ['id', 'media_type', 'file', 'thumbnail', 'caption', 'created_at']
        read_only_fields = fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get('request')
        if request:
            if instance.file:
                data['file'] = request.build_absolute_uri(instance.file.url)
            if instance.thumbnail:
                data['thumbnail'] = request.build_absolute_uri(instance.thumbnail.url)
        return data


class IncidentCommentSerializer(serializers.ModelSerializer):
    user_name = serializers.SerializerMethodField()

    class Meta:
        model = IncidentComment
        fields = ['id', 'user', 'user_name', 'text', 'created_at']
        read_only_fields = ['id', 'user', 'created_at']

    def get_user_name(self, obj):
        return obj.user.first_name or obj.user.username


class IncidentDogSerializer(serializers.ModelSerializer):
    """One dog's involvement, read side. Writes go through
    :class:`IncidentSerializer`'s ``dog_entries``."""
    dog_name = serializers.CharField(source='dog.name', read_only=True)
    role_display = serializers.CharField(source='get_role_display', read_only=True)
    owner_name = serializers.SerializerMethodField()

    class Meta:
        model = IncidentDog
        fields = ['id', 'dog', 'dog_name', 'owner_name', 'role', 'role_display',
                  'injuries', 'owner_notified', 'owner_notified_at']
        read_only_fields = ['id', 'dog_name', 'role_display', 'owner_name', 'owner_notified_at']

    def get_owner_name(self, obj):
        return owner_display_name(obj.dog.owner)


class IncidentDogEntriesField(serializers.Field):
    """Write-side field for the dogs involved.

    Accepts either shape, because the app posts an incident as multipart (it
    carries photos) and multipart cannot nest:

      * a list of dog ids — ``[3, 7]`` or the repeated form fields
        ``dog_entries=3&dog_entries=7``
      * a list of dicts — ``[{"dog": 3, "role": "INJURED", "injuries": "..."}]``
      * a JSON *string* of either of the above, which is how multipart sends it

    Order is preserved and duplicates collapse to the last entry, so a form
    that lists a dog twice doesn't trip the (incident, dog) uniqueness.
    """

    default_error_messages = {
        'invalid': 'Expected a list of dog ids or dog entry objects.',
        'invalid_dog': 'Dog {dog_id} does not exist.',
        'invalid_role': '"{role}" is not a valid role.',
    }

    def get_value(self, dictionary):
        # QueryDict (multipart/form-encoded): take every repeat of the key.
        if hasattr(dictionary, 'getlist'):
            values = dictionary.getlist(self.field_name)
            if not values:
                return serializers.empty
            # A single value may itself be a JSON blob; unwrap in to_internal_value.
            return values[0] if len(values) == 1 else values
        return dictionary.get(self.field_name, serializers.empty)

    def to_internal_value(self, data):
        import json as _json

        if isinstance(data, str):
            try:
                data = _json.loads(data)
            except ValueError:
                # A bare "3" or a "3,7" list from a form field.
                data = [part.strip() for part in data.split(',') if part.strip()]
        if isinstance(data, (dict, int)):
            # A single entry, or a single bare id from a form field.
            data = [data]
        if not isinstance(data, (list, tuple)):
            self.fail('invalid')

        valid_roles = dict(IncidentDog.ROLE_CHOICES)
        entries = {}
        for item in data:
            if isinstance(item, str):
                try:
                    item = _json.loads(item)
                except ValueError:
                    pass
            if isinstance(item, dict):
                raw_id = item.get('dog', item.get('dog_id'))
                role = item.get('role') or 'INVOLVED'
                injuries = item.get('injuries') or ''
                # None (rather than False) when the key is absent: an edit that
                # doesn't mention it must not un-tell an owner who was told.
                owner_notified = (
                    bool(item['owner_notified']) if 'owner_notified' in item else None
                )
            else:
                raw_id, role, injuries, owner_notified = item, 'INVOLVED', '', None
            try:
                dog_id = int(raw_id)
            except (TypeError, ValueError):
                self.fail('invalid')
            if role not in valid_roles:
                self.fail('invalid_role', role=role)
            entries[dog_id] = {
                'dog_id': dog_id,
                'role': role,
                'injuries': injuries,
                'owner_notified': owner_notified,
            }

        if entries:
            existing = set(Dog.objects.filter(id__in=entries).values_list('id', flat=True))
            missing = [dog_id for dog_id in entries if dog_id not in existing]
            if missing:
                self.fail('invalid_dog', dog_id=missing[0])
        return list(entries.values())

    def to_representation(self, value):  # pragma: no cover - write-only in practice
        return value


class StaffPresentField(serializers.Field):
    """The staff who were there.

    Same multipart problem as ``dog_entries``: a form post can't nest, and
    ``http.MultipartRequest.fields`` is a plain map so it can't repeat a key
    either. Accepts repeated form keys, a JSON list, a comma-separated string,
    or a single id. Only staff accounts are accepted — an owner has no business
    appearing in the staff column of a record they can't see.
    """

    default_error_messages = {
        'invalid': 'Expected a list of staff user ids.',
        'not_staff': 'User {user_id} is not a staff member.',
    }

    def get_value(self, dictionary):
        if hasattr(dictionary, 'getlist'):
            values = dictionary.getlist(self.field_name)
            if not values:
                return serializers.empty
            return values[0] if len(values) == 1 else values
        return dictionary.get(self.field_name, serializers.empty)

    def to_internal_value(self, data):
        import json as _json
        from django.contrib.auth.models import User as AuthUser

        if isinstance(data, str):
            try:
                data = _json.loads(data)
            except ValueError:
                data = [part.strip() for part in data.split(',') if part.strip()]
        if isinstance(data, int):
            data = [data]
        if not isinstance(data, (list, tuple)):
            self.fail('invalid')

        ids = []
        for item in data:
            try:
                ids.append(int(item))
            except (TypeError, ValueError):
                self.fail('invalid')
        if ids:
            staff = set(AuthUser.objects.filter(id__in=ids, is_staff=True).values_list('id', flat=True))
            for user_id in ids:
                if user_id not in staff:
                    self.fail('not_staff', user_id=user_id)
        return ids

    def to_representation(self, value):  # pragma: no cover - write-only in practice
        return [user.id for user in value.all()]


class IncidentSerializer(serializers.ModelSerializer):
    dog_entries = IncidentDogEntriesField(required=False, write_only=True)
    staff_present = StaffPresentField(required=False, write_only=True)
    staff_present_ids = serializers.PrimaryKeyRelatedField(
        source='staff_present', many=True, read_only=True)
    dogs_involved = IncidentDogSerializer(source='dog_entries', many=True, read_only=True)
    media = IncidentMediaSerializer(many=True, read_only=True)
    comments = IncidentCommentSerializer(many=True, read_only=True)
    reported_by_name = serializers.SerializerMethodField()
    resolved_by_name = serializers.SerializerMethodField()
    staff_present_names = serializers.SerializerMethodField()
    type_display = serializers.CharField(source='get_incident_type_display', read_only=True)
    severity_display = serializers.CharField(source='get_severity_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = Incident
        fields = [
            'id', 'title', 'incident_type', 'type_display', 'severity', 'severity_display',
            'status', 'status_display', 'occurred_at', 'location', 'description',
            'injuries', 'action_taken', 'vet_required', 'vet_details',
            'staff_present', 'staff_present_ids', 'staff_present_names',
            'reported_by', 'reported_by_name', 'resolved_by_name', 'resolved_at',
            'resolution_notes', 'dog_entries', 'dogs_involved', 'media', 'comments',
            'created_at', 'updated_at',
        ]
        # Status moves through the change_status action so it always stamps
        # resolved_by/resolved_at — same contract as the defect reports.
        read_only_fields = ['id', 'status', 'reported_by', 'resolved_at', 'created_at', 'updated_at']

    def get_reported_by_name(self, obj):
        if obj.reported_by:
            return obj.reported_by.first_name or obj.reported_by.username
        return None

    def get_resolved_by_name(self, obj):
        if obj.resolved_by:
            return obj.resolved_by.first_name or obj.resolved_by.username
        return None

    def get_staff_present_names(self, obj):
        return [u.first_name or u.username for u in obj.staff_present.all()]

    def validate_dog_entries(self, value):
        # A dog-less incident is allowed to exist (site damage, a vehicle
        # knock), but if the key is sent it must not be empty on create — that
        # is nearly always a form that failed to attach its selection.
        if self.instance is None and not value:
            raise serializers.ValidationError('Name at least one dog, or omit this field entirely.')
        return value

    def _sync_dog_entries(self, incident, entries):
        """Replace the incident's dog involvements with ``entries``.

        Dropped dogs lose their involvement row; dogs already attached keep
        their ``owner_notified_at`` stamp rather than being re-created, so
        editing an incident's account doesn't erase who has been told.
        """
        from django.utils import timezone

        keep_ids = [entry['dog_id'] for entry in entries]
        incident.dog_entries.exclude(dog_id__in=keep_ids).delete()
        existing = {e.dog_id: e for e in incident.dog_entries.all()}
        for entry in entries:
            notified = entry['owner_notified']
            row = existing.get(entry['dog_id'])
            if row is None:
                IncidentDog.objects.create(
                    incident=incident,
                    dog_id=entry['dog_id'],
                    role=entry['role'],
                    injuries=entry['injuries'],
                    owner_notified=bool(notified),
                    owner_notified_at=timezone.now() if notified else None,
                )
                continue
            row.role = entry['role']
            row.injuries = entry['injuries']
            if notified is not None and notified != row.owner_notified:
                row.owner_notified = notified
                row.owner_notified_at = timezone.now() if notified else None
            row.save()

    def create(self, validated_data):
        entries = validated_data.pop('dog_entries', [])
        staff_present = validated_data.pop('staff_present', None)
        incident = Incident.objects.create(**validated_data)
        if staff_present:
            incident.staff_present.set(staff_present)
        self._sync_dog_entries(incident, entries)
        return incident

    def update(self, instance, validated_data):
        entries = validated_data.pop('dog_entries', None)
        staff_present = validated_data.pop('staff_present', None)
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save()
        if staff_present is not None:
            instance.staff_present.set(staff_present)
        if entries is not None:
            self._sync_dog_entries(instance, entries)
        return instance


class IncidentSummarySerializer(serializers.ModelSerializer):
    """The compact shape the dog profile lists — enough to show what happened
    and tap through, without dragging every photo and comment along."""
    type_display = serializers.CharField(source='get_incident_type_display', read_only=True)
    severity_display = serializers.CharField(source='get_severity_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    dog_names = serializers.SerializerMethodField()

    class Meta:
        model = Incident
        fields = ['id', 'title', 'incident_type', 'type_display', 'severity', 'severity_display',
                  'status', 'status_display', 'occurred_at', 'dog_names']
        read_only_fields = fields

    def get_dog_names(self, obj):
        return [entry.dog.name for entry in obj.dog_entries.all()]


# --- Staff management (HR) ---

from .models import (
    StaffHRRecord, StaffPayRate, StaffMeeting, StaffAppraisal,
    SicknessAbsence, StaffTrainingRecord, StaffCertification,
)


def _display_name(user):
    if user is None:
        return None
    return user.first_name or user.username


class StaffPayRateSerializer(serializers.ModelSerializer):
    staff_member_name = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = StaffPayRate
        fields = [
            'id', 'staff_member', 'staff_member_name', 'pay_type', 'rate',
            'effective_from', 'note', 'created_by', 'created_by_name', 'created_at',
        ]
        read_only_fields = ['id', 'staff_member_name', 'created_by', 'created_by_name', 'created_at']

    def get_staff_member_name(self, obj):
        return _display_name(obj.staff_member)

    def get_created_by_name(self, obj):
        return _display_name(obj.created_by)


class StaffHRRecordSerializer(serializers.ModelSerializer):
    staff_member_name = serializers.SerializerMethodField()
    username = serializers.CharField(source='user.username', read_only=True)
    current_pay = serializers.SerializerMethodField()

    class Meta:
        model = StaffHRRecord
        fields = [
            'id', 'user', 'username', 'staff_member_name', 'job_title',
            'employment_start_date', 'employment_end_date', 'holiday_allowance_days',
            'emergency_contact_name', 'emergency_contact_phone', 'emergency_contact_relationship',
            'manager_notes', 'current_pay', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'user', 'username', 'staff_member_name', 'current_pay', 'created_at', 'updated_at']

    def get_staff_member_name(self, obj):
        return _display_name(obj.user)

    def get_current_pay(self, obj):
        rate = obj.current_pay_rate()
        return StaffPayRateSerializer(rate).data if rate else None


class StaffMeetingSerializer(serializers.ModelSerializer):
    attendee_names = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = StaffMeeting
        fields = [
            'id', 'title', 'meeting_type', 'scheduled_for', 'location', 'agenda',
            'minutes', 'status', 'attendees', 'attendee_names',
            'created_by', 'created_by_name', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'attendee_names', 'created_by', 'created_by_name', 'created_at', 'updated_at']

    def get_attendee_names(self, obj):
        return [_display_name(u) for u in obj.attendees.all()]

    def get_created_by_name(self, obj):
        return _display_name(obj.created_by)


class StaffAppraisalSerializer(serializers.ModelSerializer):
    staff_member_name = serializers.SerializerMethodField()
    appraiser_name = serializers.SerializerMethodField()

    class Meta:
        model = StaffAppraisal
        fields = [
            'id', 'staff_member', 'staff_member_name', 'appraiser', 'appraiser_name',
            'appraisal_date', 'overall_rating', 'summary', 'strengths',
            'areas_for_improvement', 'goals', 'staff_comments', 'next_review_date',
            'status', 'shared_at', 'acknowledged_at', 'created_at', 'updated_at',
        ]
        # Status moves only through the share/acknowledge actions so the
        # DRAFT → SHARED → ACKNOWLEDGED audit trail can't be edited directly.
        read_only_fields = [
            'id', 'staff_member_name', 'appraiser', 'appraiser_name',
            'status', 'shared_at', 'acknowledged_at', 'created_at', 'updated_at',
        ]

    def validate_overall_rating(self, value):
        if value is not None and not (1 <= value <= 5):
            raise serializers.ValidationError('Rating must be between 1 and 5.')
        return value

    def get_staff_member_name(self, obj):
        return _display_name(obj.staff_member)

    def get_appraiser_name(self, obj):
        return _display_name(obj.appraiser)


class SicknessAbsenceSerializer(serializers.ModelSerializer):
    staff_member_name = serializers.SerializerMethodField()
    recorded_by_name = serializers.SerializerMethodField()

    class Meta:
        model = SicknessAbsence
        fields = [
            'id', 'staff_member', 'staff_member_name', 'start_date', 'end_date',
            'reason', 'notes', 'recorded_by', 'recorded_by_name', 'created_at',
        ]
        read_only_fields = ['id', 'staff_member_name', 'recorded_by', 'recorded_by_name', 'created_at']

    def validate(self, data):
        start = data.get('start_date', getattr(self.instance, 'start_date', None))
        end = data.get('end_date', getattr(self.instance, 'end_date', None))
        if start and end and end < start:
            raise serializers.ValidationError('end_date must be on or after start_date.')
        return data

    def get_staff_member_name(self, obj):
        return _display_name(obj.staff_member)

    def get_recorded_by_name(self, obj):
        return _display_name(obj.recorded_by)


class StaffTrainingRecordSerializer(serializers.ModelSerializer):
    staff_member_name = serializers.SerializerMethodField()
    expiry_status = serializers.CharField(read_only=True)

    class Meta:
        model = StaffTrainingRecord
        fields = [
            'id', 'staff_member', 'staff_member_name', 'name', 'provider',
            'completed_date', 'expiry_date', 'expiry_status', 'notes',
            'created_by', 'created_at',
        ]
        read_only_fields = ['id', 'staff_member_name', 'expiry_status', 'created_by', 'created_at']

    def get_staff_member_name(self, obj):
        return _display_name(obj.staff_member)


class StaffCertificationSerializer(serializers.ModelSerializer):
    staff_member_name = serializers.SerializerMethodField()
    cert_type_display = serializers.CharField(source='get_cert_type_display', read_only=True)
    level_display = serializers.CharField(source='get_level_display', read_only=True)
    expiry_status = serializers.CharField(read_only=True)

    class Meta:
        model = StaffCertification
        fields = [
            'id', 'staff_member', 'staff_member_name', 'cert_type', 'cert_type_display',
            'level', 'level_display', 'certificate_number', 'issue_date', 'renewal_date',
            'on_update_service', 'expiry_status', 'notes', 'created_by', 'created_at',
        ]
        read_only_fields = [
            'id', 'staff_member_name', 'cert_type_display', 'level_display',
            'expiry_status', 'created_by', 'created_at',
        ]

    def validate(self, data):
        issued = data.get('issue_date', getattr(self.instance, 'issue_date', None))
        renew = data.get('renewal_date', getattr(self.instance, 'renewal_date', None))
        if issued and renew and renew < issued:
            raise serializers.ValidationError('renewal_date must be on or after issue_date.')
        return data

    def get_staff_member_name(self, obj):
        return _display_name(obj.staff_member)


# --- Safety & compliance register ---

from django.utils import timezone
from .models import ComplianceCheckType, ComplianceCheckLog


class ComplianceCheckLogSerializer(serializers.ModelSerializer):
    performed_by_name = serializers.SerializerMethodField()
    check_name = serializers.CharField(source='check_type.name', read_only=True)

    class Meta:
        model = ComplianceCheckLog
        fields = [
            'id', 'check_type', 'check_name', 'performed_on', 'performed_by',
            'performed_by_name', 'result', 'notes', 'created_at',
        ]
        read_only_fields = ['id', 'check_name', 'performed_by', 'performed_by_name', 'created_at']

    def validate_performed_on(self, value):
        if value > timezone.localdate():
            raise serializers.ValidationError('A check cannot be logged for a future date.')
        return value

    def get_performed_by_name(self, obj):
        return _display_name(obj.performed_by)


class ComplianceCheckTypeSerializer(serializers.ModelSerializer):
    frequency_label = serializers.CharField(source='get_frequency_display', read_only=True)
    category_label = serializers.CharField(source='get_category_display', read_only=True)
    last_done = serializers.SerializerMethodField()
    last_result = serializers.SerializerMethodField()
    next_due = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()

    class Meta:
        model = ComplianceCheckType
        fields = [
            'id', 'name', 'category', 'category_label', 'frequency',
            'frequency_label', 'description', 'is_active',
            'last_done', 'last_result', 'next_due', 'status', 'created_at',
        ]
        read_only_fields = [
            'id', 'category_label', 'frequency_label',
            'last_done', 'last_result', 'next_due', 'status', 'created_at',
        ]

    def _last_log(self, obj):
        # The viewset prefetches logs newest-first into `latest_logs`; fall
        # back to a query for detail routes that didn't.
        cached = getattr(obj, 'latest_logs', None)
        if cached is not None:
            return cached[0] if cached else None
        return obj.last_log()

    def get_last_done(self, obj):
        log = self._last_log(obj)
        return log.performed_on if log else None

    def get_last_result(self, obj):
        log = self._last_log(obj)
        return log.result if log else None

    def get_next_due(self, obj):
        return obj.next_due(last_done=self.get_last_done(obj))

    def get_status(self, obj):
        return obj.status(last_done=self.get_last_done(obj))


class DogChangeLogSerializer(serializers.ModelSerializer):
    """One row of a dog's change log. Staff-facing, so names are full names."""
    actor_name = serializers.SerializerMethodField()
    action_display = serializers.CharField(source='get_action_display', read_only=True)
    source_display = serializers.CharField(source='get_source_display', read_only=True)
    category_display = serializers.CharField(source='get_category_display', read_only=True)
    # The entry's subject under its own name; ``dog_name`` is the same value,
    # kept for app versions that only knew dog entries.
    subject = serializers.CharField(source='dog_name', read_only=True)
    dog_profile_image = serializers.SerializerMethodField()

    class Meta:
        from .models import DogChangeLog
        model = DogChangeLog
        fields = [
            'id', 'category', 'category_display', 'subject',
            'dog', 'dog_name', 'dog_profile_image', 'actor', 'actor_name',
            'action', 'action_display', 'source', 'source_display',
            'summary', 'changes', 'created_at',
        ]
        read_only_fields = fields

    def get_actor_name(self, obj):
        # The snapshot first (it survives anonymisation), then the live user.
        return obj.actor_name or owner_display_name(obj.actor) or 'System'

    def get_dog_profile_image(self, obj):
        if obj.dog is None or not obj.dog.profile_image:
            return None
        url = obj.dog.profile_image.url
        request = self.context.get('request')
        return request.build_absolute_uri(url) if request else url
