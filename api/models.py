import secrets
from datetime import timedelta
from django.core.exceptions import ValidationError
from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone

from django.db.models.signals import post_save, pre_delete, pre_save
from .certificates import certificate_upload_path, intake_certificate_upload_path, private_storage
from .private_media import signed_media_storage
from django.dispatch import receiver

class UserProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    address = models.TextField(blank=True, null=True)
    phone_number = models.CharField(max_length=20, blank=True, null=True)
    # Pickup instructions are per dog, not per person: Dog.access_instructions.
    profile_photo = models.ImageField(upload_to='staff_photos/', null=True, blank=True)
    can_manage_requests = models.BooleanField(default=False, help_text='Designates whether this user can approve/deny requests.')
    can_add_feed_media = models.BooleanField(default=False, help_text='Designates whether this user can upload media to the feed.')
    can_assign_dogs = models.BooleanField(default=False, help_text='Designates whether this user can assign dogs to other staff members.')
    can_reply_queries = models.BooleanField(default=False, help_text='Designates whether this user can reply to support queries.')
    can_manage_staff = models.BooleanField(default=False, help_text='Designates whether this user can manage staff: the Staff Management section (pay, employment details, meetings, appraisals, sickness and training records), plus setting working days and approving/denying time off requests.')
    can_view_inquiries = models.BooleanField(default=False, help_text='Designates whether this user can view and respond to website contact inquiries.')
    can_manage_vehicles = models.BooleanField(default=False, help_text='Designates whether this user can manage fleet vehicles, MOT/service/tax dates and defect statuses.')
    can_manage_payments = models.BooleanField(default=False, help_text='Designates whether this user can manage customer invoices and record payments.')
    can_manage_boarding = models.BooleanField(default=False, help_text='Designates whether this user can approve/deny and edit boarding requests.')
    can_manage_compliance = models.BooleanField(default=False, help_text='Designates whether this user can manage the safety & compliance register (add/edit checks and schedules) and receive due-check reminders. Any staff member can record a completed check.')

    # Oversight flag for the business owner: routes "boss alerts" — events the
    # owner wants to hear about even though another staff member is handling
    # them (currently: a driver pressing the traffic-alert button) — to
    # whoever has it set. Granted by a superuser like the can_* flags, not a
    # self-service notify_* preference; deliveries ignore the working-day
    # filter so a day off doesn't hide what happened.
    receives_business_alerts = models.BooleanField(default=False, help_text='Receive business-owner oversight alerts (e.g. a staff member sending a traffic delay alert). Intended for the business owner.')

    # Per-customer billing rates (discounts). Blank = the standard price from
    # website ServicePricing. A per-dog override on the Dog beats these.
    daycare_rate = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True, help_text='Per-day daycare rate for this customer. Blank = standard day care price from Service Pricing.')
    boarding_rate = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True, help_text='Per-night boarding rate for this customer. Blank = standard boarding price from Service Pricing.')

    # Transition control for the in-app invoicing rollout: long-standing
    # customers are invoiced by hand in Xero each month, and auto-generating
    # for them too would double-bill. Monthly generation only picks up APP
    # customers; staff flip each customer over as they migrate.
    BILLING_MODE_CHOICES = [
        ('MANUAL', 'Manual — invoiced directly in Xero'),
        ('APP', 'App — monthly invoices auto-generated'),
    ]
    billing_mode = models.CharField(max_length=6, choices=BILLING_MODE_CHOICES, default='MANUAL', help_text='MANUAL customers are skipped by monthly invoice generation (the business invoices them by hand in Xero); APP customers get auto-generated invoices.')
    xero_contact_id = models.CharField(max_length=64, blank=True, default='', help_text='Pinned Xero ContactID for this customer, so invoices attach to their existing Xero contact instead of matching by email/name (which can create duplicates). Set via the reconciliation screen or backfilled on first push.')

    # Personal identity colour used across the staff app (map pins, day board,
    # dashboard cards). Blank = automatic palette colour by staff id.
    staff_color = models.CharField(max_length=7, blank=True, default='', help_text='Hex colour (#RRGGBB) identifying this staff member across the app. Blank = automatic.')
    dashboard_layout = models.JSONField(default=list, blank=True, help_text="Staff: this person's order for the dashboard's sections, as section ids. Empty = the standard order. The app owns the ids.")

    # Notification preferences (all enabled by default)
    notify_feed = models.BooleanField(default=True, help_text='Receive notifications for new feed posts and comments.')
    notify_traffic = models.BooleanField(default=True, help_text='Receive traffic delay alerts for pickups and drop-offs.')
    notify_bookings = models.BooleanField(default=True, help_text='Receive updates on date change and boarding requests.')
    notify_dog_updates = models.BooleanField(default=True, help_text='Receive updates when your dog is picked up, at daycare, or dropped off.')
    notify_messages = models.BooleanField(default=True, help_text='Receive a push when a message thread with the daycare gets a reply (staff: when a client writes in).')
    notify_schedule = models.BooleanField(default=True, help_text="Staff: receive the 18:00 summary of tomorrow's changes to the routine (extra days, cancellations, transport) and a push when a change lands late.")

    # Legal acceptance — recorded when the user agrees to the Privacy Policy at
    # sign-up. Null for accounts created before this was required (e.g. staff).
    accepted_privacy_at = models.DateTimeField(null=True, blank=True, help_text='When the user accepted the Privacy Policy.')
    accepted_privacy_version = models.CharField(max_length=20, blank=True, null=True, help_text='Version/date of the Privacy Policy the user accepted.')

    def __str__(self):
        return f"Profile for {self.user.username}"

class PasswordResetOTP(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='password_reset_otps')
    otp = models.CharField(max_length=6)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    is_used = models.BooleanField(default=False)
    # Temporary token returned after OTP verification, used to authorize the password change
    reset_token = models.CharField(max_length=64, blank=True, null=True, unique=True)
    # Wrong guesses made against this code. A six-digit code is only safe
    # while guesses are scarce, so the code is burnt at MAX_FAILED_ATTEMPTS
    # whoever is guessing and from wherever (see views.verify_otp).
    failed_attempts = models.PositiveSmallIntegerField(default=0)

    MAX_FAILED_ATTEMPTS = 5

    class Meta:
        ordering = ['-created_at']
        indexes = [
            # Supports the user+otp verification and the invalidation update (B23).
            models.Index(fields=['user', 'is_used']),
        ]

    def is_expired(self):
        return timezone.now() > self.expires_at

    def is_valid(self):
        return not self.is_used and not self.is_expired()

    @classmethod
    def create_for_user(cls, user):
        # Invalidate any existing unused OTPs for this user
        cls.objects.filter(user=user, is_used=False).update(is_used=True)
        # Prune used/invalidated OTPs so the table (short-lived credentials)
        # doesn't grow unbounded (B23).
        cls.objects.filter(user=user, is_used=True).delete()
        otp = f"{secrets.randbelow(1000000):06d}"
        expires_at = timezone.now() + timezone.timedelta(minutes=15)
        return cls.objects.create(user=user, otp=otp, expires_at=expires_at)

    def generate_reset_token(self):
        self.reset_token = secrets.token_urlsafe(48)
        self.save()
        return self.reset_token

    def __str__(self):
        return f"OTP for {self.user.username} (expires {self.expires_at})"


class Dog(models.Model):
    # Daycare day choices: 1=Monday, 2=Tuesday, ..., 7=Sunday
    DAYCARE_DAY_CHOICES = [
        (1, 'Monday'),
        (2, 'Tuesday'),
        (3, 'Wednesday'),
        (4, 'Thursday'),
        (5, 'Friday'),
        (6, 'Saturday'),
        (7, 'Sunday'),
    ]

    SCHEDULE_TYPE_CHOICES = [
        ('weekly', 'Weekly'),
        ('fortnightly', 'Fortnightly'),
        ('ad_hoc', 'Ad Hoc'),
    ]

    SEX_CHOICES = [
        ('M', 'Male'),
        ('F', 'Female'),
    ]

    owner = models.ForeignKey(User, on_delete=models.SET_NULL, related_name='dogs', null=True, blank=True)
    additional_owners = models.ManyToManyField(User, related_name='additional_dogs', blank=True)
    name = models.CharField(max_length=100)
    profile_image = models.ImageField(upload_to='dog_profiles/', null=True, blank=True)
    food_instructions = models.TextField(blank=True, null=True)
    medical_notes = models.TextField(blank=True, null=True)
    registered_vet = models.TextField(blank=True, null=True, help_text="Owner's registered vet — typically the practice name, address and phone number.")
    address = models.TextField(blank=True, null=True, help_text="Home address used for pickups/drop-offs of this dog.")
    postcode = models.CharField(max_length=10, blank=True, help_text="UK postcode of the pickup address; drives placement on the staff map (preferred over parsing the free-text address).")
    contact_number = models.CharField(max_length=50, blank=True, default='', help_text="Day-to-day contact number for this dog's household.")
    emergency_contact_number = models.CharField(max_length=50, blank=True, default='', help_text="Emergency contact if the main number doesn't answer — a name can be included, e.g. '07700 900123 (Sue, neighbour)'.")
    access_instructions = models.TextField(blank=True, null=True, help_text="Pickup instructions for this dog — keys, codes, gates, where the dog waits. Per dog (two dogs at one address can differ); owners propose changes through dog-profile-changes like the address.")
    van_placement = models.TextField(blank=True, null=True, help_text="Where the dog should sit in the van and any companion/seating notes.")
    general_notes = models.TextField(blank=True, null=True, help_text="General notes about the dog (behaviour, handling, misc).")
    daycare_days = models.JSONField(default=list, blank=True, help_text='List of day numbers (1-7) for daycare attendance')
    schedule_type = models.CharField(max_length=20, choices=SCHEDULE_TYPE_CHOICES, default='weekly', help_text='How often the dog attends: weekly, fortnightly, or ad hoc')
    fortnightly_start_date = models.DateField(
        null=True,
        blank=True,
        help_text='The first attendance week for a fortnightly schedule; the selected weekdays repeat every other week from this week.',
    )

    def clean(self):
        super().clean()
        if self.schedule_type == 'fortnightly':
            if self.fortnightly_start_date is None:
                raise ValidationError({
                    'fortnightly_start_date': 'Choose the first attendance week for this schedule.'
                })
            self.fortnightly_start_date -= timedelta(
                days=self.fortnightly_start_date.weekday()
            )
        else:
            self.fortnightly_start_date = None

    @property
    def regular_days_per_week(self):
        """How many days a week the dog is booked in for — what the daycare
        price tier is chosen on. A fortnightly dog counts half its days
        (rounded down); an ad hoc dog counts none, so it pays the one-day rate.
        """
        days = len({int(d) for d in (self.daycare_days or []) if str(d).isdigit()})
        if self.schedule_type == 'ad_hoc':
            return 0
        if self.schedule_type == 'fortnightly':
            return days // 2
        return days
    owner_brings_default = models.BooleanField(default=False, help_text='Owner usually drops this dog off at daycare (no staff pickup).')
    owner_collects_default = models.BooleanField(default=False, help_text='Owner usually collects this dog from daycare (no staff drop-off home).')
    owner_brings_default_time = models.TimeField(null=True, blank=True, help_text='Expected default drop-off time when owner brings the dog.')
    owner_collects_default_time = models.TimeField(null=True, blank=True, help_text='Expected default pick-up time when owner collects the dog.')
    # The earliest the owner wants the dog home (the app's "After 15:30" /
    # "After 16:00"). Shown on the driver's pickup list so the evening run is
    # planned around it. Blank = no preference.
    PREFERRED_DROPOFF_TIME_CHOICES = [
        ('after_1530', 'After 15:30'),
        ('after_1600', 'After 16:00'),
    ]
    preferred_dropoff_time = models.CharField(max_length=20, choices=PREFERRED_DROPOFF_TIME_CHOICES, blank=True, default='', help_text='Earliest the owner wants the dog dropped home.')
    sex = models.CharField(max_length=1, choices=SEX_CHOICES, blank=True, null=True)
    date_of_birth = models.DateField(null=True, blank=True)
    # Simple per-dog vaccination date. Kept in step with the detailed
    # VaccinationRecord system: recording a vaccination automatically advances
    # this to the latest date administered (see sync_dog_last_vaccination).
    last_vaccination_date = models.DateField(null=True, blank=True, help_text='When the dog was last vaccinated. Auto-updated when a vaccination record is added; over a year ago flags the dog as overdue.')
    # The last_vaccination_date the "due in a week" push was sent for. Comparing
    # against the current date (rather than a boolean) re-arms the reminder by
    # itself when a new date is entered — no update path can forget to reset it.
    annual_vaccination_reminder_sent_for = models.DateField(null=True, blank=True, help_text='Bookkeeping for send_vaccination_reminders: the last_vaccination_date the one-week-before push was sent for.')
    # Escalating "please add the certificate" pushes (send_vaccination_reminders).
    # The anchor is the date the certificate has been missing or expired since
    # (certificate_state); when it changes, the count starts again, so a new
    # lapse next year re-arms the cadence without any update path having to
    # remember to reset it.
    certificate_reminder_anchor = models.DateField(null=True, blank=True, help_text='Bookkeeping for send_vaccination_reminders: the certificate_needed_since date the escalating certificate reminders are counting from.')
    certificate_reminders_sent = models.PositiveSmallIntegerField(default=0, help_text='How many escalating certificate reminders have gone out for the current anchor.')
    certificate_reminder_last_sent = models.DateField(null=True, blank=True, help_text='When the owners were last pushed about the certificate, by the daily command or a staff member.')
    # Parasite control: the date of the dog's most recent treatment, as the
    # owner reports it. Plain dates like last_vaccination_date — no reminder
    # is hung off them, staff read them on the profile.
    last_flea_treatment_date = models.DateField(null=True, blank=True, help_text='When the dog was last treated for fleas.')
    last_worm_treatment_date = models.DateField(null=True, blank=True, help_text='When the dog was last wormed.')
    # The licence's client-form consents, one Yes/No per condition: see
    # api/consents.py for the keys. A missing key is "not answered". Given on
    # the booking form or the dog's details (staff record answers from a paper
    # form); who changed an answer, and when, is in the activity log.
    consents = models.JSONField(default=dict, blank=True, help_text="The owner's answers to the licence consents, {key: true/false}; keys in api/consents.py.")
    enrichment_plan = models.TextField(blank=True, default='', help_text='Licence condition 7.1: the enrichment programme agreed with the owner — grooming, socialisation and play.')
    # Escalating "please fill in the licence details" pushes
    # (send_vaccination_reminders), the same cadence as the certificate. The
    # count drops back to 0 when nothing is owed, so a dog that falls short
    # again later starts afresh without any update path resetting it.
    details_reminders_sent = models.PositiveSmallIntegerField(default=0, help_text='How many escalating licence-details reminders have gone out while details are owed.')
    details_reminder_last_sent = models.DateField(null=True, blank=True, help_text='When the owners were last pushed about missing licence details, by the daily command or a staff member.')
    is_spayed = models.BooleanField(default=False, help_text='Whether the dog has been spayed/neutered. Staff-only field.')
    daily_rate = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True, help_text='Per-day billing rate override for this dog. Blank = standard day care price from Service Pricing. Staff-only field.')
    boarding_rate = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True, help_text='Per-night boarding rate override for this dog. Blank = standard boarding price from Service Pricing. Staff-only field.')
    # Only consulted when the dog has no client attached (dog-name invoices):
    # mirrors UserProfile.billing_mode for the invoicing transition.
    billing_mode = models.CharField(max_length=6, choices=UserProfile.BILLING_MODE_CHOICES, default='MANUAL', help_text="Only used when no client is attached: whether monthly invoices are auto-generated in the dog's name (APP) or the business invoices by hand in Xero (MANUAL).")
    xero_contact_id = models.CharField(max_length=64, blank=True, default='', help_text='Pinned Xero ContactID for dog-name invoices; backfilled on first push.')
    # Cached geocoding of `address` for the staff pickup map. Populated by the
    # geocode_dogs management command and refreshed when `address` changes.
    GEOCODE_SOURCE_CHOICES = [
        ('house', 'House-level match'),
        ('postcode', 'Postcode centroid'),
        ('failed', 'Could not geocode'),
    ]
    latitude = models.FloatField(null=True, blank=True, help_text='Cached latitude of the pickup address.')
    longitude = models.FloatField(null=True, blank=True, help_text='Cached longitude of the pickup address.')
    geocoded_at = models.DateTimeField(null=True, blank=True, help_text='When the address was last geocoded.')
    geocode_source = models.CharField(max_length=10, choices=GEOCODE_SOURCE_CHOICES, blank=True, help_text='Precision of the cached coordinates.')
    geocoded_address = models.TextField(blank=True, null=True, help_text='The effective postcode the cached coordinates were derived from, used to detect staleness.')
    created_at = models.DateTimeField(auto_now_add=True)

    #: Annual boosters: the simple date is treated as good for a year.
    VACCINATION_VALID_DAYS = 365

    @property
    def vaccination_due_date(self):
        """A year on from the last vaccination, or None when no date is recorded."""
        if not self.last_vaccination_date:
            return None
        return self.last_vaccination_date + timezone.timedelta(days=self.VACCINATION_VALID_DAYS)

    #: certificate_state() results. Nothing filed, filed but a year old, fine.
    CERTIFICATE_MISSING = 'MISSING'
    CERTIFICATE_EXPIRED = 'EXPIRED'
    CERTIFICATE_OK = 'OK'

    def certificate_state(self, today=None):
        """``(status, needed_since)`` for the dog's vaccination paperwork.

        ``OK`` when a VaccinationCertificate evidences a date within the last
        year (a certificate with no date counts from the day it was uploaded,
        since staff record the date afterwards), ``MISSING`` when nothing is
        on file — since the dog was created — and ``EXPIRED`` when the newest
        one is over a year old, since the day it turned a year old.
        ``needed_since`` is None for ``OK``. Reads ``vaccination_certificates``
        through the prefetch when one is loaded, so listings stay flat.
        """
        today = today or timezone.localdate()
        evidenced = None
        for certificate in self.vaccination_certificates.all():
            date = certificate.vaccination_date or timezone.localtime(certificate.created_at).date()
            if evidenced is None or date > evidenced:
                evidenced = date
        if evidenced is None:
            created = timezone.localtime(self.created_at).date() if self.created_at else today
            return self.CERTIFICATE_MISSING, min(created, today)
        expires = evidenced + timezone.timedelta(days=self.VACCINATION_VALID_DAYS)
        if expires < today:
            return self.CERTIFICATE_EXPIRED, expires
        return self.CERTIFICATE_OK, None

    #: The booking form's licence answers every dog must have on file, in the
    #: order the app lists them. ``consents`` counts as missing while any
    #: question in api/consents.py is unanswered.
    LICENCE_DETAIL_FIELDS = (
        'registered_vet',
        'last_flea_treatment_date',
        'last_worm_treatment_date',
        'enrichment_plan',
        'consents',
    )

    @classmethod
    def _licence_details_missing_in(cls, values):
        from .consents import CONSENT_KEYS
        missing = []
        for field in cls.LICENCE_DETAIL_FIELDS:
            value = values.get(field)
            if field == 'consents':
                answers = value if isinstance(value, dict) else {}
                if any(answers.get(key) is None for key in CONSENT_KEYS):
                    missing.append(field)
            elif value is None or (isinstance(value, str) and not value.strip()):
                missing.append(field)
        return missing

    def licence_details_state(self):
        """``(owed, awaiting_approval)``: the licence details still to come
        from the owner, and the ones they have filled in on a profile change
        staff haven't decided yet.

        Owners can't write the dog directly — their edit becomes a
        DogProfileChangeRequest — so a detail sent for approval is no longer
        the owner's to do and isn't nagged about or chased. Reads the
        ``pending_profile_changes`` prefetch when one is loaded.
        """
        values = {field: getattr(self, field) for field in self.LICENCE_DETAIL_FIELDS}
        on_record = self._licence_details_missing_in(values)
        if not on_record:
            return [], []
        pending = getattr(self, 'pending_profile_changes', None)
        if pending is None:
            pending = list(self.profile_change_requests.filter(status='PENDING').order_by('created_at'))
        proposed = dict(values)
        proposed['consents'] = dict(values['consents'] or {})
        for change in pending:
            for field, value in (change.proposed_changes or {}).items():
                if field not in self.LICENCE_DETAIL_FIELDS:
                    continue
                if field == 'consents':
                    if isinstance(value, dict):
                        proposed['consents'].update(
                            {k: v for k, v in value.items() if v is not None})
                elif value not in (None, ''):
                    proposed[field] = value
        owed = self._licence_details_missing_in(proposed)
        return owed, [field for field in on_record if field not in owed]

    @property
    def vaccination_overdue(self):
        """True when the last vaccination was more than a year ago."""
        if not self.last_vaccination_date:
            return False
        return self.last_vaccination_date < timezone.localdate() - timezone.timedelta(days=self.VACCINATION_VALID_DAYS)

    def __str__(self):
        return self.name

