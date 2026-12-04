import firebase_admin
from firebase_admin import credentials, messaging
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from .models import DeviceToken

logger = logging.getLogger(__name__)

_firebase_app = None

# Push dispatch used to spawn one unbounded daemon thread per recipient. A
# traffic alert to a 30-dog route, or send_all over a month of invoices, fanned
# out that many threads *and* that many Postgres connections at once, against a
# 2-worker/2-thread web tier and a default max_connections of 100. A small fixed
# pool bounds both; FCM calls are I/O-bound so four is plenty, and work queues
# rather than being dropped.
_push_executor = None
_push_executor_lock = None


def _executor():
    """Lazily-created shared thread pool for FCM dispatch."""
    global _push_executor, _push_executor_lock
    import threading
    if _push_executor_lock is None:
        _push_executor_lock = threading.Lock()
    if _push_executor is None:
        from concurrent.futures import ThreadPoolExecutor
        with _push_executor_lock:
            if _push_executor is None:
                _push_executor = ThreadPoolExecutor(
                    max_workers=4, thread_name_prefix='push')
    return _push_executor


def wait_for_pushes():
    """Block until every queued push has been handed to FCM.

    The web tier never needs this: the process outlives the pool. A management
    command does not — its main thread returns straight after queueing, Python
    starts shutting down, and the pool thread's ``messaging.send_each`` (which
    starts a thread pool of its own) then fails with "cannot schedule new
    futures after interpreter shutdown". Every cron push was lost that way.
    ``PushCommand`` calls this when a command finishes.
    """
    global _push_executor
    if _push_executor is None:
        return
    executor, _push_executor = _push_executor, None
    executor.shutdown(wait=True)


class PushOutcome:
    """What happened to the pushes sent inside one ``tracked_pushes()`` block.

    ``delivered`` counts recipients FCM accepted at least one message for;
    ``failed`` counts recipients with devices where nothing got through
    (FCM unreachable, credentials refused). A recipient with no device, or
    one whose preferences or day off skipped the push, is neither.
    """

    def __init__(self):
        self.delivered = 0
        self.failed = 0

    @property
    def demonstrably_failed(self):
        """Somebody should have been reached and nobody was."""
        return self.failed > 0 and self.delivered == 0


_tracking = None


def _tracker():
    global _tracking
    import threading
    if _tracking is None:
        _tracking = threading.local()
    return getattr(_tracking, 'outcome', None)


class tracked_pushes:
    """Send pushes inline and say how they went.

    The web tier queues a push and moves on. A cron command that marks a
    reminder "sent" needs to know whether it was: inside this block
    ``send_push_notification`` talks to FCM on the calling thread and records
    the result on the ``PushOutcome`` the block yields. Blocks do not nest
    usefully — the inner one wins until it exits.
    """

    def __enter__(self):
        _tracker()  # make sure the thread-local exists
        self._previous = getattr(_tracking, 'outcome', None)
        self.outcome = PushOutcome()
        _tracking.outcome = self.outcome
        return self.outcome

    def __exit__(self, *exc):
        _tracking.outcome = self._previous
        return False


def push_available():
    """Whether pushes can be sent at all (the Firebase credential loads)."""
    return initialize_firebase()


def initialize_firebase():
    global _firebase_app
    if _firebase_app:
        return True

    # Path to your service account key file
    cred_path = os.environ.get('FIREBASE_SERVICE_ACCOUNT_KEY')
    if not cred_path or not os.path.exists(cred_path):
        logger.warning("Firebase service account key not found. Push notifications will be disabled.")
        return False

    try:
        cred = credentials.Certificate(cred_path)
        _firebase_app = firebase_admin.initialize_app(cred)
        return True
    except Exception as e:
        logger.error(f"Error initializing Firebase Admin: {e}", exc_info=True)
        return False


