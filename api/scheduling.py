"""Shared schedule projection and capacity helpers.

The staff roster, the owner calendar endpoint and capacity enforcement all
need to answer "which dogs attend on date X?". The rules mirror
``DailyDogAssignmentViewSet.unassigned_dogs``:

    attending = (dogs whose recurring schedule includes that exact date
                 + approved ADD_DAY / CHANGE-to requests for the date
                 + dogs with a non-REMOVED assignment row for the date
                 + approved boarding spanning the date)
                - approved CANCEL / CHANGE-away requests for the date
                - dogs staff explicitly REMOVED for the date

When the same (dog, date) has both approved cancellations and approved
additions, the most recently approved request wins — a dog can be taken off
a day and later added back (or added and then cancelled again); no single
request permanently vetoes the date. See ``effective_change_actions``.

Nobody attends on a CLOSED closure day.

Fortnightly schedules alternate by attendance week, anchored to the dog's
chosen first-attendance date. Week boundaries are Mondays.
"""
from collections import defaultdict
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone


def daterange(start, end):
    """Yield each date from start to end inclusive."""
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def effective_change_actions(start, end, dog_ids=None):
    """Resolve approved date-change requests into per-day overlays where the
    most recently approved request wins for each (dog, date).

    Returns ``(adds_by_date, cancels_by_date)`` — dicts of date -> set of dog
    ids. A dog appears in at most one of the two sets for a given date: in
    ``adds_by_date`` when its latest approved action for the date is an
    ADD_DAY / CHANGE-to, in ``cancels_by_date`` when it is a CANCEL /
    CHANGE-away. Recency is ``approved_at`` (falling back to ``created_at``
    for rows approved before approved_at existed), with id as tie-break.
    """
    from .models import DateChangeRequest

    qs = DateChangeRequest.objects.filter(status='APPROVED').filter(
        Q(request_type__in=('CANCEL', 'CHANGE'), original_date__range=(start, end))
        | Q(request_type__in=('ADD_DAY', 'CHANGE'), new_date__range=(start, end))
    )
    if dog_ids is not None:
        qs = qs.filter(dog_id__in=dog_ids)

    latest = {}  # (date, dog_id) -> (sort_key, is_add)
    rows = qs.values_list(
        'id', 'dog_id', 'request_type', 'original_date', 'new_date',
        'approved_at', 'created_at',
    )
    for req_id, dog_id, request_type, original_date, new_date, approved_at, created_at in rows:
        sort_key = (approved_at or created_at, req_id)
        # A CHANGE acts on two dates: a cancel of original_date plus an add of
        # new_date (never the same date — the serializer forbids it).
        actions = []
        if request_type in ('CANCEL', 'CHANGE'):
            actions.append((original_date, False))
        if request_type in ('ADD_DAY', 'CHANGE'):
            actions.append((new_date, True))
        for day, is_add in actions:
            if day is None or not (start <= day <= end):
                continue
            key = (day, dog_id)
            if key not in latest or sort_key > latest[key][0]:
                latest[key] = (sort_key, is_add)

    adds_by_date = defaultdict(set)
    cancels_by_date = defaultdict(set)
    for (day, dog_id), (_, is_add) in latest.items():
        (adds_by_date if is_add else cancels_by_date)[day].add(dog_id)
    return adds_by_date, cancels_by_date