from django.core.exceptions import ObjectDoesNotExist

@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, **kwargs):
    if created:
        UserProfile.objects.get_or_create(user=instance)

    # Note: the profile is intentionally NOT re-saved on every User save. Code
    # that edits the profile saves it explicitly; an implicit save on each User
    # write was a wasted query and could clobber concurrent edits (B21).

class Photo(models.Model):
    MEDIA_TYPE_CHOICES = [
        ('PHOTO', 'Photo'),
        ('VIDEO', 'Video'),
    ]
    
    dog = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='photos')
    media_type = models.CharField(max_length=10, choices=MEDIA_TYPE_CHOICES, default='PHOTO')
    # Private: staff photograph medical paperwork into the gallery. `.url` is a
    # signed link that expires — see api/private_media.py.
    file = models.FileField(upload_to='dog_photos/', storage=signed_media_storage, max_length=150)
    thumbnail = models.ImageField(upload_to='dog_photos/thumbnails/', storage=signed_media_storage, max_length=150, null=True, blank=True)
    taken_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.get_media_type_display()} of {self.dog.name} at {self.taken_at}"

class DateChangeRequest(models.Model):
    REQUEST_TYPE_CHOICES = [
        ('CANCEL', 'Cancellation'),
        ('CHANGE', 'Date Change'),
        ('ADD_DAY', 'Additional Day'),
    ]

    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('APPROVED', 'Approved'),
        ('DENIED', 'Denied'),
    ]

    dog = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='date_change_requests')
    request_type = models.CharField(max_length=10, choices=REQUEST_TYPE_CHOICES)
    original_date = models.DateField(null=True, blank=True)
    new_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='PENDING')
    is_charged = models.BooleanField(default=False, help_text='Whether the original date is within 1 month and will be charged')
    approved_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='approved_date_change_requests')
    approved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status', 'original_date']),
            models.Index(fields=['status', 'new_date']),
        ]

    def __str__(self):
        if self.request_type == 'CANCEL':
            return f"{self.dog.name} - Cancel {self.original_date}"
        if self.request_type == 'ADD_DAY':
            return f"{self.dog.name} - Add {self.new_date}"
        return f"{self.dog.name} - Change {self.original_date} to {self.new_date}"


class DateChangeRequestHistory(models.Model):
    request = models.ForeignKey(DateChangeRequest, on_delete=models.CASCADE, related_name='history')
    changed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    from_status = models.CharField(max_length=10, choices=DateChangeRequest.STATUS_CHOICES)
    to_status = models.CharField(max_length=10, choices=DateChangeRequest.STATUS_CHOICES)
    reason = models.TextField(blank=True, null=True)
    changed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-changed_at']


class GroupMedia(models.Model):
    MEDIA_TYPE_CHOICES = [
        ('PHOTO', 'Photo'),
        ('VIDEO', 'Video'),
    ]

    uploaded_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='uploaded_media')
    media_type = models.CharField(max_length=10, choices=MEDIA_TYPE_CHOICES)
    file = models.FileField(upload_to='group_media/', max_length=150)
    thumbnail = models.ImageField(upload_to='group_media/thumbnails/', max_length=150, null=True, blank=True)
    caption = models.TextField(blank=True, null=True)
    tagged_dogs = models.ManyToManyField('Dog', related_name='media_appearances', blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        verbose_name_plural = 'Group media'

    def __str__(self):
        return f"{self.media_type} by {self.uploaded_by.username} at {self.created_at}"

class MediaReaction(models.Model):
    media = models.ForeignKey(GroupMedia, on_delete=models.CASCADE, related_name='reactions')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='media_reactions')
    emoji = models.CharField(max_length=20)  # Stores the emoji string
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('media', 'user', 'emoji')

class Comment(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='comments')
    text = models.TextField()
    group_media = models.ForeignKey(GroupMedia, on_delete=models.CASCADE, related_name='comments', null=True, blank=True)
    photo = models.ForeignKey(Photo, on_delete=models.CASCADE, related_name='comments', null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
        constraints = [
            # A comment belongs to exactly one parent — group feed media OR a
            # dog photo, never both and never neither (B15).
            models.CheckConstraint(
                check=(
                    models.Q(group_media__isnull=False, photo__isnull=True)
                    | models.Q(group_media__isnull=True, photo__isnull=False)
                ),
                name='comment_exactly_one_parent',
            ),
        ]


    def __str__(self):
        target = self.group_media or self.photo
        return f"Comment by {self.user.username} on {target}"

class BoardingRequest(models.Model):
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('APPROVED', 'Approved'),
        ('DENIED', 'Denied'),
        # A booked stay called off (owner rang up, dog isn't coming). Kept as
        # a record rather than deleted; excluded from calendars and billing
        # like DENIED. Any staff member can cancel — see change_status.
        ('CANCELLED', 'Cancelled'),
    ]

    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='boarding_requests')
    dogs = models.ManyToManyField(Dog, related_name='boarding_requests')
    start_date = models.DateField()
    end_date = models.DateField()
    special_instructions = models.TextField(blank=True, null=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='PENDING')
    approved_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='approved_boarding_requests')
    approved_at = models.DateTimeField(null=True, blank=True)
    assigned_staff = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='assigned_boarding_requests', help_text='Staff member the dog boards with.')
    # An owner asking to move an approved stay's dates (add or drop days).
    # The booking keeps its current dates — and its daycare attendance and
    # billing — until a boarding manager approves; see
    # BoardingRequestViewSet.request_change / review_change. Both null = none.
    requested_start_date = models.DateField(null=True, blank=True)
    requested_end_date = models.DateField(null=True, blank=True)
    change_note = models.TextField(blank=True, default='')
    change_requested_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    change_requested_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Boarding Request by {self.owner.username} for {self.start_date} to {self.end_date}"

    @property
    def has_pending_change(self):
        return self.requested_start_date is not None and self.requested_end_date is not None

    def clear_change_request(self):
        self.requested_start_date = None
        self.requested_end_date = None
        self.change_note = ''
        self.change_requested_by = None
        self.change_requested_at = None

class BoardingRequestHistory(models.Model):
    request = models.ForeignKey(BoardingRequest, on_delete=models.CASCADE, related_name='history')
    changed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    from_status = models.CharField(max_length=10, choices=BoardingRequest.STATUS_CHOICES)
    to_status = models.CharField(max_length=10, choices=BoardingRequest.STATUS_CHOICES)
    changed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-changed_at']