def _is_staff_working_today(user):
    """Check if a staff member is working today based on availability and day-off requests."""
    from .models import StaffAvailability, DayOffRequest

    today = datetime.now(ZoneInfo('Europe/London')).date()
    dow = today.isoweekday()  # 1=Monday ... 7=Sunday

    # Check weekly availability (default to available if no record exists)
    try:
        avail = StaffAvailability.objects.get(staff_member=user, day_of_week=dow)
        if not avail.is_available:
            return False
    except StaffAvailability.DoesNotExist:
        pass

    # Check approved day-off requests
    if DayOffRequest.objects.filter(staff_member=user, date=today, status='APPROVED').exists():
        return False

    return True


def public_display_name(user):
    """The name one client may see for another (or for a staff member).

    Usernames are email addresses (the app signs people up that way), so the
    old ``first_name or username`` fallback put a client's email in front of
    every other client the moment their first name was blank. First names are
    all clients see of each other; anything else gets a neutral label.
    """
    if user is None:
        return 'Dog owner'
    first = (user.first_name or '').strip()
    if first:
        return first
    return 'Paws 4 Thought team' if user.is_staff else 'Dog owner'


def _user_has_preference(user, category):
    """Check whether the user has the given notification category enabled.

    category must be one of: 'feed', 'traffic', 'bookings', 'dog_updates',
    'messages', 'schedule' (staff: changes to the day's routine).
    Returns True when no profile exists (default to sending).
    """
    if category is None:
        return True
    try:
        profile = user.profile
        field = f'notify_{category}'
        return getattr(profile, field, True)
    except Exception:
        return True


def send_push_notification(user, title, body, data=None, category=None,
                           ignore_working_hours=False):
    """Sends a push notification to all devices registered for a specific user.

    If *category* is supplied the user's notification preferences are checked
    first.  When the preference is disabled the notification is silently
    skipped.

    Staff members are skipped on days they are not working (per their weekly
    availability or approved day-off requests), unless *ignore_working_hours*
    is set — used for business-owner oversight alerts, which should arrive
    even on the recipient's day off.
    """
    if not _user_has_preference(user, category):
        return

    if user.is_staff and not ignore_working_hours and not _is_staff_working_today(user):
        return

    if not initialize_firebase():
        return

    def _dispatch():
        # Runs on a pool thread, which gets its own DB connection. Django only
        # closes connections at the end of a *request*, so without the finally
        # below every notification would leak one until Postgres hits
        # max_connections.
        from django.db import connection as _db_connection
        try:
            _dispatch_inner()
        finally:
            _db_connection.close()

    def _dispatch_inner():
        """Returns 'sent', 'failed' or 'no_tokens' (see ``PushOutcome``)."""
        tokens = list(DeviceToken.objects.filter(user=user).values_list('token', flat=True))
        if not tokens:
            return 'no_tokens'

        # Send to all tokens in a single batched call using the firebase-admin
        # batch API. send_each preserves input order, so responses line up with
        # the messages (and therefore the tokens) by index.
        messages = [
            messaging.Message(
                notification=messaging.Notification(
                    title=title,
                    body=body,
                ),
                data=data or {},
                token=token,
            )
            for token in tokens
        ]

        try:
            batch_response = messaging.send_each(messages)
        except Exception as e:
            logger.error(f"Failed to send push notifications: {e}", exc_info=True)
            return 'failed'

        success_count = 0
        failure_count = 0
        stale_count = 0
        for token, response in zip(tokens, batch_response.responses):
            if response.success:
                success_count += 1
                continue

            failure_count += 1
            exception = response.exception
            if isinstance(exception, (messaging.UnregisteredError, messaging.SenderIdMismatchError)):
                # Token is invalid or registered to a different sender - clean it up
                stale_count += 1
                DeviceToken.objects.filter(token=token).delete()
                logger.warning(f"Removed stale token {token[:10]}...")
            else:
                logger.error(f"Failed to send to token {token[:10]}...: {exception}")

        logger.info(f"Successfully sent {success_count} messages; failed {failure_count} messages.")
        if success_count:
            return 'sent'
        # Only stale devices: nobody to reach, which is not a failed send.
        return 'no_tokens' if stale_count == failure_count else 'failed'

    # A cron command inside tracked_pushes(): send now, on this thread, and
    # record how it went so the command can tell "sent" from "FCM refused it".
    outcome = _tracker()
    if outcome is not None:
        try:
            result = _dispatch_inner()
        except Exception:
            logger.exception('Push dispatch failed')
            result = 'failed'
        if result == 'sent':
            outcome.delivered += 1
        elif result == 'failed':
            outcome.failed += 1
        return

    # Get the Firebase network I/O off the request/transaction path: run after
    # the surrounding DB transaction commits AND on a background worker, so a
    # slow FCM endpoint cannot stall the gunicorn worker. When there is no
    # active transaction, on_commit runs the callback immediately, which is fine.
    from django.db import transaction
    transaction.on_commit(lambda: _executor().submit(_dispatch))