class ScheduleIndex:
    """Bulk-loads everything needed to answer attendance and capacity
    questions for every day in [start, end] with a fixed number of queries."""

    def __init__(self, start, end):
        from .models import (
            BoardingRequest, ClosureDay, DailyDogAssignment, DaycareSettings, Dog,
        )
        self.start = start
        self.end = end

        self.closures = {
            c.date: c for c in ClosureDay.objects.filter(date__range=(start, end))
        }

        self.adds_by_date, self.cancels_by_date = effective_change_actions(start, end)

        self.weekday_dogs = defaultdict(set)
        fortnightly_by_weekday = defaultdict(list)
        dog_rows = Dog.objects.values_list(
            'id', 'daycare_days', 'schedule_type', 'fortnightly_start_date',
        )
        for dog_id, days, schedule_type, start_date in dog_rows:
            for day_number in (days or []):
                if schedule_type == 'weekly':
                    self.weekday_dogs[day_number].add(dog_id)
                elif schedule_type == 'fortnightly' and start_date:
                    fortnightly_by_weekday[day_number].append((dog_id, start_date))

        self.regular_dogs_by_date = {}
        for day in daterange(start, end):
            scheduled = set(self.weekday_dogs.get(day.isoweekday(), set()))
            for dog_id, start_date in fortnightly_by_weekday.get(day.isoweekday(), []):
                if _fortnightly_week_active(day, start_date):
                    scheduled.add(dog_id)
            self.regular_dogs_by_date[day] = scheduled

        self.active_assignments_by_date = defaultdict(set)
        self.removed_assignments_by_date = defaultdict(set)
        assignment_rows = DailyDogAssignment.objects.filter(
            date__range=(start, end),
        ).values_list('date', 'dog_id', 'status', 'booking')
        today = timezone.localdate()
        for day, dog_id, status, booking in assignment_rows:
            if status == 'REMOVED':
                self.removed_assignments_by_date[day].add(dog_id)
            else:
                # Rows materialized under the old fortnightly=weekly behavior
                # must not keep charging or showing future off-weeks. Past and
                # today's rows remain attendance records; explicit EXTRA rows
                # remain booked regardless of the recurring cycle.
                if (
                    day > today
                    and booking == DailyDogAssignment.BOOKING_REGULAR
                    and dog_id not in self.regular_dogs_by_date.get(day, set())
                ):
                    continue
                self.active_assignments_by_date[day].add(dog_id)

        self.boarding_by_date = defaultdict(set)
        self.overnight_by_date = defaultdict(set)
        boarding_rows = BoardingRequest.objects.filter(
            status='APPROVED', start_date__lte=end, end_date__gte=start,
        ).values_list('dogs__id', 'start_date', 'end_date')
        for dog_id, b_start, b_end in boarding_rows:
            if dog_id is None:
                continue
            for day in daterange(max(b_start, start), min(b_end, end)):
                self.boarding_by_date[day].add(dog_id)
            # Nights, not days: the dog sleeps over on every date of the
            # stay except the one it goes home on.
            for day in daterange(max(b_start, start), min(b_end - timedelta(days=1), end)):
                self.overnight_by_date[day].add(dog_id)

        self.default_capacity = DaycareSettings.load().default_daily_capacity or None

    def closure(self, day):
        return self.closures.get(day)

    def boarding_dog_ids(self, day):
        return self.boarding_by_date.get(day, set())

    def overnight_dog_ids(self, day):
        """Dogs sleeping at the carer's on the night of ``day``."""
        return self.overnight_by_date.get(day, set())

    def regular_dog_ids(self, day):
        """Dogs whose recurring schedule includes this exact date."""
        return self.regular_dogs_by_date.get(day, set())

    def attending_dog_ids(self, day):
        closure = self.closure(day)
        if closure and closure.closure_type == 'CLOSED':
            return set()
        attending = (
            self.regular_dog_ids(day)
            | self.adds_by_date.get(day, set())
        ) - self.cancels_by_date.get(day, set())
        attending |= self.active_assignments_by_date.get(day, set())
        attending -= self.removed_assignments_by_date.get(day, set())
        attending |= self.boarding_by_date.get(day, set())
        return attending

    def capacity_for(self, day):
        """Effective capacity as an int, or None when unlimited."""
        closure = self.closure(day)
        if closure:
            if closure.closure_type == 'CLOSED':
                return 0
            if closure.capacity_override:
                return closure.capacity_override
        return self.default_capacity

    def capacity_info(self, day):
        booked = len(self.attending_dog_ids(day))
        capacity = self.capacity_for(day)
        if capacity is None:
            return {'capacity': None, 'booked': booked, 'is_full': False, 'spots_left': None}
        return {
            'capacity': capacity,
            'booked': booked,
            'is_full': booked >= capacity,
            'spots_left': max(0, capacity - booked),
        }


def capacity_check(target_date, dog_id=None):
    """Return (fits, info): whether one more dog fits on ``target_date``.

    A dog already attending that day always fits (e.g. approving a CHANGE to a
    date the dog is already on)."""
    index = ScheduleIndex(target_date, target_date)
    info = index.capacity_info(target_date)
    if dog_id is not None and dog_id in index.attending_dog_ids(target_date):
        return True, info
    if info['capacity'] is None:
        return True, info
    return info['booked'] < info['capacity'], info


def process_waitlist_for_date(target_date):
    """Notify the longest-waiting owners when spots are free on ``target_date``.

    Called after anything that can free a spot (cancellation approved, dog
    removed from a day, closure lifted). Notified entries flip to NOTIFIED so
    they are not pinged twice; the owner still requests the day through the
    normal flow. Returns the number of entries notified.
    """
    from .models import WaitlistEntry
    from .notifications import send_push_notification

    index = ScheduleIndex(target_date, target_date)
    closure = index.closure(target_date)
    if closure and closure.closure_type == 'CLOSED':
        return 0

    attending = index.attending_dog_ids(target_date)
    info = index.capacity_info(target_date)
    if info['capacity'] is None:
        spots = None  # unlimited — notify everyone still waiting
    else:
        spots = info['spots_left']
        if spots <= 0:
            return 0

    entries = (
        WaitlistEntry.objects
        .filter(date=target_date, status='WAITING')
        .exclude(dog_id__in=attending)
        .select_related('dog', 'dog__owner', 'requested_by')
        .order_by('created_at')
    )
    if spots is not None:
        entries = entries[:spots]

    notified = 0
    for entry in entries:
        body = (
            f"A daycare spot on {target_date.strftime('%a %d %b')} has opened up. "
            f"Request the day for {entry.dog.name} in the app before it's gone!"
        )
        data = {
            'type': 'waitlist_spot',
            'date': target_date.isoformat(),
            'dog_id': str(entry.dog_id),
        }
        recipients = {entry.requested_by, entry.dog.owner}
        for user in recipients:
            if user is None:
                continue
            try:
                send_push_notification(user, 'A spot opened up!', body, data, category='bookings')
            except Exception as exc:
                print(f"Failed to send waitlist notification: {exc}")
        entry.status = 'NOTIFIED'
        entry.notified_at = timezone.now()
        entry.save(update_fields=['status', 'notified_at'])
        notified += 1
    return notified