class DailyDogAssignment(models.Model):
    STATUS_CHOICES = [
        ('ASSIGNED', 'Assigned'),
        ('PICKED_UP', 'With Team'),
        ('DROPPED_OFF', 'Returned'),
        # The dog is still attending this day but has no staff member yet
        # (single-day unassign). Kept as a row so roster materialization
        # doesn't silently re-create the assignment. Distinct from REMOVED,
        # which means the dog is NOT attending this day at all.
        ('UNASSIGNED', 'Unassigned'),
        ('REMOVED', 'Removed'),
    ]

    dog = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='daily_assignments')
    # SET_NULL, not CASCADE: these rows ARE the attendance record that
    # billing.attendance_for_month invoices from. With CASCADE, deleting a
    # departed staff member in Django admin silently erased every day they ever
    # drove — including the current, unbilled month. The day still happened
    # after the driver leaves; only the driver attribution is lost.
    staff_member = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='dog_assignments')
    date = models.DateField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='ASSIGNED')
    owner_brings = models.BooleanField(null=True, blank=True, help_text='Override for this date. Null = fall back to Dog.owner_brings_default.')
    owner_collects = models.BooleanField(null=True, blank=True, help_text='Override for this date. Null = fall back to Dog.owner_collects_default.')
    owner_brings_time = models.TimeField(null=True, blank=True, help_text='Expected drop-off time when owner brings the dog on this date.')
    owner_collects_time = models.TimeField(null=True, blank=True, help_text='Expected pick-up time when owner collects the dog on this date.')
    sort_order = models.IntegerField(default=0, help_text='Custom sort order for staff pickup list. Lower numbers appear first.')
    # Set on rows created (or re-pointed) because the dog is boarding that day
    # — see api.scheduling.sync_boarding_daycare_assignments. It is what lets a
    # cancelled stay take its own bookings back out again without touching the
    # rows staff created by hand.
    from_boarding = models.BooleanField(default=False, help_text='This attendance was booked automatically from an approved boarding stay.')
    # A day is one of the dog's regular days (booked from its weekly
    # schedule) or an extra day (added on top of it: an approved request,
    # Add Dog to Day, assigning it on a day it doesn't normally come, a route
    # plan putting it on). Fixed when the row is created — giving a day a
    # driver, moving it or changing its transport never changes which it is.
    # A cancelled day of either kind is the same row with status REMOVED.
    # Dropping a weekday from the schedule takes only REGULAR days off it
    # (scheduling.release_dropped_weekdays).
    BOOKING_REGULAR = 'REGULAR'
    BOOKING_EXTRA = 'EXTRA'
    BOOKING_CHOICES = [
        (BOOKING_REGULAR, 'Regular day'),
        (BOOKING_EXTRA, 'Extra day'),
    ]
    booking = models.CharField(
        max_length=10, choices=BOOKING_CHOICES,
        help_text="Regular day (from the dog's weekly schedule) or extra day (added on top of it). "
                  "Set from the dog's schedule when the row is created.")
    # One-day use of one of the dog's alternative addresses (DogAddress) for a
    # leg: the morning pickup, the evening drop-off, or both. Null = the dog's
    # own address. SET_NULL so deleting an address never deletes attendance;
    # DogAddressViewSet refuses to delete one still booked from today on.
    pickup_address = models.ForeignKey(
        'DogAddress', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text="Collect the dog from this alternative address this morning. Null = the dog's address.")
    dropoff_address = models.ForeignKey(
        'DogAddress', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text="Take the dog home to this alternative address tonight. Null = the dog's address.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('dog', 'date')
        ordering = ['sort_order', 'dog__name']
        indexes = [
            models.Index(fields=['date']),
            models.Index(fields=['date', 'staff_member']),
        ]

    def __str__(self):
        # staff_member is null on a day nobody has claimed yet (a boarding
        # arrival waiting for a driver) and on days whose driver has since
        # been deleted (SET_NULL above).
        who = self.staff_member.username if self.staff_member else 'nobody'
        return f"{self.dog.name} assigned to {who} on {self.date}"

    @staticmethod
    def booking_for(dog, day):
        """What a new row on ``day`` is: EXTRA when an approved request put
        the dog on that date (an extra day, or the new date of a moved day),
        otherwise REGULAR when the recurring schedule includes that date,
        else EXTRA."""
        from .scheduling import effective_change_actions, is_regular_day
        adds, _ = effective_change_actions(day, day, dog_ids=[dog.id])
        if dog.id not in adds.get(day, set()) and is_regular_day(dog, day):
            return DailyDogAssignment.BOOKING_REGULAR
        return DailyDogAssignment.BOOKING_EXTRA

    def save(self, *args, **kwargs):
        # Every create path goes through here except bulk_create, whose
        # callers set booking themselves.
        if not self.booking:
            self.booking = self.booking_for(self.dog, self.date)
        super().save(*args, **kwargs)

    # The effective_* helpers below dereference self.dog, so any queryset that
    # serializes or iterates assignments must select_related('dog') (and
    # 'dog__owner__profile' for the serializer) or it issues a query per row.
    # The DailyDogAssignmentViewSet querysets and the notification signals do
    # this; new callers must too (B8).
    @property
    def effective_owner_brings(self) -> bool:
        return self.owner_brings if self.owner_brings is not None else self.dog.owner_brings_default

    @property
    def effective_owner_collects(self) -> bool:
        return self.owner_collects if self.owner_collects is not None else self.dog.owner_collects_default

    @property
    def effective_owner_brings_time(self):
        return self.owner_brings_time if self.owner_brings_time is not None else self.dog.owner_brings_default_time

    @property
    def effective_owner_collects_time(self):
        return self.owner_collects_time if self.owner_collects_time is not None else self.dog.owner_collects_default_time

    # ---- Boarding-aware transport legs ----
    # A boarding dog only travels on the edges of its stay: home → staff on the
    # first day, staff → home on the last day. In between it is already with
    # the boarding staff member, so neither leg exists. What decides it is the
    # night, not the day: a stay covers the nights start_date … end_date - 1,
    # so one that ends Thursday and another that starts Friday have a night
    # at home between them (drop-off Thursday, pickup Friday). Only bookings
    # that share a day run on as one stay.
    # These per-row properties each query BoardingRequest; bulk callers
    # (the roster serializer) pass precomputed per-date sets via context
    # instead — see DailyDogAssignmentSerializer / _boarding_context.

    def _boarding_covers(self, target_date):
        return BoardingRequest.objects.filter(
            dogs=self.dog_id,
            status='APPROVED',
            start_date__lte=target_date,
            end_date__gte=target_date,
        ).exists()

    def _boards_overnight(self, night):
        """The dog sleeps at the carer's on the night of ``night``."""
        return BoardingRequest.objects.filter(
            dogs=self.dog_id,
            status='APPROVED',
            start_date__lte=night,
            end_date__gt=night,
        ).exists()

    @property
    def is_boarding_day(self) -> bool:
        return self._boarding_covers(self.date)

    @property
    def boarding_first_day(self) -> bool:
        from datetime import timedelta
        return self.is_boarding_day and not self._boards_overnight(self.date - timedelta(days=1))

    @property
    def boarding_last_day(self) -> bool:
        return self.is_boarding_day and not self._boards_overnight(self.date)

    @property
    def needs_staff_pickup(self) -> bool:
        """Staff collect this dog from home this morning."""
        if self.effective_owner_brings:
            return False
        return not self.is_boarding_day or self.boarding_first_day

    @property
    def needs_staff_dropoff(self) -> bool:
        """Staff return this dog home tonight."""
        if self.effective_owner_collects:
            return False
        return not self.is_boarding_day or self.boarding_last_day

    @property
    def pickup_address_text(self):
        """Where the dog is collected from today."""
        return self.pickup_address.full_text if self.pickup_address_id else (self.dog.address or '')

    @property
    def dropoff_address_text(self):
        """Where the dog is taken home to tonight."""
        return self.dropoff_address.full_text if self.dropoff_address_id else (self.dog.address or '')

    @property
    def location(self):
        """``(lat, lng)`` to put the dog on the map and in route planning: an
        alternative pickup address first (the morning run), else an alternative
        drop-off address, else the dog's own cached coordinates."""
        for address in (self.pickup_address, self.dropoff_address):
            if address is not None and address.latitude is not None:
                return address.latitude, address.longitude
        return self.dog.latitude, self.dog.longitude


class DogAddress(models.Model):
    """One of a dog's alternative pickup / drop-off addresses — a parent's,
    a dog-sitter's, a workplace. ``Dog.address`` stays the default and is
    always the first address; these are only used on the days staff choose
    one for a leg (``DailyDogAssignment.pickup_address``/``dropoff_address``),
    which ``scheduling.day_changes`` then reports as a TRANSPORT change.
    """
    #: Alternatives per dog, on top of its own address.
    MAX_PER_DOG = 5

    dog = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='alternative_addresses')
    label = models.CharField(max_length=60, blank=True, help_text="What the household calls it, e.g. 'Grandma's' or 'Office'.")
    address = models.TextField()
    postcode = models.CharField(max_length=10, blank=True)
    access_instructions = models.TextField(blank=True, help_text='Keys, gates, who hands the dog over at this address.')
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    geocoded_address = models.TextField(blank=True, help_text='The postcode the cached coordinates came from.')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['dog_id', 'created_at', 'id']

    @property
    def full_text(self):
        """The address as a driver reads it, postcode included when the
        free text doesn't already carry it."""
        text = (self.address or '').strip()
        pc = (self.postcode or '').strip().upper()
        if pc and pc.replace(' ', '') not in text.upper().replace(' ', ''):
            text = f'{text}\n{pc}' if text else pc
        return text

    @property
    def display_name(self):
        """'Grandma's (12 High St)' — the label with the address's first line."""
        import re
        first_line = re.split(r'[\n,]', (self.address or '').strip())[0].strip() or self.postcode
        if self.label:
            return f'{self.label} ({first_line})' if first_line else self.label
        return first_line or 'Alternative address'

    def __str__(self):
        # What the activity log shows when a day's leg is pointed at it.
        return self.display_name


class ConflictAcknowledgement(models.Model):
    """A staff member has seen a grouping conflict for a day and is handling it.

    The dashboard spotlights unacknowledged grouping conflicts until someone
    acknowledges them. That has to live here, not on a phone: one person
    tapping OK should quiet it for the whole team, and reinstalling the app
    must not bring it back. One row per day per pair of dogs, stored with
    the lower dog id first so the pair is found whichever way round it comes.
    A conflict about a group of three or more (``DogNote.extra_dogs``) keeps
    its two lowest ids in ``dog_a``/``dog_b`` and the whole sorted group in
    ``group_key``, so it never shares a row with a pair conflict between two
    of its dogs. Nothing is undone by it — the conflict banner still shows it.
    """
    date = models.DateField()
    dog_a = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='+')
    dog_b = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='+')
    acknowledged_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='conflict_acknowledgements')
    acknowledged_at = models.DateTimeField(auto_now_add=True)
    # '' for a pair, else the group's sorted dog ids joined by commas.
    group_key = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        unique_together = ('date', 'dog_a', 'dog_b', 'group_key')
        ordering = ['date', 'dog_a_id', 'dog_b_id']

    @staticmethod
    def pair(dog_a_id, dog_b_id):
        return tuple(sorted((int(dog_a_id), int(dog_b_id))))

    @staticmethod
    def key_for(dog_ids):
        """``group_key`` for a conflict between ``dog_ids``: '' for a pair."""
        ids = sorted({int(i) for i in dog_ids})
        return '' if len(ids) <= 2 else ','.join(str(i) for i in ids)

    def __str__(self):
        return f"Conflict {self.dog_a_id}/{self.dog_b_id} on {self.date} acknowledged"


class ScheduleChangeAcknowledgement(models.Model):
    """A staff member has seen a late change to their run for a day.

    ``scheduling.day_changes`` lists how a day differs from the routine; a
    change made after the 18:00 summary for its day (or on the day) reached
    nobody, so the dashboard spotlights it to the driver it affects until they
    tap Got it. Unlike ``ConflictAcknowledgement`` this is per person: one
    driver confirming does not tell another driver whose run also changed.
    """
    date = models.DateField()
    dog = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='+')
    kind = models.CharField(max_length=20)
    staff_member = models.ForeignKey(User, on_delete=models.CASCADE, related_name='schedule_change_acknowledgements')
    acknowledged_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('date', 'dog', 'kind', 'staff_member')
        ordering = ['date', 'dog_id']

    def __str__(self):
        return f"{self.kind} for dog {self.dog_id} on {self.date} seen by {self.staff_member_id}"


class OwnerHandoverDuty(models.Model):
    """Who on the team meets the owners on a given day.

    Some dogs are dropped at daycare by their owner in the morning
    (``DailyDogAssignment.effective_owner_brings``) and some are collected by
    their owner in the evening (``effective_owner_collects``). Neither leg is on
    a driver's route, so nobody was ever responsible for being there when the
    owner turned up. One row per day per leg names the staff member who is:
    the dashboard shows each leg's dog count in red until it has one.
    """
    LEG_DROP_OFF = 'DROP_OFF'
    LEG_COLLECTION = 'COLLECTION'
    LEG_CHOICES = [
        (LEG_DROP_OFF, 'Owner drop-offs'),
        (LEG_COLLECTION, 'Owner collections'),
    ]

    date = models.DateField()
    leg = models.CharField(max_length=12, choices=LEG_CHOICES)
    # SET_NULL: a departed staff member leaves the day unclaimed again rather
    # than erasing that it was ever set.
    staff_member = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='owner_handover_duties',
        help_text='Staff member responsible for meeting the owners on this leg that day.')
    assigned_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='assigned_owner_handover_duties')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('date', 'leg')
        ordering = ['date', 'leg']

    def __str__(self):
        who = self.staff_member.username if self.staff_member else 'nobody'
        return f"{self.get_leg_display()} on {self.date}: {who}"


class DogWeekdayPickup(models.Model):
    """Persistent default: who picks up <dog> every <weekday>.

    Materialized into DailyDogAssignment rows on demand when an admin views
    a day. Only applies to recurring dogs (not schedule_type='ad_hoc').
    """
    dog = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='weekday_pickups')
    weekday = models.IntegerField(help_text='1=Monday … 7=Sunday (matches isoweekday())')
    staff_member = models.ForeignKey(User, on_delete=models.PROTECT, related_name='weekday_pickups')
    sort_order = models.IntegerField(default=0, help_text='Remembered route position for this weekday; copied into the daily assignment on materialization.')
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='created_weekday_pickups')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('dog', 'weekday')
        ordering = ['weekday', 'sort_order', 'dog__name']
        indexes = [models.Index(fields=['weekday', 'staff_member'])]

    def __str__(self):
        return f"{self.dog.name} → {self.staff_member.username} on weekday {self.weekday}"


def _new_calendar_feed_token():
    return secrets.token_urlsafe(32)