def send_traffic_alert(alert_type, date, staff_member, detail='', dog_ids=None):
    """
    Send a traffic delay notification to owners whose dogs are assigned
    to the given staff member on the given date (i.e. on their route).
    alert_type: 'pickup' or 'dropoff'
    detail: optional extra context from the staff member
    dog_ids: optional list of dog IDs to limit notifications to
    """
    from .models import DailyDogAssignment
    from django.contrib.auth.models import User

    assignments = DailyDogAssignment.objects.filter(
        date=date, staff_member=staff_member
    ).exclude(status__in=['REMOVED', 'UNASSIGNED']).select_related('dog__owner').prefetch_related('dog__additional_owners')

    if dog_ids:
        # An explicit selection from the app is authoritative: notify exactly
        # these dogs regardless of pickup/dropoff status (the app already
        # excluded the dogs that are done).
        assignments = assignments.filter(dog_id__in=dog_ids)
    else:
        # Default: only owners whose dogs are still awaiting the relevant
        # action (pickup → not yet picked up, dropoff → not yet dropped home).
        relevant_statuses = ['ASSIGNED'] if alert_type == 'pickup' else ['PICKED_UP']
        assignments = assignments.filter(status__in=relevant_statuses)

    # Skip dogs with no staff leg to be delayed: the owner is handling this
    # leg, or the dog is mid-boarding (only travels home→staff on the first
    # day of the stay and staff→home on the last).
    owner_ids = set()
    for assignment in assignments:
        if alert_type == 'pickup' and not assignment.needs_staff_pickup:
            continue
        if alert_type == 'dropoff' and not assignment.needs_staff_dropoff:
            continue
        owner_ids.add(assignment.dog.owner_id)
        for additional_owner in assignment.dog.additional_owners.all():
            owner_ids.add(additional_owner.id)

    # Oversight copy to the business owner (profiles flagged
    # receives_business_alerts): who pressed the button, which leg, how many
    # owners it reached. Sent even when nothing reached an owner — the boss
    # still wants to know the button was pressed — and past the working-day
    # filter, so a day off doesn't swallow it.
    staff_name = staff_member.first_name or staff_member.username
    leg = 'pickup' if alert_type == 'pickup' else 'drop-off'
    if owner_ids:
        count = len(owner_ids)
        boss_body = (
            f"{staff_name} sent a {leg} traffic delay alert to "
            f"{count} owner{'s' if count != 1 else ''} on their route."
        )
    else:
        boss_body = (
            f"{staff_name} pressed the {leg} traffic alert button, "
            f"but no owners needed notifying."
        )
    if detail:
        boss_body += f"\n\nDetail: {detail}"
    send_staff_notification(
        "Traffic alert sent",
        boss_body,
        {
            'type': 'traffic_alert_sent',
            'alert_type': alert_type,
            'click_action': 'FLUTTER_NOTIFICATION_CLICK',
        },
        permission='receives_business_alerts',
        exclude_user=staff_member,
        ignore_working_hours=True,
    )

    if not owner_ids:
        return

    if alert_type == 'pickup':
        title = "Traffic Update"
        body = (
            "There is high traffic in your area so your dog's pickup might be "
            "a little later than usual, but still within the 08:00–10:00 window."
        )
    else:
        title = "Traffic Update"
        body = (
            "There is high traffic in your area so your dog's drop-off might be "
            "a little later than usual, but still within the 15:00–17:00 window."
        )

    if detail:
        body += f"\n\nDetail: {detail}"

    data = {
        'type': 'traffic_alert',
        'alert_type': alert_type,
        'click_action': 'FLUTTER_NOTIFICATION_CLICK',
    }

    owners = User.objects.filter(id__in=owner_ids)
    for owner in owners:
        send_push_notification(owner, title, body, data, category='traffic')