# =============================================================================
# BOARDING → DAYCARE ATTENDANCE
# =============================================================================
#
# A boarding dog is here all week, so it is in daycare every weekday of its
# stay — arrival day and going-home day included. The dog isn't out on a
# driver's route on those days (the boarding carer already has it, and the
# transport legs in DailyDogAssignment.needs_staff_pickup / _dropoff only exist
# on the edges of the stay), so its attendance is booked under the business's
# own "P4TD" account rather than a driver.
#
# This is billing-neutral by construction: billing.attendance_for_month skips
# any (dog, date) inside an approved stay, so these rows are never charged as
# daycare on top of the boarding nights. They exist so the dog shows up on the
# day's roster, in headcount and capacity, and on the day board — instead of
# living only in the "boarding" list off to one side.
#
# The arrival day is the exception. The dog is still at home that morning, so
# somebody has to collect it (DailyDogAssignment.needs_staff_pickup says the
# same: the home → daycare leg exists on the first day of a stay). Booking it
# to the house account would hide that pickup from every driver's list, so an
# arrival that lands on a weekday is left UNASSIGNED instead and surfaces in
# ``unassigned_dogs`` for a driver to claim. Dogs whose owner normally brings
# them in (``Dog.owner_brings_default``) need no driver and go straight to the
# house account, as does a weekend arrival — daycare doesn't run then, and by
# the stay's first weekday the dog is already with the boarding carer.

# The business's own pseudo-staff account, matched case-insensitively.
HOUSE_STAFF_USERNAME = 'p4td'

# Boarding covers weekends; daycare doesn't. Mon–Fri only.
DAYCARE_WEEKDAYS = (1, 2, 3, 4, 5)


def house_staff_account():
    """The 'P4TD' pseudo-staff account, or None if it doesn't exist.

    Matched on username first, then first name, so it works whichever way the
    account was set up. Callers treat None as "leave attendance alone" rather
    than inventing an account or silently assigning a real staff member.
    """
    from django.contrib.auth.models import User

    staff = User.objects.filter(is_staff=True)
    return (
        staff.filter(username__iexact=HOUSE_STAFF_USERNAME).first()
        or staff.filter(first_name__iexact=HOUSE_STAFF_USERNAME).first()
    )


def working_staff_for_date(day):
    """Staff members due to work on ``day``, as a list of ``User`` rows.

    Someone is due in unless their weekly pattern marks that weekday as not
    available for daycare or they have an APPROVED day-off request for the
    date. The ``P4TD`` house account is never a person on shift, so it is
    left out. Inactive accounts are ignored.
    """
    from django.contrib.auth.models import User
    from .models import DayOffRequest, StaffAvailability

    off_by_pattern = set(
        StaffAvailability.objects.filter(
            day_of_week=day.isoweekday(), is_available_daycare=False,
        ).values_list('staff_member_id', flat=True)
    )
    off_by_request = set(
        DayOffRequest.objects.filter(date=day, status='APPROVED')
        .values_list('staff_member_id', flat=True)
    )
    staff = (
        User.objects.filter(is_staff=True, is_active=True)
        .exclude(username__iexact=HOUSE_STAFF_USERNAME)
        .exclude(first_name__iexact=HOUSE_STAFF_USERNAME)
        .order_by('first_name', 'username')
    )
    return [
        s for s in staff
        if s.id not in off_by_pattern and s.id not in off_by_request
    ]


def day_booking_summary(day):
    """What a staff member weighs up before approving a dog onto ``day``:
    how many dogs are already booked in (and the day's capacity) and how
    many staff are due to work it.

    Returns ``{'date', 'dogs_booked', 'capacity', 'staff_working',
    'staff_names'}``; ``capacity`` is None when unlimited.
    """
    index = ScheduleIndex(day, day)
    info = index.capacity_info(day)
    staff = working_staff_for_date(day)
    return {
        'date': day.isoformat(),
        'dogs_booked': info['booked'],
        'capacity': info['capacity'],
        'staff_working': len(staff),
        'staff_names': [s.first_name or s.username for s in staff],
    }


def overnight_boarding_dog_ids(night, dog_ids=None):
    """The dogs sleeping at the boarding carer's on the night of ``night``.

    A stay runs from the morning the dog arrives to the day it goes home, so
    it covers the nights ``start_date`` … ``end_date - 1``: the dog is in
    daycare on its last day and at home that evening. This — not "is some
    stay booked on the next day" — is what decides whether a dog travels.
    A stay that ends on Thursday and another that begins on Friday are two
    stays with a night at home between them: Thursday needs a drop-off and
    Friday a pickup. Only bookings that share a day (one ends the day the
    next begins) run on as one, and those have a stay over every night
    anyway.
    """
    from .models import BoardingRequest

    stays = BoardingRequest.objects.filter(
        status='APPROVED', start_date__lte=night, end_date__gt=night)
    if dog_ids is not None:
        stays = stays.filter(dogs__id__in=dog_ids)
    found = set(stays.values_list('dogs__id', flat=True))
    found.discard(None)
    return found if dog_ids is None else found & set(dog_ids)


def boarding_arrival_dog_ids(dog_ids, arrival_date):
    """Of ``dog_ids``, the ones whose stay genuinely begins on ``arrival_date``.

    These are the dogs still at home that morning, so a driver has to collect
    them. Two things disqualify a date:

      * it isn't a weekday — daycare doesn't run, and by the stay's first
        weekday the dog is already with the boarding carer;
      * the dog slept at the carer's the night before, under another
        approved stay (the same rule ``needs_staff_pickup`` uses, see
        :func:`overnight_boarding_dog_ids`); it isn't arriving, it is simply
        carrying on. A stay that merely *ended* the day before doesn't
        count — the dog went home that evening.
    """
    dog_ids = set(dog_ids)
    if not dog_ids or arrival_date.isoweekday() not in DAYCARE_WEEKDAYS:
        return set()
    already_here = overnight_boarding_dog_ids(arrival_date - timedelta(days=1), dog_ids)
    return dog_ids - already_here