class CalendarFeed(models.Model):
    """An owner's private calendar subscription link (see api/calendar_feed.py).

    Its own table, not a UserProfile field, so no profile serializer or staff
    screen can ever hand the token to someone else.
    """
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='calendar_feed')
    token = models.CharField(max_length=64, unique=True, default=_new_calendar_feed_token)
    created_at = models.DateTimeField(auto_now_add=True)


class ClosureDay(models.Model):
    CLOSURE_TYPE_CHOICES = [
        ('CLOSED', 'Closed'),
        ('REDUCED', 'Reduced Capacity'),
    ]

    date = models.DateField(unique=True)
    closure_type = models.CharField(max_length=10, choices=CLOSURE_TYPE_CHOICES, default='CLOSED')
    reason = models.CharField(max_length=255, blank=True, default='')
    capacity_override = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='For REDUCED days: maximum number of dogs that can attend. Empty = use the default daily capacity.',
    )
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='created_closures')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['date']

    def __str__(self):
        return f"{self.date} - {self.get_closure_type_display()}"


class DogNote(models.Model):
    NOTE_TYPE_CHOICES = [
        ('COMPATIBILITY', 'Compatibility'),
        ('BEHAVIORAL', 'Behavioral'),
        ('GROUPING', 'Grouping'),
    ]

    dog = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='notes')
    related_dog = models.ForeignKey(Dog, on_delete=models.CASCADE, null=True, blank=True, related_name='related_notes')
    # A COMPATIBILITY note about a group rather than a pair: ``dog``,
    # ``related_dog`` and these are fine in any smaller combination, and the
    # note applies only when every one of them is in together. Empty for an
    # ordinary pair note.
    extra_dogs = models.ManyToManyField(Dog, blank=True, related_name='group_notes')
    note_type = models.CharField(max_length=15, choices=NOTE_TYPE_CHOICES)
    text = models.TextField()
    is_positive = models.BooleanField(default=True, help_text='Whether this is a positive or negative note (e.g. gets along vs does not get along)')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='created_dog_notes')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def group_dog_ids(self):
        """Every dog the note is about, ``dog`` first. Uses the prefetched
        ``extra_dogs`` when there is one."""
        ids = [self.dog_id]
        if self.related_dog_id:
            ids.append(self.related_dog_id)
        ids.extend(d.id for d in self.extra_dogs.all() if d.id not in ids)
        return ids

    def __str__(self):
        if self.related_dog:
            return f"{self.dog.name} & {self.related_dog.name} - {self.get_note_type_display()}"
        return f"{self.dog.name} - {self.get_note_type_display()}"


class StaffAvailability(models.Model):
    staff_member = models.ForeignKey(User, on_delete=models.CASCADE, related_name='availability')
    day_of_week = models.IntegerField(help_text='1=Monday, 2=Tuesday, ..., 7=Sunday')
    is_available = models.BooleanField(default=True)
    is_available_daycare = models.BooleanField(default=True)
    is_available_boarding = models.BooleanField(default=True)
    note = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        unique_together = ('staff_member', 'day_of_week')
        ordering = ['day_of_week']
        verbose_name_plural = 'Staff availability'

    def __str__(self):
        day_map = {1: 'Monday', 2: 'Tuesday', 3: 'Wednesday', 4: 'Thursday', 5: 'Friday', 6: 'Saturday', 7: 'Sunday'}
        status = 'Available' if self.is_available else 'Unavailable'
        return f"{self.staff_member.username} - {day_map.get(self.day_of_week, '?')} ({status})"


class DayOffRequest(models.Model):
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('APPROVED', 'Approved'),
        ('DENIED', 'Denied'),
    ]

    staff_member = models.ForeignKey(User, on_delete=models.CASCADE, related_name='day_off_requests')
    date = models.DateField()
    reason = models.CharField(max_length=500, blank=True, default='')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='PENDING')
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviewed_day_off_requests')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date']
        constraints = [
            # Stop concurrent duplicate active requests for the same staff/date
            # at the DB level (a re-request after DENIED is still allowed) (B16).
            models.UniqueConstraint(
                fields=['staff_member', 'date'],
                condition=models.Q(status__in=['PENDING', 'APPROVED']),
                name='unique_active_day_off_per_staff_date',
            ),
        ]

    def __str__(self):
        return f"{self.staff_member.username} - {self.date} ({self.get_status_display()})"


class DogProfileChangeRequest(models.Model):
    """Stores proposed changes to a dog's profile submitted by an owner.

    Instead of editing the Dog record directly, non-staff users create one of
    these.  A staff member can then approve (applying the changes) or reject.
    """
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('APPROVED', 'Approved'),
        ('REJECTED', 'Rejected'),
    ]

    dog = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='profile_change_requests')
    requested_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='dog_profile_change_requests')
    proposed_changes = models.JSONField(
        default=dict,
        help_text='Dict of field_name → new_value for text/JSON fields that differ from the current dog record.',
    )
    proposed_image = models.ImageField(
        upload_to='dog_profile_changes/',
        null=True, blank=True,
        help_text='New profile image if the owner uploaded one.',
    )
    delete_image = models.BooleanField(
        default=False,
        help_text='True when the owner wants to remove the current profile image.',
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='PENDING')
    reviewed_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='reviewed_profile_changes',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Profile change for {self.dog.name} by {self.requested_by.username} ({self.get_status_display()})"


class DeviceToken(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='device_tokens')
    token = models.CharField(max_length=255, unique=True)
    device_type = models.CharField(max_length=10, choices=[('IOS', 'iOS'), ('ANDROID', 'Android')], null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Token for {self.user.username} ({self.device_type})"


class SupportQuery(models.Model):
    STATUS_CHOICES = [
        ('OPEN', 'Open'),
        ('RESOLVED', 'Resolved'),
    ]

    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='support_queries')
    subject = models.CharField(max_length=255)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='OPEN')
    has_unread_reply = models.BooleanField(default=False, help_text='True when staff has replied and user has not yet viewed')
    staff_has_unread = models.BooleanField(default=False, help_text='True from an owner message until staff reply or resolve — staff merely viewing the thread does not clear it')
    resolved_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='resolved_queries')
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        verbose_name = 'Contact staff message'
        verbose_name_plural = 'Contact staff messages'

    def __str__(self):
        return f"Message from {self.owner.username}: {self.subject}"


class SupportMessage(models.Model):
    query = models.ForeignKey(SupportQuery, on_delete=models.CASCADE, related_name='messages')
    sender = models.ForeignKey(User, on_delete=models.CASCADE, related_name='support_messages')
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
        verbose_name = 'Contact staff reply'
        verbose_name_plural = 'Contact staff replies'

    def __str__(self):
        return f"Reply by {self.sender.username} on #{self.query.id}"


# Signals for Staff Notifications
from .notifications import send_staff_notification, send_push_notification

@receiver(post_save, sender=DateChangeRequest)
def notify_staff_date_change(sender, instance, created, **kwargs):
    if created:
        # Skip the staff notification when staff has auto-approved their own
        # request — there's nothing for managers to action.
        if instance.status != 'PENDING':
            return
        dog_name = instance.dog.name
        request_type = instance.get_request_type_display()
        if instance.request_type == 'ADD_DAY':
            title = "New Additional Day Request"
            body = f"{dog_name}: {request_type} requested for {instance.new_date}."
        else:
            title = "New Date Change Request"
            body = f"{dog_name}: {request_type} requested."
        data = {
            'type': 'date_change_request',
            'id': str(instance.id),
            'click_action': 'FLUTTER_NOTIFICATION_CLICK',
        }
        from django.contrib.auth.models import User
        for user in User.objects.filter(is_staff=True, profile__can_manage_requests=True):
            send_push_notification(user, title, body, data)

@receiver(post_save, sender=BoardingRequest)
def notify_staff_boarding_request(sender, instance, created, **kwargs):
    if created:
        # Skip the staff notification when staff created (and auto-approved)
        # the booking themselves — there's nothing for managers to action.
        if instance.status != 'PENDING':
            return
        from .serializers import owner_display_name
        owner_name = owner_display_name(instance.owner)
        title = "New Boarding Request"
        body = f"{owner_name} requested boarding from {instance.start_date} to {instance.end_date}."
        data = {
            'type': 'boarding_request',
            'id': str(instance.id),
            'click_action': 'FLUTTER_NOTIFICATION_CLICK',
        }
        from django.contrib.auth.models import User
        from django.db.models import Q
        managers = User.objects.filter(
            Q(is_superuser=True) | Q(is_staff=True, profile__can_manage_boarding=True)
        ).distinct()
        for user in managers:
            send_push_notification(user, title, body, data)

# --- User Notifications (Status Changes) ---

@receiver(pre_save, sender=DateChangeRequest)
def store_old_date_request_status(sender, instance, **kwargs):
    if instance.pk:
        try:
            old_instance = DateChangeRequest.objects.get(pk=instance.pk)
            instance._old_status = old_instance.status
        except DateChangeRequest.DoesNotExist:
            instance._old_status = None
    else:
        instance._old_status = None

@receiver(post_save, sender=DateChangeRequest)
def notify_user_date_request_status(sender, instance, created, **kwargs):
    if created:
        return # Already handled by staff notification, user knows they created it locally usually

    # The change_status endpoint sends its own, more detailed owner push and
    # sets this flag so the owner isn't notified twice for one status change.
    # The signal still covers every other path (e.g. Django admin edits).
    if getattr(instance, '_owner_push_handled', False):
        return

    if hasattr(instance, '_old_status') and instance._old_status != instance.status:
        # Status changed!
        dog_name = instance.dog.name
        new_status = instance.get_status_display()

        title = "Request Update"
        body = f"Your request for {dog_name} is now {new_status}."

        data = {
            'type': 'date_change_request_update',
            'id': str(instance.id),
            'click_action': 'FLUTTER_NOTIFICATION_CLICK',
        }

        # Notify all owners (primary + additional)
        owner = instance.dog.owner
        if owner:
            send_push_notification(owner, title, body, data, category='bookings')
        for additional_owner in instance.dog.additional_owners.all():
            send_push_notification(additional_owner, title, body, data, category='bookings')

# Contact Staff pushes live in notifications.notify_new_support_query /
# notify_support_message, called from SupportQueryViewSet. A post_save pair
# here used to duplicate them, sending staff two pushes per message (and the
# second one with no category, so it could not be silenced).

# Owner notification on boarding status changes lives in
# BoardingRequestViewSet._notify_owner_boarding_status — a pre_save/post_save
# signal pair here used to duplicate it, sending owners two pushes per change.

# --- Dog Status Change Notifications ---

@receiver(pre_save, sender=DailyDogAssignment)
def store_old_assignment_status(sender, instance, **kwargs):
    if instance.pk:
        try:
            old_instance = DailyDogAssignment.objects.get(pk=instance.pk)
            instance._old_status = old_instance.status
        except DailyDogAssignment.DoesNotExist:
            instance._old_status = None
    else:
        instance._old_status = None

@receiver(post_save, sender=DailyDogAssignment)
def notify_owner_dog_status_change(sender, instance, created, **kwargs):
    if created:
        return

    if hasattr(instance, '_old_status') and instance._old_status != instance.status:
        new_status = instance.get_status_display()
        dog_name = instance.dog.name

        title = f"{dog_name} Status Update"
        body = f"{dog_name} is now {new_status}."
        if instance.status in ('PICKED_UP', 'DROPPED_OFF'):
            body += "\n\nThis message might not reflect actual timing of drop off/pick up."

        data = {
            'type': 'dog_status_update',
            'id': str(instance.id),
            # The app deep-links to the dog via dog_id (the bare id above is
            # the assignment id, which the app can't navigate with).
            'dog_id': str(instance.dog_id),
            'click_action': 'FLUTTER_NOTIFICATION_CLICK',
        }

        owner = instance.dog.owner
        if owner:
            send_push_notification(owner, title, body, data, category='dog_updates')
        for additional_owner in instance.dog.additional_owners.all():
            send_push_notification(additional_owner, title, body, data, category='dog_updates')

class DogChangeLog(models.Model):
    """The business activity log: who did what, and when.

    Started life as a dog's change trail and keeps that name (the app and its
    endpoint are ``dog-change-logs/``), but every staff-facing write lands
    here: client communications, booking decisions, the daycare schedule,
    fleet, incidents, defects, staff records, compliance and billing, each
    tagged with a ``category``. ``dog`` is set on the entries that concern one
    dog, and only those show on that dog's profile; the dashboard shows
    everything the viewer is allowed to see (``STAFF`` needs
    ``can_manage_staff``, ``BILLING`` needs ``can_manage_payments``).

    Dog entries are written by the ``Dog`` save/delete signals below (field
    diffs, creation, deletion) and explicitly by the views for things that
    don't touch a tracked field; everything else is written by the views
    through ``activity.ActivityLogMixin`` / ``dog_changes.log_activity``. See
    ``api/dog_changes.py`` for the tracked dog fields and attribution rules.

    ``dog`` is SET_NULL and ``dog_name``/``actor_name`` are snapshots, so the
    trail outlives both the dog and an anonymised account. ``dog_name`` is
    the entry's *subject* — the dog's name, or for the other categories what
    the entry is about (a client, a vehicle, a check, a staff member).
    """
    ACTION_CHOICES = [
        ('CREATED', 'Added'),
        ('UPDATED', 'Updated'),
        ('DELETED', 'Deleted'),
        ('OWNER_CHANGED', 'Owner changed'),
        ('VACCINATION', 'Vaccination'),
        ('PHOTO', 'Gallery'),
        ('NOTE', 'Note'),
        ('MESSAGE', 'Message'),
        ('APPROVED', 'Approved'),
        ('DENIED', 'Denied'),
        ('STATUS', 'Status changed'),
        ('COMMENT', 'Comment'),
        ('ASSIGNED', 'Assignment'),
        ('COMPLETED', 'Check completed'),
    ]
    SOURCE_CHOICES = [
        ('APP', 'App'),
        ('OWNER_REQUEST', 'Approved owner request'),
        ('BOOKING_FORM', 'Booking form'),
        ('LINK_REQUEST', 'Link request'),
        ('WEBSITE', 'Website'),
        ('ADMIN', 'Admin site'),
        ('SYSTEM', 'System'),
    ]
    CATEGORY_CHOICES = [
        ('DOG', 'Dogs'),
        ('COMMS', 'Client communications'),
        ('CLIENTS', 'Client accounts'),
        ('BOOKINGS', 'Booking requests'),
        ('SCHEDULE', 'Daycare schedule'),
        ('FLEET', 'Fleet'),
        ('INCIDENT', 'Incidents'),
        ('DEFECT', 'Site defects'),
        ('STAFF', 'Staff'),
        ('COMPLIANCE', 'Safety & compliance'),
        ('BILLING', 'Billing'),
        ('SETTINGS', 'Settings'),
    ]
    #: Categories only some staff may read; everything else is open to all staff.
    RESTRICTED_CATEGORIES = {'STAFF': 'can_manage_staff', 'BILLING': 'can_manage_payments'}

    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='DOG', db_index=True)
    dog = models.ForeignKey(Dog, on_delete=models.SET_NULL, null=True, blank=True, related_name='change_logs')
    dog_name = models.CharField(max_length=150, help_text="The entry's subject: the dog, or what a non-dog entry is about.")
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='dog_changes')
    actor_name = models.CharField(max_length=150, blank=True, help_text='Display name at the time; blank = system.')
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='APP')
    summary = models.CharField(max_length=255)
    changes = models.JSONField(default=list, blank=True, help_text='[{field, label, old, new}, ...]')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.dog_name}: {self.summary} ({self.actor_name or 'System'})"