def notify_post_comment(comment, post):
    """
    Notify relevant users when someone comments on a GroupMedia post.
    - The staff member who uploaded the post gets notified of every new comment.
    - Any user who has previously commented on the same post gets notified
      of new replies (thread subscription).
    - Any user who has reacted to the post gets notified.
    The commenter themselves is excluded from all notifications.
    """
    from .models import Comment, MediaReaction
    from django.contrib.auth.models import User

    commenter = comment.user
    commenter_name = public_display_name(commenter)
    post_label = post.caption[:50] if post.caption else f"{post.media_type.lower()} post"

    # Collect user IDs to notify (avoid duplicates)
    users_to_notify = set()

    # 1. Notify the post uploader (staff member) if they are not the commenter
    if post.uploaded_by_id != commenter.id:
        users_to_notify.add(post.uploaded_by_id)

    # 2. Notify all previous commenters on this post (thread subscription)
    previous_commenter_ids = (
        Comment.objects.filter(group_media=post)
        .exclude(user=commenter)
        .values_list('user_id', flat=True)
        .distinct()
    )
    users_to_notify.update(previous_commenter_ids)

    # 3. Notify users who have reacted to this post
    reactor_ids = (
        MediaReaction.objects.filter(media=post)
        .exclude(user=commenter)
        .values_list('user_id', flat=True)
        .distinct()
    )
    users_to_notify.update(reactor_ids)

    if not users_to_notify:
        return

    data = {
        'type': 'post_comment',
        'post_id': str(post.id),
        'comment_id': str(comment.id),
        'click_action': 'FLUTTER_NOTIFICATION_CLICK',
    }

    users = User.objects.filter(id__in=users_to_notify)
    for user in users:
        # Tailor the message depending on whether they are the post owner or a fellow commenter
        if user.id == post.uploaded_by_id:
            title = "New Comment on Your Post"
            body = f"{commenter_name} commented on your {post_label}."
        else:
            title = "New Reply"
            body = f"{commenter_name} also replied to a post you commented on."
        send_push_notification(user, title, body, data, category='feed')


def _dog_household(dog):
    """Everyone who should hear about a dog: the owner plus co-owners."""
    people = []
    if dog.owner_id:
        people.append(dog.owner)
    people.extend(dog.additional_owners.all())
    return people


def notify_dog_status(assignment, previous_status):
    """Tell the household when their dog is collected or back home.

    Fires when a driver moves a day's assignment to PICKED_UP or DROPPED_OFF.
    The wording follows who does the transport for that day: when the owner
    brings the dog in, PICKED_UP means "arrived at daycare" rather than
    "collected"; when the owner collects, DROPPED_OFF is their own hand-over
    and nothing is sent. Governed by the 'dog_updates' preference, which the
    app has offered ("Picked up, at daycare, dropped off") since before the
    server sent anything for it. Tapping opens the dog in the app.
    """
    new_status = assignment.status
    if new_status == previous_status or new_status not in ('PICKED_UP', 'DROPPED_OFF'):
        return
    dog = assignment.dog
    owner_brings = assignment.owner_brings if assignment.owner_brings is not None else dog.owner_brings_default
    owner_collects = assignment.owner_collects if assignment.owner_collects is not None else dog.owner_collects_default

    if new_status == 'PICKED_UP':
        if owner_brings:
            title = f"{dog.name} has arrived"
            body = f"{dog.name} is checked in with the Paws 4 Thought team."
        else:
            title = f"{dog.name} has been collected"
            body = f"{dog.name} is on board with the Paws 4 Thought team."
    else:
        if owner_collects:
            return
        title = f"{dog.name} is home"
        body = f"{dog.name} has been dropped off at home."

    data = {
        'type': 'dog_status_update',
        'dog_id': str(dog.id),
        'assignment_id': str(assignment.id),
        'status': new_status,
        'click_action': 'FLUTTER_NOTIFICATION_CLICK',
    }
    for person in _dog_household(dog):
        send_push_notification(person, title, body, data, category='dog_updates')