def boarding_daycare_dates(start, end):
    """The days of a stay the dog should be booked into daycare on.

    Every date from arrival to departure inclusive that falls Mon–Fri and
    isn't a CLOSED closure day.
    """
    from .models import ClosureDay

    days = [d for d in daterange(start, end) if d.isoweekday() in DAYCARE_WEEKDAYS]
    if not days:
        return []
    closed = set(
        ClosureDay.objects
        .filter(date__in=days, closure_type='CLOSED')
        .values_list('date', flat=True)
    )
    return [d for d in days if d not in closed]


def sync_boarding_daycare_assignments(boarding_request):
    """Book an approved stay's dogs into daycare for every weekday it covers.

    Creates the missing ``DailyDogAssignment`` rows against the house account
    and moves rows that already exist (the dog's normal daycare day, with its
    normal driver) onto it too — that is what "assigned to P4TD throughout the
    stay" means for a dog whose stay overlaps its own daycare days.

    A weekday arrival is the exception: the dog is at home that morning and
    needs collecting, so the day is left UNASSIGNED (no staff member) for a
    driver to pick up from the unassigned list, and a row that already has a
    real driver on it keeps them. Dogs the owner normally brings in
    themselves are booked to the house account as usual — nobody has to
    fetch them. See the section comment above.

    Left alone:
      * REMOVED rows — staff have explicitly said the dog isn't attending.
      * rows that have moved on — anything but ASSIGNED/UNASSIGNED. This runs
        again whenever an approved stay's dates or dogs change, often while
        the stay is under way, and a dog already collected or returned that
        day must not be put back to "Assigned".
      * a boarding row somebody has since given to a real staff member. The
        stay booked it to the house account and a person moved it; that
        decision stands.
      * anything outside Mon–Fri, and CLOSED days.

    Rows are written through the queryset, never ``save()``: the post_save
    signal pushes "<dog> is now Assigned" to the owner on a status change,
    and who has the van is not their news.

    ``from_boarding`` means "the stay may take this row away again", so it is
    only put on rows that can be rebuilt: the ones created here, and a
    regular day that was already on the board (the weekday roster re-creates
    it with its usual driver when the day is next loaded). An *extra* day
    that was already there — Add Dog to Day, an approved request — is moved
    to the house account for the stay but not flagged: nothing would bring it
    back, so :func:`clear_boarding_daycare_assignments` hands it back for a
    driver instead of deleting it.

    Called from the deliberate moments — approval, and a date/dog change on an
    approved stay. The day-load path is :func:`materialize_boarding_for_date`,
    which only fills gaps so it can never undo a later manual reassignment.

    Returns the number of rows created or changed. A no-op when the stay isn't
    APPROVED, or when there is no house account to assign to.
    """
    from .models import DailyDogAssignment, Dog

    if boarding_request.status != 'APPROVED':
        return 0
    house = house_staff_account()
    if house is None:
        return 0

    dates = boarding_daycare_dates(boarding_request.start_date, boarding_request.end_date)
    if not dates:
        return 0

    dog_ids = list(boarding_request.dogs.values_list('id', flat=True))
    if not dog_ids:
        return 0

    arrival = boarding_request.start_date
    arriving = boarding_arrival_dog_ids(dog_ids, arrival)
    dogs = Dog.objects.in_bulk(dog_ids)
    brings_default = {dog_id: dog.owner_brings_default for dog_id, dog in dogs.items()}

    existing = {
        (row.dog_id, row.date): row
        for row in DailyDogAssignment.objects.filter(dog_id__in=dog_ids, date__in=dates)
    }

    def needs_collecting(dog_id, day, row):
        """True when a driver still has to fetch this dog from home that day."""
        if day != arrival or dog_id not in arriving:
            return False
        # A per-date override on an existing row beats the dog's default.
        if row is not None and row.owner_brings is not None:
            return not row.owner_brings
        return not brings_default.get(dog_id, False)

    touched = 0
    to_create = []
    for dog_id in dog_ids:
        for day in dates:
            row = existing.get((dog_id, day))
            collect = needs_collecting(dog_id, day, row)
            if row is None:
                to_create.append(DailyDogAssignment(
                    dog_id=dog_id,
                    staff_member=None if collect else house,
                    date=day,
                    status='UNASSIGNED' if collect else 'ASSIGNED',
                    from_boarding=True,
                    booking=DailyDogAssignment.booking_for(dogs[dog_id], day),
                ))
                touched += 1
                continue
            if row.status not in ('ASSIGNED', 'UNASSIGNED'):
                # REMOVED (not attending), or already collected / returned.
                continue
            if row.from_boarding and row.staff_member_id not in (None, house.id):
                # Booked by a stay, then given to a real person by hand.
                continue
            # See the docstring: only a row that can be rebuilt is flagged.
            flag = row.from_boarding or row.booking == DailyDogAssignment.BOOKING_REGULAR
            if collect:
                # Whoever already has the arrival day keeps it — that driver
                # collects the dog, and a day already waiting for one is
                # where we want it. Only the house account is stood down,
                # because it never drives.
                if row.staff_member_id != house.id:
                    continue
                # Written through the queryset rather than save(): the
                # post_save signal on a status change pushes "<dog> is now
                # Unassigned" to the owner, and who drives the van is not
                # something they should be told about. auto_now doesn't fire
                # on update(), so stamp updated_at by hand.
                DailyDogAssignment.objects.filter(pk=row.pk).update(
                    staff_member=None,
                    status='UNASSIGNED',
                    from_boarding=flag,
                    updated_at=timezone.now(),
                )
                touched += 1
                continue
            if row.staff_member_id == house.id and row.status == 'ASSIGNED' and row.from_boarding == flag:
                continue
            DailyDogAssignment.objects.filter(pk=row.pk).update(
                staff_member=house,
                status='ASSIGNED',
                from_boarding=flag,
                updated_at=timezone.now(),
            )
            touched += 1

    if to_create:
        DailyDogAssignment.objects.bulk_create(to_create, ignore_conflicts=True)
    return touched