@receiver(post_save, sender=Dog)
def record_dog_change_log(sender, instance, created, **kwargs):
    from .dog_changes import record_save
    record_save(instance, created)


@receiver(pre_delete, sender=Dog)
def record_dog_deletion_log(sender, instance, **kwargs):
    from .dog_changes import record_delete
    record_delete(instance)


# --- Care Instructions Change Notifications ---

@receiver(pre_save, sender=Dog)
def store_old_care_instructions(sender, instance, **kwargs):
    # Also snapshots the audit-tracked fields for record_dog_change_log, so
    # one pre-save query serves both.
    from .dog_changes import snapshot
    if instance.pk:
        try:
            old_instance = Dog.objects.get(pk=instance.pk)
            instance._old_food_instructions = old_instance.food_instructions
            instance._old_medical_notes = old_instance.medical_notes
            instance._audit_before = snapshot(old_instance)
        except Dog.DoesNotExist:
            instance._old_food_instructions = None
            instance._old_medical_notes = None
            instance._audit_before = None
    else:
        instance._old_food_instructions = None
        instance._old_medical_notes = None
        instance._audit_before = None

@receiver(post_save, sender=Dog)
def notify_staff_care_instructions_changed(sender, instance, created, **kwargs):
    if created:
        return

    old_food = getattr(instance, '_old_food_instructions', None)
    old_medical = getattr(instance, '_old_medical_notes', None)

    food_changed = old_food != instance.food_instructions
    medical_changed = old_medical != instance.medical_notes

    if not food_changed and not medical_changed:
        return

    # Build a description of what changed
    changes = []
    if food_changed:
        changes.append('food instructions')
    if medical_changed:
        changes.append('medical notes')

    changed_by = getattr(instance, '_changed_by', None)
    if changed_by:
        user_name = changed_by.first_name or changed_by.username
    else:
        user_name = 'A user'

    title = "Care Instructions Updated"
    body = f"{user_name} updated {' and '.join(changes)} for {instance.name}."

    data = {
        'type': 'care_instructions_update',
        'dog_id': str(instance.id),
        'click_action': 'FLUTTER_NOTIFICATION_CLICK',
    }

    # Don't notify the staff member about their own edit.
    exclude = changed_by if (changed_by and changed_by.is_staff) else None
    send_staff_notification(title, body, data, permission='can_assign_dogs', exclude_user=exclude)

# --- Day-Off Request Notifications ---

@receiver(post_save, sender=DayOffRequest)
def notify_managers_new_dayoff_request(sender, instance, created, **kwargs):
    """Notify managers when a staff member submits a new day-off request."""
    if not created:
        return

    staff_name = instance.staff_member.first_name or instance.staff_member.username
    title = "New Day-Off Request"
    body = f"{staff_name} requested {instance.date} off."
    if instance.reason:
        body += f" Reason: {instance.reason}"
    data = {
        'type': 'day_off_request',
        'id': str(instance.id),
        'click_action': 'FLUTTER_NOTIFICATION_CLICK',
    }
    from django.contrib.auth.models import User
    for user in User.objects.filter(is_staff=True, profile__can_manage_staff=True):
        send_push_notification(user, title, body, data)


@receiver(pre_save, sender=DayOffRequest)
def store_old_dayoff_request_status(sender, instance, **kwargs):
    if instance.pk:
        try:
            old_instance = DayOffRequest.objects.get(pk=instance.pk)
            instance._old_status = old_instance.status
        except DayOffRequest.DoesNotExist:
            instance._old_status = None
    else:
        instance._old_status = None


@receiver(post_save, sender=DayOffRequest)
def notify_staff_dayoff_request_status(sender, instance, created, **kwargs):
    """Notify the requesting staff member when their day-off request is approved or denied."""
    if created:
        return

    if hasattr(instance, '_old_status') and instance._old_status != instance.status:
        new_status = instance.get_status_display()

        title = "Day-Off Request Update"
        body = f"Your day-off request for {instance.date} has been {new_status.lower()}."

        data = {
            'type': 'day_off_request_update',
            'id': str(instance.id),
            'click_action': 'FLUTTER_NOTIFICATION_CLICK',
        }

        send_push_notification(instance.staff_member, title, body, data)


class VaccinationRecord(models.Model):
    """A single vaccination (e.g. DHP, Leptospirosis) recorded for a dog.

    Staff create and maintain these; owners get read-only access plus expiry
    reminders via push notification (the send_vaccination_reminders command,
    run daily from cron).
    """
    EXPIRING_SOON_DAYS = 30

    dog = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='vaccinations')
    name = models.CharField(max_length=100, help_text='Vaccine name, e.g. DHP, Leptospirosis, Kennel Cough, Rabies')
    date_administered = models.DateField()
    expiry_date = models.DateField()
    notes = models.TextField(blank=True, null=True)
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='created_vaccinations')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Reminder bookkeeping so the daily command never notifies twice for the
    # same milestone. Re-armed when the expiry date changes (renewal recorded).
    reminder_30_sent = models.BooleanField(default=False)
    reminder_7_sent = models.BooleanField(default=False)
    expired_notice_sent = models.BooleanField(default=False)

    class Meta:
        ordering = ['-expiry_date']
        indexes = [models.Index(fields=['expiry_date'])]

    def save(self, *args, **kwargs):
        # Re-arm reminder flags when the expiry date changes (e.g. a booster is
        # recorded) so the daily command notifies for the new milestone. Central
        # so no update path can forget to reset them (B22).
        if self.pk:
            old = type(self).objects.filter(pk=self.pk).values('expiry_date').first()
            if old and old['expiry_date'] != self.expiry_date:
                self.reminder_30_sent = False
                self.reminder_7_sent = False
                self.expired_notice_sent = False
        super().save(*args, **kwargs)

    @property
    def status(self):
        from datetime import date, timedelta
        today = timezone.localdate()
        if self.expiry_date < today:
            return 'expired'
        if self.expiry_date <= today + timedelta(days=self.EXPIRING_SOON_DAYS):
            return 'expiring_soon'
        return 'up_to_date'

    def __str__(self):
        return f"{self.dog.name} - {self.name} (expires {self.expiry_date})"


@receiver(post_save, sender=VaccinationRecord)
@receiver(models.signals.post_delete, sender=VaccinationRecord)
def sync_dog_last_vaccination(sender, instance, **kwargs):
    """Keep Dog.last_vaccination_date in step with the detailed records.

    While a dog has vaccination records they are authoritative: the simple
    date becomes the latest date administered. With no records left, the
    manually-entered date (if any) is preserved."""
    latest = (
        VaccinationRecord.objects.filter(dog_id=instance.dog_id)
        .order_by('-date_administered')
        .values_list('date_administered', flat=True)
        .first()
    )
    if latest is not None:
        Dog.objects.filter(pk=instance.dog_id).exclude(
            last_vaccination_date=latest
        ).update(last_vaccination_date=latest)


class VaccinationCertificate(models.Model):
    """The vet's proof of a vaccination, filed against a dog.

    Sits alongside ``Dog.last_vaccination_date``: the date says *when*, this
    says *show me*. Not a :class:`Photo` — the gallery is public-URL media
    under ``MEDIA_ROOT``, which Caddy serves to anyone who has the link, and
    a certificate carries the owner's name and address. The file lives under
    ``PRIVATE_MEDIA_ROOT`` and is reachable only through the gated download
    view. ``api/certificates.py`` explains every part of that.

    Owners and staff both upload (an owner photographing the card the vet
    just handed them is the common case). Deleting is the uploader's or
    staff's; an owner cannot remove what a staff member filed.
    """

    dog = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='vaccination_certificates')
    file = models.FileField(
        upload_to=certificate_upload_path, storage=private_storage, max_length=200,
    )
    vaccination_date = models.DateField(
        null=True, blank=True,
        help_text='The vaccination date this certificate evidences — the value of the date field when it was attached.',
    )
    # Kept with the row so a listing never has to stat a file, and so the
    # uploader's name for it survives for display and download.
    original_filename = models.CharField(max_length=255, blank=True)
    content_type = models.CharField(max_length=100, blank=True)
    size_bytes = models.PositiveIntegerField(default=0)
    uploaded_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='uploaded_vaccination_certificates',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.dog.name} - vaccination certificate ({self.created_at:%Y-%m-%d})"


class DaycareSettings(models.Model):
    """Facility-wide settings singleton (always pk=1)."""
    default_daily_capacity = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='Maximum number of dogs per day (daycare + boarding). Empty = unlimited.',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Daycare settings'
        verbose_name_plural = 'Daycare settings'

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        capacity = self.default_daily_capacity or 'unlimited'
        return f"Daycare settings (daily capacity: {capacity})"


class WaitlistEntry(models.Model):
    """A dog waiting for a spot on a full day.

    When something frees a spot (cancellation approved, dog removed from the
    day, closure lifted) the longest-waiting owners are notified and the entry
    flips to NOTIFIED — the owner still requests the day through the normal
    flow. Owners leave the waitlist by deleting the entry.
    """
    STATUS_CHOICES = [
        ('WAITING', 'Waiting'),
        ('NOTIFIED', 'Notified'),
    ]

    dog = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='waitlist_entries')
    date = models.DateField()
    requested_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='waitlist_entries')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='WAITING')
    created_at = models.DateTimeField(auto_now_add=True)
    notified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ('dog', 'date')
        ordering = ['date', 'created_at']
        indexes = [models.Index(fields=['date', 'status'])]
        verbose_name_plural = 'Waitlist entries'

    def __str__(self):
        return f"{self.dog.name} waitlisted for {self.date} ({self.status})"


class Vehicle(models.Model):
    """A work vehicle in the fleet.

    All staff can view vehicles and report defects; users with the
    can_manage_vehicles profile flag maintain the fleet (add/edit vehicles,
    update MOT/service/tax dates, change defect statuses). MOT, service and tax due
    dates trigger reminders via the send_fleet_reminders command, run daily
    from cron.
    """
    DUE_SOON_DAYS = 30

    STATUS_CHOICES = [
        ('ACTIVE', 'Active'),
        ('IN_SERVICE', 'In Service/Garage'),
        ('OFF_ROAD', 'Off Road'),
    ]

    name = models.CharField(max_length=100, help_text='Friendly name, e.g. "Blue Van"')
    registration = models.CharField(max_length=20, unique=True, help_text='Number plate')
    make = models.CharField(max_length=50, blank=True, null=True)
    model = models.CharField(max_length=50, blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    image = models.ImageField(upload_to='vehicle_images/', null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='ACTIVE')
    mot_due_date = models.DateField(null=True, blank=True)
    service_due_date = models.DateField(null=True, blank=True)
    tax_due_date = models.DateField(null=True, blank=True)
    # Route planning (api/routing.py): how many dogs fit, and who normally
    # drives it, so Plan Routes knows each driver's van without being told.
    dog_capacity = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text='Most dogs this vehicle carries on one run. Empty = not set (no limit when planning routes).',
    )
    usual_driver = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='usual_vehicles',
        help_text='Staff member who normally drives this vehicle.',
    )

    # Reminder bookkeeping so the daily command never notifies twice for the
    # same milestone. Re-armed when the corresponding due date changes.
    mot_reminder_30_sent = models.BooleanField(default=False)
    mot_reminder_7_sent = models.BooleanField(default=False)
    mot_overdue_notice_sent = models.BooleanField(default=False)
    service_reminder_30_sent = models.BooleanField(default=False)
    service_reminder_7_sent = models.BooleanField(default=False)
    service_overdue_notice_sent = models.BooleanField(default=False)
    tax_reminder_30_sent = models.BooleanField(default=False)
    tax_reminder_7_sent = models.BooleanField(default=False)
    tax_overdue_notice_sent = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        indexes = [
            models.Index(fields=['mot_due_date']),
            models.Index(fields=['service_due_date']),
            models.Index(fields=['tax_due_date']),
        ]

    def save(self, *args, **kwargs):
        # Re-arm reminders on every date change, including partial saves and
        # admin edits, so the next renewal gets its own reminders.
        if self.pk:
            update_fields = kwargs.get('update_fields')
            old = type(self).objects.filter(pk=self.pk).values(
                'mot_due_date', 'service_due_date', 'tax_due_date'
            ).first()
            if old:
                for event in ('mot', 'service', 'tax'):
                    date_field = f'{event}_due_date'
                    if update_fields is not None and date_field not in update_fields:
                        continue
                    if old[date_field] != getattr(self, date_field):
                        flags = [f'{event}_reminder_30_sent', f'{event}_reminder_7_sent',
                                 f'{event}_overdue_notice_sent']
                        for flag in flags:
                            setattr(self, flag, False)
                        if update_fields is not None:
                            update_fields = set(update_fields).union(flags)
                if update_fields is not None:
                    kwargs['update_fields'] = update_fields
        super().save(*args, **kwargs)

    def _date_status(self, due_date):
        from datetime import date, timedelta
        if due_date is None:
            return None
        today = timezone.localdate()
        if due_date < today:
            return 'overdue'
        if due_date <= today + timedelta(days=self.DUE_SOON_DAYS):
            return 'due_soon'
        return 'ok'

    @property
    def mot_status(self):
        return self._date_status(self.mot_due_date)

    @property
    def service_status(self):
        return self._date_status(self.service_due_date)

    @property
    def tax_status(self):
        return self._date_status(self.tax_due_date)

    def __str__(self):
        return f"{self.name} ({self.registration})"