def notify_feed_post_tags(post):
    """Tell each tagged dog's household about a new feed post.

    One push per person however many of their dogs are tagged; the uploader is
    skipped. Governed by the 'feed' preference. Typed 'feed_post' so tapping
    opens the feed scrolled to this post.
    """
    poster = public_display_name(post.uploaded_by)
    kind = 'video' if post.media_type == 'VIDEO' else 'photo'
    recipients = {}
    # Ordered by id so the title reads the same every time: the M2M join has no
    # ordering of its own and PostgreSQL returns it in whatever order it likes.
    for dog in post.tagged_dogs.order_by('id'):
        for person in _dog_household(dog):
            if person.id == post.uploaded_by_id:
                continue
            recipients.setdefault(person.id, (person, []))[1].append(dog.name)
    if not recipients:
        return
    data = {
        'type': 'feed_post',
        'post_id': str(post.id),
        'click_action': 'FLUTTER_NOTIFICATION_CLICK',
    }
    for person, dog_names in recipients.values():
        names = ' and '.join(dog_names) if len(dog_names) <= 2 else f"{dog_names[0]} and {len(dog_names) - 1} others"
        title = f"New {kind} of {names}"
        body = post.caption.strip()[:120] if post.caption and post.caption.strip() else f"{poster} posted a new {kind} of {names}."
        send_push_notification(person, title, body, data, category='feed')


def notify_staff_inbox(permission, title, body, data, category=None, exclude_user=None):
    """Push a client communication to every staff member holding *permission*.

    This is the one path for the three inbox pushes — a Contact Staff message
    (``can_reply_queries``), a booking form (``can_manage_requests``) and a
    website enquiry (``can_view_inquiries``) — which the app also counts in
    the badges beside the bell. They are the pushes a manager must not miss,
    so the working-day filter is lifted for anyone with
    ``receives_business_alerts``: the business owner hears about a Sunday
    enquiry on Sunday. Other staff keep their days off quiet as usual.
    """
    from django.contrib.auth.models import User

    recipients = User.objects.filter(
        is_staff=True, **{f'profile__{permission}': True}
    ).select_related('profile')
    if exclude_user is not None:
        recipients = recipients.exclude(pk=exclude_user.pk)
    for staff in recipients:
        send_push_notification(
            staff, title, body, data, category=category,
            ignore_working_hours=bool(staff.profile.receives_business_alerts),
        )


def _day_label(day):
    """'Mon 3 Mar' — short enough for a push body."""
    return f"{day.strftime('%a')} {day.day} {day.strftime('%b')}"