def clear_boarding_daycare_assignments(boarding_request, dates=None):
    """Undo :func:`sync_boarding_daycare_assignments` for a stay that is no
    longer happening (cancelled, denied, re-opened, or its dates moved).

    Only rows flagged ``from_boarding`` are removed, so attendance staff
    entered by hand survives. Days still covered by another approved stay for
    the same dog are kept — back-to-back bookings shouldn't cancel each other
    out. Anything that was a normal daycare day is re-created from the weekday
    roster the next time that day is loaded.

    An extra day that was on the board before the stay was moved to the house
    account for it but never flagged (see
    :func:`sync_boarding_daycare_assignments`), so it is still here: the dog
    is still booked in, and still charged for the day now that no boarding
    night covers it. From today on it is handed back as UNASSIGNED, so it
    shows in the unassigned list for a driver — unless the owner drives both
    ways that day, when the house account is where it belongs.

    ``dates`` narrows the clear-out to specific days — used when a stay's dates
    are moved, so the days it still covers keep their attendance (and any
    picked-up/dropped-off progress on them) instead of being churned.

    Returns the number of rows deleted.
    """
    from .models import BoardingRequest, DailyDogAssignment

    if dates is None:
        dates = boarding_daycare_dates(boarding_request.start_date, boarding_request.end_date)
    dates = list(dates)
    if not dates:
        return 0
    dog_ids = list(boarding_request.dogs.values_list('id', flat=True))
    if not dog_ids:
        return 0

    still_boarding = set()
    other_stays = (
        BoardingRequest.objects
        .filter(
            status='APPROVED',
            dogs__id__in=dog_ids,
            start_date__lte=max(dates),
            end_date__gte=min(dates),
        )
        .exclude(pk=boarding_request.pk)
        .values_list('dogs__id', 'start_date', 'end_date')
    )
    for dog_id, start, end in other_stays:
        if dog_id is None:
            continue
        for day in dates:
            if start <= day <= end:
                still_boarding.add((dog_id, day))

    rows = DailyDogAssignment.objects.filter(
        dog_id__in=dog_ids, date__in=dates, from_boarding=True,
    )
    doomed = [row.id for row in rows if (row.dog_id, row.date) not in still_boarding]

    house = house_staff_account()
    if house is not None:
        kept = DailyDogAssignment.objects.filter(
            dog_id__in=dog_ids, date__in=dates, date__gte=timezone.localdate(),
            from_boarding=False, booking=DailyDogAssignment.BOOKING_EXTRA,
            staff_member=house, status='ASSIGNED',
        ).select_related('dog')
        hand_back = [
            row.id for row in kept
            if (row.dog_id, row.date) not in still_boarding
            and not (row.effective_owner_brings and row.effective_owner_collects)
        ]
        if hand_back:
            # Through the queryset: no "<dog> is now Unassigned" push.
            DailyDogAssignment.objects.filter(id__in=hand_back).update(
                staff_member=None, status='UNASSIGNED', updated_at=timezone.now())

    if not doomed:
        return 0
    deleted, _ = DailyDogAssignment.objects.filter(id__in=doomed).delete()
    return deleted


def materialize_boarding_for_date(target_date):
    """Fill in missing daycare attendance for every dog boarding on
    ``target_date``.

    The lazy counterpart to :func:`sync_boarding_daycare_assignments`, used
    when a day is loaded: it catches stays approved before this existed, and
    dogs added to a stay afterwards. Scoped to the one date and never
    re-points an existing row, so a staff member's manual reassignment for the
    day stands. Dogs arriving today that somebody has to collect are created
    UNASSIGNED rather than booked to the house account, exactly as at approval
    time.
    """
    from .models import BoardingRequest, DailyDogAssignment, Dog

    if target_date.isoweekday() not in DAYCARE_WEEKDAYS:
        return 0
    if not boarding_daycare_dates(target_date, target_date):
        return 0  # closure day
    house = house_staff_account()
    if house is None:
        return 0

    dog_ids = set(
        BoardingRequest.objects
        .filter(status='APPROVED', start_date__lte=target_date, end_date__gte=target_date)
        .values_list('dogs__id', flat=True)
    )
    dog_ids.discard(None)
    if not dog_ids:
        return 0

    already = set(
        DailyDogAssignment.objects
        .filter(date=target_date, dog_id__in=dog_ids)
        .values_list('dog_id', flat=True)
    )
    missing = dog_ids - already
    if not missing:
        return 0

    arriving = boarding_arrival_dog_ids(missing, target_date)
    dogs = Dog.objects.in_bulk(missing)
    to_create = []
    for dog_id, dog in dogs.items():
        collect = dog_id in arriving and not dog.owner_brings_default
        to_create.append(DailyDogAssignment(
            dog_id=dog_id,
            staff_member=None if collect else house,
            date=target_date,
            status='UNASSIGNED' if collect else 'ASSIGNED',
            from_boarding=True,
            booking=DailyDogAssignment.booking_for(dog, target_date),
        ))
    if not to_create:
        return 0
    DailyDogAssignment.objects.bulk_create(to_create, ignore_conflicts=True)
    return len(to_create)


WEEKDAY_ORDER = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']