class VehicleMaintenanceRecord(models.Model):
    """History entry created whenever a vehicle's MOT, service or tax due date changes."""
    EVENT_CHOICES = [
        ('MOT', 'MOT'),
        ('SERVICE', 'Service'),
        ('TAX', 'Tax'),
    ]

    vehicle = models.ForeignKey(Vehicle, on_delete=models.CASCADE, related_name='maintenance_records')
    event_type = models.CharField(max_length=10, choices=EVENT_CHOICES)
    previous_due_date = models.DateField(null=True, blank=True)
    new_due_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True, null=True)
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='vehicle_maintenance_records')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.vehicle.name} {self.event_type} due {self.new_due_date}"


class VehicleDefect(models.Model):
    """A defect reported against a fleet vehicle. Any staff member can report."""
    STATUS_CHOICES = [
        ('REPORTED', 'Reported'),
        ('IN_PROGRESS', 'In Progress'),
        ('RESOLVED', 'Resolved'),
    ]

    SEVERITY_CHOICES = [
        ('LOW', 'Low'),
        ('MEDIUM', 'Medium'),
        ('HIGH', 'High'),
    ]

    vehicle = models.ForeignKey(Vehicle, on_delete=models.CASCADE, related_name='defects')
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True, null=True)
    severity = models.CharField(max_length=10, choices=SEVERITY_CHOICES, default='MEDIUM')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='REPORTED')
    reported_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='reported_defects')
    resolved_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='resolved_defects')
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.vehicle.name}: {self.title} ({self.status})"


class VehicleDefectImage(models.Model):
    """A photo attached to a defect report."""
    defect = models.ForeignKey(VehicleDefect, on_delete=models.CASCADE, related_name='images')
    image = models.ImageField(upload_to='vehicle_defects/', max_length=150)
    thumbnail = models.ImageField(upload_to='vehicle_defects/thumbnails/', max_length=150, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Image for defect #{self.defect_id}"


class VehicleDefectComment(models.Model):
    """A staff comment on a vehicle defect — used to track progress
    (e.g. 'part ordered, awaiting delivery')."""
    defect = models.ForeignKey(VehicleDefect, on_delete=models.CASCADE, related_name='comments')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='vehicle_defect_comments')
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Comment on defect #{self.defect_id} by {self.user_id}"


class FacilityDefect(models.Model):
    """A general site/facility defect (e.g. a broken gate). Any staff member
    can report one and change its status."""
    STATUS_CHOICES = [
        ('REPORTED', 'Reported'),
        ('IN_PROGRESS', 'In Progress'),
        ('RESOLVED', 'Resolved'),
    ]

    SEVERITY_CHOICES = [
        ('LOW', 'Low'),
        ('MEDIUM', 'Medium'),
        ('HIGH', 'High'),
    ]

    title = models.CharField(max_length=200)
    location = models.CharField(max_length=200, blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    severity = models.CharField(max_length=10, choices=SEVERITY_CHOICES, default='MEDIUM')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='REPORTED')
    reported_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='reported_facility_defects')
    resolved_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='resolved_facility_defects')
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.title} ({self.status})"


class FacilityDefectImage(models.Model):
    """A photo attached to a facility defect report."""
    defect = models.ForeignKey(FacilityDefect, on_delete=models.CASCADE, related_name='images')
    image = models.ImageField(upload_to='facility_defects/', max_length=150)
    thumbnail = models.ImageField(upload_to='facility_defects/thumbnails/', max_length=150, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Image for facility defect #{self.defect_id}"


class FacilityDefectComment(models.Model):
    """A staff comment on a facility defect — used to track progress
    (e.g. 'contractor booked for Tuesday')."""
    defect = models.ForeignKey(FacilityDefect, on_delete=models.CASCADE, related_name='comments')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='facility_defect_comments')
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Comment on facility defect #{self.defect_id} by {self.user_id}"


class IntakeRequest(models.Model):
    """An owner-submitted booking form asking to enrol one or more dogs.

    This is the app's "Booking Form": after registering an account (step one),
    owners whose dogs aren't in the daycare yet fill this in (step two) with
    their contact details and each dog's care information. Staff review the
    submission; approving it creates the Dog records and attaches them to the
    owner, denying it records a reason the owner can see.
    """
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('APPROVED', 'Approved'),
        ('DENIED', 'Denied'),
    ]

    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='intake_requests')
    phone_number = models.CharField(max_length=20, blank=True, help_text="Day-to-day number; becomes each dog's contact_number on approval.")
    emergency_contact_number = models.CharField(max_length=50, blank=True, help_text="Someone to call if the owner doesn't answer; becomes each dog's emergency_contact_number on approval.")
    address = models.TextField(blank=True, help_text='Home address used for pickups/drop-offs; copied to each dog on approval.')
    postcode = models.CharField(max_length=10, blank=True, help_text='UK postcode of the pickup address; copied to each dog on approval.')
    pickup_instructions = models.TextField(blank=True, help_text='How staff should collect the dog(s) — keys, gates, where the dog waits.')
    additional_info = models.TextField(blank=True, help_text='Anything else the owner wants staff to know.')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='PENDING')
    denial_reason = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='reviewed_intake_requests')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Booking form from {self.owner.username} ({self.get_status_display()})"


class IntakeDog(models.Model):
    """One dog on a booking form. Mirrors the owner-supplied Dog fields so a
    Dog record can be created verbatim when the request is approved."""
    request = models.ForeignKey(IntakeRequest, on_delete=models.CASCADE, related_name='dogs')
    name = models.CharField(max_length=100)
    sex = models.CharField(max_length=1, choices=Dog.SEX_CHOICES, blank=True, null=True)
    date_of_birth = models.DateField(null=True, blank=True)
    is_spayed = models.BooleanField(default=False)
    food_instructions = models.TextField(blank=True)
    medical_notes = models.TextField(blank=True)
    registered_vet = models.TextField(blank=True)
    daycare_days = models.JSONField(default=list, blank=True, help_text='Requested day numbers (1-7) for daycare attendance.')
    schedule_type = models.CharField(max_length=20, choices=Dog.SCHEDULE_TYPE_CHOICES, default='weekly')
    fortnightly_start_date = models.DateField(
        null=True,
        blank=True,
        help_text='The first attendance week for a fortnightly schedule.',
    )
    last_vaccination_date = models.DateField(null=True, blank=True, help_text="The date on the certificate; becomes the dog's last_vaccination_date on approval.")
    # Copied onto the dog on approval, like the fields above.
    last_flea_treatment_date = models.DateField(null=True, blank=True)
    last_worm_treatment_date = models.DateField(null=True, blank=True)
    consents = models.JSONField(default=dict, blank=True)
    enrichment_plan = models.TextField(blank=True, default='')
    # The vet's certificate, attached by the owner right after submitting the
    # form (intake-requests/<id>/certificate/). Same private storage and the
    # same preparation as VaccinationCertificate — it becomes one when the
    # form is approved, and the copy here is deleted then, or on deny/delete.
    certificate_file = models.FileField(
        upload_to=intake_certificate_upload_path, storage=private_storage, max_length=200, blank=True,
    )
    certificate_original_filename = models.CharField(max_length=255, blank=True)
    certificate_content_type = models.CharField(max_length=100, blank=True)
    certificate_size_bytes = models.PositiveIntegerField(default=0)
    created_dog = models.ForeignKey(Dog, null=True, blank=True, on_delete=models.SET_NULL, related_name='intake_dogs', help_text='The Dog record created when the request was approved.')

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f"{self.name} on booking form #{self.request_id}"

    def discard_certificate_file(self):
        """Remove the file from private storage, keeping the name and size for
        the review screen. Nothing ever sweeps private-media/, so every path
        that makes the copy redundant must call this."""
        if self.certificate_file:
            self.certificate_file.delete(save=False)
            self.certificate_file = ''
            self.save(update_fields=['certificate_file'])


class DogLinkRequest(models.Model):
    """A client asking for a dog that already comes to daycare to be attached
    to their account.

    Most of the client book predates the app: their dogs exist with no owner
    (or under someone else's account, for a partner or second family member).
    Rather than fill in a booking form and hand staff a duplicate dog, the
    client gives the dog's name plus the postcode and phone number staff hold
    for it, and staff match it to the right Dog and approve. The client is
    never shown any existing dog — matching a name is not proof of ownership,
    and linking exposes the dog's address, photos and medical notes — so a
    staff member who knows the dog always confirms it.
    """
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('APPROVED', 'Approved'),
        ('DENIED', 'Denied'),
    ]

    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='dog_link_requests')
    dog_name = models.CharField(max_length=100, help_text="The dog's name as the client knows it.")
    postcode = models.CharField(max_length=10, blank=True, help_text='Pickup postcode, matched against the postcode on the dog.')
    phone_number = models.CharField(max_length=50, blank=True, help_text="The client's number, matched against the contact numbers on the dog.")
    notes = models.TextField(blank=True, help_text='Anything else that helps staff find the dog (breed, usual days, other family members).')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='PENDING')
    denial_reason = models.TextField(blank=True)
    dog = models.ForeignKey(Dog, null=True, blank=True, on_delete=models.SET_NULL, related_name='link_requests', help_text='The dog the account was linked to on approval.')
    reviewed_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='reviewed_dog_link_requests')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Link request for {self.dog_name} from {self.owner.username} ({self.get_status_display()})"


class Invoice(models.Model):
    """A monthly daycare invoice for one customer, billed in arrears from
    actual attendance (DailyDogAssignment rows, excluding REMOVED days).

    Lifecycle: DRAFT (generated, staff review) -> SENDING (claimed, Xero push in
    flight) -> SENT (owner notified, pushed to Xero when connected) ->
    PART_PAID/PAID as PaymentRecords accumulate. VOID takes an invoice out of
    play; the unique constraint ignores VOID rows so a period can be regenerated
    after voiding.

    SENDING exists so that a slow Xero round-trip can't be sent twice. The app
    times out at 30s while the push can take longer, so a staff member who
    retries would otherwise hit a row still marked DRAFT and raise a second real
    invoice in Xero. billing.send_invoice claims the row under select_for_update
    before doing any I/O, and returns it to DRAFT if the push fails.
    """
    STATUS_CHOICES = [
        ('DRAFT', 'Draft'),
        ('SENDING', 'Sending'),
        ('SENT', 'Sent'),
        ('PART_PAID', 'Partially paid'),
        ('PAID', 'Paid'),
        ('VOID', 'Void'),
    ]

    # The client being billed — always the DOG'S owner (never whoever created
    # a booking). Null when the dog has no client attached: those charges are
    # invoiced per dog, in the dog's name (billed_dog), and handled via Xero.
    customer = models.ForeignKey(User, on_delete=models.PROTECT, related_name='invoices', null=True, blank=True)
    billed_dog = models.ForeignKey(Dog, on_delete=models.SET_NULL, null=True, blank=True, related_name='invoices', help_text='Set when the invoice is in a dog\'s name because the dog has no client attached.')
    period_year = models.PositiveSmallIntegerField()
    period_month = models.PositiveSmallIntegerField(help_text='1-12')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='DRAFT')
    total = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    # Denormalised SUM(payments.amount); maintained by billing.refresh_payment_state.
    amount_paid = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    due_date = models.DateField(null=True, blank=True, help_text='Set when the invoice is sent (send date + 14 days).')
    sent_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    xero_invoice_id = models.CharField(max_length=64, blank=True, default='')
    xero_invoice_number = models.CharField(max_length=32, blank=True, default='')
    xero_online_url = models.URLField(blank=True, default='')
    xero_last_synced_at = models.DateTimeField(null=True, blank=True)
    xero_emailed_at = models.DateTimeField(null=True, blank=True, help_text='When Xero was asked to email this invoice to the customer (blank = not emailed).')
    xero_sync_error = models.TextField(blank=True, default='')
    overdue_reminder_sent = models.BooleanField(default=False)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='invoices_created')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-period_year', '-period_month', 'customer__first_name', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['customer', 'period_year', 'period_month'],
                condition=~models.Q(status='VOID'),
                name='uniq_active_invoice_per_customer_period',
            ),
            models.UniqueConstraint(
                fields=['billed_dog', 'period_year', 'period_month'],
                condition=models.Q(billed_dog__isnull=False) & ~models.Q(status='VOID'),
                name='uniq_active_invoice_per_dog_period',
            ),
        ]
        indexes = [
            models.Index(fields=['period_year', 'period_month']),
            models.Index(fields=['status']),
        ]

    @property
    def period_label(self):
        import calendar
        return f"{calendar.month_name[self.period_month]} {self.period_year}"

    @property
    def is_overdue(self):
        return (
            self.status in ('SENT', 'PART_PAID')
            and self.due_date is not None
            and self.due_date < timezone.localdate()
        )

    @property
    def billed_name(self):
        """Who this invoice is addressed to: the client, or the dog's name
        when no client is attached."""
        if self.customer is not None:
            return self.customer.first_name or self.customer.username
        if self.billed_dog is not None:
            return f"{self.billed_dog.name} (dog)"
        return f"Invoice #{self.id}"

    def __str__(self):
        return f"Invoice #{self.id} — {self.billed_name} {self.period_label} ({self.get_status_display()})"


class InvoiceLine(models.Model):
    """One line on an invoice: a dog's attended days for the period, or a
    staff-entered adjustment (one-off charge or discount)."""
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='lines')
    dog = models.ForeignKey(Dog, on_delete=models.SET_NULL, null=True, blank=True, related_name='invoice_lines')
    description = models.CharField(max_length=255)
    quantity = models.PositiveIntegerField(help_text='Number of attended days (1 for adjustments).')
    unit_price = models.DecimalField(max_digits=6, decimal_places=2)
    line_total = models.DecimalField(max_digits=8, decimal_places=2)
    attendance_dates = models.JSONField(default=list, blank=True, help_text='ISO dates the dog attended, for owner transparency.')
    # Staff-entered one-off charge/discount (negative amount = discount).
    # Preserved when a draft is regenerated from attendance data.
    is_adjustment = models.BooleanField(default=False)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f"{self.description} (invoice #{self.invoice_id})"