def notify_new_day_off_request(day_off, range_end=None):
    """Tell the staff managers someone has asked for time off.

    Goes to everyone who can decide it — ``can_manage_staff`` or a superuser,
    the rule the review endpoints use — and, like the inbox pushes, reaches
    anyone with ``receives_business_alerts`` on their own day off. Nothing
    used to be sent at all: a request sat unseen until a manager happened to
    open My Availability.

    The app files a holiday as one request per day, so only the first of a
    burst pushes (nothing else from this person in the last two minutes);
    *range_end*, when the app sends it, lets that one push name the span.
    """
    from datetime import timedelta
    from django.contrib.auth.models import User
    from django.db.models import Q
    from django.utils import timezone
    from .models import DayOffRequest

    requester = day_off.staff_member
    in_burst = DayOffRequest.objects.filter(
        staff_member=requester,
        created_at__gte=timezone.now() - timedelta(minutes=2),
    ).exclude(pk=day_off.pk).exists()
    if in_burst:
        return

    name = requester.first_name or requester.username
    if range_end and range_end > day_off.date:
        when = f"{_day_label(day_off.date)} – {_day_label(range_end)}"
    else:
        when = _day_label(day_off.date)
    body = f"{name} has asked for {when} off."
    if day_off.reason:
        body += f" {day_off.reason[:80]}"

    managers = User.objects.filter(is_staff=True).filter(
        Q(is_superuser=True) | Q(profile__can_manage_staff=True)
    ).exclude(pk=requester.pk).select_related('profile').distinct()
    for manager in managers:
        profile = getattr(manager, 'profile', None)
        send_push_notification(
            manager, 'Day off requested', body,
            {'type': 'day_off_request', 'id': str(day_off.id),
             'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
            category='schedule',
            ignore_working_hours=bool(profile and profile.receives_business_alerts),
        )


def notify_day_off_decision(day_off):
    """Tell a staff member their day off was approved or denied.

    Sent whether or not they are working today — the answer is what they are
    waiting on to make plans.
    """
    approved = day_off.status == 'APPROVED'
    send_push_notification(
        day_off.staff_member,
        'Day off approved' if approved else 'Day off not approved',
        f"Your day off on {_day_label(day_off.date)} was "
        f"{'approved' if approved else 'not approved'}.",
        {'type': 'day_off_decision', 'id': str(day_off.id),
         'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
        category='schedule',
        ignore_working_hours=True,
    )


def notify_support_message(query, sender):
    """Push the other side of a support thread when a message lands.

    A staff reply goes to the client (typed 'support_query_reply'); a client's
    message goes to every staff member who can reply to queries (typed
    'support_query_update'). Both open the queries screen in the app and both
    honour the 'messages' preference — a client can silence replies, and a
    staff member who is not on queries that day can silence the inbox.
    """
    subject = query.subject[:60]
    if sender.is_staff:
        if query.owner_id and query.owner_id != sender.id:
            send_push_notification(
                query.owner,
                'New reply from Paws 4 Thought',
                f"{public_display_name(sender)} replied to '{subject}'.",
                {'type': 'support_query_reply', 'id': str(query.id), 'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
                category='messages',
            )
        return
    notify_staff_inbox(
        'can_reply_queries',
        f"Message from {public_display_name(sender)}",
        f"'{subject}' has a new message.",
        {'type': 'support_query_update', 'id': str(query.id), 'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
        category='messages',
        exclude_user=sender,
    )


def notify_new_support_query(query):
    """Tell staff who can reply that a client has opened a new thread."""
    notify_staff_inbox(
        'can_reply_queries',
        f"New message from {public_display_name(query.owner)}",
        query.subject[:100],
        {'type': 'support_query', 'id': str(query.id), 'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
        category='messages',
        exclude_user=query.owner,
    )


def notify_new_intake_request(intake_request):
    """Tell request managers a client has submitted a booking form."""
    dog_names = ', '.join(d.name for d in intake_request.dogs.all())
    owner_name = intake_request.owner.first_name or intake_request.owner.username
    notify_staff_inbox(
        'can_manage_requests',
        'New Booking Form',
        f"{owner_name} submitted a booking form for {dog_names}.",
        {'type': 'intake_request', 'id': str(intake_request.id), 'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
    )


def dog_owner_users(dog):
    """The people to push about a dog: its owner and co-owners, deduplicated."""
    users = [dog.owner] if dog.owner_id else []
    for user in dog.additional_owners.all():
        if user not in users:
            users.append(user)
    return users


def certificate_reminder_text(dog, status):
    """Title and body of the "please add the certificate" push, by state."""
    from .models import Dog
    if status == Dog.CERTIFICATE_EXPIRED:
        body = (
            f"{dog.name}'s vaccination certificate on file is over a year old. Please add the "
            f"new one from the vet in the app — a photo of the card is fine. We need it for "
            f"our licence records."
        )
    else:
        body = (
            f"We don't have a vaccination certificate on file for {dog.name}. Please add a "
            f"photo of the card or the vet's PDF in the app — it takes a minute, and we need "
            f"it for our licence records."
        )
    return 'Vaccination certificate needed', body


def notify_certificate_needed(dog, status):
    """Push the dog's owners to add a vaccination certificate. Returns how
    many people were pushed (0 when nobody on the app owns the dog). Shared
    by the daily cadence and a staff member's Send reminder, so both say the
    same thing and open the same attach sheet (``vaccination_certificate``)."""
    title, body = certificate_reminder_text(dog, status)
    data = {
        'type': 'vaccination_certificate',
        'dog_id': str(dog.id),
        'click_action': 'FLUTTER_NOTIFICATION_CLICK',
    }
    recipients = dog_owner_users(dog)
    for user in recipients:
        try:
            send_push_notification(user, title, body, data, category='dog_updates')
        except Exception as exc:
            print(f'Failed to send certificate reminder to {user}: {exc}')
    return len(recipients)


#: How a push and the staff dialog name each of ``Dog.LICENCE_DETAIL_FIELDS``.
LICENCE_DETAIL_LABELS = {
    'registered_vet': 'registered vet',
    'last_flea_treatment_date': 'last flea treatment date',
    'last_worm_treatment_date': 'last worming date',
    'enrichment_plan': 'enrichment plan',
    'consents': 'consent answers',
}


def details_reminder_text(dog, missing):
    """Title and body of the "please fill in the licence details" push."""
    labels = [LICENCE_DETAIL_LABELS.get(field, field) for field in missing]
    if len(labels) > 1:
        listed = f"{', '.join(labels[:-1])} and {labels[-1]}"
    else:
        listed = labels[0] if labels else 'details'
    body = (
        f"We still need {dog.name}'s {listed}. Please add them on {dog.name}'s details "
        f"in the app — they are required for our licence records."
    )
    return 'Details needed for our licence', body


def notify_details_needed(dog, missing):
    """Push the dog's owners to fill in the licence details they owe
    (``Dog.licence_details_state``). Returns how many people were pushed (0
    when nobody on the app owns the dog). Shared by the daily cadence and a
    staff member's Remind, and opens the dog's edit form (``dog_details``)."""
    title, body = details_reminder_text(dog, missing)
    data = {
        'type': 'dog_details',
        'dog_id': str(dog.id),
        'click_action': 'FLUTTER_NOTIFICATION_CLICK',
    }
    recipients = dog_owner_users(dog)
    for user in recipients:
        try:
            send_push_notification(user, title, body, data, category='dog_updates')
        except Exception as exc:
            print(f'Failed to send licence details reminder to {user}: {exc}')
    return len(recipients)


def notify_new_dog_link_request(link_request):
    """Tell request managers a client wants an existing dog linked to their
    account — reviewed on the same screen as booking forms."""
    owner_name = link_request.owner.first_name or link_request.owner.username
    notify_staff_inbox(
        'can_manage_requests',
        'New Link Request',
        f"{owner_name} asked for {link_request.dog_name} to be linked to their account.",
        {'type': 'dog_link_request', 'id': str(link_request.id), 'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
    )


def notify_new_contact_inquiry(inquiry):
    """Tell enquiry viewers the website (or the app's logged-out form) has a
    new contact enquiry."""
    notify_staff_inbox(
        'can_view_inquiries',
        'New Website Inquiry',
        f'{inquiry.name} — {inquiry.get_service_display()}',
        {'type': 'contact_inquiry', 'id': str(inquiry.id), 'click_action': 'FLUTTER_NOTIFICATION_CLICK'},
    )


def notify_defect_comment(comment, defect, defect_type='vehicle'):
    """Notify the defect reporter and anyone who previously commented when a new
    progress comment is added. The commenter themselves is always excluded.

    ``defect_type`` is 'vehicle' or 'facility' and drives both the thread lookup
    and the notification's deep-link type.
    """
    from django.contrib.auth.models import User
    from .models import VehicleDefectComment, FacilityDefectComment

    commenter = comment.user
    commenter_name = commenter.first_name or commenter.username

    user_ids = set()
    if defect.reported_by_id and defect.reported_by_id != commenter.id:
        user_ids.add(defect.reported_by_id)

    if defect_type == 'vehicle':
        prior = VehicleDefectComment.objects.filter(defect=defect)
        notif_type = 'vehicle_defect'
    else:
        prior = FacilityDefectComment.objects.filter(defect=defect)
        notif_type = 'facility_defect'
    user_ids.update(
        prior.exclude(user=commenter).values_list('user_id', flat=True).distinct()
    )

    if not user_ids:
        return

    title = f"New comment on '{defect.title}'"
    body = f"{commenter_name}: {comment.text[:120]}"
    data = {
        'type': notif_type,
        'id': str(defect.id),
        'click_action': 'FLUTTER_NOTIFICATION_CLICK',
    }
    for user in User.objects.filter(id__in=user_ids):
        send_push_notification(user, title, body, data)


def send_staff_notification(title, body, data=None, permission=None, exclude_user=None,
                            ignore_working_hours=False):
    """Sends a push notification to staff members individually.

    Unlike the previous topic-based approach, this sends to each staff member
    separately so that work-hours and working-day filters can be applied.

    If *permission* is supplied (e.g. ``'can_manage_requests'``), only staff
    whose UserProfile has that flag set to True will receive the notification.
    When omitted, all staff members are notified.

    *exclude_user* skips one recipient — used so the staff member who caused
    the event (reported the defect, edited the instructions) isn't notified
    about their own action.
    """
    from django.contrib.auth.models import User

    filters = {'is_staff': True}
    if permission:
        filters[f'profile__{permission}'] = True

    recipients = User.objects.filter(**filters)
    if exclude_user is not None:
        recipients = recipients.exclude(pk=exclude_user.pk)

    for user in recipients:
        send_push_notification(user, title, body, data,
                               ignore_working_hours=ignore_working_hours)


def schedule_change_recipients(day, exclude_user=None):
    """Who hears about a change to ``day``'s routine: everyone due to work it
    (``scheduling.working_staff_for_date`` — the daycare pattern, not the
    push filter's general availability, and for that day rather than today),
    plus staff with ``receives_business_alerts`` whatever their pattern."""
    from django.contrib.auth.models import User
    from .scheduling import working_staff_for_date

    people = {u.id: u for u in working_staff_for_date(day)}
    alerts = User.objects.filter(
        is_staff=True, is_active=True, profile__receives_business_alerts=True,
    )
    for user in alerts:
        people.setdefault(user.id, user)
    if exclude_user is not None:
        people.pop(exclude_user.id, None)
    return list(people.values())


def day_word(day):
    """'today', 'tomorrow' or 'Fri 24 Oct'."""
    from datetime import timedelta
    from django.utils import timezone

    today = timezone.localdate()
    if day == today:
        return 'today'
    if day == today + timedelta(days=1):
        return 'tomorrow'
    return day.strftime('%a %d %b')


def notify_late_schedule_change(dog, day, actor=None):
    """Push everyone working ``day`` about a change to ``dog``'s day that the
    18:00 summary has already missed (``scheduling.is_late_change_day``).

    Called beside the write by every path that changes whether, or how, a dog
    comes in: an approved date change, Remove from day, a transport override,
    a dog put on a day by hand. Earlier changes wait for the summary. The
    person who made the change is not pushed about it. Best-effort: a failure
    here must never undo the change. Returns how many people were pushed.
    """
    from .scheduling import change_short_text, day_changes, is_late_change_day

    try:
        if not is_late_change_day(day):
            return 0
        changes = [c for c in day_changes(day) if c['dog_id'] == dog.id]
        when = day_word(day)
        if changes:
            body = '; '.join(change_short_text(c) for c in changes)
        else:
            # The change undid an earlier one — the dog is back to its routine.
            body = f'{dog.name} is back to the usual routine.'
        if actor is not None:
            body += f' (by {actor.first_name or actor.username})'
        title = f'Change for {when}: {dog.name}'
        data = {
            'type': 'schedule_change',
            'date': day.isoformat(),
            'dog_id': str(dog.id),
            'click_action': 'FLUTTER_NOTIFICATION_CLICK',
        }
        recipients = schedule_change_recipients(day, exclude_user=actor)
        for user in recipients:
            send_push_notification(
                user, title, body, data, category='schedule', ignore_working_hours=True,
            )
        return len(recipients)
    except Exception as exc:
        logger.error(f'Failed to send late schedule change push: {exc}', exc_info=True)
        return 0