def release_dropped_weekdays(dog, weekdays, *, actor=None):
    """A dog stopped coming on ``weekdays``: take it off the weekly roster for
    them and off every future regular day already booked from that roster.

    Called when a dog's regular days change (``DogViewSet.perform_update`` and
    an approved owner profile-change request) and by the
    ``release_stale_roster_days`` command that repairs days booked before this
    existed. ``_materialize_roster_for_date`` creates a ``DailyDogAssignment``
    the first time anyone looks at a date, so a Friday dog moved to Mondays
    on a Tuesday still had next Friday's row — the profile said Monday while
    the staff dashboard still had it booked in on Friday, and billing charges
    booked days whether or not the dog turns up.

    A day is either one of the dog's regular days or an extra day
    (``DailyDogAssignment.booking``), and only regular days go: strictly
    future (today's board is operational — Remove takes a dog off it), not
    yet started (``ASSIGNED``/``UNASSIGNED``), not booked from a boarding
    stay, and not an approved ADD_DAY/CHANGE onto that date. Giving a
    regular day a driver, moving it or routing it leaves it a regular day,
    so it goes too: Bonnie, moved from Mondays to Fridays, used to keep every
    Monday someone had already assigned a driver for.

    Returns the dates released, oldest first, after logging them on the dog's
    trail under ``SCHEDULE``.
    """
    from .dog_changes import log_change
    from .models import DailyDogAssignment, DogWeekdayPickup

    weekdays = {int(d) for d in weekdays}
    if not weekdays:
        return []
    DogWeekdayPickup.objects.filter(dog=dog, weekday__in=weekdays).delete()

    today = timezone.localdate()
    candidates = list(
        DailyDogAssignment.objects.filter(
            dog=dog,
            date__gt=today,
            date__iso_week_day__in=weekdays,
            booking=DailyDogAssignment.BOOKING_REGULAR,
            from_boarding=False,
            status__in=('ASSIGNED', 'UNASSIGNED'),
        ).order_by('date')
    )
    if not candidates:
        return []

    adds_by_date, _ = effective_change_actions(
        candidates[0].date, candidates[-1].date, dog_ids=[dog.id],
    )
    released = [
        row for row in candidates
        if dog.id not in adds_by_date.get(row.date, set())
    ]
    if not released:
        return []

    DailyDogAssignment.objects.filter(pk__in=[row.pk for row in released]).delete()
    dates = [row.date for row in released]
    day_names = sorted({d.strftime('%A') for d in dates}, key=lambda n: WEEKDAY_ORDER.index(n))
    listed = ', '.join(d.strftime('%d/%m/%Y') for d in dates)
    log_change(
        dog,
        category='SCHEDULE',
        action='DELETED',
        actor=actor,
        summary=(
            f"Took {dog.name} off {' and '.join(day_names)} "
            f"(no longer a regular day): {listed}"
        ),
    )
    return dates


def release_unscheduled_regular_assignments(dog, *, actor=None):
    """Remove future regular rows outside a changed recurring schedule.

    In particular, changing a fortnightly anchor can turn already materialized
    future rows into off-weeks while leaving the dog's weekdays unchanged.
    Explicit extra days and boarding rows keep their own booking records.
    """
    from .dog_changes import log_change
    from .models import DailyDogAssignment

    today = timezone.localdate()
    candidates = list(
        DailyDogAssignment.objects.filter(
            dog=dog,
            date__gt=today,
            booking=DailyDogAssignment.BOOKING_REGULAR,
            from_boarding=False,
            status__in=('ASSIGNED', 'UNASSIGNED'),
        ).order_by('date')
    )
    if not candidates:
        return []

    adds_by_date, _ = effective_change_actions(
        candidates[0].date, candidates[-1].date, dog_ids=[dog.id],
    )
    released = [
        row for row in candidates
        if not is_regular_day(dog, row.date)
        and dog.id not in adds_by_date.get(row.date, set())
    ]
    if not released:
        return []

    DailyDogAssignment.objects.filter(pk__in=[row.pk for row in released]).delete()
    dates = [row.date for row in released]
    listed = ', '.join(d.strftime('%d/%m/%Y') for d in dates)
    log_change(
        dog,
        category='SCHEDULE',
        action='DELETED',
        actor=actor,
        summary=f"Removed {dog.name} from off-weeks in the recurring schedule: {listed}",
    )
    return dates



# =============================================================================
# THE DAY'S CHANGES — what differs from a dog's routine
# =============================================================================
#
# Staff work from routine ("Bella is Mondays and Wednesdays"), and the mistakes
# happen on the exceptions: the Wednesday she is cancelled, the Friday she is
# added, the day her owner drops her off instead of the van collecting her.
# ``day_changes`` compares one date with what each dog normally does on that
# weekday and returns only the differences. It is the single source for the
# card badges, the "not today" cards on a driver's list, the dashboard's
# Changes section, the 18:00 summary push and the late-change push — put the
# next kind of change here, not beside it.

# The evening summary (``send_tomorrow_changes``) goes out at this hour. A
# change to a day made after the summary for it was sent — or on the day
# itself — is "late": nobody has been told, so it gets its own push and the
# dashboard asks the driver it affects to confirm it.
CHANGES_SUMMARY_HOUR = 18

CHANGE_EXTRA = 'EXTRA'
CHANGE_CANCELLED = 'CANCELLED'
CHANGE_TRANSPORT = 'TRANSPORT'
CHANGE_BOARDING_START = 'BOARDING_START'
CHANGE_BOARDING = 'BOARDING'
CHANGE_BOARDING_END = 'BOARDING_END'