class PaymentRecord(models.Model):
    """A payment against an invoice — recorded by staff or imported from Xero.

    amount_paid on the invoice is always SUM(records); xero_payment_id is the
    dedupe key that stops the Xero sync importing the same payment twice.
    """
    METHOD_CHOICES = [
        ('CASH', 'Cash'),
        ('BANK_TRANSFER', 'Bank transfer'),
        ('XERO_ONLINE', 'Paid online'),
        ('OTHER', 'Other'),
    ]
    SOURCE_CHOICES = [
        ('MANUAL', 'Recorded by staff'),
        ('XERO', 'Imported from Xero'),
    ]

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name='payments')
    amount = models.DecimalField(max_digits=8, decimal_places=2)
    method = models.CharField(max_length=15, choices=METHOD_CHOICES, default='CASH')
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default='MANUAL')
    payment_date = models.DateField()
    recorded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='payments_recorded')
    xero_payment_id = models.CharField(max_length=64, blank=True, default='')
    notes = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['payment_date', 'id']
        constraints = [
            # The dedupe key promised in the docstring, enforced by the database
            # rather than by a Python `seen` set. The Xero sync runs both from a
            # */30 cron and from the staff "sync" button, so two overlapping
            # runs could otherwise import the same remote payment twice and mark
            # a part-paid invoice PAID. Blank ids (staff-recorded payments not
            # mirrored to Xero) are excluded — there can be many of those.
            models.UniqueConstraint(
                fields=['invoice', 'xero_payment_id'],
                condition=~models.Q(xero_payment_id=''),
                name='uniq_xero_payment_per_invoice',
            ),
        ]

    def __str__(self):
        return f"£{self.amount} {self.get_method_display()} on invoice #{self.invoice_id}"


class XeroConnection(models.Model):
    """Xero OAuth2 connection singleton (always pk=1), per the DaycareSettings
    pattern. Holds the rotating refresh token and tenant captured by the
    one-time superuser consent flow. Client id/secret live in env vars."""
    tenant_id = models.CharField(max_length=64, blank=True, default='')
    tenant_name = models.CharField(max_length=255, blank=True, default='')
    refresh_token = models.TextField(blank=True, default='')
    access_token = models.TextField(blank=True, default='')
    access_token_expires_at = models.DateTimeField(null=True, blank=True)
    # CSRF state for an in-flight authorize redirect. The callback arrives as a
    # bare browser GET with no session, so this token is what authenticates it.
    oauth_state = models.CharField(max_length=64, blank=True, default='')
    oauth_state_created_at = models.DateTimeField(null=True, blank=True)
    connected_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    connected_at = models.DateTimeField(null=True, blank=True)
    # The Xero contact that per-dog draft invoices are raised against when the
    # dog has no pinned contact yet: the business reassigns the draft to the
    # real customer in Xero, and the sync pins that contact to the dog.
    unassigned_contact_id = models.CharField(max_length=64, blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Xero connection'
        verbose_name_plural = 'Xero connection'

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def is_connected(self):
        return bool(self.refresh_token and self.tenant_id)

    def __str__(self):
        return f"Xero: {self.tenant_name or 'not connected'}"


class RoadworkIssue(models.Model):
    """A street works or road closure that may disrupt a pickup/drop-off route.

    Rows are mirrored from an external feed (currently DfT Street Manager, whose
    open data arrives as AWS SNS push notifications — see
    `api/roadworks.py`), but the model is deliberately source-agnostic: anything
    that can supply a location, a date range and a reference can write here.

    Coordinates are stored as WGS84 lat/lng to match the cached `Dog.latitude` /
    `Dog.longitude` the pickup map already uses. Street Manager publishes
    British National Grid, so the ingester projects on the way in.
    """

    SOURCE_CHOICES = [
        ('STREET_MANAGER', 'DfT Street Manager'),
        ('MANUAL', 'Reported by staff'),
    ]

    # Ordered worst-first; the UI shows the highest severity on a route.
    SEVERITY_HIGH = 'HIGH'
    SEVERITY_MEDIUM = 'MEDIUM'
    SEVERITY_LOW = 'LOW'
    SEVERITY_CHOICES = [
        (SEVERITY_HIGH, 'Road closed'),
        (SEVERITY_MEDIUM, 'Delays likely'),
        (SEVERITY_LOW, 'Minor works'),
    ]

    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='STREET_MANAGER')
    external_ref = models.CharField(
        max_length=100, blank=True, db_index=True,
        help_text='Permit reference from the source feed. Used to de-duplicate updates.')

    description = models.TextField(blank=True, default='')
    street = models.CharField(max_length=255, blank=True, default='')
    town = models.CharField(max_length=255, blank=True, default='')
    highway_authority = models.CharField(max_length=255, blank=True, default='')

    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)

    start_date = models.DateField()
    end_date = models.DateField()

    traffic_management = models.CharField(
        max_length=100, blank=True, default='',
        help_text="Raw traffic management type from the feed, e.g. 'road_closure'.")
    severity = models.CharField(max_length=10, choices=SEVERITY_CHOICES, default=SEVERITY_LOW)

    # Permits get cancelled and works get closed early; a soft flag keeps the
    # row (and its external_ref) so a later update for the same permit still
    # matches, rather than being re-created as a duplicate.
    is_cancelled = models.BooleanField(default=False)

    raw_payload = models.JSONField(
        null=True, blank=True,
        help_text='Last message received for this permit, kept for debugging feed changes.')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['start_date', 'street']
        constraints = [
            models.UniqueConstraint(
                fields=['source', 'external_ref'],
                condition=models.Q(external_ref__gt=''),
                name='unique_roadwork_per_source_ref',
            ),
        ]
        indexes = [
            models.Index(fields=['start_date', 'end_date']),
            models.Index(fields=['is_cancelled', 'start_date', 'end_date']),
        ]

    def __str__(self):
        where = self.street or f'{self.latitude},{self.longitude}'
        return f'{self.get_severity_display()} at {where} ({self.start_date} to {self.end_date})'

    @property
    def has_location(self) -> bool:
        return self.latitude is not None and self.longitude is not None


# =============================================================================
# INCIDENTS
# =============================================================================

class Incident(models.Model):
    """A staff-only record of something that went wrong: a scuffle, a bite, an
    injury, a dog getting loose.

    Deliberately never exposed to owners. The API viewset is staff-gated and
    nothing in the owner-facing serializers references it: these records exist
    so the team can spot patterns (which dogs keep clashing, which part of the
    site keeps causing trouble) and so there is a contemporaneous account if an
    owner, a vet or an insurer asks later. What an owner is told is a
    conversation, tracked here as ``owner_notified`` per dog rather than as
    something they can read.

    Dogs are attached through :class:`IncidentDog` so each dog carries its own
    role and injuries — in a scuffle the two dogs rarely come out of it the
    same way.
    """

    INCIDENT_TYPE_CHOICES = [
        ('SCUFFLE', 'Scuffle / fight'),
        ('BITE', 'Bite'),
        ('INJURY', 'Injury'),
        ('ILLNESS', 'Illness'),
        ('ESCAPE', 'Escape / loose dog'),
        ('PROPERTY', 'Property damage'),
        ('TRANSPORT', 'Transport / vehicle'),
        ('OTHER', 'Other'),
    ]

    # Ordered least-worst first; the app colours the badge from this.
    SEVERITY_CHOICES = [
        ('LOW', 'Minor'),
        ('MEDIUM', 'Moderate'),
        ('HIGH', 'Serious'),
        ('CRITICAL', 'Critical'),
    ]

    STATUS_CHOICES = [
        ('OPEN', 'Open'),
        # Handled, but the dogs are being watched (a wound healing, two dogs
        # kept apart for a fortnight). Still counts as open on the dashboard.
        ('MONITORING', 'Monitoring'),
        ('RESOLVED', 'Resolved'),
    ]

    title = models.CharField(max_length=200, help_text='Short summary, e.g. "Scuffle in the back paddock".')
    incident_type = models.CharField(max_length=20, choices=INCIDENT_TYPE_CHOICES, default='OTHER')
    severity = models.CharField(max_length=10, choices=SEVERITY_CHOICES, default='LOW')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='OPEN')

    # When it happened, which is not always when it was written up — staff
    # log the afternoon's scuffle on the drive home.
    occurred_at = models.DateTimeField(default=timezone.now)
    location = models.CharField(max_length=200, blank=True, default='', help_text='Where it happened — paddock, van, on a walk.')

    description = models.TextField(help_text='What happened, in the reporter\'s own words.')
    injuries = models.TextField(blank=True, default='', help_text='Injuries overall. Per-dog detail lives on IncidentDog.')
    action_taken = models.TextField(blank=True, default='', help_text='What staff did at the time — separated, first aid, sent home.')

    vet_required = models.BooleanField(default=False, help_text='A vet was involved or needs to be.')
    vet_details = models.TextField(blank=True, default='', help_text='Practice seen, treatment given, follow-up needed.')

    # Staff who were there. Kept separate from reported_by: whoever writes it
    # up is often not the only person who saw it.
    staff_present = models.ManyToManyField(
        User, blank=True, related_name='incidents_present_at',
        help_text='Staff who witnessed or dealt with the incident.')

    reported_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name='reported_incidents')
    resolved_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name='resolved_incidents')
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_notes = models.TextField(blank=True, default='', help_text='How it was closed out.')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    dogs = models.ManyToManyField(Dog, through='IncidentDog', related_name='incidents', blank=True)

    class Meta:
        ordering = ['-occurred_at', '-id']
        indexes = [
            models.Index(fields=['-occurred_at']),
            models.Index(fields=['status']),
        ]

    def __str__(self):
        return f"{self.title} ({self.get_severity_display()}, {self.occurred_at:%Y-%m-%d})"

    @property
    def is_open(self) -> bool:
        return self.status != 'RESOLVED'


class IncidentDog(models.Model):
    """One dog's involvement in an incident.

    SET_NULL is not an option here — the row means nothing without the dog —
    so a deleted dog takes its involvements with it. The incident itself
    survives, with the remaining dogs and the written account intact.
    """

    ROLE_CHOICES = [
        ('INVOLVED', 'Involved'),
        ('INSTIGATOR', 'Instigator'),
        ('INJURED', 'Injured'),
        ('PRESENT', 'Present / witness'),
    ]

    incident = models.ForeignKey(Incident, on_delete=models.CASCADE, related_name='dog_entries')
    dog = models.ForeignKey(Dog, on_delete=models.CASCADE, related_name='incident_entries')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='INVOLVED')
    injuries = models.TextField(blank=True, default='', help_text='Injuries to this dog specifically.')

    # Told separately per dog: in a scuffle one owner may need a call the same
    # afternoon while the other's dog walked away from it.
    owner_notified = models.BooleanField(default=False)
    owner_notified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ('incident', 'dog')
        ordering = ['id']

    def __str__(self):
        return f"{self.dog.name} in incident #{self.incident_id} ({self.get_role_display()})"


class IncidentMedia(models.Model):
    """A photo or video attached to an incident (a wound, the damaged gate).

    Photos and video both land here — unlike the defect reports, which are
    photo-only — because an incident is often easier to show than to describe.
    """

    MEDIA_TYPE_CHOICES = [
        ('PHOTO', 'Photo'),
        ('VIDEO', 'Video'),
    ]

    incident = models.ForeignKey(Incident, on_delete=models.CASCADE, related_name='media')
    media_type = models.CharField(max_length=10, choices=MEDIA_TYPE_CHOICES, default='PHOTO')
    # Private, with signed links that expire — see api/private_media.py.
    file = models.FileField(upload_to='incidents/', storage=signed_media_storage, max_length=150)
    thumbnail = models.ImageField(upload_to='incidents/thumbnails/', storage=signed_media_storage, max_length=150, null=True, blank=True)
    caption = models.CharField(max_length=200, blank=True, default='')
    uploaded_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='incident_media')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']
        verbose_name_plural = 'Incident media'

    def __str__(self):
        return f"{self.media_type} for incident #{self.incident_id}"


class IncidentComment(models.Model):
    """A staff follow-up on an incident ("stitches out Friday", "kept apart
    all week, no repeat")."""

    incident = models.ForeignKey(Incident, on_delete=models.CASCADE, related_name='comments')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='incident_comments')
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Comment on incident #{self.incident_id} by {self.user_id}"


# --- Staff management (HR) ---
#
# Manager-only records for running the team: employment details and pay,
# meetings and appraisals, sickness and training. Everything here is gated by
# UserProfile.can_manage_staff on the API side; an appraisal additionally
# becomes visible to its subject once shared, and staff can read their own
# training and sickness records.