# Display order: the ones that put a dog on or take it off a run first.
CHANGE_KIND_ORDER = (
    CHANGE_CANCELLED, CHANGE_EXTRA, CHANGE_TRANSPORT,
    CHANGE_BOARDING_START, CHANGE_BOARDING, CHANGE_BOARDING_END,
)


def changes_cutoff(day):
    """The moment the evening summary for ``day`` went out (18:00 the day
    before, local time). A change made after it is late."""
    from datetime import datetime, time

    eve = day - timedelta(days=1)
    return timezone.make_aware(datetime.combine(eve, time(CHANGES_SUMMARY_HOUR)))


def is_late_change_day(day, now=None):
    """True when a change to ``day`` made now would miss the evening summary:
    the day is today, or it is tomorrow and the summary has already gone."""
    now = now or timezone.now()
    today = timezone.localdate(now)
    if day == today:
        return True
    return day == today + timedelta(days=1) and now >= changes_cutoff(day)


def _fortnightly_week_active(day, start_date):
    """Whether ``day`` falls in the anchored week or every other week after."""
    if start_date is None:
        return False
    day_week = day - timedelta(days=day.weekday())
    start_week = start_date - timedelta(days=start_date.weekday())
    weeks = (day_week - start_week).days // 7
    return weeks >= 0 and weeks % 2 == 0


def is_regular_day(dog, day):
    """Whether the dog's routine includes a date (not merely its weekday)."""
    weekday = day.isoweekday() if hasattr(day, 'isoweekday') else int(day)
    if dog.schedule_type == 'ad_hoc' or weekday not in (dog.daycare_days or []):
        return False
    if dog.schedule_type == 'fortnightly':
        if hasattr(day, 'isoweekday'):
            return _fortnightly_week_active(day, dog.fortnightly_start_date)
        # Compatibility for older callers that only know the weekday; all
        # attendance projections pass a date and therefore use the anchor.
        return dog.fortnightly_start_date is not None
    return True


def _staff_label(user):
    if user is None:
        return None
    return user.first_name or user.username


def day_changes(day):
    """Every way ``day`` differs from the dogs' routine, as a list of dicts.

    One entry per (dog, kind):

    * ``EXTRA`` — the dog is in, but the date isn't in its recurring
      schedule (an approved extra day, the new date of a move, a dog staff put
      on by hand, any ad-hoc dog's day).
    * ``CANCELLED`` — a regular attendance day the dog isn't coming (an
      approved cancellation, the old date of a move, or staff removed it).
      Fortnightly schedules use their anchored attendance weeks, so off-weeks
      are not treated as cancellations.
    * ``TRANSPORT`` — a per-day override says the owner brings or collects
      when they normally don't, or the other way round, or the dog is
      collected from / taken home to one of its alternative addresses
      (``DogAddress``) instead of its own.
    * ``BOARDING_START`` / ``BOARDING_END`` — a stay begins or ends today.
    * ``BOARDING`` — mid-stay on one of the dog's regular days: it is in, but
      with the boarding carer rather than on its usual driver's run.

    Each entry names the staff member the dog normally rides with that weekday
    (``usual_staff_*``, from ``DogWeekdayPickup``) and the one it is with today
    (``staff_*``), plus who made the change and when, where that is known.
    Nothing is reported for a CLOSED day — everyone is off, and the closure is
    already the news.
    """
    from .models import (
        DailyDogAssignment, DateChangeRequest, Dog, DogChangeLog, DogWeekdayPickup,
    )

    index = ScheduleIndex(day - timedelta(days=1), day + timedelta(days=1))
    closure = index.closure(day)
    if closure and closure.closure_type == 'CLOSED':
        return []

    weekday = day.isoweekday()
    adds = index.adds_by_date.get(day, set())
    cancels = index.cancels_by_date.get(day, set())
    removed = index.removed_assignments_by_date.get(day, set())
    active = index.active_assignments_by_date.get(day, set())
    boarding = index.boarding_dog_ids(day)
    # Whether the dog slept here last night / sleeps here tonight — a stay
    # that ended yesterday or starts tomorrow is a different stay.
    boarding_before = index.overnight_dog_ids(day - timedelta(days=1))
    boarding_after = index.overnight_dog_ids(day)

    rows = {
        row.dog_id: row
        for row in DailyDogAssignment.objects.filter(date=day).select_related(
            'staff_member', 'pickup_address', 'dropoff_address')
    }
    usual = {
        entry.dog_id: entry.staff_member
        for entry in DogWeekdayPickup.objects.filter(weekday=weekday).select_related('staff_member')
    }

    # Candidates: anything that could possibly differ. Regular dogs are only
    # interesting when cancelled, removed, boarding or carrying an override.
    candidate_ids = adds | cancels | removed | active | boarding
    dogs = {d.id: d for d in Dog.objects.filter(id__in=candidate_ids)}

    found = []  # (dog, kind, detail, source)
    for dog_id, dog in dogs.items():
        regular = is_regular_day(dog, day)
        row = rows.get(dog_id)
        is_boarding = dog_id in boarding
        attending = (
            ((regular and dog_id not in cancels) or dog_id in adds or dog_id in active)
            and dog_id not in removed
        ) or is_boarding

        if is_boarding:
            if dog_id not in boarding_before:
                found.append((dog, CHANGE_BOARDING_START, 'Boarding starts', 'boarding'))
            elif dog_id not in boarding_after:
                found.append((dog, CHANGE_BOARDING_END, 'Boarding ends — goes home', 'boarding'))
            elif regular:
                found.append((dog, CHANGE_BOARDING, 'Boarding — not on the usual run', 'boarding'))
        elif attending and not regular:
            found.append((dog, CHANGE_EXTRA, 'Extra day', 'request' if dog_id in adds else 'log'))
        elif not attending and regular:
            if dog_id in removed:
                found.append((dog, CHANGE_CANCELLED, 'Taken off today by staff', 'log'))
            else:
                found.append((dog, CHANGE_CANCELLED, 'Cancelled', 'request'))

        if attending and row is not None and row.status != 'REMOVED':
            transport = []
            if row.owner_brings is not None and row.owner_brings != dog.owner_brings_default:
                transport.append('owner brings' if row.owner_brings else 'staff collect from home')
            if row.owner_collects is not None and row.owner_collects != dog.owner_collects_default:
                transport.append('owner collects' if row.owner_collects else 'staff take home')
            transport.extend(_address_change_bits(row))
            if transport:
                detail = ', '.join(transport)
                found.append((dog, CHANGE_TRANSPORT, detail[0].upper() + detail[1:], 'log'))

    if not found:
        return []

    # Who made each change and when. Approved requests carry it; staff
    # removals, hand-adds and transport overrides are found on the SCHEDULE
    # log, whose summaries name the date the way _uk writes it.
    request_ids = {dog.id for dog, _, _, source in found if source == 'request'}
    latest_request = {}
    if request_ids:
        qs = (
            DateChangeRequest.objects
            .filter(status='APPROVED', dog_id__in=request_ids)
            .filter(Q(original_date=day) | Q(new_date=day))
            .select_related('approved_by')
        )
        for req in qs:
            key = (req.approved_at or req.created_at, req.id)
            if req.dog_id not in latest_request or key > latest_request[req.dog_id][0]:
                latest_request[req.dog_id] = (key, req)

    label = day.strftime('%d/%m/%Y')
    log_ids = {dog.id for dog, _, _, source in found if source == 'log'}
    latest_log = {}
    if log_ids:
        entries = (
            DogChangeLog.objects
            .filter(category='SCHEDULE', dog_id__in=log_ids, summary__contains=label)
            .order_by('created_at')
        )
        for entry in entries:
            if 'transport' in entry.summary.lower():
                latest_log[(entry.dog_id, CHANGE_TRANSPORT)] = entry
            else:
                latest_log[(entry.dog_id, 'other')] = entry

    changes = []
    for dog, kind, detail, source in found:
        changed_by = changed_at = None
        if source == 'request' and dog.id in latest_request:
            req = latest_request[dog.id][1]
            changed_by = _staff_label(req.approved_by)
            changed_at = req.approved_at or req.created_at
            if req.request_type == 'CHANGE':
                if req.original_date == day:
                    detail = f"Moved to {req.new_date.strftime('%a %d %b')}"
                else:
                    detail = f"Moved from {req.original_date.strftime('%a %d %b')}"
            elif kind == CHANGE_EXTRA:
                detail = 'Extra day'
            elif kind == CHANGE_CANCELLED:
                detail = 'Day cancelled'
        elif source == 'log':
            entry = latest_log.get((dog.id, CHANGE_TRANSPORT if kind == CHANGE_TRANSPORT else 'other'))
            if entry is not None:
                changed_by = entry.actor_name or None
                changed_at = entry.created_at
            elif kind == CHANGE_EXTRA:
                detail = 'Extra day'
        row = rows.get(dog.id)
        today_staff = (
            row.staff_member
            if row is not None and row.status not in ('REMOVED', 'UNASSIGNED') else None
        )
        usual_staff = usual.get(dog.id) if is_regular_day(dog, day) else None
        changes.append({
            'dog_id': dog.id,
            'dog_name': dog.name,
            'kind': kind,
            'detail': detail,
            'usual_staff_id': usual_staff.id if usual_staff else None,
            'usual_staff_name': _staff_label(usual_staff),
            'staff_id': today_staff.id if today_staff else None,
            'staff_name': _staff_label(today_staff),
            'changed_by_name': changed_by,
            'changed_at': changed_at,
        })

    changes.sort(key=lambda c: (CHANGE_KIND_ORDER.index(c['kind']), c['dog_name'].lower()))
    return changes


def _address_change_bits(row):
    """How a day's alternative addresses read in a TRANSPORT change: one
    phrase when both legs use the same one, else one per leg."""
    pickup, dropoff = row.pickup_address, row.dropoff_address
    if pickup is not None and pickup == dropoff:
        return [f'at {pickup.display_name} all day']
    bits = []
    if pickup is not None:
        bits.append(f'pick up from {pickup.display_name}')
    if dropoff is not None:
        bits.append(f'drop off at {dropoff.display_name}')
    return bits


def change_involves(change, user_id):
    """The change is on this staff member's run: the dog normally rides with
    them on this weekday, or rides with them today."""
    return user_id is not None and user_id in (change['usual_staff_id'], change['staff_id'])


def change_short_text(change):
    """'−Bella (cancelled)' — one change as it reads in a push body."""
    kind = change['kind']
    name = change['dog_name']
    if kind == CHANGE_CANCELLED:
        return f'−{name} ({change["detail"].lower()})'
    if kind == CHANGE_EXTRA:
        with_whom = f', with {change["staff_name"]}' if change['staff_name'] else ', no driver yet'
        return f'+{name} ({change["detail"].lower()}{with_whom})'
    if kind == CHANGE_TRANSPORT:
        return f'{name}: {change["detail"].lower()}'
    return f'{name}: {change["detail"].lower()}'