class StaffHRRecord(models.Model):
    """Employment record for one staff member (one per user, created lazily).

    Holiday entitlement is tracked per calendar year and burned down by
    APPROVED DayOffRequest rows — there is no separate holiday ledger."""

    PAY_TYPE_CHOICES = [
        ('HOURLY', 'Hourly'),
        ('SALARY', 'Annual salary'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='hr_record')
    job_title = models.CharField(max_length=100, blank=True, default='')
    employment_start_date = models.DateField(null=True, blank=True)
    employment_end_date = models.DateField(null=True, blank=True, help_text='Set when the staff member leaves.')
    holiday_allowance_days = models.DecimalField(
        max_digits=4, decimal_places=1, default=28,
        help_text='Paid holiday days per calendar year (UK statutory minimum for full time is 28 including bank holidays).',
    )
    emergency_contact_name = models.CharField(max_length=100, blank=True, default='')
    emergency_contact_phone = models.CharField(max_length=30, blank=True, default='')
    emergency_contact_relationship = models.CharField(max_length=50, blank=True, default='')
    manager_notes = models.TextField(blank=True, default='', help_text='Private manager notes; never shown to the staff member.')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Staff HR record'

    def current_pay_rate(self):
        """The pay rate in force today (latest effective_from not in the future)."""
        return (
            self.user.pay_rates.filter(effective_from__lte=timezone.localdate())
            .order_by('-effective_from', '-id')
            .first()
        )

    def __str__(self):
        return f"HR record for {self.user.username}"


class StaffPayRate(models.Model):
    """One entry in a staff member's pay history; the latest effective row wins."""

    staff_member = models.ForeignKey(User, on_delete=models.CASCADE, related_name='pay_rates')
    pay_type = models.CharField(max_length=10, choices=StaffHRRecord.PAY_TYPE_CHOICES, default='HOURLY')
    rate = models.DecimalField(max_digits=9, decimal_places=2, help_text='£ per hour for HOURLY, £ per year for SALARY.')
    effective_from = models.DateField()
    note = models.CharField(max_length=200, blank=True, default='')
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='pay_rates_set')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-effective_from', '-id']
        constraints = [
            # Two rates from the same date would make "current pay" ambiguous.
            models.UniqueConstraint(fields=['staff_member', 'effective_from'], name='unique_pay_rate_per_staff_date'),
        ]

    def __str__(self):
        return f"{self.staff_member.username}: £{self.rate} ({self.get_pay_type_display()}) from {self.effective_from}"


class StaffMeeting(models.Model):
    """A scheduled staff meeting: a 1:1, team meeting, return-to-work etc.

    Managers create and edit; attendees can see meetings they are invited to
    (including agenda and, once completed, the minutes — they were there)."""

    MEETING_TYPE_CHOICES = [
        ('ONE_TO_ONE', 'One-to-one'),
        ('TEAM', 'Team meeting'),
        ('RETURN_TO_WORK', 'Return to work'),
        ('OTHER', 'Other'),
    ]
    STATUS_CHOICES = [
        ('SCHEDULED', 'Scheduled'),
        ('COMPLETED', 'Completed'),
        ('CANCELLED', 'Cancelled'),
    ]

    title = models.CharField(max_length=200)
    meeting_type = models.CharField(max_length=15, choices=MEETING_TYPE_CHOICES, default='ONE_TO_ONE')
    scheduled_for = models.DateTimeField()
    location = models.CharField(max_length=200, blank=True, default='')
    agenda = models.TextField(blank=True, default='')
    minutes = models.TextField(blank=True, default='', help_text='Notes recorded after the meeting.')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='SCHEDULED')
    attendees = models.ManyToManyField(User, related_name='staff_meetings', blank=True)
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='staff_meetings_created')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-scheduled_for']

    def __str__(self):
        return f"{self.title} ({self.scheduled_for:%Y-%m-%d %H:%M})"


class StaffAppraisal(models.Model):
    """A performance appraisal. Drafted privately by a manager, then shared
    with the staff member, who can add their comments and acknowledge it."""

    STATUS_CHOICES = [
        ('DRAFT', 'Draft'),
        ('SHARED', 'Shared with staff member'),
        ('ACKNOWLEDGED', 'Acknowledged by staff member'),
    ]

    staff_member = models.ForeignKey(User, on_delete=models.CASCADE, related_name='appraisals')
    appraiser = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='appraisals_given')
    appraisal_date = models.DateField()
    overall_rating = models.PositiveSmallIntegerField(null=True, blank=True, help_text='1 (poor) to 5 (excellent).')
    summary = models.TextField(blank=True, default='')
    strengths = models.TextField(blank=True, default='')
    areas_for_improvement = models.TextField(blank=True, default='')
    goals = models.TextField(blank=True, default='', help_text='Objectives agreed for the next period.')
    staff_comments = models.TextField(blank=True, default='', help_text='The staff member\'s own comments, added after sharing.')
    next_review_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='DRAFT')
    shared_at = models.DateTimeField(null=True, blank=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-appraisal_date', '-id']

    def __str__(self):
        return f"Appraisal for {self.staff_member.username} on {self.appraisal_date} ({self.get_status_display()})"


class SicknessAbsence(models.Model):
    """A sickness absence, recorded by a manager (unplanned, unlike a
    DayOffRequest). end_date null = still off sick."""

    staff_member = models.ForeignKey(User, on_delete=models.CASCADE, related_name='sickness_absences')
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True, help_text='Blank while the staff member is still off.')
    reason = models.CharField(max_length=300, blank=True, default='')
    notes = models.TextField(blank=True, default='', help_text='Return-to-work notes, fit note details, etc.')
    recorded_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='sickness_absences_recorded')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-start_date', '-id']
        verbose_name_plural = 'Sickness absences'

    def __str__(self):
        until = self.end_date or 'ongoing'
        return f"{self.staff_member.username} off sick {self.start_date} – {until}"


class StaffTrainingRecord(models.Model):
    """A qualification or training course (canine first aid, safeguarding,
    driving assessment...). Expiry dates surface renewals in the app."""

    staff_member = models.ForeignKey(User, on_delete=models.CASCADE, related_name='training_records')
    name = models.CharField(max_length=200, help_text='e.g. Canine First Aid')
    provider = models.CharField(max_length=200, blank=True, default='')
    completed_date = models.DateField(null=True, blank=True)
    expiry_date = models.DateField(null=True, blank=True, help_text='Blank if the qualification does not expire.')
    notes = models.CharField(max_length=300, blank=True, default='')
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='training_records_added')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-completed_date', '-id']

    @property
    def expiry_status(self):
        """VALID, EXPIRING (within 60 days), EXPIRED, or NONE (no expiry)."""
        if not self.expiry_date:
            return 'NONE'
        today = timezone.localdate()
        if self.expiry_date < today:
            return 'EXPIRED'
        if self.expiry_date <= today + timezone.timedelta(days=60):
            return 'EXPIRING'
        return 'VALID'

    def __str__(self):
        return f"{self.name} — {self.staff_member.username}"


class StaffCertification(models.Model):
    """A certification or background check held by a staff member — a DBS
    check first. Kept apart from ``StaffTrainingRecord`` because a check is
    evidence about the person rather than a course, has its own level and
    reference number, and the business expects everyone to hold one:
    ``REQUIRED_TYPES`` are flagged on the team overview while missing.

    No scan of the certificate is stored. A DBS certificate is criminal
    records data; the number, level and dates are what an employer needs to
    evidence the check, and nothing here has to be protected as a file.
    Add the next type to ``CERT_TYPES`` (and to ``REQUIRED_TYPES`` if every
    staff member must hold it)."""

    CERT_TYPES = [
        ('DBS', 'DBS check'),
    ]
    REQUIRED_TYPES = ('DBS',)
    DBS_LEVELS = [
        ('BASIC', 'Basic'),
        ('STANDARD', 'Standard'),
        ('ENHANCED', 'Enhanced'),
        ('ENHANCED_BARRED', 'Enhanced with barred list(s)'),
    ]

    staff_member = models.ForeignKey(User, on_delete=models.CASCADE, related_name='certifications')
    cert_type = models.CharField(max_length=20, choices=CERT_TYPES, default='DBS')
    level = models.CharField(max_length=20, choices=DBS_LEVELS, blank=True, default='')
    certificate_number = models.CharField(max_length=50, blank=True, default='')
    issue_date = models.DateField(null=True, blank=True)
    renewal_date = models.DateField(
        null=True, blank=True,
        help_text='When it should be rechecked. A DBS certificate never expires itself; blank if not rechecked.')
    on_update_service = models.BooleanField(
        default=False, help_text='Subscribed to the DBS Update Service, so it can be status-checked online.')
    notes = models.CharField(max_length=300, blank=True, default='')
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='certifications_added')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['cert_type', '-issue_date', '-id']

    @property
    def expiry_status(self):
        """VALID, EXPIRING (recheck within 60 days), EXPIRED, or NONE (no recheck date)."""
        if not self.renewal_date:
            return 'NONE'
        today = timezone.localdate()
        if self.renewal_date < today:
            return 'EXPIRED'
        if self.renewal_date <= today + timezone.timedelta(days=60):
            return 'EXPIRING'
        return 'VALID'

    def __str__(self):
        return f"{self.get_cert_type_display()} — {self.staff_member.username}"


# --- Staff management notifications ---

@receiver(models.signals.m2m_changed, sender=StaffMeeting.attendees.through)
def notify_meeting_attendees(sender, instance, action, pk_set, **kwargs):
    """Tell staff when they are added to a scheduled meeting. Fired from the
    m2m so it also covers attendees added to an existing meeting."""
    if action != 'post_add' or not pk_set:
        return
    if instance.status != 'SCHEDULED':
        return
    when = timezone.localtime(instance.scheduled_for).strftime('%a %d %b, %H:%M')
    title = 'Meeting scheduled'
    body = f"{instance.title} — {when}"
    if instance.location:
        body += f" at {instance.location}"
    data = {
        'type': 'staff_meeting',
        'id': str(instance.id),
        'click_action': 'FLUTTER_NOTIFICATION_CLICK',
    }
    for user in User.objects.filter(pk__in=pk_set, is_staff=True):
        if user != instance.created_by:
            send_push_notification(user, title, body, data)


# --- Safety & compliance register ---
#
# Recurring facility checks and renewals — fire alarm tests, extinguisher
# servicing, first aid kits, licence and insurance renewals. Each check type
# carries a frequency; completions are logged against it and the next due
# date is derived from the latest log. Any staff member can record a check
# (whoever does the Monday fire alarm test logs it); managing the register
# itself needs UserProfile.can_manage_compliance.


class ComplianceCheckType(models.Model):
    """One recurring check or renewal on the safety & compliance register."""

    CATEGORY_CHOICES = [
        ('FIRE', 'Fire safety'),
        ('ELECTRICAL', 'Electrical'),
        ('HEALTH_SAFETY', 'Health & safety'),
        ('HYGIENE', 'Hygiene & pest control'),
        ('DOCUMENTS', 'Licences, insurance & documents'),
        ('OTHER', 'Other'),
    ]

    FREQUENCY_CHOICES = [
        ('WEEKLY', 'Weekly'),
        ('MONTHLY', 'Monthly'),
        ('QUARTERLY', 'Quarterly'),
        ('SIX_MONTHLY', 'Every 6 months'),
        ('ANNUAL', 'Yearly'),
        ('TWO_YEARLY', 'Every 2 years'),
        ('FIVE_YEARLY', 'Every 5 years'),
        ('AD_HOC', 'As needed (no schedule)'),
    ]

    # Days per cycle; AD_HOC has no cycle and never becomes due.
    FREQUENCY_DAYS = {
        'WEEKLY': 7,
        'MONTHLY': 30,
        'QUARTERLY': 91,
        'SIX_MONTHLY': 182,
        'ANNUAL': 365,
        'TWO_YEARLY': 730,
        'FIVE_YEARLY': 1826,
    }

    name = models.CharField(max_length=200)
    category = models.CharField(max_length=15, choices=CATEGORY_CHOICES, default='OTHER')
    frequency = models.CharField(max_length=12, choices=FREQUENCY_CHOICES, default='MONTHLY')
    description = models.TextField(blank=True, default='', help_text='What the check involves / who normally does it.')
    is_active = models.BooleanField(default=True, help_text='Inactive checks keep their history but stop being due.')
    # Reminder bookkeeping (mirrors the fleet reminder flags): each is sent at
    # most once per cycle and re-armed when a new completion is logged.
    advance_notice_sent = models.BooleanField(default=False, help_text='30-day advance reminder sent for the current cycle (long-cycle checks only).')
    due_notice_sent = models.BooleanField(default=False, help_text='Due/overdue reminder sent for the current cycle.')
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='compliance_checks_created')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['category', 'name']

    @property
    def frequency_days(self):
        return self.FREQUENCY_DAYS.get(self.frequency)

    def last_log(self):
        return self.logs.order_by('-performed_on', '-id').first()

    def next_due(self, last_done=None):
        """Date the check next falls due, or None (ad hoc / never done —
        never-done scheduled checks are due immediately, reported by status())."""
        days = self.frequency_days
        if days is None:
            return None
        if last_done is None:
            log = self.last_log()
            last_done = log.performed_on if log else None
        if last_done is None:
            return None
        return last_done + timezone.timedelta(days=days)

    def due_soon_window(self):
        """Days before the due date at which the check shows amber. Long
        cycles get a month of lead time (booking engineers, renewing
        policies); short cycles a proportionate sliver."""
        days = self.frequency_days
        if days is None:
            return 0
        return 30 if days >= 90 else max(1, days // 4)

    def status(self, today=None, last_done=None):
        """NONE (ad hoc/inactive), NEVER_DONE, OVERDUE, DUE_SOON or OK."""
        if not self.is_active or self.frequency_days is None:
            return 'NONE'
        today = today or timezone.localdate()
        due = self.next_due(last_done=last_done)
        if due is None:
            return 'NEVER_DONE'
        if today > due:
            return 'OVERDUE'
        if today >= due - timezone.timedelta(days=self.due_soon_window()):
            return 'DUE_SOON'
        return 'OK'

    def __str__(self):
        return f"{self.name} ({self.get_frequency_display()})"


class ComplianceCheckLog(models.Model):
    """One completed check: who did it, when, and whether issues were found.

    Issues found here are narrative — anything needing fixing should also be
    raised as a FacilityDefect so it gets tracked to resolution."""

    RESULT_CHOICES = [
        ('PASS', 'All OK'),
        ('ISSUES', 'Issues found'),
    ]

    check_type = models.ForeignKey(ComplianceCheckType, on_delete=models.CASCADE, related_name='logs')
    performed_on = models.DateField()
    performed_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='compliance_logs')
    result = models.CharField(max_length=10, choices=RESULT_CHOICES, default='PASS')
    notes = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-performed_on', '-id']

    def __str__(self):
        return f"{self.check_type.name} on {self.performed_on} ({self.get_result_display()})"


@receiver(post_save, sender=ComplianceCheckLog)
def rearm_compliance_reminders(sender, instance, created, **kwargs):
    """A fresh completion starts a new cycle, so both reminder flags re-arm."""
    if created:
        ComplianceCheckType.objects.filter(pk=instance.check_type_id).update(
            advance_notice_sent=False, due_notice_sent=False,
        )
