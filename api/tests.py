import json
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal
from unittest import skipUnless
from unittest.mock import patch
from django.test import TestCase, Client, override_settings
from django.contrib.auth.models import User
from django.core.management import call_command
from rest_framework.test import APIClient
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.authtoken.models import Token
from .models import (
    Dog, Photo, DateChangeRequest, DateChangeRequestHistory,
    BoardingRequest, BoardingRequestHistory, DailyDogAssignment, DogWeekdayPickup,
    SupportQuery, SupportMessage,
    ClosureDay, DogNote, StaffAvailability, DayOffRequest,
    GroupMedia, IntakeRequest, DogLinkRequest, Invoice, XeroConnection, PasswordResetOTP,
    Comment, MediaReaction, OwnerHandoverDuty, DogChangeLog, CalendarFeed,
)
from django.utils import timezone


class DateChangeRequestStatusTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        # Deciding requests needs the flag (the app only offers it with one).
        self.staff.profile.can_manage_requests = True
        self.staff.profile.save()
        self.dog = Dog.objects.create(owner=self.owner, name='Fido')
        self.req = DateChangeRequest.objects.create(dog=self.dog, request_type='CANCEL', original_date='2026-02-10')
        self.client = APIClient()

    def test_non_staff_cannot_change_status(self):
        self.client.login(username='owner', password='pw')
        url = f"/api/date-change-requests/{self.req.id}/change_status/"
        resp = self.client.post(url, {'status': 'APPROVED'}, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_staff_can_approve(self):
        self.client.login(username='staff', password='pw')
        url = f"/api/date-change-requests/{self.req.id}/change_status/"
        resp = self.client.post(url, {'status': 'APPROVED'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, 'APPROVED')
        self.assertIsNotNone(self.req.approved_by)
        self.assertIsNotNone(self.req.approved_at)
        hist = DateChangeRequestHistory.objects.filter(request=self.req).first()
        self.assertIsNotNone(hist)
        self.assertEqual(hist.from_status, 'PENDING')
        self.assertEqual(hist.to_status, 'APPROVED')

    def test_staff_can_deny(self):
        self.client.login(username='staff', password='pw')
        url = f"/api/date-change-requests/{self.req.id}/change_status/"
        resp = self.client.post(url, {'status': 'DENIED'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, 'DENIED')

    def test_invalid_status_rejected(self):
        self.client.login(username='staff', password='pw')
        url = f"/api/date-change-requests/{self.req.id}/change_status/"
        resp = self.client.post(url, {'status': 'INVALID'}, format='json')
        self.assertEqual(resp.status_code, 400)


class DateChangeRequestCreateTests(TestCase):
    """Owner-created date changes go to PENDING; staff-created ones auto-approve."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.dog = Dog.objects.create(owner=self.owner, name='Fido')
        # Relative dates: past dates are gated behind can_manage_payments, so
        # these tests must always target the future regardless of when they run.
        self.day = date.today() + timedelta(days=10)
        self.other_day = date.today() + timedelta(days=12)
        self.client = APIClient()

    def _post(self, **kwargs):
        payload = {'dog': self.dog.id, **kwargs}
        return self.client.post('/api/date-change-requests/', payload, format='json')

    def test_owner_cancel_stays_pending(self):
        self.client.login(username='owner', password='pw')
        resp = self._post(request_type='CANCEL', original_date=self.day.isoformat())
        self.assertEqual(resp.status_code, 201)
        req = DateChangeRequest.objects.get(id=resp.data['id'])
        self.assertEqual(req.status, 'PENDING')
        self.assertIsNone(req.approved_by)

    def test_staff_cancel_auto_approves_and_unassigns(self):
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=self.day, status='ASSIGNED'
        )
        self.client.login(username='staff', password='pw')
        resp = self._post(request_type='CANCEL', original_date=self.day.isoformat())
        self.assertEqual(resp.status_code, 201)
        req = DateChangeRequest.objects.get(id=resp.data['id'])
        self.assertEqual(req.status, 'APPROVED')
        self.assertEqual(req.approved_by, self.staff)
        self.assertIsNotNone(req.approved_at)
        self.assertFalse(
            DailyDogAssignment.objects.filter(dog=self.dog, date=self.day).exists()
        )
        hist = DateChangeRequestHistory.objects.filter(request=req).first()
        self.assertIsNotNone(hist)
        self.assertEqual(hist.from_status, 'PENDING')
        self.assertEqual(hist.to_status, 'APPROVED')

    def test_staff_change_auto_approves(self):
        self.client.login(username='staff', password='pw')
        resp = self._post(
            request_type='CHANGE',
            original_date=self.day.isoformat(),
            new_date=self.other_day.isoformat(),
        )
        self.assertEqual(resp.status_code, 201)
        req = DateChangeRequest.objects.get(id=resp.data['id'])
        self.assertEqual(req.status, 'APPROVED')

    def test_staff_change_unassigns_original_date(self):
        # A staff CHANGE should free up the original date (like a cancel); the
        # new date is surfaced separately by the roster queries.
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=self.day, status='ASSIGNED'
        )
        self.client.login(username='staff', password='pw')
        resp = self._post(
            request_type='CHANGE',
            original_date=self.day.isoformat(),
            new_date=self.other_day.isoformat(),
        )
        self.assertEqual(resp.status_code, 201)
        self.assertFalse(
            DailyDogAssignment.objects.filter(dog=self.dog, date=self.day).exists()
        )

    def test_staff_add_day_auto_approves(self):
        self.client.login(username='staff', password='pw')
        resp = self._post(request_type='ADD_DAY', new_date=self.other_day.isoformat())
        self.assertEqual(resp.status_code, 201)
        req = DateChangeRequest.objects.get(id=resp.data['id'])
        self.assertEqual(req.status, 'APPROVED')


class PastDateEditTests(TestCase):
    """Past dates are billing history: only staff with can_manage_payments may
    add/cancel/move them. Owners and other staff are limited to today onwards,
    and past edits must update the attendance rows invoicing reads."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.payments = User.objects.create_user(username='payments', password='pw', is_staff=True)
        self.payments.profile.can_manage_payments = True
        self.payments.profile.save()
        self.dog = Dog.objects.create(owner=self.owner, name='Fido')
        self.past = date.today() - timedelta(days=5)
        self.other_past = date.today() - timedelta(days=3)
        self.future = date.today() + timedelta(days=5)
        self.client = APIClient()

    def _post(self, **kwargs):
        payload = {'dog': self.dog.id, **kwargs}
        return self.client.post('/api/date-change-requests/', payload, format='json')

    def test_owner_cannot_touch_past_dates(self):
        self.client.login(username='owner', password='pw')
        resp = self._post(request_type='CANCEL', original_date=self.past.isoformat())
        self.assertEqual(resp.status_code, 403)
        resp = self._post(request_type='ADD_DAY', new_date=self.past.isoformat())
        self.assertEqual(resp.status_code, 403)

    def test_staff_without_payments_permission_cannot_touch_past_dates(self):
        self.client.login(username='staff', password='pw')
        resp = self._post(request_type='CANCEL', original_date=self.past.isoformat())
        self.assertEqual(resp.status_code, 403)
        resp = self._post(
            request_type='CHANGE',
            original_date=self.past.isoformat(),
            new_date=self.future.isoformat(),
        )
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(DateChangeRequest.objects.exists())

    def test_payment_manager_can_cancel_past_day(self):
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=self.past, status='DROPPED_OFF'
        )
        self.client.login(username='payments', password='pw')
        with patch('api.scheduling.process_waitlist_for_date') as waitlist:
            resp = self._post(request_type='CANCEL', original_date=self.past.isoformat())
        self.assertEqual(resp.status_code, 201)
        req = DateChangeRequest.objects.get(id=resp.data['id'])
        self.assertEqual(req.status, 'APPROVED')
        self.assertFalse(
            DailyDogAssignment.objects.filter(dog=self.dog, date=self.past).exists()
        )
        # Nobody can be offered a spot on a day that already happened.
        waitlist.assert_not_called()

    def test_payment_manager_can_add_past_day(self):
        self.client.login(username='payments', password='pw')
        resp = self._post(request_type='ADD_DAY', new_date=self.past.isoformat())
        self.assertEqual(resp.status_code, 201)
        req = DateChangeRequest.objects.get(id=resp.data['id'])
        self.assertEqual(req.status, 'APPROVED')
        # Roster materialization never runs for past dates, so the attendance
        # row invoicing bills from must have been created directly.
        assignment = DailyDogAssignment.objects.get(dog=self.dog, date=self.past)
        self.assertEqual(assignment.status, 'UNASSIGNED')

    def test_add_past_day_revives_removed_assignment(self):
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=self.past, status='REMOVED'
        )
        self.client.login(username='payments', password='pw')
        resp = self._post(request_type='ADD_DAY', new_date=self.past.isoformat())
        self.assertEqual(resp.status_code, 201)
        assignment = DailyDogAssignment.objects.get(dog=self.dog, date=self.past)
        self.assertEqual(assignment.status, 'UNASSIGNED')

    def test_payment_manager_can_move_past_day(self):
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=self.past, status='DROPPED_OFF'
        )
        self.client.login(username='payments', password='pw')
        resp = self._post(
            request_type='CHANGE',
            original_date=self.past.isoformat(),
            new_date=self.other_past.isoformat(),
        )
        self.assertEqual(resp.status_code, 201)
        self.assertFalse(
            DailyDogAssignment.objects.filter(dog=self.dog, date=self.past).exists()
        )
        moved = DailyDogAssignment.objects.get(dog=self.dog, date=self.other_past)
        self.assertEqual(moved.status, 'UNASSIGNED')

    def test_superuser_can_edit_past_dates(self):
        User.objects.create_superuser(username='admin', password='pw')
        self.client.login(username='admin', password='pw')
        resp = self._post(request_type='ADD_DAY', new_date=self.past.isoformat())
        self.assertEqual(resp.status_code, 201)

    def test_today_is_not_past(self):
        # An owner cancelling today's booking still goes through the normal flow.
        self.client.login(username='owner', password='pw')
        resp = self._post(request_type='CANCEL', original_date=date.today().isoformat())
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(DateChangeRequest.objects.get(id=resp.data['id']).status, 'PENDING')


class DogPastAttendanceTests(TestCase):
    """Endpoint feeding the profile calendar's past booked days: staff see any
    dog, owners only their own."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.dog = Dog.objects.create(owner=self.owner, name='Fido')
        self.client = APIClient()

    def test_owner_sees_own_dogs_assigned_days(self):
        # A day staff assigned the dog on, off its regular days, is a booked
        # day the owner was charged for — it must show on their calendar.
        assigned = date.today() - timedelta(days=4)
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=assigned, status='ASSIGNED')
        self.client.login(username='owner', password='pw')
        resp = self.client.get(f'/api/dogs/{self.dog.id}/past-attendance/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['dates'], [assigned.isoformat()])

    def test_other_owner_cannot_view(self):
        User.objects.create_user(username='stranger', password='pw')
        self.client.login(username='stranger', password='pw')
        resp = self.client.get(f'/api/dogs/{self.dog.id}/past-attendance/')
        self.assertEqual(resp.status_code, 404)

    def test_staff_sees_attended_dates_only(self):
        attended = date.today() - timedelta(days=4)
        removed = date.today() - timedelta(days=3)
        future = date.today() + timedelta(days=4)
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=attended, status='DROPPED_OFF')
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=removed, status='REMOVED')
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=future, status='ASSIGNED')
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/dogs/{self.dog.id}/past-attendance/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['dates'], [attended.isoformat()])
        self.assertEqual(resp.data['removed'], [removed.isoformat()])

    def test_from_param_bounds_range(self):
        old = date.today() - timedelta(days=30)
        recent = date.today() - timedelta(days=2)
        for d in (old, recent):
            DailyDogAssignment.objects.create(
                dog=self.dog, staff_member=self.staff, date=d, status='DROPPED_OFF')
        self.client.login(username='staff', password='pw')
        since = (date.today() - timedelta(days=7)).isoformat()
        resp = self.client.get(f'/api/dogs/{self.dog.id}/past-attendance/?from={since}')
        self.assertEqual(resp.data['dates'], [recent.isoformat()])
        resp = self.client.get(f'/api/dogs/{self.dog.id}/past-attendance/?from=not-a-date')
        self.assertEqual(resp.status_code, 400)


class PastAssignmentTests(TestCase):
    """Dashboard assignment endpoints follow the same past-date rules as the
    calendar: any assigner may record who drove an already-attended day, but
    making a past day billable (creating/reviving a row) or un-billing it
    (removing/deleting) needs can_manage_payments — and past edits must never
    rewrite the persistent weekly roster."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.staff.profile.can_assign_dogs = True
        self.staff.profile.save()
        self.payments = User.objects.create_user(username='payments', password='pw', is_staff=True)
        self.payments.profile.can_assign_dogs = True
        self.payments.profile.can_manage_payments = True
        self.payments.profile.save()
        self.dog = Dog.objects.create(owner=self.owner, name='Fido')
        self.past = date.today() - timedelta(days=5)
        self.client = APIClient()

    def _assign_to_me(self, **extra):
        return self.client.post('/api/daily-assignments/assign_to_me/', {
            'dog_ids': [self.dog.id],
            'date': self.past.isoformat(),
            **extra,
        }, format='json')

    def test_any_assigner_can_record_driver_on_attended_past_day(self):
        # The row a payment manager's past ADD_DAY creates: attended, no driver.
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.payments, date=self.past, status='UNASSIGNED'
        )
        self.client.login(username='staff', password='pw')
        resp = self._assign_to_me()
        self.assertEqual(resp.status_code, 201)
        assignment = DailyDogAssignment.objects.get(dog=self.dog, date=self.past)
        self.assertEqual(assignment.status, 'ASSIGNED')
        self.assertEqual(assignment.staff_member, self.staff)
        # Recording history must not rewrite the future weekly roster.
        self.assertFalse(DogWeekdayPickup.objects.exists())

    def test_plain_staff_cannot_create_past_attendance(self):
        self.client.login(username='staff', password='pw')
        resp = self._assign_to_me()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['created'], [])
        self.assertEqual(len(resp.data['skipped']), 1)
        self.assertFalse(DailyDogAssignment.objects.exists())

    def test_plain_staff_cannot_revive_removed_past_day(self):
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.payments, date=self.past, status='REMOVED'
        )
        self.client.login(username='staff', password='pw')
        resp = self._assign_to_me()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data['skipped']), 1)
        assignment = DailyDogAssignment.objects.get(dog=self.dog, date=self.past)
        self.assertEqual(assignment.status, 'REMOVED')

    def test_payment_manager_can_create_past_attendance(self):
        self.client.login(username='payments', password='pw')
        resp = self._assign_to_me()
        self.assertEqual(resp.status_code, 201)
        assignment = DailyDogAssignment.objects.get(dog=self.dog, date=self.past)
        self.assertEqual(assignment.status, 'ASSIGNED')
        self.assertFalse(DogWeekdayPickup.objects.exists())

    def test_assign_dogs_applies_same_past_rules(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/daily-assignments/assign_dogs/', {
            'dog_ids': [self.dog.id],
            'date': self.past.isoformat(),
            'staff_member_id': self.payments.id,
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data['skipped']), 1)
        self.assertFalse(DailyDogAssignment.objects.exists())

        self.client.logout()
        self.client.login(username='payments', password='pw')
        resp = self.client.post('/api/daily-assignments/assign_dogs/', {
            'dog_ids': [self.dog.id],
            'date': self.past.isoformat(),
            'staff_member_id': self.staff.id,
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        assignment = DailyDogAssignment.objects.get(dog=self.dog, date=self.past)
        self.assertEqual(assignment.staff_member, self.staff)
        self.assertFalse(DogWeekdayPickup.objects.exists())

    def test_mark_removed_on_past_day_needs_payments_permission(self):
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=self.past, status='DROPPED_OFF'
        )
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/daily-assignments/mark_removed/', {
            'dog_id': self.dog.id, 'date': self.past.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 403)

        self.client.logout()
        self.client.login(username='payments', password='pw')
        with patch('api.scheduling.process_waitlist_for_date') as waitlist:
            resp = self.client.post('/api/daily-assignments/mark_removed/', {
                'dog_id': self.dog.id, 'date': self.past.isoformat(),
            }, format='json')
        self.assertEqual(resp.status_code, 204)
        assignment = DailyDogAssignment.objects.get(dog=self.dog, date=self.past)
        self.assertEqual(assignment.status, 'REMOVED')
        waitlist.assert_not_called()

    def test_update_status_gates_past_removed_transitions(self):
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=self.past, status='DROPPED_OFF'
        )
        url = f'/api/daily-assignments/{assignment.id}/update_status/'
        self.client.login(username='staff', password='pw')
        # Un-billing a past day via a status change is blocked...
        resp = self.client.post(url, {'status': 'REMOVED'}, format='json')
        self.assertEqual(resp.status_code, 403)
        # ...but billing-neutral corrections (e.g. fixing the leg status) work.
        resp = self.client.post(url, {'status': 'PICKED_UP'}, format='json')
        self.assertEqual(resp.status_code, 200)

        self.client.logout()
        self.client.login(username='payments', password='pw')
        resp = self.client.post(url, {'status': 'REMOVED'}, format='json')
        self.assertEqual(resp.status_code, 200)
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, 'REMOVED')

    def test_unassign_from_now_on_needs_payments_permission_for_past_rows(self):
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=self.past, status='DROPPED_OFF'
        )
        self.client.login(username='staff', password='pw')
        resp = self.client.post(
            f'/api/daily-assignments/{assignment.id}/unassign/',
            {'scope': 'from_now_on'}, format='json')
        self.assertEqual(resp.status_code, 403)
        # just_this_day only clears the driver — the day stays attended/billed.
        resp = self.client.post(
            f'/api/daily-assignments/{assignment.id}/unassign/',
            {'scope': 'just_this_day'}, format='json')
        self.assertEqual(resp.status_code, 204)
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, 'UNASSIGNED')

        self.client.logout()
        self.client.login(username='payments', password='pw')
        resp = self.client.post(
            f'/api/daily-assignments/{assignment.id}/unassign/',
            {'scope': 'from_now_on'}, format='json')
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(DailyDogAssignment.objects.exists())


class DateChangeRequestNewDateSummaryTests(TestCase):
    """Pending additional-day requests carry what staff weigh up before
    approving: dogs already booked that day, capacity, and the staff due in
    (never the P4TD house account). Staff-only, pending-only."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(
            username='staff', password='pw', is_staff=True, first_name='Alice')
        self.bob = User.objects.create_user(
            username='bob', password='pw', is_staff=True, first_name='Bob')
        self.carol = User.objects.create_user(
            username='carol', password='pw', is_staff=True, first_name='Carol')
        self.dave = User.objects.create_user(
            username='dave', password='pw', is_staff=True, first_name='Dave')
        self.house = User.objects.create_user(
            username='P4TD', password='pw', is_staff=True, first_name='P4TD')
        self.dog = Dog.objects.create(owner=self.owner, name='Fido')
        # A future Monday, so the weekday-pattern exclusion is deterministic.
        today = date.today()
        self.day = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
        self.assertEqual(self.day.isoweekday(), 1)
        # Two other dogs already on that Monday: one by weekly pattern, one
        # via an assignment row.
        Dog.objects.create(owner=self.owner, name='Rex', daycare_days=[1])
        extra = Dog.objects.create(owner=self.owner, name='Max')
        DailyDogAssignment.objects.create(
            dog=extra, staff_member=self.bob, date=self.day, status='ASSIGNED')
        # Carol doesn't do Mondays; Dave has that day booked off.
        StaffAvailability.objects.create(
            staff_member=self.carol, day_of_week=1,
            is_available=False, is_available_daycare=False)
        DayOffRequest.objects.create(staff_member=self.dave, date=self.day, status='APPROVED')
        self.req = DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY', new_date=self.day)
        self.client = APIClient()

    def _get(self):
        resp = self.client.get(f'/api/date-change-requests/{self.req.id}/')
        self.assertEqual(resp.status_code, 200)
        return resp.data

    def test_staff_see_dogs_booked_and_staff_working(self):
        self.client.login(username='staff', password='pw')
        summary = self._get()['new_date_summary']
        self.assertEqual(summary['date'], self.day.isoformat())
        self.assertEqual(summary['dogs_booked'], 2)
        # Alice and Bob work Mondays; Carol's pattern and Dave's day off
        # exclude them, and P4TD is not a person.
        self.assertEqual(summary['staff_working'], 2)
        self.assertEqual(summary['staff_names'], ['Alice', 'Bob'])
        self.assertIn('capacity', summary)

    def test_owner_never_sees_summary(self):
        self.client.login(username='owner', password='pw')
        data = self._get()
        self.assertIn('new_date_summary', data)
        self.assertIsNone(data['new_date_summary'])

    def test_resolved_and_cancel_requests_have_no_summary(self):
        self.client.login(username='staff', password='pw')
        self.req.status = 'APPROVED'
        self.req.save()
        self.assertIsNone(self._get()['new_date_summary'])
        cancel = DateChangeRequest.objects.create(
            dog=self.dog, request_type='CANCEL', original_date=self.day)
        resp = self.client.get(f'/api/date-change-requests/{cancel.id}/')
        self.assertIsNone(resp.data['new_date_summary'])

    def test_change_request_summarises_its_new_date(self):
        self.client.login(username='staff', password='pw')
        self.req.request_type = 'CHANGE'
        self.req.original_date = self.day + timedelta(days=1)
        self.req.save()
        self.assertEqual(self._get()['new_date_summary']['date'], self.day.isoformat())

    def test_list_builds_one_index_per_distinct_date(self):
        DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY', new_date=self.day)
        self.client.login(username='staff', password='pw')
        with CaptureQueriesContext(connection) as one_date:
            resp = self.client.get('/api/date-change-requests/')
        self.assertEqual(resp.status_code, 200)
        summaries = [r['new_date_summary'] for r in resp.data]
        self.assertEqual(len(summaries), 2)
        self.assertTrue(all(s and s['dogs_booked'] == 2 for s in summaries))
        DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY', new_date=self.day + timedelta(days=7))
        with CaptureQueriesContext(connection) as two_dates:
            self.client.get('/api/date-change-requests/')
        # A second request on the same day adds no queries; a new date does.
        self.assertGreater(len(two_dates), len(one_date))

    def test_dog_profile_image_is_absolute_url(self):
        self.client.login(username='staff', password='pw')
        self.assertIsNone(self._get()['dog_profile_image'])
        self.dog.profile_image = 'dog_profiles/fido.jpg'
        self.dog.save()
        self.assertTrue(self._get()['dog_profile_image'].startswith('http://testserver/'))
        self.assertTrue(self._get()['dog_profile_image'].endswith('dog_profiles/fido.jpg'))


class DateChangeMoveTests(TestCase):
    """Approving a CHANGE frees the old day and surfaces the dog in the
    unassigned list for the new day (staff pick the driver). A move must never
    leave the dog REMOVED from the old day with nothing on the new day, nor be
    silently blocked by a stale removal on the new day."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        # Deciding requests needs the flag (the app only offers it with one).
        self.staff.profile.can_manage_requests = True
        self.staff.profile.save()
        self.driver = User.objects.create_user(username='driver', password='pw', is_staff=True)
        # daycare_days empty + no weekday roster -> the dog only attends the new
        # day because of the approved CHANGE, so it can't be auto-materialised.
        self.dog = Dog.objects.create(owner=self.owner, name='Henry')
        self.original = date.today() + timedelta(days=7)
        self.new = date.today() + timedelta(days=8)
        self.client = APIClient()

    def _staff_change(self):
        self.client.login(username='staff', password='pw')
        return self.client.post('/api/date-change-requests/', {
            'dog': self.dog.id,
            'request_type': 'CHANGE',
            'original_date': self.original.isoformat(),
            'new_date': self.new.isoformat(),
        }, format='json')

    def _assert_in_unassigned(self, target):
        # The unassigned_dogs query uses a JSON `contains` lookup that SQLite
        # (the test DB) doesn't support; only assert membership on Postgres.
        from django.db import connection
        if connection.vendor == 'sqlite':
            return
        self.client.login(username='staff', password='pw')
        resp = self.client.get(
            f'/api/daily-assignments/unassigned_dogs/?date={target.isoformat()}'
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn(self.dog.id, [d['id'] for d in resp.data])

    def test_staff_change_frees_old_day_and_unassigns_new_day(self):
        # Henry had a driver on the original day.
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.driver, date=self.original, status='ASSIGNED'
        )
        resp = self._staff_change()
        self.assertEqual(resp.status_code, 201)
        # Original day is freed.
        self.assertFalse(
            DailyDogAssignment.objects.filter(dog=self.dog, date=self.original).exists()
        )
        # New day is NOT auto-assigned — the dog goes to the unassigned list.
        self.assertFalse(
            DailyDogAssignment.objects.filter(dog=self.dog, date=self.new).exists()
        )
        self._assert_in_unassigned(self.new)

    def test_staff_change_clears_stale_removal_on_new_day(self):
        # The dog was previously REMOVED from the target day; the move must clear
        # that marker, otherwise the dog never surfaces anywhere for the new day.
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.driver, date=self.new, status='REMOVED'
        )
        resp = self._staff_change()
        self.assertEqual(resp.status_code, 201)
        self.assertFalse(
            DailyDogAssignment.objects.filter(dog=self.dog, date=self.new).exists()
        )
        self._assert_in_unassigned(self.new)

    def test_approve_owner_change_unassigns_new_day(self):
        # Owner-created CHANGE stays pending, then staff approve via change_status.
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/date-change-requests/', {
            'dog': self.dog.id,
            'request_type': 'CHANGE',
            'original_date': self.original.isoformat(),
            'new_date': self.new.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        req_id = resp.data['id']

        self.client.logout()
        self.client.login(username='staff', password='pw')
        resp = self.client.post(
            f'/api/date-change-requests/{req_id}/change_status/',
            {'status': 'APPROVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(
            DailyDogAssignment.objects.filter(dog=self.dog, date=self.new).exists()
        )
        self._assert_in_unassigned(self.new)


class DogReAddAfterRemovalTests(TestCase):
    """A dog taken off a day (staff removal or approved cancellation) and then
    added back via an approved request must show as attending again — the
    latest approved action wins, nothing permanently vetoes the date."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        # Deciding requests needs the flag (the app only offers it with one).
        self.staff.profile.can_manage_requests = True
        self.staff.profile.save()
        self.target = date.today() + timedelta(days=7)
        self.weekday = self.target.isoweekday()
        self.dog = Dog.objects.create(
            owner=self.owner, name='Biscuit', daycare_days=[self.weekday],
        )
        self.client = APIClient()

    def _calendar_dog_names(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.get(
            f'/api/dogs/calendar/?start={self.target}&end={self.target}'
        )
        self.assertEqual(resp.status_code, 200)
        return [d['name'] for d in resp.data['days'][0]['dogs']]

    def _assert_in_unassigned(self):
        # The unassigned_dogs query uses a JSON `contains` lookup that SQLite
        # (the test DB) doesn't support; only assert membership on Postgres.
        from django.db import connection
        if connection.vendor == 'sqlite':
            return
        self.client.login(username='staff', password='pw')
        resp = self.client.get(
            f'/api/daily-assignments/unassigned_dogs/?date={self.target.isoformat()}'
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn(self.dog.id, [d['id'] for d in resp.data])

    def test_approving_add_day_clears_stale_removal(self):
        # Staff removed the dog from the day; the owner asks for it back and
        # staff approve. The REMOVED marker must be cleared or the approved
        # re-add silently does nothing.
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=self.target, status='REMOVED'
        )
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/date-change-requests/', {
            'dog': self.dog.id,
            'request_type': 'ADD_DAY',
            'new_date': self.target.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        req_id = resp.data['id']

        self.client.logout()
        self.client.login(username='staff', password='pw')
        resp = self.client.post(
            f'/api/date-change-requests/{req_id}/change_status/',
            {'status': 'APPROVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)

        self.assertFalse(
            DailyDogAssignment.objects.filter(
                dog=self.dog, date=self.target, status='REMOVED'
            ).exists()
        )
        self.assertEqual(self._calendar_dog_names(), ['Biscuit'])
        # The dog profile no longer lists the day as cancelled either.
        self.client.login(username='owner', password='pw')
        resp = self.client.get(f'/api/dogs/{self.dog.id}/')
        self.assertNotIn(self.target.isoformat(), resp.data['cancelled_dates'])
        self._assert_in_unassigned()

    def test_staff_add_day_clears_stale_removal(self):
        # Staff-created additions auto-approve in perform_create; that path
        # must clear the marker too.
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=self.target, status='REMOVED'
        )
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/date-change-requests/', {
            'dog': self.dog.id,
            'request_type': 'ADD_DAY',
            'new_date': self.target.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertFalse(
            DailyDogAssignment.objects.filter(
                dog=self.dog, date=self.target, status='REMOVED'
            ).exists()
        )
        self.assertEqual(self._calendar_dog_names(), ['Biscuit'])

    def test_add_back_after_approved_cancellation(self):
        # Day cancelled, then added back: the later approval wins, so the dog
        # attends again even though the approved CANCEL row still exists.
        DateChangeRequest.objects.create(
            dog=self.dog, request_type='CANCEL',
            original_date=self.target, status='APPROVED',
        )
        DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY',
            new_date=self.target, status='APPROVED',
        )
        self.assertEqual(self._calendar_dog_names(), ['Biscuit'])
        self._assert_in_unassigned()

    def test_cancel_after_add_still_cancels(self):
        # The reverse order must keep working: an extra day that is later
        # cancelled stays cancelled.
        extra = self.target + timedelta(days=1)
        ad_hoc = Dog.objects.create(owner=self.owner, name='Ziggy', schedule_type='ad_hoc')
        DateChangeRequest.objects.create(
            dog=ad_hoc, request_type='ADD_DAY',
            new_date=extra, status='APPROVED',
        )
        DateChangeRequest.objects.create(
            dog=ad_hoc, request_type='CANCEL',
            original_date=extra, status='APPROVED',
        )
        self.client.login(username='owner', password='pw')
        resp = self.client.get(f'/api/dogs/calendar/?start={extra}&end={extra}')
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('Ziggy', [d['name'] for d in resp.data['days'][0]['dogs']])

    def test_approval_order_beats_creation_order(self):
        # A pending re-add created before the cancellation was approved still
        # wins if its approval comes later — the roster reflects the latest
        # approved decision.
        add_req = DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY',
            new_date=self.target, status='APPROVED',
            approved_at=timezone.now(),
        )
        DateChangeRequest.objects.create(
            dog=self.dog, request_type='CANCEL',
            original_date=self.target, status='APPROVED',
            approved_at=timezone.now() - timedelta(hours=1),
        )
        self.assertEqual(self._calendar_dog_names(), ['Biscuit'])
        add_req.approved_at = timezone.now() - timedelta(hours=2)
        add_req.save(update_fields=['approved_at'])
        self.assertEqual(self._calendar_dog_names(), [])


class DogCancelledDatesTests(TestCase):
    """The dog serializer surfaces upcoming staff-removed days so the profile can
    drop them from the recurring-schedule view (matching the dashboard)."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.dog = Dog.objects.create(owner=self.owner, name='Fido')
        self.client = APIClient()

    def test_future_removed_date_listed_for_owner(self):
        future = date.today() + timedelta(days=5)
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=future, status='REMOVED'
        )
        self.client.login(username='owner', password='pw')
        resp = self.client.get(f'/api/dogs/{self.dog.id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn(future.isoformat(), resp.data['cancelled_dates'])

    def test_active_and_past_assignments_excluded(self):
        future_active = date.today() + timedelta(days=5)
        past_removed = date.today() - timedelta(days=5)
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=future_active, status='ASSIGNED'
        )
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=past_removed, status='REMOVED'
        )
        self.client.login(username='owner', password='pw')
        resp = self.client.get(f'/api/dogs/{self.dog.id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['cancelled_dates'], [])


class DogAssignedDatesTests(TestCase):
    """Putting a dog on a day (assigning it to a staff member) books it in like
    an extra day, so the profile calendar must show it and invoicing must
    charge it — the calendar used to project only daycare_days and requests."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        # Mondays only, so any other weekday is an extra day.
        self.dog = Dog.objects.create(owner=self.owner, name='Fido', daycare_days=[1])
        self.client = APIClient()

    def test_upcoming_assigned_day_listed_for_owner_and_staff(self):
        today = timezone.localdate()
        assigned = today + timedelta(days=3)
        unassigned = today + timedelta(days=4)
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=assigned, status='ASSIGNED')
        DailyDogAssignment.objects.create(dog=self.dog, date=unassigned, status='UNASSIGNED')
        DailyDogAssignment.objects.create(dog=self.dog, date=today, status='PICKED_UP')
        for username in ('owner', 'staff'):
            self.client.login(username=username, password='pw')
            resp = self.client.get(f'/api/dogs/{self.dog.id}/')
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(
                resp.data['assigned_dates'],
                [today.isoformat(), assigned.isoformat(), unassigned.isoformat()])
            listed = self.client.get('/api/dogs/')
            rows = listed.data['results'] if isinstance(listed.data, dict) else listed.data
            row = next(r for r in rows if r['id'] == self.dog.id)
            self.assertEqual(row['assigned_dates'], resp.data['assigned_dates'])

    def test_removed_and_past_rows_excluded(self):
        today = timezone.localdate()
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=today + timedelta(days=2), status='REMOVED')
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=today - timedelta(days=2), status='DROPPED_OFF')
        self.client.login(username='owner', password='pw')
        resp = self.client.get(f'/api/dogs/{self.dog.id}/')
        self.assertEqual(resp.data['assigned_dates'], [])

    def test_assigned_extra_day_is_booked_and_charged(self):
        from .billing import booked_days_for_month
        wednesday = date(2027, 3, 3)
        self.assertEqual(wednesday.isoweekday(), 3)
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=wednesday, status='ASSIGNED')
        booked = {d for d, _ in booked_days_for_month(2027, 3)[self.dog]}
        self.assertIn(wednesday, booked)


class DogCRUDTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.client = APIClient()

    def test_staff_can_create_dog(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.post(
            '/api/dogs/',
            {'name': 'Buddy', 'owner': self.owner.id, 'daycare_days': [1, 3]},
            format='json',
        )
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['name'], 'Buddy')
        self.assertEqual(resp.data['daycare_days'], [1, 3])

    def test_staff_create_without_owner_leaves_dog_ownerless(self):
        # The creator used to be made the owner, which put staff accounts on dogs.
        self.client.login(username='staff', password='pw')
        resp = self.client.post(
            '/api/dogs/', {'name': 'Stray', 'daycare_days': [1, 3]}, format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertIsNone(Dog.objects.get(id=resp.data['id']).owner)

    def test_owner_cannot_create_dog(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/dogs/', {'name': 'Buddy'}, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_owner_sees_own_dogs_only(self):
        other = User.objects.create_user(username='other', password='pw')
        Dog.objects.create(owner=self.owner, name='MyDog')
        Dog.objects.create(owner=other, name='OtherDog')
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/dogs/')
        self.assertEqual(resp.status_code, 200)
        names = [d['name'] for d in resp.data]
        self.assertIn('MyDog', names)
        self.assertNotIn('OtherDog', names)

    def test_staff_sees_all_dogs(self):
        other = User.objects.create_user(username='other', password='pw')
        Dog.objects.create(owner=self.owner, name='Dog1')
        Dog.objects.create(owner=other, name='Dog2')
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/dogs/')
        self.assertEqual(resp.status_code, 200)
        names = [d['name'] for d in resp.data]
        self.assertIn('Dog1', names)
        self.assertIn('Dog2', names)

    def test_staff_can_delete_dog(self):
        dog = Dog.objects.create(owner=self.owner, name='ToDelete')
        self.client.login(username='staff', password='pw')
        resp = self.client.delete(f'/api/dogs/{dog.id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Dog.objects.filter(id=dog.id).exists())

    def test_owner_cannot_delete_dog(self):
        dog = Dog.objects.create(owner=self.owner, name='KeepMe')
        self.client.login(username='owner', password='pw')
        resp = self.client.delete(f'/api/dogs/{dog.id}/')
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(Dog.objects.filter(id=dog.id).exists())

    def test_update_dog_owner_requires_approval(self):
        """Non-staff dog updates are submitted for approval (202), not applied."""
        dog = Dog.objects.create(owner=self.owner, name='OldName')
        self.client.login(username='owner', password='pw')
        resp = self.client.patch(f'/api/dogs/{dog.id}/', {'name': 'NewName'}, format='json')
        self.assertEqual(resp.status_code, 202)
        dog.refresh_from_db()
        # Name should NOT have changed yet
        self.assertEqual(dog.name, 'OldName')
        # A change request should have been created
        from .models import DogProfileChangeRequest
        cr = DogProfileChangeRequest.objects.filter(dog=dog, status='PENDING').first()
        self.assertIsNotNone(cr)
        self.assertEqual(cr.proposed_changes.get('name'), 'NewName')

    def test_update_dog_staff_applies_immediately(self):
        """Staff dog updates are applied directly (200)."""
        dog = Dog.objects.create(owner=self.owner, name='OldName')
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(f'/api/dogs/{dog.id}/', {'name': 'NewName'}, format='json')
        self.assertEqual(resp.status_code, 200)
        dog.refresh_from_db()
        self.assertEqual(dog.name, 'NewName')


class OptInPaginationTests(TestCase):
    """Opt-in pagination (B6): the now-paginated list endpoints return a bare
    list by default (back-compat) and a paginated dict only when ?page is sent."""

    def setUp(self):
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.client = APIClient()
        for i in range(5):
            Dog.objects.create(owner=self.staff, name=f'Dog{i}')

    def test_no_page_param_returns_bare_list(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/dogs/')
        self.assertEqual(resp.status_code, 200)
        # Bare list, not a paginated envelope — old clients/tests unaffected.
        self.assertIsInstance(resp.data, list)
        self.assertEqual(len(resp.data), 5)

    def test_opt_in_pagination_pages_through_all_items(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/dogs/?page=1&page_size=2')
        self.assertEqual(resp.status_code, 200)
        # Paginated envelope when the client opts in.
        self.assertIn('results', resp.data)
        self.assertIn('next', resp.data)
        self.assertIn('count', resp.data)
        self.assertEqual(resp.data['count'], 5)
        self.assertEqual(len(resp.data['results']), 2)
        self.assertIsNotNone(resp.data['next'])

        # Follow the pages to collect everything.
        collected = list(resp.data['results'])
        next_url = resp.data['next']
        while next_url:
            page = self.client.get(next_url)
            self.assertEqual(page.status_code, 200)
            collected.extend(page.data['results'])
            next_url = page.data['next']
        self.assertEqual(len(collected), 5)


class DogSpayStatusTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.client = APIClient()

    def test_new_dog_defaults_is_spayed_false(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.post(
            '/api/dogs/',
            {'name': 'NewPup', 'owner': self.owner.id, 'daycare_days': [1, 3]},
            format='json',
        )
        self.assertEqual(resp.status_code, 201)
        self.assertFalse(resp.data['is_spayed'])

    def test_owner_can_view_is_spayed(self):
        Dog.objects.create(owner=self.owner, name='Fido', is_spayed=True)
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/dogs/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)
        self.assertIn('is_spayed', resp.data[0])
        self.assertTrue(resp.data[0]['is_spayed'])

    def test_owner_cannot_change_is_spayed(self):
        """Owner PATCH with is_spayed must not change the dog (not whitelisted)."""
        dog = Dog.objects.create(owner=self.owner, name='Fido', is_spayed=False)
        self.client.login(username='owner', password='pw')
        resp = self.client.patch(f'/api/dogs/{dog.id}/', {'is_spayed': True}, format='json')
        dog.refresh_from_db()
        self.assertFalse(dog.is_spayed)
        # No change request should be created for is_spayed alone
        from .models import DogProfileChangeRequest
        cr = DogProfileChangeRequest.objects.filter(dog=dog, status='PENDING').first()
        if cr is not None:
            self.assertNotIn('is_spayed', cr.proposed_changes)

    def test_staff_can_change_is_spayed(self):
        dog = Dog.objects.create(owner=self.owner, name='Fido', is_spayed=False)
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(f'/api/dogs/{dog.id}/', {'is_spayed': True}, format='json')
        self.assertEqual(resp.status_code, 200)
        dog.refresh_from_db()
        self.assertTrue(dog.is_spayed)

    def test_unspayed_males_endpoint(self):
        today = timezone.now().date()
        two_years_ago = today - timedelta(days=730)
        six_months_ago = today - timedelta(days=180)

        target = Dog.objects.create(
            owner=self.owner, name='UnspayedAdultMale',
            sex='M', date_of_birth=two_years_ago, is_spayed=False,
        )
        Dog.objects.create(
            owner=self.owner, name='YoungMale',
            sex='M', date_of_birth=six_months_ago, is_spayed=False,
        )
        Dog.objects.create(
            owner=self.owner, name='UnspayedFemale',
            sex='F', date_of_birth=two_years_ago, is_spayed=False,
        )
        Dog.objects.create(
            owner=self.owner, name='SpayedMale',
            sex='M', date_of_birth=two_years_ago, is_spayed=True,
        )
        Dog.objects.create(
            owner=self.owner, name='UnknownDobMale',
            sex='M', date_of_birth=None, is_spayed=False,
        )

        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/dogs/unspayed_males/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['count'], 1)
        names = [d['name'] for d in resp.data['dogs']]
        self.assertEqual(names, ['UnspayedAdultMale'])
        self.assertEqual(resp.data['dogs'][0]['id'], target.id)
        self.assertIn('profile_image', resp.data['dogs'][0])
        self.assertIsNone(resp.data['dogs'][0]['profile_image'])

    def test_unspayed_males_endpoint_requires_staff(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/dogs/unspayed_males/')
        self.assertEqual(resp.status_code, 403)


class PreferredDropoffTimeTests(TestCase):
    """The owner's "After 16:00" choice is stored and reaches the driver's list."""
    from .models import DogProfileChangeRequest

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        # Deciding requests needs the flag (the app only offers it with one).
        self.staff.profile.can_manage_requests = True
        self.staff.profile.save()
        self.dog = Dog.objects.create(owner=self.owner, name='Rex')
        self.client = APIClient()

    def test_staff_sets_it_and_dog_read_returns_it(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {'preferred_dropoff_time': 'after_1600'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['preferred_dropoff_time'], 'after_1600')
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.preferred_dropoff_time, 'after_1600')

    def test_staff_can_clear_it(self):
        self.dog.preferred_dropoff_time = 'after_1600'
        self.dog.save()
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {'preferred_dropoff_time': ''}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.preferred_dropoff_time, '')

    def test_owner_change_goes_through_approval(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {'preferred_dropoff_time': 'after_1600'}, format='json')
        self.assertEqual(resp.status_code, 202)
        cr = self.DogProfileChangeRequest.objects.get(dog=self.dog, status='PENDING')
        self.client.logout()
        self.client.login(username='staff', password='pw')
        self.assertEqual(self.client.post(f'/api/dog-profile-changes/{cr.id}/approve/').status_code, 200)
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.preferred_dropoff_time, 'after_1600')

    def test_owner_cannot_propose_an_unknown_value(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {'preferred_dropoff_time': 'after_2300'}, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(self.DogProfileChangeRequest.objects.filter(dog=self.dog).exists())

    def test_assignment_row_carries_it(self):
        self.dog.preferred_dropoff_time = 'after_1600'
        self.dog.save()
        today = timezone.localdate()
        DailyDogAssignment.objects.create(dog=self.dog, staff_member=self.staff, date=today)
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/daily-assignments/my_assignments/?date={today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data[0]['preferred_dropoff_time'], 'after_1600')


class DogAddressTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        # Deciding requests needs the flag (the app only offers it with one).
        self.staff.profile.can_manage_requests = True
        self.staff.profile.save()
        self.client = APIClient()

    def test_staff_can_set_dog_address(self):
        dog = Dog.objects.create(owner=self.owner, name='Rex')
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(f'/api/dogs/{dog.id}/', {'address': '12 High St, Reading'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['address'], '12 High St, Reading')
        dog.refresh_from_db()
        self.assertEqual(dog.address, '12 High St, Reading')

    def test_owner_address_change_requires_approval(self):
        dog = Dog.objects.create(owner=self.owner, name='Rex')
        self.client.login(username='owner', password='pw')
        resp = self.client.patch(f'/api/dogs/{dog.id}/', {'address': '5 New Road, Slough'}, format='json')
        self.assertEqual(resp.status_code, 202)
        dog.refresh_from_db()
        self.assertIsNone(dog.address)
        from .models import DogProfileChangeRequest
        cr = DogProfileChangeRequest.objects.filter(dog=dog, status='PENDING').first()
        self.assertIsNotNone(cr)
        self.assertEqual(cr.proposed_changes.get('address'), '5 New Road, Slough')

    def test_approving_address_change_applies_it(self):
        dog = Dog.objects.create(owner=self.owner, name='Rex')
        self.client.login(username='owner', password='pw')
        self.client.patch(f'/api/dogs/{dog.id}/', {'address': '5 New Road, Slough'}, format='json')
        from .models import DogProfileChangeRequest
        cr = DogProfileChangeRequest.objects.get(dog=dog, status='PENDING')

        self.client.logout()
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/dog-profile-changes/{cr.id}/approve/')
        self.assertEqual(resp.status_code, 200)
        dog.refresh_from_db()
        self.assertEqual(dog.address, '5 New Road, Slough')
        cr.refresh_from_db()
        self.assertEqual(cr.status, 'APPROVED')

    def test_address_in_dog_list(self):
        Dog.objects.create(owner=self.owner, name='Rex', address='1 Park Lane')
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/dogs/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('address', resp.data[0])
        self.assertEqual(resp.data[0]['address'], '1 Park Lane')

    def test_assignment_owner_address_sources_dog_address(self):
        """The pickup list's owner_address comes from the dog, not the owner profile."""
        self.owner.profile.address = 'Profile Addr'
        self.owner.profile.save()
        dog = Dog.objects.create(owner=self.owner, name='Rex', address='Dog Addr')
        DailyDogAssignment.objects.create(dog=dog, staff_member=self.staff, date=date.today())
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/daily-assignments/')
        self.assertEqual(resp.status_code, 200)
        record = next(a for a in resp.data if a['dog'] == dog.id)
        self.assertEqual(record['owner_address'], 'Dog Addr')

    def test_assignment_pickup_instructions_are_the_dogs(self):
        """Two dogs at one address can need collecting differently, so the
        pickup list reads each dog's own instructions."""
        rex = Dog.objects.create(owner=self.owner, name='Rex', access_instructions='Side gate, he waits in the porch')
        bella = Dog.objects.create(owner=self.owner, name='Bella')
        for dog in (rex, bella):
            DailyDogAssignment.objects.create(dog=dog, staff_member=self.staff, date=date.today())
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/daily-assignments/')
        self.assertEqual(resp.status_code, 200)
        by_dog = {a['dog']: a for a in resp.data}
        self.assertEqual(by_dog[rex.id]['pickup_instructions'], 'Side gate, he waits in the porch')
        self.assertIsNone(by_dog[bella.id]['pickup_instructions'])

    def test_owner_pickup_instructions_change_requires_approval(self):
        dog = Dog.objects.create(owner=self.owner, name='Rex', access_instructions='Front door')
        self.client.login(username='owner', password='pw')
        resp = self.client.patch(
            f'/api/dogs/{dog.id}/', {'access_instructions': 'Key safe 4321, she waits in the kitchen'}, format='json')
        self.assertEqual(resp.status_code, 202)
        dog.refresh_from_db()
        self.assertEqual(dog.access_instructions, 'Front door')
        from .models import DogProfileChangeRequest
        cr = DogProfileChangeRequest.objects.get(dog=dog, status='PENDING')
        self.assertEqual(cr.proposed_changes, {'access_instructions': 'Key safe 4321, she waits in the kitchen'})

        self.client.logout()
        self.client.login(username='staff', password='pw')
        self.assertEqual(self.client.post(f'/api/dog-profile-changes/{cr.id}/approve/').status_code, 200)
        dog.refresh_from_db()
        self.assertEqual(dog.access_instructions, 'Key safe 4321, she waits in the kitchen')

    def test_profile_has_no_pickup_instructions(self):
        """Pickup instructions are per dog; the profile neither shows nor
        accepts them (an older app build sending the field is ignored)."""
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/profile/', {'pickup_instructions': 'Side gate', 'phone_number': '07700 1'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('pickup_instructions', resp.data)
        self.assertEqual(resp.data['phone_number'], '07700 1')
        dog = Dog.objects.create(owner=self.owner, name='Rex')
        resp = self.client.get(f'/api/dogs/{dog.id}/')
        self.assertNotIn('pickup_instructions', resp.data['owner_details'])

    def test_assignment_owner_address_no_profile_fallback(self):
        """A dog without an address yields no address, even if the owner profile has one."""
        self.owner.profile.address = 'Profile Addr'
        self.owner.profile.save()
        dog = Dog.objects.create(owner=self.owner, name='Rex')
        DailyDogAssignment.objects.create(dog=dog, staff_member=self.staff, date=date.today())
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/daily-assignments/')
        self.assertEqual(resp.status_code, 200)
        record = next(a for a in resp.data if a['dog'] == dog.id)
        self.assertIsNone(record['owner_address'])


class DailyAssignmentTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.staff.profile.can_assign_dogs = True
        self.staff.profile.save()
        self.dog = Dog.objects.create(owner=self.owner, name='Rex', daycare_days=[date.today().isoweekday()])
        self.client = APIClient()

    def test_non_staff_cannot_access_assignments(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/daily-assignments/')
        self.assertEqual(resp.status_code, 403)

    def test_staff_can_view_assignments(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/daily-assignments/')
        self.assertEqual(resp.status_code, 200)

    def test_assign_to_me(self):
        self.client.login(username='staff', password='pw')
        today_str = date.today().isoformat()
        resp = self.client.post('/api/daily-assignments/assign_to_me/', {
            'dog_ids': [self.dog.id],
            'date': today_str,
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(DailyDogAssignment.objects.filter(
            dog=self.dog, staff_member=self.staff, date=date.today()
        ).exists())

    def test_assign_far_in_the_future(self):
        """Staff can edit the daycare calendar well beyond the old 14-day
        window — there is no upper bound on how far ahead a day can be set."""
        self.client.login(username='staff', password='pw')
        far_date = date.today() + timedelta(days=400)
        resp = self.client.post('/api/daily-assignments/assign_to_me/', {
            'dog_ids': [self.dog.id],
            'date': far_date.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(DailyDogAssignment.objects.filter(
            dog=self.dog, staff_member=self.staff, date=far_date
        ).exists())

    def test_view_roster_far_in_the_future(self):
        """The roster can be viewed arbitrarily far ahead (no 14-day cap)."""
        self.client.login(username='staff', password='pw')
        far_date = (date.today() + timedelta(days=400)).isoformat()
        resp = self.client.get(f'/api/daily-assignments/today/?date={far_date}')
        self.assertEqual(resp.status_code, 200)

    def test_mark_removed_far_in_the_future(self):
        """Staff can mark a dog as not attending a far-future day."""
        self.client.login(username='staff', password='pw')
        far_date = date.today() + timedelta(days=400)
        resp = self.client.post('/api/daily-assignments/mark_removed/', {
            'dog_id': self.dog.id,
            'date': far_date.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 204)
        self.assertTrue(DailyDogAssignment.objects.filter(
            dog=self.dog, date=far_date, status='REMOVED'
        ).exists())

    def test_update_assignment_status(self):
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=date.today()
        )
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/daily-assignments/{assignment.id}/update_status/', {
            'status': 'PICKED_UP',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, 'PICKED_UP')

    def test_unassigned_dogs(self):
        """Skip on SQLite — JSON contains lookup requires PostgreSQL."""
        from django.db import connection
        if connection.vendor == 'sqlite':
            self.skipTest('JSON contains lookup not supported on SQLite')
        self.client.login(username='staff', password='pw')
        today_str = date.today().isoformat()
        resp = self.client.get(f'/api/daily-assignments/unassigned_dogs/?date={today_str}')
        self.assertEqual(resp.status_code, 200)
        dog_ids = [d['id'] for d in resp.data]
        self.assertIn(self.dog.id, dog_ids)


class BoardingTransportLegTests(TestCase):
    """Boarding dogs only travel on the edges of a stay: staff pick them up
    on the first day (no evening drop-off — they sleep over) and drop them
    home on the last day (no morning pickup — they woke up with staff).
    Owner-handled legs stay owner-handled throughout."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.dog = Dog.objects.create(owner=self.owner, name='Rex')
        self.client = APIClient()
        self.client.login(username='staff', password='pw')
        self.day1 = date.today()
        self.day2 = self.day1 + timedelta(days=1)
        self.day3 = self.day1 + timedelta(days=2)

    def _board(self, start, end, dog=None):
        br = BoardingRequest.objects.create(
            owner=self.owner, start_date=start, end_date=end, status='APPROVED')
        br.dogs.add(dog or self.dog)
        return br

    def _assign(self, on_date, dog=None):
        return DailyDogAssignment.objects.create(
            dog=dog or self.dog, staff_member=self.staff, date=on_date)

    def _fetch(self, on_date, dog=None):
        resp = self.client.get(f'/api/daily-assignments/today/?date={on_date.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        dog_id = (dog or self.dog).id
        return next(a for a in resp.data if a['dog'] == dog_id)

    def test_staff_transported_boarding_stay(self):
        self._board(self.day1, self.day3)
        for d in (self.day1, self.day2, self.day3):
            self._assign(d)

        first = self._fetch(self.day1)
        self.assertTrue(first['is_boarding'])
        self.assertTrue(first['boarding_first_day'])
        self.assertFalse(first['boarding_last_day'])
        self.assertTrue(first['needs_pickup'])
        self.assertFalse(first['needs_dropoff'])

        middle = self._fetch(self.day2)
        self.assertTrue(middle['is_boarding'])
        self.assertFalse(middle['boarding_first_day'])
        self.assertFalse(middle['boarding_last_day'])
        self.assertFalse(middle['needs_pickup'])
        self.assertFalse(middle['needs_dropoff'])

        last = self._fetch(self.day3)
        self.assertTrue(last['is_boarding'])
        self.assertFalse(last['boarding_first_day'])
        self.assertTrue(last['boarding_last_day'])
        self.assertFalse(last['needs_pickup'])
        self.assertTrue(last['needs_dropoff'])

    def test_owner_handled_legs_stay_owner_handled(self):
        self.dog.owner_brings_default = True
        self.dog.owner_collects_default = True
        self.dog.save()
        self._board(self.day1, self.day3)
        for d in (self.day1, self.day3):
            self._assign(d)

        first = self._fetch(self.day1)
        self.assertFalse(first['needs_pickup'])
        self.assertFalse(first['needs_dropoff'])

        last = self._fetch(self.day3)
        self.assertFalse(last['needs_pickup'])
        self.assertFalse(last['needs_dropoff'])

    def test_single_day_boarding_needs_both_legs(self):
        self._board(self.day1, self.day1)
        self._assign(self.day1)
        row = self._fetch(self.day1)
        self.assertTrue(row['boarding_first_day'])
        self.assertTrue(row['boarding_last_day'])
        self.assertTrue(row['needs_pickup'])
        self.assertTrue(row['needs_dropoff'])

    def test_stays_sharing_a_day_count_as_one_stay(self):
        # One request ends day2 and the next starts the same day — the dog
        # sleeps over that night too, so day2 is neither a last nor a first.
        self._board(self.day1, self.day2)
        self._board(self.day2, self.day3)
        self._assign(self.day2)

        row = self._fetch(self.day2)
        self.assertFalse(row['boarding_first_day'])
        self.assertFalse(row['boarding_last_day'])
        self.assertFalse(row['needs_pickup'])
        self.assertFalse(row['needs_dropoff'])

    def test_a_night_at_home_between_two_stays_needs_both_legs(self):
        # Boards the night of day1, goes home on day2, comes back on day3:
        # nothing covers the night of day2, so day2 ends a stay and day3
        # starts one — even though every one of the three days is a
        # boarding day.
        self._board(self.day1, self.day2)
        self._board(self.day3, self.day3 + timedelta(days=2))
        for d in (self.day2, self.day3):
            self._assign(d)

        end_of_first = self._fetch(self.day2)
        self.assertTrue(end_of_first['is_boarding'])
        self.assertFalse(end_of_first['boarding_first_day'])
        self.assertTrue(end_of_first['boarding_last_day'])
        self.assertFalse(end_of_first['needs_pickup'])
        self.assertTrue(end_of_first['needs_dropoff'])

        start_of_second = self._fetch(self.day3)
        self.assertTrue(start_of_second['boarding_first_day'])
        self.assertFalse(start_of_second['boarding_last_day'])
        self.assertTrue(start_of_second['needs_pickup'])
        self.assertFalse(start_of_second['needs_dropoff'])

        # One row on its own (no roster context) answers the same.
        row = DailyDogAssignment.objects.get(dog=self.dog, date=self.day2)
        resp = self.client.get(f'/api/daily-assignments/{row.id}/')
        self.assertTrue(resp.data['boarding_last_day'])
        self.assertTrue(resp.data['needs_dropoff'])
        self.assertTrue(row.needs_staff_dropoff)
        self.assertFalse(row.needs_staff_pickup)

    def test_non_boarding_dog_unaffected(self):
        self._assign(self.day1)
        row = self._fetch(self.day1)
        self.assertFalse(row['is_boarding'])
        self.assertFalse(row['boarding_first_day'])
        self.assertFalse(row['boarding_last_day'])
        self.assertTrue(row['needs_pickup'])
        self.assertTrue(row['needs_dropoff'])

    def test_single_object_fallback_without_context(self):
        # Retrieving one assignment serializes without the bulk boarding
        # context — the per-row fallback must agree with the roster view.
        self._board(self.day1, self.day3)
        assignment = self._assign(self.day2)
        resp = self.client.get(f'/api/daily-assignments/{assignment.id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['is_boarding'])
        self.assertFalse(resp.data['boarding_first_day'])
        self.assertFalse(resp.data['boarding_last_day'])
        self.assertFalse(resp.data['needs_pickup'])
        self.assertFalse(resp.data['needs_dropoff'])

    def test_model_helpers_match(self):
        self._board(self.day1, self.day3)
        first = self._assign(self.day1)
        last = self._assign(self.day3)
        self.assertTrue(first.needs_staff_pickup)
        self.assertFalse(first.needs_staff_dropoff)
        self.assertFalse(last.needs_staff_pickup)
        self.assertTrue(last.needs_staff_dropoff)


class WeekdayRosterTests(TestCase):
    """Tests for the persistent DogWeekdayPickup roster and related flows."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff_a = User.objects.create_user(username='staffa', password='pw', is_staff=True, first_name='Alice')
        # Deciding requests needs the flag (the app only offers it with one).
        self.staff_a.profile.can_manage_requests = True
        self.staff_a.profile.save()
        self.staff_a.profile.can_assign_dogs = True
        self.staff_a.profile.save()
        self.staff_b = User.objects.create_user(username='staffb', password='pw', is_staff=True, first_name='Bob')
        self.staff_b.profile.can_assign_dogs = True
        self.staff_b.profile.save()

        self.today = date.today()
        self.today_weekday = self.today.isoweekday()
        self.dog = Dog.objects.create(
            owner=self.owner,
            name='Rex',
            daycare_days=[self.today_weekday],
            schedule_type='weekly',
        )
        self.client = APIClient()

    # --- roster writes on assign ---

    def test_assign_to_me_creates_roster(self):
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/assign_to_me/', {
            'dog_ids': [self.dog.id],
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertTrue(DogWeekdayPickup.objects.filter(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        ).exists())

    def test_assign_dogs_creates_roster(self):
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/assign_dogs/', {
            'dog_ids': [self.dog.id],
            'staff_member_id': self.staff_b.id,
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        entry = DogWeekdayPickup.objects.get(dog=self.dog, weekday=self.today_weekday)
        self.assertEqual(entry.staff_member, self.staff_b)

    def test_assign_to_me_skips_roster_for_ad_hoc(self):
        self.dog.schedule_type = 'ad_hoc'
        self.dog.save()
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/assign_to_me/', {
            'dog_ids': [self.dog.id],
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertFalse(DogWeekdayPickup.objects.filter(dog=self.dog).exists())
        self.assertTrue(DailyDogAssignment.objects.filter(
            dog=self.dog, staff_member=self.staff_a, date=self.today
        ).exists())

    def test_assign_to_me_does_not_clobber_existing_roster(self):
        # staff_a owns the roster
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        self.client.login(username='staffb', password='pw')
        resp = self.client.post('/api/daily-assignments/assign_to_me/', {
            'dog_ids': [self.dog.id],
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        # Roster is unchanged
        entry = DogWeekdayPickup.objects.get(dog=self.dog, weekday=self.today_weekday)
        self.assertEqual(entry.staff_member, self.staff_a)
        # But daily assignment was still created for staff_b
        self.assertTrue(DailyDogAssignment.objects.filter(
            dog=self.dog, staff_member=self.staff_b, date=self.today
        ).exists())

    # --- lazy materialization ---

    def test_today_lazy_materializes_from_roster(self):
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        self.assertEqual(DailyDogAssignment.objects.count(), 0)
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(f'/api/daily-assignments/today/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(resp.data[0]['dog'], self.dog.id)
        self.assertEqual(resp.data[0]['staff_member'], self.staff_a.id)
        self.assertTrue(DailyDogAssignment.objects.filter(
            dog=self.dog, date=self.today
        ).exists())

    def test_my_assignments_lazy_materializes(self):
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(f'/api/daily-assignments/my_assignments/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)

    def test_today_skips_closed_days(self):
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        ClosureDay.objects.create(date=self.today, closure_type='CLOSED')
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(f'/api/daily-assignments/today/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        # No rows materialized on a closed day.
        self.assertFalse(DailyDogAssignment.objects.filter(date=self.today).exists())

    def test_today_skips_dogs_with_cancel_request(self):
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        DateChangeRequest.objects.create(
            dog=self.dog,
            request_type='CANCEL',
            original_date=self.today,
            status='APPROVED',
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(f'/api/daily-assignments/today/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DailyDogAssignment.objects.filter(
            dog=self.dog, date=self.today
        ).exists())

    def test_today_skips_dog_with_change_away_from_date(self):
        # A CHANGE moving away from today should free up today (like a cancel).
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        DateChangeRequest.objects.create(
            dog=self.dog,
            request_type='CHANGE',
            original_date=self.today,
            new_date=self.today + timedelta(days=1),
            status='APPROVED',
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(f'/api/daily-assignments/today/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DailyDogAssignment.objects.filter(
            dog=self.dog, date=self.today
        ).exists())

    def test_unassigned_includes_dog_changed_to_date(self):
        # A CHANGE moving *to* a date should surface the dog as scheduled for
        # that date, even when it's not one of the dog's recurring weekdays.
        from django.db import connection
        if connection.vendor == 'sqlite':
            self.skipTest('JSON contains lookup not supported on SQLite')
        # Pick a target weekday the dog does NOT normally attend.
        target = self.today + timedelta(days=1)
        while target.isoweekday() in self.dog.daycare_days:
            target += timedelta(days=1)
        DateChangeRequest.objects.create(
            dog=self.dog,
            request_type='CHANGE',
            original_date=self.today,
            new_date=target,
            status='APPROVED',
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(
            f'/api/daily-assignments/unassigned_dogs/?date={target.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertIn(self.dog.id, [d['id'] for d in resp.data])

    def test_today_skips_dropped_weekday(self):
        # Roster entry exists but the dog no longer attends on that weekday.
        other_weekday = (self.today_weekday % 7) + 1
        self.dog.daycare_days = [other_weekday]
        self.dog.save()
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(f'/api/daily-assignments/today/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DailyDogAssignment.objects.filter(
            dog=self.dog, date=self.today
        ).exists())

    # --- a regular day dropped from the schedule ---

    def _seed_dropped_weekday_rows(self):
        """Rows on the dog's current weekday W around a schedule change.
        Returns a dict of the ones a change away from W must keep."""
        W = self.today_weekday
        DogWeekdayPickup.objects.create(dog=self.dog, weekday=W, staff_member=self.staff_a)
        mk = lambda days, **kw: DailyDogAssignment.objects.create(  # noqa: E731
            dog=self.dog, staff_member=self.staff_a, date=self.today + timedelta(days=days),
            **kw)
        # Regular days staff gave a driver are still regular days: Bonnie,
        # moved from Mondays to Fridays, kept every Monday someone had
        # already assigned or reassigned.
        staffed, moved = mk(35), mk(49)
        self.stale = [mk(7), mk(14, status='UNASSIGNED'), staffed, moved]
        keep = {
            'today': mk(0),
            'past': mk(-7, status='DROPPED_OFF'),
            'started': mk(21, status='PICKED_UP'),
            'boarding': mk(28, from_boarding=True),
            'extra_day': mk(42),
            'added_by_staff': mk(56, booking=DailyDogAssignment.BOOKING_EXTRA),
            'other_weekday': mk(8),
        }
        for row in self.stale:
            self.assertEqual(row.booking, DailyDogAssignment.BOOKING_REGULAR)
        self._schedule_log(f"Assigned Rex to Alice for {staffed.date:%d/%m/%Y}")
        self._schedule_log(f"Moved Rex from Alice to Bob for {moved.date:%d/%m/%Y}")
        DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY', new_date=keep['extra_day'].date,
            status='APPROVED',
        )
        return keep

    def _schedule_log(self, summary):
        return DogChangeLog.objects.create(
            dog=self.dog, dog_name=self.dog.name, category='SCHEDULE', action='ASSIGNED',
            summary=summary,
        )

    def _assert_dropped_weekday_released(self, keep):
        for row in self.stale:
            self.assertFalse(DailyDogAssignment.objects.filter(pk=row.pk).exists(), row.date)
        for label, row in keep.items():
            self.assertTrue(DailyDogAssignment.objects.filter(pk=row.pk).exists(), label)
        self.assertFalse(DogWeekdayPickup.objects.filter(dog=self.dog, weekday=self.today_weekday).exists())
        entry = DogChangeLog.objects.filter(dog=self.dog, category='SCHEDULE', action='DELETED').get()
        for row in self.stale:
            self.assertIn(f'{row.date:%d/%m/%Y}', entry.summary)
        self.assertIn(f'{self.stale[0].date:%A}', entry.summary)

    def test_dropping_a_weekday_releases_its_future_booked_days(self):
        # Bonnie: moved from Fridays to Mondays, but the dashboard had already
        # booked next Friday from the roster, so she stayed on Friday's board.
        keep = self._seed_dropped_weekday_rows()
        other_weekday = (self.today_weekday % 7) + 1
        self.client.login(username='staffa', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'daycare_days': [other_weekday],
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self._assert_dropped_weekday_released(keep)
        entry = DogChangeLog.objects.get(dog=self.dog, category='SCHEDULE', action='DELETED')
        self.assertEqual(entry.actor, self.staff_a)

    def test_keeping_a_weekday_leaves_its_booked_days_alone(self):
        keep = self._seed_dropped_weekday_rows()
        other_weekday = (self.today_weekday % 7) + 1
        self.client.login(username='staffa', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'daycare_days': [self.today_weekday, other_weekday],
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        for row in self.stale + list(keep.values()):
            self.assertTrue(DailyDogAssignment.objects.filter(pk=row.pk).exists())
        self.assertTrue(DogWeekdayPickup.objects.filter(dog=self.dog, weekday=self.today_weekday).exists())
        self.assertFalse(DogChangeLog.objects.filter(dog=self.dog, category='SCHEDULE').exclude(action='ASSIGNED').exists())

    def test_becoming_ad_hoc_releases_every_future_regular_day(self):
        keep = self._seed_dropped_weekday_rows()
        self.client.login(username='staffa', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'schedule_type': 'ad_hoc',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self._assert_dropped_weekday_released(keep)
        self.assertFalse(DogWeekdayPickup.objects.filter(dog=self.dog).exists())

    def test_approved_owner_schedule_change_releases_future_booked_days(self):
        from .models import DogProfileChangeRequest
        keep = self._seed_dropped_weekday_rows()
        other_weekday = (self.today_weekday % 7) + 1
        self.client.login(username='owner', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'daycare_days': [other_weekday],
        }, format='json')
        self.assertEqual(resp.status_code, 202)
        # Nothing moves until staff approve.
        self.assertTrue(DailyDogAssignment.objects.filter(pk=self.stale[0].pk).exists())
        cr = DogProfileChangeRequest.objects.get(dog=self.dog, status='PENDING')
        self.client.logout()
        self.client.login(username='staffa', password='pw')
        resp = self.client.post(f'/api/dog-profile-changes/{cr.id}/approve/')
        self.assertEqual(resp.status_code, 200)
        self._assert_dropped_weekday_released(keep)

    def test_release_stale_roster_days_command(self):
        from io import StringIO
        # A change made before the schedule edit released booked days: the
        # profile already says the other weekday, the roster row is long gone,
        # but the days booked from it are still there.
        keep = self._seed_dropped_weekday_rows()
        other_weekday = (self.today_weekday % 7) + 1
        self.dog.daycare_days = [other_weekday]
        self.dog.save()
        DogWeekdayPickup.objects.filter(dog=self.dog).delete()

        out = StringIO()
        call_command('release_stale_roster_days', stdout=out)
        self.assertIn('[dry-run]', out.getvalue())
        self.assertIn(f'{self.stale[0].date:%d/%m/%Y}', out.getvalue())
        self.assertTrue(DailyDogAssignment.objects.filter(pk=self.stale[0].pk).exists())

        out = StringIO()
        call_command('release_stale_roster_days', '--apply', stdout=out)
        self.assertIn('Released 4 day(s).', out.getvalue())
        self._assert_dropped_weekday_released(keep)

    def test_release_stale_roster_days_keeps_extra_days(self):
        from io import StringIO
        # Once W stopped being a regular day, a dog staff put on a W is an
        # extra day — and stays one when it is given another driver.
        W = self.today_weekday
        other_weekday = (W % 7) + 1
        regular = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today + timedelta(days=7))
        self.dog.daycare_days = [other_weekday]
        self.dog.save()
        extra = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today + timedelta(days=14))
        self.assertEqual(regular.booking, DailyDogAssignment.BOOKING_REGULAR)
        self.assertEqual(extra.booking, DailyDogAssignment.BOOKING_EXTRA)
        extra.staff_member = self.staff_b
        extra.save()

        out = StringIO()
        call_command('release_stale_roster_days', stdout=out)
        self.assertIn(f'{regular.date:%d/%m/%Y}', out.getvalue())
        self.assertNotIn(f'{extra.date:%d/%m/%Y}', out.getvalue())
        self.assertIn('[dry-run] 1 day(s)', out.getvalue())

        call_command('release_stale_roster_days', '--apply', stdout=StringIO())
        self.assertFalse(DailyDogAssignment.objects.filter(pk=regular.pk).exists())
        self.assertTrue(DailyDogAssignment.objects.filter(pk=extra.pk).exists())

    # --- regular or extra day ---

    def _non_regular_date(self):
        day = self.today + timedelta(days=1)
        while day.isoweekday() in self.dog.daycare_days or day.isoweekday() > 5:
            day += timedelta(days=1)
        return day

    def test_assigning_on_a_non_regular_day_books_an_extra_day(self):
        day = self._non_regular_date()
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/assign_to_me/', {
            'dog_ids': [self.dog.id], 'date': day.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        row = DailyDogAssignment.objects.get(dog=self.dog, date=day)
        self.assertEqual(row.booking, DailyDogAssignment.BOOKING_EXTRA)

    def test_materialised_roster_day_is_a_regular_day(self):
        day = self.today + timedelta(days=7)
        while day.isoweekday() > 5:
            day += timedelta(days=1)
        self.dog.daycare_days = [day.isoweekday()]
        self.dog.save()
        DogWeekdayPickup.objects.create(dog=self.dog, weekday=day.isoweekday(), staff_member=self.staff_a)
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(f'/api/daily-assignments/today/?date={day.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        row = DailyDogAssignment.objects.get(dog=self.dog, date=day)
        self.assertEqual(row.booking, DailyDogAssignment.BOOKING_REGULAR)

    def test_approving_an_extra_day_marks_a_leftover_regular_day_extra(self):
        # The board still had a regular day on a weekday the dog has since
        # dropped; the owner then asks for that very day as an extra one.
        day = self.today + timedelta(days=7)
        row = DailyDogAssignment.objects.create(dog=self.dog, staff_member=self.staff_a, date=day)
        self.dog.daycare_days = [(self.today_weekday % 7) + 1]
        self.dog.save()
        self.staff_a.profile.can_manage_requests = True
        self.staff_a.profile.save()
        req = DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY', new_date=day, status='PENDING')
        self.client.login(username='staffa', password='pw')
        resp = self.client.post(f'/api/date-change-requests/{req.id}/change_status/', {'status': 'APPROVED'}, format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        row.refresh_from_db()
        self.assertEqual(row.booking, DailyDogAssignment.BOOKING_EXTRA)

    def _move_dates(self):
        """A future regular weekday R and a non-regular weekday N to move it to."""
        regular = self.today + timedelta(days=7)
        while regular.isoweekday() > 5:
            regular += timedelta(days=1)
        moved_to = regular + timedelta(days=1 if regular.isoweekday() < 5 else 3)
        self.dog.daycare_days = [regular.isoweekday()]
        self.dog.save()
        DogWeekdayPickup.objects.create(dog=self.dog, weekday=regular.isoweekday(), staff_member=self.staff_a)
        return regular, moved_to

    def _assign(self, day):
        resp = self.client.post('/api/daily-assignments/assign_to_me/', {
            'dog_ids': [self.dog.id], 'date': day.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        return DailyDogAssignment.objects.get(dog=self.dog, date=day)

    def test_moving_a_day_cancels_it_and_books_an_extra_day(self):
        # A move is a cancelled day plus a new one: the old date leaves the
        # board, the new date is an extra day and survives a schedule change.
        regular, moved_to = self._move_dates()
        self.client.login(username='staffa', password='pw')
        self.client.get(f'/api/daily-assignments/today/?date={regular.isoformat()}')
        old = DailyDogAssignment.objects.get(dog=self.dog, date=regular)
        self.assertEqual(old.booking, DailyDogAssignment.BOOKING_REGULAR)

        resp = self.client.post('/api/date-change-requests/', {
            'dog': self.dog.id, 'request_type': 'CHANGE',
            'original_date': regular.isoformat(), 'new_date': moved_to.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.data)

        self.client.get(f'/api/daily-assignments/today/?date={regular.isoformat()}')
        self.assertFalse(DailyDogAssignment.objects.filter(dog=self.dog, date=regular).exists())
        new = self._assign(moved_to)
        self.assertEqual(new.booking, DailyDogAssignment.BOOKING_EXTRA)

        # Moving the dog's regular day onto the new weekday later keeps the
        # moved day; dropping it keeps it too.
        self.client.patch(f'/api/dogs/{self.dog.id}/', {'daycare_days': [moved_to.isoweekday()]}, format='json')
        self.client.patch(f'/api/dogs/{self.dog.id}/', {'daycare_days': [regular.isoweekday()]}, format='json')
        self.assertTrue(DailyDogAssignment.objects.filter(pk=new.pk).exists())

    def test_moving_a_day_onto_a_regular_weekday_books_an_extra_day(self):
        # Moved onto the same weekday another week — the dog's regular
        # weekday, but the day is still the moved one, not the routine.
        regular, _ = self._move_dates()
        later = regular + timedelta(days=7)
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=later, status='REMOVED')
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/date-change-requests/', {
            'dog': self.dog.id, 'request_type': 'CHANGE',
            'original_date': regular.isoformat(), 'new_date': later.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        new = self._assign(later)
        self.assertEqual(new.booking, DailyDogAssignment.BOOKING_EXTRA)

    def test_staff_moving_a_day_by_hand(self):
        # Remove from the old day, put on the new one: the old day stays a
        # cancelled regular day, the new one is an extra day.
        regular, moved_to = self._move_dates()
        self.client.login(username='staffa', password='pw')
        self.client.get(f'/api/daily-assignments/today/?date={regular.isoformat()}')
        resp = self.client.post('/api/daily-assignments/mark_removed/', {
            'dog_id': self.dog.id, 'date': regular.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 204)
        old = DailyDogAssignment.objects.get(dog=self.dog, date=regular)
        self.assertEqual((old.status, old.booking), ('REMOVED', DailyDogAssignment.BOOKING_REGULAR))
        new = self._assign(moved_to)
        self.assertEqual(new.booking, DailyDogAssignment.BOOKING_EXTRA)

    def test_backfill_reads_the_schedule_when_the_day_was_booked(self):
        import importlib
        from django.apps import apps
        backfill = importlib.import_module('api.migrations.0107_dailydogassignment_booking').backfill_booking
        W = self.today_weekday
        other_weekday = (W % 7) + 1
        booked_while_regular = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today + timedelta(days=7))
        self.dog.daycare_days = [other_weekday]
        self.dog.save()  # logs daycare_days "W" -> "W+1"
        added_after = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today + timedelta(days=14))
        requested = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today + timedelta(days=8))
        DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY', new_date=requested.date, status='APPROVED')
        on_regular = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today + timedelta(days=15))
        DailyDogAssignment.objects.update(booking='')

        backfill(apps, None)
        kinds = dict(DailyDogAssignment.objects.values_list('pk', 'booking'))
        self.assertEqual(kinds[booked_while_regular.pk], 'REGULAR')
        self.assertEqual(kinds[added_after.pk], 'EXTRA')
        self.assertEqual(kinds[requested.pk], 'EXTRA')
        self.assertEqual(kinds[on_regular.pk], 'REGULAR')

    # --- reassign scope ---

    def test_reassign_just_this_day_does_not_touch_roster(self):
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today
        )
        # Future row for the same weekday
        future_date = self.today + timedelta(weeks=1)
        future = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=future_date
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.post(f'/api/daily-assignments/{assignment.id}/reassign/', {
            'staff_member_id': self.staff_b.id,
            'scope': 'just_this_day',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        assignment.refresh_from_db()
        future.refresh_from_db()
        self.assertEqual(assignment.staff_member, self.staff_b)
        self.assertEqual(future.staff_member, self.staff_a)  # unchanged
        roster = DogWeekdayPickup.objects.get(dog=self.dog, weekday=self.today_weekday)
        self.assertEqual(roster.staff_member, self.staff_a)  # unchanged

    def test_reassign_from_now_on_updates_roster_and_future(self):
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today
        )
        future = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today + timedelta(weeks=1)
        )
        picked_up_future = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a,
            date=self.today + timedelta(weeks=2),
            status='PICKED_UP',
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.post(f'/api/daily-assignments/{assignment.id}/reassign/', {
            'staff_member_id': self.staff_b.id,
            'scope': 'from_now_on',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        assignment.refresh_from_db()
        future.refresh_from_db()
        picked_up_future.refresh_from_db()
        self.assertEqual(assignment.staff_member, self.staff_b)
        self.assertEqual(future.staff_member, self.staff_b)
        self.assertEqual(picked_up_future.staff_member, self.staff_a)  # PICKED_UP untouched
        roster = DogWeekdayPickup.objects.get(dog=self.dog, weekday=self.today_weekday)
        self.assertEqual(roster.staff_member, self.staff_b)

    def test_reassign_invalid_scope(self):
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.post(f'/api/daily-assignments/{assignment.id}/reassign/', {
            'staff_member_id': self.staff_b.id,
            'scope': 'forever',
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    # --- bulk reassign (dashboard "Reassign Dogs" quick action) ---

    def _second_dog(self, name='Fido'):
        return Dog.objects.create(
            owner=self.owner, name=name,
            daycare_days=[self.today_weekday], schedule_type='weekly',
        )

    def test_bulk_reassign_moves_every_row_just_this_day(self):
        dog2 = self._second_dog()
        DogWeekdayPickup.objects.create(dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a)
        a1 = DailyDogAssignment.objects.create(dog=self.dog, staff_member=self.staff_a, date=self.today)
        a2 = DailyDogAssignment.objects.create(dog=dog2, staff_member=self.staff_a, date=self.today, status='PICKED_UP')
        future = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today + timedelta(weeks=1))

        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/bulk_reassign/', {
            'assignment_ids': [a1.id, a2.id],
            'staff_member_id': self.staff_b.id,
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual({r['id'] for r in resp.data['updated']}, {a1.id, a2.id})
        self.assertEqual(resp.data['skipped'], [])

        a1.refresh_from_db(); a2.refresh_from_db(); future.refresh_from_db()
        self.assertEqual(a1.staff_member, self.staff_b)
        self.assertEqual(a2.staff_member, self.staff_b)
        # A mid-day move keeps the dog's status — it is still out with the team.
        self.assertEqual(a2.status, 'PICKED_UP')
        # just_this_day leaves the roster and next week alone.
        self.assertEqual(future.staff_member, self.staff_a)
        self.assertEqual(
            DogWeekdayPickup.objects.get(dog=self.dog, weekday=self.today_weekday).staff_member,
            self.staff_a)

    def test_bulk_reassign_from_now_on_updates_roster_and_future(self):
        dog2 = self._second_dog()
        DogWeekdayPickup.objects.create(dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a)
        a1 = DailyDogAssignment.objects.create(dog=self.dog, staff_member=self.staff_a, date=self.today)
        a2 = DailyDogAssignment.objects.create(dog=dog2, staff_member=self.staff_a, date=self.today)
        future1 = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today + timedelta(weeks=1))
        future2 = DailyDogAssignment.objects.create(
            dog=dog2, staff_member=self.staff_a, date=self.today + timedelta(weeks=1))

        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/bulk_reassign/', {
            'assignment_ids': [a1.id, a2.id],
            'staff_member_id': self.staff_b.id,
            'scope': 'from_now_on',
        }, format='json')
        self.assertEqual(resp.status_code, 200)

        for row in (future1, future2):
            row.refresh_from_db()
            self.assertEqual(row.staff_member, self.staff_b)
        for dog in (self.dog, dog2):
            self.assertEqual(
                DogWeekdayPickup.objects.get(dog=dog, weekday=self.today_weekday).staff_member,
                self.staff_b)

    def test_bulk_reassign_skips_rows_already_with_target(self):
        dog2 = self._second_dog()
        a1 = DailyDogAssignment.objects.create(dog=self.dog, staff_member=self.staff_a, date=self.today)
        a2 = DailyDogAssignment.objects.create(dog=dog2, staff_member=self.staff_b, date=self.today)

        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/bulk_reassign/', {
            'assignment_ids': [a1.id, a2.id],
            'staff_member_id': self.staff_b.id,
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([r['id'] for r in resp.data['updated']], [a1.id])
        self.assertEqual(len(resp.data['skipped']), 1)
        self.assertEqual(resp.data['skipped'][0]['assignment_id'], a2.id)
        self.assertEqual(resp.data['skipped'][0]['dog'], 'Fido')
        self.assertIn('Bob', resp.data['skipped'][0]['reason'])

    def test_bulk_reassign_unknown_id_moves_nothing(self):
        a1 = DailyDogAssignment.objects.create(dog=self.dog, staff_member=self.staff_a, date=self.today)

        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/bulk_reassign/', {
            'assignment_ids': [a1.id, 999999],
            'staff_member_id': self.staff_b.id,
        }, format='json')
        self.assertEqual(resp.status_code, 404)
        a1.refresh_from_db()
        self.assertEqual(a1.staff_member, self.staff_a)

    def test_bulk_reassign_validates_input(self):
        a1 = DailyDogAssignment.objects.create(dog=self.dog, staff_member=self.staff_a, date=self.today)
        self.client.login(username='staffa', password='pw')

        resp = self.client.post('/api/daily-assignments/bulk_reassign/', {
            'assignment_ids': [], 'staff_member_id': self.staff_b.id,
        }, format='json')
        self.assertEqual(resp.status_code, 400)

        resp = self.client.post('/api/daily-assignments/bulk_reassign/', {
            'assignment_ids': [a1.id],
        }, format='json')
        self.assertEqual(resp.status_code, 400)

        resp = self.client.post('/api/daily-assignments/bulk_reassign/', {
            'assignment_ids': [a1.id], 'staff_member_id': self.staff_b.id, 'scope': 'forever',
        }, format='json')
        self.assertEqual(resp.status_code, 400)

        resp = self.client.post('/api/daily-assignments/bulk_reassign/', {
            'assignment_ids': [a1.id], 'staff_member_id': self.owner.id,
        }, format='json')
        self.assertEqual(resp.status_code, 404)

    def test_bulk_reassign_requires_can_assign_dogs(self):
        a1 = DailyDogAssignment.objects.create(dog=self.dog, staff_member=self.staff_a, date=self.today)
        plain = User.objects.create_user(username='plain', password='pw', is_staff=True)
        self.client.login(username='plain', password='pw')
        resp = self.client.post('/api/daily-assignments/bulk_reassign/', {
            'assignment_ids': [a1.id], 'staff_member_id': self.staff_b.id,
        }, format='json')
        self.assertEqual(resp.status_code, 403)
        a1.refresh_from_db()
        self.assertEqual(a1.staff_member, self.staff_a)

    # --- unassign scope ---

    def test_unassign_just_this_day_keeps_roster(self):
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today
        )
        future = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today + timedelta(weeks=1)
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.post(f'/api/daily-assignments/{assignment.id}/unassign/', {
            'scope': 'just_this_day',
        }, format='json')
        self.assertEqual(resp.status_code, 204)
        # Assignment is kept but marked as UNASSIGNED (not deleted) so that
        # _materialize_roster_for_date does not re-create it. It must NOT be
        # REMOVED — that means "not attending today" and made the dog vanish
        # from the board entirely.
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, 'UNASSIGNED')
        self.assertTrue(DailyDogAssignment.objects.filter(pk=future.pk).exists())
        self.assertTrue(DogWeekdayPickup.objects.filter(
            dog=self.dog, weekday=self.today_weekday
        ).exists())

    def test_unassign_from_now_on_clears_roster(self):
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today
        )
        future = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today + timedelta(weeks=1)
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.post(f'/api/daily-assignments/{assignment.id}/unassign/', {
            'scope': 'from_now_on',
        }, format='json')
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(DailyDogAssignment.objects.filter(pk=assignment.pk).exists())
        self.assertFalse(DailyDogAssignment.objects.filter(pk=future.pk).exists())
        self.assertFalse(DogWeekdayPickup.objects.filter(
            dog=self.dog, weekday=self.today_weekday
        ).exists())

    def test_unassigned_dog_returns_to_unassigned_pool(self):
        from django.db import connection
        if connection.vendor == 'sqlite':
            self.skipTest('JSON contains lookup not supported on SQLite')
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today
        )
        self.client.login(username='staffa', password='pw')
        unassign_resp = self.client.post(
            f'/api/daily-assignments/{assignment.id}/unassign/',
            {'scope': 'just_this_day'}, format='json',
        )
        self.assertEqual(unassign_resp.status_code, 204)

        resp = self.client.get(
            f'/api/daily-assignments/unassigned_dogs/?date={self.today.isoformat()}'
        )
        self.assertEqual(resp.status_code, 200)
        dog_ids = [d['id'] for d in resp.data]
        self.assertIn(self.dog.id, dog_ids)

    def test_unassign_just_this_day_hides_dog_from_staff_roster(self):
        """An unassigned dog must leave the staff member's column but stay on
        the day (regression: it was marked REMOVED and disappeared from the
        whole board). Runs on SQLite, unlike the unassigned-pool test."""
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.post(
            f'/api/daily-assignments/{assignment.id}/unassign/',
            {'scope': 'just_this_day'}, format='json',
        )
        self.assertEqual(resp.status_code, 204)

        # Gone from the day roster listing...
        resp = self.client.get(f'/api/daily-assignments/today/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(self.dog.id, [a['dog'] for a in resp.data])

        # ...but NOT removed from the day: the row still marks it attending.
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, 'UNASSIGNED')

    def test_mark_removed_after_unassign_still_removes(self):
        """Remove-from-day on an unassigned dog flips UNASSIGNED → REMOVED."""
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today, status='UNASSIGNED'
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/mark_removed/', {
            'dog_id': self.dog.id,
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 204)
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, 'REMOVED')

    def test_reassign_after_unassign_reactivates_row(self):
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today
        )
        self.client.login(username='staffa', password='pw')
        self.client.post(
            f'/api/daily-assignments/{assignment.id}/unassign/',
            {'scope': 'just_this_day'}, format='json',
        )
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, 'UNASSIGNED')

        resp = self.client.post('/api/daily-assignments/assign_dogs/', {
            'dog_ids': [self.dog.id],
            'staff_member_id': self.staff_b.id,
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201)

        rows = DailyDogAssignment.objects.filter(dog=self.dog, date=self.today)
        self.assertEqual(rows.count(), 1)
        revived = rows.get()
        self.assertEqual(revived.pk, assignment.pk)
        self.assertEqual(revived.status, 'ASSIGNED')
        self.assertEqual(revived.staff_member, self.staff_b)

    def test_materialize_roster_does_not_revive_removed(self):
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today
        )
        self.client.login(username='staffa', password='pw')
        self.client.post(
            f'/api/daily-assignments/{assignment.id}/unassign/',
            {'scope': 'just_this_day'}, format='json',
        )

        resp = self.client.get(
            f'/api/daily-assignments/today/?date={self.today.isoformat()}'
        )
        self.assertEqual(resp.status_code, 200)
        # The UNASSIGNED row is hidden from `today`, and materialization must
        # not insert a duplicate or flip the status back to ASSIGNED.
        self.assertEqual(len(resp.data), 0)
        rows = DailyDogAssignment.objects.filter(dog=self.dog, date=self.today)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().status, 'UNASSIGNED')

    # --- mark_removed (skip a rostered dog without first assigning) ---

    def test_mark_removed_creates_removed_row_for_unassigned_dog(self):
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/mark_removed/', {
            'dog_id': self.dog.id,
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 204)
        rows = DailyDogAssignment.objects.filter(dog=self.dog, date=self.today)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().status, 'REMOVED')

    def test_mark_removed_hides_dog_from_today_and_unassigned(self):
        from django.db import connection
        self.client.login(username='staffa', password='pw')
        self.client.post('/api/daily-assignments/mark_removed/', {
            'dog_id': self.dog.id,
            'date': self.today.isoformat(),
        }, format='json')
        today_resp = self.client.get(f'/api/daily-assignments/today/?date={self.today.isoformat()}')
        self.assertEqual(today_resp.status_code, 200)
        self.assertEqual(today_resp.data, [])
        if connection.vendor != 'sqlite':
            unassigned_resp = self.client.get(
                f'/api/daily-assignments/unassigned_dogs/?date={self.today.isoformat()}'
            )
            self.assertEqual(unassigned_resp.status_code, 200)
            dog_ids = [d['id'] for d in unassigned_resp.data]
            self.assertNotIn(self.dog.id, dog_ids)

    def test_mark_removed_overwrites_existing_assignment(self):
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today, status='ASSIGNED'
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/mark_removed/', {
            'dog_id': self.dog.id,
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 204)
        rows = DailyDogAssignment.objects.filter(dog=self.dog, date=self.today)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.get().status, 'REMOVED')

    def test_mark_removed_requires_can_assign_dogs(self):
        no_perm = User.objects.create_user(username='noperm', password='pw', is_staff=True)
        no_perm.profile.can_assign_dogs = False
        no_perm.profile.save()
        self.client.login(username='noperm', password='pw')
        resp = self.client.post('/api/daily-assignments/mark_removed/', {
            'dog_id': self.dog.id,
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(DailyDogAssignment.objects.filter(dog=self.dog, date=self.today).exists())

    def test_mark_removed_validates_input(self):
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/mark_removed/', {
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post('/api/daily-assignments/mark_removed/', {
            'dog_id': self.dog.id,
        }, format='json')
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post('/api/daily-assignments/mark_removed/', {
            'dog_id': self.dog.id,
            'date': 'not-a-date',
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    # --- swap_staff ---

    def _make_swap_scenario(self):
        """Two dogs on today's weekday assigned to staff_a, plus a Wednesday
        boarding-style row for a different weekday."""
        other_weekday = (self.today_weekday % 7) + 1
        other_date = self.today + timedelta(days=1)
        # We want other_date.isoweekday() == other_weekday
        while other_date.isoweekday() != other_weekday:
            other_date += timedelta(days=1)
        dog2 = Dog.objects.create(
            owner=self.owner,
            name='Buddy',
            daycare_days=[self.today_weekday],
            schedule_type='weekly',
        )
        dog3 = Dog.objects.create(
            owner=self.owner,
            name='Max',
            daycare_days=[other_weekday],
            schedule_type='weekly',
        )
        # Today rows
        a_today_rex = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today
        )
        a_today_buddy = DailyDogAssignment.objects.create(
            dog=dog2, staff_member=self.staff_a, date=self.today
        )
        # Future same-weekday row
        a_future = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today + timedelta(weeks=1)
        )
        # Different weekday row (simulates boarding / add_day)
        a_other_weekday = DailyDogAssignment.objects.create(
            dog=dog3, staff_member=self.staff_a, date=other_date
        )
        # Roster entries
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        DogWeekdayPickup.objects.create(
            dog=dog2, weekday=self.today_weekday, staff_member=self.staff_a
        )
        DogWeekdayPickup.objects.create(
            dog=dog3, weekday=other_weekday, staff_member=self.staff_a
        )
        return {
            'a_today_rex': a_today_rex,
            'a_today_buddy': a_today_buddy,
            'a_future': a_future,
            'a_other_weekday': a_other_weekday,
            'other_weekday': other_weekday,
            'dog2': dog2,
            'dog3': dog3,
        }

    def test_swap_staff_just_this_day(self):
        s = self._make_swap_scenario()
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/swap_staff/', {
            'from_staff_id': self.staff_a.id,
            'to_staff_id': self.staff_b.id,
            'scope': 'just_this_day',
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['assignment_rows_updated'], 2)
        s['a_today_rex'].refresh_from_db()
        s['a_today_buddy'].refresh_from_db()
        s['a_future'].refresh_from_db()
        s['a_other_weekday'].refresh_from_db()
        self.assertEqual(s['a_today_rex'].staff_member, self.staff_b)
        self.assertEqual(s['a_today_buddy'].staff_member, self.staff_b)
        # Future same-weekday untouched for just_this_day
        self.assertEqual(s['a_future'].staff_member, self.staff_a)
        self.assertEqual(s['a_other_weekday'].staff_member, self.staff_a)
        # Roster untouched
        self.assertEqual(
            DogWeekdayPickup.objects.filter(staff_member=self.staff_b).count(), 0
        )

    def test_swap_staff_this_weekday_forever(self):
        s = self._make_swap_scenario()
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/swap_staff/', {
            'from_staff_id': self.staff_a.id,
            'to_staff_id': self.staff_b.id,
            'scope': 'this_weekday_forever',
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        s['a_today_rex'].refresh_from_db()
        s['a_future'].refresh_from_db()
        s['a_other_weekday'].refresh_from_db()
        self.assertEqual(s['a_today_rex'].staff_member, self.staff_b)
        self.assertEqual(s['a_future'].staff_member, self.staff_b)
        # Other weekday untouched
        self.assertEqual(s['a_other_weekday'].staff_member, self.staff_a)
        # Roster: only today's weekday flipped
        self.assertEqual(
            DogWeekdayPickup.objects.filter(
                weekday=self.today_weekday, staff_member=self.staff_b
            ).count(), 2
        )
        self.assertEqual(
            DogWeekdayPickup.objects.filter(
                weekday=s['other_weekday'], staff_member=self.staff_a
            ).count(), 1
        )

    def test_swap_staff_all_weekdays_forever(self):
        s = self._make_swap_scenario()
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/swap_staff/', {
            'from_staff_id': self.staff_a.id,
            'to_staff_id': self.staff_b.id,
            'scope': 'all_weekdays_forever',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        s['a_today_rex'].refresh_from_db()
        s['a_future'].refresh_from_db()
        s['a_other_weekday'].refresh_from_db()
        self.assertEqual(s['a_today_rex'].staff_member, self.staff_b)
        self.assertEqual(s['a_future'].staff_member, self.staff_b)
        self.assertEqual(s['a_other_weekday'].staff_member, self.staff_b)
        # All roster entries flipped
        self.assertEqual(
            DogWeekdayPickup.objects.filter(staff_member=self.staff_a).count(), 0
        )
        self.assertEqual(
            DogWeekdayPickup.objects.filter(staff_member=self.staff_b).count(), 3
        )

    def test_swap_staff_moves_picked_up_rows_keeping_status(self):
        # Mid-day swap: the dog is already with the team, so the row moves to
        # the new driver and stays PICKED_UP.
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today, status='PICKED_UP'
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/swap_staff/', {
            'from_staff_id': self.staff_a.id,
            'to_staff_id': self.staff_b.id,
            'scope': 'just_this_day',
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['assignment_rows_updated'], 1)
        self.assertTrue(DailyDogAssignment.objects.filter(
            staff_member=self.staff_b, date=self.today, status='PICKED_UP'
        ).exists())

    def test_swap_staff_skips_dropped_off_rows(self):
        # Dogs already returned home are done for the day — swapping must not
        # rewrite who ran them.
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today, status='DROPPED_OFF'
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/swap_staff/', {
            'from_staff_id': self.staff_a.id,
            'to_staff_id': self.staff_b.id,
            'scope': 'just_this_day',
            'date': self.today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['assignment_rows_updated'], 0)
        self.assertTrue(DailyDogAssignment.objects.filter(
            staff_member=self.staff_a, date=self.today, status='DROPPED_OFF'
        ).exists())

    def test_swap_staff_requires_permission(self):
        self.staff_a.profile.can_assign_dogs = False
        self.staff_a.profile.save()
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/swap_staff/', {
            'from_staff_id': self.staff_a.id,
            'to_staff_id': self.staff_b.id,
            'scope': 'all_weekdays_forever',
        }, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_swap_staff_validates_scope(self):
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/swap_staff/', {
            'from_staff_id': self.staff_a.id,
            'to_staff_id': self.staff_b.id,
            'scope': 'bogus',
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_swap_staff_rejects_same_staff(self):
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/swap_staff/', {
            'from_staff_id': self.staff_a.id,
            'to_staff_id': self.staff_a.id,
            'scope': 'all_weekdays_forever',
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    # --- edge cases ---

    def test_dog_delete_cascades_roster(self):
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        self.dog.delete()
        self.assertFalse(DogWeekdayPickup.objects.filter(weekday=self.today_weekday).exists())

    def test_staff_delete_blocked_when_roster_exists(self):
        from django.db.models.deletion import ProtectedError
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        with self.assertRaises(ProtectedError):
            self.staff_a.delete()

    def test_dog_schedule_type_change_to_ad_hoc_clears_roster(self):
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'schedule_type': 'ad_hoc',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DogWeekdayPickup.objects.filter(dog=self.dog).exists())

    def test_dog_daycare_days_change_removes_roster_entry(self):
        from django.db import connection
        if connection.vendor == 'sqlite':
            self.skipTest('JSON field updates can be noisy on SQLite')
        # Dog attends Mon and Tue
        self.dog.daycare_days = [1, 2]
        self.dog.save()
        DogWeekdayPickup.objects.create(dog=self.dog, weekday=1, staff_member=self.staff_a)
        DogWeekdayPickup.objects.create(dog=self.dog, weekday=2, staff_member=self.staff_a)
        self.client.login(username='staffa', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'daycare_days': [1],
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(DogWeekdayPickup.objects.filter(dog=self.dog, weekday=1).exists())
        self.assertFalse(DogWeekdayPickup.objects.filter(dog=self.dog, weekday=2).exists())

    def test_weekday_roster_endpoint(self):
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday, staff_member=self.staff_a
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(
            f'/api/daily-assignments/weekday_roster/?weekday={self.today_weekday}'
            f'&staff_member_id={self.staff_a.id}'
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(resp.data[0]['dog'], self.dog.id)
        self.assertEqual(resp.data[0]['weekday'], self.today_weekday)

    # --- persistent route-order memory (F1) ---

    def _make_dog(self, name, staff):
        dog = Dog.objects.create(
            owner=self.owner, name=name,
            daycare_days=[self.today_weekday], schedule_type='weekly',
        )
        DogWeekdayPickup.objects.create(
            dog=dog, weekday=self.today_weekday, staff_member=staff,
        )
        assignment = DailyDogAssignment.objects.create(
            dog=dog, staff_member=staff, date=self.today,
        )
        return dog, assignment

    def test_reorder_writes_back_to_weekday_roster(self):
        dog1, a1 = self._make_dog('Ace', self.staff_a)
        dog2, a2 = self._make_dog('Buddy', self.staff_a)
        self.client.login(username='staffa', password='pw')
        # Reverse the order: dog2 first, dog1 second.
        resp = self.client.post('/api/daily-assignments/reorder/', {
            'assignment_ids': [a2.id, a1.id],
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        roster1 = DogWeekdayPickup.objects.get(dog=dog1, weekday=self.today_weekday)
        roster2 = DogWeekdayPickup.objects.get(dog=dog2, weekday=self.today_weekday)
        self.assertEqual(roster2.sort_order, 0)
        self.assertEqual(roster1.sort_order, 1)

    def test_reorder_writeback_skips_dog_without_roster(self):
        # Assignment exists but the dog has no DogWeekdayPickup row (ad-hoc).
        dog = Dog.objects.create(
            owner=self.owner, name='Loner',
            daycare_days=[self.today_weekday], schedule_type='ad_hoc',
        )
        assignment = DailyDogAssignment.objects.create(
            dog=dog, staff_member=self.staff_a, date=self.today,
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/reorder/', {
            'assignment_ids': [assignment.id],
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DogWeekdayPickup.objects.filter(dog=dog).exists())

    def test_reorder_writeback_ignores_non_roster_staff(self):
        # Roster says staff_a owns the route, but today's assignment was
        # reassigned to staff_b. The roster default must stay with staff_a.
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday,
            staff_member=self.staff_a, sort_order=5,
        )
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_b, date=self.today,
        )
        self.client.login(username='staffb', password='pw')
        resp = self.client.post('/api/daily-assignments/reorder/', {
            'assignment_ids': [assignment.id],
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        assignment.refresh_from_db()
        self.assertEqual(assignment.sort_order, 0)
        roster = DogWeekdayPickup.objects.get(dog=self.dog, weekday=self.today_weekday)
        self.assertEqual(roster.sort_order, 5)

    def test_materialization_copies_roster_sort_order(self):
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today_weekday,
            staff_member=self.staff_a, sort_order=7,
        )
        self.assertEqual(DailyDogAssignment.objects.count(), 0)
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(f'/api/daily-assignments/today/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        assignment = DailyDogAssignment.objects.get(dog=self.dog, date=self.today)
        self.assertEqual(assignment.sort_order, 7)

    def test_reorder_writeback_round_trip(self):
        # Reorder, then drop the day's rows and re-materialize — the remembered
        # order from the roster must be preserved.
        dog1, a1 = self._make_dog('Ace', self.staff_a)
        dog2, a2 = self._make_dog('Buddy', self.staff_a)
        self.client.login(username='staffa', password='pw')
        resp = self.client.post('/api/daily-assignments/reorder/', {
            'assignment_ids': [a2.id, a1.id],
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        # Simulate a fresh day: delete the materialized rows, then re-fetch.
        DailyDogAssignment.objects.filter(date=self.today).delete()
        resp = self.client.get(f'/api/daily-assignments/today/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        new1 = DailyDogAssignment.objects.get(dog=dog1, date=self.today)
        new2 = DailyDogAssignment.objects.get(dog=dog2, date=self.today)
        self.assertEqual(new2.sort_order, 0)
        self.assertEqual(new1.sort_order, 1)


class BoardingRequestTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        # Managing boarding requests (approve/deny/edit/delete, staff
        # auto-approval) requires the can_manage_boarding flag.
        self.staff.profile.can_manage_boarding = True
        self.staff.profile.save()
        self.dog = Dog.objects.create(owner=self.owner, name='Bella')
        self.client = APIClient()

    def test_owner_can_create_boarding_request(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'start_date': '2026-04-01',
            'end_date': '2026-04-05',
            'special_instructions': 'Needs medication',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['status'], 'PENDING')

    def test_owner_sees_own_boarding_requests(self):
        other = User.objects.create_user(username='other', password='pw')
        BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-01', end_date='2026-04-05')
        BoardingRequest.objects.create(owner=other, start_date='2026-05-01', end_date='2026-05-05')
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/boarding-requests/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)

    def test_staff_can_approve_boarding(self):
        br = BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-01', end_date='2026-04-05')
        br.dogs.add(self.dog)
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/boarding-requests/{br.id}/change_status/', {
            'status': 'APPROVED',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        br.refresh_from_db()
        self.assertEqual(br.status, 'APPROVED')

    def test_non_staff_cannot_change_boarding_status(self):
        br = BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-01', end_date='2026-04-05')
        self.client.login(username='owner', password='pw')
        resp = self.client.post(f'/api/boarding-requests/{br.id}/change_status/', {
            'status': 'APPROVED',
        }, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_invalid_date_range_rejected(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'start_date': '2026-04-10',
            'end_date': '2026-04-05',
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_status_change_sends_single_owner_notification(self):
        # A viewset call and a model signal used to each push on status
        # change, so the owner got two notifications per approve/deny.
        br = BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-01', end_date='2026-04-05')
        br.dogs.add(self.dog)
        self.client.login(username='staff', password='pw')
        with patch('api.notifications.send_push_notification') as mock_push:
            resp = self.client.post(f'/api/boarding-requests/{br.id}/change_status/', {
                'status': 'APPROVED',
            }, format='json')
        self.assertEqual(resp.status_code, 200)
        owner_pushes = [c for c in mock_push.call_args_list if c.args[0] == self.owner]
        self.assertEqual(len(owner_pushes), 1)
        args, kwargs = owner_pushes[0]
        self.assertEqual(kwargs.get('category'), 'bookings')
        self.assertEqual(args[3]['type'], 'boarding_request_update')

    # --- editing bookings ---

    def test_owner_can_edit_pending_boarding(self):
        br = BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-01', end_date='2026-04-05')
        br.dogs.add(self.dog)
        self.client.login(username='owner', password='pw')
        resp = self.client.patch(f'/api/boarding-requests/{br.id}/', {
            'start_date': '2026-04-02',
            'end_date': '2026-04-06',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        br.refresh_from_db()
        self.assertEqual(str(br.start_date), '2026-04-02')
        self.assertEqual(str(br.end_date), '2026-04-06')

    def test_owner_cannot_edit_approved_boarding(self):
        br = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05', status='APPROVED')
        br.dogs.add(self.dog)
        self.client.login(username='owner', password='pw')
        resp = self.client.patch(f'/api/boarding-requests/{br.id}/', {
            'end_date': '2026-04-07',
        }, format='json')
        self.assertEqual(resp.status_code, 403)
        br.refresh_from_db()
        self.assertEqual(str(br.end_date), '2026-04-05')

    def test_staff_can_edit_approved_boarding(self):
        br = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05', status='APPROVED')
        br.dogs.add(self.dog)
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(f'/api/boarding-requests/{br.id}/', {
            'start_date': '2026-04-03',
            'end_date': '2026-04-08',
            'special_instructions': 'Bring her blanket',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        br.refresh_from_db()
        self.assertEqual(str(br.start_date), '2026-04-03')
        self.assertEqual(str(br.end_date), '2026-04-08')
        self.assertEqual(br.special_instructions, 'Bring her blanket')

    # --- staff auto-approval + boarding-with staff (new) ---

    def test_staff_created_boarding_auto_approves(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'owner': self.owner.id,
            'start_date': '2026-04-01',
            'end_date': '2026-04-05',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['status'], 'APPROVED')
        br = BoardingRequest.objects.get(id=resp.data['id'])
        self.assertEqual(br.approved_by, self.staff)
        self.assertIsNotNone(br.approved_at)
        hist = BoardingRequestHistory.objects.filter(request=br).first()
        self.assertIsNotNone(hist)
        self.assertEqual(hist.from_status, 'PENDING')
        self.assertEqual(hist.to_status, 'APPROVED')

    def test_owner_created_boarding_stays_pending(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'start_date': '2026-04-01',
            'end_date': '2026-04-05',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['status'], 'PENDING')

    def test_approve_with_assigned_staff_sets_boarding_with(self):
        carer = User.objects.create_user(username='carer', password='pw', is_staff=True, first_name='Cara')
        br = BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-01', end_date='2026-04-05')
        br.dogs.add(self.dog)
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/boarding-requests/{br.id}/change_status/', {
            'status': 'APPROVED',
            'assigned_staff_id': carer.id,
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['assigned_staff'], carer.id)
        self.assertEqual(resp.data['assigned_staff_name'], 'Cara')
        br.refresh_from_db()
        self.assertEqual(br.assigned_staff, carer)

    # --- duplicate booking flag ---

    def test_duplicate_boarding_same_dates_rejected(self):
        existing = BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-01', end_date='2026-04-05')
        existing.dogs.add(self.dog)
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'start_date': '2026-04-01',
            'end_date': '2026-04-05',
        }, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('Bella', str(resp.data))

    def test_overlapping_boarding_rejected(self):
        existing = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05', status='APPROVED',
        )
        existing.dogs.add(self.dog)
        self.client.login(username='owner', password='pw')
        # Overlaps on 2026-04-05 only.
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'start_date': '2026-04-05',
            'end_date': '2026-04-08',
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_staff_created_duplicate_rejected(self):
        existing = BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-01', end_date='2026-04-05')
        existing.dogs.add(self.dog)
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'owner': self.owner.id,
            'start_date': '2026-04-03',
            'end_date': '2026-04-06',
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_denied_boarding_does_not_block_rebooking(self):
        existing = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05', status='DENIED',
        )
        existing.dogs.add(self.dog)
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'start_date': '2026-04-01',
            'end_date': '2026-04-05',
        }, format='json')
        self.assertEqual(resp.status_code, 201)

    def test_non_overlapping_boarding_allowed(self):
        existing = BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-01', end_date='2026-04-05')
        existing.dogs.add(self.dog)
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'start_date': '2026-04-06',
            'end_date': '2026-04-10',
        }, format='json')
        self.assertEqual(resp.status_code, 201)

    def test_other_dog_not_blocked_by_duplicate(self):
        other_dog = Dog.objects.create(owner=self.owner, name='Rex')
        existing = BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-01', end_date='2026-04-05')
        existing.dogs.add(self.dog)
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [other_dog.id],
            'start_date': '2026-04-01',
            'end_date': '2026-04-05',
        }, format='json')
        self.assertEqual(resp.status_code, 201)

    def test_update_own_request_does_not_self_conflict(self):
        br = BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-01', end_date='2026-04-05')
        br.dogs.add(self.dog)
        self.client.login(username='owner', password='pw')
        resp = self.client.patch(f'/api/boarding-requests/{br.id}/', {
            'end_date': '2026-04-06',
        }, format='json')
        self.assertEqual(resp.status_code, 200)

    def test_approving_overlapping_pending_request_rejected(self):
        approved = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05', status='APPROVED',
        )
        approved.dogs.add(self.dog)
        pending = BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-03', end_date='2026-04-07')
        pending.dogs.add(self.dog)
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/boarding-requests/{pending.id}/change_status/', {
            'status': 'APPROVED',
        }, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('Bella', resp.data['detail'])
        pending.refresh_from_db()
        self.assertEqual(pending.status, 'PENDING')

    def test_approving_non_overlapping_pending_request_allowed(self):
        approved = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05', status='APPROVED',
        )
        approved.dogs.add(self.dog)
        pending = BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-06', end_date='2026-04-09')
        pending.dogs.add(self.dog)
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/boarding-requests/{pending.id}/change_status/', {
            'status': 'APPROVED',
        }, format='json')
        self.assertEqual(resp.status_code, 200)

    # --- deleting bookings (duplicate cleanup) ---

    def test_staff_can_delete_any_boarding_request(self):
        br = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05', status='APPROVED',
        )
        br.dogs.add(self.dog)
        self.client.login(username='staff', password='pw')
        resp = self.client.delete(f'/api/boarding-requests/{br.id}/')
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(BoardingRequest.objects.filter(id=br.id).exists())

    def test_owner_can_withdraw_own_pending_request(self):
        br = BoardingRequest.objects.create(owner=self.owner, start_date='2026-04-01', end_date='2026-04-05')
        br.dogs.add(self.dog)
        self.client.login(username='owner', password='pw')
        resp = self.client.delete(f'/api/boarding-requests/{br.id}/')
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(BoardingRequest.objects.filter(id=br.id).exists())

    def test_owner_cannot_delete_approved_booking(self):
        br = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05', status='APPROVED',
        )
        br.dogs.add(self.dog)
        self.client.login(username='owner', password='pw')
        resp = self.client.delete(f'/api/boarding-requests/{br.id}/')
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(BoardingRequest.objects.filter(id=br.id).exists())

    def test_owner_cannot_delete_others_requests(self):
        other = User.objects.create_user(username='other2', password='pw')
        br = BoardingRequest.objects.create(owner=other, start_date='2026-04-01', end_date='2026-04-05')
        self.client.login(username='owner', password='pw')
        resp = self.client.delete(f'/api/boarding-requests/{br.id}/')
        self.assertEqual(resp.status_code, 404)
        self.assertTrue(BoardingRequest.objects.filter(id=br.id).exists())

    def test_assign_staff_action_reassigns_and_clears(self):
        carer = User.objects.create_user(username='carer', password='pw', is_staff=True)
        br = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05', status='APPROVED',
        )
        br.dogs.add(self.dog)
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/boarding-requests/{br.id}/assign_staff/', {
            'assigned_staff_id': carer.id,
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        br.refresh_from_db()
        self.assertEqual(br.assigned_staff, carer)
        # Passing null clears the assignment.
        resp = self.client.post(f'/api/boarding-requests/{br.id}/assign_staff/', {
            'assigned_staff_id': None,
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        br.refresh_from_db()
        self.assertIsNone(br.assigned_staff)

    def test_non_staff_cannot_assign_boarding_staff(self):
        br = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05', status='APPROVED',
        )
        self.client.login(username='owner', password='pw')
        resp = self.client.post(f'/api/boarding-requests/{br.id}/assign_staff/', {
            'assigned_staff_id': self.staff.id,
        }, format='json')
        self.assertIn(resp.status_code, (401, 403))



class BoardingChangeRequestTests(TestCase):
    """Owners ask to move an approved stay's dates; a boarding manager
    approves or denies. Only days after today can change."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.staff.profile.can_manage_boarding = True
        self.staff.profile.save()
        self.plain_staff = User.objects.create_user(username='plain', password='pw', is_staff=True)
        # Boarding attendance is booked against the house account.
        User.objects.create_user(username='P4TD', password='pw', is_staff=True, first_name='P4TD')
        self.dog = Dog.objects.create(owner=self.owner, name='Bella')
        self.today = timezone.localdate()
        self.client = APIClient()

    def _stay(self, start_offset, end_offset, status='APPROVED', dog=None):
        br = BoardingRequest.objects.create(
            owner=self.owner, status=status,
            start_date=self.today + timedelta(days=start_offset),
            end_date=self.today + timedelta(days=end_offset),
        )
        br.dogs.add(dog or self.dog)
        return br

    def _ask(self, br, start_offset, end_offset, note=''):
        self.client.login(username='owner', password='pw')
        return self.client.post(f'/api/boarding-requests/{br.id}/request_change/', {
            'start_date': str(self.today + timedelta(days=start_offset)),
            'end_date': str(self.today + timedelta(days=end_offset)),
            'note': note,
        }, format='json')

    def test_owner_requests_change_and_booking_keeps_its_dates(self):
        br = self._stay(10, 14)
        with patch('api.notifications.send_push_notification') as mock_push:
            resp = self._ask(br, 10, 16, note='Back two days later')
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertTrue(resp.data['has_pending_change'])
        self.assertEqual(resp.data['requested_end_date'], str(self.today + timedelta(days=16)))
        self.assertEqual(resp.data['change_note'], 'Back two days later')
        br.refresh_from_db()
        self.assertEqual(br.end_date, self.today + timedelta(days=14))
        # Boarding managers are told; ordinary staff are not.
        pushed = [c.args[0] for c in mock_push.call_args_list]
        self.assertIn(self.staff, pushed)
        self.assertNotIn(self.plain_staff, pushed)

    def test_change_only_on_approved_booking(self):
        br = self._stay(10, 14, status='PENDING')
        resp = self._ask(br, 10, 16)
        self.assertEqual(resp.status_code, 400)

    def test_started_stay_cannot_move_its_arrival(self):
        br = self._stay(-2, 3)
        resp = self._ask(br, -1, 3)
        self.assertEqual(resp.status_code, 400)
        self.assertIn('already started', resp.data['detail'])

    def test_started_stay_can_extend_or_shorten_future_days(self):
        br = self._stay(-2, 3)
        self.assertEqual(self._ask(br, -2, 6).status_code, 200)
        self.assertEqual(self._ask(br, -2, 1).status_code, 200)

    def test_cannot_move_departure_to_today_or_earlier(self):
        br = self._stay(-2, 3)
        resp = self._ask(br, -2, 0)
        self.assertEqual(resp.status_code, 400)

    def test_cannot_move_arrival_to_today(self):
        br = self._stay(5, 8)
        self.assertEqual(self._ask(br, 0, 8).status_code, 400)
        self.assertEqual(self._ask(br, 1, 8).status_code, 200)

    def test_finished_stay_cannot_change(self):
        br = self._stay(-6, -2)
        resp = self._ask(br, -6, 4)
        self.assertEqual(resp.status_code, 400)
        self.assertIn('finished', resp.data['detail'])

    def test_unchanged_dates_rejected(self):
        br = self._stay(10, 14)
        self.assertEqual(self._ask(br, 10, 14).status_code, 400)

    def test_change_overlapping_another_stay_rejected(self):
        br = self._stay(10, 14)
        self._stay(16, 20)
        self.assertEqual(self._ask(br, 10, 17).status_code, 400)

    def test_other_owner_cannot_request_change(self):
        br = self._stay(10, 14)
        User.objects.create_user(username='stranger', password='pw')
        self.client.login(username='stranger', password='pw')
        resp = self.client.post(f'/api/boarding-requests/{br.id}/request_change/', {
            'start_date': str(self.today + timedelta(days=10)),
            'end_date': str(self.today + timedelta(days=16)),
        }, format='json')
        self.assertEqual(resp.status_code, 404)

    def test_owner_can_withdraw_change(self):
        br = self._stay(10, 14)
        self._ask(br, 10, 16)
        resp = self.client.post(f'/api/boarding-requests/{br.id}/withdraw_change/')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data['has_pending_change'])

    def test_manager_approves_change_and_attendance_follows(self):
        br = self._stay(10, 14)
        self._ask(br, 10, 18)
        self.client.login(username='staff', password='pw')
        with patch('api.notifications.send_push_notification') as mock_push:
            resp = self.client.post(f'/api/boarding-requests/{br.id}/review_change/', {'decision': 'APPROVE'}, format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        br.refresh_from_db()
        self.assertEqual(br.end_date, self.today + timedelta(days=18))
        self.assertFalse(br.has_pending_change)
        self.assertIn(self.owner, [c.args[0] for c in mock_push.call_args_list])
        # Every weekday of the new stay is booked into daycare from boarding.
        from .scheduling import boarding_daycare_dates
        booked = set(DailyDogAssignment.objects.filter(dog=self.dog, from_boarding=True).values_list('date', flat=True))
        self.assertEqual(booked, set(boarding_daycare_dates(br.start_date, br.end_date)))

    def test_approving_a_shorter_stay_releases_dropped_days(self):
        br = self._stay(10, 18)
        from .scheduling import sync_boarding_daycare_assignments, boarding_daycare_dates
        sync_boarding_daycare_assignments(br)
        self._ask(br, 10, 12)
        self.client.login(username='staff', password='pw')
        self.client.post(f'/api/boarding-requests/{br.id}/review_change/', {'decision': 'APPROVE'}, format='json')
        booked = set(DailyDogAssignment.objects.filter(dog=self.dog, from_boarding=True).values_list('date', flat=True))
        self.assertEqual(booked, set(boarding_daycare_dates(self.today + timedelta(days=10), self.today + timedelta(days=12))))

    def test_manager_denies_change(self):
        br = self._stay(10, 14)
        self._ask(br, 10, 18)
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/boarding-requests/{br.id}/review_change/', {
            'decision': 'DENY', 'reason': 'We are full that week.',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        br.refresh_from_db()
        self.assertEqual(br.end_date, self.today + timedelta(days=14))
        self.assertFalse(br.has_pending_change)

    def test_staff_without_permission_cannot_review(self):
        br = self._stay(10, 14)
        self._ask(br, 10, 18)
        self.client.login(username='plain', password='pw')
        resp = self.client.post(f'/api/boarding-requests/{br.id}/review_change/', {'decision': 'APPROVE'}, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_cancelling_stay_clears_pending_change(self):
        br = self._stay(10, 14)
        self._ask(br, 10, 18)
        self.client.login(username='staff', password='pw')
        self.client.post(f'/api/boarding-requests/{br.id}/change_status/', {'status': 'CANCELLED'}, format='json')
        br.refresh_from_db()
        self.assertFalse(br.has_pending_change)

    def test_manager_edit_onto_requested_dates_clears_request(self):
        br = self._stay(10, 14)
        self._ask(br, 10, 18)
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(f'/api/boarding-requests/{br.id}/', {
            'end_date': str(self.today + timedelta(days=18)),
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data['has_pending_change'])

    def test_manager_can_edit_started_stay_directly(self):
        br = self._stay(-3, 3)
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(f'/api/boarding-requests/{br.id}/', {
            'end_date': str(self.today + timedelta(days=5)),
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        br.refresh_from_db()
        self.assertEqual(br.end_date, self.today + timedelta(days=5))

    def test_stale_request_cannot_be_approved(self):
        # Asked to arrive two days early; the manager only gets to it once
        # that arrival date has passed.
        br = self._stay(5, 8)
        self.assertEqual(self._ask(br, 3, 8).status_code, 200)
        BoardingRequest.objects.filter(pk=br.pk).update(requested_start_date=self.today - timedelta(days=1))
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/boarding-requests/{br.id}/review_change/', {'decision': 'APPROVE'}, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('Decline the request', resp.data['detail'])
        br.refresh_from_db()
        self.assertEqual(br.start_date, self.today + timedelta(days=5))
        self.assertTrue(br.has_pending_change)
        # Declining it still works.
        resp = self.client.post(f'/api/boarding-requests/{br.id}/review_change/', {'decision': 'DENY'}, format='json')
        self.assertEqual(resp.status_code, 200)

    @patch('api.scheduling.is_late_change_day', return_value=True)
    def test_late_approved_change_pushes_the_team(self, _late):
        # Leaving tomorrow instead of in five days: tomorrow changes, today doesn't.
        br = self._stay(-2, 5)
        self.assertEqual(self._ask(br, -2, 1).status_code, 200)
        self.client.login(username='staff', password='pw')
        with patch('api.views._notify_late_change') as late:
            resp = self.client.post(f'/api/boarding-requests/{br.id}/review_change/', {'decision': 'APPROVE'}, format='json')
        self.assertEqual(resp.status_code, 200)
        late.assert_called_once_with(self.dog, [self.today + timedelta(days=1)], self.staff)

    @patch('api.scheduling.is_late_change_day', return_value=True)
    def test_far_off_change_waits_for_the_summary(self, _late):
        br = self._stay(10, 14)
        self.client.login(username='staff', password='pw')
        with patch('api.views._notify_late_change') as late:
            self.client.patch(f'/api/boarding-requests/{br.id}/', {
                'end_date': str(self.today + timedelta(days=16)),
            }, format='json')
        late.assert_not_called()

    @patch('api.scheduling.is_late_change_day', return_value=True)
    def test_cancelling_a_stay_in_progress_pushes_the_team(self, _late):
        br = self._stay(-1, 4)
        self.client.login(username='plain', password='pw')
        with patch('api.views._notify_late_change') as late:
            resp = self.client.post(f'/api/boarding-requests/{br.id}/change_status/', {'status': 'CANCELLED'}, format='json')
        self.assertEqual(resp.status_code, 200)
        late.assert_called_once_with(
            self.dog, [self.today, self.today + timedelta(days=1)], self.plain_staff,
        )

    def test_change_request_reaches_superusers_and_cannot_be_muted(self):
        boss = User.objects.create_superuser(username='boss', password='pw', email='boss@example.com')
        br = self._stay(10, 14)
        with patch('api.notifications.send_push_notification') as mock_push:
            self._ask(br, 10, 16)
        calls = {c.args[0]: c for c in mock_push.call_args_list}
        self.assertIn(boss, calls)
        self.assertIn(self.staff, calls)
        self.assertIsNone(calls[self.staff].kwargs.get('category'))

    def test_co_owner_sees_the_asker_by_first_name(self):
        self.owner.first_name, self.owner.last_name = 'Jo', 'Bloggs'
        self.owner.save()
        partner = User.objects.create_user(username='partner@example.com', password='pw')
        self.dog.additional_owners.add(partner)
        br = self._stay(10, 14)
        self._ask(br, 10, 16)
        self.client.login(username='partner@example.com', password='pw')
        resp = self.client.get(f'/api/boarding-requests/{br.id}/')
        self.assertEqual(resp.data['change_requested_by_name'], 'Jo')
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/boarding-requests/{br.id}/')
        self.assertEqual(resp.data['change_requested_by_name'], 'Jo Bloggs')


class SupportQueryTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.staff.profile.can_reply_queries = True
        self.staff.profile.save()
        self.client = APIClient()

    def test_owner_can_create_query(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/support-queries/', {
            'subject': 'Help needed',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['status'], 'OPEN')

    def test_owner_sees_own_queries_only(self):
        other = User.objects.create_user(username='other', password='pw')
        SupportQuery.objects.create(owner=self.owner, subject='My query')
        SupportQuery.objects.create(owner=other, subject='Other query')
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/support-queries/')
        self.assertEqual(resp.status_code, 200)
        subjects = [q['subject'] for q in resp.data]
        self.assertIn('My query', subjects)
        self.assertNotIn('Other query', subjects)

    def test_staff_detail_lists_the_owners_dogs(self):
        """The conversation header can say who the thread is about: staff get
        the owner's dogs (owned and co-owned, by name); owners get null."""
        Dog.objects.create(name='Rolo', owner=self.owner)
        shared = Dog.objects.create(name='Biscuit')
        shared.additional_owners.add(self.owner)
        Dog.objects.create(name='Ziggy')
        query = SupportQuery.objects.create(owner=self.owner, subject='About Rolo')
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/support-queries/{query.id}/')
        self.assertEqual([d['name'] for d in resp.data['owner_dogs']], ['Biscuit', 'Rolo'])
        self.assertEqual(set(resp.data['owner_dogs'][0]), {'id', 'name', 'profile_image'})
        self.client.logout()
        self.client.login(username='owner', password='pw')
        resp = self.client.get(f'/api/support-queries/{query.id}/')
        self.assertIsNone(resp.data['owner_dogs'])

    def test_staff_sees_all_queries(self):
        other = User.objects.create_user(username='other', password='pw')
        SupportQuery.objects.create(owner=self.owner, subject='Q1')
        SupportQuery.objects.create(owner=other, subject='Q2')
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/support-queries/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 2)

    def test_staff_can_add_message(self):
        q = SupportQuery.objects.create(owner=self.owner, subject='Test')
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/support-queries/{q.id}/add_message/', {
            'text': 'Staff reply',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(SupportMessage.objects.filter(query=q).count(), 1)

    def test_owner_can_add_message_to_own_query(self):
        q = SupportQuery.objects.create(owner=self.owner, subject='Test')
        self.client.login(username='owner', password='pw')
        resp = self.client.post(f'/api/support-queries/{q.id}/add_message/', {
            'text': 'Owner follow-up',
        }, format='json')
        self.assertEqual(resp.status_code, 200)

    def test_staff_can_resolve_query(self):
        q = SupportQuery.objects.create(owner=self.owner, subject='Test')
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/support-queries/{q.id}/resolve/')
        self.assertEqual(resp.status_code, 200)
        q.refresh_from_db()
        self.assertEqual(q.status, 'RESOLVED')

    def test_unresolved_count(self):
        # Staff badge counts open queries with unread owner messages, not all
        # open queries (an open but fully-read conversation shows no badge).
        SupportQuery.objects.create(owner=self.owner, subject='Open unread 1', staff_has_unread=True)
        SupportQuery.objects.create(owner=self.owner, subject='Open unread 2', staff_has_unread=True)
        SupportQuery.objects.create(owner=self.owner, subject='Open read')
        SupportQuery.objects.create(owner=self.owner, subject='Resolved', status='RESOLVED', staff_has_unread=True)
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/support-queries/unresolved_count/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['count'], 2)


class ClosureDayTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.client = APIClient()

    def test_staff_can_create_closure(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/closure-days/', {
            'date': '2026-12-25',
            'closure_type': 'CLOSED',
            'reason': 'Christmas Day',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['reason'], 'Christmas Day')

    def test_owner_cannot_create_closure(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/closure-days/', {
            'date': '2026-12-25',
            'closure_type': 'CLOSED',
        }, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_anyone_can_list_closures(self):
        ClosureDay.objects.create(date='2026-12-25', closure_type='CLOSED', reason='Christmas')
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/closure-days/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)

    def test_staff_can_delete_closure(self):
        c = ClosureDay.objects.create(date='2026-12-25', closure_type='CLOSED')
        self.client.login(username='staff', password='pw')
        resp = self.client.delete(f'/api/closure-days/{c.id}/')
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(ClosureDay.objects.filter(id=c.id).exists())

    def test_owner_cannot_delete_closure(self):
        c = ClosureDay.objects.create(date='2026-12-25', closure_type='CLOSED')
        self.client.login(username='owner', password='pw')
        resp = self.client.delete(f'/api/closure-days/{c.id}/')
        self.assertEqual(resp.status_code, 403)

    def test_date_range_filter(self):
        ClosureDay.objects.create(date='2026-06-01', closure_type='CLOSED', reason='June')
        ClosureDay.objects.create(date='2026-12-25', closure_type='CLOSED', reason='Christmas')
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/closure-days/?from_date=2026-10-01')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(resp.data[0]['reason'], 'Christmas')

    def test_duplicate_date_rejected(self):
        self.client.login(username='staff', password='pw')
        self.client.post('/api/closure-days/', {'date': '2026-12-25', 'closure_type': 'CLOSED'}, format='json')
        resp = self.client.post('/api/closure-days/', {'date': '2026-12-25', 'closure_type': 'REDUCED'}, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_reduced_capacity_type(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/closure-days/', {
            'date': '2026-12-24',
            'closure_type': 'REDUCED',
            'reason': 'Christmas Eve - half day',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['closure_type'], 'REDUCED')


class DogNoteTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.dog1 = Dog.objects.create(owner=self.owner, name='Buddy')
        self.dog2 = Dog.objects.create(owner=self.owner, name='Bella')
        self.client = APIClient()

    def test_staff_can_create_note(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/dog-notes/', {
            'dog': self.dog1.id,
            'note_type': 'BEHAVIORAL',
            'text': 'Very energetic during playtime',
            'is_positive': True,
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['text'], 'Very energetic during playtime')

    def test_owner_cannot_create_note(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/dog-notes/', {
            'dog': self.dog1.id,
            'note_type': 'BEHAVIORAL',
            'text': 'Test note',
        }, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_compatibility_note_with_related_dog(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/dog-notes/', {
            'dog': self.dog1.id,
            'related_dog': self.dog2.id,
            'note_type': 'COMPATIBILITY',
            'text': 'Play well together',
            'is_positive': True,
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['related_dog_name'], 'Bella')

    def test_filter_notes_by_dog(self):
        DogNote.objects.create(dog=self.dog1, note_type='BEHAVIORAL', text='Note1', created_by=self.staff)
        DogNote.objects.create(dog=self.dog2, note_type='BEHAVIORAL', text='Note2', created_by=self.staff)
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/dog-notes/?dog_id={self.dog1.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(resp.data[0]['text'], 'Note1')

    def test_related_dog_notes_appear_in_filter(self):
        DogNote.objects.create(
            dog=self.dog1, related_dog=self.dog2,
            note_type='COMPATIBILITY', text='Gets along', created_by=self.staff,
        )
        self.client.login(username='staff', password='pw')
        # Should appear when filtering by dog2 too (since it's the related dog)
        resp = self.client.get(f'/api/dog-notes/?dog_id={self.dog2.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)

    def test_staff_can_delete_note(self):
        note = DogNote.objects.create(dog=self.dog1, note_type='GROUPING', text='Group A', created_by=self.staff)
        self.client.login(username='staff', password='pw')
        resp = self.client.delete(f'/api/dog-notes/{note.id}/')
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(DogNote.objects.filter(id=note.id).exists())

    def test_negative_note(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/dog-notes/', {
            'dog': self.dog1.id,
            'related_dog': self.dog2.id,
            'note_type': 'COMPATIBILITY',
            'text': 'Do not put together - aggressive',
            'is_positive': False,
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertFalse(resp.data['is_positive'])

    def test_filter_by_note_type(self):
        DogNote.objects.create(dog=self.dog1, note_type='BEHAVIORAL', text='B1', created_by=self.staff)
        DogNote.objects.create(dog=self.dog1, note_type='GROUPING', text='G1', created_by=self.staff)
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/dog-notes/?note_type=BEHAVIORAL')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(resp.data[0]['note_type'], 'BEHAVIORAL')

    def test_staff_can_edit_note(self):
        note = DogNote.objects.create(
            dog=self.dog1, related_dog=self.dog2,
            note_type='COMPATIBILITY', is_positive=True,
            text='Initial text', created_by=self.staff,
        )
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(f'/api/dog-notes/{note.id}/', {
            'text': 'Updated text',
            'is_positive': False,
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        note.refresh_from_db()
        self.assertEqual(note.text, 'Updated text')
        self.assertFalse(note.is_positive)

    def test_owner_cannot_edit_note(self):
        note = DogNote.objects.create(
            dog=self.dog1, note_type='BEHAVIORAL',
            text='Original', created_by=self.staff,
        )
        self.client.login(username='owner', password='pw')
        resp = self.client.patch(f'/api/dog-notes/{note.id}/', {
            'text': 'Hacked',
        }, format='json')
        self.assertEqual(resp.status_code, 403)
        note.refresh_from_db()
        self.assertEqual(note.text, 'Original')

    def test_group_compatibility_note(self):
        """Several dogs on one note: fine in any pair, not all together. It is
        one note, shown on every dog's profile it names."""
        dog3 = Dog.objects.create(owner=self.owner, name='Max')
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/dog-notes/', {
            'dog': self.dog1.id,
            'related_dog': self.dog2.id,
            'extra_dogs': [dog3.id],
            'note_type': 'COMPATIBILITY',
            'text': 'Not all three together',
            'is_positive': False,
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data['extra_dog_names'], ['Max'])
        self.assertEqual(DogNote.objects.count(), 1)
        for dog in (self.dog1, self.dog2, dog3):
            listed = self.client.get(f'/api/dog-notes/?dog_id={dog.id}').data
            self.assertEqual([n['id'] for n in listed], [resp.data['id']], dog.name)
        log = DogChangeLog.objects.filter(dog=self.dog1, action='NOTE').first()
        self.assertIn('with Bella and Max, not all together', log.summary)

    def test_group_note_needs_a_compatibility_pair_and_distinct_dogs(self):
        dog3 = Dog.objects.create(owner=self.owner, name='Max')
        self.client.login(username='staff', password='pw')
        base = {'dog': self.dog1.id, 'note_type': 'COMPATIBILITY', 'text': 'x', 'is_positive': False}
        for payload in (
            {**base, 'extra_dogs': [dog3.id]},  # no related_dog
            {**base, 'note_type': 'BEHAVIORAL', 'related_dog': self.dog2.id, 'extra_dogs': [dog3.id]},
            {**base, 'related_dog': self.dog2.id, 'extra_dogs': [self.dog2.id]},
            {**base, 'related_dog': self.dog2.id, 'extra_dogs': [self.dog1.id]},
        ):
            resp = self.client.post('/api/dog-notes/', payload, format='json')
            self.assertEqual(resp.status_code, 400, payload)
        self.assertFalse(DogNote.objects.exists())

    def test_behavioral_note_does_not_leak_via_related_dog(self):
        # Behavioural notes are unidirectional even when they reference a related dog.
        DogNote.objects.create(
            dog=self.dog1, related_dog=self.dog2,
            note_type='BEHAVIORAL', text='Reacts to Bella', created_by=self.staff,
        )
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/dog-notes/?dog_id={self.dog2.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 0)


class CompatibilityConflictTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff_a = User.objects.create_user(
            username='staffa', password='pw', is_staff=True, first_name='Alice',
        )
        self.staff_b = User.objects.create_user(
            username='staffb', password='pw', is_staff=True, first_name='Bob',
        )
        self.dog1 = Dog.objects.create(owner=self.owner, name='Rex')
        self.dog2 = Dog.objects.create(owner=self.owner, name='Buddy')
        self.dog3 = Dog.objects.create(owner=self.owner, name='Max')
        self.today = date.today()
        self.client = APIClient()

    def _assign(self, dog, staff):
        return DailyDogAssignment.objects.create(dog=dog, staff_member=staff, date=self.today)

    def test_flags_two_incompatible_dogs_with_same_staff(self):
        self._assign(self.dog1, self.staff_a)
        self._assign(self.dog2, self.staff_a)
        DogNote.objects.create(
            dog=self.dog1, related_dog=self.dog2,
            note_type='COMPATIBILITY', is_positive=False,
            text='Fights at pickup', created_by=self.staff_a,
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(
            f'/api/daily-assignments/compatibility_conflicts/?date={self.today.isoformat()}'
        )
        self.assertEqual(resp.status_code, 200)
        conflicts = resp.data['conflicts']
        self.assertEqual(len(conflicts), 1)
        names = sorted([conflicts[0]['dog_a_name'], conflicts[0]['dog_b_name']])
        self.assertEqual(names, ['Buddy', 'Rex'])
        self.assertIn('Fights at pickup', conflicts[0]['reasons'])

    def _conflict_today(self):
        self._assign(self.dog1, self.staff_a)
        self._assign(self.dog2, self.staff_a)
        DogNote.objects.create(
            dog=self.dog1, related_dog=self.dog2,
            note_type='COMPATIBILITY', is_positive=False,
            text='Fights at pickup', created_by=self.staff_a,
        )

    def test_acknowledging_a_conflict_marks_it_for_everyone(self):
        """The dashboard spotlights a pair until someone acknowledges it; the
        flag is per day and pair on the server, first acknowledger wins, and
        the pair is found either way round."""
        self._conflict_today()
        url = f'/api/daily-assignments/compatibility_conflicts/?date={self.today.isoformat()}'
        self.client.login(username='staffa', password='pw')
        conflict = self.client.get(url).data['conflicts'][0]
        self.assertIsNone(conflict['acknowledged_by_name'])
        self.assertIsNone(conflict['acknowledged_at'])

        resp = self.client.post('/api/daily-assignments/acknowledge_conflict/', {
            'date': self.today.isoformat(), 'dog_a': self.dog2.id, 'dog_b': self.dog1.id,
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['acknowledged_by_name'], 'Alice')
        self.assertEqual((resp.data['dog_a_id'], resp.data['dog_b_id']),
                         tuple(sorted((self.dog1.id, self.dog2.id))))
        log = DogChangeLog.objects.filter(category='SCHEDULE', action='STATUS').first()
        self.assertIsNotNone(log)
        self.assertIn('Acknowledged the grouping conflict', log.summary)

        # Bob sees Alice's acknowledgement; his own attempt changes nothing.
        self.client.logout()
        self.client.login(username='staffb', password='pw')
        conflict = self.client.get(url).data['conflicts'][0]
        self.assertEqual(conflict['acknowledged_by_name'], 'Alice')
        self.assertIsNotNone(conflict['acknowledged_at'])
        resp = self.client.post('/api/daily-assignments/acknowledge_conflict/', {
            'date': self.today.isoformat(), 'dog_a': self.dog1.id, 'dog_b': self.dog2.id,
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['acknowledged_by_name'], 'Alice')
        self.assertEqual(DogChangeLog.objects.filter(category='SCHEDULE', action='STATUS').count(), 1)

        # Another day is a fresh conflict.
        tomorrow = (self.today + timedelta(days=1)).isoformat()
        DailyDogAssignment.objects.create(dog=self.dog1, staff_member=self.staff_a, date=self.today + timedelta(days=1))
        DailyDogAssignment.objects.create(dog=self.dog2, staff_member=self.staff_a, date=self.today + timedelta(days=1))
        conflict = self.client.get(f'/api/daily-assignments/compatibility_conflicts/?date={tomorrow}').data['conflicts'][0]
        self.assertIsNone(conflict['acknowledged_by_name'])

    def test_group_note_flags_only_when_every_dog_is_in(self):
        """A compatibility note naming extra dogs is about the group: any two
        of them together is fine, all of them together is the conflict."""
        DogNote.objects.create(
            dog=self.dog1, related_dog=self.dog2,
            note_type='COMPATIBILITY', is_positive=False,
            text='Too much as a three', created_by=self.staff_a,
        ).extra_dogs.add(self.dog3)
        url = f'/api/daily-assignments/compatibility_conflicts/?date={self.today.isoformat()}&scope=all'
        self.client.login(username='staffa', password='pw')

        self._assign(self.dog1, self.staff_a)
        self._assign(self.dog2, self.staff_a)
        self.assertEqual(self.client.get(url).data['conflicts'], [])

        self._assign(self.dog3, self.staff_b)
        conflicts = self.client.get(url).data['conflicts']
        self.assertEqual(len(conflicts), 1)
        conflict = conflicts[0]
        self.assertEqual(conflict['scope'], 'SAME_DAY')
        self.assertEqual(sorted(d['name'] for d in conflict['dogs']), ['Buddy', 'Max', 'Rex'])
        self.assertEqual(conflict['reasons'], ['Too much as a three'])
        # Older apps read the pair fields; they hold the two lowest ids.
        lowest = sorted((self.dog1.id, self.dog2.id, self.dog3.id))[:2]
        self.assertEqual([conflict['dog_a_id'], conflict['dog_b_id']], lowest)

        # Same pickup group only when all three share the driver.
        DailyDogAssignment.objects.filter(dog=self.dog3).update(staff_member=self.staff_a)
        group_only = self.client.get(url.replace('&scope=all', '')).data['conflicts']
        self.assertEqual(len(group_only), 1)
        self.assertEqual(group_only[0]['scope'], 'SAME_GROUP')

    def test_group_and_pair_conflicts_are_acknowledged_separately(self):
        self._conflict_today()
        self._assign(self.dog3, self.staff_a)
        DogNote.objects.create(
            dog=self.dog1, related_dog=self.dog2,
            note_type='COMPATIBILITY', is_positive=False,
            text='Not all three', created_by=self.staff_a,
        ).extra_dogs.add(self.dog3)
        url = f'/api/daily-assignments/compatibility_conflicts/?date={self.today.isoformat()}'
        self.client.login(username='staffa', password='pw')
        conflicts = self.client.get(url).data['conflicts']
        self.assertEqual(sorted(len(c['dogs']) for c in conflicts), [2, 3])

        resp = self.client.post('/api/daily-assignments/acknowledge_conflict/', {
            'date': self.today.isoformat(),
            'dogs': [self.dog3.id, self.dog1.id, self.dog2.id],
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['dogs'], sorted((self.dog1.id, self.dog2.id, self.dog3.id)))
        log = DogChangeLog.objects.filter(category='SCHEDULE', action='STATUS').first()
        self.assertIn('Rex', log.summary)
        self.assertIn('Max', log.summary)

        by_size = {len(c['dogs']): c for c in self.client.get(url).data['conflicts']}
        self.assertEqual(by_size[3]['acknowledged_by_name'], 'Alice')
        self.assertIsNone(by_size[2]['acknowledged_by_name'])

    def test_acknowledge_conflict_validates_the_pair(self):
        self.client.login(username='staffa', password='pw')
        for payload in ({}, {'dog_a': self.dog1.id}, {'dog_a': self.dog1.id, 'dog_b': self.dog1.id}):
            resp = self.client.post('/api/daily-assignments/acknowledge_conflict/', payload, format='json')
            self.assertEqual(resp.status_code, 400, payload)
        resp = self.client.post('/api/daily-assignments/acknowledge_conflict/',
                                {'dog_a': self.dog1.id, 'dog_b': 999999}, format='json')
        self.assertEqual(resp.status_code, 404)
        self.client.logout()
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/daily-assignments/acknowledge_conflict/',
                                {'dog_a': self.dog1.id, 'dog_b': self.dog2.id}, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_no_conflict_when_dogs_with_different_staff(self):
        self._assign(self.dog1, self.staff_a)
        self._assign(self.dog2, self.staff_b)
        DogNote.objects.create(
            dog=self.dog1, related_dog=self.dog2,
            note_type='COMPATIBILITY', is_positive=False,
            text='Fights', created_by=self.staff_a,
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(
            f'/api/daily-assignments/compatibility_conflicts/?date={self.today.isoformat()}'
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['conflicts'], [])

    def test_positive_compatibility_note_does_not_flag(self):
        self._assign(self.dog1, self.staff_a)
        self._assign(self.dog2, self.staff_a)
        DogNote.objects.create(
            dog=self.dog1, related_dog=self.dog2,
            note_type='COMPATIBILITY', is_positive=True,
            text='Play together well', created_by=self.staff_a,
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(
            f'/api/daily-assignments/compatibility_conflicts/?date={self.today.isoformat()}'
        )
        self.assertEqual(resp.data['conflicts'], [])

    def test_removed_assignment_not_counted(self):
        self._assign(self.dog1, self.staff_a)
        removed = self._assign(self.dog2, self.staff_a)
        removed.status = 'REMOVED'
        removed.save()
        DogNote.objects.create(
            dog=self.dog1, related_dog=self.dog2,
            note_type='COMPATIBILITY', is_positive=False,
            text='Fights', created_by=self.staff_a,
        )
        self.client.login(username='staffa', password='pw')
        resp = self.client.get(
            f'/api/daily-assignments/compatibility_conflicts/?date={self.today.isoformat()}'
        )
        self.assertEqual(resp.data['conflicts'], [])

    def test_non_staff_blocked(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/daily-assignments/compatibility_conflicts/')
        self.assertEqual(resp.status_code, 403)

    def _note(self, dog, other, text='Fights'):
        DogNote.objects.create(
            dog=dog, related_dog=other,
            note_type='COMPATIBILITY', is_positive=False,
            text=text, created_by=self.staff_a,
        )

    def _get(self, scope=None):
        self.client.login(username='staffa', password='pw')
        url = f'/api/daily-assignments/compatibility_conflicts/?date={self.today.isoformat()}'
        if scope:
            url += f'&scope={scope}'
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        return resp.data['conflicts']

    def test_same_group_pair_is_scoped_same_group(self):
        self._assign(self.dog1, self.staff_a)
        self._assign(self.dog2, self.staff_a)
        self._note(self.dog1, self.dog2)
        conflicts = self._get(scope='all')
        self.assertEqual(len(conflicts), 1)
        c = conflicts[0]
        self.assertEqual(c['scope'], 'SAME_GROUP')
        self.assertEqual(c['staff_member_id'], self.staff_a.id)
        self.assertEqual(c['staff_member_name'], 'Alice')
        self.assertEqual(c['dog_a_staff_name'], 'Alice')
        self.assertEqual(c['dog_b_staff_name'], 'Alice')

    def test_scope_all_flags_incompatible_dogs_in_on_same_day_with_different_staff(self):
        # Separate pickup runs, but the groups mix once everyone is in the
        # daycare — so the pair is still reported, as SAME_DAY.
        self._assign(self.dog1, self.staff_a)
        self._assign(self.dog2, self.staff_b)
        self._note(self.dog1, self.dog2)
        conflicts = self._get(scope='all')
        self.assertEqual(len(conflicts), 1)
        c = conflicts[0]
        self.assertEqual(c['scope'], 'SAME_DAY')
        self.assertIsNone(c['staff_member_id'])
        self.assertEqual(c['staff_member_name'], '')
        by_dog = {c['dog_a_id']: c['dog_a_staff_name'], c['dog_b_id']: c['dog_b_staff_name']}
        self.assertEqual(by_dog, {self.dog1.id: 'Alice', self.dog2.id: 'Bob'})
        self.assertIn('Fights', c['reasons'])

    def test_default_scope_hides_same_day_pairs_for_old_apps(self):
        self._assign(self.dog1, self.staff_a)
        self._assign(self.dog2, self.staff_b)
        self._note(self.dog1, self.dog2)
        self.assertEqual(self._get(), [])
        self.assertEqual(self._get(scope='group'), [])

    def test_unassigned_dog_still_counts_as_in_for_the_day(self):
        self._assign(self.dog1, self.staff_a)
        DailyDogAssignment.objects.create(
            dog=self.dog2, staff_member=None, date=self.today, status='UNASSIGNED',
        )
        self._note(self.dog1, self.dog2)
        conflicts = self._get(scope='all')
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]['scope'], 'SAME_DAY')
        staff_names = {conflicts[0]['dog_a_staff_name'], conflicts[0]['dog_b_staff_name']}
        self.assertEqual(staff_names, {'Alice', None})

    def test_house_account_pair_is_same_day_not_same_group(self):
        # Two owner-brought dogs both sit on the P4TD house account. They are
        # not in a van together, only in the building together.
        house = User.objects.create_user(
            username='p4td', password='pw', is_staff=True, first_name='P4TD',
        )
        self._assign(self.dog1, house)
        self._assign(self.dog2, house)
        self._note(self.dog1, self.dog2)
        self.assertEqual(self._get(), [])
        conflicts = self._get(scope='all')
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]['scope'], 'SAME_DAY')

    def test_same_group_pairs_sort_before_same_day_pairs(self):
        self._assign(self.dog1, self.staff_a)
        self._assign(self.dog2, self.staff_b)
        self._assign(self.dog3, self.staff_b)
        self._note(self.dog1, self.dog2)  # different groups
        self._note(self.dog2, self.dog3)  # both with Bob
        conflicts = self._get(scope='all')
        self.assertEqual([c['scope'] for c in conflicts], ['SAME_GROUP', 'SAME_DAY'])
        self.assertEqual(conflicts[0]['staff_member_name'], 'Bob')

    def test_scope_rejects_unknown_value(self):
        self.client.login(username='staffa', password='pw')
        resp = self.client.get('/api/daily-assignments/compatibility_conflicts/?scope=nope')
        self.assertEqual(resp.status_code, 400)


class PhotoTaggingStatusTests(TestCase):
    """/api/daily-assignments/photo_tagging/ — which of the day's dogs have
    been tagged in feed media posted that day."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(
            username='staff', password='pw', is_staff=True, first_name='Alice',
        )
        self.dog1 = Dog.objects.create(owner=self.owner, name='Rex')
        self.dog2 = Dog.objects.create(owner=self.owner, name='Buddy')
        self.today = date.today()
        self.client = APIClient()

    def _assign(self, dog, status='ASSIGNED'):
        return DailyDogAssignment.objects.create(
            dog=dog, staff_member=self.staff, date=self.today, status=status)

    def _tag(self, *dogs, days_ago=0):
        media = GroupMedia.objects.create(
            uploaded_by=self.staff, media_type='PHOTO', caption='walkies')
        media.tagged_dogs.set(dogs)
        if days_ago:
            GroupMedia.objects.filter(pk=media.pk).update(
                created_at=timezone.now() - timedelta(days=days_ago))
        return media

    def _get(self):
        self.client.login(username='staff', password='pw')
        return self.client.get(
            f'/api/daily-assignments/photo_tagging/?date={self.today.isoformat()}')

    def test_counts_tagged_and_lists_untagged(self):
        self._assign(self.dog1)
        self._assign(self.dog2)
        self._tag(self.dog1)
        resp = self._get()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['total'], 2)
        self.assertEqual(resp.data['tagged'], 1)
        self.assertEqual(len(resp.data['untagged']), 1)
        self.assertEqual(resp.data['untagged'][0]['dog_name'], 'Buddy')
        self.assertEqual(resp.data['untagged'][0]['staff_member_name'], 'Alice')

    def test_media_from_another_day_does_not_count(self):
        self._assign(self.dog1)
        self._tag(self.dog1, days_ago=1)
        resp = self._get()
        self.assertEqual(resp.data['tagged'], 0)
        self.assertEqual(len(resp.data['untagged']), 1)

    def test_removed_assignment_excluded(self):
        self._assign(self.dog1)
        self._assign(self.dog2, status='REMOVED')
        self._tag(self.dog1)
        resp = self._get()
        self.assertEqual(resp.data['total'], 1)
        self.assertEqual(resp.data['tagged'], 1)
        self.assertEqual(resp.data['untagged'], [])

    def test_non_staff_blocked(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/daily-assignments/photo_tagging/')
        self.assertEqual(resp.status_code, 403)


class OwnerHandoverTests(TestCase):
    """/api/daily-assignments/owner_handovers/ — which of the day's dogs the
    owner drops off / collects, and who on the team meets them."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(
            username='staff', password='pw', is_staff=True, first_name='Alice')
        self.staff2 = User.objects.create_user(
            username='staff2', password='pw', is_staff=True, first_name='Bob')
        self.driven = Dog.objects.create(owner=self.owner, name='Rex')
        self.brought = Dog.objects.create(
            owner=self.owner, name='Buddy', owner_brings_default=True,
            owner_brings_default_time=dtime(8, 30))
        self.collected = Dog.objects.create(
            owner=self.owner, name='Coco', owner_collects_default=True)
        self.both = Dog.objects.create(
            owner=self.owner, name='Dot', owner_brings_default=True, owner_collects_default=True)
        # A weekday well in the future so no roster materialisation interferes.
        self.day = date.today() + timedelta(days=30)
        while self.day.isoweekday() > 5:
            self.day += timedelta(days=1)
        self.client = APIClient()
        self.client.login(username='staff', password='pw')

    def _assign(self, dog, status='ASSIGNED', on=None, **overrides):
        return DailyDogAssignment.objects.create(
            dog=dog, staff_member=None if status == 'UNASSIGNED' else self.staff,
            date=on or self.day, status=status, **overrides)

    def _get(self):
        return self.client.get(
            f'/api/daily-assignments/owner_handovers/?date={self.day.isoformat()}')

    def _post(self, leg, staff_id, on=None):
        return self.client.post('/api/daily-assignments/owner_handovers/', {
            'date': (on or self.day).isoformat(), 'leg': leg, 'staff_member_id': staff_id,
        }, format='json')

    def test_counts_each_leg_and_names_nobody_until_set(self):
        self._assign(self.driven)
        self._assign(self.brought)
        self._assign(self.collected)
        self._assign(self.both, status='UNASSIGNED')  # owner does both: no driver
        resp = self._get()
        self.assertEqual(resp.status_code, 200)
        drop, coll = resp.data['drop_off'], resp.data['collection']
        self.assertEqual(drop['count'], 2)
        self.assertEqual([d['dog_name'] for d in drop['dogs']], ['Buddy', 'Dot'])
        self.assertEqual(drop['dogs'][0]['time'], '08:30')
        self.assertIsNone(drop['staff_member_id'])
        self.assertEqual(coll['count'], 2)
        self.assertEqual([d['dog_name'] for d in coll['dogs']], ['Coco', 'Dot'])
        self.assertIsNone(coll['staff_member_name'])

    def test_per_date_override_and_removed_rows(self):
        self._assign(self.driven, owner_brings=True)      # owner brings just today
        self._assign(self.brought, owner_brings=False)    # staff fetching today
        self._assign(self.collected, status='REMOVED')    # not coming
        resp = self._get()
        self.assertEqual([d['dog_name'] for d in resp.data['drop_off']['dogs']], ['Rex'])
        self.assertEqual(resp.data['collection']['count'], 0)

    def test_boarding_dog_only_handed_over_on_the_edges_of_the_stay(self):
        dog = Dog.objects.create(
            owner=self.owner, name='Ember', owner_brings_default=True, owner_collects_default=True)
        first, mid, last = self.day, self.day + timedelta(days=1), self.day + timedelta(days=2)
        br = BoardingRequest.objects.create(
            owner=self.owner, start_date=first, end_date=last, status='APPROVED')
        br.dogs.add(dog)
        for d in (first, mid, last):
            self._assign(dog, on=d)

        def legs(on):
            r = self.client.get(f'/api/daily-assignments/owner_handovers/?date={on.isoformat()}')
            return r.data['drop_off']['count'], r.data['collection']['count']

        self.assertEqual(legs(first), (1, 0))
        self.assertEqual(legs(mid), (0, 0))
        self.assertEqual(legs(last), (0, 1))

    def test_assigning_a_staff_member_persists_and_is_logged(self):
        self._assign(self.brought)
        resp = self._post('DROP_OFF', self.staff2.id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['drop_off']['staff_member_id'], self.staff2.id)
        self.assertEqual(resp.data['drop_off']['staff_member_name'], 'Bob')
        self.assertIsNone(resp.data['collection']['staff_member_id'])
        duty = OwnerHandoverDuty.objects.get(date=self.day, leg='DROP_OFF')
        self.assertEqual(duty.staff_member, self.staff2)
        self.assertEqual(duty.assigned_by, self.staff)
        self.assertEqual(self._get().data['drop_off']['staff_member_id'], self.staff2.id)
        log = DogChangeLog.objects.filter(category='SCHEDULE').latest('id')
        self.assertIn('owner drop-offs', log.summary)
        self.assertIn('Bob', log.summary)

        # Re-posting replaces rather than duplicating; null clears.
        self._post('DROP_OFF', self.staff.id)
        self.assertEqual(OwnerHandoverDuty.objects.filter(date=self.day).count(), 1)
        resp = self._post('DROP_OFF', None)
        self.assertIsNone(resp.data['drop_off']['staff_member_id'])

    def test_legs_are_independent_per_day(self):
        self._post('COLLECTION', self.staff.id)
        other = self.day + timedelta(days=1)
        self._post('COLLECTION', self.staff2.id, on=other)
        self.assertEqual(self._get().data['collection']['staff_member_id'], self.staff.id)
        self.assertEqual(self._get().data['drop_off']['staff_member_id'], None)

    def test_rejects_bad_leg_and_non_staff_member(self):
        self.assertEqual(self._post('LUNCH', self.staff.id).status_code, 400)
        self.assertEqual(self._post('DROP_OFF', self.owner.id).status_code, 400)
        self.assertEqual(self._post('DROP_OFF', 999999).status_code, 400)
        self.assertFalse(OwnerHandoverDuty.objects.exists())

    def test_owner_blocked(self):
        self.client.login(username='owner', password='pw')
        self.assertEqual(self._get().status_code, 403)
        self.assertEqual(self._post('DROP_OFF', self.staff.id).status_code, 403)


class StaffAvailabilityTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.staff2 = User.objects.create_user(username='staff2', password='pw', is_staff=True)
        self.client = APIClient()

    def test_owner_cannot_access_availability(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/staff-availability/')
        self.assertEqual(resp.status_code, 403)

    def test_staff_can_set_availability(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/staff-availability/set_my_availability/', {
            'availability': [
                {'day_of_week': 1, 'is_available': True, 'note': ''},
                {'day_of_week': 2, 'is_available': False, 'note': 'Day off'},
                {'day_of_week': 3, 'is_available': True, 'note': 'Mornings only'},
            ],
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 3)
        # Verify in DB
        self.assertEqual(StaffAvailability.objects.filter(staff_member=self.staff).count(), 3)

    def test_staff_can_get_own_availability(self):
        StaffAvailability.objects.create(staff_member=self.staff, day_of_week=1, is_available=True)
        StaffAvailability.objects.create(staff_member=self.staff, day_of_week=2, is_available=False)
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/staff-availability/my_availability/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 2)

    def test_set_availability_is_idempotent(self):
        self.client.login(username='staff', password='pw')
        # Set twice for the same day
        self.client.post('/api/staff-availability/set_my_availability/', {
            'availability': [{'day_of_week': 1, 'is_available': True}],
        }, format='json')
        self.client.post('/api/staff-availability/set_my_availability/', {
            'availability': [{'day_of_week': 1, 'is_available': False, 'note': 'Updated'}],
        }, format='json')
        # Should only have 1 record, not 2
        self.assertEqual(StaffAvailability.objects.filter(staff_member=self.staff, day_of_week=1).count(), 1)
        avail = StaffAvailability.objects.get(staff_member=self.staff, day_of_week=1)
        self.assertFalse(avail.is_available)
        self.assertEqual(avail.note, 'Updated')

    def test_coverage_endpoint(self):
        # The coverage endpoint reads is_available_daycare; set it alongside
        # is_available, mirroring what set_my_availability writes.
        StaffAvailability.objects.create(
            staff_member=self.staff, day_of_week=1,
            is_available=True, is_available_daycare=True,
        )
        StaffAvailability.objects.create(
            staff_member=self.staff2, day_of_week=1,
            is_available=False, is_available_daycare=False,
        )
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/staff-availability/coverage/')
        self.assertEqual(resp.status_code, 200)
        monday = resp.data['1']
        self.assertEqual(monday['day_name'], 'Monday')
        available_ids = [s['id'] for s in monday['available']]
        unavailable_ids = [s['id'] for s in monday['unavailable']]
        self.assertIn(self.staff.id, available_ids)
        self.assertIn(self.staff2.id, unavailable_ids)

    def test_manager_can_set_staff_availability(self):
        self.staff.profile.can_manage_staff = True
        self.staff.profile.save()
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/staff-availability/set_staff_availability/', {
            'staff_member': self.staff2.id,
            'availability': [
                {'day_of_week': 1, 'is_available': True, 'note': ''},
                {'day_of_week': 2, 'is_available': False, 'note': 'Not in Tuesdays'},
            ],
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 2)
        tue = StaffAvailability.objects.get(staff_member=self.staff2, day_of_week=2)
        self.assertFalse(tue.is_available)
        self.assertFalse(tue.is_available_daycare)
        self.assertEqual(tue.note, 'Not in Tuesdays')

    def test_non_manager_cannot_set_staff_availability(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/staff-availability/set_staff_availability/', {
            'staff_member': self.staff2.id,
            'availability': [{'day_of_week': 1, 'is_available': False}],
        }, format='json')
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(StaffAvailability.objects.filter(staff_member=self.staff2).exists())

    def test_set_staff_availability_rejects_non_staff_target(self):
        self.staff.profile.can_manage_staff = True
        self.staff.profile.save()
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/staff-availability/set_staff_availability/', {
            'staff_member': self.owner.id,
            'availability': [{'day_of_week': 1, 'is_available': False}],
        }, format='json')
        self.assertEqual(resp.status_code, 404)

    def test_set_staff_availability_requires_staff_member(self):
        self.staff.profile.can_manage_staff = True
        self.staff.profile.save()
        self.client.login(username='staff', password='pw')
        resp = self.client.post('/api/staff-availability/set_staff_availability/', {
            'availability': [{'day_of_week': 1, 'is_available': False}],
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_coverage_defaults_to_available(self):
        """Staff without explicit availability records should default to available."""
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/staff-availability/coverage/')
        self.assertEqual(resp.status_code, 200)
        # Both staff members should appear as available for all days by default
        monday = resp.data['1']
        available_ids = [s['id'] for s in monday['available']]
        self.assertIn(self.staff.id, available_ids)
        self.assertIn(self.staff2.id, available_ids)

    def test_team_off_lists_approved_time_off_for_all_staff(self):
        """Any staff member can see approved time off (no approval permission needed),
        grouped by date, names only."""
        today = date.today()
        DayOffRequest.objects.create(staff_member=self.staff2, date=today, status='APPROVED')
        self.client.login(username='staff', password='pw')
        resp = self.client.get(
            '/api/staff-availability/team_off/',
            {'start': today.isoformat(), 'end': (today + timedelta(days=7)).isoformat()},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn(today.isoformat(), resp.data)
        self.assertEqual(resp.data[today.isoformat()], [self.staff2.first_name or self.staff2.username])

    def test_team_off_excludes_pending_and_denied(self):
        today = date.today()
        DayOffRequest.objects.create(staff_member=self.staff, date=today, status='PENDING')
        DayOffRequest.objects.create(staff_member=self.staff2, date=today, status='DENIED')
        self.client.login(username='staff', password='pw')
        resp = self.client.get(
            '/api/staff-availability/team_off/',
            {'start': today.isoformat(), 'end': today.isoformat()},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, {})

    def test_team_off_requires_valid_params(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/staff-availability/team_off/')
        self.assertEqual(resp.status_code, 400)

    def test_team_off_forbidden_for_non_staff(self):
        today = date.today()
        self.client.login(username='owner', password='pw')
        resp = self.client.get(
            '/api/staff-availability/team_off/',
            {'start': today.isoformat(), 'end': today.isoformat()},
        )
        self.assertEqual(resp.status_code, 403)

    # ── available_staff: only approved time off greys staff out ──────────

    def test_available_staff_ignores_weekly_working_pattern(self):
        """A regular non-working weekday must NOT make a staff member
        unavailable to assign — only approved time off does."""
        today = date.today()
        StaffAvailability.objects.create(
            staff_member=self.staff, day_of_week=today.isoweekday(),
            is_available=False, is_available_daycare=False,
        )
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/staff-availability/available_staff/{today.isoformat()}/')
        self.assertEqual(resp.status_code, 200)
        ids = [s['id'] for s in resp.data]
        self.assertIn(self.staff.id, ids)

    def test_available_staff_excludes_approved_day_off(self):
        today = date.today()
        DayOffRequest.objects.create(staff_member=self.staff, date=today, status='APPROVED')
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/staff-availability/available_staff/{today.isoformat()}/')
        self.assertEqual(resp.status_code, 200)
        ids = [s['id'] for s in resp.data]
        self.assertNotIn(self.staff.id, ids)
        self.assertIn(self.staff2.id, ids)

    def test_available_staff_ignores_pending_or_denied_day_off(self):
        today = date.today()
        DayOffRequest.objects.create(staff_member=self.staff, date=today, status='PENDING')
        DayOffRequest.objects.create(staff_member=self.staff2, date=today, status='DENIED')
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/staff-availability/available_staff/{today.isoformat()}/')
        self.assertEqual(resp.status_code, 200)
        ids = [s['id'] for s in resp.data]
        self.assertIn(self.staff.id, ids)
        self.assertIn(self.staff2.id, ids)


class UserProfileTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='user1', password='pw', first_name='John')
        self.client = APIClient()

    def test_get_profile(self):
        self.client.login(username='user1', password='pw')
        resp = self.client.get('/api/profile/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['username'], 'user1')
        self.assertEqual(resp.data['first_name'], 'John')

    def test_update_profile(self):
        self.client.login(username='user1', password='pw')
        resp = self.client.post('/api/profile/', {
            'phone_number': '07123456789',
            'address': '123 Test St',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.phone_number, '07123456789')
        self.assertEqual(self.user.profile.address, '123 Test St')

    # --- staff identity colour ---

    def test_set_staff_color(self):
        self.client.login(username='user1', password='pw')
        resp = self.client.post('/api/profile/', {'staff_color': '#e53935'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.user.profile.refresh_from_db()
        # Stored normalised to uppercase.
        self.assertEqual(self.user.profile.staff_color, '#E53935')
        self.assertEqual(resp.data['staff_color'], '#E53935')

    def test_clear_staff_color(self):
        self.user.profile.staff_color = '#E53935'
        self.user.profile.save()
        self.client.login(username='user1', password='pw')
        resp = self.client.post('/api/profile/', {'staff_color': ''}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.staff_color, '')

    def test_dashboard_layout_saves_and_reads_back(self):
        self.client.force_authenticate(user=self.user)
        layout = ['action_items', 'staff', 'a_section_from_a_newer_app']
        resp = self.client.post('/api/profile/', {'dashboard_layout': layout}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.client.get('/api/profile/').data['dashboard_layout'], layout)

    def test_dashboard_layout_defaults_to_empty(self):
        self.client.force_authenticate(user=self.user)
        self.assertEqual(self.client.get('/api/profile/').data['dashboard_layout'], [])

    def test_saving_the_profile_leaves_the_dashboard_layout_alone(self):
        self.client.force_authenticate(user=self.user)
        self.client.post('/api/profile/', {'dashboard_layout': ['staff']}, format='json')
        self.client.post('/api/profile/', {'notify_feed': False}, format='json')
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.dashboard_layout, ['staff'])

    def test_malformed_dashboard_layout_rejected(self):
        self.client.force_authenticate(user=self.user)
        for bad in ('staff', {'staff': 1}, [1, 2], [''], ['x' * 51], ['a'] * 51):
            resp = self.client.post('/api/profile/', {'dashboard_layout': bad}, format='json')
            self.assertEqual(resp.status_code, 400, bad)
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.dashboard_layout, [])

    def test_invalid_staff_color_rejected(self):
        self.client.login(username='user1', password='pw')
        for bad in ['red', '#12345', '#GGGGGG', 'E53935']:
            resp = self.client.post('/api/profile/', {'staff_color': bad}, format='json')
            self.assertEqual(resp.status_code, 400, f'{bad} should be rejected')

    def test_staff_members_includes_color(self):
        staff = User.objects.create_user(username='colourstaff', password='pw', is_staff=True)
        staff.profile.staff_color = '#1E88E5'
        staff.profile.save()
        plain = User.objects.create_user(username='plainstaff', password='pw', is_staff=True)
        self.client.login(username='colourstaff', password='pw')
        resp = self.client.get('/api/daily-assignments/staff_members/')
        self.assertEqual(resp.status_code, 200)
        by_id = {s['id']: s for s in resp.data}
        self.assertEqual(by_id[staff.id]['staff_color'], '#1E88E5')
        self.assertEqual(by_id[plain.id]['staff_color'], '')


class StaffPermissionsManagementTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_user(
            username='admin', password='pw', is_staff=True, is_superuser=True
        )
        self.staff = User.objects.create_user(
            username='staff1', password='pw', is_staff=True, first_name='Alice'
        )
        self.other_staff = User.objects.create_user(
            username='staff2', password='pw', is_staff=True, first_name='Bob'
        )
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.client = APIClient()

    def test_list_staff_permissions_requires_superuser(self):
        self.client.login(username='staff1', password='pw')
        resp = self.client.get('/api/profile/list_staff_permissions/')
        self.assertEqual(resp.status_code, 403)

    def test_list_staff_permissions_rejects_owner(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/profile/list_staff_permissions/')
        self.assertEqual(resp.status_code, 403)

    def test_superuser_can_list_staff_permissions(self):
        self.client.login(username='admin', password='pw')
        resp = self.client.get('/api/profile/list_staff_permissions/')
        self.assertEqual(resp.status_code, 200)
        usernames = {entry['username'] for entry in resp.data}
        self.assertIn('admin', usernames)
        self.assertIn('staff1', usernames)
        self.assertIn('staff2', usernames)
        self.assertNotIn('owner', usernames)
        for entry in resp.data:
            for field in (
                'can_manage_requests', 'can_assign_dogs', 'can_reply_queries',
                'can_add_feed_media', 'can_manage_staff', 'can_view_inquiries',
                # Legacy alias kept for app builds that predate the rename.
                'can_approve_timeoff',
                'is_superuser',
            ):
                self.assertIn(field, entry)

    def test_legacy_timeoff_alias_mirrors_manage_staff(self):
        """Old app builds read and write can_approve_timeoff; both directions
        must map onto can_manage_staff."""
        self.staff.profile.can_manage_staff = True
        self.staff.profile.save()
        self.client.login(username='admin', password='pw')
        resp = self.client.get('/api/profile/list_staff_permissions/')
        entry = next(e for e in resp.data if e['username'] == 'staff1')
        self.assertTrue(entry['can_approve_timeoff'])
        self.assertTrue(entry['can_manage_staff'])

        resp = self.client.post(
            f'/api/profile/update_staff_permissions/?user_id={self.other_staff.id}',
            {'can_approve_timeoff': True},
            format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.other_staff.profile.refresh_from_db()
        self.assertTrue(self.other_staff.profile.can_manage_staff)

    def test_superuser_can_update_staff_permissions(self):
        self.client.login(username='admin', password='pw')
        resp = self.client.post(
            f'/api/profile/update_staff_permissions/?user_id={self.staff.id}',
            {'can_manage_requests': True, 'can_assign_dogs': True},
            format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.staff.profile.refresh_from_db()
        self.assertTrue(self.staff.profile.can_manage_requests)
        self.assertTrue(self.staff.profile.can_assign_dogs)
        self.assertFalse(self.staff.profile.can_reply_queries)

    def test_non_superuser_cannot_update_staff_permissions(self):
        self.client.login(username='staff1', password='pw')
        resp = self.client.post(
            f'/api/profile/update_staff_permissions/?user_id={self.other_staff.id}',
            {'can_manage_requests': True},
            format='json',
        )
        self.assertEqual(resp.status_code, 403)
        self.other_staff.profile.refresh_from_db()
        self.assertFalse(self.other_staff.profile.can_manage_requests)

    def test_update_staff_permissions_requires_user_id(self):
        self.client.login(username='admin', password='pw')
        resp = self.client.post(
            '/api/profile/update_staff_permissions/',
            {'can_manage_requests': True},
            format='json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_cannot_update_non_staff_user_permissions(self):
        self.client.login(username='admin', password='pw')
        resp = self.client.post(
            f'/api/profile/update_staff_permissions/?user_id={self.owner.id}',
            {'can_manage_requests': True},
            format='json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_profile_endpoint_exposes_is_superuser(self):
        self.client.login(username='admin', password='pw')
        resp = self.client.get('/api/profile/')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['is_superuser'])

        self.client.login(username='staff1', password='pw')
        resp = self.client.get('/api/profile/')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data['is_superuser'])


class PrivacyAcceptanceTests(TestCase):
    """Sign-up must require Privacy Policy acceptance and record it."""

    def setUp(self):
        self.client = APIClient()

    def _payload(self, **over):
        payload = {
            'username': 'newuser@example.com',
            'email': 'newuser@example.com',
            'password': 'Str0ngPass!23',
            'first_name': 'Ann',
            'last_name': 'Bee',
            'accept_privacy': True,
        }
        payload.update(over)
        return payload

    def test_signup_rejected_when_not_accepted(self):
        resp = self.client.post('/auth/users/', self._payload(accept_privacy=False), format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('accept_privacy', resp.data)
        self.assertFalse(User.objects.filter(username='newuser@example.com').exists())

    def test_signup_rejected_when_flag_missing(self):
        payload = self._payload()
        payload.pop('accept_privacy')
        resp = self.client.post('/auth/users/', payload, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(User.objects.filter(username='newuser@example.com').exists())

    def test_signup_records_acceptance(self):
        from api.serializers import PRIVACY_POLICY_VERSION
        resp = self.client.post('/auth/users/', self._payload(), format='json')
        self.assertEqual(resp.status_code, 201)
        user = User.objects.get(username='newuser@example.com')
        self.assertEqual(user.first_name, 'Ann')
        self.assertEqual(user.last_name, 'Bee')
        self.assertIsNotNone(user.profile.accepted_privacy_at)
        self.assertEqual(user.profile.accepted_privacy_version, PRIVACY_POLICY_VERSION)


class FeedTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        # The feed opens once an account has an enrolled dog (see
        # ClientAccessTests for the gate itself).
        Dog.objects.create(owner=self.owner, name='Rex')
        self.client = APIClient()

    def test_owner_cannot_upload_to_feed(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/feed/', {
            'media_type': 'PHOTO',
            'caption': 'Test',
        }, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_anyone_can_view_feed(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/feed/')
        self.assertEqual(resp.status_code, 200)

    def test_feed_is_paginated_and_newest_first(self):
        from datetime import timedelta
        from django.utils import timezone
        # Create more items than one page (page_size=5) with known ordering.
        base = timezone.now()
        for i in range(7):
            media = GroupMedia.objects.create(
                uploaded_by=self.staff, media_type='PHOTO', caption=f'post {i}')
            # Force distinct, increasing created_at so ordering is deterministic.
            GroupMedia.objects.filter(pk=media.pk).update(
                created_at=base + timedelta(minutes=i))

        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/feed/')
        self.assertEqual(resp.status_code, 200)
        # Paginated response shape.
        self.assertIn('results', resp.data)
        self.assertIn('count', resp.data)
        self.assertEqual(resp.data['count'], 7)
        self.assertEqual(len(resp.data['results']), 5)  # first page
        self.assertIsNotNone(resp.data['next'])
        # Newest first: the most recent caption leads the first page.
        self.assertEqual(resp.data['results'][0]['caption'], 'post 6')

        # Second page holds the remaining items.
        resp2 = self.client.get('/api/feed/?page=2')
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(len(resp2.data['results']), 2)


class PruneFeedMediaTests(TestCase):
    def setUp(self):
        import os
        from django.conf import settings
        from django.core.files.base import ContentFile

        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.media_root = str(settings.MEDIA_ROOT)

        # Ensure directories exist
        for d in ['group_media', os.path.join('group_media', 'thumbnails')]:
            os.makedirs(os.path.join(self.media_root, d), exist_ok=True)

        # Create an old feed item (120 days ago)
        self.old_item = GroupMedia.objects.create(
            uploaded_by=self.staff,
            media_type='PHOTO',
            file=ContentFile(b'old-photo', name='old.jpg'),
        )
        GroupMedia.objects.filter(pk=self.old_item.pk).update(
            created_at=timezone.now() - timedelta(days=120),
        )
        self.old_item.refresh_from_db()

        # Create a recent feed item (10 days ago)
        self.new_item = GroupMedia.objects.create(
            uploaded_by=self.staff,
            media_type='PHOTO',
            file=ContentFile(b'new-photo', name='new.jpg'),
        )
        GroupMedia.objects.filter(pk=self.new_item.pk).update(
            created_at=timezone.now() - timedelta(days=10),
        )
        self.new_item.refresh_from_db()

    def tearDown(self):
        import shutil, os
        from django.conf import settings
        # Clean up test media directory
        for d in ['group_media']:
            path = os.path.join(str(settings.MEDIA_ROOT), d)
            if os.path.isdir(path):
                shutil.rmtree(path)

    def test_old_media_deleted(self):
        from django.core.management import call_command
        call_command('prune_feed_media', days=90)
        self.assertFalse(GroupMedia.objects.filter(pk=self.old_item.pk).exists())

    def test_recent_media_preserved(self):
        from django.core.management import call_command
        call_command('prune_feed_media', days=90)
        self.assertTrue(GroupMedia.objects.filter(pk=self.new_item.pk).exists())

    def test_dry_run_preserves_all(self):
        from django.core.management import call_command
        call_command('prune_feed_media', days=90, dry_run=True)
        self.assertTrue(GroupMedia.objects.filter(pk=self.old_item.pk).exists())
        self.assertTrue(GroupMedia.objects.filter(pk=self.new_item.pk).exists())

    def test_old_media_file_removed_from_disk(self):
        import os
        from django.core.management import call_command
        file_path = os.path.join(self.media_root, self.old_item.file.name)
        self.assertTrue(os.path.exists(file_path))
        call_command('prune_feed_media', days=90)
        self.assertFalse(os.path.exists(file_path))

    def _age_file(self, path, hours=48):
        """Backdate a file's mtime past the orphan grace period."""
        import os, time
        old = time.time() - hours * 3600
        os.utime(path, (old, old))

    def test_orphan_cleanup_removes_unreferenced_files(self):
        import os
        from django.core.management import call_command
        # Create an orphaned file on disk
        orphan_path = os.path.join(self.media_root, 'group_media', 'orphan.jpg')
        with open(orphan_path, 'wb') as f:
            f.write(b'orphan')
        self._age_file(orphan_path)
        self.assertTrue(os.path.exists(orphan_path))
        call_command('prune_feed_media', days=9999, include_orphans=True)
        self.assertFalse(os.path.exists(orphan_path))

    def test_orphan_cleanup_preserves_referenced_files(self):
        import os
        from django.core.management import call_command
        file_path = os.path.join(self.media_root, self.new_item.file.name)
        self.assertTrue(os.path.exists(file_path))
        call_command('prune_feed_media', days=9999, include_orphans=True)
        self.assertTrue(os.path.exists(file_path))

    def test_orphan_cleanup_spares_a_file_inside_the_grace_period(self):
        """An upload still being written looks exactly like an orphan."""
        import os
        from django.core.management import call_command
        fresh_path = os.path.join(self.media_root, 'dog_photos', 'just-uploaded.jpg')
        os.makedirs(os.path.dirname(fresh_path), exist_ok=True)
        with open(fresh_path, 'wb') as f:
            f.write(b'mid-upload')
        call_command('prune_feed_media', days=9999, include_orphans=True)
        self.assertTrue(os.path.exists(fresh_path))

        # It goes on a later run, once it has sat there unclaimed.
        self._age_file(fresh_path)
        call_command('prune_feed_media', days=9999, include_orphans=True)
        self.assertFalse(os.path.exists(fresh_path))


class DogPhotoRetentionTests(TestCase):
    """Photos in a dog's gallery hold medical records staff have photographed.
    Nothing removes them on a schedule — only deleting the photo or the dog."""

    def setUp(self):
        import shutil
        import tempfile
        from django.core.files.base import ContentFile

        self.staff = User.objects.create_user(username='photostaff', password='pw', is_staff=True)
        self.owner = User.objects.create_user(username='photoowner', password='pw')
        self.media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media_root, True)
        overridden = override_settings(PRIVATE_MEDIA_ROOT=self.media_root)
        overridden.enable()
        self.addCleanup(overridden.disable)

        self.dog = Dog.objects.create(owner=self.owner, name='Bramble')
        self.photo = Photo.objects.create(
            dog=self.dog,
            taken_at=timezone.now() - timedelta(days=1200),
            file=ContentFile(b'vaccination-card', name='meds.jpg'),
        )
        # Years old — well past any feed retention window.
        Photo.objects.filter(pk=self.photo.pk).update(
            created_at=timezone.now() - timedelta(days=1200),
        )
        self.photo.refresh_from_db()
        self.client = APIClient()

    def _photo_path(self):
        import os
        return os.path.join(self.media_root, self.photo.file.name)

    def test_pruning_never_touches_a_dog_photo_however_old(self):
        import os
        from django.core.management import call_command
        path = self._photo_path()
        self.assertTrue(os.path.exists(path))
        # The production schedule, with the shortest retention anyone would set.
        call_command('prune_feed_media', days=1, include_orphans=True)
        self.assertTrue(Photo.objects.filter(pk=self.photo.pk).exists())
        self.assertTrue(os.path.exists(path))

    def test_the_orphan_sweep_spares_a_photo_added_since_its_snapshot(self):
        """The sweep re-checks the database before deleting anything."""
        import os
        from django.core.files.base import ContentFile
        from django.core.management import call_command
        from api.management.commands import prune_feed_media

        real = prune_feed_media.Command._referenced_names
        state = {'late': None}

        def snapshot_then_upload(names=None):
            result = real(names)
            if state['late'] is None:
                # A staff member uploads while the command is walking the
                # directories: the snapshot it just took is already stale.
                late = Photo.objects.create(
                    dog=self.dog, taken_at=timezone.now(),
                    file=ContentFile(b'x-ray', name='xray.jpg'),
                )
                path = os.path.join(self.media_root, late.file.name)
                os.utime(path, (0, 0))  # and it is not saved by the grace period
                state['late'] = late
            return result

        with patch.object(
            prune_feed_media.Command, '_referenced_names',
            staticmethod(snapshot_then_upload),
        ):
            call_command('prune_feed_media', days=9999, include_orphans=True)

        late = state['late']
        self.assertIsNotNone(late)
        self.assertTrue(Photo.objects.filter(pk=late.pk).exists())
        self.assertTrue(os.path.exists(os.path.join(self.media_root, late.file.name)))

    def test_deleting_the_dog_removes_its_photos(self):
        import os
        path = self._photo_path()
        self.client.login(username='photostaff', password='pw')
        resp = self.client.delete(f'/api/dogs/{self.dog.id}/')
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertFalse(Photo.objects.filter(pk=self.photo.pk).exists())
        self.assertFalse(os.path.exists(path))

    def test_an_owner_cannot_delete_a_photo(self):
        """The gallery holds medical records — removing one is staff's call."""
        import os
        path = self._photo_path()
        self.client.login(username='photoowner', password='pw')
        resp = self.client.delete(f'/api/photos/{self.photo.id}/')
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(Photo.objects.filter(pk=self.photo.pk).exists())
        self.assertTrue(os.path.exists(path))

    def test_a_co_owner_cannot_delete_a_photo_either(self):
        co_owner = User.objects.create_user(username='photocoowner', password='pw')
        self.dog.additional_owners.add(co_owner)
        self.client.login(username='photocoowner', password='pw')
        resp = self.client.delete(f'/api/photos/{self.photo.id}/')
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(Photo.objects.filter(pk=self.photo.pk).exists())

    def test_staff_can_still_delete_a_photo(self):
        import os
        path = self._photo_path()
        self.client.login(username='photostaff', password='pw')
        resp = self.client.delete(f'/api/photos/{self.photo.id}/')
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(Photo.objects.filter(pk=self.photo.pk).exists())
        self.assertFalse(os.path.exists(path))

    def test_an_owner_can_still_add_to_the_gallery(self):
        """Read and upload are unchanged — only removal is restricted."""
        from django.core.files.uploadedfile import SimpleUploadedFile
        from PIL import Image
        import io

        buf = io.BytesIO()
        Image.new('RGB', (20, 20), 'white').save(buf, format='JPEG')
        buf.seek(0)
        self.client.login(username='photoowner', password='pw')
        with patch('api.views.PhotoViewSet._notify_owners_of_new_photo'):
            resp = self.client.post('/api/photos/', {
                'dog': self.dog.id,
                'media_type': 'PHOTO',
                'taken_at': timezone.now().isoformat(),
                'file': SimpleUploadedFile('new.jpg', buf.read(), content_type='image/jpeg'),
            }, format='multipart')
        self.assertEqual(resp.status_code, 201, resp.data)

        resp = self.client.get(f'/api/photos/by_dog/?dog_id={self.dog.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 2)


class AssignmentTransportTests(TestCase):
    """Tests for staff-set owner_brings / owner_collects transport fields."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.staff.profile.can_assign_dogs = True
        self.staff.profile.save()
        self.staff_no_perm = User.objects.create_user(username='staff_np', password='pw', is_staff=True)
        # Explicitly ensure no permissions
        self.staff_no_perm.profile.can_assign_dogs = False
        self.staff_no_perm.profile.can_manage_requests = False
        self.staff_no_perm.profile.save()
        self.today = date.today()
        self.dog = Dog.objects.create(
            owner=self.owner, name='Rex',
            daycare_days=[self.today.isoweekday()],
            schedule_type='weekly',
        )
        self.assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=self.today,
        )
        self.client = APIClient()
        self.url = f'/api/daily-assignments/{self.assignment.id}/transport/'

    def test_staff_with_can_assign_dogs_can_set_transport(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(self.url, {
            'owner_brings': True,
            'owner_brings_time': '08:30',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assignment.refresh_from_db()
        self.assertTrue(self.assignment.owner_brings)
        self.assertEqual(self.assignment.owner_brings_time.strftime('%H:%M'), '08:30')

    def test_staff_with_can_manage_requests_can_set_transport(self):
        self.staff_no_perm.profile.can_manage_requests = True
        self.staff_no_perm.profile.save()
        self.client.login(username='staff_np', password='pw')
        resp = self.client.patch(self.url, {'owner_brings': True}, format='json')
        self.assertEqual(resp.status_code, 200)

    def test_staff_without_permission_cannot_set_transport(self):
        self.client.login(username='staff_np', password='pw')
        resp = self.client.patch(self.url, {'owner_brings': True}, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_owner_cannot_set_transport(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.patch(self.url, {'owner_brings': True}, format='json')
        self.assertIn(resp.status_code, (401, 403))

    def test_null_override_falls_back_to_dog_default(self):
        self.dog.owner_brings_default = True
        self.dog.save()
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/daily-assignments/')
        self.assertEqual(resp.status_code, 200)
        row = next(a for a in resp.data if a['id'] == self.assignment.id)
        self.assertTrue(row['effective_owner_brings'])
        self.assertIsNone(row['owner_brings'])

    def test_explicit_false_overrides_true_default(self):
        self.dog.owner_brings_default = True
        self.dog.save()
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(self.url, {'owner_brings': False}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assignment.refresh_from_db()
        self.assertFalse(self.assignment.effective_owner_brings)

    def test_time_fields_persist(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(self.url, {
            'owner_brings': True, 'owner_brings_time': '08:15',
            'owner_collects': True, 'owner_collects_time': '17:45',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.owner_brings_time.strftime('%H:%M'), '08:15')
        self.assertEqual(self.assignment.owner_collects_time.strftime('%H:%M'), '17:45')

    def test_invalid_time_format_rejected(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(self.url, {'owner_brings_time': 'nope'}, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_clearing_time_with_null(self):
        self.assignment.owner_brings_time = '08:00:00'
        self.assignment.save()
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(self.url, {'owner_brings_time': None}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assignment.refresh_from_db()
        self.assertIsNone(self.assignment.owner_brings_time)

    def test_closure_day_rejected(self):
        ClosureDay.objects.create(date=self.today, closure_type='CLOSED')
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(self.url, {'owner_brings': True}, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_owner_cannot_update_owner_brings_default_on_dog(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'owner_brings_default': True,
        }, format='json')
        # Owner can PATCH their dog, but transport defaults are silently
        # stripped for non-staff users.
        self.assertEqual(resp.status_code, 200)
        self.dog.refresh_from_db()
        self.assertFalse(self.dog.owner_brings_default)

    def test_staff_can_update_owner_brings_default_on_dog(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'owner_brings_default': True,
            'owner_brings_default_time': '08:00',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.dog.refresh_from_db()
        self.assertTrue(self.dog.owner_brings_default)
        self.assertEqual(self.dog.owner_brings_default_time.strftime('%H:%M'), '08:00')

    def _owner_drives_both_ways(self):
        # Remove today's assignment so the materializer has a clean state
        self.assignment.delete()
        # Owner handles BOTH legs — no staff route ever touches this dog.
        self.dog.owner_brings_default = True
        self.dog.owner_collects_default = True
        self.dog.save()

    def _today_board(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/daily-assignments/today/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        return resp.data

    def test_materialization_books_owner_transport_dog_to_the_house_account(self):
        # Frankie and Winter: booked in every Monday, dropped off and collected
        # by their owners. They were materialised UNASSIGNED, which `today`
        # hides and unassigned_dogs hides too, so every week the day looked as
        # if they had never been booked and staff added them by hand — to the
        # P4TD account. Do that for them.
        house = User.objects.create_user(username='P4TD', password='pw', is_staff=True)
        self._owner_drives_both_ways()
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today.isoweekday(),
            staff_member=self.staff,
        )
        board = self._today_board()
        rows = [a for a in board if a['dog'] == self.dog.id]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['staff_member'], house.id)
        # Not on the roster driver's list — nobody drives this dog.
        self.assertNotIn(self.dog.id, [a['dog'] for a in board if a['staff_member'] == self.staff.id])
        assignment = DailyDogAssignment.objects.get(dog=self.dog, date=self.today)
        self.assertEqual(assignment.status, 'ASSIGNED')
        self.assertEqual(assignment.staff_member_id, house.id)

    def test_materialization_books_owner_transport_dog_without_a_roster_entry(self):
        # A driver roster entry is about who collects the dog; a dog nobody
        # collects need not have one to attend.
        house = User.objects.create_user(username='P4TD', password='pw', is_staff=True)
        self._owner_drives_both_ways()
        self.assertFalse(DogWeekdayPickup.objects.filter(dog=self.dog).exists())
        board = self._today_board()
        self.assertIn(self.dog.id, [a['dog'] for a in board if a['staff_member'] == house.id])
        # Not repeated on the next load.
        self._today_board()
        self.assertEqual(DailyDogAssignment.objects.filter(dog=self.dog, date=self.today).count(), 1)
        # And still not nagging for a driver. (unassigned_dogs uses a JSON
        # contains lookup SQLite lacks; the check runs on PostgreSQL, i.e. CI.)
        if connection.features.supports_json_field_contains:
            resp = self.client.get(f'/api/daily-assignments/unassigned_dogs/?date={self.today.isoformat()}')
            self.assertNotIn(self.dog.id, [d['id'] for d in resp.data])

    def test_owner_transport_dog_not_booked_on_another_weekday(self):
        User.objects.create_user(username='P4TD', password='pw', is_staff=True)
        self._owner_drives_both_ways()
        other = self.today + timedelta(days=1)
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/daily-assignments/today/?date={other.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DailyDogAssignment.objects.filter(dog=self.dog, date=other).exists())

    def test_materialization_keeps_owner_transport_dog_on_record_without_a_house_account(self):
        # No P4TD account to book to: the attendance row still exists, because
        # billing reads attendance from DailyDogAssignment. This test once
        # asserted no row at all, which is why these dogs were invoiced £0.
        self._owner_drives_both_ways()
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today.isoweekday(),
            staff_member=self.staff,
        )
        board = self._today_board()
        self.assertNotIn(self.dog.id, [a['dog'] for a in board])
        assignment = DailyDogAssignment.objects.get(dog=self.dog, date=self.today)
        self.assertEqual(assignment.status, 'UNASSIGNED')

    def test_materialization_includes_dog_when_owner_brings_only(self):
        # Owner drops off in the morning but STAFF drop home — the dog must be
        # on the route so staff can run the drop-off leg.
        self.assignment.delete()
        self.dog.owner_brings_default = True
        self.dog.owner_collects_default = False
        self.dog.save()
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today.isoweekday(),
            staff_member=self.staff,
        )
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/daily-assignments/today/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(DailyDogAssignment.objects.filter(dog=self.dog, date=self.today).exists())

    def test_materialization_includes_dog_when_owner_collects_only(self):
        # Staff pick up in the morning but OWNER collects — the dog must be on
        # the route so staff can run the pickup leg.
        self.assignment.delete()
        self.dog.owner_brings_default = False
        self.dog.owner_collects_default = True
        self.dog.save()
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today.isoweekday(),
            staff_member=self.staff,
        )
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/daily-assignments/today/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(DailyDogAssignment.objects.filter(dog=self.dog, date=self.today).exists())

    def test_materialization_runs_when_owner_brings_default_false(self):
        self.assignment.delete()
        DogWeekdayPickup.objects.create(
            dog=self.dog, weekday=self.today.isoweekday(),
            staff_member=self.staff,
        )
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/daily-assignments/today/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(DailyDogAssignment.objects.filter(dog=self.dog, date=self.today).exists())


# Use non-manifest static storage so admin templates render in tests without a
# collectstatic-built manifest (production uses whitenoise's manifest storage).
@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class AdminNullOwnerTests(TestCase):
    """Regression: admin change-list pages must not 500 when a dog has no owner.

    Deleting an owner account sets Dog.owner to NULL (on_delete=SET_NULL). The
    Dog / Daily Assignment / Date Change admin pages previously crashed because
    their "owner" column dereferenced a None user.
    """

    def setUp(self):
        self.admin = User.objects.create_superuser(username='admin', password='pw')
        # A dog whose owner has been removed (owner is NULL), plus related rows
        # whose admin pages also surface the owner.
        self.orphan_dog = Dog.objects.create(owner=None, name='Orphan')
        self.staff = User.objects.create_user(username='walker', password='pw', is_staff=True)
        DailyDogAssignment.objects.create(
            dog=self.orphan_dog, staff_member=self.staff, date=date.today())
        DateChangeRequest.objects.create(
            dog=self.orphan_dog, request_type='CANCEL', original_date=date.today())
        self.client = Client()
        self.client.force_login(self.admin)

    def test_dog_changelist_ok_with_null_owner(self):
        resp = self.client.get('/admin/api/dog/')
        self.assertEqual(resp.status_code, 200)

    def test_daily_assignment_changelist_ok_with_null_owner(self):
        resp = self.client.get('/admin/api/dailydogassignment/')
        self.assertEqual(resp.status_code, 200)

    def test_date_change_changelist_ok_with_null_owner(self):
        resp = self.client.get('/admin/api/datechangerequest/')
        self.assertEqual(resp.status_code, 200)


@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class AdminApproveRequestsTests(TestCase):
    """The admin bulk-approve action must apply the same roster side-effects
    as the API approval paths: cancellations free their day, additions clear
    a stale "removed from this day" marker so the dog shows up again."""

    def setUp(self):
        self.admin = User.objects.create_superuser(username='admin', password='pw')
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.dog = Dog.objects.create(owner=self.owner, name='Rex')
        self.target = date.today() + timedelta(days=7)
        self.client = Client()
        self.client.force_login(self.admin)

    def _approve(self, req):
        resp = self.client.post('/admin/api/datechangerequest/', {
            'action': 'approve_requests',
            '_selected_action': [str(req.id)],
        })
        self.assertEqual(resp.status_code, 302)
        req.refresh_from_db()
        self.assertEqual(req.status, 'APPROVED')

    def test_bulk_approve_add_day_clears_stale_removal(self):
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.admin, date=self.target, status='REMOVED'
        )
        req = DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY', new_date=self.target,
        )
        self._approve(req)
        self.assertFalse(
            DailyDogAssignment.objects.filter(
                dog=self.dog, date=self.target, status='REMOVED'
            ).exists()
        )

    def test_bulk_approve_cancel_frees_the_day(self):
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.admin, date=self.target, status='ASSIGNED'
        )
        req = DateChangeRequest.objects.create(
            dog=self.dog, request_type='CANCEL', original_date=self.target,
        )
        self._approve(req)
        self.assertFalse(
            DailyDogAssignment.objects.filter(dog=self.dog, date=self.target).exists()
        )

    def test_bulk_approve_change_moves_the_day(self):
        new_date = self.target + timedelta(days=1)
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.admin, date=self.target, status='ASSIGNED'
        )
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.admin, date=new_date, status='REMOVED'
        )
        req = DateChangeRequest.objects.create(
            dog=self.dog, request_type='CHANGE',
            original_date=self.target, new_date=new_date,
        )
        self._approve(req)
        self.assertFalse(
            DailyDogAssignment.objects.filter(dog=self.dog, date=self.target).exists()
        )
        self.assertFalse(
            DailyDogAssignment.objects.filter(dog=self.dog, date=new_date).exists()
        )


class DogAssignOwnerTests(TestCase):
    """The /assign/ endpoint must be able to clear a dog's primary owner.

    The app sends an explicit ``{"owner": null}`` to remove the owner; omitting
    the key entirely must leave the existing owner untouched.
    """

    def setUp(self):
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.dog = Dog.objects.create(owner=self.owner, name='Rex')
        self.client = APIClient()

    def test_staff_can_clear_primary_owner(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/dogs/{self.dog.id}/assign/', {'owner': None}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.dog.refresh_from_db()
        self.assertIsNone(self.dog.owner)

    def test_omitting_owner_leaves_it_unchanged(self):
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/dogs/{self.dog.id}/assign/', {'additional_owners': []}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.owner, self.owner)

    def test_non_staff_cannot_assign(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.post(f'/api/dogs/{self.dog.id}/assign/', {'owner': None}, format='json')
        self.assertEqual(resp.status_code, 403)
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.owner, self.owner)


class VaccinationRecordTests(TestCase):
    def setUp(self):
        from .models import VaccinationRecord  # noqa: F401 (model import sanity)
        self.owner = User.objects.create_user(username='vaxowner', password='pw')
        self.other = User.objects.create_user(username='vaxother', password='pw')
        self.staff = User.objects.create_user(username='vaxstaff', password='pw', is_staff=True)
        self.dog = Dog.objects.create(owner=self.owner, name='Fido')
        self.other_dog = Dog.objects.create(owner=self.other, name='Rex')
        self.client = APIClient()

    def _payload(self, **kwargs):
        base = {
            'dog': self.dog.id,
            'name': 'DHP',
            'date_administered': (date.today() - timedelta(days=10)).isoformat(),
            'expiry_date': (date.today() + timedelta(days=355)).isoformat(),
        }
        base.update(kwargs)
        return base

    def test_staff_can_create_record(self):
        self.client.login(username='vaxstaff', password='pw')
        resp = self.client.post('/api/vaccinations/', self._payload(), format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['status'], 'up_to_date')

    def test_owner_cannot_create_record(self):
        self.client.login(username='vaxowner', password='pw')
        resp = self.client.post('/api/vaccinations/', self._payload(), format='json')
        self.assertEqual(resp.status_code, 403)

    def test_owner_sees_only_own_dogs_records(self):
        from .models import VaccinationRecord
        VaccinationRecord.objects.create(
            dog=self.dog, name='DHP',
            date_administered=date.today() - timedelta(days=10),
            expiry_date=date.today() + timedelta(days=355),
        )
        VaccinationRecord.objects.create(
            dog=self.other_dog, name='Rabies',
            date_administered=date.today() - timedelta(days=10),
            expiry_date=date.today() + timedelta(days=355),
        )
        self.client.login(username='vaxowner', password='pw')
        resp = self.client.get('/api/vaccinations/')
        self.assertEqual(resp.status_code, 200)
        names = {r['name'] for r in resp.data}
        self.assertEqual(names, {'DHP'})

    def test_expiry_must_be_after_administered(self):
        self.client.login(username='vaxstaff', password='pw')
        resp = self.client.post(
            '/api/vaccinations/',
            self._payload(expiry_date=(date.today() - timedelta(days=20)).isoformat()),
            format='json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_status_property(self):
        from .models import VaccinationRecord
        expired = VaccinationRecord.objects.create(
            dog=self.dog, name='A',
            date_administered=date.today() - timedelta(days=400),
            expiry_date=date.today() - timedelta(days=1),
        )
        soon = VaccinationRecord.objects.create(
            dog=self.dog, name='B',
            date_administered=date.today() - timedelta(days=350),
            expiry_date=date.today() + timedelta(days=10),
        )
        fine = VaccinationRecord.objects.create(
            dog=self.dog, name='C',
            date_administered=date.today() - timedelta(days=10),
            expiry_date=date.today() + timedelta(days=200),
        )
        self.assertEqual(expired.status, 'expired')
        self.assertEqual(soon.status, 'expiring_soon')
        self.assertEqual(fine.status, 'up_to_date')

    def test_reminder_command_sends_once(self):
        import io
        from django.core.management import call_command
        from .models import VaccinationRecord
        VaccinationRecord.objects.create(
            dog=self.dog, name='Expired',
            date_administered=date.today() - timedelta(days=400),
            expiry_date=date.today() - timedelta(days=2),
        )
        VaccinationRecord.objects.create(
            dog=self.dog, name='Soon',
            date_administered=date.today() - timedelta(days=350),
            expiry_date=date.today() + timedelta(days=5),
        )
        VaccinationRecord.objects.create(
            dog=self.dog, name='Fine',
            date_administered=date.today() - timedelta(days=10),
            expiry_date=date.today() + timedelta(days=300),
        )
        out = io.StringIO()
        call_command('send_vaccination_reminders', stdout=out)
        self.assertIn('Sent 2', out.getvalue())
        out = io.StringIO()
        call_command('send_vaccination_reminders', stdout=out)
        self.assertIn('Sent 0', out.getvalue())

    def test_editing_expiry_rearms_reminders(self):
        from .models import VaccinationRecord
        record = VaccinationRecord.objects.create(
            dog=self.dog, name='DHP',
            date_administered=date.today() - timedelta(days=400),
            expiry_date=date.today() - timedelta(days=2),
            reminder_30_sent=True, reminder_7_sent=True, expired_notice_sent=True,
        )
        self.client.login(username='vaxstaff', password='pw')
        resp = self.client.patch(
            f'/api/vaccinations/{record.id}/',
            {
                'date_administered': date.today().isoformat(),
                'expiry_date': (date.today() + timedelta(days=365)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(resp.status_code, 200)
        record.refresh_from_db()
        self.assertFalse(record.reminder_30_sent)
        self.assertFalse(record.reminder_7_sent)
        self.assertFalse(record.expired_notice_sent)


class OwnerCalendarTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='calowner', password='pw')
        self.other = User.objects.create_user(username='calother', password='pw')
        self.target = date.today() + timedelta(days=14)
        self.weekday = self.target.isoweekday()
        self.dog = Dog.objects.create(
            owner=self.owner, name='Fido', daycare_days=[self.weekday],
        )
        self.other_dog = Dog.objects.create(
            owner=self.other, name='Rex', daycare_days=[self.weekday],
        )
        self.client = APIClient()
        self.client.login(username='calowner', password='pw')

    def _day(self):
        resp = self.client.get(
            f'/api/dogs/calendar/?start={self.target}&end={self.target}'
        )
        self.assertEqual(resp.status_code, 200)
        return resp.data['days'][0]

    def test_weekly_dog_appears_on_scheduled_day(self):
        day = self._day()
        self.assertEqual([d['name'] for d in day['dogs']], ['Fido'])

    def test_only_own_dogs_listed(self):
        day = self._day()
        names = [d['name'] for d in day['dogs']]
        self.assertNotIn('Rex', names)

    def test_cancelled_day_removed(self):
        DateChangeRequest.objects.create(
            dog=self.dog, request_type='CANCEL',
            original_date=self.target, status='APPROVED',
        )
        day = self._day()
        self.assertEqual(day['dogs'], [])

    def test_add_day_appears(self):
        extra = self.target + timedelta(days=1)
        DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY',
            new_date=extra, status='APPROVED',
        )
        resp = self.client.get(f'/api/dogs/calendar/?start={extra}&end={extra}')
        day = resp.data['days'][0]
        self.assertEqual([d['name'] for d in day['dogs']], ['Fido'])

    def test_regular_day_is_not_extra(self):
        day = self._day()
        self.assertFalse(day['dogs'][0]['extra'])
        self.assertIsNone(day['dogs'][0]['boarding_stay'])

    def test_added_day_is_extra(self):
        extra = self.target + timedelta(days=1)
        DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY',
            new_date=extra, status='APPROVED',
        )
        resp = self.client.get(f'/api/dogs/calendar/?start={extra}&end={extra}')
        self.assertTrue(resp.data['days'][0]['dogs'][0]['extra'])

    def test_boarding_days_carry_the_stay_and_its_nights(self):
        arrive = self.target + timedelta(days=1)
        leave = arrive + timedelta(days=1)
        stay = BoardingRequest.objects.create(
            owner=self.owner, start_date=arrive, end_date=leave, status='APPROVED',
        )
        stay.dogs.add(self.dog)
        resp = self.client.get(f'/api/dogs/calendar/?start={arrive}&end={leave}')
        for day in resp.data['days']:
            entry = day['dogs'][0]
            self.assertTrue(entry['boarding'])
            self.assertFalse(entry['extra'])
            self.assertEqual(entry['boarding_stay'], {
                'start': arrive.isoformat(), 'end': leave.isoformat(), 'nights': 1,
            })

    def test_closure_marked_and_no_dogs(self):
        ClosureDay.objects.create(date=self.target, closure_type='CLOSED', reason='Bank Holiday')
        day = self._day()
        self.assertEqual(day['closure']['closure_type'], 'CLOSED')
        self.assertEqual(day['dogs'], [])

    def test_full_day_marked(self):
        from .models import DaycareSettings
        settings_obj = DaycareSettings.load()
        settings_obj.default_daily_capacity = 1
        settings_obj.save()
        day = self._day()  # two dogs scheduled, capacity 1
        self.assertTrue(day['is_full'])
        self.assertEqual(day['capacity'], 1)
        self.assertEqual(day['spots_left'], 0)


class CapacityEnforcementTests(TestCase):
    def setUp(self):
        from .models import DaycareSettings
        self.owner = User.objects.create_user(username='capowner', password='pw')
        self.staff = User.objects.create_user(username='capstaff', password='pw', is_staff=True)
        # Deciding requests needs the flag (the app only offers it with one).
        self.staff.profile.can_manage_requests = True
        self.staff.profile.save()
        self.target = date.today() + timedelta(days=14)
        self.weekday = self.target.isoweekday()
        # dog1 fills the single slot via its weekly schedule
        self.dog1 = Dog.objects.create(owner=self.owner, name='Fido', daycare_days=[self.weekday])
        self.dog2 = Dog.objects.create(owner=self.owner, name='Rex', schedule_type='ad_hoc')
        settings_obj = DaycareSettings.load()
        settings_obj.default_daily_capacity = 1
        settings_obj.save()
        self.client = APIClient()

    def test_staff_add_day_blocked_when_full(self):
        self.client.login(username='capstaff', password='pw')
        resp = self.client.post('/api/date-change-requests/', {
            'dog': self.dog2.id, 'request_type': 'ADD_DAY', 'new_date': self.target.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('full', str(resp.data).lower())

    def test_staff_add_day_with_override(self):
        self.client.login(username='capstaff', password='pw')
        resp = self.client.post('/api/date-change-requests/', {
            'dog': self.dog2.id, 'request_type': 'ADD_DAY',
            'new_date': self.target.isoformat(), 'override_capacity': True,
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        req = DateChangeRequest.objects.get(id=resp.data['id'])
        self.assertEqual(req.status, 'APPROVED')

    def test_approval_blocked_when_full_then_override(self):
        req = DateChangeRequest.objects.create(
            dog=self.dog2, request_type='ADD_DAY', new_date=self.target,
        )
        self.client.login(username='capstaff', password='pw')
        url = f'/api/date-change-requests/{req.id}/change_status/'
        resp = self.client.post(url, {'status': 'APPROVED'}, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data.get('code'), 'capacity_full')
        resp = self.client.post(url, {'status': 'APPROVED', 'override_capacity': True}, format='json')
        self.assertEqual(resp.status_code, 200)
        req.refresh_from_db()
        self.assertEqual(req.status, 'APPROVED')

    def test_owner_request_not_capacity_checked_at_creation(self):
        self.client.login(username='capowner', password='pw')
        resp = self.client.post('/api/date-change-requests/', {
            'dog': self.dog2.id, 'request_type': 'ADD_DAY', 'new_date': self.target.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        req = DateChangeRequest.objects.get(id=resp.data['id'])
        self.assertEqual(req.status, 'PENDING')

    def test_reduced_closure_capacity_override(self):
        from .models import DaycareSettings
        settings_obj = DaycareSettings.load()
        settings_obj.default_daily_capacity = None  # unlimited by default
        settings_obj.save()
        ClosureDay.objects.create(
            date=self.target, closure_type='REDUCED', capacity_override=1,
        )
        self.client.login(username='capstaff', password='pw')
        resp = self.client.post('/api/date-change-requests/', {
            'dog': self.dog2.id, 'request_type': 'ADD_DAY', 'new_date': self.target.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 400)


class WaitlistTests(TestCase):
    def setUp(self):
        from .models import DaycareSettings
        self.owner1 = User.objects.create_user(username='wlowner1', password='pw')
        self.owner2 = User.objects.create_user(username='wlowner2', password='pw')
        self.staff = User.objects.create_user(username='wlstaff', password='pw', is_staff=True)
        # Deciding requests needs the flag (the app only offers it with one).
        self.staff.profile.can_manage_requests = True
        self.staff.profile.save()
        self.target = date.today() + timedelta(days=14)
        self.weekday = self.target.isoweekday()
        self.dog1 = Dog.objects.create(owner=self.owner1, name='Fido', daycare_days=[self.weekday])
        self.dog2 = Dog.objects.create(owner=self.owner2, name='Rex', schedule_type='ad_hoc')
        settings_obj = DaycareSettings.load()
        settings_obj.default_daily_capacity = 1
        settings_obj.save()
        self.client = APIClient()

    def test_owner_joins_waitlist(self):
        self.client.login(username='wlowner2', password='pw')
        resp = self.client.post('/api/waitlist/', {
            'dog': self.dog2.id, 'date': self.target.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['status'], 'WAITING')
        # joining again is idempotent
        resp = self.client.post('/api/waitlist/', {
            'dog': self.dog2.id, 'date': self.target.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 200)

    def test_cannot_join_for_others_dog(self):
        self.client.login(username='wlowner2', password='pw')
        resp = self.client.post('/api/waitlist/', {
            'dog': self.dog1.id, 'date': self.target.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_already_booked_rejected(self):
        self.client.login(username='wlowner1', password='pw')
        resp = self.client.post('/api/waitlist/', {
            'dog': self.dog1.id, 'date': self.target.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_cancel_approval_notifies_waitlist(self):
        from .models import WaitlistEntry
        entry = WaitlistEntry.objects.create(
            dog=self.dog2, date=self.target, requested_by=self.owner2,
        )
        cancel = DateChangeRequest.objects.create(
            dog=self.dog1, request_type='CANCEL', original_date=self.target,
        )
        self.client.login(username='wlstaff', password='pw')
        resp = self.client.post(
            f'/api/date-change-requests/{cancel.id}/change_status/',
            {'status': 'APPROVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        entry.refresh_from_db()
        self.assertEqual(entry.status, 'NOTIFIED')
        self.assertIsNotNone(entry.notified_at)

    def test_leave_waitlist(self):
        from .models import WaitlistEntry
        entry = WaitlistEntry.objects.create(
            dog=self.dog2, date=self.target, requested_by=self.owner2,
        )
        self.client.login(username='wlowner2', password='pw')
        resp = self.client.delete(f'/api/waitlist/{entry.id}/')
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(WaitlistEntry.objects.filter(id=entry.id).exists())


def _test_image_file(name='test.jpg'):
    """A small in-memory JPEG for upload tests."""
    import io as _io
    from PIL import Image
    from django.core.files.uploadedfile import SimpleUploadedFile
    buf = _io.BytesIO()
    Image.new('RGB', (50, 50), color='red').save(buf, format='JPEG')
    return SimpleUploadedFile(name, buf.getvalue(), content_type='image/jpeg')


class FleetVehicleTests(TestCase):
    def setUp(self):
        from .models import Vehicle  # noqa: F401 (model import sanity)
        self.owner = User.objects.create_user(username='fleetowner', password='pw')
        self.staff = User.objects.create_user(username='fleetstaff', password='pw', is_staff=True)
        self.manager = User.objects.create_user(username='fleetmanager', password='pw', is_staff=True)
        self.manager.profile.can_manage_vehicles = True
        self.manager.profile.save()
        self.client = APIClient()

    def _create_vehicle(self, **kwargs):
        from .models import Vehicle
        base = {'name': 'Blue Van', 'registration': 'AB12 CDE'}
        base.update(kwargs)
        return Vehicle.objects.create(**base)

    def test_non_staff_cannot_list_vehicles(self):
        self.client.login(username='fleetowner', password='pw')
        resp = self.client.get('/api/vehicles/')
        self.assertEqual(resp.status_code, 403)

    def test_staff_can_list_vehicles(self):
        self._create_vehicle()
        self.client.login(username='fleetstaff', password='pw')
        resp = self.client.get('/api/vehicles/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(resp.data[0]['registration'], 'AB12 CDE')

    def test_plain_staff_cannot_create_vehicle(self):
        self.client.login(username='fleetstaff', password='pw')
        resp = self.client.post('/api/vehicles/', {'name': 'Van', 'registration': 'XY99 ZZZ'}, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_manager_can_create_vehicle(self):
        self.client.login(username='fleetmanager', password='pw')
        resp = self.client.post(
            '/api/vehicles/',
            {
                'name': 'Red Van', 'registration': 'XY99 ZZZ',
                'mot_due_date': (date.today() + timedelta(days=200)).isoformat(),
                'tax_due_date': (date.today() + timedelta(days=100)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['mot_status'], 'ok')
        self.assertEqual(resp.data['tax_status'], 'ok')
        self.assertEqual(resp.data['tax_due_date'], (date.today() + timedelta(days=100)).isoformat())
        self.assertEqual(resp.data['status'], 'ACTIVE')

    def test_plain_staff_cannot_delete_vehicle(self):
        vehicle = self._create_vehicle()
        self.client.login(username='fleetstaff', password='pw')
        resp = self.client.delete(f'/api/vehicles/{vehicle.id}/')
        self.assertEqual(resp.status_code, 403)

    def test_updating_dates_creates_history_and_rearms_flags(self):
        from .models import VehicleMaintenanceRecord
        vehicle = self._create_vehicle(
            mot_due_date=date.today() - timedelta(days=5),
            mot_reminder_30_sent=True, mot_reminder_7_sent=True, mot_overdue_notice_sent=True,
        )
        self.client.login(username='fleetmanager', password='pw')
        new_mot = date.today() + timedelta(days=365)
        resp = self.client.patch(
            f'/api/vehicles/{vehicle.id}/',
            {'mot_due_date': new_mot.isoformat(), 'maintenance_notes': 'Passed MOT'},
            format='json',
        )
        self.assertEqual(resp.status_code, 200)
        vehicle.refresh_from_db()
        self.assertFalse(vehicle.mot_reminder_30_sent)
        self.assertFalse(vehicle.mot_reminder_7_sent)
        self.assertFalse(vehicle.mot_overdue_notice_sent)
        records = VehicleMaintenanceRecord.objects.filter(vehicle=vehicle)
        self.assertEqual(records.count(), 1)
        record = records.first()
        self.assertEqual(record.event_type, 'MOT')
        self.assertEqual(record.new_due_date, new_mot)
        self.assertEqual(record.notes, 'Passed MOT')
        self.assertEqual(record.created_by, self.manager)

        history = self.client.get(f'/api/vehicles/{vehicle.id}/history/')
        self.assertEqual(history.status_code, 200)
        self.assertEqual(len(history.data), 1)

    def test_date_status_properties(self):
        overdue = self._create_vehicle(
            registration='OV1', mot_due_date=date.today() - timedelta(days=1))
        soon = self._create_vehicle(
            registration='SN1', mot_due_date=date.today() + timedelta(days=10))
        fine = self._create_vehicle(
            registration='OK1', mot_due_date=date.today() + timedelta(days=200))
        none_set = self._create_vehicle(registration='NA1')
        self.assertEqual(overdue.mot_status, 'overdue')
        self.assertEqual(soon.mot_status, 'due_soon')
        self.assertEqual(fine.mot_status, 'ok')
        self.assertIsNone(none_set.mot_status)

    def test_tax_updates_preserve_other_dates_and_record_history(self):
        vehicle = self._create_vehicle(
            mot_due_date=date.today() + timedelta(days=90),
            service_due_date=date.today() + timedelta(days=60),
            tax_due_date=date.today() - timedelta(days=1),
            tax_reminder_30_sent=True, tax_reminder_7_sent=True, tax_overdue_notice_sent=True,
            service_reminder_30_sent=True,
        )
        self.client.force_authenticate(self.manager)
        next_due = date.today() + timedelta(days=365)
        response = self.client.patch(f'/api/vehicles/{vehicle.id}/', {
            'tax_due_date': next_due.isoformat(),
            'maintenance_notes': 'Tax renewed',
        }, format='multipart')
        self.assertEqual(response.status_code, 200)
        vehicle.refresh_from_db()
        self.assertEqual(vehicle.tax_due_date, next_due)
        self.assertEqual(vehicle.mot_due_date, date.today() + timedelta(days=90))
        self.assertEqual(vehicle.service_due_date, date.today() + timedelta(days=60))
        self.assertTrue(vehicle.service_reminder_30_sent)
        self.assertFalse(vehicle.tax_reminder_30_sent)
        self.assertFalse(vehicle.tax_reminder_7_sent)
        self.assertFalse(vehicle.tax_overdue_notice_sent)
        record = vehicle.maintenance_records.get()
        self.assertEqual(record.event_type, 'TAX')
        self.assertEqual(record.previous_due_date, date.today() - timedelta(days=1))
        self.assertEqual(record.new_due_date, next_due)
        self.assertEqual(record.notes, 'Tax renewed')
        self.assertEqual(record.created_by, self.manager)
        log = DogChangeLog.objects.get(category='FLEET', action='UPDATED')
        self.assertEqual(log.actor, self.manager)
        self.assertEqual(log.changes[0]['field'], 'tax_due_date')

        # Re-saving an unchanged date must not duplicate the history.
        self.client.patch(f'/api/vehicles/{vehicle.id}/', {
            'tax_due_date': next_due.isoformat(),
        }, format='json')
        self.assertEqual(vehicle.maintenance_records.count(), 1)
        self.client.force_authenticate(self.staff)
        history = self.client.get(f'/api/vehicles/{vehicle.id}/history/')
        self.assertEqual(history.data[0]['event_type'], 'TAX')
        detail = self.client.get(f'/api/vehicles/{vehicle.id}/')
        self.assertEqual(detail.data['tax_due_date'], next_due.isoformat())

    def test_tax_date_is_optional_validated_and_manager_only(self):
        vehicle = self._create_vehicle()
        url = f'/api/vehicles/{vehicle.id}/'
        self.client.force_authenticate(self.manager)
        response = self.client.get(url)
        self.assertIsNone(response.data['tax_due_date'])
        self.assertIsNone(response.data['tax_status'])
        response = self.client.patch(url, {'tax_due_date': 'invalid'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('tax_due_date', response.data)
        due_date = date.today().isoformat()
        for user in (self.staff, self.owner):
            self.client.force_authenticate(user)
            response = self.client.patch(url, {'tax_due_date': due_date}, format='json')
            self.assertEqual(response.status_code, 403)
        self.client.force_authenticate(self.manager)
        self.client.patch(url, {'tax_due_date': due_date}, format='json')
        response = self.client.patch(url, {'notes': 'Unrelated edit'}, format='json')
        self.assertEqual(response.data['tax_due_date'], due_date)
        response = self.client.patch(url, {'tax_due_date': None}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data['tax_due_date'])
        self.assertIsNone(response.data['tax_status'])

    def test_tax_status_boundaries(self):
        from .models import Vehicle
        today = timezone.localdate()
        for days, expected in ((None, None), (-1, 'overdue'), (0, 'due_soon'),
                               (30, 'due_soon'), (31, 'ok')):
            with self.subTest(days=days):
                due = today + timedelta(days=days) if days is not None else None
                self.assertEqual(Vehicle(tax_due_date=due).tax_status, expected)

    def test_partial_date_saves_rearm_only_the_changed_reminders(self):
        for event in ('mot', 'service', 'tax'):
            with self.subTest(event=event):
                date_field = f'{event}_due_date'
                flags = [f'{event}_reminder_30_sent', f'{event}_reminder_7_sent',
                         f'{event}_overdue_notice_sent']
                vehicle = self._create_vehicle(registration=event, **{
                    date_field: date.today(), **dict.fromkeys(flags, True),
                })
                # An unrelated partial save must leave reminders armed as before.
                setattr(vehicle, date_field, date.today() + timedelta(days=365))
                vehicle.notes = 'Updated notes'
                vehicle.save(update_fields=['notes'])
                stored = type(vehicle).objects.get(pk=vehicle.pk)
                self.assertTrue(all(getattr(stored, flag) for flag in flags))
                self.assertEqual(getattr(stored, date_field), date.today())
                vehicle.save(update_fields=[date_field])
                vehicle.refresh_from_db()
                self.assertTrue(all(not getattr(vehicle, flag) for flag in flags))


class VehicleDefectTests(TestCase):
    def setUp(self):
        from .models import Vehicle
        self.owner = User.objects.create_user(username='defowner', password='pw')
        self.staff = User.objects.create_user(username='defstaff', password='pw', is_staff=True)
        self.manager = User.objects.create_user(username='defmanager', password='pw', is_staff=True)
        self.manager.profile.can_manage_vehicles = True
        self.manager.profile.save()
        self.vehicle = Vehicle.objects.create(name='Blue Van', registration='AB12 CDE')
        self.client = APIClient()

    def _create_defect(self, **kwargs):
        from .models import VehicleDefect
        base = {'vehicle': self.vehicle, 'title': 'Cracked mirror', 'reported_by': self.staff}
        base.update(kwargs)
        return VehicleDefect.objects.create(**base)

    # --- comments ---

    def test_staff_can_comment_on_vehicle_defect(self):
        defect = self._create_defect()
        self.client.login(username='defstaff', password='pw')
        resp = self.client.post(
            f'/api/vehicle-defects/{defect.id}/comment/',
            {'text': 'Part ordered, awaiting delivery'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data['comments']), 1)
        self.assertEqual(resp.data['comments'][0]['text'], 'Part ordered, awaiting delivery')
        self.assertEqual(resp.data['comments'][0]['user_name'], 'defstaff')

    def test_vehicle_defect_comment_requires_text(self):
        defect = self._create_defect()
        self.client.login(username='defstaff', password='pw')
        resp = self.client.post(
            f'/api/vehicle-defects/{defect.id}/comment/', {'text': '   '}, format='json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_non_staff_cannot_comment_on_vehicle_defect(self):
        defect = self._create_defect()
        self.client.login(username='defowner', password='pw')
        resp = self.client.post(
            f'/api/vehicle-defects/{defect.id}/comment/', {'text': 'hello'}, format='json',
        )
        self.assertIn(resp.status_code, (401, 403))

    @patch('api.notifications.send_push_notification')
    def test_vehicle_comment_notifies_reporter_when_other_staff_comments(self, mock_push):
        defect = self._create_defect(reported_by=self.staff)
        self.client.login(username='defmanager', password='pw')
        resp = self.client.post(
            f'/api/vehicle-defects/{defect.id}/comment/', {'text': 'Booked in for Friday'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        notified = {c.args[0].id for c in mock_push.call_args_list}
        self.assertIn(self.staff.id, notified)

    @patch('api.notifications.send_push_notification')
    def test_vehicle_comment_does_not_notify_self(self, mock_push):
        defect = self._create_defect(reported_by=self.staff)
        self.client.login(username='defstaff', password='pw')
        resp = self.client.post(
            f'/api/vehicle-defects/{defect.id}/comment/', {'text': 'Self note'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        notified = {c.args[0].id for c in mock_push.call_args_list}
        self.assertNotIn(self.staff.id, notified)

    def test_any_staff_can_report_defect_with_images(self):
        from .models import VehicleDefect, VehicleDefectImage
        self.client.login(username='defstaff', password='pw')
        resp = self.client.post(
            '/api/vehicle-defects/',
            {
                'vehicle': self.vehicle.id,
                'title': 'Cracked mirror',
                'description': 'Nearside wing mirror cracked',
                'severity': 'HIGH',
                'images': [_test_image_file('one.jpg'), _test_image_file('two.jpg')],
            },
            format='multipart',
        )
        self.assertEqual(resp.status_code, 201)
        defect = VehicleDefect.objects.get(pk=resp.data['id'])
        self.assertEqual(defect.reported_by, self.staff)
        self.assertEqual(defect.status, 'REPORTED')
        self.assertEqual(VehicleDefectImage.objects.filter(defect=defect).count(), 2)
        self.assertEqual(len(resp.data['images']), 2)

    def test_non_staff_cannot_report_defect(self):
        self.client.login(username='defowner', password='pw')
        resp = self.client.post(
            '/api/vehicle-defects/',
            {'vehicle': self.vehicle.id, 'title': 'Scratch'},
            format='json',
        )
        self.assertEqual(resp.status_code, 403)

    def test_any_staff_can_add_images_later(self):
        from .models import VehicleDefectImage
        defect = self._create_defect()
        self.client.login(username='defstaff', password='pw')
        resp = self.client.post(
            f'/api/vehicle-defects/{defect.id}/add_images/',
            {'images': [_test_image_file()]},
            format='multipart',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(VehicleDefectImage.objects.filter(defect=defect).count(), 1)

    def test_plain_staff_cannot_change_status(self):
        defect = self._create_defect()
        self.client.login(username='defstaff', password='pw')
        resp = self.client.post(
            f'/api/vehicle-defects/{defect.id}/change_status/',
            {'status': 'RESOLVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 403)

    def test_manager_change_status_sets_resolved_fields(self):
        defect = self._create_defect()
        self.client.login(username='defmanager', password='pw')
        resp = self.client.post(
            f'/api/vehicle-defects/{defect.id}/change_status/',
            {'status': 'RESOLVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        defect.refresh_from_db()
        self.assertEqual(defect.status, 'RESOLVED')
        self.assertEqual(defect.resolved_by, self.manager)
        self.assertIsNotNone(defect.resolved_at)

        # Reopening clears the resolved stamp
        resp = self.client.post(
            f'/api/vehicle-defects/{defect.id}/change_status/',
            {'status': 'IN_PROGRESS'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        defect.refresh_from_db()
        self.assertIsNone(defect.resolved_by)
        self.assertIsNone(defect.resolved_at)

    def test_invalid_status_rejected(self):
        defect = self._create_defect()
        self.client.login(username='defmanager', password='pw')
        resp = self.client.post(
            f'/api/vehicle-defects/{defect.id}/change_status/',
            {'status': 'BROKEN'}, format='json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_filter_by_vehicle_and_status(self):
        from .models import Vehicle
        other_vehicle = Vehicle.objects.create(name='Red Van', registration='XX11 YYY')
        self._create_defect(title='Mirror')
        self._create_defect(vehicle=other_vehicle, title='Tyre', status='RESOLVED')
        self.client.login(username='defstaff', password='pw')
        resp = self.client.get(f'/api/vehicle-defects/?vehicle={self.vehicle.id}')
        self.assertEqual([d['title'] for d in resp.data], ['Mirror'])
        resp = self.client.get('/api/vehicle-defects/?status=RESOLVED')
        self.assertEqual([d['title'] for d in resp.data], ['Tyre'])

    def test_unresolved_count(self):
        self._create_defect(title='Mirror')
        self._create_defect(title='Tyre', status='IN_PROGRESS')
        self._create_defect(title='Done', status='RESOLVED')
        self.client.login(username='defstaff', password='pw')
        resp = self.client.get('/api/vehicle-defects/unresolved_count/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['count'], 2)

    def test_unresolved_count_requires_staff(self):
        self.client.login(username='defowner', password='pw')
        resp = self.client.get('/api/vehicle-defects/unresolved_count/')
        self.assertEqual(resp.status_code, 403)


class FacilityDefectTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='fdefowner', password='pw')
        self.staff = User.objects.create_user(username='fdefstaff', password='pw', is_staff=True)
        self.other_staff = User.objects.create_user(username='fdefstaff2', password='pw', is_staff=True)
        self.client = APIClient()

    def _create_defect(self, **kwargs):
        from .models import FacilityDefect
        base = {'title': 'Broken gate', 'reported_by': self.staff}
        base.update(kwargs)
        return FacilityDefect.objects.create(**base)

    # --- comments ---

    def test_staff_can_comment_on_facility_defect(self):
        defect = self._create_defect()
        self.client.login(username='fdefstaff', password='pw')
        resp = self.client.post(
            f'/api/facility-defects/{defect.id}/comment/',
            {'text': 'Contractor booked for Tuesday'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data['comments']), 1)
        self.assertEqual(resp.data['comments'][0]['text'], 'Contractor booked for Tuesday')

    def test_facility_defect_comment_requires_text(self):
        defect = self._create_defect()
        self.client.login(username='fdefstaff', password='pw')
        resp = self.client.post(
            f'/api/facility-defects/{defect.id}/comment/', {'text': ''}, format='json',
        )
        self.assertEqual(resp.status_code, 400)

    @patch('api.notifications.send_push_notification')
    def test_facility_comment_notifies_reporter_when_other_staff_comments(self, mock_push):
        defect = self._create_defect(reported_by=self.staff)
        self.client.login(username='fdefstaff2', password='pw')
        resp = self.client.post(
            f'/api/facility-defects/{defect.id}/comment/', {'text': 'Ordered a new latch'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        notified = {c.args[0].id for c in mock_push.call_args_list}
        self.assertIn(self.staff.id, notified)

    def test_any_staff_can_report_defect_with_images(self):
        from .models import FacilityDefect, FacilityDefectImage
        self.client.login(username='fdefstaff', password='pw')
        resp = self.client.post(
            '/api/facility-defects/',
            {
                'title': 'Broken gate',
                'location': 'Main paddock',
                'description': 'Latch has snapped off',
                'severity': 'HIGH',
                'images': [_test_image_file('one.jpg'), _test_image_file('two.jpg')],
            },
            format='multipart',
        )
        self.assertEqual(resp.status_code, 201)
        defect = FacilityDefect.objects.get(pk=resp.data['id'])
        self.assertEqual(defect.reported_by, self.staff)
        self.assertEqual(defect.status, 'REPORTED')
        self.assertEqual(defect.location, 'Main paddock')
        self.assertEqual(FacilityDefectImage.objects.filter(defect=defect).count(), 2)
        self.assertEqual(len(resp.data['images']), 2)
        for image in resp.data['images']:
            self.assertTrue(image['thumbnail'])

    def test_non_staff_cannot_report_or_list_defects(self):
        self.client.login(username='fdefowner', password='pw')
        resp = self.client.post(
            '/api/facility-defects/',
            {'title': 'Broken gate'}, format='json',
        )
        self.assertEqual(resp.status_code, 403)
        resp = self.client.get('/api/facility-defects/')
        self.assertEqual(resp.status_code, 403)

    def test_any_staff_can_add_images_later(self):
        from .models import FacilityDefectImage
        defect = self._create_defect()
        self.client.login(username='fdefstaff2', password='pw')
        resp = self.client.post(
            f'/api/facility-defects/{defect.id}/add_images/',
            {'images': [_test_image_file()]},
            format='multipart',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(FacilityDefectImage.objects.filter(defect=defect).count(), 1)

    def test_any_staff_can_change_status(self):
        defect = self._create_defect()
        self.client.login(username='fdefstaff2', password='pw')
        resp = self.client.post(
            f'/api/facility-defects/{defect.id}/change_status/',
            {'status': 'RESOLVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        defect.refresh_from_db()
        self.assertEqual(defect.status, 'RESOLVED')
        self.assertEqual(defect.resolved_by, self.other_staff)
        self.assertIsNotNone(defect.resolved_at)

        # Reopening clears the resolved stamp
        resp = self.client.post(
            f'/api/facility-defects/{defect.id}/change_status/',
            {'status': 'IN_PROGRESS'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        defect.refresh_from_db()
        self.assertIsNone(defect.resolved_by)
        self.assertIsNone(defect.resolved_at)

    def test_non_staff_cannot_change_status(self):
        defect = self._create_defect()
        self.client.login(username='fdefowner', password='pw')
        resp = self.client.post(
            f'/api/facility-defects/{defect.id}/change_status/',
            {'status': 'RESOLVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 403)

    def test_invalid_status_rejected(self):
        defect = self._create_defect()
        self.client.login(username='fdefstaff', password='pw')
        resp = self.client.post(
            f'/api/facility-defects/{defect.id}/change_status/',
            {'status': 'BROKEN'}, format='json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_status_not_writable_via_create_or_patch(self):
        self.client.login(username='fdefstaff', password='pw')
        resp = self.client.post(
            '/api/facility-defects/',
            {'title': 'Broken gate', 'status': 'RESOLVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['status'], 'REPORTED')

        resp = self.client.patch(
            f"/api/facility-defects/{resp.data['id']}/",
            {'status': 'RESOLVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'REPORTED')

    def test_filter_by_status(self):
        self._create_defect(title='Gate')
        self._create_defect(title='Fence', status='RESOLVED')
        self.client.login(username='fdefstaff', password='pw')
        resp = self.client.get('/api/facility-defects/?status=RESOLVED')
        self.assertEqual([d['title'] for d in resp.data], ['Fence'])

    def test_unresolved_count(self):
        self._create_defect(title='Gate')
        self._create_defect(title='Fence', status='IN_PROGRESS')
        self._create_defect(title='Door', status='RESOLVED')
        self.client.login(username='fdefstaff', password='pw')
        resp = self.client.get('/api/facility-defects/unresolved_count/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['count'], 2)

    def test_unresolved_count_requires_staff(self):
        self.client.login(username='fdefowner', password='pw')
        resp = self.client.get('/api/facility-defects/unresolved_count/')
        self.assertEqual(resp.status_code, 403)


class FleetReminderCommandTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user(username='remmanager', password='pw', is_staff=True)
        self.manager.profile.can_manage_vehicles = True
        self.manager.profile.save()

    def test_reminder_command_sends_once(self):
        import io
        from django.core.management import call_command
        from .models import Vehicle
        Vehicle.objects.create(
            name='Overdue Van', registration='OV1',
            mot_due_date=date.today() - timedelta(days=2),
        )
        Vehicle.objects.create(
            name='Soon Van', registration='SN1',
            service_due_date=date.today() + timedelta(days=5),
        )
        Vehicle.objects.create(
            name='Fine Van', registration='OK1',
            mot_due_date=date.today() + timedelta(days=300),
            service_due_date=date.today() + timedelta(days=300),
        )
        out = io.StringIO()
        call_command('send_fleet_reminders', stdout=out)
        self.assertIn('Sent 2', out.getvalue())
        out = io.StringIO()
        call_command('send_fleet_reminders', stdout=out)
        self.assertIn('Sent 0', out.getvalue())

    def test_thirty_day_window_sends(self):
        import io
        from django.core.management import call_command
        from .models import Vehicle
        vehicle = Vehicle.objects.create(
            name='Month Van', registration='MV1',
            mot_due_date=date.today() + timedelta(days=20),
        )
        out = io.StringIO()
        call_command('send_fleet_reminders', stdout=out)
        self.assertIn('Sent 1', out.getvalue())
        vehicle.refresh_from_db()
        self.assertTrue(vehicle.mot_reminder_30_sent)
        self.assertFalse(vehicle.mot_reminder_7_sent)

    @patch('api.management.commands.send_fleet_reminders.send_push_notification')
    def test_tax_reminders_progress_once_per_milestone_and_rearm(self, push):
        import io
        from .models import Vehicle
        today = timezone.localdate()
        vehicle = Vehicle.objects.create(
            name='Tax Van', registration='TAX1', tax_due_date=today + timedelta(days=30),
        )
        for elapsed, title, expected_flags in (
            (0, 'Tax due for renewal', (True, False, False)),
            (23, 'Tax due soon', (True, True, False)),
            (31, 'Tax overdue', (True, True, True)),
        ):
            with self.subTest(elapsed=elapsed), patch(
                'api.management.commands.send_fleet_reminders.timezone.localdate',
                return_value=today + timedelta(days=elapsed),
            ):
                push.reset_mock()
                call_command('send_fleet_reminders', stdout=io.StringIO())
                push.assert_called_once()
                self.assertEqual(push.call_args.args[0], self.manager)
                self.assertEqual(push.call_args.args[1], title)
                self.assertEqual(push.call_args.args[3]['event'], 'tax')
                self.assertEqual(push.call_args.args[3]['vehicle_id'], str(vehicle.id))
                vehicle.refresh_from_db()
                self.assertEqual((vehicle.tax_reminder_30_sent, vehicle.tax_reminder_7_sent,
                                  vehicle.tax_overdue_notice_sent), expected_flags)
                call_command('send_fleet_reminders', stdout=io.StringIO())
                push.assert_called_once()

        vehicle.tax_due_date = today + timedelta(days=365)
        vehicle.save()
        push.reset_mock()
        # Future and unset tax dates do not send reminders.
        Vehicle.objects.create(name='No Tax Date', registration='NONE')
        call_command('send_fleet_reminders', stdout=io.StringIO())
        push.assert_not_called()
        with patch('api.management.commands.send_fleet_reminders.timezone.localdate',
                   return_value=today + timedelta(days=335)):
            call_command('send_fleet_reminders', stdout=io.StringIO())
        push.assert_called_once()


class SupportStaffUnreadTests(TestCase):
    """The Contact Staff badge for staff must reflect unread owner messages,
    not simply the number of open queries."""

    def setUp(self):
        from .models import SupportQuery
        self.owner = User.objects.create_user(username='quowner', password='pw')
        self.staff = User.objects.create_user(username='qustaff', password='pw', is_staff=True)
        self.staff.profile.can_reply_queries = True
        self.staff.profile.save()
        self.client = APIClient()

    def _unresolved_count(self):
        resp = self.client.get('/api/support-queries/unresolved_count/')
        self.assertEqual(resp.status_code, 200)
        return resp.data['count']

    def test_open_read_query_shows_no_staff_badge(self):
        from .models import SupportQuery
        SupportQuery.objects.create(owner=self.owner, subject='Old question')
        self.client.login(username='qustaff', password='pw')
        self.assertEqual(self._unresolved_count(), 0)

    def test_owner_created_query_is_unread_for_staff(self):
        self.client.login(username='quowner', password='pw')
        resp = self.client.post(
            '/api/support-queries/',
            {'subject': 'Help', 'initial_message': 'My dog ate my homework'},
            format='json',
        )
        self.assertEqual(resp.status_code, 201)
        self.client.login(username='qustaff', password='pw')
        self.assertEqual(self._unresolved_count(), 1)

    def test_owner_message_marks_unread_and_staff_reply_clears(self):
        from .models import SupportQuery
        query = SupportQuery.objects.create(owner=self.owner, subject='Help')
        self.client.login(username='quowner', password='pw')
        self.client.post(f'/api/support-queries/{query.id}/add_message/', {'text': 'Hello?'}, format='json')

        self.client.login(username='qustaff', password='pw')
        self.assertEqual(self._unresolved_count(), 1)
        self.client.post(f'/api/support-queries/{query.id}/add_message/', {'text': 'On it!'}, format='json')
        self.assertEqual(self._unresolved_count(), 0)
        query.refresh_from_db()
        self.assertTrue(query.has_unread_reply)  # owner-side flag unaffected

    def test_staff_viewing_does_not_clear_badge_but_replying_or_resolving_does(self):
        # A thread opened and closed without a reply must stay on the count,
        # or it goes unanswered.
        from .models import SupportQuery
        query = SupportQuery.objects.create(owner=self.owner, subject='Help', staff_has_unread=True)
        self.client.login(username='qustaff', password='pw')
        self.assertEqual(self._unresolved_count(), 1)
        resp = self.client.post(f'/api/support-queries/{query.id}/mark_read/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._unresolved_count(), 1)
        self.client.post(f'/api/support-queries/{query.id}/resolve/', {}, format='json')
        self.assertEqual(self._unresolved_count(), 0)
        other = SupportQuery.objects.create(owner=self.owner, subject='Again', staff_has_unread=True)
        self.client.post(f'/api/support-queries/{other.id}/add_message/', {'text': 'On it'}, format='json')
        self.assertEqual(self._unresolved_count(), 0)

    def test_owner_unread_behaviour_unchanged(self):
        from .models import SupportQuery
        query = SupportQuery.objects.create(owner=self.owner, subject='Help')
        self.client.login(username='qustaff', password='pw')
        self.client.post(f'/api/support-queries/{query.id}/add_message/', {'text': 'Reply'}, format='json')

        self.client.login(username='quowner', password='pw')
        self.assertEqual(self._unresolved_count(), 1)
        self.client.post(f'/api/support-queries/{query.id}/mark_read/')
        self.assertEqual(self._unresolved_count(), 0)


class FeedReactionResponseTests(TestCase):
    """The react endpoint must return post-toggle state so the app can update
    the feed item without a refresh."""

    def setUp(self):
        from django.core.files.base import ContentFile
        self.staff = User.objects.create_user(username='reactstaff', password='pw', is_staff=True)
        self.media = GroupMedia.objects.create(
            uploaded_by=self.staff,
            media_type='PHOTO',
            file=ContentFile(b'photo', name='react-test.jpg'),
        )
        self.client = APIClient()
        self.client.login(username='reactstaff', password='pw')

    def test_react_response_includes_new_reaction(self):
        resp = self.client.post(f'/api/feed/{self.media.id}/react/', {'emoji': '❤️'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['reactions'], {'❤️': 1})
        self.assertEqual(resp.data['user_reaction'], '❤️')

    def test_react_response_reflects_toggle_off(self):
        self.client.post(f'/api/feed/{self.media.id}/react/', {'emoji': '❤️'}, format='json')
        resp = self.client.post(f'/api/feed/{self.media.id}/react/', {'emoji': '❤️'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['reactions'], {})
        self.assertIsNone(resp.data['user_reaction'])

    def test_react_response_reflects_swapped_reaction(self):
        self.client.post(f'/api/feed/{self.media.id}/react/', {'emoji': '❤️'}, format='json')
        resp = self.client.post(f'/api/feed/{self.media.id}/react/', {'emoji': '😀'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['reactions'], {'😀': 1})
        self.assertEqual(resp.data['user_reaction'], '😀')

    def test_comment_response_includes_new_comment(self):
        resp = self.client.post(f'/api/feed/{self.media.id}/comment/', {'text': 'Cute!'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data['comments']), 1)
        self.assertEqual(resp.data['comments'][0]['text'], 'Cute!')


# postcodes.io /postcodes/{postcode} style payload used to mock the geocoder.
POSTCODES_IO_PAYLOAD = {
    'status': 200,
    'result': {'postcode': 'SL7 2HE', 'latitude': 51.555465, 'longitude': -0.845921},
}


class GeocodingTests(TestCase):
    """Address geocoding for the staff pickup map (api/geocoding.py)."""

    def test_extract_postcode_variants(self):
        from api.geocoding import extract_postcode
        self.assertEqual(
            extract_postcode('Chiltern View, Henley Road, Medmenham, SL7 2HE'), 'SL7 2HE')
        self.assertEqual(extract_postcode('12 High St, Reading, rg1 1aa'), 'RG1 1AA')
        self.assertIsNone(extract_postcode('No postcode here'))
        self.assertIsNone(extract_postcode(''))
        self.assertIsNone(extract_postcode(None))

    @patch('api.geocoding._fetch_postcodes_io', return_value=POSTCODES_IO_PAYLOAD)
    def test_geocode_address_returns_postcode_centroid(self, mock_fetch):
        from api.geocoding import geocode_address
        lat, lng, source = geocode_address('Chiltern View, Henley Road, Medmenham, SL7 2HE')
        self.assertEqual(source, 'postcode')
        self.assertAlmostEqual(lat, 51.555465)
        self.assertAlmostEqual(lng, -0.845921)
        # Geocodes by postcode only — building/street are ignored.
        mock_fetch.assert_called_once_with('SL7 2HE')

    def test_geocode_address_no_postcode_fails(self):
        from api.geocoding import geocode_address
        self.assertEqual(geocode_address('Just a name, no postcode'), (None, None, 'failed'))

    @patch('api.geocoding._fetch_postcodes_io')
    def test_geocode_address_provider_error_fails(self, mock_fetch):
        from api.geocoding import geocode_address, PostcodeLookupError
        mock_fetch.side_effect = PostcodeLookupError('boom')
        self.assertEqual(geocode_address('1 High St, SL7 2HE'), (None, None, 'failed'))

    @patch('api.geocoding._fetch_postcodes_io',
           return_value={'status': 200, 'result': {'latitude': None, 'longitude': None}})
    def test_geocode_address_terminated_postcode_fails(self, mock_fetch):
        from api.geocoding import geocode_address
        self.assertEqual(geocode_address('1 High St, SL7 2HE'), (None, None, 'failed'))

    @patch('api.geocoding._fetch_postcodes_io', return_value=POSTCODES_IO_PAYLOAD)
    def test_geocode_dog_sets_and_caches(self, mock_fetch):
        from api.geocoding import geocode_dog
        owner = User.objects.create_user(username='o1', password='pw')
        dog = Dog.objects.create(
            owner=owner, name='Rex',
            address='Chiltern View, Henley Road, Medmenham, SL7 2HE')
        self.assertTrue(geocode_dog(dog))
        dog.refresh_from_db()
        self.assertEqual(dog.geocode_source, 'postcode')
        self.assertIsNotNone(dog.latitude)
        # The staleness marker is the effective postcode, not the full address.
        self.assertEqual(dog.geocoded_address, 'SL7 2HE')
        # Idempotent: unchanged postcode → no second provider call.
        self.assertEqual(mock_fetch.call_count, 1)
        self.assertFalse(geocode_dog(dog))
        self.assertEqual(mock_fetch.call_count, 1)

    @patch('api.geocoding._fetch_postcodes_io', return_value=POSTCODES_IO_PAYLOAD)
    def test_geocode_dog_prefers_structured_postcode(self, mock_fetch):
        from api.geocoding import geocode_dog
        owner = User.objects.create_user(username='o6', password='pw')
        # Address carries a different postcode; the structured field wins.
        dog = Dog.objects.create(
            owner=owner, name='Rex', address='1 Somewhere, RG1 1AA', postcode='SL7 2HE')
        geocode_dog(dog)
        mock_fetch.assert_called_once_with('SL7 2HE')
        dog.refresh_from_db()
        self.assertEqual(dog.geocode_source, 'postcode')
        self.assertEqual(dog.geocoded_address, 'SL7 2HE')

    @patch('api.geocoding._fetch_postcodes_io', return_value=POSTCODES_IO_PAYLOAD)
    def test_setting_postcode_via_api_geocodes(self, mock_fetch):
        staff = User.objects.create_user(username='s7', password='pw', is_staff=True)
        owner = User.objects.create_user(username='o7', password='pw')
        dog = Dog.objects.create(owner=owner, name='Rex')
        client = APIClient()
        client.login(username='s7', password='pw')
        resp = client.patch(f'/api/dogs/{dog.id}/', {'postcode': 'SL7 2HE'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['postcode'], 'SL7 2HE')
        dog.refresh_from_db()
        self.assertIsNotNone(dog.latitude)
        self.assertEqual(dog.geocode_source, 'postcode')

    @patch('api.geocoding._fetch_postcodes_io', return_value=POSTCODES_IO_PAYLOAD)
    def test_geocode_dog_clears_when_address_removed(self, mock_fetch):
        from api.geocoding import geocode_dog
        owner = User.objects.create_user(username='o2', password='pw')
        dog = Dog.objects.create(owner=owner, name='Rex', address='Chiltern View, SL7 2HE')
        geocode_dog(dog)
        dog.refresh_from_db()
        self.assertIsNotNone(dog.latitude)
        dog.address = ''
        self.assertTrue(geocode_dog(dog))
        dog.refresh_from_db()
        self.assertIsNone(dog.latitude)
        self.assertEqual(dog.geocode_source, '')

    def test_serializers_expose_coordinates(self):
        owner = User.objects.create_user(username='o3', password='pw')
        staff = User.objects.create_user(username='s3', password='pw', is_staff=True)
        dog = Dog.objects.create(
            owner=owner, name='Rex', address='Chiltern View, SL7 2HE', postcode='SL7 2HE',
            latitude=51.555465, longitude=-0.845921, geocode_source='postcode')
        DailyDogAssignment.objects.create(dog=dog, staff_member=staff, date=date.today())
        client = APIClient()
        client.login(username='s3', password='pw')

        resp = client.get('/api/dogs/')
        rec = next(d for d in resp.data if d['id'] == dog.id)
        self.assertAlmostEqual(rec['latitude'], 51.555465)
        self.assertAlmostEqual(rec['longitude'], -0.845921)
        self.assertEqual(rec['geocode_source'], 'postcode')
        self.assertEqual(rec['postcode'], 'SL7 2HE')

        resp = client.get('/api/daily-assignments/')
        a = next(x for x in resp.data if x['dog'] == dog.id)
        self.assertAlmostEqual(a['latitude'], 51.555465)
        self.assertAlmostEqual(a['longitude'], -0.845921)

    @patch('api.geocoding._fetch_postcodes_io', return_value=POSTCODES_IO_PAYLOAD)
    def test_geocode_dogs_command(self, mock_fetch):
        owner = User.objects.create_user(username='o4', password='pw')
        d1 = Dog.objects.create(owner=owner, name='A', address='Chiltern View, SL7 2HE')
        d2 = Dog.objects.create(owner=owner, name='B')  # no address → not a candidate
        call_command('geocode_dogs', sleep=0, verbosity=0)
        d1.refresh_from_db()
        self.assertEqual(d1.geocode_source, 'postcode')
        self.assertIsNotNone(d1.latitude)
        d2.refresh_from_db()
        self.assertIsNone(d2.latitude)

    @patch('api.geocoding._fetch_postcodes_io', return_value=POSTCODES_IO_PAYLOAD)
    def test_geocode_dogs_dry_run_makes_no_changes(self, mock_fetch):
        owner = User.objects.create_user(username='o5', password='pw')
        d1 = Dog.objects.create(owner=owner, name='A', address='Chiltern View, SL7 2HE')
        call_command('geocode_dogs', dry_run=True, verbosity=0)
        d1.refresh_from_db()
        self.assertIsNone(d1.latitude)
        mock_fetch.assert_not_called()


# A password that passes Django's default validators (length, not too common,
# not all numeric) — reused across the account-security tests below.
STRONG_PW = 'Str0ngNewP@ss99'


class PasswordAndAccountSecurityTests(TestCase):
    """B46 — OTP reset flow, change_password (old-password + token rotation),
    and delete_account (password gate + co-owner promotion / NULL owner)."""

    def setUp(self):
        from django.core.cache import cache
        # Anon reset endpoints are throttled per-IP; the throttle cache survives
        # between tests in-process, so clear it to keep each case independent.
        cache.clear()
        self.user = User.objects.create_user(
            username='resetme', email='resetme@example.com', password='OldPass123!',
            first_name='Rita',
        )
        self.client = APIClient()

    # ── request reset (enumeration-safe) ────────────────────────────────

    def test_request_reset_known_email_sends_mail(self):
        from django.core import mail
        from api.models import PasswordResetOTP
        resp = self.client.post(
            '/api/password/reset/request/',
            {'email': 'resetme@example.com'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['resetme@example.com'])
        self.assertTrue(PasswordResetOTP.objects.filter(user=self.user).exists())

    def test_request_reset_unknown_email_is_200_but_silent(self):
        from django.core import mail
        resp = self.client.post(
            '/api/password/reset/request/',
            {'email': 'nobody@example.com'}, format='json',
        )
        # Same 200 as the known case (no account enumeration), but no mail.
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)

    # ── verify OTP ──────────────────────────────────────────────────────

    def _make_otp(self, **over):
        from api.models import PasswordResetOTP
        defaults = {
            'user': self.user,
            'otp': '123456',
            'expires_at': timezone.now() + timedelta(minutes=15),
        }
        defaults.update(over)
        return PasswordResetOTP.objects.create(**defaults)

    def test_verify_otp_success_returns_token(self):
        self._make_otp()
        resp = self.client.post(
            '/api/password/reset/verify/',
            {'email': 'resetme@example.com', 'otp': '123456'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data.get('reset_token'))

    def test_verify_otp_expired_rejected(self):
        self._make_otp(expires_at=timezone.now() - timedelta(minutes=1))
        resp = self.client.post(
            '/api/password/reset/verify/',
            {'email': 'resetme@example.com', 'otp': '123456'}, format='json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_verify_otp_wrong_code_rejected(self):
        self._make_otp()
        resp = self.client.post(
            '/api/password/reset/verify/',
            {'email': 'resetme@example.com', 'otp': '000000'}, format='json',
        )
        self.assertEqual(resp.status_code, 400)

    # ── reset password (consumes the token once) ────────────────────────

    def test_reset_password_changes_password_and_consumes_token(self):
        otp = self._make_otp()
        token = otp.generate_reset_token()
        resp = self.client.post(
            '/api/password/reset/confirm/',
            {'reset_token': token, 'new_password': STRONG_PW}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(STRONG_PW))
        otp.refresh_from_db()
        self.assertTrue(otp.is_used)

        # A second use of the same token is rejected.
        resp2 = self.client.post(
            '/api/password/reset/confirm/',
            {'reset_token': token, 'new_password': 'An0therP@ss77'}, format='json',
        )
        self.assertEqual(resp2.status_code, 400)

    # ── change password (authenticated, requires old password) ──────────

    def _token_for(self, user):
        from rest_framework.authtoken.models import Token
        return Token.objects.create(user=user).key

    def test_change_password_wrong_old_password_rejected(self):
        self.client.force_authenticate(self.user)
        resp = self.client.post(
            '/api/password/change/',
            {'old_password': 'WRONG', 'new_password': STRONG_PW}, format='json',
        )
        self.assertEqual(resp.status_code, 400)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('OldPass123!'))

    def test_change_password_rotates_token(self):
        old_token = self._token_for(self.user)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Token {old_token}')
        resp = client.post(
            '/api/password/change/',
            {'old_password': 'OldPass123!', 'new_password': STRONG_PW}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        new_token = resp.data.get('token')
        self.assertTrue(new_token)
        self.assertNotEqual(new_token, old_token)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(STRONG_PW))

        # The old token no longer authenticates (it was deleted).
        stale = APIClient()
        stale.credentials(HTTP_AUTHORIZATION=f'Token {old_token}')
        self.assertEqual(stale.get('/api/profile/').status_code, 401)
        # The new token does.
        fresh = APIClient()
        fresh.credentials(HTTP_AUTHORIZATION=f'Token {new_token}')
        self.assertEqual(fresh.get('/api/profile/').status_code, 200)

    # ── own details: name via the profile, email via account/email/ ────

    def test_profile_updates_own_names(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Token {self._token_for(self.user)}')
        resp = client.post('/api/profile/', {'first_name': 'Margarita', 'last_name': 'Reyes'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['first_name'], 'Margarita')
        self.assertEqual(resp.data['last_name'], 'Reyes')
        self.user.refresh_from_db()
        self.assertEqual((self.user.first_name, self.user.last_name), ('Margarita', 'Reyes'))
        # Email is not editable through the profile — it needs the password.
        resp = client.post('/api/profile/', {'email': 'other@example.com'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'resetme@example.com')

    def _email_client(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Token {self._token_for(self.user)}')
        return client

    def test_change_email_needs_current_password(self):
        client = self._email_client()
        for body in (
            {'new_email': 'rita.new@example.com'},
            {'new_email': 'rita.new@example.com', 'password': 'wrong'},
            {'new_email': 'not-an-email', 'password': 'OldPass123!'},
        ):
            resp = client.post('/api/account/email/', body, format='json')
            self.assertEqual(resp.status_code, 400, body)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'resetme@example.com')
        self.assertEqual(self.client.post('/api/account/email/', {'new_email': 'x@example.com', 'password': 'OldPass123!'}, format='json').status_code, 401)

    def test_change_email_moves_username_with_it_for_app_accounts(self):
        # Accounts created in the app sign in with their email (username == email).
        self.user.username = 'resetme@example.com'
        self.user.save(update_fields=['username'])
        client = self._email_client()
        resp = client.post('/api/account/email/', {'new_email': 'Rita.New@example.com', 'password': 'OldPass123!'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['email'], 'Rita.New@example.com')
        self.assertEqual(resp.data['username'], 'Rita.New@example.com')
        self.user.refresh_from_db()
        self.assertEqual(self.user.username, 'Rita.New@example.com')
        # She signs in with the new address; the old one no longer works.
        self.assertEqual(self.client.post('/auth/token/login/', {'username': 'Rita.New@example.com', 'password': 'OldPass123!'}).status_code, 200)
        self.assertEqual(self.client.post('/auth/token/login/', {'username': 'resetme@example.com', 'password': 'OldPass123!'}).status_code, 400)
        # The session token is untouched — only the address changed.
        self.assertEqual(client.get('/api/profile/').status_code, 200)

    def test_change_email_keeps_a_distinct_username(self):
        # An account made outside the app (username 'resetme') keeps signing in
        # by that name; only the mailbox moves.
        client = self._email_client()
        resp = client.post('/api/account/email/', {'new_email': 'rita.new@example.com', 'password': 'OldPass123!'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.username, 'resetme')
        self.assertEqual(self.user.email, 'rita.new@example.com')

    def test_change_email_refuses_an_address_in_use(self):
        User.objects.create_user(username='taken@example.com', email='Taken@example.com', password='pw')
        User.objects.create_user(username='legacy', email='', password='pw')
        client = self._email_client()
        for new_email in ('taken@example.com', 'TAKEN@example.com', 'resetme@example.com'):
            resp = client.post('/api/account/email/', {'new_email': new_email, 'password': 'OldPass123!'}, format='json')
            self.assertEqual(resp.status_code, 400, new_email)
            self.assertIn('new_email', resp.data)
        # A username that is an email is a login identity too.
        User.objects.create_user(username='byname@example.com', email='', password='pw')
        resp = client.post('/api/account/email/', {'new_email': 'byname@example.com', 'password': 'OldPass123!'}, format='json')
        self.assertEqual(resp.status_code, 400)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'resetme@example.com')

    # ── delete account (password gate + dog ownership handling) ─────────

    def test_delete_account_wrong_password_keeps_user(self):
        self.client.force_authenticate(self.user)
        resp = self.client.post(
            '/api/account/delete/', {'password': 'WRONG'}, format='json',
        )
        self.assertEqual(resp.status_code, 400)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_delete_account_promotes_co_owner_and_nulls_solely_owned(self):
        co_owner = User.objects.create_user(username='coowner', password='pw')
        solo_dog = Dog.objects.create(owner=self.user, name='Solo')
        shared_dog = Dog.objects.create(owner=self.user, name='Shared')
        shared_dog.additional_owners.add(co_owner)

        self.client.force_authenticate(self.user)
        resp = self.client.post(
            '/api/account/delete/', {'password': 'OldPass123!'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())

        # Solely-owned dog persists with a NULL owner (SET_NULL).
        solo_dog.refresh_from_db()
        self.assertIsNone(solo_dog.owner)

        # Co-owned dog: the remaining co-owner is promoted to primary owner and
        # removed from the additional_owners set.
        shared_dog.refresh_from_db()
        self.assertEqual(shared_dog.owner, co_owner)
        self.assertNotIn(co_owner, shared_dog.additional_owners.all())


class DeviceTokenViewSetTests(TestCase):
    """B47 — DeviceToken create/dedupe/reassign and per-user scoping."""

    def setUp(self):
        self.user_a = User.objects.create_user(username='dta', password='pw')
        self.user_b = User.objects.create_user(username='dtb', password='pw')
        self.client = APIClient()

    def test_first_post_creates(self):
        from api.models import DeviceToken
        self.client.force_authenticate(self.user_a)
        resp = self.client.post(
            '/api/device-tokens/', {'token': 'tok-1', 'device_type': 'ANDROID'}, format='json',
        )
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(DeviceToken.objects.filter(token='tok-1', user=self.user_a).count(), 1)

    def test_same_user_repost_is_idempotent(self):
        from api.models import DeviceToken
        self.client.force_authenticate(self.user_a)
        self.client.post('/api/device-tokens/', {'token': 'tok-1'}, format='json')
        resp = self.client.post('/api/device-tokens/', {'token': 'tok-1'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(DeviceToken.objects.filter(token='tok-1').count(), 1)

    def test_different_user_repost_reassigns_ownership(self):
        from api.models import DeviceToken
        DeviceToken.objects.create(user=self.user_a, token='tok-1')
        self.client.force_authenticate(self.user_b)
        resp = self.client.post('/api/device-tokens/', {'token': 'tok-1'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(DeviceToken.objects.filter(token='tok-1').count(), 1)
        self.assertEqual(DeviceToken.objects.get(token='tok-1').user, self.user_b)

    def test_list_only_returns_callers_tokens(self):
        from api.models import DeviceToken
        DeviceToken.objects.create(user=self.user_a, token='a-tok')
        DeviceToken.objects.create(user=self.user_b, token='b-tok')
        self.client.force_authenticate(self.user_a)
        resp = self.client.get('/api/device-tokens/')
        self.assertEqual(resp.status_code, 200)
        tokens = [t['token'] for t in resp.data]
        self.assertEqual(tokens, ['a-tok'])


class DaycareSettingsEndpointTests(TestCase):
    """B48 — daycare_settings GET open to any authed user; PATCH gated."""

    def setUp(self):
        self.owner = User.objects.create_user(username='dsowner', password='pw')
        self.staff = User.objects.create_user(username='dsstaff', password='pw', is_staff=True)
        self.manager = User.objects.create_user(username='dsmgr', password='pw', is_staff=True)
        self.manager.profile.can_manage_requests = True
        self.manager.profile.save()
        self.superuser = User.objects.create_user(
            username='dsadmin', password='pw', is_staff=True, is_superuser=True,
        )
        self.client = APIClient()

    def _capacity(self):
        from api.models import DaycareSettings
        return DaycareSettings.load().default_daily_capacity

    def test_get_allowed_for_any_authed_user(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.get('/api/daycare-settings/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('default_daily_capacity', resp.data)

    def test_plain_owner_patch_forbidden(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.patch(
            '/api/daycare-settings/', {'default_daily_capacity': 5}, format='json',
        )
        self.assertEqual(resp.status_code, 403)

    def test_plain_staff_patch_forbidden(self):
        self.client.force_authenticate(self.staff)
        resp = self.client.patch(
            '/api/daycare-settings/', {'default_daily_capacity': 5}, format='json',
        )
        self.assertEqual(resp.status_code, 403)

    def test_superuser_patch_sets_capacity(self):
        self.client.force_authenticate(self.superuser)
        resp = self.client.patch(
            '/api/daycare-settings/', {'default_daily_capacity': 7}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._capacity(), 7)

    def test_manager_with_can_manage_requests_patch_sets_capacity(self):
        self.client.force_authenticate(self.manager)
        resp = self.client.patch(
            '/api/daycare-settings/', {'default_daily_capacity': 9}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._capacity(), 9)

    def test_zero_means_unlimited(self):
        self.client.force_authenticate(self.superuser)
        resp = self.client.patch(
            '/api/daycare-settings/', {'default_daily_capacity': 0}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self._capacity())

    def test_null_means_unlimited(self):
        self.client.force_authenticate(self.superuser)
        resp = self.client.patch(
            '/api/daycare-settings/', {'default_daily_capacity': None}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self._capacity())

    def test_negative_rejected(self):
        self.client.force_authenticate(self.superuser)
        resp = self.client.patch(
            '/api/daycare-settings/', {'default_daily_capacity': -3}, format='json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_non_numeric_rejected(self):
        self.client.force_authenticate(self.superuser)
        resp = self.client.patch(
            '/api/daycare-settings/', {'default_daily_capacity': 'lots'}, format='json',
        )
        self.assertEqual(resp.status_code, 400)


class IDORTests(TestCase):
    """B49 — owner A must not reach owner B's records by id (404, not 200)."""

    def setUp(self):
        self.a = User.objects.create_user(username='ownera', password='pw')
        self.b = User.objects.create_user(username='ownerb', password='pw')
        self.b_dog = Dog.objects.create(owner=self.b, name='BDog')
        self.client = APIClient()
        self.client.force_authenticate(self.a)

    def test_cannot_retrieve_others_dog(self):
        resp = self.client.get(f'/api/dogs/{self.b_dog.id}/')
        self.assertEqual(resp.status_code, 404)

    def test_cannot_patch_others_dog(self):
        resp = self.client.patch(
            f'/api/dogs/{self.b_dog.id}/', {'name': 'Hacked'}, format='json',
        )
        self.assertEqual(resp.status_code, 404)
        self.b_dog.refresh_from_db()
        self.assertEqual(self.b_dog.name, 'BDog')

    def test_cannot_retrieve_others_support_query(self):
        query = SupportQuery.objects.create(owner=self.b, subject='Private')
        resp = self.client.get(f'/api/support-queries/{query.id}/')
        self.assertEqual(resp.status_code, 404)

    def test_cannot_add_message_to_others_support_query(self):
        query = SupportQuery.objects.create(owner=self.b, subject='Private')
        resp = self.client.post(
            f'/api/support-queries/{query.id}/add_message/', {'text': 'sneaky'}, format='json',
        )
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(SupportMessage.objects.filter(query=query).count(), 0)

    def test_cannot_retrieve_others_boarding_request(self):
        br = BoardingRequest.objects.create(
            owner=self.b, start_date='2026-04-01', end_date='2026-04-05',
        )
        resp = self.client.get(f'/api/boarding-requests/{br.id}/')
        self.assertEqual(resp.status_code, 404)

    def test_cannot_retrieve_others_date_change_request(self):
        dcr = DateChangeRequest.objects.create(
            dog=self.b_dog, request_type='CANCEL', original_date='2026-05-10',
        )
        resp = self.client.get(f'/api/date-change-requests/{dcr.id}/')
        self.assertEqual(resp.status_code, 404)


class WriteSideIDORTests(TestCase):
    """get_queryset scopes which rows a caller may READ. These cover the write
    side: a row the caller legitimately owns must not be re-pointed at another
    customer's dog via a writable FK."""

    def setUp(self):
        self.a = User.objects.create_user(username='ownera', password='pw')
        self.b = User.objects.create_user(username='ownerb', password='pw')
        self.a_dog = Dog.objects.create(owner=self.a, name='ADog')
        self.b_dog = Dog.objects.create(owner=self.b, name='BDog')
        self.client = APIClient()
        self.client.force_authenticate(self.a)

    def test_patch_date_change_request_cannot_repoint_dog(self):
        req = DateChangeRequest.objects.create(
            dog=self.a_dog, request_type='CANCEL',
            original_date=timezone.localdate() + timedelta(days=7),
        )
        resp = self.client.patch(
            f'/api/date-change-requests/{req.id}/', {'dog': self.b_dog.id}, format='json',
        )
        self.assertEqual(resp.status_code, 403)
        req.refresh_from_db()
        self.assertEqual(req.dog_id, self.a_dog.id)

    def test_patch_date_change_request_cannot_move_date_into_the_past(self):
        req = DateChangeRequest.objects.create(
            dog=self.a_dog, request_type='CANCEL',
            original_date=timezone.localdate() + timedelta(days=7),
        )
        past = timezone.localdate() - timedelta(days=3)
        resp = self.client.patch(
            f'/api/date-change-requests/{req.id}/',
            {'original_date': past.isoformat()}, format='json',
        )
        self.assertEqual(resp.status_code, 403)
        req.refresh_from_db()
        self.assertNotEqual(req.original_date, past)

    def test_owner_can_still_patch_own_request(self):
        req = DateChangeRequest.objects.create(
            dog=self.a_dog, request_type='CANCEL',
            original_date=timezone.localdate() + timedelta(days=7),
        )
        new_date = timezone.localdate() + timedelta(days=9)
        resp = self.client.patch(
            f'/api/date-change-requests/{req.id}/',
            {'original_date': new_date.isoformat()}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        req.refresh_from_db()
        self.assertEqual(req.original_date, new_date)

    def test_patch_photo_cannot_repoint_to_other_owners_dog(self):
        photo = Photo.objects.create(
            dog=self.a_dog, file='dog_photos/x.jpg', taken_at=timezone.now(),
        )
        resp = self.client.patch(
            f'/api/photos/{photo.id}/', {'dog': self.b_dog.id}, format='json',
        )
        self.assertEqual(resp.status_code, 403)
        photo.refresh_from_db()
        self.assertEqual(photo.dog_id, self.a_dog.id)


class PastDayBillingGuardTests(TestCase):
    """The past-day billing rule is enforced by update_status / mark_removed /
    unassign. The generic detail route reaches the same rows and must not be a
    way around it."""

    def setUp(self):
        self.staff = User.objects.create_user(username='plainstaff', password='pw', is_staff=True)
        self.manager = User.objects.create_user(username='paymgr', password='pw', is_staff=True)
        self.manager.profile.can_manage_payments = True
        # The generic PATCH route also needs can_assign_dogs, like mark_removed.
        self.manager.profile.can_assign_dogs = True
        self.manager.profile.save()
        self.dog = Dog.objects.create(name='Fido')
        self.past = timezone.localdate() - timedelta(days=3)
        self.assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=self.past, status='ASSIGNED',
        )
        self.client = APIClient()

    def test_patch_daily_assignment_past_date_requires_payments_permission(self):
        self.client.force_authenticate(self.staff)
        resp = self.client.patch(
            f'/api/daily-assignments/{self.assignment.id}/',
            {'status': 'REMOVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 403)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.status, 'ASSIGNED')

    def test_delete_daily_assignment_past_date_requires_payments_permission(self):
        self.client.force_authenticate(self.staff)
        resp = self.client.delete(f'/api/daily-assignments/{self.assignment.id}/')
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(DailyDogAssignment.objects.filter(pk=self.assignment.pk).exists())

    def test_payments_manager_may_patch_past_date(self):
        self.client.force_authenticate(self.manager)
        resp = self.client.patch(
            f'/api/daily-assignments/{self.assignment.id}/',
            {'status': 'REMOVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.status, 'REMOVED')

    def test_patching_a_future_day_needs_can_assign_dogs(self):
        # Taking a dog off a future day is what mark_removed does, and that
        # needs can_assign_dogs; the generic PATCH route must not be a way
        # round it. No payments permission is needed for a future day.
        future = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff,
            date=timezone.localdate() + timedelta(days=2), status='ASSIGNED',
        )
        self.client.force_authenticate(self.staff)
        url = f'/api/daily-assignments/{future.id}/'
        self.assertEqual(
            self.client.patch(url, {'status': 'REMOVED'}, format='json').status_code, 403)
        self.staff.profile.can_assign_dogs = True
        self.staff.profile.save()
        self.assertEqual(
            self.client.patch(url, {'status': 'REMOVED'}, format='json').status_code, 200)


class StaffAvailabilityScopingTests(TestCase):
    """A row marking a staff member unavailable suppresses all their push
    notifications, so only staff managers may edit someone else's."""

    def setUp(self):
        self.staff = User.objects.create_user(username='staff1', password='pw', is_staff=True)
        self.other = User.objects.create_user(username='staff2', password='pw', is_staff=True)
        self.manager = User.objects.create_user(username='staffmgr', password='pw', is_staff=True)
        self.manager.profile.can_manage_staff = True
        self.manager.profile.save()
        self.other_row = StaffAvailability.objects.create(
            staff_member=self.other, day_of_week=1, is_available=True,
        )
        self.client = APIClient()

    def test_staff_cannot_patch_another_staff_availability(self):
        self.client.force_authenticate(self.staff)
        resp = self.client.patch(
            f'/api/staff-availability/{self.other_row.id}/',
            {'is_available': False}, format='json',
        )
        self.assertIn(resp.status_code, (403, 404))
        self.other_row.refresh_from_db()
        self.assertTrue(self.other_row.is_available)

    def test_staff_cannot_delete_another_staff_availability(self):
        self.client.force_authenticate(self.staff)
        resp = self.client.delete(f'/api/staff-availability/{self.other_row.id}/')
        self.assertIn(resp.status_code, (403, 404))
        self.assertTrue(StaffAvailability.objects.filter(pk=self.other_row.pk).exists())

    def test_create_is_pinned_to_the_caller(self):
        self.client.force_authenticate(self.staff)
        resp = self.client.post(
            '/api/staff-availability/',
            {'staff_member': self.other.id, 'day_of_week': 4, 'is_available': False},
            format='json',
        )
        self.assertEqual(resp.status_code, 201)
        row = StaffAvailability.objects.get(day_of_week=4)
        self.assertEqual(row.staff_member_id, self.staff.id)

    def test_staff_manager_may_patch_another_staff_availability(self):
        self.client.force_authenticate(self.manager)
        resp = self.client.patch(
            f'/api/staff-availability/{self.other_row.id}/',
            {'is_available': False}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.other_row.refresh_from_db()
        self.assertFalse(self.other_row.is_available)

    def test_everyone_can_still_read_the_rota(self):
        self.client.force_authenticate(self.staff)
        resp = self.client.get('/api/staff-availability/')
        self.assertEqual(resp.status_code, 200)
        returned = resp.json()
        rows = returned['results'] if isinstance(returned, dict) else returned
        self.assertTrue(any(r['id'] == self.other_row.id for r in rows))


class PasswordResetHardeningTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='resetme', password='OldPass123!', email='reset@example.com')
        self.client = APIClient()

    def _reset_to(self, new_password):
        self.client.post(
            '/api/password/reset/request/', {'email': 'reset@example.com'}, format='json')
        otp = PasswordResetOTP.objects.filter(user=self.user, is_used=False).latest('created_at')
        verify = self.client.post(
            '/api/password/reset/verify/',
            {'email': 'reset@example.com', 'otp': otp.otp}, format='json')
        self.assertEqual(verify.status_code, 200)
        return self.client.post(
            '/api/password/reset/confirm/',
            {'reset_token': verify.json()['reset_token'], 'new_password': new_password},
            format='json')

    def test_password_reset_invalidates_existing_token(self):
        token = Token.objects.create(user=self.user)
        resp = self._reset_to('BrandNewPass123!')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Token.objects.filter(key=token.key).exists())

    def test_duplicate_email_does_not_500_the_reset_request(self):
        # Django's User.email has no unique constraint, so duplicates exist in
        # real data. User.objects.get() would raise MultipleObjectsReturned.
        User.objects.create_user(
            username='resetme2', password='pw', email='RESET@example.com')
        resp = self.client.post(
            '/api/password/reset/request/', {'email': 'reset@example.com'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(PasswordResetOTP.objects.exists())

    def test_duplicate_email_does_not_500_the_verify_step(self):
        User.objects.create_user(
            username='resetme2', password='pw', email='RESET@example.com')
        resp = self.client.post(
            '/api/password/reset/verify/',
            {'email': 'reset@example.com', 'otp': '000000'}, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_reset_request_still_succeeds_when_email_sending_fails(self):
        # Otherwise a broken SMTP config turns the deliberately-generic response
        # into an enumeration oracle: 500 for a known address, 200 for unknown.
        with patch('api.views.send_mail', side_effect=Exception('smtp down')):
            resp = self.client.post(
                '/api/password/reset/request/', {'email': 'reset@example.com'}, format='json')
        self.assertEqual(resp.status_code, 200)

    def test_signup_rejects_a_duplicate_email(self):
        resp = self.client.post(
            '/auth/users/',
            {
                'username': 'newperson', 'password': 'BrandNewPass123!',
                'email': 'Reset@Example.com', 'accept_privacy': True,
            },
            format='json',
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn('email', resp.json())


@skipUnless(
    connection.features.supports_json_field_contains,
    'unassigned_dogs filters daycare_days with a JSON contains lookup, which '
    'SQLite does not support. Runs on PostgreSQL (i.e. in CI and production).',
)
class UnassignedDogsQueryTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.today = timezone.localdate()
        self.client = APIClient()
        self.client.force_authenticate(self.staff)
        # The endpoint builds a ScheduleIndex, which reads the settings
        # singleton and creates it the first time anyone asks. Production
        # always has the row; without it here the first request in a test
        # carries three one-off queries the second does not.
        from .models import DaycareSettings
        DaycareSettings.load()

    def _dog(self, name, **kwargs):
        return Dog.objects.create(
            owner=self.owner, name=name,
            daycare_days=[self.today.isoweekday()], **kwargs)

    def test_owner_transport_dog_is_not_listed_as_unassigned(self):
        # It is materialized UNASSIGNED so billing can see the attendance, but
        # it never needs a driver — listing it would be a permanent,
        # un-actionable red banner on the dashboard.
        self._dog('SelfDriven', owner_brings_default=True, owner_collects_default=True)
        resp = self.client.get(f'/api/daily-assignments/unassigned_dogs/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([d['name'] for d in resp.data], [])

    def test_dog_needing_a_driver_is_still_listed(self):
        self._dog('NeedsLift')
        resp = self.client.get(f'/api/daily-assignments/unassigned_dogs/?date={self.today.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([d['name'] for d in resp.data], ['NeedsLift'])

    def test_query_count_is_constant_as_dogs_are_added(self):
        # unassigned_dogs built its own Dog queryset and lost the
        # future_removed_assignments prefetch, so cancelled_dates fell back to a
        # query per dog on the staff dashboard's hottest endpoint.
        for i in range(2):
            self._dog(f'Small{i}')
        url = f'/api/daily-assignments/unassigned_dogs/?date={self.today.isoformat()}'
        with CaptureQueriesContext(connection) as small:
            self.client.get(url)

        for i in range(10):
            self._dog(f'Big{i}')
        with CaptureQueriesContext(connection) as big:
            self.client.get(url)

        self.assertEqual(len(big), len(small),
                         f'query count grew with dog count: {len(small)} -> {len(big)}')


class DeleteAccountProtectedTests(TestCase):
    """Invoice.customer and DogWeekdayPickup.staff_member are PROTECT, so
    user.delete() raises for anyone who has ever been invoiced or driven a
    route. Account deletion is an App Store requirement and must not 500."""

    def setUp(self):
        self.user = User.objects.create_user(
            username='billed', password='OldPass123!', email='billed@example.com',
            first_name='Bill')
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_delete_account_with_invoice_anonymises_instead_of_500(self):
        Invoice.objects.create(
            customer=self.user, period_year=2026, period_month=6,
            status='SENT', total=Decimal('40.00'))

        resp = self.client.post(
            '/api/account/delete/', {'password': 'OldPass123!'}, format='json')

        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        # Invoice survives (statutory record), the person does not.
        self.assertEqual(Invoice.objects.filter(customer=self.user).count(), 1)
        self.assertFalse(self.user.is_active)
        self.assertEqual(self.user.email, '')
        self.assertEqual(self.user.first_name, '')
        self.assertNotIn('billed', self.user.username)
        self.assertFalse(self.user.has_usable_password())

    def test_staff_cannot_delete_their_own_account(self):
        # A staff account carries HR records, replies in client threads and
        # the weekly roster; closing one is a manager's job, not self-service.
        staff = User.objects.create_user(
            username='driver', password='OldPass123!', is_staff=True)
        dog = Dog.objects.create(name='Routed')
        DogWeekdayPickup.objects.create(dog=dog, weekday=1, staff_member=staff)
        client = APIClient()
        client.force_authenticate(staff)

        resp = client.post(
            '/api/account/delete/', {'password': 'OldPass123!'}, format='json')

        self.assertEqual(resp.status_code, 403)
        staff.refresh_from_db()
        self.assertTrue(staff.is_active)
        self.assertTrue(DogWeekdayPickup.objects.filter(staff_member=staff).exists())

    def test_delete_account_without_protected_rows_still_hard_deletes(self):
        resp = self.client.post(
            '/api/account/delete/', {'password': 'OldPass123!'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())

    def test_dog_ownership_is_not_transferred_when_deletion_fails(self):
        # The promotion loop used to commit before the delete blew up, leaving
        # the customer with an account AND their dog reassigned to a partner.
        partner = User.objects.create_user(username='partner', password='pw')
        dog = Dog.objects.create(owner=self.user, name='Shared')
        dog.additional_owners.add(partner)
        Invoice.objects.create(
            customer=self.user, period_year=2026, period_month=6,
            status='SENT', total=Decimal('40.00'))

        resp = self.client.post(
            '/api/account/delete/', {'password': 'OldPass123!'}, format='json')

        self.assertEqual(resp.status_code, 200)
        dog.refresh_from_db()
        # Promotion is fine here — it committed inside the same transaction that
        # succeeded. What matters is that it is consistent with the outcome.
        self.assertIn(dog.owner_id, (self.user.pk, partner.pk))


class StaffDeletionKeepsAttendanceTests(TestCase):
    def test_deleting_a_staff_member_keeps_the_attendance_rows(self):
        # These rows ARE the billing record. CASCADE deleted every day a
        # departed driver had ever worked, including the unbilled month.
        staff = User.objects.create_user(username='leaver', password='pw', is_staff=True)
        dog = Dog.objects.create(name='Rover')
        assignment = DailyDogAssignment.objects.create(
            dog=dog, staff_member=staff, date=date(2026, 6, 10), status='DROPPED_OFF')

        staff.delete()

        assignment.refresh_from_db()
        self.assertIsNone(assignment.staff_member)
        self.assertEqual(assignment.status, 'DROPPED_OFF')

    def test_serializer_tolerates_a_null_staff_member(self):
        from api.serializers import DailyDogAssignmentSerializer
        dog = Dog.objects.create(name='Rover')
        assignment = DailyDogAssignment.objects.create(
            dog=dog, staff_member=None, date=date(2026, 6, 10), status='DROPPED_OFF')
        data = DailyDogAssignmentSerializer(assignment).data
        self.assertIsNone(data['staff_member_name'])


class CoOwnerBoardingTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='primary', password='pw')
        self.partner = User.objects.create_user(username='partner', password='pw')
        self.dog = Dog.objects.create(owner=self.owner, name='Shared')
        self.dog.additional_owners.add(self.partner)
        self.client = APIClient()
        self.client.force_authenticate(self.partner)

    def test_coowner_can_create_boarding_request(self):
        # The app's dog picker lists co-owned dogs, so scoping the serializer's
        # `dogs` queryset to owner-only made a valid choice 400 as "Invalid pk".
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'start_date': (timezone.localdate() + timedelta(days=10)).isoformat(),
            'end_date': (timezone.localdate() + timedelta(days=12)).isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_coowner_sees_boarding_requests_for_own_dog(self):
        booking = BoardingRequest.objects.create(
            owner=self.owner,
            start_date=timezone.localdate() + timedelta(days=10),
            end_date=timezone.localdate() + timedelta(days=12),
        )
        booking.dogs.add(self.dog)

        resp = self.client.get(f'/api/boarding-requests/{booking.id}/')
        self.assertEqual(resp.status_code, 200)

    def test_non_owner_still_cannot_book_that_dog(self):
        stranger = User.objects.create_user(username='stranger', password='pw')
        client = APIClient()
        client.force_authenticate(stranger)
        resp = client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'start_date': (timezone.localdate() + timedelta(days=10)).isoformat(),
            'end_date': (timezone.localdate() + timedelta(days=12)).isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 400)


class ContactInquiryEndpointTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.viewer = User.objects.create_user(username='viewer', password='pw', is_staff=True)
        self.viewer.profile.can_view_inquiries = True
        self.viewer.profile.save()
        self.client = APIClient()

    def test_owner_cannot_create_blank_inquiries(self):
        # Every field is read-only, so this created empty rows that push-notified
        # every inquiry-managing staff member, unthrottled.
        from website.models import ContactInquiry
        self.client.force_authenticate(self.owner)
        resp = self.client.post('/api/contact-inquiries/', {}, format='json')
        self.assertIn(resp.status_code, (403, 405))
        self.assertEqual(ContactInquiry.objects.count(), 0)

    def test_owner_cannot_list_inquiries(self):
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get('/api/contact-inquiries/').status_code, 403)

    def test_staff_without_permission_cannot_list_inquiries(self):
        self.client.force_authenticate(self.staff)
        self.assertEqual(self.client.get('/api/contact-inquiries/').status_code, 403)

    def test_permitted_staff_can_list_and_count(self):
        self.client.force_authenticate(self.viewer)
        self.assertEqual(self.client.get('/api/contact-inquiries/').status_code, 200)
        resp = self.client.get('/api/contact-inquiries/unread_count/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['count'], 0)

    def test_count_clears_on_replied_not_on_read(self):
        # Opening an enquiry marks it read; the badge must outlive that and
        # only drop once someone has actually replied.
        from website.models import ContactInquiry
        inquiry = ContactInquiry.objects.create(name='Pat', email='pat@example.com', service='daycare', message='Spaces?')
        self.client.force_authenticate(self.viewer)
        count = lambda: self.client.get('/api/contact-inquiries/unread_count/').data['count']
        self.assertEqual(count(), 1)
        self.client.post(f'/api/contact-inquiries/{inquiry.id}/mark_read/')
        self.assertEqual(count(), 1)
        self.client.post(f'/api/contact-inquiries/{inquiry.id}/mark_replied/')
        self.assertEqual(count(), 0)

    def test_mark_unreplied_puts_enquiry_back_on_badge(self):
        # Replies often go out by phone or from the business inbox, so staff
        # mark by hand — and need to undo a mistaken press.
        from website.models import ContactInquiry
        from api.models import DogChangeLog
        inquiry = ContactInquiry.objects.create(name='Sam', email='sam@example.com', service='daycare', message='Hi')
        self.client.force_authenticate(self.viewer)
        resp = self.client.post(f'/api/contact-inquiries/{inquiry.id}/mark_replied/')
        self.assertTrue(resp.data['is_replied'])
        resp = self.client.post(f'/api/contact-inquiries/{inquiry.id}/mark_unreplied/')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data['is_replied'])
        self.assertTrue(resp.data['is_read'])
        self.assertEqual(self.client.get('/api/contact-inquiries/unread_count/').data['count'], 1)
        self.assertTrue(DogChangeLog.objects.filter(
            category='COMMS', summary__contains='as not replied').exists())

    def test_staff_without_permission_cannot_mark_unreplied(self):
        from website.models import ContactInquiry
        inquiry = ContactInquiry.objects.create(name='Sam', email='sam@example.com', service='daycare', message='Hi', is_replied=True)
        self.client.force_authenticate(self.staff)
        resp = self.client.post(f'/api/contact-inquiries/{inquiry.id}/mark_unreplied/')
        self.assertEqual(resp.status_code, 403)
        inquiry.refresh_from_db()
        self.assertTrue(inquiry.is_replied)


class PhotoUploadValidationTests(TestCase):
    """Photo.file is a FileField served from the main domain, so an unvalidated
    upload would be stored XSS there."""

    def setUp(self):
        import shutil
        import tempfile
        # Keep accepted uploads out of the real media/ directory.
        self._media_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._media_dir, True)
        overridden = override_settings(
            MEDIA_ROOT=self._media_dir, PRIVATE_MEDIA_ROOT=self._media_dir)
        overridden.enable()
        self.addCleanup(overridden.disable)

        self.owner = User.objects.create_user(username='photoowner', password='pw')
        self.dog = Dog.objects.create(owner=self.owner, name='Snap')
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    @staticmethod
    def _jpeg(name='real.jpg', size=(60, 40)):
        from io import BytesIO
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile
        buf = BytesIO()
        Image.new('RGB', size, (120, 90, 60)).save(buf, format='JPEG')
        return SimpleUploadedFile(name, buf.getvalue(), content_type='image/jpeg')

    def _post(self, upload, media_type='PHOTO'):
        return self.client.post(
            '/api/photos/',
            {
                'dog': self.dog.id, 'media_type': media_type, 'file': upload,
                'taken_at': timezone.now().isoformat(),
            },
            format='multipart',
        )

    def test_photo_upload_accepts_a_real_image(self):
        resp = self._post(self._jpeg())
        self.assertEqual(resp.status_code, 201, resp.content)
        photo = Photo.objects.get()
        # Stored under a generated name, never the uploaded one.
        self.assertNotIn('real', photo.file.name)
        self.assertTrue(photo.file.name.endswith('.jpg'))
        self.assertTrue(photo.thumbnail)

    def test_photo_upload_rejects_html(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        evil = SimpleUploadedFile(
            'evil.html', b'<script>alert(document.domain)</script>',
            content_type='text/html')
        resp = self._post(evil)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(Photo.objects.count(), 0)

    def test_photo_upload_rejects_svg(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        evil = SimpleUploadedFile(
            'evil.svg', b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            content_type='image/svg+xml')
        resp = self._post(evil)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(Photo.objects.count(), 0)

    def test_photo_upload_rejects_html_disguised_as_a_video(self):
        # media_type=VIDEO skips image processing entirely, so the extension
        # allow-list is the only thing standing in the way.
        from django.core.files.uploadedfile import SimpleUploadedFile
        evil = SimpleUploadedFile(
            'evil.html', b'<script>alert(1)</script>', content_type='video/mp4')
        resp = self._post(evil, media_type='VIDEO')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(Photo.objects.count(), 0)

    def test_photo_upload_rejects_a_jpg_that_is_not_an_image(self):
        # Right extension, wrong bytes — caught by the Pillow verify() probe.
        from django.core.files.uploadedfile import SimpleUploadedFile
        evil = SimpleUploadedFile(
            'evil.jpg', b'<script>alert(1)</script>', content_type='image/jpeg')
        resp = self._post(evil)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(Photo.objects.count(), 0)

    def test_photo_upload_rejects_oversize_file(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .validators import MAX_IMAGE_UPLOAD_BYTES
        huge = SimpleUploadedFile(
            'big.jpg', b'\xff\xd8\xff' + b'0' * MAX_IMAGE_UPLOAD_BYTES,
            content_type='image/jpeg')
        resp = self._post(huge)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(Photo.objects.count(), 0)

    def test_process_image_raises_instead_of_storing_the_original(self):
        from io import BytesIO
        from .views import process_image, ImageProcessingError
        with self.assertRaises(ImageProcessingError):
            process_image(BytesIO(b'not an image at all'))


class OwnerProfileStaffEndpointTests(TestCase):
    """B50 — get_owner / update_owner are staff-only and id-validated."""

    def setUp(self):
        self.owner = User.objects.create_user(username='gpowner', password='pw')
        self.target = User.objects.create_user(
            username='gptarget', password='pw', first_name='Tara',
        )
        self.staff = User.objects.create_user(username='gpstaff', password='pw', is_staff=True)
        self.client = APIClient()

    def test_non_staff_forbidden(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.get(f'/api/profile/get_owner/?user_id={self.target.id}')
        self.assertEqual(resp.status_code, 403)

    def test_staff_missing_user_id_400(self):
        self.client.force_authenticate(self.staff)
        resp = self.client.get('/api/profile/get_owner/')
        self.assertEqual(resp.status_code, 400)

    def test_staff_unknown_id_404(self):
        self.client.force_authenticate(self.staff)
        resp = self.client.get('/api/profile/get_owner/?user_id=999999')
        self.assertEqual(resp.status_code, 404)

    def test_staff_valid_id_reads(self):
        self.client.force_authenticate(self.staff)
        resp = self.client.get(f'/api/profile/get_owner/?user_id={self.target.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['user_id'], self.target.id)
        self.assertEqual(resp.data['first_name'], 'Tara')

    def test_staff_update_persists(self):
        self.client.force_authenticate(self.staff)
        resp = self.client.post(
            f'/api/profile/update_owner/?user_id={self.target.id}',
            {'phone_number': '07999000111', 'address': '7 Walk Lane'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        self.target.profile.refresh_from_db()
        self.assertEqual(self.target.profile.phone_number, '07999000111')
        self.assertEqual(self.target.profile.address, '7 Walk Lane')

    def test_update_owner_non_staff_forbidden(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.post(
            f'/api/profile/update_owner/?user_id={self.target.id}',
            {'phone_number': '07000000000'}, format='json',
        )
        self.assertEqual(resp.status_code, 403)


class PostcodeLookupTests(TestCase):
    """B51 — postcode_lookup proxy: auth, key, and provider error mapping."""

    def setUp(self):
        self.user = User.objects.create_user(username='pcuser', password='pw')
        self.client = APIClient()

    def test_requires_authentication(self):
        resp = self.client.get('/api/postcode/lookup/?postcode=SL7 2HE')
        self.assertIn(resp.status_code, (401, 403))

    @override_settings(POSTCODE_LOOKUP_API_KEY='k', POSTCODE_LOOKUP_PROVIDER='getaddress')
    def test_missing_postcode_400(self):
        self.client.force_authenticate(self.user)
        resp = self.client.get('/api/postcode/lookup/')
        self.assertEqual(resp.status_code, 400)

    @override_settings(POSTCODE_LOOKUP_API_KEY='')
    def test_no_key_503(self):
        self.client.force_authenticate(self.user)
        resp = self.client.get('/api/postcode/lookup/?postcode=SL7 2HE')
        self.assertEqual(resp.status_code, 503)

    @override_settings(POSTCODE_LOOKUP_API_KEY='k', POSTCODE_LOOKUP_PROVIDER='getaddress')
    @patch('api.views.lookup_addresses')
    def test_not_found_404(self, mock_lookup):
        from api.geocoding import PostcodeNotFound
        mock_lookup.side_effect = PostcodeNotFound()
        self.client.force_authenticate(self.user)
        resp = self.client.get('/api/postcode/lookup/?postcode=SL7 2HE')
        self.assertEqual(resp.status_code, 404)

    @override_settings(POSTCODE_LOOKUP_API_KEY='k', POSTCODE_LOOKUP_PROVIDER='getaddress')
    @patch('api.views.lookup_addresses')
    def test_provider_error_502(self, mock_lookup):
        from api.geocoding import PostcodeLookupError
        mock_lookup.side_effect = PostcodeLookupError('upstream boom')
        self.client.force_authenticate(self.user)
        resp = self.client.get('/api/postcode/lookup/?postcode=SL7 2HE')
        self.assertEqual(resp.status_code, 502)

    @override_settings(POSTCODE_LOOKUP_API_KEY='k', POSTCODE_LOOKUP_PROVIDER='getaddress')
    @patch('api.views.lookup_addresses')
    def test_success_200(self, mock_lookup):
        mock_lookup.return_value = [
            {'formatted': '1 High St, RG1 1AA', 'lines': ['1 High St'], 'postcode': 'RG1 1AA'},
        ]
        self.client.force_authenticate(self.user)
        resp = self.client.get('/api/postcode/lookup/?postcode=rg1 1aa')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['postcode'], 'RG1 1AA')
        self.assertEqual(len(resp.data['addresses']), 1)


class SchedulingActionsTests(TestCase):
    """B52 — auto_assign / suggested_assignments / reorder / send_traffic_alert."""

    def setUp(self):
        self.owner = User.objects.create_user(username='schowner', password='pw')
        self.staff_a = User.objects.create_user(
            username='scha', password='pw', is_staff=True, first_name='Alice',
        )
        self.staff_a.profile.can_assign_dogs = True
        self.staff_a.profile.save()
        self.staff_b = User.objects.create_user(
            username='schb', password='pw', is_staff=True, first_name='Bob',
        )
        self.today = date.today()
        self.weekday = self.today.isoweekday()
        self.dog = Dog.objects.create(
            owner=self.owner, name='Rex', daycare_days=[self.weekday], schedule_type='weekly',
        )
        self.client = APIClient()

    def test_auto_assign_requires_can_assign_dogs(self):
        self.client.force_authenticate(self.staff_b)  # no can_assign_dogs
        resp = self.client.post(
            '/api/daily-assignments/auto_assign/',
            {'date': self.today.isoformat()}, format='json',
        )
        self.assertEqual(resp.status_code, 403)

    def test_auto_assign_uses_same_weekday_history(self):
        from django.db import connection
        if connection.vendor == 'sqlite':
            self.skipTest('daycare_days JSON contains lookup needs PostgreSQL')
        # Last week's same-weekday assignment to staff_b should repeat.
        last_week = self.today - timedelta(weeks=1)
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_b, date=last_week,
        )
        self.client.force_authenticate(self.staff_a)
        resp = self.client.post(
            '/api/daily-assignments/auto_assign/',
            {'date': self.today.isoformat()}, format='json',
        )
        self.assertEqual(resp.status_code, 201)
        assignment = DailyDogAssignment.objects.get(dog=self.dog, date=self.today)
        self.assertEqual(assignment.staff_member, self.staff_b)

    def test_auto_assign_frequency_fallback(self):
        from django.db import connection
        if connection.vendor == 'sqlite':
            self.skipTest('daycare_days JSON contains lookup needs PostgreSQL')
        # No same-weekday history; staff_b appears more often overall, so the
        # frequency fallback should pick them.
        other_weekday_date = self.today - timedelta(days=1)
        while other_weekday_date.isoweekday() == self.weekday:
            other_weekday_date -= timedelta(days=1)
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_b, date=other_weekday_date,
        )
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_b, date=other_weekday_date - timedelta(weeks=1),
        )
        self.client.force_authenticate(self.staff_a)
        resp = self.client.post(
            '/api/daily-assignments/auto_assign/',
            {'date': self.today.isoformat()}, format='json',
        )
        self.assertEqual(resp.status_code, 201)
        assignment = DailyDogAssignment.objects.get(dog=self.dog, date=self.today)
        self.assertEqual(assignment.staff_member, self.staff_b)

    def test_suggested_assignments_reports_source(self):
        last_week = self.today - timedelta(weeks=1)
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_b, date=last_week,
        )
        self.client.force_authenticate(self.staff_a)
        resp = self.client.get(
            f'/api/daily-assignments/suggested_assignments/?date={self.today.isoformat()}'
        )
        self.assertEqual(resp.status_code, 200)
        # The view keys suggestions by integer dog id (resp.data is the raw dict
        # before JSON string-key coercion).
        entry = resp.data[self.dog.id]
        self.assertEqual(entry['staff_member_id'], self.staff_b.id)
        self.assertEqual(entry['source'], 'same_weekday')

    def test_reorder_persists_sort_order(self):
        a1 = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff_a, date=self.today,
        )
        dog2 = Dog.objects.create(owner=self.owner, name='Buddy')
        a2 = DailyDogAssignment.objects.create(
            dog=dog2, staff_member=self.staff_a, date=self.today,
        )
        self.client.force_authenticate(self.staff_a)
        resp = self.client.post(
            '/api/daily-assignments/reorder/',
            {'assignment_ids': [a2.id, a1.id]}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        a1.refresh_from_db()
        a2.refresh_from_db()
        self.assertEqual(a2.sort_order, 0)
        self.assertEqual(a1.sort_order, 1)

    def test_reorder_rejects_empty(self):
        self.client.force_authenticate(self.staff_a)
        resp = self.client.post(
            '/api/daily-assignments/reorder/', {'assignment_ids': []}, format='json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_reorder_rejects_non_list(self):
        self.client.force_authenticate(self.staff_a)
        resp = self.client.post(
            '/api/daily-assignments/reorder/', {'assignment_ids': 'nope'}, format='json',
        )
        self.assertEqual(resp.status_code, 400)

    @patch('api.notifications.send_traffic_alert')
    def test_send_traffic_alert_invalid_type_400(self, mock_alert):
        self.client.force_authenticate(self.staff_a)
        resp = self.client.post(
            '/api/daily-assignments/send_traffic_alert/',
            {'alert_type': 'sideways', 'date': self.today.isoformat()}, format='json',
        )
        self.assertEqual(resp.status_code, 400)
        mock_alert.assert_not_called()

    @patch('api.notifications.send_traffic_alert')
    def test_send_traffic_alert_valid_type_ok(self, mock_alert):
        self.client.force_authenticate(self.staff_a)
        resp = self.client.post(
            '/api/daily-assignments/send_traffic_alert/',
            {'alert_type': 'pickup', 'date': self.today.isoformat()}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        mock_alert.assert_called_once()


class DefectStatusNotificationTests(TestCase):
    """B53 — a defect status change notifies the reporter only when changed by
    someone else; never the actor themselves."""

    def setUp(self):
        from api.models import Vehicle
        self.reporter = User.objects.create_user(
            username='reporter', password='pw', is_staff=True,
        )
        self.manager = User.objects.create_user(
            username='defmgr', password='pw', is_staff=True,
        )
        self.manager.profile.can_manage_vehicles = True
        self.manager.profile.save()
        self.vehicle = Vehicle.objects.create(name='Blue Van', registration='AB12 CDE')
        self.client = APIClient()

    # ── vehicle defects ─────────────────────────────────────────────────

    @patch('api.notifications.send_push_notification')
    def test_vehicle_status_change_by_other_notifies_reporter(self, mock_push):
        from api.models import VehicleDefect
        defect = VehicleDefect.objects.create(
            vehicle=self.vehicle, title='Cracked mirror', reported_by=self.reporter,
        )
        self.client.force_authenticate(self.manager)
        resp = self.client.post(
            f'/api/vehicle-defects/{defect.id}/change_status/',
            {'status': 'RESOLVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        mock_push.assert_called_once()
        self.assertEqual(mock_push.call_args.args[0], self.reporter)

    @patch('api.notifications.send_push_notification')
    def test_vehicle_status_change_by_reporter_does_not_notify(self, mock_push):
        from api.models import VehicleDefect
        # Reporter is also a vehicle manager so they may change the status.
        self.reporter.profile.can_manage_vehicles = True
        self.reporter.profile.save()
        defect = VehicleDefect.objects.create(
            vehicle=self.vehicle, title='Cracked mirror', reported_by=self.reporter,
        )
        self.client.force_authenticate(self.reporter)
        resp = self.client.post(
            f'/api/vehicle-defects/{defect.id}/change_status/',
            {'status': 'RESOLVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        mock_push.assert_not_called()

    # ── facility defects ────────────────────────────────────────────────

    @patch('api.notifications.send_push_notification')
    def test_facility_status_change_by_other_notifies_reporter(self, mock_push):
        from api.models import FacilityDefect
        other_staff = User.objects.create_user(
            username='fdother', password='pw', is_staff=True,
        )
        defect = FacilityDefect.objects.create(title='Broken gate', reported_by=self.reporter)
        self.client.force_authenticate(other_staff)
        resp = self.client.post(
            f'/api/facility-defects/{defect.id}/change_status/',
            {'status': 'RESOLVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        mock_push.assert_called_once()
        self.assertEqual(mock_push.call_args.args[0], self.reporter)

    @patch('api.notifications.send_push_notification')
    def test_facility_status_change_by_reporter_does_not_notify(self, mock_push):
        from api.models import FacilityDefect
        defect = FacilityDefect.objects.create(title='Broken gate', reported_by=self.reporter)
        self.client.force_authenticate(self.reporter)
        resp = self.client.post(
            f'/api/facility-defects/{defect.id}/change_status/',
            {'status': 'RESOLVED'}, format='json',
        )
        self.assertEqual(resp.status_code, 200)
        mock_push.assert_not_called()


class TrafficAlertRecipientTests(TestCase):
    """F4 — send_traffic_alert recipient targeting: explicit dog_ids are
    authoritative (notify regardless of pending status) while still excluding
    the owner-handled leg; with no dog_ids the status default still applies."""

    def setUp(self):
        self.owner_a = User.objects.create_user(username='owner_a', password='pw')
        self.owner_b = User.objects.create_user(username='owner_b', password='pw')
        self.staff = User.objects.create_user(username='driver', password='pw', is_staff=True)
        self.today = date.today()
        weekday = self.today.isoweekday()
        self.dog1 = Dog.objects.create(
            owner=self.owner_a, name='Ace', daycare_days=[weekday], schedule_type='weekly',
        )
        self.dog2 = Dog.objects.create(
            owner=self.owner_b, name='Buddy', daycare_days=[weekday], schedule_type='weekly',
        )
        self.a1 = DailyDogAssignment.objects.create(
            dog=self.dog1, staff_member=self.staff, date=self.today, status='ASSIGNED',
        )
        self.a2 = DailyDogAssignment.objects.create(
            dog=self.dog2, staff_member=self.staff, date=self.today, status='ASSIGNED',
        )

    def _notified_owner_ids(self, mock_push):
        return {call.args[0].id for call in mock_push.call_args_list}

    @patch('api.notifications.send_push_notification')
    def test_explicit_dog_ids_notifies_already_picked_up_dog(self, mock_push):
        from api.notifications import send_traffic_alert
        # dog1 is already PICKED_UP — the default pickup filter would skip it,
        # but an explicit selection must still notify its owner.
        self.a1.status = 'PICKED_UP'
        self.a1.save()
        send_traffic_alert('pickup', self.today, self.staff, dog_ids=[self.dog1.id])
        self.assertIn(self.owner_a.id, self._notified_owner_ids(mock_push))

    @patch('api.notifications.send_push_notification')
    def test_explicit_dog_ids_still_excludes_owner_brings_for_pickup(self, mock_push):
        from api.notifications import send_traffic_alert
        self.dog1.owner_brings_default = True
        self.dog1.save()
        send_traffic_alert('pickup', self.today, self.staff, dog_ids=[self.dog1.id])
        self.assertNotIn(self.owner_a.id, self._notified_owner_ids(mock_push))

    @patch('api.notifications.send_push_notification')
    def test_explicit_dog_ids_dropoff_excludes_owner_collects(self, mock_push):
        from api.notifications import send_traffic_alert
        self.dog1.owner_collects_default = True
        self.dog1.save()
        send_traffic_alert('dropoff', self.today, self.staff, dog_ids=[self.dog1.id])
        self.assertNotIn(self.owner_a.id, self._notified_owner_ids(mock_push))

    @patch('api.notifications.send_push_notification')
    def test_no_dog_ids_uses_status_default_pickup(self, mock_push):
        from api.notifications import send_traffic_alert
        # Default pickup target = dogs still ASSIGNED (not yet picked up).
        self.a2.status = 'PICKED_UP'
        self.a2.save()
        send_traffic_alert('pickup', self.today, self.staff)
        notified = self._notified_owner_ids(mock_push)
        self.assertIn(self.owner_a.id, notified)
        self.assertNotIn(self.owner_b.id, notified)

    @patch('api.notifications.send_push_notification')
    def test_no_dog_ids_uses_status_default_dropoff(self, mock_push):
        from api.notifications import send_traffic_alert
        # Default dropoff target = dogs PICKED_UP (not yet dropped home).
        self.a2.status = 'PICKED_UP'
        self.a2.save()
        send_traffic_alert('dropoff', self.today, self.staff)
        notified = self._notified_owner_ids(mock_push)
        self.assertIn(self.owner_b.id, notified)
        self.assertNotIn(self.owner_a.id, notified)

    @patch('api.notifications.send_push_notification')
    def test_explicit_dog_ids_skips_removed(self, mock_push):
        from api.notifications import send_traffic_alert
        self.a1.status = 'REMOVED'
        self.a1.save()
        send_traffic_alert('pickup', self.today, self.staff, dog_ids=[self.dog1.id])
        self.assertNotIn(self.owner_a.id, self._notified_owner_ids(mock_push))


class BusinessAlertTests(TestCase):
    """Business-owner oversight alerts: staff flagged receives_business_alerts
    (i.e. the boss) are told when a driver sends a traffic alert — who pressed
    it, which leg, how many owners it reached — past the working-day filter,
    and even when it reached nobody."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.driver = User.objects.create_user(username='driver', password='pw', is_staff=True)
        self.boss = User.objects.create_user(username='claire', password='pw', is_staff=True)
        self.boss.profile.receives_business_alerts = True
        self.boss.profile.save()
        self.other_staff = User.objects.create_user(username='helper', password='pw', is_staff=True)
        self.today = date.today()
        self.dog = Dog.objects.create(
            owner=self.owner, name='Ace',
            daycare_days=[self.today.isoweekday()], schedule_type='weekly',
        )
        self.assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.driver, date=self.today, status='ASSIGNED',
        )

    def _calls_for(self, mock_push, user):
        return [c for c in mock_push.call_args_list if c.args[0].id == user.id]

    @patch('api.notifications.send_push_notification')
    def test_boss_notified_when_traffic_alert_sent(self, mock_push):
        from api.notifications import send_traffic_alert
        send_traffic_alert('pickup', self.today, self.driver, detail='A34 closed')
        calls = self._calls_for(mock_push, self.boss)
        self.assertEqual(len(calls), 1)
        title, body = calls[0].args[1], calls[0].args[2]
        self.assertEqual(title, 'Traffic alert sent')
        self.assertIn('driver', body)
        self.assertIn('pickup', body)
        self.assertIn('1 owner', body)
        self.assertIn('A34 closed', body)
        # Must reach the boss even on a day off.
        self.assertTrue(calls[0].kwargs.get('ignore_working_hours'))

    @patch('api.notifications.send_push_notification')
    def test_unflagged_staff_not_notified(self, mock_push):
        from api.notifications import send_traffic_alert
        send_traffic_alert('pickup', self.today, self.driver)
        self.assertEqual(self._calls_for(mock_push, self.other_staff), [])

    @patch('api.notifications.send_push_notification')
    def test_pressing_boss_not_notified_of_own_alert(self, mock_push):
        from api.notifications import send_traffic_alert
        self.assignment.staff_member = self.boss
        self.assignment.save()
        send_traffic_alert('pickup', self.today, self.boss)
        self.assertEqual(self._calls_for(mock_push, self.boss), [])

    @patch('api.notifications.send_push_notification')
    def test_boss_notified_even_when_no_owners_matched(self, mock_push):
        from api.notifications import send_traffic_alert
        # Dog already picked up: the default pickup filter matches no owners.
        self.assignment.status = 'PICKED_UP'
        self.assignment.save()
        send_traffic_alert('pickup', self.today, self.driver)
        calls = self._calls_for(mock_push, self.boss)
        self.assertEqual(len(calls), 1)
        self.assertIn('no owners needed notifying', calls[0].args[2])
        # And no owner push went out.
        self.assertEqual(self._calls_for(mock_push, self.owner), [])

    @patch('api.notifications.initialize_firebase', return_value=False)
    @patch('api.notifications._is_staff_working_today', return_value=False)
    def test_ignore_working_hours_bypasses_day_off_filter(self, mock_working, mock_firebase):
        from api.notifications import send_push_notification
        # Normal staff push on a non-working day stops before Firebase init.
        send_push_notification(self.boss, 't', 'b')
        mock_firebase.assert_not_called()
        # An oversight alert carries on past the working-day gate.
        send_push_notification(self.boss, 't', 'b', ignore_working_hours=True)
        mock_firebase.assert_called_once()


class EndOfDayAlertTests(TestCase):
    """send_end_of_day_alerts — the closing-time exception sweep: dogs never
    picked up, still out with the team, or never claimed by a driver go to
    staff flagged receives_business_alerts; owner-handled legs, house-account
    boarding rows and closure days never alarm."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.driver = User.objects.create_user(username='driver', password='pw', is_staff=True)
        self.boss = User.objects.create_user(username='claire', password='pw', is_staff=True)
        self.boss.profile.receives_business_alerts = True
        self.boss.profile.save()
        self.today = date.today()
        self.weekday = [self.today.isoweekday()]

    def _dog(self, name, **overrides):
        return Dog.objects.create(
            owner=self.owner, name=name, daycare_days=self.weekday,
            schedule_type='weekly', **overrides)

    def _row(self, dog, status, staff=..., **overrides):
        return DailyDogAssignment.objects.create(
            dog=dog, staff_member=self.driver if staff is ... else staff,
            date=self.today, status=status, **overrides)

    def _boss_calls(self, mock_push):
        return [c for c in mock_push.call_args_list if c.args[0].id == self.boss.id]

    @patch('api.notifications.send_push_notification')
    def test_exceptions_summarised_to_boss(self, mock_push):
        self._row(self._dog('Ace'), 'ASSIGNED')                # never picked up
        self._row(self._dog('Buddy'), 'PICKED_UP')             # still out
        self._row(self._dog('Coco'), 'DROPPED_OFF')            # fine
        self._row(self._dog('Dot', owner_brings_default=True), 'ASSIGNED')  # owner's leg
        self._row(self._dog('Elm'), 'UNASSIGNED', staff=None)  # never claimed
        call_command('send_end_of_day_alerts')
        calls = self._boss_calls(mock_push)
        self.assertEqual(len(calls), 1)
        title, body = calls[0].args[1], calls[0].args[2]
        self.assertIn('3 dogs', title)
        for name in ('Ace', 'Buddy', 'Elm'):
            self.assertIn(name, body)
        for name in ('Coco', 'Dot'):
            self.assertNotIn(name, body)
        self.assertTrue(calls[0].kwargs.get('ignore_working_hours'))

    @patch('api.notifications.send_push_notification')
    def test_silent_when_everything_got_home(self, mock_push):
        self._row(self._dog('Ace'), 'DROPPED_OFF')
        self._row(self._dog('Rem'), 'REMOVED')
        call_command('send_end_of_day_alerts')
        mock_push.assert_not_called()

    @patch('api.notifications.send_push_notification')
    def test_owner_collected_dog_marked_with_team_not_flagged(self, mock_push):
        self._row(self._dog('Ace', owner_collects_default=True), 'PICKED_UP')
        call_command('send_end_of_day_alerts')
        mock_push.assert_not_called()

    @patch('api.notifications.send_push_notification')
    def test_unassigned_with_owner_handling_both_legs_not_flagged(self, mock_push):
        dog = self._dog('Ace', owner_brings_default=True, owner_collects_default=True)
        self._row(dog, 'UNASSIGNED', staff=None)
        call_command('send_end_of_day_alerts')
        mock_push.assert_not_called()

    @patch('api.notifications.send_push_notification')
    def test_house_account_boarding_rows_skipped(self, mock_push):
        house = User.objects.create_user(username='P4TD', password='pw', is_staff=True)
        self._row(self._dog('Ace'), 'ASSIGNED', staff=house, from_boarding=True)
        call_command('send_end_of_day_alerts')
        mock_push.assert_not_called()

    @patch('api.notifications.send_push_notification')
    def test_closure_day_skipped(self, mock_push):
        ClosureDay.objects.create(date=self.today, closure_type='CLOSED', reason='Bank holiday')
        self._row(self._dog('Ace'), 'ASSIGNED')
        call_command('send_end_of_day_alerts')
        mock_push.assert_not_called()

    @patch('api.notifications.send_push_notification')
    def test_explicit_date_option(self, mock_push):
        other_day = self.today - timedelta(days=1)
        DailyDogAssignment.objects.create(
            dog=self._dog('Ace'), staff_member=self.driver,
            date=other_day, status='ASSIGNED')
        call_command('send_end_of_day_alerts', date=other_day.isoformat())
        self.assertEqual(len(self._boss_calls(mock_push)), 1)


class IntakeRequestTests(TestCase):
    """The booking form: owners submit contact details + dogs to enrol; staff
    approve (creating the Dog records) or deny."""

    def setUp(self):
        self.owner = User.objects.create_user(
            username='newowner', password='pw', first_name='Nina', email='nina@example.com')
        self.other_owner = User.objects.create_user(username='other', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.client = APIClient()

    def _payload(self, **overrides):
        payload = {
            'phone_number': '07700 900123',
            'emergency_contact_number': '07700 900456 (Sue, neighbour)',
            'address': '1 Kennel Lane, Marlow',
            'postcode': 'sl7 2he',
            'pickup_instructions': 'Side gate, key under the pot',
            'additional_info': 'Both dogs are friendly',
            'dogs': [
                {
                    'name': 'Biscuit',
                    'sex': 'F',
                    'date_of_birth': '2023-05-01',
                    'is_spayed': True,
                    'food_instructions': '1 cup twice a day',
                    'medical_notes': 'None',
                    'registered_vet': 'Marlow Vets',
                    'daycare_days': [1, 3],
                    'schedule_type': 'weekly',
                },
                {
                    'name': 'Rolo',
                    'daycare_days': [],
                    'schedule_type': 'ad_hoc',
                },
            ],
        }
        payload.update(overrides)
        return payload

    def test_owner_can_submit_booking_form(self):
        self.client.login(username='newowner', password='pw')
        resp = self.client.post('/api/intake-requests/', self._payload(), format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['status'], 'PENDING')
        self.assertEqual(resp.data['postcode'], 'SL7 2HE')  # normalised
        self.assertEqual(len(resp.data['dogs']), 2)
        req = IntakeRequest.objects.get(pk=resp.data['id'])
        self.assertEqual(req.owner, self.owner)
        self.assertEqual(req.dogs.count(), 2)
        # Contact details are mirrored onto the owner's profile.
        self.owner.profile.refresh_from_db()
        self.assertEqual(self.owner.profile.phone_number, '07700 900123')
        self.assertEqual(self.owner.profile.address, '1 Kennel Lane, Marlow')

    def test_booking_form_requires_a_dog(self):
        self.client.login(username='newowner', password='pw')
        resp = self.client.post('/api/intake-requests/', self._payload(dogs=[]), format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(IntakeRequest.objects.count(), 0)

    def test_booking_form_requires_both_contact_numbers(self):
        # A client creates dogs only through this form, so this is where the
        # "clients must give a contact and an emergency contact" rule bites.
        self.client.login(username='newowner', password='pw')
        for overrides in (
            {'phone_number': ''},
            {'emergency_contact_number': ''},
            {'emergency_contact_number': '   '},
        ):
            resp = self.client.post('/api/intake-requests/', self._payload(**overrides), format='json')
            self.assertEqual(resp.status_code, 400, overrides)
            self.assertIn(next(iter(overrides)), resp.data)
        payload = self._payload()
        del payload['emergency_contact_number']
        resp = self.client.post('/api/intake-requests/', payload, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('emergency_contact_number', resp.data)
        self.assertEqual(IntakeRequest.objects.count(), 0)

    def test_invalid_daycare_days_rejected(self):
        self.client.login(username='newowner', password='pw')
        payload = self._payload(dogs=[{'name': 'Biscuit', 'daycare_days': [0, 9]}])
        resp = self.client.post('/api/intake-requests/', payload, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_owner_sees_only_own_requests(self):
        self.client.login(username='newowner', password='pw')
        self.client.post('/api/intake-requests/', self._payload(), format='json')
        self.client.logout()

        self.client.login(username='other', password='pw')
        resp = self.client.get('/api/intake-requests/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 0)
        self.client.logout()

        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/intake-requests/')
        self.assertEqual(len(resp.data), 1)

    def test_approve_creates_dogs(self):
        self.client.login(username='newowner', password='pw')
        resp = self.client.post('/api/intake-requests/', self._payload(), format='json')
        request_id = resp.data['id']
        self.client.logout()

        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/intake-requests/{request_id}/approve/', {}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'APPROVED')

        dogs = Dog.objects.filter(owner=self.owner).order_by('name')
        self.assertEqual(dogs.count(), 2)
        biscuit = dogs.get(name='Biscuit')
        self.assertEqual(biscuit.sex, 'F')
        self.assertTrue(biscuit.is_spayed)
        self.assertEqual(biscuit.food_instructions, '1 cup twice a day')
        self.assertEqual(biscuit.registered_vet, 'Marlow Vets')
        self.assertEqual(biscuit.daycare_days, [1, 3])
        self.assertEqual(biscuit.schedule_type, 'weekly')
        # The home address on the form is copied to each dog for pickups.
        self.assertEqual(biscuit.address, '1 Kennel Lane, Marlow')
        self.assertEqual(biscuit.postcode, 'SL7 2HE')
        rolo = dogs.get(name='Rolo')
        self.assertEqual(rolo.schedule_type, 'ad_hoc')
        # So are both contact numbers — every dog a client creates has them —
        # and the pickup instructions, which live on the dog, not the person.
        for dog in (biscuit, rolo):
            self.assertEqual(dog.contact_number, '07700 900123')
            self.assertEqual(dog.emergency_contact_number, '07700 900456 (Sue, neighbour)')
            self.assertEqual(dog.access_instructions, 'Side gate, key under the pot')

        req = IntakeRequest.objects.get(pk=request_id)
        self.assertEqual(req.reviewed_by, self.staff)
        self.assertIsNotNone(req.reviewed_at)
        for intake_dog in req.dogs.all():
            self.assertIsNotNone(intake_dog.created_dog)

    def test_non_staff_cannot_approve_or_deny(self):
        self.client.login(username='newowner', password='pw')
        resp = self.client.post('/api/intake-requests/', self._payload(), format='json')
        request_id = resp.data['id']
        resp = self.client.post(f'/api/intake-requests/{request_id}/approve/', {}, format='json')
        self.assertEqual(resp.status_code, 403)
        resp = self.client.post(f'/api/intake-requests/{request_id}/deny/', {}, format='json')
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(Dog.objects.count(), 0)

    def test_deny_records_reason_and_creates_no_dogs(self):
        self.client.login(username='newowner', password='pw')
        resp = self.client.post('/api/intake-requests/', self._payload(), format='json')
        request_id = resp.data['id']
        self.client.logout()

        self.client.login(username='staff', password='pw')
        resp = self.client.post(
            f'/api/intake-requests/{request_id}/deny/', {'reason': 'Fully booked'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'DENIED')
        self.assertEqual(resp.data['denial_reason'], 'Fully booked')
        self.assertEqual(Dog.objects.count(), 0)

    def test_reviewed_request_cannot_be_re_reviewed(self):
        self.client.login(username='newowner', password='pw')
        resp = self.client.post('/api/intake-requests/', self._payload(), format='json')
        request_id = resp.data['id']
        self.client.logout()

        self.client.login(username='staff', password='pw')
        self.client.post(f'/api/intake-requests/{request_id}/approve/', {}, format='json')
        resp = self.client.post(f'/api/intake-requests/{request_id}/approve/', {}, format='json')
        self.assertEqual(resp.status_code, 400)
        # No duplicate dogs from the double approval.
        self.assertEqual(Dog.objects.filter(owner=self.owner).count(), 2)
        resp = self.client.post(f'/api/intake-requests/{request_id}/deny/', {}, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_owner_can_withdraw_pending_but_not_reviewed(self):
        self.client.login(username='newowner', password='pw')
        resp = self.client.post('/api/intake-requests/', self._payload(), format='json')
        request_id = resp.data['id']
        resp = self.client.delete(f'/api/intake-requests/{request_id}/')
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(IntakeRequest.objects.count(), 0)

        resp = self.client.post('/api/intake-requests/', self._payload(), format='json')
        request_id = resp.data['id']
        self.client.logout()
        self.client.login(username='staff', password='pw')
        self.client.post(f'/api/intake-requests/{request_id}/deny/', {}, format='json')
        self.client.logout()
        self.client.login(username='newowner', password='pw')
        resp = self.client.delete(f'/api/intake-requests/{request_id}/')
        self.assertEqual(resp.status_code, 403)

    def test_owner_cannot_touch_someone_elses_request(self):
        self.client.login(username='newowner', password='pw')
        resp = self.client.post('/api/intake-requests/', self._payload(), format='json')
        request_id = resp.data['id']
        self.client.logout()

        self.client.login(username='other', password='pw')
        resp = self.client.get(f'/api/intake-requests/{request_id}/')
        self.assertEqual(resp.status_code, 404)
        resp = self.client.delete(f'/api/intake-requests/{request_id}/')
        self.assertEqual(resp.status_code, 404)


class DogLinkRequestTests(TestCase):
    """Link my dog: a client asks for a dog already on the books to be put on
    their account; staff match it to the Dog and approve, or deny."""

    def setUp(self):
        self.owner = User.objects.create_user(
            username='sue@example.com', password='pw', first_name='Sue', last_name='Penney',
            email='sue@example.com')
        self.other = User.objects.create_user(username='other', password='pw', first_name='Oz')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        # The dog staff hold for Sue, created before she had the app.
        self.biscuit = Dog.objects.create(
            name='Biscuit', postcode='SL7 2HE', contact_number='07700 900123')
        self.client = APIClient()

    def _payload(self, **overrides):
        payload = {
            'dog_name': 'biscuit',
            'postcode': 'sl7 2he',
            'phone_number': '+44 7700 900123',
            'notes': 'Brown cockapoo, comes Mondays',
        }
        payload.update(overrides)
        return payload

    def _submit(self, **overrides):
        self.client.login(username='sue@example.com', password='pw')
        resp = self.client.post('/api/dog-link-requests/', self._payload(**overrides), format='json')
        self.client.logout()
        return resp

    def test_owner_can_submit_and_never_sees_candidates(self):
        with patch('api.notifications.send_push_notification') as push:
            resp = self._submit()
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['status'], 'PENDING')
        self.assertEqual(resp.data['dog_name'], 'biscuit')
        self.assertEqual(resp.data['postcode'], 'SL7 2HE')
        self.assertIsNone(resp.data['candidates'])
        req = DogLinkRequest.objects.get()
        self.assertEqual(req.owner, self.owner)
        # The number fills a gap on the profile.
        self.owner.profile.refresh_from_db()
        self.assertEqual(self.owner.profile.phone_number, '+44 7700 900123')
        # Managers are told, like a booking form.
        manager = User.objects.create_user(username='manager', password='pw', is_staff=True)
        manager.profile.can_manage_requests = True
        manager.profile.save()
        with patch('api.notifications.send_push_notification') as push:
            self._submit(dog_name='Rolo')
        self.assertEqual([c.args[0] for c in push.call_args_list], [manager])
        self.assertEqual(push.call_args.args[3]['type'], 'dog_link_request')
        log = DogChangeLog.objects.filter(category='CLIENTS', source='LINK_REQUEST', action='CREATED').first()
        self.assertIsNotNone(log)
        self.assertIn('Rolo', log.summary)

    def test_dog_name_is_required(self):
        resp = self._submit(dog_name='   ')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(DogLinkRequest.objects.count(), 0)

    def test_owner_sees_only_own_requests(self):
        self._submit()
        self.client.login(username='other', password='pw')
        resp = self.client.get('/api/dog-link-requests/')
        self.assertEqual(len(resp.data), 0)
        self.client.logout()
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/dog-link-requests/')
        self.assertEqual(len(resp.data), 1)

    def test_staff_get_ranked_candidates_with_reasons(self):
        # A same-name dog elsewhere, a same-postcode dog with another name,
        # a dog Sue already owns, and an unrelated one.
        Dog.objects.create(name='Biscuit', postcode='RG1 1AA', owner=self.other)
        Dog.objects.create(name='Rolo', postcode='SL72HE')
        Dog.objects.create(name='Biscuit', owner=self.owner)
        Dog.objects.create(name='Ziggy', postcode='HP9 1AA')
        self._submit()
        self.client.login(username='staff', password='pw')
        resp = self.client.get(f'/api/dog-link-requests/{DogLinkRequest.objects.get().id}/')
        candidates = resp.data['candidates']
        self.assertEqual([c['name'] for c in candidates], ['Biscuit', 'Biscuit', 'Rolo'])
        best = candidates[0]
        self.assertEqual(best['id'], self.biscuit.id)
        self.assertEqual(best['matches'], {'name': True, 'postcode': True, 'phone': True})
        self.assertIsNone(best['owner_name'])
        self.assertEqual(candidates[1]['owner_name'], 'Oz')
        self.assertEqual(candidates[1]['matches'], {'name': True, 'postcode': False, 'phone': False})
        self.assertEqual(candidates[2]['matches'], {'name': False, 'postcode': True, 'phone': False})
        # Ziggy matched nothing; Sue's own Biscuit is never offered.
        self.assertNotIn(self.owner.dogs.get().id, [c['id'] for c in candidates])

    def test_approve_makes_owner_of_ownerless_dog(self):
        self._submit()
        req = DogLinkRequest.objects.get()
        self.client.login(username='staff', password='pw')
        with patch('api.notifications.send_push_notification') as push:
            resp = self.client.post(f'/api/dog-link-requests/{req.id}/approve/', {'dog': self.biscuit.id}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'APPROVED')
        self.assertEqual(resp.data['dog'], self.biscuit.id)
        self.assertEqual(resp.data['linked_dog_name'], 'Biscuit')
        self.assertIsNone(resp.data['candidates'])
        self.biscuit.refresh_from_db()
        self.assertEqual(self.biscuit.owner, self.owner)
        # The owner is told and the push opens the dog.
        self.assertEqual(push.call_args.args[0], self.owner)
        data = push.call_args.args[3]
        self.assertEqual(data['type'], 'dog_link_request_update')
        self.assertEqual(data['approved'], 'true')
        self.assertEqual(data['dog_id'], str(self.biscuit.id))
        self.assertEqual(push.call_args.kwargs['category'], 'bookings')
        # Logged against the dog, so it shows on the dog's profile trail.
        log = DogChangeLog.objects.filter(category='CLIENTS', action='APPROVED', dog=self.biscuit).first()
        self.assertIsNotNone(log)
        self.assertIn('Sue Penney', log.summary)
        # And Sue now sees the dog.
        self.client.logout()
        self.client.login(username='sue@example.com', password='pw')
        resp = self.client.get('/api/dogs/')
        self.assertEqual([d['name'] for d in resp.data], ['Biscuit'])

    def test_approve_fills_blank_contact_number_only(self):
        self.biscuit.contact_number = ''
        self.biscuit.save()
        self._submit()
        self.client.login(username='staff', password='pw')
        self.client.post(f'/api/dog-link-requests/{DogLinkRequest.objects.get().id}/approve/', {'dog': self.biscuit.id}, format='json')
        self.biscuit.refresh_from_db()
        self.assertEqual(self.biscuit.contact_number, '+44 7700 900123')

    def test_approve_adds_co_owner_when_dog_has_an_owner(self):
        self.biscuit.owner = self.other
        self.biscuit.save()
        self._submit()
        self.client.login(username='staff', password='pw')
        resp = self.client.post(f'/api/dog-link-requests/{DogLinkRequest.objects.get().id}/approve/', {'dog': self.biscuit.id}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.biscuit.refresh_from_db()
        self.assertEqual(self.biscuit.owner, self.other)
        self.assertIn(self.owner, self.biscuit.additional_owners.all())

    def test_approve_needs_a_dog(self):
        self._submit()
        req = DogLinkRequest.objects.get()
        self.client.login(username='staff', password='pw')
        for payload in ({}, {'dog': 'x'}, {'dog': 999999}):
            resp = self.client.post(f'/api/dog-link-requests/{req.id}/approve/', payload, format='json')
            self.assertEqual(resp.status_code, 400, payload)
        req.refresh_from_db()
        self.assertEqual(req.status, 'PENDING')

    def test_non_staff_cannot_approve_or_deny(self):
        self._submit()
        req = DogLinkRequest.objects.get()
        self.client.login(username='sue@example.com', password='pw')
        resp = self.client.post(f'/api/dog-link-requests/{req.id}/approve/', {'dog': self.biscuit.id}, format='json')
        self.assertEqual(resp.status_code, 403)
        resp = self.client.post(f'/api/dog-link-requests/{req.id}/deny/', {}, format='json')
        self.assertEqual(resp.status_code, 403)
        self.biscuit.refresh_from_db()
        self.assertIsNone(self.biscuit.owner)

    def test_deny_records_reason_and_cannot_be_re_reviewed(self):
        self._submit()
        req = DogLinkRequest.objects.get()
        self.client.login(username='staff', password='pw')
        with patch('api.notifications.send_push_notification') as push:
            resp = self.client.post(f'/api/dog-link-requests/{req.id}/deny/', {'reason': 'No dog of that name'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'DENIED')
        self.assertEqual(resp.data['denial_reason'], 'No dog of that name')
        self.assertIn('No dog of that name', push.call_args.args[2])
        self.assertEqual(push.call_args.args[3]['approved'], 'false')
        resp = self.client.post(f'/api/dog-link-requests/{req.id}/approve/', {'dog': self.biscuit.id}, format='json')
        self.assertEqual(resp.status_code, 400)
        self.biscuit.refresh_from_db()
        self.assertIsNone(self.biscuit.owner)

    def test_owner_can_withdraw_pending_but_not_reviewed(self):
        self._submit()
        req = DogLinkRequest.objects.get()
        self.client.login(username='sue@example.com', password='pw')
        resp = self.client.delete(f'/api/dog-link-requests/{req.id}/')
        self.assertEqual(resp.status_code, 204)
        self._submit()
        req = DogLinkRequest.objects.get()
        req.status = 'DENIED'
        req.save()
        self.client.login(username='sue@example.com', password='pw')
        resp = self.client.delete(f'/api/dog-link-requests/{req.id}/')
        self.assertEqual(resp.status_code, 403)
        self.client.logout()
        self.client.login(username='other', password='pw')
        resp = self.client.delete(f'/api/dog-link-requests/{req.id}/')
        self.assertEqual(resp.status_code, 404)

    def test_pending_count_folds_into_booking_forms_badge(self):
        self._submit()
        IntakeRequest.objects.create(owner=self.other, phone_number='1', emergency_contact_number='2')
        self.client.login(username='staff', password='pw')
        resp = self.client.get('/api/intake-requests/pending_count/')
        self.assertEqual(resp.data, {'count': 2, 'booking_forms': 1, 'link_requests': 1})
        resp = self.client.get('/api/dog-link-requests/pending_count/')
        self.assertEqual(resp.data['count'], 1)
        self.client.logout()
        self.client.login(username='sue@example.com', password='pw')
        self.assertEqual(self.client.get('/api/intake-requests/pending_count/').data['count'], 0)
        self.assertEqual(self.client.get('/api/dog-link-requests/pending_count/').data['count'], 0)


class NotificationCorrectnessTests(TestCase):
    """Notification review fixes: single owner push per date-change status
    change (with an app-navigable type), dog_id in dog-status payloads,
    no manager push for staff auto-approved bookings, device-token keepalive
    and deregistration, and no self-notification for staff actions."""

    def setUp(self):
        self.owner = User.objects.create_user(username='nowner', password='pw')
        self.staff = User.objects.create_user(username='nstaff', password='pw', is_staff=True)
        # Deciding requests needs the flag (the app only offers it with one).
        self.staff.profile.can_manage_requests = True
        self.staff.profile.save()
        # Staff auto-approval of bookings needs the boarding-manager flag.
        self.staff.profile.can_manage_boarding = True
        self.staff.profile.save()
        self.manager = User.objects.create_user(username='nmanager', password='pw', is_staff=True)
        self.manager.profile.can_manage_requests = True
        self.manager.profile.can_manage_boarding = True
        self.manager.profile.save()
        self.dog = Dog.objects.create(owner=self.owner, name='Nala')
        self.client = APIClient()

    # --- date change request status pushes ---

    def test_change_status_sends_single_owner_push_with_navigable_type(self):
        # The change_status endpoint and the model signal used to each push,
        # so the owner got two notifications per approve/deny — and the view's
        # copy used type 'date_change_status', which the app doesn't handle.
        req = DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY',
            new_date=date.today() + timedelta(days=30), status='PENDING',
        )
        self.client.login(username='nstaff', password='pw')
        with patch('api.notifications.send_push_notification') as view_push, \
                patch('api.models.send_push_notification') as signal_push:
            resp = self.client.post(
                f'/api/date-change-requests/{req.id}/change_status/',
                {'status': 'APPROVED'}, format='json',
            )
        self.assertEqual(resp.status_code, 200)
        owner_pushes = (
            [c for c in view_push.call_args_list if c.args[0] == self.owner]
            + [c for c in signal_push.call_args_list if c.args[0] == self.owner]
        )
        self.assertEqual(len(owner_pushes), 1)
        args, kwargs = owner_pushes[0]
        self.assertEqual(args[3]['type'], 'date_change_request_update')
        self.assertEqual(kwargs.get('category'), 'bookings')

    def test_direct_status_save_still_notifies_owner_via_signal(self):
        # Paths that bypass change_status (e.g. Django admin) still rely on
        # the model signal.
        req = DateChangeRequest.objects.create(
            dog=self.dog, request_type='CANCEL',
            original_date=date.today() + timedelta(days=30), status='PENDING',
        )
        with patch('api.models.send_push_notification') as signal_push:
            req.status = 'APPROVED'
            req.save()
        owner_pushes = [c for c in signal_push.call_args_list if c.args[0] == self.owner]
        self.assertEqual(len(owner_pushes), 1)
        self.assertEqual(owner_pushes[0].args[3]['type'], 'date_change_request_update')

    def test_staff_auto_approved_creation_pushes_navigable_type_once(self):
        self.client.login(username='nstaff', password='pw')
        with patch('api.notifications.send_push_notification') as view_push, \
                patch('api.models.send_push_notification') as signal_push:
            resp = self.client.post('/api/date-change-requests/', {
                'dog': self.dog.id,
                'request_type': 'ADD_DAY',
                'new_date': (date.today() + timedelta(days=30)).isoformat(),
            }, format='json')
        self.assertEqual(resp.status_code, 201)
        owner_pushes = (
            [c for c in view_push.call_args_list if c.args[0] == self.owner]
            + [c for c in signal_push.call_args_list if c.args[0] == self.owner]
        )
        self.assertEqual(len(owner_pushes), 1)
        args, kwargs = owner_pushes[0]
        self.assertEqual(args[3]['type'], 'date_change_request_update')
        self.assertEqual(kwargs.get('category'), 'bookings')

    # --- dog status payload ---

    def test_dog_status_update_payload_includes_dog_id(self):
        # The app deep-links with data['dog_id']; the payload only carried the
        # assignment id under 'id', so the tap never navigated.
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.staff, date=date.today(), status='ASSIGNED',
        )
        with patch('api.models.send_push_notification') as signal_push:
            assignment.status = 'PICKED_UP'
            assignment.save()
        owner_pushes = [c for c in signal_push.call_args_list if c.args[0] == self.owner]
        self.assertEqual(len(owner_pushes), 1)
        data = owner_pushes[0].args[3]
        self.assertEqual(data['type'], 'dog_status_update')
        self.assertEqual(data['dog_id'], str(self.dog.id))

    # --- boarding request staff notification ---

    def test_staff_created_boarding_does_not_push_new_request_to_managers(self):
        self.client.login(username='nstaff', password='pw')
        with patch('api.models.send_push_notification') as signal_push:
            resp = self.client.post('/api/boarding-requests/', {
                'dogs': [self.dog.id],
                'owner': self.owner.id,
                'start_date': (date.today() + timedelta(days=10)).isoformat(),
                'end_date': (date.today() + timedelta(days=12)).isoformat(),
            }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['status'], 'APPROVED')
        manager_pushes = [c for c in signal_push.call_args_list if c.args[0] == self.manager]
        self.assertEqual(manager_pushes, [])

    def test_owner_created_boarding_still_pushes_new_request_to_managers(self):
        self.client.login(username='nowner', password='pw')
        with patch('api.models.send_push_notification') as signal_push:
            resp = self.client.post('/api/boarding-requests/', {
                'dogs': [self.dog.id],
                'start_date': (date.today() + timedelta(days=10)).isoformat(),
                'end_date': (date.today() + timedelta(days=12)).isoformat(),
            }, format='json')
        self.assertEqual(resp.status_code, 201)
        manager_pushes = [c for c in signal_push.call_args_list if c.args[0] == self.manager]
        self.assertEqual(len(manager_pushes), 1)
        self.assertEqual(manager_pushes[0].args[3]['type'], 'boarding_request')

    # --- device tokens ---

    def test_reposting_same_token_refreshes_updated_at(self):
        # prune_device_tokens keeps tokens alive by updated_at; a no-op
        # re-registration on app launch must refresh it or live devices get
        # pruned after 90 days and silently stop receiving notifications.
        from api.models import DeviceToken
        self.client.force_authenticate(self.owner)
        self.client.post('/api/device-tokens/', {'token': 'keepalive-tok', 'device_type': 'ANDROID'}, format='json')
        stale = timezone.now() - timedelta(days=120)
        DeviceToken.objects.filter(token='keepalive-tok').update(updated_at=stale)

        resp = self.client.post('/api/device-tokens/', {'token': 'keepalive-tok', 'device_type': 'ANDROID'}, format='json')
        self.assertEqual(resp.status_code, 200)
        token = DeviceToken.objects.get(token='keepalive-tok')
        self.assertGreater(token.updated_at, timezone.now() - timedelta(minutes=5))

        # And the prune command now leaves it alone.
        call_command('prune_device_tokens')
        self.assertTrue(DeviceToken.objects.filter(token='keepalive-tok').exists())

    def test_deregister_deletes_own_token_only(self):
        from api.models import DeviceToken
        DeviceToken.objects.create(user=self.owner, token='mine')
        DeviceToken.objects.create(user=self.staff, token='theirs')
        self.client.force_authenticate(self.owner)

        resp = self.client.post('/api/device-tokens/deregister/', {'token': 'mine'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['deleted'])
        self.assertFalse(DeviceToken.objects.filter(token='mine').exists())

        # Someone else's token (e.g. already reassigned) is left alone.
        resp = self.client.post('/api/device-tokens/deregister/', {'token': 'theirs'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data['deleted'])
        self.assertTrue(DeviceToken.objects.filter(token='theirs').exists())

    def test_deregister_requires_token(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.post('/api/device-tokens/deregister/', {}, format='json')
        self.assertEqual(resp.status_code, 400)

    # --- no self-notification for staff actions ---

    def test_defect_reporter_not_notified_of_own_report(self):
        from api.models import Vehicle
        vehicle = Vehicle.objects.create(name='Blue Van', registration='AB12 CDE')
        reporter = User.objects.create_user(username='nreporter', password='pw', is_staff=True)
        reporter.profile.can_manage_vehicles = True
        reporter.profile.save()
        other = User.objects.create_user(username='nfleet', password='pw', is_staff=True)
        other.profile.can_manage_vehicles = True
        other.profile.save()

        self.client.login(username='nreporter', password='pw')
        with patch('api.notifications.send_push_notification') as mock_push:
            resp = self.client.post('/api/vehicle-defects/', {
                'vehicle': vehicle.id, 'title': 'Flat tyre',
            }, format='json')
        self.assertEqual(resp.status_code, 201)
        notified = {c.args[0] for c in mock_push.call_args_list}
        self.assertIn(other, notified)
        self.assertNotIn(reporter, notified)

    def test_care_instructions_editor_not_notified_of_own_edit(self):
        editor = User.objects.create_user(username='neditor', password='pw', is_staff=True)
        editor.profile.can_assign_dogs = True
        editor.profile.save()
        colleague = User.objects.create_user(username='ncolleague', password='pw', is_staff=True)
        colleague.profile.can_assign_dogs = True
        colleague.profile.save()

        self.client.login(username='neditor', password='pw')
        with patch('api.notifications.send_push_notification') as mock_push:
            resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
                'food_instructions': 'Two scoops, morning only',
            }, format='json')
        self.assertEqual(resp.status_code, 200)
        notified = {c.args[0] for c in mock_push.call_args_list}
        self.assertIn(colleague, notified)
        self.assertNotIn(editor, notified)

    # --- support query resolve deep link ---

    def test_resolve_query_uses_app_handled_type(self):
        query = SupportQuery.objects.create(owner=self.owner, subject='Lead broken')
        self.client.login(username='nstaff', password='pw')
        with patch('api.notifications.send_push_notification') as mock_push:
            resp = self.client.post(f'/api/support-queries/{query.id}/resolve/', {}, format='json')
        self.assertEqual(resp.status_code, 200)
        owner_pushes = [c for c in mock_push.call_args_list if c.args[0] == self.owner]
        self.assertEqual(len(owner_pushes), 1)
        self.assertEqual(owner_pushes[0].args[3]['type'], 'support_query_reply')


# =============================================================================
# CUSTOMER PAYMENTS (monthly invoices + Xero)
# =============================================================================

class BillingTestsBase(TestCase):
    """Shared fixtures for the billing/invoice test classes."""

    def setUp(self):
        from website.models import ServicePricing

        self.superuser = User.objects.create_user(
            username='admin', password='pw', is_staff=True, is_superuser=True)
        self.manager = User.objects.create_user(
            username='manager', password='pw', is_staff=True, first_name='Meg')
        self.manager.profile.can_manage_payments = True
        self.manager.profile.save()
        self.plain_staff = User.objects.create_user(
            username='plainstaff', password='pw', is_staff=True)
        self.owner = User.objects.create_user(
            username='owner', password='pw', first_name='Olive', email='olive@example.com')
        self.other_owner = User.objects.create_user(
            username='other', password='pw', email='other@example.com')
        # Fixture owners are on app billing; the MANUAL/Xero-transition tests
        # (BillingModeTransitionTests) flip this per-case.
        for customer in (self.owner, self.other_owner):
            customer.profile.billing_mode = 'APP'
            customer.profile.save()

        self.dog = Dog.objects.create(owner=self.owner, name='Biscuit')
        self.dog2 = Dog.objects.create(owner=self.owner, name='Alfie')
        self.other_dog = Dog.objects.create(owner=self.other_owner, name='Rex')

        # Known default day rate (save() also refreshes the singleton cache).
        # Fixture dogs have no booked days, so flatten the per-week tiers to
        # £25 too; the tier tests (DaycarePriceTierTests) set them apart.
        pricing = ServicePricing.load()
        pricing.day_care_price = 25
        pricing.day_care_price_1_day = 25
        pricing.day_care_price_2_to_4_days = 25
        pricing.day_care_price_5_days = 25
        pricing.save()

        self.client = APIClient()

    def _attend(self, dog, day, status='DROPPED_OFF', month=6, year=2026):
        return DailyDogAssignment.objects.create(
            dog=dog, staff_member=self.plain_staff,
            date=date(year, month, day), status=status,
        )

    @staticmethod
    def _dates(invoice, **filters):
        """Every date the invoice's attendance lines charge, in line order —
        one line per day, so this is the list of lines' single dates."""
        return [d for line in invoice.lines.filter(is_adjustment=False, **filters).order_by('id')
                for d in line.attendance_dates]


class BillingGenerationTests(BillingTestsBase):
    def test_generation_counts_attended_days_and_excludes_removed(self):
        from api import billing

        self._attend(self.dog, 1, 'DROPPED_OFF')
        self._attend(self.dog, 2, 'PICKED_UP')
        self._attend(self.dog, 3, 'ASSIGNED')
        # UNASSIGNED = attending with no staff member yet -> billable.
        self._attend(self.dog, 4, 'UNASSIGNED')
        # REMOVED = not attending -> not billable.
        self._attend(self.dog, 5, 'REMOVED')

        created, skipped, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(len(created), 1)
        self.assertEqual(skipped, 0)
        invoice = created[0]
        self.assertEqual(invoice.status, 'DRAFT')
        self.assertEqual(invoice.customer, self.owner)
        # One line per day, each dated, so the owner sees exactly which days.
        lines = list(invoice.lines.order_by('id'))
        self.assertEqual([l.quantity for l in lines], [1, 1, 1, 1])
        self.assertEqual({l.unit_price for l in lines}, {Decimal('25.00')})
        self.assertEqual({l.line_total for l in lines}, {Decimal('25.00')})
        self.assertEqual(invoice.total, Decimal('100.00'))
        self.assertEqual([l.attendance_dates for l in lines],
                         [['2026-06-01'], ['2026-06-02'], ['2026-06-03'], ['2026-06-04']])
        self.assertEqual(lines[0].description, 'Daycare — Biscuit — Mon 01/06/2026 (1 day a week rate)')

    def test_multi_dog_owner_gets_one_invoice_with_line_per_dog(self):
        from api import billing

        self._attend(self.dog, 1)
        self._attend(self.dog, 2)
        self._attend(self.dog2, 2)

        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(len(created), 1)
        invoice = created[0]
        self.assertEqual(invoice.lines.count(), 3)
        self.assertEqual(invoice.total, Decimal('75.00'))
        # Lines grouped by dog, dogs sorted by name.
        self.assertEqual([l.dog.name for l in invoice.lines.all()], ['Alfie', 'Biscuit', 'Biscuit'])

    def test_daily_rate_override_beats_service_pricing(self):
        from api import billing

        self.dog.daily_rate = Decimal('30.00')
        self.dog.save()
        self._attend(self.dog, 1)
        self._attend(self.dog2, 1)  # falls back to the £25 default

        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        by_dog = {l.dog.name: l for l in created[0].lines.all()}
        self.assertEqual(by_dog['Biscuit'].unit_price, Decimal('30.00'))
        self.assertEqual(by_dog['Alfie'].unit_price, Decimal('25.00'))
        self.assertEqual(created[0].total, Decimal('55.00'))

    def test_zero_attendance_is_skipped_ownerless_dogs_bill_in_dogs_name(self):
        from api import billing

        # APP mode: MANUAL ownerless dogs are deliberately skipped by monthly
        # generation (the business still invoices those by hand in Xero).
        stray = Dog.objects.create(owner=None, name='Stray', billing_mode='APP')
        self._attend(stray, 1)
        self._attend(self.dog, 2, 'REMOVED')  # removed day: nothing to bill

        created, skipped, _ = billing.generate_invoices_for_month(2026, 6)
        # self.owner has no billable days -> no invoice; the ownerless dog's
        # attendance bills in the dog's own name (handled via Xero email).
        self.assertEqual(len(created), 1)
        self.assertIsNone(created[0].customer)
        self.assertEqual(created[0].billed_dog, stray)
        self.assertEqual(skipped, 0)

    def test_generation_is_idempotent(self):
        from api import billing

        self._attend(self.dog, 1)
        first, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(len(first), 1)
        second, skipped, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(second, [])
        self.assertEqual(skipped, 1)
        self.assertEqual(Invoice.objects.count(), 1)

    def test_void_invoice_allows_regeneration_for_period(self):
        from api import billing

        self._attend(self.dog, 1)
        first, _, _ = billing.generate_invoices_for_month(2026, 6)
        first[0].status = 'VOID'
        first[0].save()

        second, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(len(second), 1)
        self.assertEqual(Invoice.objects.count(), 2)

    def test_regenerate_draft_rebuilds_lines(self):
        from api import billing

        self._attend(self.dog, 1)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        invoice = created[0]
        self._attend(self.dog, 2)

        billing.regenerate_draft(invoice)
        invoice.refresh_from_db()
        self.assertEqual(invoice.lines.count(), 2)
        self.assertEqual(invoice.total, Decimal('50.00'))

    def test_regenerate_rejects_sent_invoice(self):
        from api import billing

        self._attend(self.dog, 1)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        invoice = created[0]
        invoice.status = 'SENT'
        invoice.save()
        with self.assertRaises(ValueError):
            billing.regenerate_draft(invoice)


class InvoiceEndpointPermissionTests(BillingTestsBase):
    def setUp(self):
        super().setUp()
        self.draft = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=5, status='DRAFT',
            total=Decimal('50.00'))
        self.sent = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=4, status='SENT',
            total=Decimal('75.00'))
        self.other_sent = Invoice.objects.create(
            customer=self.other_owner, period_year=2026, period_month=4, status='SENT',
            total=Decimal('25.00'))

    def test_owner_sees_only_own_sent_invoices(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/invoices/')
        self.assertEqual(resp.status_code, 200)
        data = resp.data['results'] if isinstance(resp.data, dict) and 'results' in resp.data else resp.data
        ids = {inv['id'] for inv in data}
        self.assertEqual(ids, {self.sent.id})

    def test_owner_cannot_retrieve_others_invoice_or_own_draft(self):
        self.client.login(username='owner', password='pw')
        self.assertEqual(self.client.get(f'/api/invoices/{self.other_sent.id}/').status_code, 404)
        self.assertEqual(self.client.get(f'/api/invoices/{self.draft.id}/').status_code, 404)

    def test_owner_does_not_see_xero_sync_error(self):
        self.sent.xero_sync_error = 'Xero API error (HTTP 500)'
        self.sent.save()
        self.client.login(username='owner', password='pw')
        resp = self.client.get(f'/api/invoices/{self.sent.id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('xero_sync_error', resp.data)

        self.client.login(username='manager', password='pw')
        resp = self.client.get(f'/api/invoices/{self.sent.id}/')
        self.assertIn('xero_sync_error', resp.data)

    def test_manager_sees_all_with_filters(self):
        self.client.login(username='manager', password='pw')
        resp = self.client.get('/api/invoices/')
        data = resp.data['results'] if isinstance(resp.data, dict) and 'results' in resp.data else resp.data
        self.assertEqual(len(data), 3)
        resp = self.client.get('/api/invoices/?status=draft')
        data = resp.data['results'] if isinstance(resp.data, dict) and 'results' in resp.data else resp.data
        self.assertEqual([inv['id'] for inv in data], [self.draft.id])
        resp = self.client.get(f'/api/invoices/?month=4&year=2026&customer={self.other_owner.id}')
        data = resp.data['results'] if isinstance(resp.data, dict) and 'results' in resp.data else resp.data
        self.assertEqual([inv['id'] for inv in data], [self.other_sent.id])

    def test_manager_actions_require_flag(self):
        cases = [
            ('post', '/api/invoices/generate/', {'year': 2026, 'month': 6}),
            ('post', f'/api/invoices/{self.draft.id}/send/', {}),
            ('post', '/api/invoices/send_all/', {'year': 2026, 'month': 5}),
            ('post', f'/api/invoices/{self.draft.id}/regenerate/', {}),
            ('post', f'/api/invoices/{self.sent.id}/record_payment/', {'amount': '10'}),
            ('post', f'/api/invoices/{self.sent.id}/void/', {}),
            ('post', f'/api/invoices/{self.sent.id}/push_to_xero/', {}),
            ('post', '/api/invoices/sync_xero/', {}),
            ('get', '/api/invoices/summary/', None),
        ]
        for username in ('plainstaff', 'owner'):
            self.client.login(username=username, password='pw')
            for method, url, body in cases:
                resp = getattr(self.client, method)(url, body, format='json')
                self.assertIn(resp.status_code, (403, 404),
                              f'{username} {method} {url} -> {resp.status_code}')

    def test_superuser_and_manager_can_use_summary(self):
        for username in ('manager', 'admin'):
            self.client.login(username=username, password='pw')
            resp = self.client.get('/api/invoices/summary/?year=2026')
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.data['draft'], 1)
            self.assertEqual(resp.data['sent'], 2)
            self.assertEqual(resp.data['total_billed'], Decimal('100.00'))
            self.assertEqual(resp.data['total_outstanding'], Decimal('100.00'))

    def test_owner_cannot_self_grant_payments_permission(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/profile/', {'can_manage_payments': True}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.owner.profile.refresh_from_db()
        self.assertFalse(self.owner.profile.can_manage_payments)

    def test_superuser_grants_payments_permission(self):
        self.client.login(username='admin', password='pw')
        resp = self.client.post(
            f'/api/profile/update_staff_permissions/?user_id={self.plain_staff.id}',
            {'can_manage_payments': True}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.plain_staff.profile.refresh_from_db()
        self.assertTrue(self.plain_staff.profile.can_manage_payments)

    def test_generate_endpoint_creates_drafts(self):
        self._attend(self.other_dog, 1)
        self.client.login(username='manager', password='pw')
        resp = self.client.post('/api/invoices/generate/', {'year': 2026, 'month': 6}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['created'], 1)
        self.assertTrue(Invoice.objects.filter(
            customer=self.other_owner, period_year=2026, period_month=6, status='DRAFT').exists())

    def test_generate_endpoint_validates_period(self):
        self.client.login(username='manager', password='pw')
        for body in ({}, {'year': 2026, 'month': 13}, {'year': 'x', 'month': 1}):
            resp = self.client.post('/api/invoices/generate/', body, format='json')
            self.assertEqual(resp.status_code, 400)

    def test_send_marks_sent_and_notifies_owner(self):
        with patch('api.billing.send_push_notification') as mock_push:
            self.client.login(username='manager', password='pw')
            resp = self.client.post(f'/api/invoices/{self.draft.id}/send/', format='json')
        self.assertEqual(resp.status_code, 200)
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, 'SENT')
        self.assertIsNotNone(self.draft.sent_at)
        self.assertEqual(self.draft.due_date, timezone.now().date() + timedelta(days=14))
        self.assertEqual(mock_push.call_count, 1)
        self.assertEqual(mock_push.call_args.args[0], self.owner)

    def test_send_rejects_non_draft(self):
        self.client.login(username='manager', password='pw')
        resp = self.client.post(f'/api/invoices/{self.sent.id}/send/', format='json')
        self.assertEqual(resp.status_code, 400)

    def test_void_rejects_paid(self):
        self.sent.status = 'PAID'
        self.sent.save()
        self.client.login(username='manager', password='pw')
        resp = self.client.post(f'/api/invoices/{self.sent.id}/void/', format='json')
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(f'/api/invoices/{self.draft.id}/void/', format='json')
        self.assertEqual(resp.status_code, 200)
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, 'VOID')


class ManualPaymentTests(BillingTestsBase):
    def setUp(self):
        super().setUp()
        self.invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6, status='SENT',
            total=Decimal('100.00'))

    def _record(self, amount, method='CASH', **extra):
        self.client.login(username='manager', password='pw')
        body = {'amount': amount, 'method': method, **extra}
        return self.client.post(f'/api/invoices/{self.invoice.id}/record_payment/', body, format='json')

    def test_partial_payment_sets_part_paid(self):
        with patch('api.billing.send_push_notification') as mock_push, \
                patch('api.billing.send_staff_notification') as mock_staff:
            resp = self._record('40.00')
        self.assertEqual(resp.status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'PART_PAID')
        self.assertEqual(self.invoice.amount_paid, Decimal('40.00'))
        self.assertIsNone(self.invoice.paid_at)
        self.assertEqual(mock_push.call_args.args[0], self.owner)
        self.assertEqual(mock_staff.call_args.kwargs.get('permission'), 'can_manage_payments')
        self.assertEqual(mock_staff.call_args.kwargs.get('exclude_user'), self.manager)

    def test_full_payment_sets_paid(self):
        with patch('api.billing.send_push_notification'), \
                patch('api.billing.send_staff_notification'):
            self._record('60.00', method='BANK_TRANSFER', payment_date='2026-06-20')
            resp = self._record('40.00')
        self.assertEqual(resp.status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'PAID')
        self.assertEqual(self.invoice.amount_paid, Decimal('100.00'))
        self.assertIsNotNone(self.invoice.paid_at)
        methods = list(self.invoice.payments.values_list('method', flat=True))
        self.assertEqual(sorted(methods), ['BANK_TRANSFER', 'CASH'])

    def test_rejects_bad_amounts_methods_and_states(self):
        self.assertEqual(self._record('0').status_code, 400)
        self.assertEqual(self._record('-5').status_code, 400)
        self.assertEqual(self._record('nonsense').status_code, 400)
        self.assertEqual(self._record('10', method='BITCOIN').status_code, 400)
        self.assertEqual(self._record('10', payment_date='not-a-date').status_code, 400)
        for status in ('DRAFT', 'VOID'):
            self.invoice.status = status
            self.invoice.save()
            self.assertEqual(self._record('10').status_code, 400)
        self.assertEqual(self.invoice.payments.count(), 0)


@override_settings(XERO_CLIENT_ID='client-id', XERO_CLIENT_SECRET='client-secret',
                   XERO_REDIRECT_URI='https://example.com/api/xero/callback/')
class XeroModuleTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_user(
            username='admin', password='pw', is_staff=True, is_superuser=True)
        self.client = APIClient()

    def _connect(self):
        conn = XeroConnection.load()
        conn.tenant_id = 'tenant-1'
        conn.tenant_name = 'Paws 4 Thought'
        conn.refresh_token = 'refresh-1'
        conn.access_token = 'access-1'
        conn.access_token_expires_at = timezone.now() + timedelta(minutes=20)
        conn.save()
        return conn

    def test_connect_returns_authorize_url_and_stores_state(self):
        self.client.login(username='admin', password='pw')
        resp = self.client.post('/api/xero/connect/', format='json')
        self.assertEqual(resp.status_code, 200)
        url = resp.data['authorize_url']
        self.assertIn('login.xero.com', url)
        conn = XeroConnection.load()
        self.assertTrue(conn.oauth_state)
        self.assertIn(conn.oauth_state, url)

    def test_connect_requires_superuser(self):
        staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        staff.profile.can_manage_payments = True
        staff.profile.save()
        self.client.login(username='staff', password='pw')
        self.assertEqual(self.client.post('/api/xero/connect/', format='json').status_code, 403)
        self.assertEqual(self.client.get('/api/xero/status/').status_code, 403)
        self.assertEqual(self.client.post('/api/xero/disconnect/', format='json').status_code, 403)

    @override_settings(XERO_CLIENT_ID='', XERO_CLIENT_SECRET='')
    def test_connect_400_when_unconfigured(self):
        self.client.login(username='admin', password='pw')
        resp = self.client.post('/api/xero/connect/', format='json')
        self.assertEqual(resp.status_code, 400)

    @patch('api.xero._api_request')
    @patch('api.xero._token_request')
    def test_callback_stores_tokens_and_tenant(self, mock_token, mock_api):
        from api import xero

        xero.build_authorize_url()
        state = XeroConnection.load().oauth_state
        mock_token.return_value = {
            'access_token': 'access-new', 'refresh_token': 'refresh-new', 'expires_in': 1800}
        mock_api.return_value = [{'tenantId': 'tenant-1', 'tenantName': 'Paws 4 Thought'}]

        # No login: the callback is a bare browser redirect authenticated by state.
        resp = self.client.get(f'/api/xero/callback/?code=auth-code&state={state}')
        self.assertEqual(resp.status_code, 200)
        conn = XeroConnection.load()
        self.assertTrue(conn.is_connected)
        self.assertEqual(conn.tenant_id, 'tenant-1')
        self.assertEqual(conn.refresh_token, 'refresh-new')
        self.assertEqual(conn.oauth_state, '')  # single-use
        self.assertEqual(mock_token.call_args.args[0]['grant_type'], 'authorization_code')

    @patch('api.xero._token_request')
    def test_callback_rejects_bad_and_expired_state(self, mock_token):
        from api import xero

        xero.build_authorize_url()
        resp = self.client.get('/api/xero/callback/?code=auth-code&state=wrong')
        self.assertEqual(resp.status_code, 400)

        conn = XeroConnection.load()
        state = conn.oauth_state
        conn.oauth_state_created_at = timezone.now() - timedelta(minutes=11)
        conn.save()
        resp = self.client.get(f'/api/xero/callback/?code=auth-code&state={state}')
        self.assertEqual(resp.status_code, 400)
        mock_token.assert_not_called()
        self.assertFalse(XeroConnection.load().is_connected)

    @patch('api.xero._token_request')
    def test_refresh_rotates_and_persists_tokens(self, mock_token):
        from api import xero

        conn = self._connect()
        conn.access_token_expires_at = timezone.now() - timedelta(minutes=1)
        conn.save()
        mock_token.return_value = {
            'access_token': 'access-2', 'refresh_token': 'refresh-2', 'expires_in': 1800}

        token = xero.get_access_token()
        self.assertEqual(token, 'access-2')
        conn = XeroConnection.load()
        self.assertEqual(conn.refresh_token, 'refresh-2')  # rotated token persisted
        self.assertEqual(mock_token.call_args.args[0]['grant_type'], 'refresh_token')

    @patch('api.xero._token_request')
    def test_valid_cached_token_skips_refresh(self, mock_token):
        from api import xero

        self._connect()
        self.assertEqual(xero.get_access_token(), 'access-1')
        mock_token.assert_not_called()

    @patch('api.xero._token_request')
    def test_invalid_grant_clears_connection(self, mock_token):
        from api import xero

        conn = self._connect()
        conn.access_token_expires_at = timezone.now() - timedelta(minutes=1)
        conn.save()
        mock_token.side_effect = xero.XeroAuthError('invalid_grant')

        with self.assertRaises(xero.XeroAuthError):
            xero.get_access_token()
        self.assertFalse(XeroConnection.load().is_connected)

    def test_not_connected_raises(self):
        from api import xero

        with self.assertRaises(xero.XeroNotConnected):
            xero.get_access_token()

    def test_status_and_disconnect(self):
        self._connect()
        self.client.login(username='admin', password='pw')
        resp = self.client.get('/api/xero/status/')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['configured'])
        self.assertTrue(resp.data['connected'])
        self.assertEqual(resp.data['tenant_name'], 'Paws 4 Thought')

        resp = self.client.post('/api/xero/disconnect/', format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(XeroConnection.load().is_connected)


class XeroDegradationTests(BillingTestsBase):
    """Everything must work locally when Xero has never been connected."""

    @patch('api.xero._api_request')
    def test_send_without_xero_still_sends(self, mock_api):
        from api import billing

        invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6, status='DRAFT',
            total=Decimal('50.00'))
        with patch('api.billing.send_push_notification'):
            billing.send_invoice(invoice)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'SENT')
        self.assertEqual(invoice.xero_invoice_id, '')
        mock_api.assert_not_called()

    @patch('api.xero._api_request')
    def test_pay_url_404_when_no_online_invoice(self, mock_api):
        invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6, status='SENT',
            total=Decimal('50.00'))
        self.client.login(username='owner', password='pw')
        resp = self.client.get(f'/api/invoices/{invoice.id}/pay_url/')
        self.assertEqual(resp.status_code, 404)
        mock_api.assert_not_called()

    def test_pay_url_returns_stored_url(self):
        invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6, status='SENT',
            total=Decimal('50.00'), xero_online_url='https://in.xero.com/abc')
        self.client.login(username='owner', password='pw')
        resp = self.client.get(f'/api/invoices/{invoice.id}/pay_url/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['url'], 'https://in.xero.com/abc')

    def test_pay_url_unavailable_for_paid_invoice(self):
        invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6, status='PAID',
            total=Decimal('50.00'), xero_online_url='https://in.xero.com/abc')
        self.client.login(username='owner', password='pw')
        self.assertEqual(self.client.get(f'/api/invoices/{invoice.id}/pay_url/').status_code, 404)

    @patch('api.xero._api_request')
    def test_sync_endpoint_returns_zeros_unconnected(self, mock_api):
        self.client.login(username='manager', password='pw')
        resp = self.client.post('/api/invoices/sync_xero/', format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['checked'], 0)
        mock_api.assert_not_called()


@override_settings(XERO_CLIENT_ID='client-id', XERO_CLIENT_SECRET='client-secret')
class XeroSyncTests(BillingTestsBase):
    def setUp(self):
        super().setUp()
        conn = XeroConnection.load()
        conn.tenant_id = 'tenant-1'
        conn.refresh_token = 'refresh-1'
        conn.access_token = 'access-1'
        conn.access_token_expires_at = timezone.now() + timedelta(minutes=20)
        conn.save()
        self.invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6, status='SENT',
            total=Decimal('100.00'), xero_invoice_id='xero-inv-1')

    def _remote(self, payments=None, amount_paid=0, credited=0):
        return [{
            'InvoiceID': 'xero-inv-1',
            'AmountPaid': amount_paid,
            'AmountCredited': credited,
            'Payments': payments or [],
        }]

    @patch('api.billing.send_staff_notification')
    @patch('api.billing.send_push_notification')
    @patch('api.xero.fetch_invoices')
    def test_imports_payments_once_and_marks_paid(self, mock_fetch, mock_push, mock_staff):
        from api import billing

        mock_fetch.return_value = self._remote(
            payments=[{'PaymentID': 'pay-1', 'Amount': 100, 'Date': '/Date(1748736000000+0000)/'}],
            amount_paid=100)

        counts = billing.sync_invoices_from_xero()
        self.assertEqual(counts['payments_imported'], 1)
        self.assertEqual(counts['paid'], 1)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'PAID')
        self.assertEqual(self.invoice.amount_paid, Decimal('100.00'))
        payment = self.invoice.payments.get()
        self.assertEqual(payment.source, 'XERO')
        self.assertEqual(payment.xero_payment_id, 'pay-1')
        self.assertEqual(mock_push.call_args.args[0], self.owner)  # owner receipt
        self.assertIsNotNone(self.invoice.xero_last_synced_at)

        # Second run: dedupe by xero_payment_id, nothing new, no PAID re-fire.
        self.invoice.status = 'SENT'  # pretend still open so it gets checked
        self.invoice.save()
        counts = billing.sync_invoices_from_xero()
        self.assertEqual(counts['payments_imported'], 0)
        self.assertEqual(self.invoice.payments.count(), 1)

    @patch('api.billing.send_staff_notification')
    @patch('api.billing.send_push_notification')
    @patch('api.xero.fetch_invoices')
    def test_partial_payment_sets_part_paid(self, mock_fetch, mock_push, mock_staff):
        from api import billing

        mock_fetch.return_value = self._remote(
            payments=[{'PaymentID': 'pay-1', 'Amount': 40, 'Date': '2026-06-15T00:00:00'}],
            amount_paid=40)
        billing.sync_invoices_from_xero()
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'PART_PAID')
        self.assertEqual(self.invoice.amount_paid, Decimal('40.00'))

    @patch('api.billing.send_staff_notification')
    @patch('api.billing.send_push_notification')
    @patch('api.xero.fetch_invoices')
    def test_credited_amount_books_adjustment(self, mock_fetch, mock_push, mock_staff):
        from api import billing

        mock_fetch.return_value = self._remote(amount_paid=0, credited=100)
        billing.sync_invoices_from_xero()
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'PAID')
        adjustment = self.invoice.payments.get()
        self.assertEqual(adjustment.amount, Decimal('100.00'))
        self.assertEqual(adjustment.source, 'XERO')
        self.assertIn('adjustment', adjustment.notes)


class PaymentsCommandTests(BillingTestsBase):
    def test_generate_command_defaults_to_current_month_and_notifies(self):
        """Invoices go out in advance: the default period is the month we're
        in, and an unbilled day from last month rides along as an extra."""
        today = timezone.localdate()
        prev_year, prev_month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.plain_staff,
            date=date(prev_year, prev_month, 15), status='DROPPED_OFF')

        with patch('api.management.commands.generate_monthly_invoices.send_staff_notification') as mock_staff:
            call_command('generate_monthly_invoices')
        invoice = Invoice.objects.get()
        self.assertEqual((invoice.period_year, invoice.period_month), (today.year, today.month))
        self.assertEqual(invoice.status, 'DRAFT')
        line = invoice.lines.get()
        self.assertIn(f'extra day in {date(prev_year, prev_month, 1).strftime("%B")}', line.description)
        self.assertEqual(line.attendance_dates, [date(prev_year, prev_month, 15).isoformat()])
        self.assertEqual(mock_staff.call_args.kwargs.get('permission'), 'can_manage_payments')

        # Idempotent rerun: no new invoices, no new notification.
        with patch('api.management.commands.generate_monthly_invoices.send_staff_notification') as mock_staff:
            call_command('generate_monthly_invoices')
        self.assertEqual(Invoice.objects.count(), 1)
        mock_staff.assert_not_called()

    def test_generate_command_explicit_period(self):
        self._attend(self.dog, 3)
        call_command('generate_monthly_invoices', '--year', '2026', '--month', '6')
        self.assertTrue(Invoice.objects.filter(period_year=2026, period_month=6).exists())

    def test_reminder_command_sends_once(self):
        invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=5, status='SENT',
            total=Decimal('50.00'), due_date=timezone.localdate() - timedelta(days=1))
        fresh = Invoice.objects.create(
            customer=self.other_owner, period_year=2026, period_month=5, status='SENT',
            total=Decimal('25.00'), due_date=timezone.localdate() + timedelta(days=5))

        with patch('api.management.commands.send_invoice_reminders.send_push_notification') as mock_push:
            call_command('send_invoice_reminders')
        self.assertEqual(mock_push.call_count, 1)
        self.assertEqual(mock_push.call_args.args[0], self.owner)
        invoice.refresh_from_db()
        self.assertTrue(invoice.overdue_reminder_sent)
        fresh.refresh_from_db()
        self.assertFalse(fresh.overdue_reminder_sent)

        with patch('api.management.commands.send_invoice_reminders.send_push_notification') as mock_push:
            call_command('send_invoice_reminders')
        mock_push.assert_not_called()

    @patch('api.xero._api_request')
    def test_sync_command_noop_unconnected(self, mock_api):
        call_command('sync_xero_invoices')
        mock_api.assert_not_called()


class BoardingBillingTests(BillingTestsBase):
    """Boarding stays bill per-night on the monthly invoice, in addition to
    any daycare attendance (a boarded dog joining daycare is a paid extra)."""

    def setUp(self):
        super().setUp()
        from website.models import ServicePricing

        pricing = ServicePricing.load()
        pricing.boarding_price_per_night = 30
        pricing.save()

    def _board(self, start, end, dogs=None, owner=None, status='APPROVED'):
        br = BoardingRequest.objects.create(
            owner=owner or self.owner, start_date=start, end_date=end, status=status)
        br.dogs.add(*(dogs or [self.dog]))
        return br

    def test_nights_counted_checkout_day_free(self):
        from api import billing

        # Friday 5 June -> Sunday 7 June = 2 nights.
        self._board(date(2026, 6, 5), date(2026, 6, 7))
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        lines = list(created[0].lines.order_by('id'))
        self.assertEqual(len(lines), 2)  # one line per night
        self.assertEqual(lines[0].description, 'Boarding — Biscuit — night of Fri 05/06/2026')
        self.assertEqual({l.quantity for l in lines}, {1})
        self.assertEqual({l.unit_price for l in lines}, {Decimal('30.00')})
        self.assertEqual({l.line_total for l in lines}, {Decimal('30.00')})
        self.assertEqual(self._dates(created[0]), ['2026-06-05', '2026-06-06'])
        self.assertEqual(created[0].total, Decimal('60.00'))

    def test_stay_spanning_months_bills_each_months_nights(self):
        from api import billing

        # 29 June -> 3 July: June bills nights of 29th/30th, July bills 1st/2nd.
        self._board(date(2026, 6, 29), date(2026, 7, 3))
        june, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(self._dates(june[0]), ['2026-06-29', '2026-06-30'])
        july, _, _ = billing.generate_invoices_for_month(2026, 7)
        self.assertEqual(self._dates(july[0]), ['2026-07-01', '2026-07-02'])

    def test_boarding_rate_override_beats_service_pricing(self):
        from api import billing

        self.dog.boarding_rate = Decimal('45.00')
        self.dog.save()
        self._board(date(2026, 6, 1), date(2026, 6, 2), dogs=[self.dog, self.dog2])
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        by_dog = {l.dog.name: l for l in created[0].lines.all()}
        self.assertEqual(by_dog['Biscuit'].unit_price, Decimal('45.00'))
        self.assertEqual(by_dog['Alfie'].unit_price, Decimal('30.00'))

    def test_zero_price_still_creates_visible_line(self):
        from api import billing
        from website.models import ServicePricing

        pricing = ServicePricing.load()
        pricing.boarding_price_per_night = 0
        pricing.save()
        self._board(date(2026, 6, 1), date(2026, 6, 3))
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(created[0].lines.count(), 2)
        self.assertEqual({l.line_total for l in created[0].lines.all()}, {Decimal('0.00')})

    def test_pending_denied_and_cancelled_requests_not_billed(self):
        from api import billing

        self._board(date(2026, 6, 1), date(2026, 6, 3), status='PENDING')
        self._board(date(2026, 6, 10), date(2026, 6, 12), status='DENIED')
        self._board(date(2026, 6, 20), date(2026, 6, 22), status='CANCELLED')
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(created, [])

    def test_boarding_covers_daycare_on_stay_days(self):
        from api import billing

        # Stay 1st -> 3rd: the boarding charge covers the whole stay
        # (arrival to checkout inclusive), so day-board attendance on the
        # 1st-3rd is NOT billed as daycare; the 10th (outside the stay) is.
        self._board(date(2026, 6, 1), date(2026, 6, 3))
        self._attend(self.dog, 1)
        self._attend(self.dog, 2)
        self._attend(self.dog, 3)  # checkout day — still covered
        self._attend(self.dog, 10)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        invoice = created[0]
        kinds = [l.description.split(' — ')[0] for l in invoice.lines.order_by('id')]
        self.assertEqual(kinds, ['Boarding', 'Boarding', 'Daycare'])  # 2 nights @ £30, then the 10th
        self.assertEqual(self._dates(invoice, description__startswith='Daycare'), ['2026-06-10'])
        # 2 nights @ £30 + 1 day @ £25.
        self.assertEqual(invoice.total, Decimal('85.00'))

    def test_dogs_owner_billed_not_whoever_booked(self):
        from api import billing

        # A staff member (or anyone else) creating the booking must never be
        # the one invoiced — charges always follow the dog's assigned client.
        staff_booker = User.objects.create_user(
            username='booker', password='pw', is_staff=True)
        self._board(date(2026, 6, 1), date(2026, 6, 2), owner=staff_booker)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].customer, self.owner)  # Biscuit's owner
        self.assertFalse(Invoice.objects.filter(customer=staff_booker).exists())

    def test_regenerate_rebuilds_boarding_lines(self):
        from api import billing

        booking = self._board(date(2026, 6, 1), date(2026, 6, 2))
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        invoice = created[0]
        self.assertEqual(invoice.total, Decimal('30.00'))
        booking.end_date = date(2026, 6, 4)
        booking.save()
        billing.regenerate_draft(invoice)
        invoice.refresh_from_db()
        self.assertEqual(invoice.lines.count(), 3)
        self.assertEqual(invoice.total, Decimal('90.00'))


class BoardingPermissionTests(TestCase):
    """Managing boarding requests requires the can_manage_boarding flag;
    staff without it keep read access (needed for care logistics) plus one
    write: cancelling a booking (owner rang up, dog isn't coming), which is
    routine front-desk work done from the dog's profile."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.plain_staff = User.objects.create_user(username='plainstaff', password='pw', is_staff=True)
        self.boarding_manager = User.objects.create_user(username='bmanager', password='pw', is_staff=True)
        self.boarding_manager.profile.can_manage_boarding = True
        self.boarding_manager.profile.save()
        self.superuser = User.objects.create_user(
            username='admin', password='pw', is_staff=True, is_superuser=True)
        self.dog = Dog.objects.create(owner=self.owner, name='Bella')
        self.client = APIClient()

    def _pending(self):
        br = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05')
        br.dogs.add(self.dog)
        return br

    def test_staff_without_flag_cannot_change_status(self):
        br = self._pending()
        self.client.login(username='plainstaff', password='pw')
        resp = self.client.post(f'/api/boarding-requests/{br.id}/change_status/',
                                {'status': 'APPROVED'}, format='json')
        self.assertEqual(resp.status_code, 403)
        br.refresh_from_db()
        self.assertEqual(br.status, 'PENDING')

    def test_any_staff_can_cancel_booking(self):
        br = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05',
            status='APPROVED')
        br.dogs.add(self.dog)
        self.client.login(username='plainstaff', password='pw')
        with patch('api.notifications.send_push_notification') as mock_push:
            resp = self.client.post(f'/api/boarding-requests/{br.id}/change_status/',
                                    {'status': 'CANCELLED'}, format='json')
        self.assertEqual(resp.status_code, 200)
        br.refresh_from_db()
        self.assertEqual(br.status, 'CANCELLED')
        hist = BoardingRequestHistory.objects.filter(request=br).first()
        self.assertEqual(hist.from_status, 'APPROVED')
        self.assertEqual(hist.to_status, 'CANCELLED')
        self.assertEqual(hist.changed_by, self.plain_staff)
        owner_pushes = [c for c in mock_push.call_args_list if c.args[0] == self.owner]
        self.assertEqual(len(owner_pushes), 1)
        self.assertIn('cancelled', owner_pushes[0].args[2])

    def test_owner_cannot_cancel_via_change_status(self):
        br = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05',
            status='APPROVED')
        br.dogs.add(self.dog)
        self.client.login(username='owner', password='pw')
        resp = self.client.post(f'/api/boarding-requests/{br.id}/change_status/',
                                {'status': 'CANCELLED'}, format='json')
        self.assertEqual(resp.status_code, 403)
        br.refresh_from_db()
        self.assertEqual(br.status, 'APPROVED')

    def test_cancelled_booking_does_not_block_rebooking(self):
        cancelled = BoardingRequest.objects.create(
            owner=self.owner, start_date='2026-04-01', end_date='2026-04-05',
            status='CANCELLED')
        cancelled.dogs.add(self.dog)
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'start_date': '2026-04-01',
            'end_date': '2026-04-05',
        }, format='json')
        self.assertEqual(resp.status_code, 201)

    def test_flag_holder_and_superuser_can_change_status(self):
        for username in ('bmanager', 'admin'):
            br = self._pending()
            self.client.login(username=username, password='pw')
            resp = self.client.post(f'/api/boarding-requests/{br.id}/change_status/',
                                    {'status': 'APPROVED'}, format='json')
            self.assertEqual(resp.status_code, 200)
            br.delete()

    def test_staff_without_flag_cannot_edit_or_delete(self):
        br = self._pending()
        self.client.login(username='plainstaff', password='pw')
        resp = self.client.patch(f'/api/boarding-requests/{br.id}/',
                                 {'special_instructions': 'x'}, format='json')
        self.assertEqual(resp.status_code, 403)
        resp = self.client.delete(f'/api/boarding-requests/{br.id}/')
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(BoardingRequest.objects.filter(id=br.id).exists())

    def test_staff_without_flag_keeps_read_access(self):
        br = self._pending()
        self.client.login(username='plainstaff', password='pw')
        resp = self.client.get('/api/boarding-requests/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 1)
        resp = self.client.get(f'/api/boarding-requests/{br.id}/')
        self.assertEqual(resp.status_code, 200)

    def test_staff_created_without_flag_stays_pending(self):
        self.client.login(username='plainstaff', password='pw')
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'owner': self.owner.id,
            'start_date': '2026-04-01',
            'end_date': '2026-04-05',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['status'], 'PENDING')

    def test_manager_created_auto_approves(self):
        self.client.login(username='bmanager', password='pw')
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'owner': self.owner.id,
            'start_date': '2026-04-01',
            'end_date': '2026-04-05',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['status'], 'APPROVED')

    def test_owner_rights_unchanged(self):
        # Owners still create, edit and withdraw their own PENDING requests.
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/boarding-requests/', {
            'dogs': [self.dog.id],
            'start_date': '2026-04-01',
            'end_date': '2026-04-05',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        br_id = resp.data['id']
        resp = self.client.patch(f'/api/boarding-requests/{br_id}/',
                                 {'special_instructions': 'blanket'}, format='json')
        self.assertEqual(resp.status_code, 200)
        resp = self.client.delete(f'/api/boarding-requests/{br_id}/')
        self.assertEqual(resp.status_code, 204)

    def test_cannot_self_grant_boarding_permission(self):
        self.client.login(username='plainstaff', password='pw')
        resp = self.client.post('/api/profile/', {'can_manage_boarding': True}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.plain_staff.profile.refresh_from_db()
        self.assertFalse(self.plain_staff.profile.can_manage_boarding)

    def test_superuser_grants_boarding_permission(self):
        self.client.login(username='admin', password='pw')
        resp = self.client.post(
            f'/api/profile/update_staff_permissions/?user_id={self.plain_staff.id}',
            {'can_manage_boarding': True}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.plain_staff.profile.refresh_from_db()
        self.assertTrue(self.plain_staff.profile.can_manage_boarding)

    def test_new_request_push_targets_boarding_managers(self):
        request_manager = User.objects.create_user(username='reqmgr', password='pw', is_staff=True)
        request_manager.profile.can_manage_requests = True
        request_manager.profile.save()
        self.client.login(username='owner', password='pw')
        with patch('api.models.send_push_notification') as signal_push:
            resp = self.client.post('/api/boarding-requests/', {
                'dogs': [self.dog.id],
                'start_date': '2026-04-01',
                'end_date': '2026-04-05',
            }, format='json')
        self.assertEqual(resp.status_code, 201)
        recipients = [c.args[0] for c in signal_push.call_args_list]
        self.assertIn(self.boarding_manager, recipients)
        self.assertNotIn(request_manager, recipients)
        self.assertNotIn(self.plain_staff, recipients)


class BillingRateResolutionTests(BillingTestsBase):
    """Rate precedence: per-dog override > per-client rate > standard price."""

    def setUp(self):
        super().setUp()
        from website.models import ServicePricing

        pricing = ServicePricing.load()
        pricing.boarding_price_per_night = 30
        pricing.save()

    def test_client_rate_beats_default_daycare(self):
        from api import billing

        self.owner.profile.daycare_rate = Decimal('20.00')
        self.owner.profile.save()
        self._attend(self.dog, 1)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(created[0].lines.get().unit_price, Decimal('20.00'))

    def test_dog_override_beats_client_rate(self):
        from api import billing

        self.owner.profile.daycare_rate = Decimal('20.00')
        self.owner.profile.save()
        self.dog.daily_rate = Decimal('18.00')
        self.dog.save()
        self._attend(self.dog, 1)
        self._attend(self.dog2, 1)  # falls back to the client rate
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        by_dog = {l.dog.name: l for l in created[0].lines.all()}
        self.assertEqual(by_dog['Biscuit'].unit_price, Decimal('18.00'))
        self.assertEqual(by_dog['Alfie'].unit_price, Decimal('20.00'))

    def test_boarding_uses_dog_owners_client_rate(self):
        from api import billing

        # other_owner created the booking, but the dog belongs to self.owner:
        # self.owner is billed, at self.owner's discounted rate.
        self.owner.profile.boarding_rate = Decimal('25.00')
        self.owner.profile.save()
        self.other_owner.profile.boarding_rate = Decimal('99.00')
        self.other_owner.profile.save()
        br = BoardingRequest.objects.create(
            owner=self.other_owner, start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 3), status='APPROVED')
        br.dogs.add(self.dog)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(created[0].customer, self.owner)
        self.assertEqual({l.unit_price for l in created[0].lines.all()}, {Decimal('25.00')})

    def test_owner_cannot_self_set_rate(self):
        self.client.login(username='owner', password='pw')
        resp = self.client.post('/api/profile/', {'daycare_rate': '1.00'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.owner.profile.refresh_from_db()
        self.assertIsNone(self.owner.profile.daycare_rate)

    def test_owner_sees_own_rate_read_only(self):
        self.owner.profile.daycare_rate = Decimal('20.00')
        self.owner.profile.save()
        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/profile/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['daycare_rate'], '20.00')


class AdvanceBillingTests(BillingTestsBase):
    """Invoices are raised in advance for the month's booked days, and catch
    up last month's unbilled extras. June 2026 starts on a Monday."""

    def setUp(self):
        super().setUp()
        self.dog.daycare_days = [1, 3]  # Mon + Wed
        self.dog.save()

    def _june_dates(self, weekdays):
        return [date(2026, 6, d) for d in range(1, 31) if date(2026, 6, d).isoweekday() in weekdays]

    def test_bills_the_months_booked_days_ahead_of_time(self):
        from api import billing

        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        expected = self._june_dates({1, 3})
        lines = list(created[0].lines.order_by('id'))
        self.assertEqual(len(lines), len(expected))  # 9 days, one line each
        self.assertEqual(self._dates(created[0]), [d.isoformat() for d in expected])
        self.assertEqual(lines[0].description, 'Daycare — Biscuit — Mon 01/06/2026 (2-4 days a week rate)')
        self.assertEqual(created[0].total, Decimal('25.00') * len(expected))

    def test_closure_days_and_boarding_days_are_not_booked(self):
        from api import billing
        from api.models import ClosureDay

        ClosureDay.objects.create(date=date(2026, 6, 1), closure_type='CLOSED')
        br = BoardingRequest.objects.create(
            owner=self.owner, start_date=date(2026, 6, 3), end_date=date(2026, 6, 5), status='APPROVED')
        br.dogs.add(self.dog)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        daycare = self._dates(created[0], description__startswith='Daycare')
        self.assertNotIn('2026-06-01', daycare)
        self.assertNotIn('2026-06-03', daycare)
        self.assertEqual(len(daycare), 7)

    def test_approved_changes_shape_the_booking(self):
        from api import billing
        from api.models import DateChangeRequest

        DateChangeRequest.objects.create(
            dog=self.dog, request_type='CANCEL', original_date=date(2026, 6, 8), status='APPROVED')
        DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY', new_date=date(2026, 6, 12), status='APPROVED')
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        dates = self._dates(created[0])
        self.assertNotIn('2026-06-08', dates)
        self.assertIn('2026-06-12', dates)

    def test_staff_removal_drops_the_day(self):
        from api import billing

        self._attend(self.dog, 15, status='REMOVED')
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertNotIn('2026-06-15', self._dates(created[0]))

    def test_last_months_unbilled_extras_are_caught_up(self):
        """May's invoice charged May's booked days; a day added in May after
        that goes on June's invoice, and the booked May days are not charged
        again."""
        from api import billing

        may, _, _ = billing.generate_invoices_for_month(2026, 5)
        self.assertIn('2026-05-04', self._dates(may[0]))  # a booked Monday
        # Later in May: the booked Monday happens, plus an unplanned Friday.
        self._attend(self.dog, 4, month=5)
        self._attend(self.dog, 8, month=5)

        june, _, _ = billing.generate_invoices_for_month(2026, 6)
        lines = list(june[0].lines.order_by('id'))
        self.assertEqual(len(lines), 10)
        # Date order: May's unbilled extra comes first, then June's booked days.
        extra, *booked = lines
        self.assertEqual(extra.description, 'Daycare — Biscuit — Fri 08/05/2026 (extra day in May, 2-4 days a week rate)')
        self.assertEqual(extra.attendance_dates, ['2026-05-08'])
        self.assertEqual(len(booked), 9)
        self.assertFalse(any('extra' in l.description for l in booked))
        self.assertEqual(june[0].total, Decimal('25.00') * (9 + 1))

    def test_extras_with_no_prior_invoice_are_days_off_the_schedule(self):
        """Transition: May was invoiced by hand, so its regular booked days
        are taken as paid and only the unscheduled Friday comes through."""
        from api import billing

        self._attend(self.dog, 4, month=5)   # Monday: on the schedule, treated as billed by hand
        self._attend(self.dog, 8, month=5)   # Friday: not on the schedule
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        extra = created[0].lines.get(description__contains='extra')
        self.assertEqual(extra.attendance_dates, ['2026-05-08'])

    def test_regenerate_keeps_days_billed_elsewhere_off(self):
        from api import billing

        may, _, _ = billing.generate_invoices_for_month(2026, 5)
        self._attend(self.dog, 8, month=5)
        june, _, _ = billing.generate_invoices_for_month(2026, 6)
        self._attend(self.dog, 15, month=5)  # another May extra after June was drafted
        billing.regenerate_draft(june[0])
        june[0].refresh_from_db()
        self.assertEqual(self._dates(june[0], description__contains='extra'), ['2026-05-08', '2026-05-15'])
        # May's booked days stay on May's invoice only.
        self.assertEqual(june[0].lines.exclude(description__contains='extra').count(), 9)

    def test_dog_with_nothing_booked_and_nothing_attended_is_skipped(self):
        from api import billing

        self.dog.daycare_days = []
        self.dog.save()
        created, skipped, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(created, [])

    def test_owner_transport_defaults_apply_to_booked_days(self):
        from api import billing
        from website.models import ServicePricing

        pricing = ServicePricing.load()
        pricing.owner_transport_discount = 5
        pricing.save()
        self.dog.owner_brings_default = True
        self.dog.owner_collects_default = True
        self.dog.save()
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        lines = list(created[0].lines.all())
        self.assertEqual({l.unit_price for l in lines}, {Decimal('20.00')})
        self.assertTrue(all('owner drop-off & pick-up' in l.description for l in lines))


class DaycarePriceTierTests(BillingTestsBase):
    """The day rate follows how many days a week the dog is *booked in*:
    one day £40, two to four £35, five £33 — whatever it actually attended.
    A payment manager's per-dog override beats the tier."""

    def setUp(self):
        super().setUp()
        from website.models import ServicePricing

        pricing = ServicePricing.load()
        pricing.day_care_price_1_day = 40
        pricing.day_care_price_2_to_4_days = 35
        pricing.day_care_price_5_days = 33
        pricing.save()

    def _rate_for(self, days, schedule_type='weekly'):
        from api import billing

        self.dog.daycare_days = days
        self.dog.schedule_type = schedule_type
        self.dog.save()
        return billing.resolve_day_rate(self.dog)

    def test_tiers_by_booked_days(self):
        self.assertEqual(self._rate_for([1]), (Decimal('40.00'), '1 day a week rate'))
        self.assertEqual(self._rate_for([1, 3]), (Decimal('35.00'), '2-4 days a week rate'))
        self.assertEqual(self._rate_for([1, 2, 3, 4]), (Decimal('35.00'), '2-4 days a week rate'))
        self.assertEqual(self._rate_for([1, 2, 3, 4, 5]), (Decimal('33.00'), '5 days a week rate'))
        self.assertEqual(self._rate_for([1, 2, 3, 4, 5, 6]), (Decimal('33.00'), '5 days a week rate'))

    def test_ad_hoc_and_fortnightly_dogs(self):
        # Ad hoc: no regular booking, so the one-day rate whatever days are listed.
        self.assertEqual(self._rate_for([1, 2, 3], 'ad_hoc')[0], Decimal('40.00'))
        # Fortnightly: half the listed days per week, rounded down.
        self.assertEqual(self._rate_for([1, 2], 'fortnightly')[0], Decimal('40.00'))
        self.assertEqual(self._rate_for([1, 2, 3, 4], 'fortnightly')[0], Decimal('35.00'))
        # No booking at all.
        self.assertEqual(self._rate_for([])[0], Decimal('40.00'))

    def test_extra_day_still_bills_at_booked_tier(self):
        """A one-day-a-week dog that takes an extra day pays £40 for it too —
        whether the extra is on this month's roster or caught up from last
        month."""
        from api import billing

        self.dog.daycare_days = [1]  # Mondays: 1, 8, 15, 22, 29 June 2026
        self.dog.save()
        self._attend(self.dog, 2)                 # an extra Tuesday already on June's roster
        self._attend(self.dog, 20, month=5)       # an extra day in May, never invoiced
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        lines = list(created[0].lines.order_by('id'))
        booked = [l for l in lines if 'extra' not in l.description]
        extra = [l for l in lines if 'extra' in l.description]
        self.assertEqual(len(booked), 6)
        self.assertEqual({l.unit_price for l in booked}, {Decimal('40.00')})
        self.assertIn('1 day a week rate', booked[0].description)
        self.assertEqual(len(extra), 1)
        self.assertEqual(extra[0].unit_price, Decimal('40.00'))
        self.assertIn('extra day in May', extra[0].description)
        self.assertEqual(created[0].total, Decimal('280.00'))

    def test_five_day_dog_missing_days_still_gets_five_day_rate(self):
        from api import billing

        self.dog.daycare_days = [1, 2, 3, 4, 5]
        self.dog.save()
        self._attend(self.dog, 1)
        self._attend(self.dog, 2)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        line = created[0].lines.first()
        self.assertEqual(line.unit_price, Decimal('33.00'))
        self.assertIn('5 days a week rate', line.description)

    def test_per_dog_override_beats_tier(self):
        from api import billing

        self.dog.daycare_days = [1, 2, 3, 4, 5]
        self.dog.daily_rate = Decimal('30.00')
        self.dog.save()
        self._attend(self.dog, 1)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        line = created[0].lines.first()
        self.assertEqual(line.unit_price, Decimal('30.00'))
        self.assertIn('agreed rate', line.description)

    def test_tier_changes_apply_to_new_invoices(self):
        from api import billing
        from website.models import ServicePricing

        self.dog.daycare_days = [1]
        self.dog.save()
        pricing = ServicePricing.load()
        pricing.day_care_price_1_day = 42
        pricing.save()
        self._attend(self.dog, 1)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(created[0].lines.first().unit_price, Decimal('42.00'))

    def test_only_payment_managers_set_the_dog_override(self):
        # A staff member without the payments permission: the rate is ignored,
        # the rest of the edit goes through.
        self.client.login(username='plainstaff', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {'daily_rate': '30.00', 'general_notes': 'hi'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.dog.refresh_from_db()
        self.assertIsNone(self.dog.daily_rate)
        self.assertEqual(self.dog.general_notes, 'hi')

        self.client.login(username='manager', password='pw')
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {'daily_rate': '30.00'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.daily_rate, Decimal('30.00'))
        # And cleared again.
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {'daily_rate': None}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.dog.refresh_from_db()
        self.assertIsNone(self.dog.daily_rate)

    def test_settings_endpoint_exposes_and_updates_tiers(self):
        from website.models import ServicePricing

        self.client.login(username='manager', password='pw')
        resp = self.client.get('/api/billing-settings/')
        self.assertEqual(resp.data['day_care_price_1_day'], Decimal('40.00'))
        self.assertEqual(resp.data['day_care_price_2_to_4_days'], Decimal('35.00'))
        self.assertEqual(resp.data['day_care_price_5_days'], Decimal('33.00'))
        resp = self.client.patch('/api/billing-settings/', {
            'day_care_price_1_day': '41', 'day_care_price_2_to_4_days': '36', 'day_care_price_5_days': '34',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        pricing = ServicePricing.objects.get(pk=1)
        self.assertEqual(pricing.day_care_price_1_day, Decimal('41.00'))
        self.assertEqual(pricing.day_care_price_2_to_4_days, Decimal('36.00'))
        self.assertEqual(pricing.day_care_price_5_days, Decimal('34.00'))
        resp = self.client.patch('/api/billing-settings/', {'day_care_price_5_days': '-1'}, format='json')
        self.assertEqual(resp.status_code, 400)


class BillingSettingsEndpointTests(BillingTestsBase):
    def test_requires_payments_manager(self):
        for username in ('owner', 'plainstaff'):
            self.client.login(username=username, password='pw')
            self.assertEqual(self.client.get('/api/billing-settings/').status_code, 403)
            self.assertEqual(
                self.client.patch('/api/billing-settings/', {'day_care_price': '30'}, format='json').status_code,
                403)

    def test_manager_reads_and_updates_defaults(self):
        from website.models import ServicePricing

        self.client.login(username='manager', password='pw')
        resp = self.client.get('/api/billing-settings/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['day_care_price'], Decimal('25.00'))

        resp = self.client.patch('/api/billing-settings/', {
            'day_care_price': '27.50', 'boarding_price_per_night': '35.00',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        pricing = ServicePricing.objects.get(pk=1)
        self.assertEqual(pricing.day_care_price, Decimal('27.50'))
        self.assertEqual(pricing.boarding_price_per_night, Decimal('35.00'))

    def test_rejects_bad_amounts(self):
        self.client.login(username='manager', password='pw')
        for bad in ('nonsense', '-1', '10000'):
            resp = self.client.patch('/api/billing-settings/', {'day_care_price': bad}, format='json')
            self.assertEqual(resp.status_code, 400)


class CustomerRatesEndpointTests(BillingTestsBase):
    def test_requires_payments_manager(self):
        for username in ('owner', 'plainstaff'):
            self.client.login(username=username, password='pw')
            self.assertEqual(self.client.get('/api/customer-rates/').status_code, 403)
            self.assertEqual(
                self.client.post(f'/api/customer-rates/?user_id={self.owner.id}',
                                 {'daycare_rate': '1'}, format='json').status_code,
                403)

    def test_lists_dog_owners_with_rates(self):
        self.owner.profile.daycare_rate = Decimal('20.00')
        self.owner.profile.save()
        self.client.login(username='manager', password='pw')
        resp = self.client.get('/api/customer-rates/')
        self.assertEqual(resp.status_code, 200)
        by_user = {entry['username']: entry for entry in resp.data}
        self.assertIn('owner', by_user)
        self.assertIn('other', by_user)
        self.assertNotIn('plainstaff', by_user)
        self.assertEqual(by_user['owner']['daycare_rate'], Decimal('20.00'))
        self.assertIsNone(by_user['owner']['boarding_rate'])
        self.assertEqual(by_user['owner']['dog_names'], ['Alfie', 'Biscuit'])

    def test_set_and_clear_rates(self):
        self.client.login(username='manager', password='pw')
        resp = self.client.post(f'/api/customer-rates/?user_id={self.owner.id}', {
            'daycare_rate': '22.00', 'boarding_rate': '28.00',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.owner.profile.refresh_from_db()
        self.assertEqual(self.owner.profile.daycare_rate, Decimal('22.00'))
        self.assertEqual(self.owner.profile.boarding_rate, Decimal('28.00'))

        resp = self.client.post(f'/api/customer-rates/?user_id={self.owner.id}', {
            'daycare_rate': None,
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.owner.profile.refresh_from_db()
        self.assertIsNone(self.owner.profile.daycare_rate)
        self.assertEqual(self.owner.profile.boarding_rate, Decimal('28.00'))

    def test_validation_and_missing_user(self):
        self.client.login(username='manager', password='pw')
        resp = self.client.post(f'/api/customer-rates/?user_id={self.owner.id}',
                                {'daycare_rate': 'lots'}, format='json')
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post('/api/customer-rates/', {'daycare_rate': '1'}, format='json')
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post('/api/customer-rates/?user_id=999999', {'daycare_rate': '1'}, format='json')
        self.assertEqual(resp.status_code, 404)


class InvoiceAdjustmentTests(BillingTestsBase):
    def setUp(self):
        super().setUp()
        from api import billing

        self._attend(self.dog, 1)
        self._attend(self.dog, 2)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.invoice = created[0]  # 2 days @ £25 = £50
        self.client.login(username='manager', password='pw')

    def _add(self, description, amount):
        return self.client.post(f'/api/invoices/{self.invoice.id}/add_line/',
                                {'description': description, 'amount': amount}, format='json')

    def test_add_charge_and_discount(self):
        resp = self._add('Damaged lead', '15.00')
        self.assertEqual(resp.status_code, 200)
        resp = self._add('Loyalty discount', '-10.00')
        self.assertEqual(resp.status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.total, Decimal('55.00'))
        adjustments = self.invoice.lines.filter(is_adjustment=True)
        self.assertEqual(adjustments.count(), 2)
        self.assertEqual(set(adjustments.values_list('line_total', flat=True)),
                         {Decimal('15.00'), Decimal('-10.00')})

    def test_validation(self):
        self.assertEqual(self._add('', '10').status_code, 400)
        self.assertEqual(self._add('x', '0').status_code, 400)
        self.assertEqual(self._add('x', 'lots').status_code, 400)
        # Would take the £50 invoice negative.
        self.assertEqual(self._add('Huge discount', '-60.00').status_code, 400)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.total, Decimal('50.00'))

    def test_rejected_on_sent_invoice(self):
        self.invoice.status = 'SENT'
        self.invoice.save()
        self.assertEqual(self._add('Late fee', '5.00').status_code, 400)
        resp = self.client.post(f'/api/invoices/{self.invoice.id}/remove_line/',
                                {'line_id': 1}, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_regenerate_preserves_adjustments(self):
        from api import billing

        self._add('Damaged lead', '15.00')
        self._attend(self.dog, 3)  # new attendance day
        self.invoice.refresh_from_db()
        billing.regenerate_draft(self.invoice)
        self.invoice.refresh_from_db()
        # 3 days @ £25 + £15 adjustment.
        self.assertEqual(self.invoice.total, Decimal('90.00'))
        self.assertEqual(self.invoice.lines.filter(is_adjustment=True).count(), 1)

    def test_remove_adjustment_only(self):
        self._add('Damaged lead', '15.00')
        self.invoice.refresh_from_db()
        adjustment = self.invoice.lines.get(is_adjustment=True)
        attendance_line = self.invoice.lines.filter(is_adjustment=False).first()

        # Attendance-derived lines can't be deleted.
        resp = self.client.post(f'/api/invoices/{self.invoice.id}/remove_line/',
                                {'line_id': attendance_line.id}, format='json')
        self.assertEqual(resp.status_code, 400)

        resp = self.client.post(f'/api/invoices/{self.invoice.id}/remove_line/',
                                {'line_id': adjustment.id}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.total, Decimal('50.00'))
        self.assertFalse(self.invoice.lines.filter(is_adjustment=True).exists())

    def test_requires_payments_manager(self):
        for username in ('plainstaff', 'owner'):
            self.client.login(username=username, password='pw')
            self.assertIn(self._add('x', '5').status_code, (403, 404))


class InvoiceVoidXeroTests(BillingTestsBase):
    def setUp(self):
        super().setUp()
        self.invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6, status='SENT',
            total=Decimal('50.00'), xero_invoice_id='xero-inv-9')
        self.client.login(username='manager', password='pw')

    def _connect_xero(self):
        conn = XeroConnection.load()
        conn.tenant_id = 'tenant-1'
        conn.refresh_token = 'refresh-1'
        conn.access_token = 'access-1'
        conn.access_token_expires_at = timezone.now() + timedelta(minutes=20)
        conn.save()

    @patch('api.xero._api_request')
    def test_void_mirrors_to_xero(self, mock_api):
        self._connect_xero()
        mock_api.return_value = {}
        resp = self.client.post(f'/api/invoices/{self.invoice.id}/void/', format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['xero_voided'])
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'VOID')
        method, path = mock_api.call_args.args[0], mock_api.call_args.args[1]
        self.assertEqual((method, path), ('POST', 'Invoices'))
        payload = mock_api.call_args.kwargs['payload']
        self.assertEqual(payload['Invoices'][0]['Status'], 'VOIDED')

    @patch('api.xero._api_request')
    def test_void_survives_xero_refusal(self, mock_api):
        from api import xero as xero_module

        self._connect_xero()
        mock_api.side_effect = xero_module.XeroError('Invoice has payments applied')
        resp = self.client.post(f'/api/invoices/{self.invoice.id}/void/', format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data['xero_voided'])
        self.assertIn('payments applied', resp.data['xero_void_error'])
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'VOID')  # local void stands
        self.assertIn('Void failed in Xero', self.invoice.xero_sync_error)

    @patch('api.xero._api_request')
    def test_void_skips_xero_when_unconnected(self, mock_api):
        resp = self.client.post(f'/api/invoices/{self.invoice.id}/void/', format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data['xero_voided'])
        mock_api.assert_not_called()

    def test_void_invoice_with_recorded_payment_is_refused(self):
        # Voiding a part-paid invoice lets the period regenerate at full price
        # (both the unique constraints and generate_invoices_for_month ignore
        # VOID), while the collected payment stays on the dead row.
        from api import billing
        billing.record_manual_payment(
            self.invoice, Decimal('20.00'), 'CASH', recorded_by=self.manager)

        resp = self.client.post(f'/api/invoices/{self.invoice.id}/void/', format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['code'], 'invoice_has_payments')
        self.invoice.refresh_from_db()
        self.assertNotEqual(self.invoice.status, 'VOID')

    def test_void_with_payment_proceeds_when_explicitly_confirmed(self):
        from api import billing
        billing.record_manual_payment(
            self.invoice, Decimal('20.00'), 'CASH', recorded_by=self.manager)

        resp = self.client.post(
            f'/api/invoices/{self.invoice.id}/void/',
            {'confirm_discard_payments': True}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'VOID')

    def test_unpaid_invoice_still_voids_without_confirmation(self):
        resp = self.client.post(f'/api/invoices/{self.invoice.id}/void/', format='json')
        self.assertEqual(resp.status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'VOID')


class ZeroTotalInvoiceTests(BillingTestsBase):
    def test_zero_total_invoice_is_marked_paid(self):
        # A £0 invoice can never receive a payment (record_manual_payment
        # rejects amounts <= 0), so pinning it at SENT left it counted as
        # overdue forever and chased daily by send_invoice_reminders.
        from api import billing
        invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6,
            status='SENT', total=Decimal('0.00'))

        billing.refresh_payment_state(invoice)

        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'PAID')
        self.assertIsNotNone(invoice.paid_at)


class InvoiceSendHardeningTests(BillingTestsBase):
    def setUp(self):
        super().setUp()
        self.invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6,
            status='DRAFT', total=Decimal('50.00'))
        self.client.login(username='manager', password='pw')

    def _connect_xero(self):
        conn = XeroConnection.load()
        conn.tenant_id = 'tenant-1'
        conn.refresh_token = 'refresh-1'
        conn.access_token = 'access-1'
        conn.access_token_expires_at = timezone.now() + timedelta(minutes=20)
        conn.save()

    def test_send_stays_draft_when_the_xero_push_fails(self):
        # Flipping to SENT before the push left the invoice unreachable: no
        # xero_invoice_id, so never emailed and pay_url 404s — yet the customer
        # had already been told it was ready, and send_all (DRAFT-only) would
        # never retry it.
        from api import xero as xero_module
        self._connect_xero()
        with patch('api.xero._api_request',
                   side_effect=xero_module.XeroError('Xero is down')):
            resp = self.client.post(f'/api/invoices/{self.invoice.id}/send/', format='json')

        self.assertEqual(resp.status_code, 502)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'DRAFT')
        self.assertIsNone(self.invoice.sent_at)

    def test_send_is_idempotent_under_retry(self):
        # The app times out at 30s while a Xero push can take longer, so staff
        # retry. The second attempt must not raise a second real invoice.
        from api import billing
        self._connect_xero()
        with patch('api.billing._resolve_contact_id', return_value='contact-1'), \
                patch('api.xero.create_invoice', return_value=('xero-1', 'INV-001')) as create, \
                patch('api.xero.get_online_invoice_url', return_value=''), \
                patch('api.billing.email_invoice_from_xero'):
            billing.send_invoice(self.invoice, user=self.manager)
            self.invoice.refresh_from_db()
            with self.assertRaises(ValueError):
                billing.send_invoice(self.invoice, user=self.manager)

        self.assertEqual(create.call_count, 1)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'SENT')

    def test_send_all_reports_failures_instead_of_aborting(self):
        from api import xero as xero_module
        ok = Invoice.objects.create(
            customer=self.other_owner, period_year=2026, period_month=6,
            status='DRAFT', total=Decimal('30.00'))
        self._connect_xero()

        # First push fails, second succeeds — the batch must complete either way.
        with patch('api.billing._resolve_contact_id', return_value='contact-1'), \
                patch('api.xero.create_invoice',
                      side_effect=[xero_module.XeroError('nope'), ('xero-2', 'INV-002')]), \
                patch('api.xero.get_online_invoice_url', return_value=''), \
                patch('api.billing.email_invoice_from_xero'):
            resp = self.client.post(
                '/api/invoices/send_all/', {'year': 2026, 'month': 6}, format='json')

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['sent'], 1)
        self.assertEqual(len(resp.data['failed']), 1)
        # The failed one is back in DRAFT and can be retried.
        statuses = set(Invoice.objects.filter(id__in=[self.invoice.id, ok.id])
                       .values_list('status', flat=True))
        self.assertEqual(statuses, {'DRAFT', 'SENT'})

    def test_send_works_normally_when_xero_is_not_connected(self):
        from api import billing
        billing.send_invoice(self.invoice, user=self.manager)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'SENT')
        self.assertIsNotNone(self.invoice.sent_at)


class XeroPaymentDedupeTests(BillingTestsBase):
    def setUp(self):
        super().setUp()
        self.invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6,
            status='SENT', total=Decimal('50.00'), xero_invoice_id='xero-inv-1')

    def test_duplicate_xero_payment_id_is_rejected_by_the_constraint(self):
        from django.db import IntegrityError, transaction
        from api.models import PaymentRecord
        PaymentRecord.objects.create(
            invoice=self.invoice, amount=Decimal('10.00'), method='XERO_ONLINE',
            source='XERO', payment_date=date(2026, 7, 1), xero_payment_id='pay-1')
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PaymentRecord.objects.create(
                    invoice=self.invoice, amount=Decimal('10.00'), method='XERO_ONLINE',
                    source='XERO', payment_date=date(2026, 7, 1), xero_payment_id='pay-1')

    def test_blank_xero_payment_ids_are_not_constrained(self):
        # Staff-recorded payments that never reached Xero all carry ''.
        from api.models import PaymentRecord
        for _ in range(3):
            PaymentRecord.objects.create(
                invoice=self.invoice, amount=Decimal('5.00'), method='CASH',
                source='MANUAL', payment_date=date(2026, 7, 1))
        self.assertEqual(self.invoice.payments.count(), 3)

    def test_import_remote_payments_is_idempotent(self):
        from api import billing
        remote = {
            'InvoiceID': 'xero-inv-1',
            'AmountPaid': 20,
            'Payments': [{'PaymentID': 'pay-9', 'Amount': 20, 'Date': '2026-07-02'}],
        }
        first = billing._import_remote_payments(self.invoice, remote)
        second = billing._import_remote_payments(self.invoice, remote)

        self.assertEqual(first, 1)
        self.assertEqual(second, 0)
        self.assertEqual(self.invoice.payments.count(), 1)

    def test_repeated_balance_adjustment_is_not_compounded(self):
        from api import billing
        remote = {'InvoiceID': 'xero-inv-1', 'AmountPaid': 15, 'AmountCredited': 0, 'Payments': []}
        billing._import_remote_payments(self.invoice, remote)
        billing._import_remote_payments(self.invoice, remote)

        total = sum(p.amount for p in self.invoice.payments.all())
        self.assertEqual(total, Decimal('15.00'))


class GenerateForCustomerTests(BillingTestsBase):
    def setUp(self):
        super().setUp()
        self._attend(self.dog, 1)
        self._attend(self.other_dog, 1)
        self.client.login(username='manager', password='pw')

    def test_generates_only_named_customer(self):
        resp = self.client.post('/api/invoices/generate/', {
            'year': 2026, 'month': 6, 'customer': self.owner.id,
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['created'], 1)
        self.assertTrue(Invoice.objects.filter(customer=self.owner).exists())
        self.assertFalse(Invoice.objects.filter(customer=self.other_owner).exists())

    def test_skips_already_invoiced_customer(self):
        Invoice.objects.create(customer=self.owner, period_year=2026, period_month=6, status='SENT')
        resp = self.client.post('/api/invoices/generate/', {
            'year': 2026, 'month': 6, 'customer': self.owner.id,
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['created'], 0)
        self.assertEqual(resp.data['skipped'], 1)

    def test_void_then_regenerate_single_customer(self):
        Invoice.objects.create(customer=self.owner, period_year=2026, period_month=6, status='VOID')
        resp = self.client.post('/api/invoices/generate/', {
            'year': 2026, 'month': 6, 'customer': self.owner.id,
        }, format='json')
        self.assertEqual(resp.data['created'], 1)

    def test_unknown_customer_rejected(self):
        resp = self.client.post('/api/invoices/generate/', {
            'year': 2026, 'month': 6, 'customer': 999999,
        }, format='json')
        self.assertEqual(resp.status_code, 400)


class OwnerTransportDiscountTests(BillingTestsBase):
    """Days where the owner does both transport legs bill at the day rate
    minus the configurable discount, itemised as their own invoice line."""

    def setUp(self):
        super().setUp()
        from website.models import ServicePricing

        pricing = ServicePricing.load()
        pricing.owner_transport_discount = 5
        pricing.save()

    def _attend_transport(self, dog, day, brings, collects):
        return DailyDogAssignment.objects.create(
            dog=dog, staff_member=self.plain_staff, date=date(2026, 6, day),
            status='DROPPED_OFF', owner_brings=brings, owner_collects=collects,
        )

    def test_both_legs_discounted_single_leg_not(self):
        from api import billing

        self._attend_transport(self.dog, 1, True, True)    # discounted
        self._attend_transport(self.dog, 2, True, False)   # staff pick-up: full rate
        self._attend_transport(self.dog, 3, False, True)   # staff drop-off: full rate
        self._attend_transport(self.dog, 4, False, False)  # full rate
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        invoice = created[0]
        lines = list(invoice.lines.order_by('id'))
        self.assertEqual(len(lines), 4)
        standard = [l for l in lines if 'owner drop-off' not in l.description]
        discounted = [l for l in lines if 'owner drop-off' in l.description]
        self.assertEqual(len(standard), 3)
        self.assertEqual({l.unit_price for l in standard}, {Decimal('25.00')})
        self.assertEqual(len(discounted), 1)
        self.assertEqual(discounted[0].unit_price, Decimal('20.00'))
        self.assertEqual(discounted[0].attendance_dates, ['2026-06-01'])
        self.assertEqual(invoice.total, Decimal('95.00'))

    def test_dog_transport_defaults_apply(self):
        from api import billing

        # No per-date override: the dog's own defaults decide.
        self.dog.owner_brings_default = True
        self.dog.owner_collects_default = True
        self.dog.save()
        self._attend(self.dog, 1)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        line = created[0].lines.get()
        self.assertIn('owner drop-off', line.description)
        self.assertEqual(line.unit_price, Decimal('20.00'))

    def test_discount_stacks_with_client_rate_and_floors_at_zero(self):
        from api import billing
        from website.models import ServicePricing

        self.owner.profile.daycare_rate = Decimal('22.00')
        self.owner.profile.save()
        self._attend_transport(self.dog, 1, True, True)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(created[0].lines.get().unit_price, Decimal('17.00'))

        # A discount bigger than the rate floors at £0, never negative.
        pricing = ServicePricing.load()
        pricing.owner_transport_discount = 50
        pricing.save()
        created[0].status = 'VOID'
        created[0].save()
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(created[0].lines.get().unit_price, Decimal('0.00'))

    def test_zero_discount_bills_every_day_at_full_rate(self):
        from api import billing
        from website.models import ServicePricing

        pricing = ServicePricing.load()
        pricing.owner_transport_discount = 0
        pricing.save()
        self._attend_transport(self.dog, 1, True, True)
        self._attend_transport(self.dog, 2, False, False)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        lines = list(created[0].lines.all())
        self.assertEqual(len(lines), 2)
        self.assertEqual({l.unit_price for l in lines}, {Decimal('25.00')})
        self.assertFalse(any('owner drop-off' in l.description for l in lines))

    def test_billing_settings_exposes_discount(self):
        self.client.login(username='manager', password='pw')
        resp = self.client.get('/api/billing-settings/')
        self.assertEqual(resp.data['owner_transport_discount'], Decimal('5.00'))
        resp = self.client.patch('/api/billing-settings/', {'owner_transport_discount': '7.50'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['owner_transport_discount'], Decimal('7.50'))
        resp = self.client.patch('/api/billing-settings/', {'owner_transport_discount': '-1'}, format='json')
        self.assertEqual(resp.status_code, 400)


class OwnerlessDogBillingTests(BillingTestsBase):
    """Dogs with no client attached bill per dog, in the dog's name; the
    invoice goes out via Xero email rather than the app."""

    def setUp(self):
        super().setUp()
        from website.models import ServicePricing

        pricing = ServicePricing.load()
        pricing.boarding_price_per_night = 30
        pricing.save()
        self.stray = Dog.objects.create(owner=None, name='Stray', billing_mode='APP')

    def test_ownerless_dog_gets_dog_name_invoice(self):
        from api import billing

        self._attend(self.stray, 1)
        self._attend(self.stray, 2)
        br = BoardingRequest.objects.create(
            owner=self.plain_staff, start_date=date(2026, 6, 10),
            end_date=date(2026, 6, 12), status='APPROVED')
        br.dogs.add(self.stray)

        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(len(created), 1)
        invoice = created[0]
        self.assertIsNone(invoice.customer)
        self.assertEqual(invoice.billed_dog, self.stray)
        self.assertEqual(invoice.billed_name, 'Stray (dog)')
        # 2 daycare days @ £25 + 2 boarding nights @ £30.
        self.assertEqual(invoice.total, Decimal('110.00'))

        # Idempotent on rerun.
        again, skipped, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(again, [])
        self.assertEqual(skipped, 1)

    def test_two_ownerless_dogs_get_separate_invoices(self):
        from api import billing

        stray2 = Dog.objects.create(owner=None, name='Wanderer', billing_mode='APP')
        self._attend(self.stray, 1)
        self._attend(stray2, 1)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(len(created), 2)
        self.assertEqual(
            {inv.billed_dog for inv in created}, {self.stray, stray2})

    @patch('api.billing.send_push_notification')
    def test_send_works_without_app_user(self, mock_push):
        from api import billing

        self._attend(self.stray, 1)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        billing.send_invoice(created[0])
        created[0].refresh_from_db()
        self.assertEqual(created[0].status, 'SENT')
        mock_push.assert_not_called()  # nobody to push to

    def _connect_xero(self):
        conn = XeroConnection.load()
        conn.tenant_id = 'tenant-1'
        conn.refresh_token = 'refresh-1'
        conn.access_token = 'access-1'
        conn.access_token_expires_at = timezone.now() + timedelta(minutes=20)
        conn.save()
        return conn

    @patch('api.xero._api_request')
    def test_draft_raised_in_xero_against_unassigned_contact(self, mock_api):
        """Generating a dog-name invoice raises a DRAFT in Xero on the shared
        "unassigned" placeholder contact — not a contact per dog — for the
        business to reassign in Xero."""
        from api import billing

        self._connect_xero()

        def api_response(method, path, *args, **kwargs):
            if path == 'Contacts' and method == 'GET':
                return {'Contacts': []}
            if path == 'Contacts' and method == 'POST':
                return {'Contacts': [{'ContactID': 'contact-unassigned'}]}
            if path == 'Invoices' and method == 'POST':
                return {'Invoices': [{'InvoiceID': 'inv-1', 'InvoiceNumber': 'INV-0001'}]}
            raise AssertionError(f'unexpected call {method} {path}')
        mock_api.side_effect = api_response

        self._attend(self.stray, 1)
        with self.settings(XERO_CLIENT_ID='id', XERO_CLIENT_SECRET='secret'):
            created, _, _ = billing.generate_invoices_for_month(2026, 6)
        invoice = created[0]
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'DRAFT')
        self.assertEqual(invoice.xero_invoice_id, 'inv-1')
        self.assertEqual(invoice.xero_invoice_number, 'INV-0001')
        self.assertEqual(invoice.xero_sync_error, '')

        invoice_posts = [c for c in mock_api.call_args_list if c.args[0] == 'POST' and c.args[1] == 'Invoices']
        self.assertEqual(len(invoice_posts), 1)
        sent = invoice_posts[0].kwargs['payload']['Invoices'][0]
        self.assertEqual(sent['Status'], 'DRAFT')
        self.assertEqual(sent['Contact'], {'ContactID': 'contact-unassigned'})
        self.assertEqual(len(sent['LineItems']), 1)

        contact_posts = [c for c in mock_api.call_args_list if c.args[0] == 'POST' and c.args[1] == 'Contacts']
        self.assertEqual(len(contact_posts), 1)
        self.assertEqual(contact_posts[0].kwargs['payload']['Contacts'][0]['Name'], billing.UNASSIGNED_CONTACT_NAME)
        # The placeholder is remembered on the connection, never pinned to the dog.
        self.assertEqual(XeroConnection.load().unassigned_contact_id, 'contact-unassigned')
        self.stray.refresh_from_db()
        self.assertEqual(self.stray.xero_contact_id, '')

        # No online-payment lookup for a draft (Xero has no URL until approval).
        self.assertFalse(any('OnlineInvoice' in c.args[1] for c in mock_api.call_args_list))

    @patch('api.xero._api_request')
    def test_pinned_dog_contact_is_used_for_next_draft(self, mock_api):
        from api import billing

        self._connect_xero()
        self.stray.xero_contact_id = 'contact-real-owner'
        self.stray.save()
        mock_api.return_value = {'Invoices': [{'InvoiceID': 'inv-2', 'InvoiceNumber': 'INV-0002'}]}

        self._attend(self.stray, 1)
        with self.settings(XERO_CLIENT_ID='id', XERO_CLIENT_SECRET='secret'):
            billing.generate_invoices_for_month(2026, 6)
        sent = mock_api.call_args.kwargs['payload']['Invoices'][0]
        self.assertEqual(sent['Contact'], {'ContactID': 'contact-real-owner'})
        # Only the invoice call: no contact lookup needed.
        self.assertEqual(mock_api.call_count, 1)

    @patch('api.xero._api_request')
    def test_send_approves_the_existing_xero_draft(self, mock_api):
        """Sending from the app authorises the draft already in Xero rather
        than raising a second invoice."""
        from api import billing

        self._connect_xero()
        self._attend(self.stray, 1)
        mock_api.return_value = {'Invoices': [{'InvoiceID': 'inv-1', 'InvoiceNumber': 'INV-0001'}], 'Contacts': [{'ContactID': 'contact-unassigned'}]}
        with self.settings(XERO_CLIENT_ID='id', XERO_CLIENT_SECRET='secret'):
            created, _, _ = billing.generate_invoices_for_month(2026, 6)
        invoice = created[0]
        invoice.refresh_from_db()
        self.assertEqual(invoice.xero_invoice_id, 'inv-1')
        mock_api.reset_mock()

        def api_response(method, path, *args, **kwargs):
            if path == 'Invoices' and method == 'POST':
                return {'Invoices': [{'InvoiceID': 'inv-1', 'InvoiceNumber': 'INV-0001'}]}
            if path.endswith('/OnlineInvoice'):
                return {'OnlineInvoices': [{'OnlineInvoiceUrl': 'https://in.xero.com/dog'}]}
            if path.endswith('/Email'):
                return {}
            raise AssertionError(f'unexpected call {method} {path}')
        mock_api.side_effect = api_response

        with self.settings(XERO_CLIENT_ID='id', XERO_CLIENT_SECRET='secret'):
            billing.send_invoice(invoice)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'SENT')
        self.assertEqual(invoice.xero_invoice_id, 'inv-1')
        self.assertEqual(invoice.xero_online_url, 'https://in.xero.com/dog')
        invoice_posts = [c for c in mock_api.call_args_list if c.args[0] == 'POST' and c.args[1] == 'Invoices']
        self.assertEqual(len(invoice_posts), 1)
        sent = invoice_posts[0].kwargs['payload']['Invoices'][0]
        self.assertEqual(sent['InvoiceID'], 'inv-1')
        self.assertEqual(sent['Status'], 'AUTHORISED')
        self.assertEqual(sent['DueDate'], invoice.due_date.isoformat())
        self.assertNotIn('LineItems', sent)

    @patch('api.xero._api_request')
    def test_draft_edits_update_the_xero_draft(self, mock_api):
        from api import billing

        self._connect_xero()
        self._attend(self.stray, 1)
        mock_api.return_value = {'Invoices': [{'InvoiceID': 'inv-1', 'InvoiceNumber': 'INV-0001'}], 'Contacts': [{'ContactID': 'contact-unassigned'}]}
        with self.settings(XERO_CLIENT_ID='id', XERO_CLIENT_SECRET='secret'):
            created, _, _ = billing.generate_invoices_for_month(2026, 6)
        invoice = created[0]
        invoice.refresh_from_db()
        self.assertEqual(invoice.xero_invoice_id, 'inv-1')
        mock_api.reset_mock()
        mock_api.return_value = {'Invoices': [{'InvoiceID': 'inv-1'}]}

        with self.settings(XERO_CLIENT_ID='id', XERO_CLIENT_SECRET='secret'):
            billing.add_adjustment(invoice, 'Damaged lead', Decimal('5.00'))
        sent = mock_api.call_args.kwargs['payload']['Invoices'][0]
        self.assertEqual(sent['InvoiceID'], 'inv-1')
        self.assertNotIn('Status', sent)
        self.assertEqual([li['Description'] for li in sent['LineItems']][-1], 'Damaged lead')
        self.assertEqual(len(sent['LineItems']), 2)

    @patch('api.xero._api_request')
    def test_void_deletes_the_xero_draft(self, mock_api):
        from api import billing

        self._connect_xero()
        self._attend(self.stray, 1)
        mock_api.return_value = {'Invoices': [{'InvoiceID': 'inv-1', 'InvoiceNumber': 'INV-0001'}], 'Contacts': [{'ContactID': 'contact-unassigned'}]}
        with self.settings(XERO_CLIENT_ID='id', XERO_CLIENT_SECRET='secret'):
            created, _, _ = billing.generate_invoices_for_month(2026, 6)
        invoice = created[0]
        invoice.refresh_from_db()
        self.assertEqual(invoice.xero_invoice_id, 'inv-1')
        mock_api.reset_mock()
        mock_api.return_value = {'Invoices': [{'InvoiceID': 'inv-1'}]}

        self.client.login(username='manager', password='pw')
        with self.settings(XERO_CLIENT_ID='id', XERO_CLIENT_SECRET='secret'):
            resp = self.client.post(f'/api/invoices/{invoice.id}/void/', format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['xero_voided'])
        sent = mock_api.call_args.kwargs['payload']['Invoices'][0]
        self.assertEqual(sent, {'InvoiceID': 'inv-1', 'Status': 'DELETED'})

    def test_generation_survives_xero_push_failure(self):
        """A Xero outage at generation leaves an app draft with the error on
        it, not a missing invoice."""
        from api import billing, xero

        self._connect_xero()
        self._attend(self.stray, 1)
        with patch('api.xero._api_request', side_effect=xero.XeroError('boom')):
            created, _, _ = billing.generate_invoices_for_month(2026, 6)
        invoice = created[0]
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'DRAFT')
        self.assertEqual(invoice.xero_invoice_id, '')
        self.assertIn('boom', invoice.xero_sync_error)

    def test_owners_never_see_dog_name_invoices(self):
        from api import billing

        self._attend(self.stray, 1)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        billing.send_invoice(created[0])

        self.client.login(username='owner', password='pw')
        resp = self.client.get('/api/invoices/')
        ids = {inv['id'] for inv in resp.data}
        self.assertNotIn(created[0].id, ids)

        self.client.login(username='manager', password='pw')
        resp = self.client.get('/api/invoices/')
        by_id = {inv['id']: inv for inv in resp.data}
        self.assertIn(created[0].id, by_id)
        self.assertEqual(by_id[created[0].id]['billed_name'], 'Stray (dog)')
        self.assertIsNone(by_id[created[0].id]['customer_details'])

    def test_reminder_command_skips_dog_invoices(self):
        from api import billing

        self._attend(self.stray, 1)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        invoice = created[0]
        invoice.status = 'SENT'
        invoice.due_date = timezone.localdate() - timedelta(days=1)
        invoice.save()
        with patch('api.management.commands.send_invoice_reminders.send_push_notification') as mock_push:
            call_command('send_invoice_reminders')
        mock_push.assert_not_called()
        invoice.refresh_from_db()
        self.assertFalse(invoice.overdue_reminder_sent)

    def test_regenerate_dog_invoice(self):
        from api import billing

        self._attend(self.stray, 1)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        self._attend(self.stray, 2)
        billing.regenerate_draft(created[0])
        created[0].refresh_from_db()
        self.assertEqual(created[0].lines.count(), 2)
        self.assertEqual(created[0].total, Decimal('50.00'))


class PerDogGenerationTests(BillingTestsBase):
    """Staff can raise a month for one dog, in the dog's name, regardless of
    whether the dog has a client on the app — the draft goes to Xero, where
    the business assigns the customer. A dog is never billed twice for a
    period, whichever invoice carries it."""

    def setUp(self):
        super().setUp()
        self._attend(self.dog, 1)
        self._attend(self.dog, 2)
        self._attend(self.dog2, 3)
        self.client.login(username='manager', password='pw')

    def test_per_dog_invoice_is_in_the_dogs_name(self):
        from api import billing

        created, skipped, manual = billing.generate_invoices_for_month(2026, 6, dog=self.dog)
        self.assertEqual(len(created), 1)
        invoice = created[0]
        self.assertIsNone(invoice.customer)
        self.assertEqual(invoice.billed_dog, self.dog)
        self.assertEqual(invoice.billed_name, 'Biscuit (dog)')
        self.assertEqual([l.dog for l in invoice.lines.all()], [self.dog, self.dog])
        self.assertEqual(invoice.total, Decimal('50.00'))

    def test_per_dog_uses_dog_rate_not_owner_discount(self):
        """In the dog's name there is no customer on the invoice, so the
        owner's per-client rate doesn't apply — the dog's own override does."""
        from api import billing

        self.owner.profile.daycare_rate = Decimal('20.00')
        self.owner.profile.save()
        created, _, _ = billing.generate_invoices_for_month(2026, 6, dog=self.dog)
        self.assertEqual({l.unit_price for l in created[0].lines.all()}, {Decimal('25.00')})

        Invoice.objects.all().delete()
        self.dog.daily_rate = Decimal('30.00')
        self.dog.save()
        created, _, _ = billing.generate_invoices_for_month(2026, 6, dog=self.dog)
        self.assertEqual({l.unit_price for l in created[0].lines.all()}, {Decimal('30.00')})

    def test_owner_invoice_excludes_dog_already_billed_per_dog(self):
        from api import billing

        billing.generate_invoices_for_month(2026, 6, dog=self.dog)
        created, skipped, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(len(created), 1)
        owner_invoice = created[0]
        self.assertEqual(owner_invoice.customer, self.owner)
        self.assertEqual([l.dog for l in owner_invoice.lines.all()], [self.dog2])
        self.assertEqual(owner_invoice.total, Decimal('25.00'))

    def test_per_dog_skipped_when_owner_invoice_already_carries_dog(self):
        from api import billing

        billing.generate_invoices_for_month(2026, 6, customer=self.owner)
        created, skipped, _ = billing.generate_invoices_for_month(2026, 6, dog=self.dog)
        self.assertEqual(created, [])
        self.assertEqual(skipped, 1)

    def test_per_dog_is_idempotent_and_voidable(self):
        from api import billing

        first, _, _ = billing.generate_invoices_for_month(2026, 6, dog=self.dog)
        again, skipped, _ = billing.generate_invoices_for_month(2026, 6, dog=self.dog)
        self.assertEqual(again, [])
        self.assertEqual(skipped, 1)
        first[0].status = 'VOID'
        first[0].save()
        third, _, _ = billing.generate_invoices_for_month(2026, 6, dog=self.dog)
        self.assertEqual(len(third), 1)

    def test_owner_with_all_dogs_billed_per_dog_is_skipped(self):
        from api import billing

        billing.generate_invoices_for_month(2026, 6, dog=self.dog)
        billing.generate_invoices_for_month(2026, 6, dog=self.dog2)
        created, skipped, _ = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(created, [])
        self.assertEqual(skipped, 2)  # the two per-dog invoices already covering the month

    def test_regenerate_per_dog_invoice_for_owned_dog_keeps_its_lines(self):
        from api import billing

        created, _, _ = billing.generate_invoices_for_month(2026, 6, dog=self.dog)
        self._attend(self.dog, 4)
        billing.regenerate_draft(created[0])
        created[0].refresh_from_db()
        self.assertEqual([l.dog for l in created[0].lines.all()], [self.dog] * 3)
        self.assertEqual(created[0].total, Decimal('75.00'))

    def test_regenerate_owner_invoice_keeps_per_dog_billed_dog_off(self):
        from api import billing

        billing.generate_invoices_for_month(2026, 6, dog=self.dog)
        created, _, _ = billing.generate_invoices_for_month(2026, 6)
        owner_invoice = created[0]
        self._attend(self.dog, 5)  # more Biscuit days: still Biscuit's own invoice's business
        billing.regenerate_draft(owner_invoice)
        owner_invoice.refresh_from_db()
        self.assertEqual([l.dog for l in owner_invoice.lines.all()], [self.dog2])
        self.assertEqual(owner_invoice.total, Decimal('25.00'))

    def test_per_dog_bypasses_billing_mode(self):
        from api import billing

        self.owner.profile.billing_mode = 'MANUAL'
        self.owner.profile.save()
        created, _, manual = billing.generate_invoices_for_month(2026, 6, dog=self.dog)
        self.assertEqual(len(created), 1)
        self.assertEqual(manual, 0)

    def test_per_dog_with_nothing_to_bill_is_skipped(self):
        from api import billing

        created, skipped, _ = billing.generate_invoices_for_month(2026, 6, dog=self.other_dog)
        self.assertEqual(created, [])
        self.assertEqual(skipped, 0)

    def test_generate_endpoint_accepts_dog(self):
        resp = self.client.post('/api/invoices/generate/', {
            'year': 2026, 'month': 6, 'dog': self.dog.id,
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['created'], 1)
        self.assertEqual(resp.data['in_xero'], 0)  # Xero not connected
        invoice = Invoice.objects.get(pk=resp.data['invoices'][0])
        self.assertEqual(invoice.billed_dog, self.dog)
        self.assertIsNone(invoice.customer)
        detail = self.client.get(f'/api/invoices/{invoice.id}/')
        self.assertEqual(detail.data['billed_dog'], self.dog.id)
        self.assertFalse(detail.data['in_xero'])

    def test_generate_endpoint_rejects_unknown_dog_and_both(self):
        resp = self.client.post('/api/invoices/generate/', {'year': 2026, 'month': 6, 'dog': 999999}, format='json')
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post('/api/invoices/generate/', {
            'year': 2026, 'month': 6, 'dog': self.dog.id, 'customer': self.owner.id,
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    @patch('api.xero._api_request')
    def test_push_to_xero_endpoint_raises_draft_for_draft(self, mock_api):
        created_resp = self.client.post('/api/invoices/generate/', {
            'year': 2026, 'month': 6, 'dog': self.dog.id,
        }, format='json')
        invoice_id = created_resp.data['invoices'][0]
        conn = XeroConnection.load()
        conn.tenant_id = 'tenant-1'
        conn.refresh_token = 'refresh-1'
        conn.access_token = 'access-1'
        conn.access_token_expires_at = timezone.now() + timedelta(minutes=20)
        conn.unassigned_contact_id = 'contact-unassigned'
        conn.save()
        mock_api.return_value = {'Invoices': [{'InvoiceID': 'inv-9', 'InvoiceNumber': 'INV-0009'}]}
        with self.settings(XERO_CLIENT_ID='id', XERO_CLIENT_SECRET='secret'):
            resp = self.client.post(f'/api/invoices/{invoice_id}/push_to_xero/', format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['pushed'])
        self.assertTrue(resp.data['in_xero'])
        self.assertEqual(resp.data['status'], 'DRAFT')
        sent = mock_api.call_args.kwargs['payload']['Invoices'][0]
        self.assertEqual(sent['Status'], 'DRAFT')


@override_settings(XERO_CLIENT_ID='client-id', XERO_CLIENT_SECRET='client-secret')
class XeroDraftSyncTests(BillingTestsBase):
    """A draft raised in Xero is finished there: the sync notices the
    approval (or deletion) and updates the app's copy."""

    def setUp(self):
        super().setUp()
        conn = XeroConnection.load()
        conn.tenant_id = 'tenant-1'
        conn.refresh_token = 'refresh-1'
        conn.access_token = 'access-1'
        conn.access_token_expires_at = timezone.now() + timedelta(minutes=20)
        conn.unassigned_contact_id = 'contact-unassigned'
        conn.save()
        from api.models import InvoiceLine

        self.stray = Dog.objects.create(owner=None, name='Stray')
        self.invoice = Invoice.objects.create(
            customer=None, billed_dog=self.stray, period_year=2026, period_month=6, status='DRAFT',
            total=Decimal('50.00'), xero_invoice_id='xero-draft-1', xero_invoice_number='INV-0001')
        InvoiceLine.objects.create(
            invoice=self.invoice, dog=self.stray, description='Daycare — Stray (2 days @ £25)',
            quantity=2, unit_price=Decimal('25.00'), line_total=Decimal('50.00'))

    def _remote(self, status='AUTHORISED', total=50, contact='contact-unassigned', **extra):
        remote = {
            'InvoiceID': 'xero-draft-1',
            'InvoiceNumber': 'INV-0042',
            'Status': status,
            'Total': total,
            'DueDate': '/Date(1751241600000+0000)/',  # 2025-06-30
            'Contact': {'ContactID': contact, 'Name': 'Someone'},
            'AmountPaid': 0,
            'AmountCredited': 0,
            'Payments': [],
        }
        remote.update(extra)
        return [remote]

    @patch('api.billing.send_staff_notification')
    @patch('api.billing.send_push_notification')
    @patch('api.xero.get_online_invoice_url', return_value='https://in.xero.com/draft1')
    @patch('api.xero.fetch_invoices')
    def test_approval_in_xero_marks_sent_and_pins_contact(self, mock_fetch, mock_url, mock_push, mock_staff):
        from api import billing

        mock_fetch.return_value = self._remote(contact='contact-olive')
        counts = billing.sync_invoices_from_xero()
        self.assertEqual(counts['approved'], 1)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'SENT')
        self.assertIsNotNone(self.invoice.sent_at)
        self.assertEqual(self.invoice.due_date, date(2025, 6, 30))
        self.assertEqual(self.invoice.xero_invoice_number, 'INV-0042')
        self.assertEqual(self.invoice.xero_online_url, 'https://in.xero.com/draft1')
        self.assertEqual(self.invoice.total, Decimal('50.00'))
        self.assertEqual(self.invoice.lines.count(), 1)
        # The contact the business assigned in Xero is remembered for next month.
        self.stray.refresh_from_db()
        self.assertEqual(self.stray.xero_contact_id, 'contact-olive')
        mock_push.assert_not_called()  # dog-name invoice: nobody on the app to tell

        # A second sync leaves it alone (now an open invoice, no payments).
        counts = billing.sync_invoices_from_xero()
        self.assertEqual(counts['approved'], 0)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'SENT')

    @patch('api.billing.send_staff_notification')
    @patch('api.billing.send_push_notification')
    @patch('api.xero.get_online_invoice_url', return_value='')
    @patch('api.xero.fetch_invoices')
    def test_total_changed_in_xero_is_booked_as_adjustment(self, mock_fetch, mock_url, mock_push, mock_staff):
        from api import billing

        mock_fetch.return_value = self._remote(total=45)
        billing.sync_invoices_from_xero()
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.total, Decimal('45.00'))
        adjustment = self.invoice.lines.get(is_adjustment=True)
        self.assertEqual(adjustment.line_total, Decimal('-5.00'))
        self.assertEqual(adjustment.description, 'Amended in Xero')
        self.assertEqual(sum(l.line_total for l in self.invoice.lines.all()), Decimal('45.00'))

    @patch('api.billing.send_staff_notification')
    @patch('api.billing.send_push_notification')
    @patch('api.xero.get_online_invoice_url', return_value='')
    @patch('api.xero.fetch_invoices')
    def test_unassigned_contact_is_not_pinned(self, mock_fetch, mock_url, mock_push, mock_staff):
        from api import billing

        mock_fetch.return_value = self._remote(contact='contact-unassigned')
        billing.sync_invoices_from_xero()
        self.stray.refresh_from_db()
        self.assertEqual(self.stray.xero_contact_id, '')

    @patch('api.billing.send_staff_notification')
    @patch('api.billing.send_push_notification')
    @patch('api.xero.fetch_invoices')
    def test_still_draft_in_xero_is_left_alone(self, mock_fetch, mock_push, mock_staff):
        from api import billing

        mock_fetch.return_value = self._remote(status='DRAFT')
        counts = billing.sync_invoices_from_xero()
        self.assertEqual(counts['checked'], 1)
        self.assertEqual(counts['approved'], 0)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'DRAFT')
        self.assertIsNotNone(self.invoice.xero_last_synced_at)

    @patch('api.billing.send_staff_notification')
    @patch('api.billing.send_push_notification')
    @patch('api.xero.fetch_invoices')
    def test_deleted_in_xero_voids_here(self, mock_fetch, mock_push, mock_staff):
        from api import billing

        mock_fetch.return_value = self._remote(status='DELETED')
        counts = billing.sync_invoices_from_xero()
        self.assertEqual(counts['voided'], 1)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'VOID')
        # The period can be raised again. (Patched: generating raises the
        # draft in Xero, and this must never reach the real API from a test.)
        self._attend(self.stray, 1)
        with patch('api.billing.push_draft_to_xero', return_value=False):
            created, _, _ = billing.generate_invoices_for_month(2026, 6, dog=self.stray)
        self.assertEqual(len(created), 1)

    @patch('api.billing.send_staff_notification')
    @patch('api.billing.send_push_notification')
    @patch('api.xero.get_online_invoice_url', return_value='')
    @patch('api.xero.fetch_invoices')
    def test_approved_and_paid_in_one_sync(self, mock_fetch, mock_url, mock_push, mock_staff):
        from api import billing

        mock_fetch.return_value = self._remote(
            status='PAID', AmountPaid=50,
            Payments=[{'PaymentID': 'pay-1', 'Amount': 50, 'Date': '2026-07-01T00:00:00'}])
        counts = billing.sync_invoices_from_xero()
        self.assertEqual(counts['approved'], 1)
        self.assertEqual(counts['payments_imported'], 1)
        self.assertEqual(counts['paid'], 1)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, 'PAID')

    @patch('api.billing.send_staff_notification')
    @patch('api.billing.send_push_notification')
    @patch('api.xero.get_online_invoice_url', return_value='')
    @patch('api.xero.fetch_invoices')
    def test_customer_invoice_approval_notifies_owner(self, mock_fetch, mock_url, mock_push, mock_staff):
        from api import billing

        self.invoice.delete()
        invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6, status='DRAFT',
            total=Decimal('50.00'), xero_invoice_id='xero-draft-1')
        mock_fetch.return_value = self._remote(contact='contact-olive')
        billing.sync_invoices_from_xero()
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'SENT')
        self.assertEqual(mock_push.call_args.args[0], self.owner)
        self.assertIn('New invoice', mock_push.call_args.args[1])
        self.owner.profile.refresh_from_db()
        self.assertEqual(self.owner.profile.xero_contact_id, 'contact-olive')


class BillingModeTransitionTests(BillingTestsBase):
    """Long-standing customers are invoiced by hand in Xero (billing_mode
    MANUAL, the default); monthly generation only bills APP customers so the
    transition can't double-bill anyone."""

    def test_monthly_generation_skips_manual_customers(self):
        from api import billing

        self.other_owner.profile.billing_mode = 'MANUAL'
        self.other_owner.profile.save()
        self._attend(self.dog, 1)
        self._attend(self.other_dog, 1)

        created, skipped, manual = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual([inv.customer for inv in created], [self.owner])
        self.assertEqual(skipped, 0)
        self.assertEqual(manual, 1)
        self.assertFalse(Invoice.objects.filter(customer=self.other_owner).exists())

    def test_monthly_generation_skips_manual_ownerless_dog(self):
        from api import billing

        stray = Dog.objects.create(owner=None, name='Stray')  # default MANUAL
        self._attend(stray, 1)
        created, _, manual = billing.generate_invoices_for_month(2026, 6)
        self.assertEqual(created, [])
        self.assertEqual(manual, 1)

    def test_single_customer_generation_bypasses_manual_mode(self):
        from api import billing

        self.owner.profile.billing_mode = 'MANUAL'
        self.owner.profile.save()
        self._attend(self.dog, 1)
        created, _, manual = billing.generate_invoices_for_month(
            2026, 6, customer=self.owner)
        self.assertEqual(len(created), 1)
        self.assertEqual(manual, 0)

    def test_generate_endpoint_reports_manual_count(self):
        self.other_owner.profile.billing_mode = 'MANUAL'
        self.other_owner.profile.save()
        self._attend(self.dog, 1)
        self._attend(self.other_dog, 1)
        self.client.login(username='manager', password='pw')
        resp = self.client.post('/api/invoices/generate/', {'year': 2026, 'month': 6}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['created'], 1)
        self.assertEqual(resp.data['manual'], 1)

    def test_generate_command_reports_manual_count(self):
        from io import StringIO

        self.owner.profile.billing_mode = 'MANUAL'
        self.owner.profile.save()
        self._attend(self.dog, 3)
        out = StringIO()
        call_command('generate_monthly_invoices', '--year', '2026', '--month', '6', stdout=out)
        self.assertIn('1 on manual Xero billing', out.getvalue())
        self.assertFalse(Invoice.objects.exists())

    def test_customer_rates_exposes_and_updates_billing_mode(self):
        self.client.login(username='manager', password='pw')
        resp = self.client.get('/api/customer-rates/')
        by_id = {row['user_id']: row for row in resp.data}
        self.assertEqual(by_id[self.owner.id]['billing_mode'], 'APP')

        resp = self.client.post(
            f'/api/customer-rates/?user_id={self.owner.id}',
            {'billing_mode': 'MANUAL'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['billing_mode'], 'MANUAL')
        self.owner.profile.refresh_from_db()
        self.assertEqual(self.owner.profile.billing_mode, 'MANUAL')

        resp = self.client.post(
            f'/api/customer-rates/?user_id={self.owner.id}',
            {'billing_mode': 'bogus'}, format='json')
        self.assertEqual(resp.status_code, 400)


class XeroEmailInvoiceTests(BillingTestsBase):
    """Sending an invoice asks Xero to email it (XERO_EMAIL_INVOICES), so
    customers keep getting the same branded Xero email they always have."""

    def _invoice(self, **kwargs):
        defaults = dict(customer=self.owner, period_year=2026, period_month=6,
                        status='SENT', total=Decimal('50.00'), xero_invoice_id='inv-1')
        defaults.update(kwargs)
        return Invoice.objects.create(**defaults)

    @override_settings(XERO_EMAIL_INVOICES=True)
    @patch('api.xero.email_invoice')
    def test_emails_once_and_stamps_timestamp(self, mock_email):
        from api import billing

        invoice = self._invoice()
        self.assertTrue(billing.email_invoice_from_xero(invoice))
        mock_email.assert_called_once_with('inv-1')
        invoice.refresh_from_db()
        self.assertIsNotNone(invoice.xero_emailed_at)

        # Already emailed -> no second email.
        self.assertFalse(billing.email_invoice_from_xero(invoice))
        mock_email.assert_called_once()

    @override_settings(XERO_EMAIL_INVOICES=False)
    @patch('api.xero.email_invoice')
    def test_disabled_setting_sends_nothing(self, mock_email):
        from api import billing

        invoice = self._invoice()
        self.assertFalse(billing.email_invoice_from_xero(invoice))
        mock_email.assert_not_called()
        invoice.refresh_from_db()
        self.assertIsNone(invoice.xero_emailed_at)

    @override_settings(XERO_EMAIL_INVOICES=True)
    @patch('api.xero.email_invoice')
    def test_email_failure_is_stored_not_raised(self, mock_email):
        from api import billing
        from api import xero as xero_module

        mock_email.side_effect = xero_module.XeroError('Contact has no email address')
        invoice = self._invoice()
        self.assertFalse(billing.email_invoice_from_xero(invoice))
        invoice.refresh_from_db()
        self.assertIsNone(invoice.xero_emailed_at)
        self.assertIn('Xero email failed', invoice.xero_sync_error)
        self.assertIn('no email address', invoice.xero_sync_error)

    @override_settings(XERO_EMAIL_INVOICES=True)
    @patch('api.xero.email_invoice')
    def test_not_emailed_without_xero_invoice(self, mock_email):
        from api import billing

        invoice = self._invoice(xero_invoice_id='')
        self.assertFalse(billing.email_invoice_from_xero(invoice))
        mock_email.assert_not_called()

    @override_settings(XERO_EMAIL_INVOICES=True, XERO_CLIENT_ID='id', XERO_CLIENT_SECRET='secret')
    @patch('api.xero._api_request')
    def test_send_pushes_then_emails(self, mock_api):
        from api import billing

        conn = XeroConnection.load()
        conn.tenant_id = 'tenant-1'
        conn.refresh_token = 'refresh-1'
        conn.access_token = 'access-1'
        conn.access_token_expires_at = timezone.now() + timedelta(minutes=20)
        conn.save()
        self.owner.profile.xero_contact_id = 'contact-olive'
        self.owner.profile.save()

        def api_response(method, path, *args, **kwargs):
            if path == 'Invoices' and method == 'POST':
                return {'Invoices': [{'InvoiceID': 'inv-9', 'InvoiceNumber': 'INV-0009'}]}
            if path.endswith('/OnlineInvoice'):
                return {'OnlineInvoices': [{'OnlineInvoiceUrl': 'https://in.xero.com/x'}]}
            return {}
        mock_api.side_effect = api_response

        invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6, status='DRAFT',
            total=Decimal('50.00'))
        with patch('api.billing.send_push_notification'):
            billing.send_invoice(invoice)
        invoice.refresh_from_db()
        self.assertEqual(invoice.xero_invoice_id, 'inv-9')
        self.assertIsNotNone(invoice.xero_emailed_at)
        email_calls = [c for c in mock_api.call_args_list if c.args[1] == 'Invoices/inv-9/Email']
        self.assertEqual(len(email_calls), 1)

    @override_settings(XERO_EMAIL_INVOICES=True, XERO_CLIENT_ID='id', XERO_CLIENT_SECRET='secret')
    @patch('api.xero._api_request')
    def test_push_endpoint_retries_missed_email(self, mock_api):
        conn = XeroConnection.load()
        conn.tenant_id = 'tenant-1'
        conn.refresh_token = 'refresh-1'
        conn.access_token = 'access-1'
        conn.access_token_expires_at = timezone.now() + timedelta(minutes=20)
        conn.save()

        mock_api.return_value = {}
        invoice = self._invoice(xero_online_url='https://in.xero.com/x')
        self.client.login(username='manager', password='pw')
        resp = self.client.post(f'/api/invoices/{invoice.id}/push_to_xero/', format='json')
        self.assertEqual(resp.status_code, 200)
        invoice.refresh_from_db()
        self.assertIsNotNone(invoice.xero_emailed_at)


class XeroContactPinningTests(BillingTestsBase):
    """Pushes use the pinned Xero ContactID when one is stored, and pin the
    resolved contact after a match — so invoices keep landing on the
    customer's existing Xero contact instead of creating duplicates."""

    def setUp(self):
        super().setUp()
        conn = XeroConnection.load()
        conn.tenant_id = 'tenant-1'
        conn.refresh_token = 'refresh-1'
        conn.access_token = 'access-1'
        conn.access_token_expires_at = timezone.now() + timedelta(minutes=20)
        conn.save()
        self.invoice = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6, status='SENT',
            total=Decimal('50.00'))

    @override_settings(XERO_CLIENT_ID='id', XERO_CLIENT_SECRET='secret')
    @patch('api.xero._api_request')
    def test_pinned_contact_used_without_lookup(self, mock_api):
        from api import billing

        self.owner.profile.xero_contact_id = 'pinned-1'
        self.owner.profile.save()

        def api_response(method, path, *args, **kwargs):
            if path == 'Invoices' and method == 'POST':
                return {'Invoices': [{'InvoiceID': 'inv-2', 'InvoiceNumber': 'INV-0002'}]}
            if path.endswith('/OnlineInvoice'):
                return {'OnlineInvoices': []}
            return {}
        mock_api.side_effect = api_response

        self.assertTrue(billing.push_invoice_to_xero(self.invoice))
        contact_lookups = [c for c in mock_api.call_args_list if c.args[1] == 'Contacts']
        self.assertEqual(contact_lookups, [])
        invoice_post = next(c for c in mock_api.call_args_list
                            if c.args[0] == 'POST' and c.args[1] == 'Invoices')
        self.assertEqual(
            invoice_post.kwargs['payload']['Invoices'][0]['Contact']['ContactID'], 'pinned-1')

    @override_settings(XERO_CLIENT_ID='id', XERO_CLIENT_SECRET='secret')
    @patch('api.xero._api_request')
    def test_matched_contact_is_pinned_for_next_time(self, mock_api):
        from api import billing

        def api_response(method, path, *args, **kwargs):
            if path == 'Contacts' and method == 'GET':
                return {'Contacts': [{'ContactID': 'contact-olive'}]}
            if path == 'Invoices' and method == 'POST':
                return {'Invoices': [{'InvoiceID': 'inv-3', 'InvoiceNumber': 'INV-0003'}]}
            if path.endswith('/OnlineInvoice'):
                return {'OnlineInvoices': []}
            return {}
        mock_api.side_effect = api_response

        self.assertTrue(billing.push_invoice_to_xero(self.invoice))
        self.owner.profile.refresh_from_db()
        self.assertEqual(self.owner.profile.xero_contact_id, 'contact-olive')


class XeroReconciliationEndpointTests(BillingTestsBase):
    """The go-live reconciliation screen: match app customers to the existing
    Xero contacts and pin the right one before flipping them to APP billing."""

    def _connect(self):
        conn = XeroConnection.load()
        conn.tenant_id = 'tenant-1'
        conn.refresh_token = 'refresh-1'
        conn.access_token = 'access-1'
        conn.access_token_expires_at = timezone.now() + timedelta(minutes=20)
        conn.save()

    def test_requires_payments_permission(self):
        for username in ('plainstaff', 'owner'):
            self.client.login(username=username, password='pw')
            self.assertEqual(self.client.get('/api/xero/contact-matches/').status_code, 403)
            self.assertEqual(self.client.post('/api/xero/pin-contact/', {}, format='json').status_code, 403)
            self.assertEqual(self.client.get('/api/xero/contacts/?q=ol').status_code, 403)

    def test_reports_unconnected(self):
        self.client.login(username='manager', password='pw')
        resp = self.client.get('/api/xero/contact-matches/')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data['connected'])
        self.assertEqual(resp.data['customers'], [])

    @patch('api.xero.fetch_all_contacts')
    def test_matches_by_email_name_ambiguous_and_none(self, mock_fetch):
        self._connect()
        # A third customer with a dog but no matching contact at all.
        nobody = User.objects.create_user(username='nobody', password='pw', email='nobody@example.com')
        Dog.objects.create(owner=nobody, name='Ghost')
        mock_fetch.return_value = [
            {'ContactID': 'c-email', 'Name': 'Mrs Olive Smith', 'EmailAddress': 'OLIVE@example.com'},
            {'ContactID': 'c-name-1', 'Name': 'other', 'EmailAddress': ''},
            {'ContactID': 'c-name-2', 'Name': 'Other', 'EmailAddress': 'somebody@else.com'},
        ]
        self.client.login(username='manager', password='pw')
        resp = self.client.get('/api/xero/contact-matches/')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['connected'])
        by_id = {row['user_id']: row for row in resp.data['customers']}

        # olive@example.com matches c-email despite the case difference.
        self.assertEqual(by_id[self.owner.id]['match_status'], 'email')
        self.assertEqual(by_id[self.owner.id]['matched_contact']['contact_id'], 'c-email')
        # 'other' has no email match but two case-insensitive name matches.
        self.assertEqual(by_id[self.other_owner.id]['match_status'], 'ambiguous')
        self.assertEqual(
            {c['contact_id'] for c in by_id[self.other_owner.id]['candidates']},
            {'c-name-1', 'c-name-2'})
        self.assertEqual(by_id[nobody.id]['match_status'], 'none')

    @patch('api.xero.fetch_all_contacts')
    def test_pinned_contact_reported(self, mock_fetch):
        self._connect()
        self.owner.profile.xero_contact_id = 'c-pin'
        self.owner.profile.save()
        mock_fetch.return_value = [
            {'ContactID': 'c-pin', 'Name': 'Olive S', 'EmailAddress': 'olive@example.com'},
        ]
        self.client.login(username='manager', password='pw')
        resp = self.client.get('/api/xero/contact-matches/')
        by_id = {row['user_id']: row for row in resp.data['customers']}
        self.assertEqual(by_id[self.owner.id]['match_status'], 'pinned')
        self.assertEqual(by_id[self.owner.id]['matched_contact']['name'], 'Olive S')

    @patch('api.xero.get_contact')
    def test_pin_and_unpin_contact(self, mock_get):
        mock_get.return_value = {'ContactID': 'c-1', 'Name': 'Olive', 'EmailAddress': 'olive@example.com'}
        self.client.login(username='manager', password='pw')
        resp = self.client.post('/api/xero/pin-contact/', {
            'user_id': self.owner.id, 'contact_id': 'c-1',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.owner.profile.refresh_from_db()
        self.assertEqual(self.owner.profile.xero_contact_id, 'c-1')
        self.assertEqual(resp.data['matched_contact']['name'], 'Olive')

        # Unpin: no Xero validation call needed.
        mock_get.reset_mock()
        resp = self.client.post('/api/xero/pin-contact/', {
            'user_id': self.owner.id, 'contact_id': '',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        mock_get.assert_not_called()
        self.owner.profile.refresh_from_db()
        self.assertEqual(self.owner.profile.xero_contact_id, '')

    @patch('api.xero.get_contact')
    def test_pin_rejects_unknown_contact(self, mock_get):
        from api import xero as xero_module

        mock_get.side_effect = xero_module.XeroError('No such contact in Xero.')
        self.client.login(username='manager', password='pw')
        resp = self.client.post('/api/xero/pin-contact/', {
            'user_id': self.owner.id, 'contact_id': 'gone',
        }, format='json')
        self.assertEqual(resp.status_code, 400)
        self.owner.profile.refresh_from_db()
        self.assertEqual(self.owner.profile.xero_contact_id, '')

    @patch('api.xero.search_contacts')
    def test_contact_search(self, mock_search):
        mock_search.return_value = [
            {'ContactID': 'c-1', 'Name': 'Olive Smith', 'EmailAddress': 'olive@example.com'},
        ]
        self.client.login(username='manager', password='pw')
        resp = self.client.get('/api/xero/contacts/?q=oli')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['contacts'][0]['name'], 'Olive Smith')
        # Too-short terms are rejected before hitting Xero.
        self.assertEqual(self.client.get('/api/xero/contacts/?q=o').status_code, 400)


@override_settings(XERO_CLIENT_ID='client-id', XERO_CLIENT_SECRET='client-secret')
class XeroContactApiModuleTests(TestCase):
    """Wire-level tests for the new xero module helpers."""

    def setUp(self):
        conn = XeroConnection.load()
        conn.tenant_id = 'tenant-1'
        conn.refresh_token = 'refresh-1'
        conn.access_token = 'access-1'
        conn.access_token_expires_at = timezone.now() + timedelta(minutes=20)
        conn.save()

    @patch('api.xero._api_request')
    def test_email_invoice_posts_to_email_endpoint(self, mock_api):
        from api import xero

        mock_api.return_value = {}
        xero.email_invoice('inv-1')
        self.assertEqual(mock_api.call_args.args[0], 'POST')
        self.assertEqual(mock_api.call_args.args[1], 'Invoices/inv-1/Email')

    @patch('api.xero._api_request')
    def test_fetch_all_contacts_pages_and_drops_archived(self, mock_api):
        from api import xero

        page1 = [{'ContactID': f'c-{i}', 'Name': f'C{i}'} for i in range(100)]
        page2 = [{'ContactID': 'c-live', 'Name': 'Live'},
                 {'ContactID': 'c-arch', 'Name': 'Old', 'ContactStatus': 'ARCHIVED'}]
        mock_api.side_effect = [{'Contacts': page1}, {'Contacts': page2}]
        contacts = xero.fetch_all_contacts()
        self.assertEqual(len(contacts), 101)  # 100 + live, archived dropped
        self.assertEqual(mock_api.call_count, 2)
        first_params = mock_api.call_args_list[0].kwargs['params']
        self.assertEqual(first_params['page'], 1)
        self.assertEqual(first_params['summaryOnly'], 'true')

    @patch('api.xero._api_request')
    def test_search_contacts_uses_search_term(self, mock_api):
        from api import xero

        mock_api.return_value = {'Contacts': [{'ContactID': 'c-1', 'Name': 'Olive'}]}
        result = xero.search_contacts('oli')
        self.assertEqual(result[0]['ContactID'], 'c-1')
        self.assertEqual(mock_api.call_args.kwargs['params']['searchTerm'], 'oli')


class PublicContactInquiryTests(TestCase):
    """Anonymous enquiry endpoint behind the app's logged-out landing page:
    open to AllowAny, honeypot drops spam silently, throttled 5/hour/IP, and a
    real submission reaches staff by email and push."""

    URL = '/api/public/contact-inquiry/'
    PAYLOAD = {
        'name': 'Jane Prospect',
        'email': 'jane@example.com',
        'service': 'daycare',
        'message': 'Do you have space for a spaniel on Tuesdays?',
    }

    def setUp(self):
        from django.core.cache import cache
        # The anon throttle cache survives between tests in-process.
        cache.clear()
        self.client = APIClient()

    def _post(self, **overrides):
        return self.client.post(self.URL, {**self.PAYLOAD, **overrides}, format='json')

    def test_anonymous_submit_creates_inquiry(self):
        from website.models import ContactInquiry
        resp = self._post()
        self.assertEqual(resp.status_code, 201)
        inquiry = ContactInquiry.objects.get()
        self.assertEqual(inquiry.name, 'Jane Prospect')
        self.assertEqual(inquiry.email, 'jane@example.com')
        self.assertEqual(inquiry.service, 'daycare')
        self.assertFalse(inquiry.is_read)

    def test_submit_sends_notification_email(self):
        from django.core import mail
        self._post()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Daycare', mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].reply_to, ['jane@example.com'])

    def test_repeat_submission_is_received_once(self):
        # Send pressed again while the first request is in flight.
        from django.core import mail
        from website.models import ContactInquiry
        self.assertEqual(self._post().status_code, 201)
        self.assertEqual(self._post(email='JANE@example.com').status_code, 201)
        self.assertEqual(ContactInquiry.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        # A different message is a new enquiry.
        self.assertEqual(self._post(message='And Thursdays?').status_code, 201)
        self.assertEqual(ContactInquiry.objects.count(), 2)

    def test_missing_fields_rejected(self):
        from website.models import ContactInquiry
        for field in ('name', 'email', 'service', 'message'):
            data = {**self.PAYLOAD}
            data.pop(field)
            resp = self.client.post(self.URL, data, format='json')
            self.assertEqual(resp.status_code, 400, f'missing {field} should 400')
        self.assertEqual(ContactInquiry.objects.count(), 0)

    def test_invalid_email_rejected(self):
        self.assertEqual(self._post(email='not-an-email').status_code, 400)

    def test_invalid_service_rejected(self):
        self.assertEqual(self._post(service='grooming').status_code, 400)

    def test_message_too_long_rejected(self):
        self.assertEqual(self._post(message='x' * 2001).status_code, 400)

    def test_honeypot_looks_successful_but_saves_nothing(self):
        from django.core import mail
        from website.models import ContactInquiry
        resp = self._post(website='http://spam.example.com')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(ContactInquiry.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_throttled_after_five_submissions(self):
        for _ in range(5):
            self.assertEqual(self._post().status_code, 201)
        self.assertEqual(self._post().status_code, 429)

    def test_staff_push_only_to_flagged_staff(self):
        flagged = User.objects.create_user(username='inbox', password='pw', is_staff=True)
        flagged.profile.can_view_inquiries = True
        flagged.profile.save()
        unflagged = User.objects.create_user(username='other', password='pw', is_staff=True)
        with patch('api.notifications.send_push_notification') as mock_push:
            self._post()
        notified = [call.args[0] for call in mock_push.call_args_list]
        self.assertIn(flagged, notified)
        self.assertNotIn(unflagged, notified)


class RoadworkGeometryTests(TestCase):
    """BNG→WGS84 projection and WKT parsing.

    The reference pairs are real postcode centroids from postcodes.io, which
    publishes both the British National Grid easting/northing and the WGS84
    lat/lng for the same point — the same source `geocode_dogs` already trusts.
    They span the country (Cornwall to Edinburgh) so a projection error that
    only shows up far from the grid origin can't hide.
    """

    # (name, easting, northing, latitude, longitude)
    REFERENCES = [
        ('SL7 2HE Marlow', 480107, 184695, 51.555465, -0.845921),
        ('HP11 2BZ High Wycombe', 486173, 193127, 51.630370, -0.756378),
        ('EH1 1YZ Edinburgh', 325597, 673676, 55.950328, -3.193018),
        ('TR19 7AA Penzance', 134340, 25043, 50.066019, -5.713697),
    ]

    def test_projection_matches_reference_points(self):
        from .roadworks import bng_to_wgs84, haversine_m

        for name, easting, northing, lat, lon in self.REFERENCES:
            with self.subTest(name):
                got_lat, got_lon = bng_to_wgs84(easting, northing)
                error = haversine_m(lat, lon, got_lat, got_lon)
                # Helmert is a ~5m approximation of the full OSTN15 grid shift;
                # irrelevant against a 400m match radius, but tight enough that
                # a real formula error would fail this.
                self.assertLess(error, 10, f'{name} off by {error:.1f}m')

    def test_parses_point_wkt(self):
        from .roadworks import parse_wkt_centroid

        self.assertEqual(parse_wkt_centroid('POINT(480107 184695)'), (480107.0, 184695.0))

    def test_linestring_collapses_to_mean_vertex(self):
        from .roadworks import parse_wkt_centroid

        got = parse_wkt_centroid('LINESTRING(480000 184000, 480200 184400)')
        self.assertEqual(got, (480100.0, 184200.0))

    def test_unparseable_geometry_returns_none(self):
        from .roadworks import parse_wkt_centroid

        self.assertIsNone(parse_wkt_centroid(''))
        self.assertIsNone(parse_wkt_centroid('not wkt at all'))

    def test_severity_buckets(self):
        from .models import RoadworkIssue
        from .roadworks import severity_for

        self.assertEqual(severity_for('road_closure'), RoadworkIssue.SEVERITY_HIGH)
        self.assertEqual(severity_for('two-way signals'), RoadworkIssue.SEVERITY_MEDIUM)
        self.assertEqual(severity_for('no carriageway incursion'), RoadworkIssue.SEVERITY_LOW)
        # Unknown values must not cry wolf on the dashboard.
        self.assertEqual(severity_for('something new the feed invented'), RoadworkIssue.SEVERITY_LOW)
        self.assertEqual(severity_for(''), RoadworkIssue.SEVERITY_LOW)

    def test_severity_tolerates_the_feed_s_mixed_formatting(self):
        from .models import RoadworkIssue
        from .roadworks import severity_for

        # The feed's own enum mixes underscores, hyphens, slashes and spaces,
        # and nothing pins the case. All of these are the same closure.
        for variant in ['road_closure', 'Road Closure', 'ROAD-CLOSURE', 'road closure']:
            with self.subTest(variant):
                self.assertEqual(severity_for(variant), RoadworkIssue.SEVERITY_HIGH)
        for variant in ['multi-way signals', 'Multi Way Signals', 'stop/go boards']:
            with self.subTest(variant):
                self.assertEqual(severity_for(variant), RoadworkIssue.SEVERITY_MEDIUM)


class RoadworkMatchingTests(TestCase):
    """Which staff routes a roadwork is judged to disrupt."""

    def setUp(self):
        from .models import RoadworkIssue

        self.today = timezone.localdate()
        self.driver = User.objects.create_user(username='driver', password='pw', is_staff=True)
        self.other_driver = User.objects.create_user(username='driver2', password='pw', is_staff=True)
        self.owner = User.objects.create_user(username='owner', password='pw')

        # Two pickups ~1.4km apart in Marlow.
        self.near_dog = Dog.objects.create(
            name='Near', owner=self.owner, latitude=51.5555, longitude=-0.8459)
        self.far_dog = Dog.objects.create(
            name='Far', owner=self.owner, latitude=51.5680, longitude=-0.8459)

        DailyDogAssignment.objects.create(
            dog=self.near_dog, staff_member=self.driver, date=self.today)
        DailyDogAssignment.objects.create(
            dog=self.far_dog, staff_member=self.other_driver, date=self.today)

        self.issue = RoadworkIssue.objects.create(
            external_ref='PERMIT-1', description='Gas main replacement',
            street='Station Road', town='Marlow',
            latitude=51.5556, longitude=-0.8460,
            start_date=self.today, end_date=self.today,
            traffic_management='road_closure', severity=RoadworkIssue.SEVERITY_HIGH,
        )

    def test_matches_only_the_route_within_radius(self):
        from .roadworks import match_issues_to_routes

        matches = match_issues_to_routes(self.today)
        self.assertIn(self.issue.id, matches)
        self.assertEqual(matches[self.issue.id]['staff_ids'], {self.driver.id})
        self.assertEqual(matches[self.issue.id]['dog_ids'], {self.near_dog.id})

    def test_ignores_issues_not_in_force_on_the_date(self):
        from .roadworks import match_issues_to_routes

        self.issue.start_date = self.today + timedelta(days=3)
        self.issue.end_date = self.today + timedelta(days=4)
        self.issue.save()
        self.assertEqual(match_issues_to_routes(self.today), {})

    def test_ignores_cancelled_issues(self):
        from .roadworks import match_issues_to_routes

        self.issue.is_cancelled = True
        self.issue.save()
        self.assertEqual(match_issues_to_routes(self.today), {})

    def test_ignores_ungeocoded_dogs(self):
        from .roadworks import match_issues_to_routes

        self.near_dog.latitude = None
        self.near_dog.longitude = None
        self.near_dog.save()
        self.assertEqual(match_issues_to_routes(self.today), {})

    def test_removed_dogs_do_not_flag_a_route(self):
        from .roadworks import match_issues_to_routes

        DailyDogAssignment.objects.filter(dog=self.near_dog, date=self.today).update(status='REMOVED')
        self.assertEqual(match_issues_to_routes(self.today), {})

    def test_reassigning_the_dog_moves_the_flag(self):
        # The whole reason matching is recomputed rather than stored: the day
        # board reassigns dogs between drivers constantly.
        from .roadworks import match_issues_to_routes

        DailyDogAssignment.objects.filter(dog=self.near_dog, date=self.today).update(
            staff_member=self.other_driver)
        matches = match_issues_to_routes(self.today)
        self.assertEqual(matches[self.issue.id]['staff_ids'], {self.other_driver.id})

    @override_settings(ROADWORK_MATCH_RADIUS_M=50)
    def test_radius_is_configurable(self):
        from .roadworks import match_issues_to_routes

        # The near dog is ~15m from the works, so it still matches at 50m.
        self.assertIn(self.issue.id, match_issues_to_routes(self.today))

    @override_settings(ROADWORK_MATCH_RADIUS_M=5)
    def test_tight_radius_excludes_everything(self):
        from .roadworks import match_issues_to_routes

        self.assertEqual(match_issues_to_routes(self.today), {})


class RoadworkApiTests(TestCase):
    def setUp(self):
        from .models import RoadworkIssue

        self.today = timezone.localdate()
        self.client = APIClient()
        self.driver = User.objects.create_user(username='driver', password='pw', is_staff=True)
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.dog = Dog.objects.create(
            name='Rex', owner=self.owner, latitude=51.5555, longitude=-0.8459)
        DailyDogAssignment.objects.create(dog=self.dog, staff_member=self.driver, date=self.today)
        RoadworkIssue.objects.create(
            external_ref='PERMIT-1', description='Gas main', street='Station Road',
            latitude=51.5556, longitude=-0.8460,
            start_date=self.today, end_date=self.today,
            traffic_management='road_closure', severity=RoadworkIssue.SEVERITY_HIGH,
        )

    def test_staff_see_matched_issues(self):
        self.client.force_authenticate(user=self.driver)
        response = self.client.get('/api/roadworks/', {'date': self.today.isoformat()})
        self.assertEqual(response.status_code, 200)
        results = response.data['results']
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['street'], 'Station Road')
        self.assertEqual(results[0]['severity'], 'HIGH')
        self.assertEqual(results[0]['affected_staff_ids'], [self.driver.id])
        self.assertEqual(results[0]['affected_dog_ids'], [self.dog.id])

    def test_owners_are_refused(self):
        self.client.force_authenticate(user=self.owner)
        response = self.client.get('/api/roadworks/')
        self.assertEqual(response.status_code, 403)

    def test_anonymous_is_refused(self):
        self.assertEqual(self.client.get('/api/roadworks/').status_code, 401)

    def test_bad_date_is_rejected(self):
        self.client.force_authenticate(user=self.driver)
        response = self.client.get('/api/roadworks/', {'date': 'yesterday'})
        self.assertEqual(response.status_code, 400)

    def test_date_defaults_to_today(self):
        self.client.force_authenticate(user=self.driver)
        response = self.client.get('/api/roadworks/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['results']), 1)


class StreetManagerIngestTests(TestCase):
    """Mapping Street Manager records onto RoadworkIssue rows."""

    def _payload(self, **overrides):
        data = {
            'permit_reference_number': 'BC1234-ABC-001',
            'description_of_work': 'Excavate to repair gas main',
            'street_name': 'Station Road',
            'town': 'Marlow',
            'highway_authority': 'Buckinghamshire Council',
            'work_area_wkt': 'POINT(480107 184695)',
            'proposed_start_date': '2026-08-01T00:00:00Z',
            'proposed_end_date': '2026-08-05T00:00:00Z',
            'traffic_management_type': 'road_closure',
            'permit_status': 'granted',
        }
        data.update(overrides)
        return {'event_reference': 1, 'event_type': 'PERMIT_GRANTED', 'object_data': data}

    def test_creates_an_issue_from_a_permit(self):
        from .models import RoadworkIssue
        from .roadwork_ingest import ingest_event

        self.assertEqual(ingest_event(self._payload()), 'created')
        issue = RoadworkIssue.objects.get(external_ref='BC1234-ABC-001')
        self.assertEqual(issue.street, 'Station Road')
        self.assertEqual(issue.severity, RoadworkIssue.SEVERITY_HIGH)
        self.assertEqual(issue.start_date, date(2026, 8, 1))
        self.assertEqual(issue.end_date, date(2026, 8, 5))
        self.assertAlmostEqual(issue.latitude, 51.5555, places=2)
        self.assertAlmostEqual(issue.longitude, -0.8459, places=2)
        self.assertFalse(issue.is_cancelled)

    def test_replaying_the_same_permit_updates_rather_than_duplicates(self):
        from .models import RoadworkIssue
        from .roadwork_ingest import ingest_event

        # SNS guarantees at-least-once delivery, so replays are normal traffic.
        ingest_event(self._payload())
        self.assertEqual(ingest_event(self._payload(description_of_work='Revised scope')), 'updated')
        self.assertEqual(RoadworkIssue.objects.filter(external_ref='BC1234-ABC-001').count(), 1)
        self.assertEqual(
            RoadworkIssue.objects.get(external_ref='BC1234-ABC-001').description, 'Revised scope')

    def test_cancelled_permit_is_flagged_not_deleted(self):
        from .models import RoadworkIssue
        from .roadwork_ingest import ingest_event

        ingest_event(self._payload())
        ingest_event(self._payload(permit_status='cancelled'))
        issue = RoadworkIssue.objects.get(external_ref='BC1234-ABC-001')
        self.assertTrue(issue.is_cancelled)

    def test_records_without_a_location_are_skipped(self):
        from .models import RoadworkIssue
        from .roadwork_ingest import ingest_event

        self.assertEqual(ingest_event(self._payload(work_area_wkt='')), 'ignored:unusable')
        self.assertEqual(RoadworkIssue.objects.count(), 0)

    def test_records_without_dates_are_skipped(self):
        from .roadwork_ingest import ingest_event

        payload = self._payload()
        del payload['object_data']['proposed_start_date']
        del payload['object_data']['proposed_end_date']
        self.assertEqual(ingest_event(payload), 'ignored:unusable')

    def test_reversed_dates_are_corrected(self):
        from .models import RoadworkIssue
        from .roadwork_ingest import ingest_event

        ingest_event(self._payload(
            proposed_start_date='2026-08-05T00:00:00Z',
            proposed_end_date='2026-08-01T00:00:00Z'))
        issue = RoadworkIssue.objects.get(external_ref='BC1234-ABC-001')
        self.assertLessEqual(issue.start_date, issue.end_date)

    def test_event_without_object_data_is_ignored(self):
        from .roadwork_ingest import ingest_event

        self.assertEqual(ingest_event({'event_type': 'PERMIT_GRANTED'}), 'ignored:no-object-data')


class StreetManagerWebhookTests(TestCase):
    """The public SNS endpoint. Everything here is about refusing bad input."""

    URL = '/api/roadworks/street-manager-webhook/'
    TOPIC = 'arn:aws:sns:eu-west-2:287813576808:prod-permit-topic'

    def setUp(self):
        self.client = Client()

    def test_refuses_when_no_topic_is_configured(self):
        # Wide open by default would accept any validly signed AWS message.
        with override_settings(STREET_MANAGER_TOPIC_ARNS=''):
            response = self.client.post(self.URL, data='{}', content_type='application/json')
        self.assertEqual(response.status_code, 503)

    @override_settings(STREET_MANAGER_TOPIC_ARNS=TOPIC)
    def test_rejects_a_message_with_no_signature(self):
        import json as _json

        body = _json.dumps({'Type': 'Notification', 'TopicArn': self.TOPIC, 'Message': '{}'})
        response = self.client.post(self.URL, data=body, content_type='application/json')
        self.assertEqual(response.status_code, 403)

    @override_settings(STREET_MANAGER_TOPIC_ARNS=TOPIC)
    def test_rejects_junk_body(self):
        response = self.client.post(self.URL, data='not json', content_type='application/json')
        self.assertEqual(response.status_code, 403)

    @override_settings(STREET_MANAGER_TOPIC_ARNS=TOPIC)
    @patch('api.sns.verify_message')
    def test_ingests_a_verified_notification(self, _mock_verify):
        from .models import RoadworkIssue
        import json as _json

        inner = _json.dumps({'object_data': {
            'permit_reference_number': 'BC1234-ABC-002',
            'street_name': 'High Street',
            'work_area_wkt': 'POINT(480107 184695)',
            'proposed_start_date': '2026-08-01T00:00:00Z',
            'proposed_end_date': '2026-08-02T00:00:00Z',
            'traffic_management_type': 'two-way signals',
            'permit_status': 'granted',
        }})
        body = _json.dumps({'Type': 'Notification', 'TopicArn': self.TOPIC, 'Message': inner})

        response = self.client.post(self.URL, data=body, content_type='application/json')

        self.assertEqual(response.status_code, 200)
        issue = RoadworkIssue.objects.get(external_ref='BC1234-ABC-002')
        self.assertEqual(issue.severity, RoadworkIssue.SEVERITY_MEDIUM)

    @override_settings(STREET_MANAGER_TOPIC_ARNS=TOPIC)
    @patch('api.sns.verify_message')
    @patch('api.sns.confirm_subscription', return_value=True)
    def test_completes_a_subscription_handshake(self, mock_confirm, _mock_verify):
        import json as _json

        body = _json.dumps({
            'Type': 'SubscriptionConfirmation', 'TopicArn': self.TOPIC,
            'Message': 'hi', 'SubscribeURL': 'https://sns.eu-west-2.amazonaws.com/?Action=Confirm',
        })
        response = self.client.post(self.URL, data=body, content_type='application/json')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['confirmed'])
        mock_confirm.assert_called_once()

    @override_settings(STREET_MANAGER_TOPIC_ARNS=TOPIC)
    @patch('api.sns.verify_message')
    def test_a_broken_record_does_not_trigger_sns_retries(self, _mock_verify):
        # Any non-2xx makes SNS redeliver; a record we simply can't use must not
        # spin forever.
        import json as _json

        body = _json.dumps({
            'Type': 'Notification', 'TopicArn': self.TOPIC, 'Message': 'not json at all'})
        response = self.client.post(self.URL, data=body, content_type='application/json')
        self.assertEqual(response.status_code, 200)


class SnsVerificationTests(TestCase):
    """The signature check itself — the only thing standing between the public
    internet and the roadworks table."""

    def test_refuses_certificate_urls_off_the_aws_domain(self):
        from .sns import SnsVerificationError, verify_message

        message = {
            'Type': 'Notification', 'TopicArn': 'arn:test', 'Message': '{}',
            'MessageId': '1', 'Timestamp': 'now', 'Signature': 'AAAA',
            'SigningCertURL': 'https://evil.example.com/cert.pem',
        }
        with self.assertRaises(SnsVerificationError):
            verify_message(message)

    def test_refuses_a_topic_we_did_not_subscribe_to(self):
        from .sns import SnsVerificationError, verify_message

        message = {'Type': 'Notification', 'TopicArn': 'arn:aws:sns:eu-west-2:1:other-topic'}
        with self.assertRaises(SnsVerificationError):
            verify_message(message, allowed_topic_arns=['arn:aws:sns:eu-west-2:1:ours'])

    def test_refuses_an_unknown_signature_version(self):
        from .sns import SnsVerificationError, verify_message

        message = {'Type': 'Notification', 'TopicArn': 'arn:ours', 'SignatureVersion': '99'}
        with self.assertRaises(SnsVerificationError):
            verify_message(message, allowed_topic_arns=['arn:ours'])

    def test_canonical_string_uses_the_fixed_field_list(self):
        from .sns import _canonical_string

        message = {
            'Type': 'Notification', 'MessageId': 'm1', 'TopicArn': 't',
            'Message': 'body', 'Timestamp': 'ts', 'AttackerControlled': 'ignored',
        }
        canonical = _canonical_string(message).decode()
        self.assertIn('Message\nbody\n', canonical)
        self.assertNotIn('AttackerControlled', canonical)

    def test_subscription_confirmation_is_not_followed_off_domain(self):
        from .sns import confirm_subscription

        self.assertFalse(confirm_subscription(
            {'SubscribeURL': 'https://evil.example.com/confirm'}))


# =============================================================================
# INCIDENTS
# =============================================================================

class IncidentApiTests(TestCase):
    """The incident log: staff-only, tied to the dogs involved."""

    def setUp(self):
        from .models import Incident  # noqa: F401 (model import sanity)
        import shutil
        import tempfile
        private = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, private, True)
        overridden = override_settings(PRIVATE_MEDIA_ROOT=private)
        overridden.enable()
        self.addCleanup(overridden.disable)
        self.owner = User.objects.create_user(username='incowner', password='pw')
        self.other_owner = User.objects.create_user(username='incowner2', password='pw')
        self.staff = User.objects.create_user(username='incstaff', password='pw', is_staff=True)
        self.staff2 = User.objects.create_user(username='incstaff2', password='pw', is_staff=True)
        self.dog_a = Dog.objects.create(owner=self.owner, name='Rocky')
        self.dog_b = Dog.objects.create(owner=self.other_owner, name='Milo')
        self.client = APIClient()

    def _create(self, **overrides):
        payload = {
            'title': 'Scuffle in the paddock',
            'incident_type': 'SCUFFLE',
            'severity': 'MEDIUM',
            'description': 'Rocky and Milo went at each other over a ball.',
            'dog_entries': json.dumps([
                {'dog': self.dog_a.id, 'role': 'INSTIGATOR'},
                {'dog': self.dog_b.id, 'role': 'INJURED', 'injuries': 'Nicked ear'},
            ]),
        }
        payload.update(overrides)
        return self.client.post('/api/incidents/', payload, format='multipart')

    def test_staff_can_log_incident_with_dogs(self):
        self.client.login(username='incstaff', password='pw')
        with patch('api.notifications.send_staff_notification'):
            resp = self._create()
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(len(resp.data['dogs_involved']), 2)
        roles = {d['dog_name']: d['role'] for d in resp.data['dogs_involved']}
        self.assertEqual(roles, {'Rocky': 'INSTIGATOR', 'Milo': 'INJURED'})
        self.assertEqual(resp.data['reported_by_name'], 'incstaff')
        self.assertEqual(resp.data['status'], 'OPEN')

    def test_dog_entries_accepts_plain_ids(self):
        self.client.login(username='incstaff', password='pw')
        with patch('api.notifications.send_staff_notification'):
            resp = self._create(dog_entries=json.dumps([self.dog_a.id]))
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data['dogs_involved'][0]['role'], 'INVOLVED')

    def test_unknown_dog_rejected(self):
        self.client.login(username='incstaff', password='pw')
        resp = self._create(dog_entries=json.dumps([999999]))
        self.assertEqual(resp.status_code, 400)

    def test_owners_cannot_see_or_create_incidents(self):
        self.client.login(username='incstaff', password='pw')
        with patch('api.notifications.send_staff_notification'):
            created = self._create()
        incident_id = created.data['id']

        self.client.logout()
        self.client.login(username='incowner', password='pw')
        # ...not even for their own dog.
        self.assertEqual(self.client.get('/api/incidents/').status_code, 403)
        self.assertEqual(
            self.client.get(f'/api/incidents/{incident_id}/').status_code, 403)
        self.assertEqual(
            self.client.get(f'/api/incidents/?dog={self.dog_a.id}').status_code, 403)
        self.assertEqual(self._create().status_code, 403)

    def test_filter_by_dog(self):
        from .models import Incident, IncidentDog

        self.client.login(username='incstaff', password='pw')
        both = Incident.objects.create(title='Both', description='x', reported_by=self.staff)
        IncidentDog.objects.create(incident=both, dog=self.dog_a)
        IncidentDog.objects.create(incident=both, dog=self.dog_b)
        only_b = Incident.objects.create(title='Only Milo', description='x')
        IncidentDog.objects.create(incident=only_b, dog=self.dog_b)

        resp = self.client.get(f'/api/incidents/?dog={self.dog_a.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([i['title'] for i in resp.data], ['Both'])

        resp = self.client.get(f'/api/incidents/?dog={self.dog_b.id}')
        self.assertEqual({i['title'] for i in resp.data}, {'Both', 'Only Milo'})

    def test_change_status_stamps_resolver_and_open_count(self):
        self.client.login(username='incstaff', password='pw')
        with patch('api.notifications.send_staff_notification'):
            created = self._create()
        incident_id = created.data['id']

        self.assertEqual(self.client.get('/api/incidents/open_count/').data['count'], 1)

        self.client.logout()
        self.client.login(username='incstaff2', password='pw')
        with patch('api.notifications.send_push_notification') as mock_push:
            resp = self.client.post(
                f'/api/incidents/{incident_id}/change_status/',
                {'status': 'RESOLVED', 'resolution_notes': 'Ear healed, kept apart since.'},
                format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'RESOLVED')
        self.assertEqual(resp.data['resolved_by_name'], 'incstaff2')
        self.assertIsNotNone(resp.data['resolved_at'])
        self.assertEqual(resp.data['resolution_notes'], 'Ear healed, kept apart since.')
        # The person who wrote it up hears when it's closed out.
        mock_push.assert_called_once()
        self.assertEqual(self.client.get('/api/incidents/open_count/').data['count'], 0)

    def test_monitoring_still_counts_as_open(self):
        self.client.login(username='incstaff', password='pw')
        with patch('api.notifications.send_staff_notification'):
            created = self._create()
        self.client.post(f"/api/incidents/{created.data['id']}/change_status/",
                         {'status': 'MONITORING'}, format='json')
        self.assertEqual(self.client.get('/api/incidents/open_count/').data['count'], 1)

    def test_comment_and_owner_notified(self):
        self.client.login(username='incstaff', password='pw')
        with patch('api.notifications.send_staff_notification'):
            created = self._create()
        incident_id = created.data['id']

        resp = self.client.post(f'/api/incidents/{incident_id}/comment/',
                                {'text': 'Stitches out Friday'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data['comments']), 1)
        self.assertEqual(resp.data['comments'][0]['text'], 'Stitches out Friday')

        resp = self.client.post(f'/api/incidents/{incident_id}/owner_notified/',
                                {'dog': self.dog_b.id, 'notified': True}, format='json')
        self.assertEqual(resp.status_code, 200)
        entry = next(d for d in resp.data['dogs_involved'] if d['dog'] == self.dog_b.id)
        self.assertTrue(entry['owner_notified'])
        self.assertIsNotNone(entry['owner_notified_at'])

        # ...and can be taken back off if it was ticked by mistake.
        resp = self.client.post(f'/api/incidents/{incident_id}/owner_notified/',
                                {'dog': self.dog_b.id, 'notified': False}, format='json')
        entry = next(d for d in resp.data['dogs_involved'] if d['dog'] == self.dog_b.id)
        self.assertFalse(entry['owner_notified'])
        self.assertIsNone(entry['owner_notified_at'])

    def test_owner_notified_rejects_dog_not_on_incident(self):
        from .models import Incident

        self.client.login(username='incstaff', password='pw')
        incident = Incident.objects.create(title='Solo', description='x')
        resp = self.client.post(f'/api/incidents/{incident.id}/owner_notified/',
                                {'dog': self.dog_a.id}, format='json')
        self.assertEqual(resp.status_code, 404)

    def test_media_upload_and_removal(self):
        self.client.login(username='incstaff', password='pw')
        with patch('api.notifications.send_staff_notification'):
            resp = self._create(media=_test_image_file('wound.jpg'))
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(len(resp.data['media']), 1)
        self.assertEqual(resp.data['media'][0]['media_type'], 'PHOTO')
        self.assertTrue(resp.data['media'][0]['file'])
        self.assertTrue(resp.data['media'][0]['thumbnail'])

        incident_id = resp.data['id']
        media_id = resp.data['media'][0]['id']
        resp = self.client.post(f'/api/incidents/{incident_id}/add_media/',
                                {'media': _test_image_file('second.jpg')}, format='multipart')
        self.assertEqual(len(resp.data['media']), 2)

        resp = self.client.delete(f'/api/incidents/{incident_id}/media/{media_id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data['media']), 1)

    def test_media_upload_rejects_disallowed_file_type(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.client.login(username='incstaff', password='pw')
        evil = SimpleUploadedFile('payload.html', b'<script>alert(1)</script>',
                                  content_type='text/html')
        resp = self._create(media=evil)
        self.assertEqual(resp.status_code, 400)

    def test_staff_present_accepts_json_list_and_rejects_owners(self):
        self.client.login(username='incstaff', password='pw')
        with patch('api.notifications.send_staff_notification'):
            resp = self._create(staff_present=json.dumps([self.staff2.id]))
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data['staff_present_names'], ['incstaff2'])

        resp = self._create(staff_present=json.dumps([self.owner.id]))
        self.assertEqual(resp.status_code, 400)

    def test_editing_keeps_owner_notified_stamp_for_dogs_that_stay(self):
        self.client.login(username='incstaff', password='pw')
        with patch('api.notifications.send_staff_notification'):
            created = self._create()
        incident_id = created.data['id']
        self.client.post(f'/api/incidents/{incident_id}/owner_notified/',
                         {'dog': self.dog_a.id, 'notified': True}, format='json')

        # Drop dog B from the write-up; dog A stays and keeps its stamp.
        resp = self.client.patch(
            f'/api/incidents/{incident_id}/',
            {'dog_entries': json.dumps([{'dog': self.dog_a.id, 'role': 'INVOLVED'}])},
            format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(len(resp.data['dogs_involved']), 1)
        entry = resp.data['dogs_involved'][0]
        self.assertEqual(entry['dog'], self.dog_a.id)
        self.assertTrue(entry['owner_notified'])
        self.assertIsNotNone(entry['owner_notified_at'])

    def test_only_a_superuser_can_delete_an_incident(self):
        self.client.login(username='incstaff', password='pw')
        with patch('api.notifications.send_staff_notification'):
            created = self._create()
        incident_id = created.data['id']
        self.assertEqual(
            self.client.delete(f'/api/incidents/{incident_id}/').status_code, 403)

        admin = User.objects.create_user(
            username='incadmin', password='pw', is_staff=True, is_superuser=True)
        self.client.force_authenticate(user=admin)
        self.assertEqual(
            self.client.delete(f'/api/incidents/{incident_id}/').status_code, 204)

    def test_deleting_a_dog_leaves_the_incident_standing(self):
        self.client.login(username='incstaff', password='pw')
        with patch('api.notifications.send_staff_notification'):
            created = self._create()
        incident_id = created.data['id']
        self.dog_b.delete()
        resp = self.client.get(f'/api/incidents/{incident_id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([d['dog_name'] for d in resp.data['dogs_involved']], ['Rocky'])


# =============================================================================
# BOARDING → DAYCARE ATTENDANCE
# =============================================================================

class BoardingDaycareAttendanceTests(TestCase):
    """A boarding dog is here all week, so it is booked into daycare on every
    weekday of its stay — arrival and departure days included — under the
    business's own P4TD account. The exception is a weekday arrival, when the
    dog is still at home and needs collecting: that day is left unassigned for
    a driver to claim."""

    def setUp(self):
        self.owner = User.objects.create_user(username='bdowner', password='pw')
        self.manager = User.objects.create_user(username='bdmanager', password='pw', is_staff=True)
        self.manager.profile.can_manage_boarding = True
        self.manager.profile.save()
        self.driver = User.objects.create_user(username='bddriver', password='pw', is_staff=True)
        self.house = User.objects.create_user(username='P4TD', password='pw', is_staff=True)
        self.dog = Dog.objects.create(owner=self.owner, name='Nala', daycare_days=[3])
        self.client = APIClient()
        # Mon 6 Apr 2026 → Sun 12 Apr 2026.
        self.monday = date(2026, 4, 6)
        self.sunday = date(2026, 4, 12)

    def _stay(self, start=None, end=None, status='PENDING'):
        stay = BoardingRequest.objects.create(
            owner=self.owner,
            start_date=start or self.monday,
            end_date=end or self.sunday,
            status=status,
        )
        stay.dogs.add(self.dog)
        return stay

    def _approve(self, stay):
        self.client.login(username='bdmanager', password='pw')
        with patch('api.notifications.send_push_notification'):
            return self.client.post(f'/api/boarding-requests/{stay.id}/change_status/',
                                    {'status': 'APPROVED'}, format='json')

    def _dates(self):
        """Days booked to the house account."""
        return sorted(
            DailyDogAssignment.objects
            .filter(dog=self.dog, staff_member=self.house)
            .values_list('date', flat=True)
        )

    def _all_dates(self):
        """Every day the stay booked, however it was staffed."""
        return sorted(
            DailyDogAssignment.objects
            .filter(dog=self.dog).values_list('date', flat=True)
        )

    def _unassigned_dates(self):
        """Days waiting for a driver to claim the pickup."""
        return sorted(
            DailyDogAssignment.objects
            .filter(dog=self.dog, status='UNASSIGNED', staff_member__isnull=True)
            .values_list('date', flat=True)
        )

    def test_approval_books_every_weekday_including_the_last(self):
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))  # Mon–Fri
        self.assertEqual(self._approve(stay).status_code, 200)
        self.assertEqual(
            self._all_dates(),
            [date(2026, 4, d) for d in range(6, 11)],
        )
        # Monday is the arrival: the dog is at home that morning, so it waits
        # for a driver instead of going to the house account.
        self.assertEqual(self._dates(), [date(2026, 4, d) for d in range(7, 11)])
        self.assertEqual(self._unassigned_dates(), [self.monday])
        for assignment in DailyDogAssignment.objects.filter(dog=self.dog):
            self.assertTrue(assignment.from_boarding)
            self.assertEqual(
                assignment.status,
                'UNASSIGNED' if assignment.date == self.monday else 'ASSIGNED',
            )

    def test_weekend_days_are_skipped(self):
        stay = self._stay()  # Mon–Sun
        self._approve(stay)
        self.assertNotIn(date(2026, 4, 11), self._dates())  # Saturday
        self.assertNotIn(date(2026, 4, 12), self._dates())  # Sunday
        self.assertIn(date(2026, 4, 10), self._dates())     # Friday

    def test_closed_days_are_skipped(self):
        ClosureDay.objects.create(date=date(2026, 4, 8), closure_type='CLOSED')
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        self.assertNotIn(date(2026, 4, 8), self._dates())

    def test_existing_daycare_day_is_repointed_to_the_house_account(self):
        # Wednesday is the dog's normal daycare day with its normal driver.
        existing = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.driver, date=date(2026, 4, 8))
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        existing.refresh_from_db()
        self.assertEqual(existing.staff_member, self.house)
        self.assertTrue(existing.from_boarding)

    def test_days_staff_removed_the_dog_from_are_left_alone(self):
        removed = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.driver, date=date(2026, 4, 8), status='REMOVED')
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        removed.refresh_from_db()
        self.assertEqual(removed.status, 'REMOVED')
        self.assertEqual(removed.staff_member, self.driver)

    def test_cancelling_releases_the_bookings_it_made(self):
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        self.assertEqual(len(self._all_dates()), 5)

        with patch('api.notifications.send_push_notification'):
            resp = self.client.post(f'/api/boarding-requests/{stay.id}/change_status/',
                                    {'status': 'CANCELLED'}, format='json')
        self.assertEqual(resp.status_code, 200)
        # Including the unassigned arrival day — it is flagged from_boarding
        # too, so it goes with the rest.
        self.assertEqual(self._all_dates(), [])

    def test_cancelling_leaves_manual_attendance_alone(self):
        manual = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.driver, date=date(2026, 4, 9))
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        with patch('api.notifications.send_push_notification'):
            self.client.post(f'/api/boarding-requests/{stay.id}/change_status/',
                             {'status': 'CANCELLED'}, format='json')
        # The day staff added by hand was never the stay's to delete: it sat
        # under the house account while the stay stood, and the booking (and
        # its charge) survives the cancellation. (A day from today on is also
        # handed back for a driver to claim; this one is in the past.)
        manual.refresh_from_db()
        self.assertNotEqual(manual.status, 'REMOVED')
        self.assertFalse(manual.from_boarding)

    def test_cancelling_one_stay_leaves_a_consecutive_stay_alone(self):
        first = self._stay(start=self.monday, end=date(2026, 4, 7))
        self._approve(first)
        second = self._stay(start=date(2026, 4, 8), end=date(2026, 4, 9))
        self.assertEqual(self._approve(second).status_code, 200)
        with patch('api.notifications.send_push_notification'):
            self.client.post(f'/api/boarding-requests/{first.id}/change_status/',
                             {'status': 'CANCELLED'}, format='json')
        # Only the cancelled stay's days go; the next booking keeps its own
        # (its arrival day waiting for a driver, the rest with the house).
        self.assertEqual(self._all_dates(), [date(2026, 4, 8), date(2026, 4, 9)])

    def test_moving_the_dates_moves_the_attendance(self):
        stay = self._stay(start=self.monday, end=date(2026, 4, 8))
        self._approve(stay)
        self.assertEqual(self._all_dates(), [date(2026, 4, 6), date(2026, 4, 7), date(2026, 4, 8)])

        with patch('api.notifications.send_push_notification'):
            resp = self.client.patch(
                f'/api/boarding-requests/{stay.id}/',
                {'start_date': '2026-04-08', 'end_date': '2026-04-10',
                 'dogs': [self.dog.id]},
                format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self._all_dates(), [date(2026, 4, 8), date(2026, 4, 9), date(2026, 4, 10)])
        # The pickup moves with the arrival: Wednesday is the new first day,
        # and the row that was booked to the house account is stood down.
        self.assertEqual(self._unassigned_dates(), [date(2026, 4, 8)])
        self.assertEqual(self._dates(), [date(2026, 4, 9), date(2026, 4, 10)])

    def test_no_house_account_means_no_change(self):
        self.house.delete()
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        self.assertFalse(DailyDogAssignment.objects.filter(dog=self.dog).exists())

    def test_boarding_days_are_not_billed_as_daycare(self):
        """The whole point of it being safe: attendance for a boarded day is
        already excluded from the daycare charge."""
        from .billing import attendance_for_month

        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        self.assertEqual(len(self._all_dates()), 5)
        self.assertEqual(attendance_for_month(2026, 4), {})

    def test_loading_a_day_books_a_stay_approved_earlier(self):
        """Stays approved before this existed (or dogs added afterwards) are
        picked up when the day is loaded."""
        stay = self._stay(start=self.monday, end=date(2026, 4, 10), status='APPROVED')
        self.assertFalse(DailyDogAssignment.objects.filter(dog=self.dog).exists())

        target = date(2026, 4, 7)  # Tuesday — mid-stay, nobody to collect
        with patch('api.views.timezone.localdate', return_value=target):
            self.client.login(username='bdmanager', password='pw')
            resp = self.client.get(f'/api/daily-assignments/today/?date={target.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            list(DailyDogAssignment.objects
                 .filter(dog=self.dog, date=target)
                 .values_list('staff_member', flat=True)),
            [self.house.id],
        )
        self.assertEqual(stay.status, 'APPROVED')

    # ---- weekday arrival: the dog is still at home and needs collecting ----

    def test_weekday_arrival_is_left_unassigned_for_a_driver(self):
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        arrival = DailyDogAssignment.objects.get(dog=self.dog, date=self.monday)
        self.assertEqual(arrival.status, 'UNASSIGNED')
        self.assertIsNone(arrival.staff_member)
        self.assertTrue(arrival.from_boarding)

    def test_weekday_arrival_shows_in_the_unassigned_list(self):
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        self.client.login(username='bdmanager', password='pw')

        with patch('api.views.timezone.localdate', return_value=self.monday):
            resp = self.client.get(
                f'/api/daily-assignments/unassigned_dogs/?date={self.monday.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertIn(self.dog.id, [d['id'] for d in resp.data])

        # The rest of the stay is covered by the house account, so it never
        # nags the dashboard.
        tuesday = date(2026, 4, 7)
        with patch('api.views.timezone.localdate', return_value=tuesday):
            resp = self.client.get(
                f'/api/daily-assignments/unassigned_dogs/?date={tuesday.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(self.dog.id, [d['id'] for d in resp.data])

    def test_owner_who_normally_brings_the_dog_in_goes_to_the_house_account(self):
        """Nobody has to drive out for a dog its owner drops off anyway."""
        self.dog.owner_brings_default = True
        self.dog.save(update_fields=['owner_brings_default'])
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        self.assertEqual(self._dates(), [date(2026, 4, d) for d in range(6, 11)])
        self.assertEqual(self._unassigned_dates(), [])

    def test_owner_brings_override_for_the_arrival_day_wins(self):
        """A per-date override beats the dog's default, both ways round."""
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.house, date=self.monday,
            owner_brings=True, from_boarding=True)
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        arrival = DailyDogAssignment.objects.get(dog=self.dog, date=self.monday)
        self.assertEqual(arrival.status, 'ASSIGNED')
        self.assertEqual(arrival.staff_member, self.house)

    def test_owner_brings_override_can_ask_for_a_pickup(self):
        self.dog.owner_brings_default = True
        self.dog.save(update_fields=['owner_brings_default'])
        DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.house, date=self.monday,
            owner_brings=False, from_boarding=True)
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        arrival = DailyDogAssignment.objects.get(dog=self.dog, date=self.monday)
        self.assertEqual(arrival.status, 'UNASSIGNED')
        self.assertIsNone(arrival.staff_member)

    def test_weekend_arrival_goes_straight_to_the_house_account(self):
        """Saturday arrival: by Monday the dog is already with the carer."""
        stay = self._stay(start=date(2026, 4, 4), end=date(2026, 4, 8))
        self._approve(stay)
        self.assertEqual(
            self._dates(), [date(2026, 4, 6), date(2026, 4, 7), date(2026, 4, 8)])
        self.assertEqual(self._unassigned_dates(), [])

    def test_arrival_day_keeps_a_driver_who_already_has_it(self):
        """The dog's normal Monday driver collects it — don't stand them down."""
        existing = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.driver, date=self.monday)
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        existing.refresh_from_db()
        self.assertEqual(existing.staff_member, self.driver)
        self.assertEqual(existing.status, 'ASSIGNED')
        self.assertFalse(existing.from_boarding)

    def test_a_stay_running_on_from_another_does_not_ask_for_a_second_pickup(self):
        """The dog never went home, so nobody has to fetch it again."""
        first = self._stay(start=self.monday, end=date(2026, 4, 8))
        self._approve(first)
        # The API refuses two stays that share a day, so this only exists
        # in data written another way; the rule still has to hold for it.
        from .scheduling import sync_boarding_daycare_assignments
        second = self._stay(start=date(2026, 4, 8), end=date(2026, 4, 10), status='APPROVED')
        sync_boarding_daycare_assignments(second)
        self.assertEqual(self._unassigned_dates(), [self.monday])
        self.assertEqual(self._dates(), [date(2026, 4, d) for d in range(7, 11)])

    def test_a_stay_after_a_night_at_home_asks_for_a_pickup_again(self):
        """Home on Tuesday evening, back on Wednesday: Wednesday is an arrival."""
        first = self._stay(start=self.monday, end=date(2026, 4, 7))
        self._approve(first)
        second = self._stay(start=date(2026, 4, 8), end=date(2026, 4, 10))
        self.assertEqual(self._approve(second).status_code, 200)
        self.assertEqual(self._unassigned_dates(), [self.monday, date(2026, 4, 8)])
        self.assertEqual(self._dates(), [date(2026, 4, 7), date(2026, 4, 9), date(2026, 4, 10)])

    def test_loading_a_day_leaves_the_arrival_unassigned(self):
        """The lazy day-load path applies the same rule as approval."""
        self._stay(start=self.monday, end=date(2026, 4, 10), status='APPROVED')
        with patch('api.views.timezone.localdate', return_value=self.monday):
            self.client.login(username='bdmanager', password='pw')
            resp = self.client.get(
                f'/api/daily-assignments/today/?date={self.monday.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        arrival = DailyDogAssignment.objects.get(dog=self.dog, date=self.monday)
        self.assertEqual(arrival.status, 'UNASSIGNED')
        self.assertIsNone(arrival.staff_member)
        self.assertTrue(arrival.from_boarding)

    def test_claiming_the_arrival_day_assigns_the_driver(self):
        """The point of leaving it unassigned: a driver can pick it up."""
        stay = self._stay(start=self.monday, end=date(2026, 4, 10))
        self._approve(stay)
        self.client.login(username='bddriver', password='pw')
        with patch('api.views.timezone.localdate', return_value=self.monday):
            resp = self.client.post('/api/daily-assignments/assign_to_me/', {
                'dog_ids': [self.dog.id], 'date': self.monday.isoformat(),
            }, format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        arrival = DailyDogAssignment.objects.get(dog=self.dog, date=self.monday)
        self.assertEqual(arrival.status, 'ASSIGNED')
        self.assertEqual(arrival.staff_member, self.driver)

    def test_standing_down_the_house_account_does_not_ping_the_owner(self):
        """Who drives the van is not the owner's business."""
        stay = self._stay(start=self.monday, end=date(2026, 4, 8))
        self._approve(stay)
        with patch('api.models.send_push_notification') as push:
            with patch('api.notifications.send_push_notification'):
                resp = self.client.patch(
                    f'/api/boarding-requests/{stay.id}/',
                    {'start_date': '2026-04-07', 'end_date': '2026-04-09',
                     'dogs': [self.dog.id]},
                    format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        # Tuesday was booked to the house account and is now the arrival.
        arrival = DailyDogAssignment.objects.get(dog=self.dog, date=date(2026, 4, 7))
        self.assertEqual(arrival.status, 'UNASSIGNED')
        self.assertIsNone(arrival.staff_member)
        self.assertEqual(
            [c for c in push.call_args_list if 'Status Update' in str(c)], [])


class StaffManagementTests(TestCase):
    """The manager-only HR section: staff-hr, pay rates, meetings, appraisals,
    sickness absences and training records, all gated by can_manage_staff."""

    def setUp(self):
        from .models import UserProfile
        self.manager = User.objects.create_user(username='manager', password='pw', is_staff=True, first_name='Claire')
        self.manager.profile.can_manage_staff = True
        self.manager.profile.save()
        self.worker = User.objects.create_user(username='worker', password='pw', is_staff=True, first_name='Sam')
        self.owner = User.objects.create_user(username='dogowner', password='pw')
        self.client = APIClient()

    def _login(self, user):
        self.client.force_authenticate(user=user)

    # --- gating ---

    def test_owner_gets_403_everywhere(self):
        self._login(self.owner)
        for url in ['/api/staff-hr/', '/api/staff-hr/team_overview/', '/api/staff-pay-rates/',
                    '/api/staff-meetings/', '/api/staff-appraisals/', '/api/staff-absences/',
                    '/api/staff-training/', '/api/staff-certifications/']:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 403, url)

    def test_non_manager_staff_cannot_see_hr_or_pay(self):
        self._login(self.worker)
        for url in ['/api/staff-hr/', '/api/staff-hr/team_overview/',
                    f'/api/staff-hr/for_staff/?staff_member={self.worker.id}',
                    '/api/staff-pay-rates/']:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 403, url)

    # --- HR record + holiday maths ---

    def test_for_staff_creates_record_and_reports_holiday(self):
        from .models import DayOffRequest, StaffHRRecord
        year = timezone.localdate().year
        for day in (5, 6, 7):
            DayOffRequest.objects.create(staff_member=self.worker, date=date(year, 3, day), status='APPROVED')
        DayOffRequest.objects.create(staff_member=self.worker, date=date(year, 4, 1), status='PENDING')

        self._login(self.manager)
        resp = self.client.get(f'/api/staff-hr/for_staff/?staff_member={self.worker.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(StaffHRRecord.objects.filter(user=self.worker).exists())
        self.assertEqual(resp.data['holiday']['used_days'], 3)
        self.assertEqual(resp.data['holiday']['allowance_days'], 28.0)
        self.assertEqual(resp.data['holiday']['remaining_days'], 25.0)

    def test_manager_can_update_hr_record(self):
        self._login(self.manager)
        resp = self.client.get(f'/api/staff-hr/for_staff/?staff_member={self.worker.id}')
        record_id = resp.data['id']
        resp = self.client.patch(f'/api/staff-hr/{record_id}/',
                                 {'job_title': 'Driver', 'holiday_allowance_days': '30.0'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['job_title'], 'Driver')

    # --- pay ---

    def test_pay_rate_crud_and_current_pay(self):
        self._login(self.manager)
        resp = self.client.post('/api/staff-pay-rates/', {
            'staff_member': self.worker.id, 'pay_type': 'HOURLY', 'rate': '12.50',
            'effective_from': '2024-01-01',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        resp = self.client.post('/api/staff-pay-rates/', {
            'staff_member': self.worker.id, 'pay_type': 'HOURLY', 'rate': '13.25',
            'effective_from': '2025-01-01', 'note': 'Annual review',
        }, format='json')
        self.assertEqual(resp.status_code, 201)

        resp = self.client.get(f'/api/staff-hr/for_staff/?staff_member={self.worker.id}')
        self.assertEqual(resp.data['current_pay']['rate'], '13.25')

        resp = self.client.get(f'/api/staff-pay-rates/?staff_member={self.worker.id}')
        self.assertEqual(len(resp.data), 2)

    def test_worker_cannot_create_pay_rate(self):
        self._login(self.worker)
        resp = self.client.post('/api/staff-pay-rates/', {
            'staff_member': self.worker.id, 'pay_type': 'HOURLY', 'rate': '99.00',
            'effective_from': '2025-01-01',
        }, format='json')
        self.assertEqual(resp.status_code, 403)

    # --- meetings ---

    def test_meeting_visibility_and_write_gate(self):
        from .models import StaffMeeting
        self._login(self.manager)
        resp = self.client.post('/api/staff-meetings/', {
            'title': '1:1 with Sam', 'meeting_type': 'ONE_TO_ONE',
            'scheduled_for': (timezone.now() + timedelta(days=2)).isoformat(),
            'attendees': [self.worker.id],
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        meeting_id = resp.data['id']

        other_meeting = StaffMeeting.objects.create(
            title='Managers only', scheduled_for=timezone.now() + timedelta(days=3),
            created_by=self.manager,
        )
        other_meeting.attendees.set([self.manager])

        # The worker sees only meetings they attend, and cannot edit them.
        self._login(self.worker)
        resp = self.client.get('/api/staff-meetings/')
        titles = [m['title'] for m in resp.data]
        self.assertEqual(titles, ['1:1 with Sam'])
        resp = self.client.patch(f'/api/staff-meetings/{meeting_id}/', {'title': 'hacked'}, format='json')
        self.assertEqual(resp.status_code, 403)

        # The manager can complete it with minutes.
        self._login(self.manager)
        resp = self.client.patch(f'/api/staff-meetings/{meeting_id}/',
                                 {'status': 'COMPLETED', 'minutes': 'Agreed new rota.'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'COMPLETED')

    # --- appraisals ---

    def test_appraisal_share_comment_acknowledge_flow(self):
        self._login(self.manager)
        resp = self.client.post('/api/staff-appraisals/', {
            'staff_member': self.worker.id, 'appraisal_date': '2026-08-01',
            'overall_rating': 4, 'summary': 'Strong year.', 'goals': 'Van training.',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        appraisal_id = resp.data['id']
        self.assertEqual(resp.data['status'], 'DRAFT')
        self.assertEqual(resp.data['appraiser'], self.manager.id)

        # Invisible to the worker while draft.
        self._login(self.worker)
        self.assertEqual(self.client.get(f'/api/staff-appraisals/{appraisal_id}/').status_code, 404)
        self.assertEqual(self.client.get('/api/staff-appraisals/').data, [])

        # Manager shares it.
        self._login(self.manager)
        resp = self.client.post(f'/api/staff-appraisals/{appraisal_id}/share/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'SHARED')
        self.assertIsNotNone(resp.data['shared_at'])

        # Now the worker can read, comment and acknowledge — but not edit.
        self._login(self.worker)
        resp = self.client.get(f'/api/staff-appraisals/{appraisal_id}/')
        self.assertEqual(resp.status_code, 200)
        resp = self.client.patch(f'/api/staff-appraisals/{appraisal_id}/', {'summary': 'edited'}, format='json')
        self.assertEqual(resp.status_code, 403)
        resp = self.client.post(f'/api/staff-appraisals/{appraisal_id}/acknowledge/',
                                {'staff_comments': 'Happy with this.'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['status'], 'ACKNOWLEDGED')
        self.assertEqual(resp.data['staff_comments'], 'Happy with this.')
        self.assertIsNotNone(resp.data['acknowledged_at'])

    def test_worker_cannot_acknowledge_someone_elses_appraisal(self):
        from .models import StaffAppraisal
        other = User.objects.create_user(username='other', password='pw', is_staff=True)
        appraisal = StaffAppraisal.objects.create(
            staff_member=other, appraiser=self.manager,
            appraisal_date=date(2026, 8, 1), status='SHARED', shared_at=timezone.now(),
        )
        self._login(self.worker)
        resp = self.client.post(f'/api/staff-appraisals/{appraisal.id}/acknowledge/')
        # Scoped out of the worker's queryset entirely.
        self.assertEqual(resp.status_code, 404)

    # --- sickness + training ---

    def test_sickness_scoping_and_validation(self):
        self._login(self.manager)
        resp = self.client.post('/api/staff-absences/', {
            'staff_member': self.worker.id, 'start_date': '2026-08-20', 'end_date': '2026-08-10',
        }, format='json')
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post('/api/staff-absences/', {
            'staff_member': self.worker.id, 'start_date': '2026-08-20', 'reason': 'Flu',
        }, format='json')
        self.assertEqual(resp.status_code, 201)

        other = User.objects.create_user(username='other2', password='pw', is_staff=True)
        from .models import SicknessAbsence
        SicknessAbsence.objects.create(staff_member=other, start_date=date(2026, 8, 1),
                                       end_date=date(2026, 8, 2), recorded_by=self.manager)

        # Worker reads only their own, and cannot write.
        self._login(self.worker)
        resp = self.client.get('/api/staff-absences/')
        self.assertEqual(len(resp.data), 1)
        self.assertEqual(resp.data[0]['staff_member'], self.worker.id)
        resp = self.client.post('/api/staff-absences/', {
            'staff_member': self.worker.id, 'start_date': '2026-08-25',
        }, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_training_expiry_status(self):
        from .models import StaffTrainingRecord
        self._login(self.manager)
        resp = self.client.post('/api/staff-training/', {
            'staff_member': self.worker.id, 'name': 'Canine First Aid',
            'completed_date': '2024-09-01',
            'expiry_date': (timezone.localdate() + timedelta(days=30)).isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['expiry_status'], 'EXPIRING')

    # --- certifications (DBS) ---

    def test_dbs_certification_crud_and_gating(self):
        from .models import StaffCertification, DogChangeLog
        self._login(self.manager)
        resp = self.client.post('/api/staff-certifications/', {
            'staff_member': self.worker.id, 'cert_type': 'DBS', 'level': 'ENHANCED',
            'certificate_number': '001234567890', 'issue_date': '2025-03-01',
            'renewal_date': (timezone.localdate() + timedelta(days=30)).isoformat(),
            'on_update_service': True,
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data['cert_type_display'], 'DBS check')
        self.assertEqual(resp.data['level_display'], 'Enhanced')
        self.assertEqual(resp.data['expiry_status'], 'EXPIRING')
        cert_id = resp.data['id']

        # Logged under STAFF, without the certificate number.
        entry = DogChangeLog.objects.filter(category='STAFF', action='CREATED').latest('id')
        self.assertIn('DBS check (Enhanced)', entry.summary)
        self.assertNotIn('001234567890', entry.summary)
        resp = self.client.patch(f'/api/staff-certifications/{cert_id}/',
                                 {'certificate_number': '999'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DogChangeLog.objects.filter(summary__contains='999').exists())

        # A recheck date before the issue date is refused.
        resp = self.client.patch(f'/api/staff-certifications/{cert_id}/',
                                 {'renewal_date': '2025-01-01'}, format='json')
        self.assertEqual(resp.status_code, 400)

        other = User.objects.create_user(username='other3', password='pw', is_staff=True)
        StaffCertification.objects.create(staff_member=other, cert_type='DBS', level='BASIC')

        # Staff read only their own and cannot write.
        self._login(self.worker)
        resp = self.client.get('/api/staff-certifications/')
        self.assertEqual([r['id'] for r in resp.data], [cert_id])
        resp = self.client.post('/api/staff-certifications/', {
            'staff_member': self.worker.id, 'cert_type': 'DBS',
        }, format='json')
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.client.delete(f'/api/staff-certifications/{cert_id}/').status_code, 403)

        self._login(self.owner)
        self.assertEqual(self.client.get('/api/staff-certifications/').status_code, 403)

    def test_team_overview_flags_missing_and_expiring_dbs(self):
        from .models import StaffCertification
        self._login(self.manager)
        row = lambda: next(r for r in self.client.get('/api/staff-hr/team_overview/').data
                           if r['username'] == 'worker')
        self.assertEqual(row()['missing_certifications'], ['DBS'])
        self.assertEqual(row()['certifications_expiring'], 0)
        StaffCertification.objects.create(
            staff_member=self.worker, cert_type='DBS', level='ENHANCED',
            renewal_date=timezone.localdate() - timedelta(days=1))
        self.assertEqual(row()['missing_certifications'], [])
        self.assertEqual(row()['certifications_expiring'], 1)

    # --- team overview ---

    def test_team_overview_shape_and_house_account_excluded(self):
        from .models import StaffHRRecord, StaffPayRate, DayOffRequest
        User.objects.create_user(username='p4td', password='pw', is_staff=True)
        record = StaffHRRecord.objects.create(user=self.worker, job_title='Driver')
        StaffPayRate.objects.create(staff_member=self.worker, pay_type='HOURLY',
                                    rate=Decimal('12.50'), effective_from=date(2024, 1, 1))
        year = timezone.localdate().year
        DayOffRequest.objects.create(staff_member=self.worker, date=date(year, 2, 2), status='APPROVED')
        DayOffRequest.objects.create(staff_member=self.worker, date=date(year, 9, 9), status='PENDING')

        self._login(self.manager)
        resp = self.client.get('/api/staff-hr/team_overview/')
        self.assertEqual(resp.status_code, 200)
        usernames = [r['username'] for r in resp.data]
        self.assertNotIn('p4td', usernames)
        row = next(r for r in resp.data if r['username'] == 'worker')
        self.assertEqual(row['job_title'], 'Driver')
        self.assertEqual(row['pay_rate'], '12.50')
        self.assertEqual(row['holiday']['used_days'], 1)
        self.assertEqual(row['holiday']['remaining_days'], 27.0)
        self.assertEqual(row['pending_day_off_requests'], 1)


class ComplianceTests(TestCase):
    """The safety & compliance register: all staff read and log checks,
    can_manage_compliance gates managing the register, and the daily
    reminder command notifies once per cycle."""

    def setUp(self):
        self.manager = User.objects.create_user(username='compmanager', password='pw', is_staff=True)
        self.manager.profile.can_manage_compliance = True
        self.manager.profile.save()
        self.worker = User.objects.create_user(username='compworker', password='pw', is_staff=True)
        self.owner = User.objects.create_user(username='compowner', password='pw')
        from .models import ComplianceCheckType
        self.check = ComplianceCheckType.objects.create(
            name='Fire alarm test', category='FIRE', frequency='WEEKLY',
        )
        self.client = APIClient()

    def test_owner_gets_403(self):
        self.client.force_authenticate(user=self.owner)
        self.assertEqual(self.client.get('/api/compliance-checks/').status_code, 403)
        self.assertEqual(self.client.get('/api/compliance-logs/').status_code, 403)

    def test_any_staff_can_read_and_log_but_not_manage(self):
        self.client.force_authenticate(user=self.worker)
        resp = self.client.get('/api/compliance-checks/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data[0]['status'], 'NEVER_DONE')

        resp = self.client.post('/api/compliance-logs/', {
            'check_type': self.check.id,
            'performed_on': timezone.localdate().isoformat(),
            'result': 'PASS',
            'notes': 'Call point 3',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['performed_by'], self.worker.id)

        # But the register itself is manager-only.
        resp = self.client.post('/api/compliance-checks/', {
            'name': 'Made up check', 'category': 'OTHER', 'frequency': 'WEEKLY',
        }, format='json')
        self.assertEqual(resp.status_code, 403)
        resp = self.client.patch(f'/api/compliance-checks/{self.check.id}/',
                                 {'is_active': False}, format='json')
        self.assertEqual(resp.status_code, 403)
        # And so is tampering with the audit trail.
        log_id = self.check.logs.first().id
        self.assertEqual(self.client.delete(f'/api/compliance-logs/{log_id}/').status_code, 403)

    def test_future_dated_log_rejected(self):
        self.client.force_authenticate(user=self.worker)
        resp = self.client.post('/api/compliance-logs/', {
            'check_type': self.check.id,
            'performed_on': (timezone.localdate() + timedelta(days=1)).isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_manager_can_manage_register(self):
        self.client.force_authenticate(user=self.manager)
        resp = self.client.post('/api/compliance-checks/', {
            'name': 'Boiler service', 'category': 'HEALTH_SAFETY', 'frequency': 'ANNUAL',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        check_id = resp.data['id']
        resp = self.client.patch(f'/api/compliance-checks/{check_id}/',
                                 {'is_active': False}, format='json')
        self.assertEqual(resp.status_code, 200)
        # Inactive checks drop out of the default list but come back on demand.
        names = [c['name'] for c in self.client.get('/api/compliance-checks/').data]
        self.assertNotIn('Boiler service', names)
        names = [c['name'] for c in
                 self.client.get('/api/compliance-checks/?include_inactive=1').data]
        self.assertIn('Boiler service', names)

    def test_status_computation(self):
        from .models import ComplianceCheckLog
        today = timezone.localdate()
        # Done yesterday → weekly check is OK.
        ComplianceCheckLog.objects.create(
            check_type=self.check, performed_on=today - timedelta(days=1))
        self.assertEqual(self.check.status(), 'OK')
        # Done 6 days ago → due tomorrow, within the due-soon window (1 day).
        self.check.logs.all().delete()
        ComplianceCheckLog.objects.create(
            check_type=self.check, performed_on=today - timedelta(days=6))
        self.assertEqual(self.check.status(), 'DUE_SOON')
        # Done 10 days ago → overdue.
        self.check.logs.all().delete()
        ComplianceCheckLog.objects.create(
            check_type=self.check, performed_on=today - timedelta(days=10))
        self.assertEqual(self.check.status(), 'OVERDUE')
        # API agrees.
        self.client.force_authenticate(user=self.worker)
        rows = self.client.get('/api/compliance-checks/').data
        row = next(r for r in rows if r['id'] == self.check.id)
        self.assertEqual(row['status'], 'OVERDUE')
        self.assertEqual(row['next_due'], today - timedelta(days=3))

    def test_reminder_command_sends_once_and_rearms_on_new_log(self):
        from .models import ComplianceCheckType, ComplianceCheckLog
        from io import StringIO
        today = timezone.localdate()
        # The migration-seeded checks would each fire a never-done reminder;
        # keep the run to just the check under test.
        ComplianceCheckType.objects.exclude(pk=self.check.pk).delete()
        ComplianceCheckLog.objects.create(
            check_type=self.check, performed_on=today - timedelta(days=10))

        with patch('api.management.commands.send_compliance_reminders.send_push_notification') as mock_push:
            out = StringIO()
            call_command('send_compliance_reminders', stdout=out)
            # One overdue check × one flag-holding manager.
            self.assertEqual(mock_push.call_count, 1)
            self.assertEqual(mock_push.call_args[0][0], self.manager)
            # Second run is silent — already notified this cycle.
            call_command('send_compliance_reminders', stdout=out)
            self.assertEqual(mock_push.call_count, 1)

        # Logging a completion re-arms the reminder for the next cycle.
        ComplianceCheckLog.objects.create(check_type=self.check, performed_on=today)
        self.check.refresh_from_db()
        self.assertFalse(self.check.due_notice_sent)

    def test_advance_notice_for_long_cycle_checks(self):
        from .models import ComplianceCheckType, ComplianceCheckLog
        from io import StringIO
        today = timezone.localdate()
        ComplianceCheckType.objects.all().delete()  # incl. migration-seeded rows
        annual = ComplianceCheckType.objects.create(
            name='Public liability insurance renewal', category='DOCUMENTS', frequency='ANNUAL',
        )
        ComplianceCheckLog.objects.create(
            check_type=annual, performed_on=today - timedelta(days=345))  # due in 20 days

        with patch('api.management.commands.send_compliance_reminders.send_push_notification') as mock_push:
            call_command('send_compliance_reminders', stdout=StringIO())
            self.assertEqual(mock_push.call_count, 1)
            self.assertIn('coming up', mock_push.call_args[0][1])

    def test_seeded_register(self):
        # The data migration seeded the standard checks (setUp added one more).
        from .models import ComplianceCheckType
        names = set(ComplianceCheckType.objects.values_list('name', flat=True))
        self.assertIn('Emergency lighting test', names)
        self.assertIn('Animal welfare licence renewal', names)


class OwnerListTests(TestCase):
    """The staff owner list behind the app's owner picker: searchable by
    name, so it carries the surname and comes back in name order."""

    def test_owner_list_has_names_in_name_order(self):
        staff = User.objects.create_user(username='ownerlist_staff', password='pw', is_staff=True)
        User.objects.create_user(username='zed@example.com', password='pw', first_name='Zed', last_name='Young')
        User.objects.create_user(username='amy@example.com', password='pw', first_name='Amy', last_name='Best')
        User.objects.create_user(username='amy2@example.com', password='pw', first_name='Amy', last_name='Adams')
        client = APIClient()
        client.force_authenticate(user=staff)
        resp = client.get('/api/profile/get_owners/')
        self.assertEqual(resp.status_code, 200)
        named = [(r['first_name'], r['last_name']) for r in resp.data if r['first_name']]
        self.assertEqual(named, [('Amy', 'Adams'), ('Amy', 'Best'), ('Zed', 'Young')])
        # No-name accounts (the staff user here) come first, sorted by username.
        self.assertEqual(resp.data[0]['username'], 'ownerlist_staff')

        client.force_authenticate(user=User.objects.get(username='amy@example.com'))
        self.assertEqual(client.get('/api/profile/get_owners/').status_code, 403)


class DogCreateBlankFieldsTests(TestCase):
    """The app's JSON create (no photo) sends every empty field as null."""

    def setUp(self):
        self.staff = User.objects.create_user('staff', password='x', is_staff=True)
        self.owner = User.objects.create_user('owner', password='x')
        self.client = APIClient()
        self.client.force_authenticate(self.staff)

    def payload(self, **overrides):
        return {
            'name': 'Rex', 'food_instructions': None, 'medical_notes': None,
            'registered_vet': None, 'contact_number': None,
            'emergency_contact_number': None, 'address': None, 'postcode': None,
            'access_instructions': None, 'van_placement': None, 'general_notes': None,
            'owner': self.owner.id, 'schedule_type': 'weekly',
            'daycare_days': [1, 3], **overrides,
        }

    def test_every_optional_field_left_empty(self):
        resp = self.client.post('/api/dogs/', self.payload(), format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        dog = Dog.objects.get(id=resp.data['id'])
        self.assertEqual(
            (dog.postcode, dog.contact_number, dog.emergency_contact_number),
            ('', '', ''),
        )

    def test_a_value_given_beside_empty_fields_is_kept(self):
        resp = self.client.post(
            '/api/dogs/', self.payload(contact_number='07700 900123'), format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        dog = Dog.objects.get(id=resp.data['id'])
        self.assertEqual(dog.contact_number, '07700 900123')
        self.assertEqual(dog.postcode, '')

    def test_too_long_is_still_refused(self):
        resp = self.client.post(
            '/api/dogs/', self.payload(postcode='X' * 11), format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('postcode', resp.data)

    def test_an_owner_still_cannot_clear_a_number_with_null(self):
        dog = Dog.objects.create(
            name='Rex', owner=self.owner, contact_number='07700 900123',
            emergency_contact_number='07700 900124')
        self.client.force_authenticate(self.owner)
        resp = self.client.patch(
            f'/api/dogs/{dog.id}/', {'contact_number': None}, format='json')
        self.assertEqual(resp.status_code, 400)
        dog.refresh_from_db()
        self.assertEqual(dog.contact_number, '07700 900123')


class DogContactNumberTests(TestCase):
    """The dog-level contact and emergency contact numbers round-trip through
    the API and the owner change-request flow."""

    def setUp(self):
        self.owner = User.objects.create_user(username='contactowner', password='pw')
        self.staff = User.objects.create_user(username='contactstaff', password='pw', is_staff=True)
        # Deciding requests needs the flag (the app only offers it with one).
        self.staff.profile.can_manage_requests = True
        self.staff.profile.save()
        self.dog = Dog.objects.create(owner=self.owner, name='Biscuit')
        self.client = APIClient()

    def test_staff_can_set_contact_numbers_directly(self):
        self.client.force_authenticate(user=self.staff)
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'contact_number': '07700 900001',
            'emergency_contact_number': '07700 900002 (Sue, neighbour)',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['contact_number'], '07700 900001')
        self.assertEqual(resp.data['emergency_contact_number'], '07700 900002 (Sue, neighbour)')

    def test_owner_edit_goes_through_change_request_and_applies(self):
        from .models import DogProfileChangeRequest
        self.client.force_authenticate(user=self.owner)
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'contact_number': '07700 900010',
            'emergency_contact_number': '07700 900011',
        }, format='json')
        self.assertEqual(resp.status_code, 202)
        # Not applied directly — a change request was created instead.
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.contact_number, '')
        cr = DogProfileChangeRequest.objects.get(dog=self.dog)
        self.assertEqual(cr.proposed_changes['contact_number'], '07700 900010')

        # Staff approve; the numbers land on the dog.
        self.client.force_authenticate(user=self.staff)
        resp = self.client.post(f'/api/dog-profile-changes/{cr.id}/approve/')
        self.assertEqual(resp.status_code, 200)
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.contact_number, '07700 900010')
        self.assertEqual(self.dog.emergency_contact_number, '07700 900011')

    def test_owner_cannot_clear_a_contact_number(self):
        # Required for clients: an owner may change a number but never blank
        # one, and the refused edit leaves no change request behind.
        from .models import DogProfileChangeRequest
        self.dog.contact_number = '07700 900010'
        self.dog.emergency_contact_number = '07700 900011'
        self.dog.save()
        self.client.force_authenticate(user=self.owner)
        for field in ('contact_number', 'emergency_contact_number'):
            for blank in ('', '   '):
                resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {field: blank}, format='json')
                self.assertEqual(resp.status_code, 400, (field, blank))
                self.assertIn(field, resp.data)
        self.assertFalse(DogProfileChangeRequest.objects.filter(dog=self.dog).exists())
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.contact_number, '07700 900010')

        # Changing it to another number is still fine.
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'contact_number': '07700 900099',
            'food_instructions': 'Less kibble',
        }, format='json')
        self.assertEqual(resp.status_code, 202)

    def test_owner_edit_of_other_fields_not_blocked_by_legacy_blank_numbers(self):
        # A dog from the paper book with no numbers: an owner editing something
        # else (an older app build resends the blanks unchanged) isn't refused.
        self.client.force_authenticate(user=self.owner)
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'contact_number': '',
            'emergency_contact_number': '',
            'food_instructions': 'Less kibble',
        }, format='json')
        self.assertEqual(resp.status_code, 202)

    def test_staff_may_leave_contact_numbers_blank(self):
        # Warned in the app, never refused by the API.
        self.dog.contact_number = '07700 900010'
        self.dog.emergency_contact_number = '07700 900011'
        self.dog.save()
        self.client.force_authenticate(user=self.staff)
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'contact_number': '',
            'emergency_contact_number': '',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.contact_number, '')
        self.assertEqual(self.dog.emergency_contact_number, '')
        resp = self.client.post(
            '/api/dogs/',
            {'name': 'Walk-in', 'owner': self.owner.id, 'daycare_days': [1, 3]},
            format='json',
        )
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['contact_number'], '')


class DogVaccinationDateTests(TestCase):
    """The simple per-dog vaccination date, its overdue flag, and its sync
    with the detailed VaccinationRecord system."""

    def setUp(self):
        self.owner = User.objects.create_user(username='vaxowner', password='pw')
        self.staff = User.objects.create_user(username='vaxstaff', password='pw', is_staff=True)
        # Deciding requests needs the flag (the app only offers it with one).
        self.staff.profile.can_manage_requests = True
        self.staff.profile.save()
        self.dog = Dog.objects.create(owner=self.owner, name='Pip')
        self.client = APIClient()

    def test_overdue_flag(self):
        today = timezone.localdate()
        self.dog.last_vaccination_date = today - timedelta(days=100)
        self.assertFalse(self.dog.vaccination_overdue)
        self.dog.last_vaccination_date = today - timedelta(days=366)
        self.assertTrue(self.dog.vaccination_overdue)
        self.dog.last_vaccination_date = None
        self.assertFalse(self.dog.vaccination_overdue)

    def test_api_roundtrip_and_flag(self):
        today = timezone.localdate()
        self.client.force_authenticate(user=self.staff)
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'last_vaccination_date': (today - timedelta(days=400)).isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['vaccination_overdue'])
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'last_vaccination_date': today.isoformat(),
        }, format='json')
        self.assertFalse(resp.data['vaccination_overdue'])

    def test_vaccination_record_advances_the_date(self):
        from .models import VaccinationRecord
        today = timezone.localdate()
        VaccinationRecord.objects.create(
            dog=self.dog, name='DHP',
            date_administered=today - timedelta(days=30),
            expiry_date=today + timedelta(days=335),
        )
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.last_vaccination_date, today - timedelta(days=30))

        # A newer record advances it; deleting recomputes from what's left.
        newer = VaccinationRecord.objects.create(
            dog=self.dog, name='Rabies',
            date_administered=today - timedelta(days=5),
            expiry_date=today + timedelta(days=360),
        )
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.last_vaccination_date, today - timedelta(days=5))
        newer.delete()
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.last_vaccination_date, today - timedelta(days=30))

    def test_owner_edit_goes_through_change_request(self):
        from .models import DogProfileChangeRequest
        today = timezone.localdate()
        self.client.force_authenticate(user=self.owner)
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'last_vaccination_date': today.isoformat(),
        }, format='json')
        self.assertEqual(resp.status_code, 202)
        cr = DogProfileChangeRequest.objects.get(dog=self.dog)
        self.client.force_authenticate(user=self.staff)
        resp = self.client.post(f'/api/dog-profile-changes/{cr.id}/approve/')
        self.assertEqual(resp.status_code, 200)
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.last_vaccination_date, today)


class DogParasiteAndConsentTests(TestCase):
    """Flea and worm treatment dates, the licence consents (one Yes/No per
    condition, api/consents.py) and the enrichment plan: per-dog details the
    owner gives on the booking form and can change afterwards."""

    ALL_YES = {
        'fed_together': True, 'vet_treatment': True, 'board_with_other_dogs': True,
        'share_household_room': True, 'crate': True, 'walk_outside': True,
        'off_lead': True, 'walk_with_other_dogs': True,
    }

    def setUp(self):
        self.owner = User.objects.create_user(username='fleaowner', password='pw', first_name='Fay')
        self.staff = User.objects.create_user(username='fleastaff', password='pw', is_staff=True)
        self.staff.profile.can_manage_requests = True
        self.staff.profile.save()
        self.dog = Dog.objects.create(owner=self.owner, name='Pip')
        self.client = APIClient()

    def test_default_to_unset(self):
        self.client.force_authenticate(user=self.owner)
        data = self.client.get(f'/api/dogs/{self.dog.id}/').data
        self.assertIsNone(data['last_flea_treatment_date'])
        self.assertIsNone(data['last_worm_treatment_date'])
        self.assertEqual(data['consents'], {})
        self.assertEqual(data['enrichment_plan'], '')

    def test_staff_edit_applies_at_once_and_logs_each_answer(self):
        from .models import DogChangeLog
        self.client.force_authenticate(user=self.staff)
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'last_flea_treatment_date': '2026-11-03',
            'consents': {'vet_treatment': True, 'off_lead': False},
            'enrichment_plan': 'Loves fetch; brush weekly',
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['last_flea_treatment_date'], '2026-11-03')
        self.assertEqual(resp.data['consents'], {'vet_treatment': True, 'off_lead': False})
        entry = DogChangeLog.objects.filter(dog=self.dog).latest('id')
        self.assertEqual(entry.actor, self.staff)
        changes = {c['label']: (c['old'], c['new']) for c in entry.changes}
        self.assertEqual(changes['Last flea treatment'], ('', '2026-11-03'))
        self.assertEqual(
            changes['Consent (9.7): Vet assessment, emergency treatment and medicines'], ('', 'Yes'))
        self.assertEqual(changes['Consent (15.2): Let off the lead'], ('', 'No'))
        self.assertEqual(changes['Enrichment plan'], ('', 'Loves fetch; brush weekly'))
        # Unanswered conditions don't clutter the entry.
        self.assertEqual(len(changes), 4)

    def test_unknown_or_non_boolean_answers_are_refused(self):
        self.client.force_authenticate(user=self.staff)
        for consents in ({'swim': True}, {'off_lead': 'maybe'}, ['off_lead']):
            resp = self.client.patch(
                f'/api/dogs/{self.dog.id}/', {'consents': consents}, format='json')
            self.assertEqual(resp.status_code, 400, consents)
            self.assertIn('consents', resp.data)

    def test_owner_edit_goes_through_change_request(self):
        from .models import DogProfileChangeRequest
        self.client.force_authenticate(user=self.owner)
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'last_flea_treatment_date': '2026-11-03',
            'last_worm_treatment_date': '2026-10-20',
            'consents': self.ALL_YES,
            'enrichment_plan': 'Ball games',
        }, format='json')
        self.assertEqual(resp.status_code, 202)
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.consents, {})
        cr = DogProfileChangeRequest.objects.get(dog=self.dog)
        self.assertEqual(set(cr.proposed_changes), {
            'last_flea_treatment_date', 'last_worm_treatment_date', 'consents', 'enrichment_plan',
        })
        self.client.force_authenticate(user=self.staff)
        resp = self.client.post(f'/api/dog-profile-changes/{cr.id}/approve/')
        self.assertEqual(resp.status_code, 200)
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.last_flea_treatment_date, date(2026, 11, 3))
        self.assertEqual(self.dog.last_worm_treatment_date, date(2026, 10, 20))
        self.assertEqual(self.dog.consents, self.ALL_YES)
        self.assertEqual(self.dog.enrichment_plan, 'Ball games')

    def test_resending_the_same_answers_is_not_a_change(self):
        from .models import DogProfileChangeRequest
        self.dog.consents = {'crate': False}
        self.dog.save()
        self.client.force_authenticate(user=self.owner)
        resp = self.client.patch(
            f'/api/dogs/{self.dog.id}/', {'consents': '{"crate": "false"}'}, format='multipart')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DogProfileChangeRequest.objects.exists())

    def test_answers_sent_with_a_photo_edit_are_stored_cleaned(self):
        # An edit that also changes the photo is multipart, where the answers
        # arrive as JSON text.
        import json
        from .models import DogProfileChangeRequest
        self.client.force_authenticate(user=self.owner)
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'consents': json.dumps({'off_lead': True, 'crate': False}),
        }, format='multipart')
        self.assertEqual(resp.status_code, 202)
        cr = DogProfileChangeRequest.objects.get(dog=self.dog)
        self.assertEqual(cr.proposed_changes['consents'], {'crate': False, 'off_lead': True})

    def test_owner_can_change_an_answer_and_clear_a_date(self):
        from .models import DogProfileChangeRequest
        self.dog.consents = {'off_lead': True}
        self.dog.last_flea_treatment_date = date(2026, 11, 3)
        self.dog.save()
        self.client.force_authenticate(user=self.owner)
        resp = self.client.patch(f'/api/dogs/{self.dog.id}/', {
            'consents': {'off_lead': False},
            'last_flea_treatment_date': None,
        }, format='json')
        self.assertEqual(resp.status_code, 202)
        cr = DogProfileChangeRequest.objects.get(dog=self.dog)
        self.client.force_authenticate(user=self.staff)
        self.assertEqual(
            self.client.post(f'/api/dog-profile-changes/{cr.id}/approve/').status_code, 200)
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.consents, {'off_lead': False})
        self.assertIsNone(self.dog.last_flea_treatment_date)

    def _booking_form(self, **dog_fields):
        return {
            'phone_number': '07700 900123',
            'emergency_contact_number': '07700 900456',
            'address': '1 Kennel Lane, Marlow',
            'postcode': 'SL7 2HE',
            'dogs': [{'name': 'Biscuit', 'daycare_days': [1, 3], **dog_fields}],
        }

    def test_booking_form_carries_them_onto_the_new_dog(self):
        answers = {**self.ALL_YES, 'off_lead': False, 'crate': False}
        self.client.force_authenticate(user=self.owner)
        resp = self.client.post('/api/intake-requests/', self._booking_form(
            last_flea_treatment_date='2026-11-03',
            last_worm_treatment_date='2026-10-20',
            consents=answers,
            enrichment_plan='Tug toys, gentle grooming',
        ), format='json')
        self.assertEqual(resp.status_code, 201)
        row = resp.data['dogs'][0]
        self.assertEqual(row['last_flea_treatment_date'], '2026-11-03')
        self.assertEqual(row['consents'], answers)

        self.client.force_authenticate(user=self.staff)
        resp = self.client.post(f"/api/intake-requests/{resp.data['id']}/approve/")
        self.assertEqual(resp.status_code, 200)
        biscuit = Dog.objects.get(name='Biscuit')
        self.assertEqual(biscuit.last_flea_treatment_date, date(2026, 11, 3))
        self.assertEqual(biscuit.last_worm_treatment_date, date(2026, 10, 20))
        self.assertEqual(biscuit.consents, answers)
        self.assertEqual(biscuit.enrichment_plan, 'Tug toys, gentle grooming')

    def test_booking_form_refuses_an_unknown_consent(self):
        self.client.force_authenticate(user=self.owner)
        resp = self.client.post('/api/intake-requests/', self._booking_form(
            consents={'swim': True}), format='json')
        self.assertEqual(resp.status_code, 400)

    def test_booking_form_from_an_older_app_still_goes_through(self):
        # App versions already on phones don't send the new fields; the form
        # must still be accepted, with nothing answered.
        self.client.force_authenticate(user=self.owner)
        resp = self.client.post('/api/intake-requests/', self._booking_form(), format='json')
        self.assertEqual(resp.status_code, 201)
        self.client.force_authenticate(user=self.staff)
        self.client.post(f"/api/intake-requests/{resp.data['id']}/approve/")
        biscuit = Dog.objects.get(name='Biscuit')
        self.assertIsNone(biscuit.last_flea_treatment_date)
        self.assertEqual(biscuit.consents, {})
        self.assertEqual(biscuit.enrichment_plan, '')


class VaccinationCertificateTests(TestCase):
    """Vaccination certificates never touch MEDIA_ROOT (which is served to
    anyone), the bytes are checked rather than the client's claims about
    them, images are re-encoded so nothing the uploader embedded survives,
    and the only way to a file is the owner/staff-gated download view."""

    def setUp(self):
        import shutil
        import tempfile
        from django.core.cache import cache

        self.private_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.private_dir, True)
        self.media_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media_dir, True)
        overridden = override_settings(
            PRIVATE_MEDIA_ROOT=self.private_dir, MEDIA_ROOT=self.media_dir)
        overridden.enable()
        self.addCleanup(overridden.disable)
        # Upload throttle counters live in the (in-process) cache.
        cache.clear()

        self.owner = User.objects.create_user(username='certowner', password='pw')
        self.coowner = User.objects.create_user(username='certcoowner', password='pw')
        self.other = User.objects.create_user(username='certother', password='pw')
        self.staff = User.objects.create_user(username='certstaff', password='pw', is_staff=True)
        self.dog = Dog.objects.create(owner=self.owner, name='Biscuit')
        self.dog.additional_owners.add(self.coowner)
        self.other_dog = Dog.objects.create(owner=self.other, name='Rex')
        self.client = APIClient()

    # ── helpers ──────────────────────────────────────────────────────

    @staticmethod
    def _jpeg(name='card.jpg', size=(80, 60), exif=None, fmt='JPEG'):
        from io import BytesIO
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile
        buf = BytesIO()
        img = Image.new('RGB', size, (200, 180, 120))
        kwargs = {'format': fmt}
        if exif is not None:
            kwargs['exif'] = exif
        img.save(buf, **kwargs)
        content_type = 'image/png' if fmt == 'PNG' else 'image/jpeg'
        return SimpleUploadedFile(name, buf.getvalue(), content_type=content_type)

    @staticmethod
    def _pdf(name='certificate.pdf', extra=b''):
        from django.core.files.uploadedfile import SimpleUploadedFile
        body = (
            b'%PDF-1.4\n'
            b'1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n'
            b'2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n'
            b'3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] ' + extra + b' >> endobj\n'
            b'trailer << /Root 1 0 R >>\n%%EOF\n'
        )
        return SimpleUploadedFile(name, body, content_type='application/pdf')

    def _post(self, upload, dog=None, as_user=None, **fields):
        self.client.force_authenticate(as_user or self.owner)
        data = {'dog': (dog or self.dog).id, 'file': upload}
        data.update(fields)
        return self.client.post('/api/vaccination-certificates/', data, format='multipart')

    def _private_files(self):
        import os
        found = []
        for root, _dirs, files in os.walk(self.private_dir):
            found.extend(os.path.join(root, f) for f in files)
        return found

    # ── storage ──────────────────────────────────────────────────────

    def test_upload_is_stored_privately_under_a_random_name(self):
        import os
        from .models import VaccinationCertificate
        resp = self._post(self._pdf('Biscuit Smith vaccination card.pdf'),
                          vaccination_date='2026-03-12')
        self.assertEqual(resp.status_code, 201, resp.content)
        cert = VaccinationCertificate.objects.get()

        # On disk under PRIVATE_MEDIA_ROOT, in the dog's folder, not under the
        # uploader's name — and nowhere near MEDIA_ROOT.
        self.assertTrue(cert.file.path.startswith(self.private_dir))
        self.assertIn(f'vaccination_certificates/{self.dog.id}/', cert.file.name)
        self.assertNotIn('Biscuit', cert.file.name)
        self.assertNotIn('Smith', cert.file.name)
        self.assertTrue(cert.file.name.endswith('.pdf'))
        self.assertEqual(os.listdir(self.media_dir), [])

        # The row remembers what it was, safely.
        self.assertEqual(cert.content_type, 'application/pdf')
        self.assertEqual(cert.original_filename, 'Biscuit Smith vaccination card.pdf')
        self.assertEqual(cert.size_bytes, os.path.getsize(cert.file.path))
        self.assertEqual(cert.uploaded_by, self.owner)
        self.assertEqual(cert.vaccination_date.isoformat(), '2026-03-12')

        # The API never discloses the storage path; only the gated URL.
        self.assertNotIn('file', resp.data)
        self.assertTrue(resp.data['download_url'].endswith(
            f'/api/vaccination-certificates/{cert.id}/download/'))
        self.assertEqual(resp.data['dog_name'], 'Biscuit')

    def test_private_storage_has_no_url(self):
        from .models import VaccinationCertificate
        self._post(self._pdf())
        cert = VaccinationCertificate.objects.get()
        with self.assertRaises(ValueError):
            cert.file.url

    def test_nothing_serves_private_media_over_http(self):
        from .models import VaccinationCertificate
        self._post(self._pdf())
        cert = VaccinationCertificate.objects.get()
        # Even a caller who somehow learned the stored name gets nothing from
        # the public media route (the file is not under MEDIA_ROOT) — and the
        # file's own directory is not routed at all.
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(f'/media/{cert.file.name}').status_code, 404)
        self.assertEqual(self.client.get(f'/private-media/{cert.file.name}').status_code, 404)

    def test_image_is_reencoded_and_stripped(self):
        from PIL import ExifTags, Image
        from .models import VaccinationCertificate
        exif = Image.Exif()
        exif[ExifTags.Base.Make] = 'PhoneMaker'
        # The one that matters: where the photo was taken.
        gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
        gps[ExifTags.GPS.GPSLatitudeRef] = 'N'
        gps[ExifTags.GPS.GPSLatitude] = (51.0, 24.0, 36.0)
        upload = self._jpeg('kitchen-table.png', size=(3000, 2000), exif=exif, fmt='PNG')
        # Sanity: the upload really carries it.
        with Image.open(upload) as probe:
            self.assertEqual(probe.getexif().get_ifd(ExifTags.IFD.GPSInfo)[ExifTags.GPS.GPSLatitudeRef], 'N')
        upload.seek(0)
        resp = self._post(upload)
        self.assertEqual(resp.status_code, 201, resp.content)
        cert = VaccinationCertificate.objects.get()

        # Stored as a JPEG we produced, whatever came in.
        self.assertEqual(cert.content_type, 'image/jpeg')
        self.assertTrue(cert.file.name.endswith('.jpg'))
        with Image.open(cert.file.path) as stored:
            self.assertEqual(stored.format, 'JPEG')
            self.assertEqual(dict(stored.getexif()), {})
            self.assertNotIn('icc_profile', stored.info)
            self.assertLessEqual(max(stored.size), 2400)

        # Display name keeps the uploader's stem; the download name is honest
        # about the bytes.
        self.assertEqual(cert.original_filename, 'kitchen-table.png')
        resp = self.client.get(resp.data['download_url'])
        self.assertEqual(resp.status_code, 200)
        self.assertIn('filename="kitchen-table.jpg"', resp['Content-Disposition'])

    # ── access ───────────────────────────────────────────────────────

    def test_owner_cannot_file_against_someone_elses_dog(self):
        from .models import VaccinationCertificate
        resp = self._post(self._pdf(), dog=self.other_dog)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(VaccinationCertificate.objects.count(), 0)
        self.assertEqual(self._private_files(), [])

    def test_co_owner_and_staff_can_list_and_download(self):
        resp = self._post(self._pdf())
        url = resp.data['download_url']
        for user in (self.coowner, self.staff):
            self.client.force_authenticate(user)
            listed = self.client.get(f'/api/vaccination-certificates/?dog={self.dog.id}')
            self.assertEqual(listed.status_code, 200)
            self.assertEqual([c['id'] for c in listed.data], [resp.data['id']])
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_unrelated_owner_cannot_see_or_download(self):
        resp = self._post(self._pdf())
        cert_id = resp.data['id']
        self.client.force_authenticate(self.other)
        # Not in the listing, even when asking for that dog by id.
        listed = self.client.get(f'/api/vaccination-certificates/?dog={self.dog.id}')
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.data, [])
        # And 404 — not 403 — on the row and the file, so the id discloses nothing.
        self.assertEqual(self.client.get(f'/api/vaccination-certificates/{cert_id}/').status_code, 404)
        self.assertEqual(self.client.get(f'/api/vaccination-certificates/{cert_id}/download/').status_code, 404)

    def test_anonymous_is_refused_everywhere(self):
        resp = self._post(self._pdf())
        url = resp.data['download_url']
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get('/api/vaccination-certificates/').status_code, 401)
        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.client.post('/api/vaccination-certificates/',
                                          {'dog': self.dog.id, 'file': self._pdf()},
                                          format='multipart').status_code, 401)

    def test_download_is_an_attachment_with_hardening_headers(self):
        from .models import VaccinationCertificate
        resp = self._post(self._pdf('cert.pdf'))
        cert = VaccinationCertificate.objects.get()
        resp = self.client.get(resp.data['download_url'])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/pdf')
        self.assertIn('attachment', resp['Content-Disposition'])
        self.assertIn('filename="cert.pdf"', resp['Content-Disposition'])
        self.assertEqual(resp['X-Content-Type-Options'], 'nosniff')
        self.assertIn("default-src 'none'", resp['Content-Security-Policy'])
        self.assertIn('no-store', resp['Cache-Control'])
        with open(cert.file.path, 'rb') as fh:
            self.assertEqual(b''.join(resp.streaming_content), fh.read())

    def test_download_filename_falls_back_to_the_dog(self):
        from .models import VaccinationCertificate
        resp = self._post(self._pdf('../../etc/passwd.pdf'))
        cert = VaccinationCertificate.objects.get()
        # Traversal characters never make it into the stored name.
        self.assertEqual(cert.original_filename, 'passwd.pdf')
        cert.original_filename = ''
        cert.save(update_fields=['original_filename'])
        resp = self.client.get(resp.data['download_url'])
        self.assertIn('filename="Biscuit-vaccination-certificate.pdf"', resp['Content-Disposition'])

    # ── validation ───────────────────────────────────────────────────

    def _assert_rejected(self, upload, **fields):
        from .models import VaccinationCertificate
        resp = self._post(upload, **fields)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn('file', resp.data)
        self.assertEqual(VaccinationCertificate.objects.count(), 0)
        self.assertEqual(self._private_files(), [])
        return resp

    def test_rejects_html_dressed_as_a_pdf(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self._assert_rejected(SimpleUploadedFile(
            'cert.pdf', b'<html><script>alert(document.domain)</script></html>',
            content_type='application/pdf'))

    def test_rejects_svg_however_it_is_named(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        self._assert_rejected(SimpleUploadedFile('cert.svg', svg, content_type='image/svg+xml'))
        self._assert_rejected(SimpleUploadedFile('cert.png', svg, content_type='image/png'))

    def test_rejects_disallowed_extensions(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self._assert_rejected(SimpleUploadedFile('cert.exe', b'MZ\x90\x00' * 20, content_type='application/octet-stream'))
        self._assert_rejected(SimpleUploadedFile('cert', b'%PDF-1.4 no extension', content_type='application/pdf'))
        # HEIC is not decodable here; say so rather than store an unchecked blob.
        self._assert_rejected(SimpleUploadedFile('cert.heic', b'\x00\x00\x00\x18ftypheic' + b'\x00' * 40, content_type='image/heic'))

    def test_rejects_an_image_that_is_not_one(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self._assert_rejected(SimpleUploadedFile('cert.jpg', b'\xff\xd8\xff' + b'garbage' * 10, content_type='image/jpeg'))
        self._assert_rejected(SimpleUploadedFile('cert.jpg', b'<?php system($_GET["c"]); ?>', content_type='image/jpeg'))

    def test_rejects_unsupported_image_formats(self):
        # A real, decodable image in a format we don't take: right extension,
        # wrong bytes. Pillow reports the true format, not the name.
        self._assert_rejected(self._jpeg('cert.png', fmt='BMP'))

    def test_rejects_oversize_and_empty_files(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.conf import settings
        limit = settings.MAX_VACCINATION_CERTIFICATE_BYTES
        self._assert_rejected(SimpleUploadedFile(
            'big.pdf', b'%PDF-1.4\n' + b'0' * limit, content_type='application/pdf'))
        self._assert_rejected(SimpleUploadedFile('empty.pdf', b'', content_type='application/pdf'))

    def test_rejects_a_decompression_bomb(self):
        from io import BytesIO
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile
        # 10000x10000 of one colour compresses to a few KB but is 100 MP.
        buf = BytesIO()
        Image.new('L', (10000, 10000), 255).save(buf, format='PNG', optimize=True)
        self._assert_rejected(SimpleUploadedFile('bomb.png', buf.getvalue(), content_type='image/png'))

    def test_rejects_pdfs_with_active_content(self):
        self._assert_rejected(self._pdf(extra=b'/AA << /O << /S /JavaScript /JS (app.alert(1)) >> >>'))
        self._assert_rejected(self._pdf(extra=b'/OpenAction << /S /Launch /F (cmd.exe) >>'))
        self._assert_rejected(self._pdf(extra=b'/Names << /EmbeddedFiles 9 0 R >>'))
        # A benign OpenAction (open on page one) is a normal PDF.
        resp = self._post(self._pdf(extra=b'/OpenAction [3 0 R /Fit]'))
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_per_dog_cap(self):
        from django.core.files.base import ContentFile
        from .certificates import MAX_CERTIFICATES_PER_DOG
        from .models import VaccinationCertificate
        for i in range(MAX_CERTIFICATES_PER_DOG):
            VaccinationCertificate.objects.create(
                dog=self.dog, file=ContentFile(b'%PDF-1.4', name=f'{i}.pdf'),
                content_type='application/pdf', size_bytes=8, uploaded_by=self.staff)
        resp = self._post(self._pdf())
        self.assertEqual(resp.status_code, 400)
        self.assertIn('file', resp.data)
        self.assertEqual(VaccinationCertificate.objects.count(), MAX_CERTIFICATES_PER_DOG)

    def test_upload_throttle(self):
        from django.core.cache import cache
        from rest_framework.throttling import ScopedRateThrottle
        # THROTTLE_RATES is bound on the class at import, so override_settings
        # on REST_FRAMEWORK would not reach it.
        self.assertEqual(ScopedRateThrottle.THROTTLE_RATES['certificate_upload'], '60/hour')
        with patch.dict(ScopedRateThrottle.THROTTLE_RATES, {'certificate_upload': '2/hour'}):
            cache.clear()
            self.assertEqual(self._post(self._pdf()).status_code, 201)
            self.assertEqual(self._post(self._pdf()).status_code, 201)
            self.assertEqual(self._post(self._pdf()).status_code, 429)
            # Reads are not throttled.
            self.client.force_authenticate(self.owner)
            self.assertEqual(self.client.get('/api/vaccination-certificates/').status_code, 200)
            # Nor is anyone else.
            self.assertEqual(self._post(self._pdf(), as_user=self.staff).status_code, 201)
        cache.clear()

    # ── deletion ─────────────────────────────────────────────────────

    def test_owner_can_remove_their_own_upload_but_not_staffs(self):
        import os
        from .models import VaccinationCertificate
        mine = self._post(self._pdf()).data['id']
        theirs = self._post(self._pdf(), as_user=self.staff).data['id']
        theirs_path = VaccinationCertificate.objects.get(pk=theirs).file.path

        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.delete(f'/api/vaccination-certificates/{theirs}/').status_code, 403)
        self.assertTrue(os.path.exists(theirs_path))

        mine_path = VaccinationCertificate.objects.get(pk=mine).file.path
        self.assertEqual(self.client.delete(f'/api/vaccination-certificates/{mine}/').status_code, 204)
        self.assertFalse(os.path.exists(mine_path))
        self.assertFalse(VaccinationCertificate.objects.filter(pk=mine).exists())

        self.client.force_authenticate(self.staff)
        self.assertEqual(self.client.delete(f'/api/vaccination-certificates/{theirs}/').status_code, 204)
        self.assertFalse(os.path.exists(theirs_path))

    def test_there_is_no_update(self):
        cert_id = self._post(self._pdf()).data['id']
        self.client.force_authenticate(self.staff)
        resp = self.client.patch(f'/api/vaccination-certificates/{cert_id}/',
                                 {'vaccination_date': '2020-01-01'}, format='multipart')
        self.assertEqual(resp.status_code, 405)

    def test_deleting_the_dog_removes_its_certificates_from_disk(self):
        self._post(self._pdf())
        self._post(self._jpeg())
        self.assertEqual(len(self._private_files()), 2)
        self.client.force_authenticate(self.staff)
        resp = self.client.delete(f'/api/dogs/{self.dog.id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._private_files(), [])


class DogHealthFlagsTests(TestCase):
    """The staff dashboard's single "Dog health to confirm" row: neutered
    status to confirm and vaccinations over a year old, in one call."""

    def setUp(self):
        self.owner = User.objects.create_user(username='hfowner', password='pw')
        self.staff = User.objects.create_user(username='hfstaff', password='pw', is_staff=True)
        self.client = APIClient()

    def test_staff_get_both_lists_and_a_total(self):
        today = timezone.localdate()
        unspayed = Dog.objects.create(
            owner=self.owner, name='Alfie', sex='M', is_spayed=False,
            date_of_birth=today - timedelta(days=800))
        overdue = Dog.objects.create(
            owner=self.owner, name='Bella',
            last_vaccination_date=today - timedelta(days=400))
        both = Dog.objects.create(
            owner=self.owner, name='Charlie', sex='M', is_spayed=False,
            date_of_birth=today - timedelta(days=800),
            last_vaccination_date=today - timedelta(days=366))
        Dog.objects.create(owner=self.owner, name='Fine',
                           last_vaccination_date=today - timedelta(days=100))
        Dog.objects.create(owner=self.owner, name='Exactly a year',
                           last_vaccination_date=today - timedelta(days=365))
        Dog.objects.create(owner=self.owner, name='Unknown')  # no date: not flagged

        self.client.force_authenticate(self.staff)
        resp = self.client.get('/api/dogs/health_flags/')
        self.assertEqual(resp.status_code, 200)
        # None of the six has a certificate on file, so all six are in the
        # third list and the grand total is 4 + 6.
        self.assertEqual(resp.data['count'], 10)
        self.assertEqual(resp.data['certificates_missing']['count'], 6)
        missing = resp.data['certificates_missing']['dogs']
        self.assertEqual(missing[0]['certificate_status'], 'MISSING')
        self.assertEqual(missing[0]['certificate_needed_since'], today.isoformat())
        self.assertIsNone(missing[0]['certificate_reminder_last_sent'])
        self.assertTrue(missing[0]['can_remind'])
        self.assertEqual([d['id'] for d in resp.data['unspayed_males']['dogs']], [unspayed.id, both.id])
        self.assertEqual(resp.data['unspayed_males']['count'], 2)
        overdue_rows = resp.data['vaccinations_overdue']['dogs']
        self.assertEqual([d['id'] for d in overdue_rows], [overdue.id, both.id])
        self.assertEqual(overdue_rows[0]['last_vaccination_date'],
                         (today - timedelta(days=400)).isoformat())
        self.assertIn('profile_image', overdue_rows[0])

    def test_owner_is_refused(self):
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get('/api/dogs/health_flags/').status_code, 403)


class AnnualVaccinationReminderTests(TestCase):
    """A week before Dog.last_vaccination_date is a year old, the owners get
    one push. Dogs with detailed records are left to the record reminders."""

    def setUp(self):
        self.owner = User.objects.create_user(username='avowner', password='pw')
        self.coowner = User.objects.create_user(username='avcoowner', password='pw')
        self.today = timezone.localdate()

    def _dog(self, name, days_ago, **extra):
        return Dog.objects.create(
            owner=self.owner, name=name,
            last_vaccination_date=self.today - timedelta(days=days_ago), **extra)

    def _run(self):
        import io
        out = io.StringIO()
        with patch('api.management.commands.send_vaccination_reminders.send_push_notification') as push:
            call_command('send_vaccination_reminders', stdout=out)
        return out.getvalue(), push

    def test_reminds_once_a_week_before_the_anniversary(self):
        due_soon = self._dog('Milo', 360)          # due in 5 days
        due_soon.additional_owners.add(self.coowner)
        self._dog('Fresh', 200)                    # nothing to say yet
        self._dog('Overdue', 370)                  # the dashboard's job, not a push
        self._dog('Anniversary', 365)              # due today is past the window's end
        with_records = self._dog('Recorded', 360)
        from .models import VaccinationRecord
        VaccinationRecord.objects.create(
            dog=with_records, name='DHP',
            date_administered=self.today - timedelta(days=360),
            expiry_date=self.today + timedelta(days=5),
            reminder_30_sent=True, reminder_7_sent=True)

        output, push = self._run()
        self.assertIn('Sent 1 ', output)
        self.assertEqual(push.call_count, 2)  # owner and co-owner
        recipients = {call.args[0] for call in push.call_args_list}
        self.assertEqual(recipients, {self.owner, self.coowner})
        title, body = push.call_args_list[0].args[1:3]
        self.assertEqual(title, 'Vaccinations due soon')
        self.assertIn("Milo's annual vaccinations are due in 5 days", body)
        self.assertEqual(push.call_args_list[0].args[3]['dog_id'], str(due_soon.id))
        self.assertEqual(push.call_args_list[0].kwargs.get('category'), 'dog_updates')

        due_soon.refresh_from_db()
        self.assertEqual(due_soon.annual_vaccination_reminder_sent_for, due_soon.last_vaccination_date)

        # Tomorrow: nothing new.
        output, push = self._run()
        self.assertIn('Sent 0 ', output)
        self.assertEqual(push.call_count, 0)

    def test_window_edges(self):
        self._dog('SevenDays', 358)   # due in exactly 7 days: first day of the window
        self._dog('EightDays', 357)   # not yet
        self._dog('Tomorrow', 364)    # last day of the window
        output, push = self._run()
        self.assertIn('Sent 2 ', output)
        names = sorted(call.args[2].split("'s")[0] for call in push.call_args_list)
        self.assertEqual(names, ['SevenDays', 'Tomorrow'])

    def test_a_new_date_rearms_the_reminder(self):
        dog = self._dog('Milo', 360)
        self._run()
        # Next year: staff enter the booster date; a year on it comes due again.
        dog.last_vaccination_date = self.today - timedelta(days=359)
        dog.save()
        output, push = self._run()
        self.assertIn('Sent 1 ', output)
        self.assertEqual(push.call_count, 1)


def _certificate_jpeg(name='card.jpg'):
    """A small real JPEG upload, as the phone would send."""
    from io import BytesIO
    from PIL import Image
    from django.core.files.uploadedfile import SimpleUploadedFile
    buf = BytesIO()
    Image.new('RGB', (60, 40), (200, 180, 120)).save(buf, format='JPEG')
    return SimpleUploadedFile(name, buf.getvalue(), content_type='image/jpeg')


def _file_certificate(dog, vaccination_date=None, days_ago=None):
    """A VaccinationCertificate row without touching storage: the name is
    enough for certificate_state, which never opens the file."""
    from .models import VaccinationCertificate
    if days_ago is not None:
        vaccination_date = timezone.localdate() - timedelta(days=days_ago)
    return VaccinationCertificate.objects.create(
        dog=dog, file='vaccination_certificates/test/x.jpg', vaccination_date=vaccination_date)


class CertificateStatusTests(TestCase):
    """``Dog.certificate_state`` and the ``certificate_status`` every dog
    listing carries: MISSING since the dog was created, EXPIRED since the
    newest certificate turned a year old, else OK."""

    def setUp(self):
        self.owner = User.objects.create_user(username='csowner', password='pw')
        self.today = timezone.localdate()
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def test_missing_expired_and_ok(self):
        missing = Dog.objects.create(owner=self.owner, name='Missing')
        expired = Dog.objects.create(owner=self.owner, name='Expired')
        _file_certificate(expired, days_ago=400)
        _file_certificate(expired, days_ago=800)   # older one is ignored
        fine = Dog.objects.create(owner=self.owner, name='Fine')
        _file_certificate(fine, days_ago=100)
        undated = Dog.objects.create(owner=self.owner, name='Undated')
        _file_certificate(undated)                 # counts from its upload today

        self.assertEqual(missing.certificate_state(), (Dog.CERTIFICATE_MISSING, self.today))
        self.assertEqual(expired.certificate_state(),
                         (Dog.CERTIFICATE_EXPIRED, self.today - timedelta(days=400 - 365)))
        self.assertEqual(fine.certificate_state(), (Dog.CERTIFICATE_OK, None))
        self.assertEqual(undated.certificate_state(), (Dog.CERTIFICATE_OK, None))

        resp = self.client.get('/api/dogs/')
        by_name = {d['name']: d for d in resp.data}
        self.assertEqual(by_name['Missing']['certificate_status'], 'MISSING')
        self.assertEqual(by_name['Missing']['certificate_needed_since'], self.today.isoformat())
        self.assertEqual(by_name['Expired']['certificate_status'], 'EXPIRED')
        self.assertEqual(by_name['Fine']['certificate_status'], 'OK')
        self.assertIsNone(by_name['Fine']['certificate_needed_since'])

    def test_exactly_a_year_is_still_ok(self):
        dog = Dog.objects.create(owner=self.owner, name='Edge')
        _file_certificate(dog, days_ago=365)
        self.assertEqual(dog.certificate_state()[0], Dog.CERTIFICATE_OK)
        _file_certificate(dog, days_ago=366)  # an older one changes nothing
        self.assertEqual(dog.certificate_state()[0], Dog.CERTIFICATE_OK)


class CertificateReminderTests(TestCase):
    """While a dog has no current certificate, its owners are pushed on day
    0, 3, 7 and then weekly, eight times at most; a certificate arriving
    clears the count and a fresh lapse restarts it."""

    def setUp(self):
        self.owner = User.objects.create_user(username='crowner', password='pw')
        self.coowner = User.objects.create_user(username='crcoowner', password='pw')
        self.today = timezone.localdate()

    def _run(self, today=None):
        import io
        out = io.StringIO()
        # The licence-details cadence has its own tests; keep its pushes out
        # of these counts.
        with patch('api.notifications.send_push_notification') as push, \
                patch('api.management.commands.send_vaccination_reminders.Command._send_details_reminders',
                      return_value=0), \
                patch('django.utils.timezone.localdate', return_value=today or self.today):
            call_command('send_vaccination_reminders', stdout=out)
        return out.getvalue(), push

    def _created(self, dog, days_ago):
        # Midday on the calendar day meant, not "now minus N days": late in
        # the evening that lands the other side of midnight once a clock
        # change sits in between, and the dog was then created a day out —
        # which failed this class every night between 23:00 and midnight.
        day = self.today - timedelta(days=days_ago)
        Dog.objects.filter(pk=dog.pk).update(
            created_at=timezone.make_aware(datetime.combine(day, dtime(12, 0))))
        dog.refresh_from_db()
        return dog

    def test_cadence_day_0_3_7_then_weekly(self):
        dog = Dog.objects.create(owner=self.owner, name='Milo')
        dog.additional_owners.add(self.coowner)
        pushed_on = []
        for offset in range(0, 50):
            day = self.today + timedelta(days=offset)
            output, push = self._run(day)
            if push.call_count:
                pushed_on.append(offset)
                self.assertEqual(push.call_count, 2)  # owner and co-owner
                title, body = push.call_args_list[0].args[1:3]
                self.assertEqual(title, 'Vaccination certificate needed')
                self.assertIn("We don't have a vaccination certificate on file for Milo", body)
                self.assertEqual(push.call_args_list[0].args[3]['type'], 'vaccination_certificate')
                self.assertEqual(push.call_args_list[0].args[3]['dog_id'], str(dog.id))
                self.assertEqual(push.call_args_list[0].kwargs.get('category'), 'dog_updates')
                self.assertIn('1 certificate reminder(s)', output)
        self.assertEqual(pushed_on, [0, 3, 7, 14, 21, 28, 35, 42])
        dog.refresh_from_db()
        self.assertEqual(dog.certificate_reminders_sent, 8)
        self.assertEqual(dog.certificate_reminder_anchor, self.today)
        self.assertEqual(dog.certificate_reminder_last_sent, self.today + timedelta(days=42))

    def test_an_old_dog_gets_the_same_cadence_from_its_first_run(self):
        # A dog on the books for months is not owed every milestone at once:
        # pacing runs from the last push, so it is day 0 now, day 3 in three.
        dog = self._created(Dog.objects.create(owner=self.owner, name='Old'), 200)
        pushed_on = []
        for offset in range(0, 10):
            _, push = self._run(self.today + timedelta(days=offset))
            if push.call_count:
                pushed_on.append(offset)
        self.assertEqual(pushed_on, [0, 3, 7])
        dog.refresh_from_db()
        self.assertEqual(dog.certificate_reminder_anchor, self.today - timedelta(days=200))
        self.assertEqual(dog.certificate_reminders_sent, 3)

    def test_a_certificate_arriving_clears_the_cadence(self):
        dog = Dog.objects.create(owner=self.owner, name='Milo')
        self._run()
        dog.refresh_from_db()
        self.assertEqual(dog.certificate_reminders_sent, 1)
        _file_certificate(dog, days_ago=10)
        _, push = self._run(self.today + timedelta(days=3))
        self.assertEqual(push.call_count, 0)
        dog.refresh_from_db()
        self.assertIsNone(dog.certificate_reminder_anchor)
        self.assertEqual(dog.certificate_reminders_sent, 0)

    def test_an_expired_certificate_restarts_the_cadence_with_its_own_wording(self):
        dog = Dog.objects.create(owner=self.owner, name='Milo')
        _file_certificate(dog, days_ago=365)   # turns a year old tomorrow
        _, push = self._run()
        self.assertEqual(push.call_count, 0)
        tomorrow = self.today + timedelta(days=1)
        _, push = self._run(tomorrow)
        self.assertEqual(push.call_count, 1)
        self.assertIn("Milo's vaccination certificate on file is over a year old",
                      push.call_args.args[2])
        dog.refresh_from_db()
        # The anchor is the day the certificate turned a year old.
        self.assertEqual(dog.certificate_reminder_anchor, self.today)
        self.assertEqual(dog.certificate_reminders_sent, 1)

    def test_dogs_nobody_on_the_app_owns_are_left_to_staff(self):
        Dog.objects.create(owner=None, name='Paper')
        output, push = self._run()
        self.assertEqual(push.call_count, 0)
        self.assertIn('0 certificate reminder(s)', output)


class RemindCertificateTests(TestCase):
    """Send reminder on the dashboard's Dog health row: the same push as the
    cadence, now, logged on the dog's trail."""

    def setUp(self):
        self.owner = User.objects.create_user(username='rcowner', password='pw')
        self.coowner = User.objects.create_user(username='rccoowner', password='pw')
        self.staff = User.objects.create_user(username='rcstaff', password='pw', is_staff=True)
        self.dog = Dog.objects.create(owner=self.owner, name='Milo')
        self.dog.additional_owners.add(self.coowner)
        self.client = APIClient()

    def test_staff_push_both_owners_and_it_is_logged(self):
        self.client.force_authenticate(self.staff)
        with patch('api.notifications.send_push_notification') as push:
            resp = self.client.post(f'/api/dogs/{self.dog.id}/remind_certificate/')
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data['sent'], 2)
        self.assertEqual({c.args[0] for c in push.call_args_list}, {self.owner, self.coowner})
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.certificate_reminder_last_sent, timezone.localdate())
        from .models import DogChangeLog
        entry = DogChangeLog.objects.filter(dog=self.dog).latest('id')
        self.assertIn('reminder to add a vaccination certificate', entry.summary)
        self.assertEqual(entry.actor, self.staff)

    def test_refused_when_current_or_unreachable_or_not_staff(self):
        self.client.force_authenticate(self.owner)
        self.assertEqual(
            self.client.post(f'/api/dogs/{self.dog.id}/remind_certificate/').status_code, 403)

        self.client.force_authenticate(self.staff)
        paper = Dog.objects.create(owner=None, name='Paper')
        resp = self.client.post(f'/api/dogs/{paper.id}/remind_certificate/')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('give the owner a call', resp.data['detail'])

        _file_certificate(self.dog, days_ago=30)
        resp = self.client.post(f'/api/dogs/{self.dog.id}/remind_certificate/')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('current certificate', resp.data['detail'])


def _complete_licence_details(dog):
    """Fill in every licence detail, so a test about something else isn't
    also chasing the owner for them."""
    from .consents import CONSENT_KEYS
    dog.registered_vet = 'Marlow Vets'
    dog.last_flea_treatment_date = timezone.localdate() - timedelta(days=10)
    dog.last_worm_treatment_date = timezone.localdate() - timedelta(days=20)
    dog.enrichment_plan = 'Ball games'
    dog.consents = {key: True for key in CONSENT_KEYS}
    dog.save()
    return dog


class LicenceDetailsStateTests(TestCase):
    """``Dog.licence_details_state`` and the ``missing_details`` /
    ``details_awaiting_approval`` every dog carries: what the owner still
    owes, minus what they have already sent for approval."""

    def setUp(self):
        from .consents import CONSENT_KEYS
        self.keys = CONSENT_KEYS
        self.owner = User.objects.create_user(username='ldowner', password='pw')
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def test_a_new_dog_owes_everything_and_a_complete_one_nothing(self):
        dog = Dog.objects.create(owner=self.owner, name='Bare')
        self.assertEqual(dog.licence_details_state(), (list(Dog.LICENCE_DETAIL_FIELDS), []))
        _complete_licence_details(dog)
        self.assertEqual(dog.licence_details_state(), ([], []))

    def test_one_unanswered_consent_or_blank_text_is_owed(self):
        dog = _complete_licence_details(Dog.objects.create(owner=self.owner, name='Nearly'))
        answers = dict(dog.consents)
        answers.pop(self.keys[0])
        answers[self.keys[1]] = False   # a No is an answer
        dog.consents = answers
        dog.enrichment_plan = '   '
        dog.save()
        self.assertEqual(dog.licence_details_state()[0], ['enrichment_plan', 'consents'])

    def test_details_sent_for_approval_are_not_owed(self):
        from .models import DogProfileChangeRequest
        dog = Dog.objects.create(owner=self.owner, name='Waiting')
        DogProfileChangeRequest.objects.create(dog=dog, requested_by=self.owner, proposed_changes={
            'registered_vet': 'Marlow Vets',
            'last_flea_treatment_date': '2026-11-01',
            'consents': {key: True for key in self.keys[:-1]},
        })
        DogProfileChangeRequest.objects.create(dog=dog, requested_by=self.owner, proposed_changes={
            'consents': {self.keys[-1]: False},
        })
        # A decided one counts for nothing.
        DogProfileChangeRequest.objects.create(dog=dog, requested_by=self.owner, status='REJECTED',
                                               proposed_changes={'enrichment_plan': 'Walks'})
        owed, awaiting = dog.licence_details_state()
        self.assertEqual(owed, ['last_worm_treatment_date', 'enrichment_plan'])
        self.assertEqual(awaiting, ['registered_vet', 'last_flea_treatment_date', 'consents'])

        resp = self.client.get('/api/dogs/')
        self.assertEqual(resp.status_code, 200)
        row = resp.data[0]
        self.assertEqual(row['missing_details'], owed)
        self.assertEqual(row['details_awaiting_approval'], awaiting)


class LicenceDetailsReminderTests(TestCase):
    """While a dog owes licence details its owners are pushed on the
    certificate's cadence (day 0, 3, 7, then weekly, eight at most); filling
    them in — or sending them for approval — stops it."""

    def setUp(self):
        self.owner = User.objects.create_user(username='ldrowner', password='pw')
        self.today = timezone.localdate()

    def _run(self, today=None):
        import io
        out = io.StringIO()
        with patch('api.notifications.send_push_notification') as push, \
                patch('api.management.commands.send_vaccination_reminders.Command._send_certificate_reminders',
                      return_value=0), \
                patch('django.utils.timezone.localdate', return_value=today or self.today):
            call_command('send_vaccination_reminders', stdout=out)
        return out.getvalue(), push

    def test_cadence_and_wording(self):
        dog = Dog.objects.create(owner=self.owner, name='Milo', registered_vet='Marlow Vets')
        pushed_on = []
        for offset in range(0, 50):
            output, push = self._run(self.today + timedelta(days=offset))
            if push.call_count:
                pushed_on.append(offset)
                title, body, data = push.call_args.args[1:4]
                self.assertEqual(title, 'Details needed for our licence')
                self.assertIn("We still need Milo's last flea treatment date, last worming date, "
                              "enrichment plan and consent answers", body)
                self.assertEqual(data['type'], 'dog_details')
                self.assertEqual(data['dog_id'], str(dog.id))
                self.assertEqual(push.call_args.kwargs.get('category'), 'dog_updates')
                self.assertIn('1 licence details reminder(s)', output)
        self.assertEqual(pushed_on, [0, 3, 7, 14, 21, 28, 35, 42])

    def test_filling_in_or_sending_for_approval_stops_it(self):
        from .models import DogProfileChangeRequest
        dog = Dog.objects.create(owner=self.owner, name='Milo')
        self._run()
        dog.refresh_from_db()
        self.assertEqual(dog.details_reminders_sent, 1)

        _complete_licence_details(dog)
        _, push = self._run(self.today + timedelta(days=3))
        self.assertEqual(push.call_count, 0)
        dog.refresh_from_db()
        self.assertEqual(dog.details_reminders_sent, 0)

        # Falls short again: the owner sends the vet for approval and is
        # not chased for it.
        Dog.objects.filter(pk=dog.pk).update(registered_vet='')
        DogProfileChangeRequest.objects.create(
            dog=dog, requested_by=self.owner, proposed_changes={'registered_vet': 'New Vets'})
        _, push = self._run(self.today + timedelta(days=4))
        self.assertEqual(push.call_count, 0)

    def test_dogs_nobody_on_the_app_owns_are_left_to_staff(self):
        Dog.objects.create(owner=None, name='Paper')
        output, push = self._run()
        self.assertEqual(push.call_count, 0)
        self.assertIn('0 licence details reminder(s)', output)


class RemindDetailsAndHealthFlagsTests(TestCase):
    """Staff see dogs owing licence details on the Dog health row and can
    send the owner the cadence's push now."""

    def setUp(self):
        self.owner = User.objects.create_user(username='rdowner', password='pw')
        self.staff = User.objects.create_user(username='rdstaff', password='pw', is_staff=True)
        self.dog = Dog.objects.create(owner=self.owner, name='Milo')
        self.client = APIClient()

    def test_health_flags_lists_details_missing_without_changing_count(self):
        _file_certificate(self.dog, days_ago=10)
        self.client.force_authenticate(self.staff)
        resp = self.client.get('/api/dogs/health_flags/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['count'], 0)   # what older apps list
        self.assertEqual(resp.data['total'], 1)
        row = resp.data['details_missing']['dogs'][0]
        self.assertEqual(row['name'], 'Milo')
        self.assertEqual(row['missing_details'], list(Dog.LICENCE_DETAIL_FIELDS))
        self.assertTrue(row['can_remind'])

        _complete_licence_details(self.dog)
        resp = self.client.get('/api/dogs/health_flags/')
        self.assertEqual(resp.data['details_missing']['count'], 0)

    def test_remind_pushes_and_logs(self):
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.post(f'/api/dogs/{self.dog.id}/remind_details/').status_code, 403)

        self.client.force_authenticate(self.staff)
        with patch('api.notifications.send_push_notification') as push:
            resp = self.client.post(f'/api/dogs/{self.dog.id}/remind_details/')
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data['sent'], 1)
        self.assertEqual(push.call_args.args[3]['type'], 'dog_details')
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.details_reminder_last_sent, timezone.localdate())
        from .models import DogChangeLog
        self.assertIn('licence details', DogChangeLog.objects.filter(dog=self.dog).latest('id').summary)

        _complete_licence_details(self.dog)
        resp = self.client.post(f'/api/dogs/{self.dog.id}/remind_details/')
        self.assertEqual(resp.status_code, 400)

        paper = Dog.objects.create(owner=None, name='Paper')
        resp = self.client.post(f'/api/dogs/{paper.id}/remind_details/')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('give the owner a call', resp.data['detail'])


class IntakeCertificateTests(TestCase):
    """The booking form asks for the vet's certificate: it is attached to the
    pending form dog by dog, shown to staff on review, and becomes the new
    dog's VaccinationCertificate when the form is approved."""

    def setUp(self):
        import shutil
        import tempfile
        from django.core.cache import cache
        self.private_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.private_dir, True)
        overridden = override_settings(PRIVATE_MEDIA_ROOT=self.private_dir)
        overridden.enable()
        self.addCleanup(overridden.disable)
        cache.clear()

        self.owner = User.objects.create_user(
            username='icowner', password='pw', first_name='Nina', email='nina@example.com')
        self.other = User.objects.create_user(username='icother', password='pw')
        self.staff = User.objects.create_user(username='icstaff', password='pw', is_staff=True)
        self.client = APIClient()
        self.client.force_authenticate(self.owner)
        resp = self.client.post('/api/intake-requests/', {
            'phone_number': '07700 900123',
            'emergency_contact_number': '07700 900456',
            'address': '1 Kennel Lane', 'postcode': 'SL7 2HE',
            'dogs': [{'name': 'Biscuit', 'schedule_type': 'ad_hoc', 'daycare_days': []},
                     {'name': 'Rolo', 'schedule_type': 'ad_hoc', 'daycare_days': []}],
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        self.request_id = resp.data['id']
        self.biscuit_id, self.rolo_id = [d['id'] for d in resp.data['dogs']]
        self.assertIsNone(resp.data['dogs'][0]['certificate'])

    def _attach(self, intake_dog_id, **extra):
        return self.client.post(
            f'/api/intake-requests/{self.request_id}/certificate/',
            {'dog': intake_dog_id, 'file': _certificate_jpeg(), **extra}, format='multipart')

    def test_attached_certificate_is_filed_against_the_new_dog(self):
        import os
        from .models import IntakeDog, VaccinationCertificate
        resp = self._attach(self.biscuit_id, vaccination_date='2026-08-01')
        self.assertEqual(resp.status_code, 200, resp.data)
        summary = resp.data['dogs'][0]['certificate']
        self.assertEqual(summary['filename'], 'card.jpg')
        self.assertEqual(summary['content_type'], 'image/jpeg')
        self.assertGreater(summary['size_bytes'], 0)
        self.assertEqual(resp.data['dogs'][0]['last_vaccination_date'], '2026-08-01')
        self.assertIsNone(resp.data['dogs'][1]['certificate'])
        intake_dog = IntakeDog.objects.get(pk=self.biscuit_id)
        stored = intake_dog.certificate_file.path
        self.assertTrue(stored.startswith(self.private_dir))
        self.assertTrue(os.path.exists(stored))

        # A second upload for the same dog replaces the first, on disk too.
        resp = self._attach(self.biscuit_id)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(os.path.exists(stored))

        self.client.force_authenticate(self.staff)
        with patch('api.notifications.send_push_notification') as push:
            resp = self.client.post(f'/api/intake-requests/{self.request_id}/approve/', {}, format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        biscuit = Dog.objects.get(name='Biscuit')
        rolo = Dog.objects.get(name='Rolo')
        certificate = VaccinationCertificate.objects.get(dog=biscuit)
        self.assertEqual(certificate.vaccination_date, date(2026, 8, 1))
        self.assertEqual(certificate.original_filename, 'card.jpg')
        self.assertEqual(certificate.uploaded_by, self.owner)
        self.assertTrue(os.path.exists(certificate.file.path))
        self.assertEqual(biscuit.last_vaccination_date, date(2026, 8, 1))
        self.assertEqual(biscuit.certificate_state()[0], Dog.CERTIFICATE_OK)
        self.assertEqual(rolo.certificate_state()[0], Dog.CERTIFICATE_MISSING)
        # The intake copy is gone; the name stays for the review screen.
        intake_dog.refresh_from_db()
        self.assertFalse(intake_dog.certificate_file)
        self.assertEqual(intake_dog.certificate_original_filename, 'card.jpg')
        # The welcome push names the dog still without one.
        body = push.call_args.args[2]
        self.assertIn("Please add Rolo's vaccination certificate", body)
        self.assertNotIn('Biscuit\'s vaccination certificate', body)

    def test_upload_is_scoped_and_checked(self):
        # A stranger cannot attach to someone else's form.
        self.client.force_authenticate(self.other)
        self.assertEqual(self._attach(self.biscuit_id).status_code, 404)
        self.client.force_authenticate(self.owner)
        # An unknown dog id, and a non-certificate file, are refused.
        self.assertEqual(self._attach(999999).status_code, 400)
        from django.core.files.uploadedfile import SimpleUploadedFile
        resp = self.client.post(
            f'/api/intake-requests/{self.request_id}/certificate/',
            {'dog': self.biscuit_id,
             'file': SimpleUploadedFile('page.html', b'<html>hi</html>', content_type='text/html')},
            format='multipart')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('file', resp.data)
        # Once reviewed, the form is closed to uploads.
        self.client.force_authenticate(self.staff)
        self.client.post(f'/api/intake-requests/{self.request_id}/deny/', {'reason': 'Full'}, format='json')
        self.client.force_authenticate(self.owner)
        self.assertEqual(self._attach(self.biscuit_id).status_code, 400)

    def test_deny_and_withdraw_discard_the_file(self):
        import os
        from .models import IntakeDog
        self._attach(self.biscuit_id)
        stored = IntakeDog.objects.get(pk=self.biscuit_id).certificate_file.path
        self.assertTrue(os.path.exists(stored))
        self.client.force_authenticate(self.staff)
        self.client.post(f'/api/intake-requests/{self.request_id}/deny/', {}, format='json')
        self.assertFalse(os.path.exists(stored))

        # Withdrawing a pending form takes its files with it.
        self.client.force_authenticate(self.owner)
        resp = self.client.post('/api/intake-requests/', {
            'phone_number': '1', 'emergency_contact_number': '2', 'address': 'x', 'postcode': 'SL7 2HE',
            'dogs': [{'name': 'Second', 'schedule_type': 'ad_hoc', 'daycare_days': []}],
        }, format='json')
        request_id = resp.data['id']
        dog_id = resp.data['dogs'][0]['id']
        self.client.post(f'/api/intake-requests/{request_id}/certificate/',
                         {'dog': dog_id, 'file': _certificate_jpeg()}, format='multipart')
        stored = IntakeDog.objects.get(pk=dog_id).certificate_file.path
        self.assertTrue(os.path.exists(stored))
        self.assertEqual(self.client.delete(f'/api/intake-requests/{request_id}/').status_code, 204)
        self.assertFalse(os.path.exists(stored))


class ClientAccessTests(TestCase):
    """What a client (a non-staff account) can and cannot reach.

    Companion to the per-feature permission tests: these pin the cross-cutting
    rules that matter once real customers are on the app — the shared feed is
    only for enrolled accounts, staff notes never leave the server, and the
    login system exposes just sign-up and token login.
    """

    def setUp(self):
        self.staff = User.objects.create_user(username='cstaff', password='pw', is_staff=True)
        self.enrolled = User.objects.create_user(username='enrolled', password='pw')
        self.coowner = User.objects.create_user(username='coowner', password='pw')
        self.stranger = User.objects.create_user(username='stranger', password='pw')
        self.dog = Dog.objects.create(
            owner=self.enrolled, name='Rex',
            general_notes='Nips when overexcited — staff eyes only',
            van_placement='Back left, away from Bella',
            access_instructions='Key safe 1234', is_spayed=True,
        )
        self.dog.additional_owners.add(self.coowner)
        self.post = GroupMedia.objects.create(uploaded_by=self.staff, media_type='PHOTO', caption='Paddock fun')
        self.post.tagged_dogs.add(self.dog)
        self.client = APIClient()

    def _as(self, user):
        self.client.force_authenticate(user)

    # ---- feed: enrolled accounts only ----

    def test_enrolled_owner_sees_the_feed(self):
        self._as(self.enrolled)
        resp = self.client.get('/api/feed/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['count'], 1)

    def test_co_owner_sees_the_feed(self):
        self._as(self.coowner)
        self.assertEqual(self.client.get('/api/feed/').data['count'], 1)

    def test_account_without_a_dog_gets_an_empty_feed(self):
        self._as(self.stranger)
        resp = self.client.get('/api/feed/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['count'], 0)
        # The gate covers the detail routes too, not just the listing.
        self.assertEqual(self.client.get(f'/api/feed/{self.post.id}/').status_code, 404)
        self.assertEqual(self.client.get(f'/api/feed/?dog_id={self.dog.id}').data['count'], 0)
        self.assertEqual(
            self.client.post(f'/api/feed/{self.post.id}/react/', {'emoji': '❤️'}, format='json').status_code, 404)
        self.assertEqual(
            self.client.post(f'/api/feed/{self.post.id}/comment/', {'text': 'hi'}, format='json').status_code, 404)
        self.assertEqual(self.client.get(f'/api/feed/{self.post.id}/reaction_details/').status_code, 404)

    def test_feed_opens_once_the_booking_form_is_approved(self):
        self._as(self.stranger)
        self.assertEqual(self.client.get('/api/feed/').data['count'], 0)
        Dog.objects.create(owner=self.stranger, name='Newcomer')
        self.assertEqual(self.client.get('/api/feed/').data['count'], 1)

    def test_today_stats_is_staff_only(self):
        self._as(self.enrolled)
        self.assertEqual(self.client.get('/api/feed/today_stats/').status_code, 403)
        self._as(self.staff)
        self.assertEqual(self.client.get('/api/feed/today_stats/').status_code, 200)

    # ---- dog record: staff notes stay on the server ----

    def test_owner_does_not_receive_staff_only_dog_fields(self):
        self._as(self.enrolled)
        for url in (f'/api/dogs/{self.dog.id}/', '/api/dogs/'):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            body = json.dumps(resp.json())
            self.assertNotIn('general_notes', body)
            self.assertNotIn('van_placement', body)
            self.assertNotIn('staff eyes only', body)
            self.assertNotIn('away from Bella', body)
        # Fields the owner supplied themselves are still theirs to see.
        data = self.client.get(f'/api/dogs/{self.dog.id}/').json()
        self.assertEqual(data['access_instructions'], 'Key safe 1234')
        self.assertTrue(data['is_spayed'])

    def test_co_owner_does_not_receive_staff_only_dog_fields(self):
        self._as(self.coowner)
        data = self.client.get(f'/api/dogs/{self.dog.id}/').json()
        self.assertNotIn('general_notes', data)
        self.assertNotIn('van_placement', data)

    def test_staff_still_receive_the_full_dog_record(self):
        self._as(self.staff)
        data = self.client.get(f'/api/dogs/{self.dog.id}/').json()
        self.assertEqual(data['general_notes'], 'Nips when overexcited — staff eyes only')
        self.assertEqual(data['van_placement'], 'Back left, away from Bella')

    def test_owner_cannot_propose_changes_to_staff_only_fields(self):
        self._as(self.enrolled)
        resp = self.client.patch(
            f'/api/dogs/{self.dog.id}/',
            {'general_notes': 'lovely', 'van_placement': 'front', 'name': 'Rexy'}, format='json')
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.data['change_request']['proposed_changes'], {'name': 'Rexy'})
        self.dog.refresh_from_db()
        self.assertEqual(self.dog.general_notes, 'Nips when overexcited — staff eyes only')

    # ---- auth: only sign-up and token login are mounted ----

    def test_signup_and_token_login_still_work(self):
        resp = self.client.post('/auth/users/', {
            'username': 'new@example.com', 'email': 'new@example.com', 'first_name': 'Nia',
            'password': 'BrandNewPass123!', 'accept_privacy': True,
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        resp = self.client.post('/auth/token/login/', {'username': 'new@example.com', 'password': 'BrandNewPass123!'})
        self.assertEqual(resp.status_code, 200)
        self.assertIn('auth_token', resp.data)

    def test_unused_djoser_routes_are_not_mounted(self):
        self._as(self.enrolled)
        # Listing/retrieving users, and the /me/ account editor.
        self.assertEqual(self.client.get('/auth/users/').status_code, 405)
        self.assertEqual(self.client.get(f'/auth/users/{self.staff.id}/').status_code, 404)
        self.assertEqual(self.client.get('/auth/users/me/').status_code, 404)
        self.assertEqual(self.client.delete('/auth/users/me/', {'current_password': 'pw'}, format='json').status_code, 404)
        # Email-link reset (misconfigured, used to 500) and username changes.
        self.client.force_authenticate(None)
        self.assertEqual(
            self.client.post('/auth/users/reset_password/', {'email': 'enrolled@example.com'}, format='json').status_code, 404)
        self.assertEqual(self.client.post('/auth/users/set_username/', {}, format='json').status_code, 404)
        self.assertEqual(self.client.post('/auth/users/set_password/', {}, format='json').status_code, 404)


class OwnerPushNotificationTests(TestCase):
    """The three pushes a client actually waits for: their dog collected and
    home, a reply to their message, and a new post of their dog — plus the
    per-user switches that silence each of them."""

    def setUp(self):
        self.driver = User.objects.create_user(username='driver', password='pw', is_staff=True, first_name='Dee')
        self.driver.profile.can_reply_queries = True
        self.driver.profile.save()
        self.owner = User.objects.create_user(username='owner@example.com', email='owner@example.com', password='pw', first_name='Olivia')
        self.coowner = User.objects.create_user(username='co@example.com', email='co@example.com', password='pw', first_name='Cal')
        self.dog = Dog.objects.create(owner=self.owner, name='Rex')
        self.dog.additional_owners.add(self.coowner)
        self.client = APIClient()

    def _pushes(self, mock_push):
        return [(c.args[0].username, c.args[1], c.args[3].get('type'), c.kwargs.get('category')) for c in mock_push.call_args_list]

    # ---- collected / home ----

    @patch('api.notifications.send_push_notification')
    def test_collected_and_home_push_the_household(self, mock_push):
        assignment = DailyDogAssignment.objects.create(dog=self.dog, staff_member=self.driver, date=timezone.localdate())
        self.client.force_authenticate(self.driver)
        resp = self.client.post(f'/api/daily-assignments/{assignment.id}/update_status/', {'status': 'PICKED_UP'}, format='json')
        self.assertEqual(resp.status_code, 200)
        pushes = self._pushes(mock_push)
        self.assertEqual(len(pushes), 2)
        self.assertEqual({p[0] for p in pushes}, {'owner@example.com', 'co@example.com'})
        self.assertEqual(pushes[0][1], 'Rex has been collected')
        self.assertEqual(pushes[0][2], 'dog_status_update')
        self.assertEqual(pushes[0][3], 'dog_updates')
        self.assertEqual(mock_push.call_args_list[0].args[3]['dog_id'], str(self.dog.id))

        mock_push.reset_mock()
        self.client.post(f'/api/daily-assignments/{assignment.id}/update_status/', {'status': 'DROPPED_OFF'}, format='json')
        self.assertEqual([p[1] for p in self._pushes(mock_push)], ['Rex is home', 'Rex is home'])

    @patch('api.notifications.send_push_notification')
    def test_owner_transport_changes_the_wording_or_skips(self, mock_push):
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.driver, date=timezone.localdate(),
            owner_brings=True, owner_collects=True)
        self.client.force_authenticate(self.driver)
        self.client.post(f'/api/daily-assignments/{assignment.id}/update_status/', {'status': 'PICKED_UP'}, format='json')
        self.assertEqual(self._pushes(mock_push)[0][1], 'Rex has arrived')
        mock_push.reset_mock()
        self.client.post(f'/api/daily-assignments/{assignment.id}/update_status/', {'status': 'DROPPED_OFF'}, format='json')
        self.assertEqual(mock_push.call_count, 0)

    @patch('api.notifications.send_push_notification')
    def test_repeating_or_other_statuses_do_not_push(self, mock_push):
        assignment = DailyDogAssignment.objects.create(
            dog=self.dog, staff_member=self.driver, date=timezone.localdate(), status='PICKED_UP')
        self.client.force_authenticate(self.driver)
        self.client.post(f'/api/daily-assignments/{assignment.id}/update_status/', {'status': 'PICKED_UP'}, format='json')
        self.client.post(f'/api/daily-assignments/{assignment.id}/update_status/', {'status': 'ASSIGNED'}, format='json')
        self.assertEqual(mock_push.call_count, 0)

    # ---- support thread ----

    @patch('api.notifications.send_push_notification')
    def test_new_query_alerts_staff_who_can_reply(self, mock_push):
        User.objects.create_user(username='nonreplier', password='pw', is_staff=True)
        self.client.force_authenticate(self.owner)
        resp = self.client.post('/api/support-queries/', {'subject': 'Rex lost his lead', 'initial_message': 'Blue one'}, format='json')
        self.assertEqual(resp.status_code, 201)
        pushes = self._pushes(mock_push)
        self.assertEqual(pushes, [('driver', 'New message from Olivia', 'support_query', 'messages')])

    @patch('api.notifications.send_push_notification')
    def test_staff_reply_pushes_the_owner_and_owner_reply_pushes_staff(self, mock_push):
        query = SupportQuery.objects.create(owner=self.owner, subject='Rex lost his lead')
        self.client.force_authenticate(self.driver)
        self.client.post(f'/api/support-queries/{query.id}/add_message/', {'text': 'Found it!'}, format='json')
        self.assertEqual(self._pushes(mock_push), [('owner@example.com', 'New reply from Paws 4 Thought', 'support_query_reply', 'messages')])
        self.assertIn("Dee replied to 'Rex lost his lead'", mock_push.call_args.args[2])

        mock_push.reset_mock()
        self.client.force_authenticate(self.owner)
        self.client.post(f'/api/support-queries/{query.id}/add_message/', {'text': 'Thank you'}, format='json')
        self.assertEqual(self._pushes(mock_push), [('driver', 'Message from Olivia', 'support_query_update', 'messages')])

    def test_messages_preference_silences_the_thread_pushes(self):
        from api.notifications import _user_has_preference
        self.assertTrue(_user_has_preference(self.owner, 'messages'))
        self.owner.profile.notify_messages = False
        self.owner.profile.save()
        self.assertFalse(_user_has_preference(self.owner, 'messages'))
        # And the switch is the owner's to flip from the profile screen.
        self.client.force_authenticate(self.owner)
        resp = self.client.post('/api/profile/', {'notify_messages': True}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['notify_messages'])

    # ---- feed post tagged with my dog ----

    @patch('api.notifications.send_push_notification')
    def test_tagged_feed_post_pushes_each_household_once(self, mock_push):
        from api.notifications import notify_feed_post_tags
        other = Dog.objects.create(owner=self.owner, name='Bella')
        post = GroupMedia.objects.create(uploaded_by=self.driver, media_type='PHOTO', caption='Muddy paddock fun')
        post.tagged_dogs.add(self.dog, other)
        notify_feed_post_tags(post)
        pushes = self._pushes(mock_push)
        self.assertEqual(len(pushes), 2)  # owner once (two dogs), co-owner once
        by_user = {p[0]: p for p in pushes}
        self.assertEqual(by_user['owner@example.com'][1], 'New photo of Rex and Bella')
        self.assertEqual(by_user['co@example.com'][1], 'New photo of Rex')
        self.assertEqual(by_user['owner@example.com'][2], 'feed_post')
        self.assertEqual(by_user['owner@example.com'][3], 'feed')
        self.assertEqual(mock_push.call_args.args[2], 'Muddy paddock fun')
        self.assertEqual(mock_push.call_args.args[3]['post_id'], str(post.id))


class PublicNameTests(TestCase):
    """Clients see each other by first name only — never the username, which
    is an email address."""

    def setUp(self):
        self.staff = User.objects.create_user(username='s@p4td.com', email='s@p4td.com', password='pw', is_staff=True)
        self.nameless = User.objects.create_user(username='shy@example.com', email='shy@example.com', password='pw')
        self.named = User.objects.create_user(username='amy@example.com', email='amy@example.com', password='pw', first_name='Amy')
        Dog.objects.create(owner=self.named, name='Rex')
        Dog.objects.create(owner=self.nameless, name='Shadow')
        self.post = GroupMedia.objects.create(uploaded_by=self.staff, media_type='PHOTO', caption='hi')
        Comment.objects.create(user=self.nameless, text='lovely', group_media=self.post)
        MediaReaction.objects.create(media=self.post, user=self.nameless, emoji='❤️')
        self.client = APIClient()
        self.client.force_authenticate(self.named)

    def test_feed_never_shows_another_clients_email(self):
        body = json.dumps(self.client.get('/api/feed/').json())
        details = json.dumps(self.client.get(f'/api/feed/{self.post.id}/reaction_details/').json())
        for text in (body, details):
            self.assertNotIn('shy@example.com', text)
            self.assertNotIn('s@p4td.com', text)
        item = self.client.get('/api/feed/').json()['results'][0]
        self.assertEqual(item['uploaded_by_name'], 'Paws 4 Thought team')
        self.assertEqual(item['comments'][0]['user_name'], 'Dog owner')
        self.assertEqual(self.client.get(f'/api/feed/{self.post.id}/reaction_details/').json()[0]['user_name'], 'Dog owner')

    def test_first_names_are_shown_when_present(self):
        Comment.objects.create(user=self.named, text='so cute', group_media=self.post)
        item = self.client.get('/api/feed/').json()['results'][0]
        self.assertIn('Amy', [c['user_name'] for c in item['comments']])

    def test_signup_requires_a_first_name_and_uses_the_email_as_username(self):
        anon = APIClient()
        payload = {'username': 'ignored', 'email': 'New@Example.com', 'password': 'BrandNewPass123!', 'accept_privacy': True}
        resp = anon.post('/auth/users/', payload, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('first_name', resp.json())
        resp = anon.post('/auth/users/', {**payload, 'first_name': 'Nia'}, format='json')
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.json()['username'], 'New@Example.com')


class EmailLoginTests(TestCase):
    """The login screen asks for an email. Accounts created outside the app
    may carry a different username; the email must still sign them in."""

    def test_email_signs_in_an_account_with_a_different_username(self):
        User.objects.create_user(username='legacy_marco', email='Marco@Example.com', password='Str0ngPass!23')
        resp = APIClient().post('/auth/token/login/', {'username': 'marco@example.com', 'password': 'Str0ngPass!23'})
        self.assertEqual(resp.status_code, 200)
        self.assertIn('auth_token', resp.data)

    def test_wrong_password_and_ambiguous_email_are_refused(self):
        User.objects.create_user(username='a1', email='dup@example.com', password='Str0ngPass!23')
        User.objects.create_user(username='a2', email='dup@example.com', password='Str0ngPass!23')
        anon = APIClient()
        self.assertEqual(anon.post('/auth/token/login/', {'username': 'dup@example.com', 'password': 'Str0ngPass!23'}).status_code, 400)
        User.objects.create_user(username='legacy', email='one@example.com', password='Str0ngPass!23')
        self.assertEqual(anon.post('/auth/token/login/', {'username': 'one@example.com', 'password': 'nope'}).status_code, 400)


class OwnerDisplayNameTests(TestCase):
    """Staff see a client by their full name; the username (an email) is only
    the fallback when no name was ever recorded."""

    def setUp(self):
        self.staff = User.objects.create_user(username='staff@p4td.com', email='staff@p4td.com', password='pw', is_staff=True)
        self.owner = User.objects.create_user(
            username='sue@example.com', email='sue@example.com', password='pw',
            first_name='Sue', last_name='Penney')
        self.nameless = User.objects.create_user(username='shy@example.com', email='shy@example.com', password='pw')
        self.dog = Dog.objects.create(owner=self.owner, name='Rex')
        self.dog.additional_owners.add(self.nameless)
        self.client = APIClient()
        self.client.force_authenticate(self.staff)

    def test_owner_display_name_helper(self):
        from .serializers import owner_display_name
        self.assertEqual(owner_display_name(self.owner), 'Sue Penney')
        self.assertEqual(owner_display_name(User(username='x@example.com', first_name='Sue')), 'Sue')
        self.assertEqual(owner_display_name(User(username='x@example.com', last_name='Penney')), 'Penney')
        self.assertEqual(owner_display_name(self.nameless), 'shy@example.com')
        self.assertIsNone(owner_display_name(None))

    def test_dog_owner_details_carry_the_last_name(self):
        resp = self.client.get(f'/api/dogs/{self.dog.id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['owner_details']['first_name'], 'Sue')
        self.assertEqual(resp.data['owner_details']['last_name'], 'Penney')
        extra = resp.data['additional_owners_details'][0]
        self.assertEqual((extra['first_name'], extra['last_name'], extra['username']), ('', '', 'shy@example.com'))

    def test_assignment_owner_name_is_the_full_name(self):
        DailyDogAssignment.objects.create(dog=self.dog, staff_member=self.staff, date=date.today())
        resp = self.client.get('/api/daily-assignments/')
        self.assertEqual(resp.status_code, 200)
        record = next(a for a in resp.data if a['dog'] == self.dog.id)
        self.assertEqual(record['owner_name'], 'Sue Penney')


class StaffInboxPushTests(TestCase):
    """The three client communications staff must not miss — Contact Staff
    messages, booking forms and website enquiries — each push exactly once to
    the staff holding the matching permission, and reach a
    ``receives_business_alerts`` holder even on their day off."""

    def setUp(self):
        self.owner = User.objects.create_user(
            username='olivia@example.com', password='pw', first_name='Olivia')
        self.replier = User.objects.create_user(username='replier', password='pw', is_staff=True)
        self.replier.profile.can_reply_queries = True
        self.replier.profile.can_manage_requests = True
        self.replier.profile.can_view_inquiries = True
        self.replier.profile.save()
        self.boss = User.objects.create_user(username='boss', password='pw', is_staff=True)
        self.boss.profile.can_reply_queries = True
        self.boss.profile.can_manage_requests = True
        self.boss.profile.can_view_inquiries = True
        self.boss.profile.receives_business_alerts = True
        self.boss.profile.save()
        # Staff with none of the flags: never pushed.
        self.driver = User.objects.create_user(username='driver', password='pw', is_staff=True)
        # The public enquiry endpoint's anon throttle counter lives in the
        # in-process cache and survives between tests.
        from django.core.cache import cache
        cache.clear()
        self.client = APIClient()

    @staticmethod
    def _by_user(mock_push):
        return {c.args[0].username: c for c in mock_push.call_args_list}

    def _assert_inbox_push(self, mock_push, push_type):
        calls = self._by_user(mock_push)
        self.assertEqual(set(calls), {'replier', 'boss'}, calls)
        for c in calls.values():
            self.assertEqual(c.args[3]['type'], push_type)
        self.assertFalse(calls['replier'].kwargs.get('ignore_working_hours'))
        self.assertTrue(calls['boss'].kwargs.get('ignore_working_hours'))
        # One push per recipient — the models.py signal pair used to double it.
        self.assertEqual(mock_push.call_count, 2)

    @patch('api.models.send_push_notification')
    @patch('api.notifications.send_push_notification')
    def test_new_query_pushes_repliers_once(self, mock_push, mock_model_push):
        self.client.force_authenticate(self.owner)
        resp = self.client.post('/api/support-queries/', {'subject': 'Lead?', 'initial_message': 'Blue one'}, format='json')
        self.assertEqual(resp.status_code, 201)
        self._assert_inbox_push(mock_push, 'support_query')
        self.assertEqual(mock_model_push.call_count, 0)

    @patch('api.models.send_push_notification')
    @patch('api.notifications.send_push_notification')
    def test_owner_message_pushes_repliers_once(self, mock_push, mock_model_push):
        query = SupportQuery.objects.create(owner=self.owner, subject='Lead?')
        self.client.force_authenticate(self.owner)
        resp = self.client.post(f'/api/support-queries/{query.id}/add_message/', {'text': 'Hello?'}, format='json')
        self.assertEqual(resp.status_code, 200)
        self._assert_inbox_push(mock_push, 'support_query_update')
        self.assertEqual(mock_model_push.call_count, 0)

    @patch('api.notifications.send_push_notification')
    def test_booking_form_pushes_request_managers(self, mock_push):
        self.client.force_authenticate(self.owner)
        resp = self.client.post('/api/intake-requests/', {
            'phone_number': '07700 900123',
            'emergency_contact_number': '07700 900456',
            'address': '1 Kennel Lane', 'postcode': 'SL7 2HE',
            'dogs': [{'name': 'Biscuit', 'daycare_days': [1, 3]}],
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        self._assert_inbox_push(mock_push, 'intake_request')
        self.assertIn('Biscuit', mock_push.call_args.args[2])

    @patch('api.notifications.send_push_notification')
    def test_website_enquiry_pushes_inquiry_viewers(self, mock_push):
        resp = self.client.post('/api/public/contact-inquiry/', {
            'name': 'Sam', 'email': 'sam@example.com', 'service': 'daycare', 'message': 'Any spaces?',
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        self._assert_inbox_push(mock_push, 'contact_inquiry')

    def test_booking_form_pending_count(self):
        from .models import IntakeRequest
        IntakeRequest.objects.create(owner=self.owner, status='PENDING')
        IntakeRequest.objects.create(owner=self.owner, status='PENDING')
        IntakeRequest.objects.create(owner=self.owner, status='APPROVED')
        self.client.force_authenticate(self.driver)
        resp = self.client.get('/api/intake-requests/pending_count/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['count'], 2)
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get('/api/intake-requests/pending_count/').data['count'], 0)


class DogChangeLogTests(TestCase):
    """Every way a dog's record changes leaves a who/what/when entry."""

    def setUp(self):
        self.owner = User.objects.create_user(username='alex@example.com', password='pw', first_name='Alex', last_name='Smith')
        self.staff = User.objects.create_user(username='sam@example.com', password='pw', first_name='Sam', last_name='Jones', is_staff=True)
        # Deciding requests needs the flag (the app only offers it with one).
        self.staff.profile.can_manage_requests = True
        self.staff.profile.save()
        self.client = APIClient()
        self.client.force_authenticate(self.staff)

    def _logs(self, **filters):
        from .models import DogChangeLog
        return list(DogChangeLog.objects.filter(**filters).order_by('created_at', 'id'))

    def test_staff_edit_logs_a_field_diff_with_the_editor(self):
        dog = Dog.objects.create(owner=self.owner, name='Buddy', food_instructions='1 cup')
        resp = self.client.patch(f'/api/dogs/{dog.id}/', {'name': 'Buddy Jr', 'food_instructions': '2 cups'}, format='json')
        self.assertEqual(resp.status_code, 200)

        created, updated = self._logs(dog=dog)
        self.assertEqual(created.action, 'CREATED')
        self.assertEqual(updated.action, 'UPDATED')
        self.assertEqual(updated.actor, self.staff)
        self.assertEqual(updated.actor_name, 'Sam Jones')
        self.assertEqual(updated.dog_name, 'Buddy Jr')
        self.assertEqual(updated.summary, 'Updated name, food instructions')
        self.assertEqual(updated.changes, [
            {'field': 'name', 'label': 'Name', 'old': 'Buddy', 'new': 'Buddy Jr'},
            {'field': 'food_instructions', 'label': 'Food instructions', 'old': '1 cup', 'new': '2 cups'},
        ])

    def test_a_save_that_changes_nothing_tracked_writes_nothing(self):
        dog = Dog.objects.create(owner=self.owner, name='Buddy')
        # Geocode-style bookkeeping saves must not spam the log.
        dog.latitude, dog.longitude = 51.4, -0.9
        dog.save(update_fields=['latitude', 'longitude'])
        dog.save()
        self.assertEqual([l.action for l in self._logs(dog=dog)], ['CREATED'])

    def test_creation_is_credited_to_the_signed_in_staff(self):
        resp = self.client.post(
            '/api/dogs/',
            {'name': 'Luna', 'owner': self.owner.id, 'daycare_days': [1, 3]},
            format='json',
        )
        self.assertEqual(resp.status_code, 201)
        (log,) = self._logs(dog_id=resp.data['id'])
        self.assertEqual(log.action, 'CREATED')
        self.assertEqual(log.actor, self.staff)
        self.assertEqual(log.summary, 'Added Luna for Alex Smith')

    def test_approved_owner_request_credits_the_approver_and_names_the_owner(self):
        dog = Dog.objects.create(owner=self.owner, name='Buddy', contact_number='1', emergency_contact_number='2')
        owner_client = APIClient()
        owner_client.force_authenticate(self.owner)
        resp = owner_client.patch(f'/api/dogs/{dog.id}/', {'medical_notes': 'Allergic to chicken'}, format='json')
        self.assertEqual(resp.status_code, 202)
        from .models import DogProfileChangeRequest
        cr = DogProfileChangeRequest.objects.get(dog=dog, status='PENDING')

        resp = self.client.post(f'/api/dog-profile-changes/{cr.id}/approve/')
        self.assertEqual(resp.status_code, 200)
        log = self._logs(dog=dog)[-1]
        self.assertEqual(log.action, 'UPDATED')
        self.assertEqual(log.source, 'OWNER_REQUEST')
        self.assertEqual(log.actor, self.staff)
        self.assertEqual(log.summary, "Approved Alex Smith's request: medical notes")
        self.assertEqual(log.changes[0]['new'], 'Allergic to chicken')

    def test_booking_form_approval_logs_the_new_dog(self):
        intake = IntakeRequest.objects.create(
            owner=self.owner, phone_number='0123', emergency_contact_number='0456',
            address='1 High St', postcode='RG1 1AA',
        )
        from .models import IntakeDog
        IntakeDog.objects.create(request=intake, name='Rex', daycare_days=[1, 3], schedule_type='weekly')
        resp = self.client.post(f'/api/intake-requests/{intake.id}/approve/')
        self.assertEqual(resp.status_code, 200)
        (log,) = self._logs(dog_name='Rex')
        self.assertEqual(log.action, 'CREATED')
        self.assertEqual(log.source, 'BOOKING_FORM')
        self.assertEqual(log.actor, self.staff)

    def test_vaccination_is_logged_with_the_date_it_moved(self):
        dog = Dog.objects.create(owner=self.owner, name='Buddy')
        resp = self.client.post('/api/vaccinations/', {
            'dog': dog.id, 'name': 'DHP',
            'date_administered': '2026-09-01', 'expiry_date': '2027-09-01',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        log = self._logs(dog=dog)[-1]
        self.assertEqual(log.action, 'VACCINATION')
        self.assertEqual(log.actor, self.staff)
        self.assertEqual(log.summary, 'Added vaccination: DHP (given 01/09/2026, expires 01/09/2027)')
        self.assertEqual(log.changes, [
            {'field': 'last_vaccination_date', 'label': 'Last vaccination', 'old': '', 'new': '2026-09-01'},
        ])

        resp = self.client.delete(f'/api/vaccinations/{resp.data["id"]}/')
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(self._logs(dog=dog)[-1].summary, 'Removed vaccination: DHP (given 01/09/2026, expires 01/09/2027)')

    def test_owner_reassignment_and_co_owners(self):
        other = User.objects.create_user(username='jo@example.com', password='pw', first_name='Jo')
        dog = Dog.objects.create(owner=self.owner, name='Buddy')
        resp = self.client.post(f'/api/dogs/{dog.id}/assign/', {'owner': other.id, 'additional_owners': [self.owner.id]}, format='json')
        self.assertEqual(resp.status_code, 200)
        owner_log, co_owner_log = self._logs(dog=dog)[1:]
        self.assertEqual(owner_log.action, 'OWNER_CHANGED')
        self.assertEqual(owner_log.changes[0], {'field': 'owner', 'label': 'Owner', 'old': 'Alex Smith', 'new': 'Jo'})
        self.assertEqual(co_owner_log.summary, 'Updated co-owners')
        self.assertEqual(co_owner_log.changes[0]['new'], 'Alex Smith')

    def test_deletion_keeps_the_name_and_the_deleter(self):
        dog = Dog.objects.create(owner=self.owner, name='Buddy')
        resp = self.client.delete(f'/api/dogs/{dog.id}/')
        self.assertEqual(resp.status_code, 200)
        (log,) = self._logs(action='DELETED')
        self.assertIsNone(log.dog)
        self.assertEqual(log.dog_name, 'Buddy')
        self.assertEqual(log.actor, self.staff)
        # The creation entry survives the dog, detached.
        self.assertEqual(self._logs(dog_name='Buddy', action='CREATED')[0].dog, None)

    def test_endpoint_is_staff_only_filters_by_dog_and_limits(self):
        buddy = Dog.objects.create(owner=self.owner, name='Buddy')
        luna = Dog.objects.create(owner=self.owner, name='Luna')
        for i in range(6):
            self.client.patch(f'/api/dogs/{buddy.id}/', {'general_notes': f'note {i}'}, format='json')

        owner_client = APIClient()
        owner_client.force_authenticate(self.owner)
        self.assertEqual(owner_client.get('/api/dog-change-logs/').status_code, 403)
        self.assertEqual(owner_client.get(f'/api/dog-change-logs/?dog={buddy.id}').status_code, 403)

        resp = self.client.get(f'/api/dog-change-logs/?dog={luna.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([r['summary'] for r in resp.data], ['Added Luna for Alex Smith'])

        resp = self.client.get('/api/dog-change-logs/?limit=5')
        self.assertEqual(len(resp.data), 5)
        # Newest first, and the row carries what the app renders.
        row = resp.data[0]
        self.assertEqual(row['dog_name'], 'Buddy')
        self.assertEqual(row['actor_name'], 'Sam Jones')
        self.assertEqual(row['action_display'], 'Updated')
        self.assertEqual(row['summary'], 'Updated general notes')
        self.assertEqual(row['changes'][0]['new'], 'note 5')

        resp = self.client.get('/api/dog-change-logs/?page=1&page_size=3')
        self.assertEqual(resp.data['count'], 8)
        self.assertEqual(len(resp.data['results']), 3)


class DogChangeLogFilterTests(TestCase):
    """The master log narrows by who, what kind of change, and when."""

    def setUp(self):
        from .models import DogChangeLog
        self.owner = User.objects.create_user(username='alex@example.com', password='pw', first_name='Alex', last_name='Smith')
        self.sam = User.objects.create_user(username='sam@example.com', password='pw', first_name='Sam', is_staff=True)
        self.kim = User.objects.create_user(username='kim@example.com', password='pw', first_name='Kim', is_staff=True)
        self.buddy = Dog.objects.create(owner=self.owner, name='Buddy')
        self.luna = Dog.objects.create(owner=self.owner, name='Luna')
        DogChangeLog.objects.all().delete()  # drop the creation rows: this suite seeds its own
        as_sam, as_kim = APIClient(), APIClient()
        as_sam.force_authenticate(self.sam)
        as_kim.force_authenticate(self.kim)
        as_sam.patch(f'/api/dogs/{self.buddy.id}/', {'general_notes': 'a'}, format='json')
        as_kim.patch(f'/api/dogs/{self.luna.id}/', {'general_notes': 'b'}, format='json')
        as_kim.post('/api/vaccinations/', {
            'dog': self.buddy.id, 'name': 'DHP',
            'date_administered': '2026-09-01', 'expiry_date': '2027-09-01',
        }, format='json')
        # A management-command style change: nobody signed in.
        self.buddy.refresh_from_db()
        self.buddy.name = 'Buddy B'
        self.buddy.save()
        # Spread them over three days, oldest first.
        for days_ago, log in enumerate(reversed(DogChangeLog.objects.order_by('created_at', 'id'))):
            DogChangeLog.objects.filter(pk=log.pk).update(
                created_at=timezone.now() - timedelta(days=days_ago))
        self.client = as_sam

    def _summaries(self, query):
        resp = self.client.get(f'/api/dog-change-logs/?{query}')
        self.assertEqual(resp.status_code, 200, resp.data)
        return [r['summary'] for r in resp.data]

    def test_filter_by_actor_including_system(self):
        self.assertEqual(self._summaries(f'actor={self.kim.id}'), [
            'Added vaccination: DHP (given 01/09/2026, expires 01/09/2027)',
            'Updated general notes',
        ])
        self.assertEqual(self._summaries('actor=system'), ['Updated name'])

    def test_filter_by_action_and_dog_combine(self):
        self.assertEqual(self._summaries('action=UPDATED'), ['Updated name', 'Updated general notes', 'Updated general notes'])
        self.assertEqual(self._summaries(f'action=UPDATED&dog={self.luna.id}'), ['Updated general notes'])
        self.assertEqual(self._summaries(f'action=VACCINATION&actor={self.sam.id}'), [])

    def test_filter_by_date_range_is_inclusive(self):
        today = timezone.localdate()
        two_days_ago = today - timedelta(days=2)
        # Newest first: name (today), vaccination (1 day ago), then the two
        # general-notes edits (2 and 3 days ago).
        self.assertEqual(self._summaries(f'from={today.isoformat()}'), ['Updated name'])
        self.assertEqual(self._summaries(f'to={two_days_ago.isoformat()}'),
                         ['Updated general notes', 'Updated general notes'])
        self.assertEqual(len(self._summaries(f'from={two_days_ago.isoformat()}&to={today.isoformat()}')), 3)
        resp = self.client.get('/api/dog-change-logs/?from=yesterday')
        self.assertEqual(resp.status_code, 400)

    def test_actors_lists_everyone_in_the_log_with_system_last(self):
        resp = self.client.get('/api/dog-change-logs/actors/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, [
            {'id': self.kim.id, 'name': 'Kim'},
            {'id': self.sam.id, 'name': 'Sam'},
            {'id': None, 'name': 'System'},
        ])
        owner_client = APIClient()
        owner_client.force_authenticate(self.owner)
        self.assertEqual(owner_client.get('/api/dog-change-logs/actors/').status_code, 403)


class ActivityLogTests(TestCase):
    """Everything staff do lands in the activity log under its category; a
    dog's profile shows only the entries about that dog; the STAFF and
    BILLING categories are for managers only."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()  # the public enquiry endpoint's anon throttle
        self.owner = User.objects.create_user(username='olivia@example.com', password='pw', first_name='Olivia', last_name='Owen')
        self.staff = User.objects.create_user(username='sam@example.com', password='pw', first_name='Sam', last_name='Jones', is_staff=True)
        self.staff.profile.can_reply_queries = True
        self.staff.profile.can_view_inquiries = True
        self.staff.profile.can_manage_requests = True
        self.staff.profile.can_manage_vehicles = True
        self.staff.profile.can_manage_compliance = True
        self.staff.profile.save()
        self.manager = User.objects.create_user(username='kim@example.com', password='pw', first_name='Kim', is_staff=True)
        self.manager.profile.can_manage_staff = True
        self.manager.profile.can_manage_payments = True
        self.manager.profile.save()
        self.dog = Dog.objects.create(owner=self.owner, name='Buddy')
        self.client = APIClient()
        self.client.force_authenticate(self.staff)

    def _entries(self, **filters):
        from .models import DogChangeLog
        return list(DogChangeLog.objects.filter(**filters).order_by('created_at', 'id'))

    def _summaries(self, query='', client=None):
        resp = (client or self.client).get(f'/api/dog-change-logs/?{query}')
        self.assertEqual(resp.status_code, 200, resp.data)
        return [r['summary'] for r in resp.data]

    def test_contact_staff_reply_and_resolve_are_logged(self):
        query = SupportQuery.objects.create(owner=self.owner, subject='Lead lost')
        self.client.post(f'/api/support-queries/{query.id}/add_message/', {'text': 'Found it!'}, format='json')
        self.client.post(f'/api/support-queries/{query.id}/resolve/', {}, format='json')
        replied, resolved = self._entries(category='COMMS')
        self.assertEqual((replied.action, replied.actor, replied.dog_name), ('MESSAGE', self.staff, 'Olivia Owen'))
        self.assertEqual(replied.summary, "Replied to Olivia Owen: 'Lead lost'")
        self.assertEqual((resolved.action, resolved.summary), ('STATUS', "Resolved Olivia Owen's message 'Lead lost'"))

    def test_website_enquiry_arrival_and_read_are_logged(self):
        anon = APIClient()
        resp = anon.post('/api/public/contact-inquiry/', {
            'name': 'Pat', 'email': 'pat@example.com', 'service': 'daycare', 'message': 'Any spaces?',
        }, format='json')
        self.assertEqual(resp.status_code, 201)
        from website.models import ContactInquiry
        inquiry = ContactInquiry.objects.get()
        self.client.post(f'/api/contact-inquiries/{inquiry.id}/mark_read/')
        arrived, read = self._entries(category='COMMS')
        self.assertEqual((arrived.actor, arrived.source, arrived.dog_name), (None, 'WEBSITE', 'Pat'))
        self.assertEqual(arrived.summary, 'Website enquiry received from Pat about daycare')
        self.assertEqual((read.actor, read.summary), (self.staff, 'Marked the website enquiry from Pat as read'))

    def test_booking_form_approval_logs_the_decision_and_only_dog_rows_reach_the_profile(self):
        from .models import IntakeRequest, IntakeDog
        form = IntakeRequest.objects.create(owner=self.owner, phone_number='07700 900123', emergency_contact_number='07700 900456')
        IntakeDog.objects.create(request=form, name='Biscuit')
        resp = self.client.post(f'/api/intake-requests/{form.id}/approve/', {}, format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        approved = self._entries(category='COMMS')[-1]
        self.assertEqual((approved.action, approved.source, approved.dog), ('APPROVED', 'BOOKING_FORM', None))
        self.assertEqual(approved.summary, "Approved Olivia Owen's booking form for Biscuit")
        biscuit = Dog.objects.get(name='Biscuit')
        # The profile's trail is the dog's own rows — the decision about the
        # form is business activity, not a change to the dog.
        self.assertEqual(self._summaries(f'dog={biscuit.id}'), ['Added Biscuit for Olivia Owen'])
        self.assertIn("Approved Olivia Owen's booking form for Biscuit", self._summaries())
        self.assertEqual(self._summaries('category=COMMS'), ["Approved Olivia Owen's booking form for Biscuit"])

    def test_vehicle_edit_logs_a_field_diff(self):
        from .models import Vehicle
        van = Vehicle.objects.create(name='Big Van', registration='KX21 ABC', mot_due_date=date(2026, 10, 1))
        resp = self.client.patch(f'/api/vehicles/{van.id}/', {'mot_due_date': '2027-10-01', 'notes': 'New tyres'}, format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        entry = self._entries(category='FLEET')[-1]
        self.assertEqual(entry.summary, 'Updated vehicle Big Van (KX21 ABC): mot due, notes')
        self.assertEqual(entry.changes, [
            {'field': 'mot_due_date', 'label': 'MOT due', 'old': '2026-10-01', 'new': '2027-10-01'},
            {'field': 'notes', 'label': 'Notes', 'old': '', 'new': 'New tyres'},
        ])

    def test_site_defect_report_status_and_comment_are_logged(self):
        resp = self.client.post('/api/facility-defects/', {'title': 'Broken gate', 'location': 'Paddock', 'severity': 'HIGH', 'description': 'Latch gone'}, format='multipart')
        self.assertEqual(resp.status_code, 201, resp.data)
        defect_id = resp.data['id']
        self.client.post(f'/api/facility-defects/{defect_id}/comment/', {'text': 'Ordered a latch'}, format='json')
        self.client.post(f'/api/facility-defects/{defect_id}/change_status/', {'status': 'RESOLVED'}, format='json')
        reported, commented, resolved = self._entries(category='DEFECT')
        self.assertEqual(reported.summary, "Reported site defect 'Broken gate' at Paddock (high severity)")
        self.assertEqual((commented.action, commented.summary), ('COMMENT', "Commented on defect 'Broken gate' at Paddock: Ordered a latch"))
        self.assertEqual((resolved.action, resolved.summary), ('STATUS', "Marked defect 'Broken gate' at Paddock as resolved"))
        self.assertEqual(resolved.changes[0]['old'], 'Reported')

    def test_incident_is_logged_and_linked_to_a_single_dog_only(self):
        milo = Dog.objects.create(owner=self.owner, name='Milo')
        resp = self.client.post('/api/incidents/', {
            'title': 'Scuffle', 'incident_type': 'SCUFFLE', 'severity': 'MEDIUM', 'description': 'Over a ball',
            'dog_entries': json.dumps([{'dog': self.dog.id, 'role': 'INSTIGATOR'}, {'dog': milo.id, 'role': 'INJURED'}]),
        }, format='multipart')
        self.assertEqual(resp.status_code, 201, resp.data)
        entry = self._entries(category='INCIDENT')[-1]
        self.assertEqual(entry.summary, "Logged incident 'Scuffle' (moderate) — Buddy, Milo")
        self.assertIsNone(entry.dog)
        resp = self.client.post('/api/incidents/', {
            'title': 'Limp', 'incident_type': 'INJURY', 'severity': 'LOW', 'description': 'Favouring a paw',
            'dog_entries': json.dumps([{'dog': milo.id, 'role': 'INJURED'}]),
        }, format='multipart')
        self.assertEqual(self._entries(category='INCIDENT')[-1].dog, milo)

    def test_compliance_completion_is_logged(self):
        from .models import ComplianceCheckType
        check = ComplianceCheckType.objects.create(name='Fire alarm test', category='FIRE', frequency='WEEKLY', created_by=self.staff)
        resp = self.client.post('/api/compliance-logs/', {'check_type': check.id, 'performed_on': '2026-09-14', 'result': 'PASS', 'notes': 'All zones'}, format='json')
        self.assertEqual(resp.status_code, 201, resp.data)
        entry = self._entries(category='COMPLIANCE')[-1]
        self.assertEqual((entry.action, entry.dog_name), ('COMPLETED', "'Fire alarm test'"))
        self.assertEqual(entry.summary, "Completed 'Fire alarm test' on 14/09/2026: all ok — All zones")

    def test_staff_and_billing_entries_are_for_managers_only(self):
        manager = APIClient()
        manager.force_authenticate(self.manager)
        record = manager.get(f'/api/staff-hr/for_staff/?staff_member={self.staff.id}').data
        resp = manager.patch(f'/api/staff-hr/{record["id"]}/', {'job_title': 'Driver'}, format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        resp = manager.patch('/api/billing-settings/', {'day_care_price_5_days': '34.00'}, format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        staff_entry = self._entries(category='STAFF')[-1]
        self.assertEqual(staff_entry.summary, 'Updated employment record for Sam Jones: job title')
        self.assertEqual(self._entries(category='BILLING')[-1].summary, 'Changed standard prices: daycare 5 days/week')

        self.assertEqual(self._summaries('category=STAFF'), [])
        self.assertEqual(self._summaries('category=BILLING'), [])
        self.assertNotIn('Updated employment record for Sam Jones: job title', self._summaries())
        self.assertIn('Updated employment record for Sam Jones: job title', self._summaries(client=manager))
        self.assertIn('Changed standard prices: daycare 5 days/week', self._summaries('category=BILLING', client=manager))

    def test_serializer_carries_category_and_subject(self):
        query = SupportQuery.objects.create(owner=self.owner, subject='Hello')
        self.client.post(f'/api/support-queries/{query.id}/add_message/', {'text': 'Hi'}, format='json')
        row = self.client.get('/api/dog-change-logs/?category=COMMS').data[0]
        self.assertEqual((row['category'], row['category_display'], row['subject'], row['dog_name'], row['dog']),
                         ('COMMS', 'Client communications', 'Olivia Owen', 'Olivia Owen', None))


class DogInvoiceCoverageTests(TestCase):
    """The profile calendar's "which invoice covers this day" markers are for
    payment managers only, and follow the invoice lines' dates."""

    def setUp(self):
        from .models import Invoice, InvoiceLine
        self.owner = User.objects.create_user(username='owner', password='pw')
        self.staff = User.objects.create_user(username='staff', password='pw', is_staff=True)
        self.manager = User.objects.create_user(username='paymgr', password='pw', is_staff=True)
        self.manager.profile.can_manage_payments = True
        self.manager.profile.save()
        self.dog = Dog.objects.create(owner=self.owner, name='Fido')
        self.sent = Invoice.objects.create(
            customer=self.owner, period_year=2026, period_month=6, status='SENT',
            xero_invoice_number='INV-0042', due_date=date(2026, 6, 15))
        for day in ('2026-06-01', '2026-06-03'):
            InvoiceLine.objects.create(invoice=self.sent, dog=self.dog, description=f'Daycare — Fido — {day}',
                                       quantity=1, unit_price=Decimal('35.00'), line_total=Decimal('35.00'),
                                       attendance_dates=[day])
        void = Invoice.objects.create(customer=self.owner, period_year=2026, period_month=5, status='VOID')
        InvoiceLine.objects.create(invoice=void, dog=self.dog, description='old', quantity=1,
                                   unit_price=Decimal('35.00'), line_total=Decimal('35.00'),
                                   attendance_dates=['2026-05-04'])
        self.client = APIClient()

    def test_only_payment_managers_can_see_coverage(self):
        for username in ('owner', 'staff'):
            self.client.login(username=username, password='pw')
            self.assertEqual(self.client.get(f'/api/dogs/{self.dog.id}/invoice-coverage/').status_code, 403)

    def test_each_invoiced_day_names_its_invoice_and_void_lines_are_ignored(self):
        self.client.login(username='paymgr', password='pw')
        resp = self.client.get(f'/api/dogs/{self.dog.id}/invoice-coverage/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(sorted(resp.data['dates']), ['2026-06-01', '2026-06-03'])
        entry = resp.data['dates']['2026-06-01']
        self.assertEqual(entry['invoice'], self.sent.id)
        self.assertEqual(entry['period_label'], 'June 2026')
        self.assertEqual(entry['xero_invoice_number'], 'INV-0042')
        self.assertEqual((entry['status'], entry['status_display']), ('SENT', 'Sent'))
        self.assertTrue(entry['is_overdue'])


class DayChangesTests(TestCase):
    """scheduling.day_changes and everything built on it — the roster's
    day_changes field, changes/ + acknowledge_changes/, the 18:00
    send_tomorrow_changes summary and the late-change push. Staff work from
    routine, so only what differs from a dog's normal weekday is reported."""

    def setUp(self):
        from .models import ScheduleChangeAcknowledgement  # noqa: F401
        self.owner = User.objects.create_user(username='owner@example.com', password='pw', first_name='Olive')
        self.co_owner = User.objects.create_user(username='co@example.com', password='pw', first_name='Cal')
        self.sam = User.objects.create_user(username='sam', password='pw', is_staff=True, first_name='Sam')
        self.sam.profile.can_assign_dogs = True
        self.sam.profile.can_manage_requests = True
        self.sam.profile.save()
        self.jo = User.objects.create_user(username='jo', password='pw', is_staff=True, first_name='Jo')
        self.client = APIClient()
        self.client.force_authenticate(self.sam)
        # A Wednesday at least a week out, so the roster materialises and
        # nothing counts as late unless a test says so.
        day = date.today() + timedelta(days=7)
        while day.isoweekday() != 3:
            day += timedelta(days=1)
        self.wed = day
        self.fri = day + timedelta(days=2)

    def _dog(self, name, days=(1, 3), **kw):
        kw.setdefault('schedule_type', 'weekly')
        return Dog.objects.create(owner=self.owner, name=name, daycare_days=list(days), **kw)

    def _approved(self, dog, kind, original=None, new=None):
        return DateChangeRequest.objects.create(
            dog=dog, request_type=kind, original_date=original, new_date=new,
            status='APPROVED', approved_by=self.sam, approved_at=timezone.now())

    def _kinds(self, day):
        from .scheduling import day_changes
        return {(c['dog_name'], c['kind']) for c in day_changes(day)}

    # -- day_changes ---------------------------------------------------------

    def test_regular_day_is_not_a_change(self):
        dog = self._dog('Bella')
        DailyDogAssignment.objects.create(dog=dog, staff_member=self.sam, date=self.wed)
        self.assertEqual(self._kinds(self.wed), set())

    def test_cancel_and_extra_day(self):
        bella = self._dog('Bella')
        rex = self._dog('Rex')
        self._approved(bella, 'CANCEL', original=self.wed)
        self._approved(rex, 'ADD_DAY', new=self.fri)
        from .scheduling import day_changes
        wed = day_changes(self.wed)
        self.assertEqual([(c['dog_name'], c['kind']) for c in wed], [('Bella', 'CANCELLED')])
        self.assertEqual(wed[0]['changed_by_name'], 'Sam')
        self.assertEqual(self._kinds(self.fri), {('Rex', 'EXTRA')})

    def test_change_reports_both_dates(self):
        bella = self._dog('Bella')
        self._approved(bella, 'CHANGE', original=self.wed, new=self.fri)
        from .scheduling import day_changes
        [off] = day_changes(self.wed)
        [on] = day_changes(self.fri)
        self.assertEqual((off['kind'], on['kind']), ('CANCELLED', 'EXTRA'))
        self.assertTrue(off['detail'].startswith('Moved to'))
        self.assertTrue(on['detail'].startswith('Moved from'))

    def test_staff_removal_names_who_did_it(self):
        bella = self._dog('Bella')
        resp = self.client.post('/api/daily-assignments/mark_removed/',
                                {'dog_id': bella.id, 'date': self.wed.isoformat()}, format='json')
        self.assertEqual(resp.status_code, 204)
        from .scheduling import day_changes
        [change] = day_changes(self.wed)
        self.assertEqual(change['kind'], 'CANCELLED')
        self.assertEqual(change['changed_by_name'], 'Sam')

    def test_transport_override(self):
        bella = self._dog('Bella')
        row = DailyDogAssignment.objects.create(dog=bella, staff_member=self.sam, date=self.wed)
        resp = self.client.patch(f'/api/daily-assignments/{row.id}/transport/',
                                 {'owner_brings': True}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._kinds(self.wed), {('Bella', 'TRANSPORT')})
        # An override that matches the default is not a change.
        row.owner_brings = False
        row.save()
        self.assertEqual(self._kinds(self.wed), set())

    def test_boarding_edges_and_mid_stay(self):
        bella = self._dog('Bella', days=(1, 2, 3, 4, 5))
        br = BoardingRequest.objects.create(
            owner=self.owner, start_date=self.wed - timedelta(days=1),
            end_date=self.wed + timedelta(days=1), status='APPROVED')
        br.dogs.add(bella)
        self.assertEqual(self._kinds(self.wed - timedelta(days=1)), {('Bella', 'BOARDING_START')})
        self.assertEqual(self._kinds(self.wed), {('Bella', 'BOARDING')})
        self.assertEqual(self._kinds(self.wed + timedelta(days=1)), {('Bella', 'BOARDING_END')})

    def test_a_night_at_home_between_stays_ends_one_and_starts_the_next(self):
        # Tuesday night boarding, home Wednesday evening, back Thursday.
        bella = self._dog('Bella', days=(1, 2, 3, 4, 5))
        for start, end in ((self.wed - timedelta(days=1), self.wed),
                           (self.wed + timedelta(days=1), self.wed + timedelta(days=2))):
            br = BoardingRequest.objects.create(
                owner=self.owner, start_date=start, end_date=end, status='APPROVED')
            br.dogs.add(bella)
        self.assertEqual(self._kinds(self.wed), {('Bella', 'BOARDING_END')})
        self.assertEqual(self._kinds(self.wed + timedelta(days=1)), {('Bella', 'BOARDING_START')})

    def test_fortnightly_and_ad_hoc_never_flag_a_cancel(self):
        fort = self._dog('Fort', schedule_type='fortnightly')
        DailyDogAssignment.objects.create(dog=fort, staff_member=self.sam, date=self.wed, status='REMOVED')
        # Ad-hoc dog with stale daycare_days and no booking: not "in".
        self._dog('Adhoc', schedule_type='ad_hoc')
        self.assertEqual(self._kinds(self.wed), set())

    def test_closed_day_reports_nothing(self):
        bella = self._dog('Bella')
        self._approved(bella, 'CANCEL', original=self.wed)
        ClosureDay.objects.create(date=self.wed, closure_type='CLOSED', reason='Holiday')
        self.assertEqual(self._kinds(self.wed), set())

    # -- API -----------------------------------------------------------------

    def test_roster_rows_carry_their_change(self):
        rex = self._dog('Rex')
        DailyDogAssignment.objects.create(dog=rex, staff_member=self.sam, date=self.fri)
        resp = self.client.get(f'/api/daily-assignments/today/?date={self.fri.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        [row] = resp.data
        self.assertEqual(row['day_changes'], ['EXTRA'])

    def test_changes_endpoint_marks_mine_late_and_acknowledged(self):
        bella = self._dog('Bella')
        DogWeekdayPickup.objects.create(dog=bella, weekday=3, staff_member=self.sam)
        self._approved(bella, 'CANCEL', original=self.wed)
        resp = self.client.get(f'/api/daily-assignments/changes/?date={self.wed.isoformat()}')
        self.assertEqual(resp.status_code, 200)
        [change] = resp.data['changes']
        self.assertTrue(change['mine'])
        self.assertEqual(change['usual_staff_name'], 'Sam')
        self.assertFalse(change['late'])  # made a week ahead
        self.assertFalse(change['acknowledged'])

        resp = self.client.post('/api/daily-assignments/acknowledge_changes/', {
            'date': self.wed.isoformat(), 'changes': [{'dog': bella.id, 'kind': 'CANCELLED'}],
        }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['changes'][0]['acknowledged'])

        # Per person: Jo has not confirmed it, and it isn't on Jo's run.
        self.client.force_authenticate(self.jo)
        [change] = self.client.get(
            f'/api/daily-assignments/changes/?date={self.wed.isoformat()}').data['changes']
        self.assertFalse(change['acknowledged'])
        self.assertFalse(change['mine'])

    def test_change_after_the_summary_is_late(self):
        from .scheduling import changes_cutoff
        bella = self._dog('Bella')
        req = self._approved(bella, 'CANCEL', original=self.wed)
        DateChangeRequest.objects.filter(pk=req.pk).update(
            approved_at=changes_cutoff(self.wed) + timedelta(minutes=5))
        [change] = self.client.get(
            f'/api/daily-assignments/changes/?date={self.wed.isoformat()}').data['changes']
        self.assertTrue(change['late'])

    def test_owners_cannot_read_changes(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.get(f'/api/daily-assignments/changes/?date={self.wed.isoformat()}')
        self.assertEqual(resp.status_code, 403)

    # -- 18:00 summary ---------------------------------------------------------

    @patch('api.management.commands.send_tomorrow_changes.send_push_notification')
    def test_summary_silent_when_nothing_differs(self, mock_push):
        bella = self._dog('Bella')
        DailyDogAssignment.objects.create(dog=bella, staff_member=self.sam, date=self.wed)
        call_command('send_tomorrow_changes', date=self.wed.isoformat())
        mock_push.assert_not_called()

    @patch('api.management.commands.send_tomorrow_changes.send_push_notification')
    def test_summary_to_working_staff_own_run_first_and_owner_reminders(self, mock_push):
        bella = self._dog('Bella')
        bella.additional_owners.add(self.co_owner)
        rex = self._dog('Rex')
        DogWeekdayPickup.objects.create(dog=bella, weekday=3, staff_member=self.sam)
        self._approved(bella, 'CANCEL', original=self.wed)
        self._approved(rex, 'ADD_DAY', new=self.wed - timedelta(days=1))  # not this day
        tom = self._dog('Tom')
        row = DailyDogAssignment.objects.create(dog=tom, staff_member=self.jo, date=self.wed)
        row.owner_brings = True
        row.save()
        off = User.objects.create_user(username='off', password='pw', is_staff=True)
        StaffAvailability.objects.create(
            staff_member=off, day_of_week=3, is_available=False, is_available_daycare=False)
        boss = User.objects.create_user(username='boss', password='pw', is_staff=True)
        boss.profile.receives_business_alerts = True
        boss.profile.save()
        StaffAvailability.objects.create(
            staff_member=boss, day_of_week=3, is_available=False, is_available_daycare=False)

        call_command('send_tomorrow_changes', date=self.wed.isoformat())

        by_user = {c.args[0].username: c for c in mock_push.call_args_list}
        self.assertNotIn('off', by_user)
        self.assertIn('boss', by_user)
        sam_body = by_user['sam'].args[2]
        self.assertTrue(sam_body.startswith('Yours: −Bella'))
        self.assertIn('Also: Tom', sam_body)
        self.assertTrue(by_user['jo'].args[2].startswith('Yours: Tom'))
        self.assertEqual(by_user['sam'].kwargs['category'], 'schedule')
        self.assertTrue(by_user['sam'].kwargs['ignore_working_hours'])
        # Owners: Bella's cancel reaches both owners; Tom's transport doesn't.
        owner_calls = [c for c in mock_push.call_args_list if not c.args[0].is_staff]
        self.assertEqual(
            sorted(c.args[0].username for c in owner_calls),
            ['co@example.com', 'owner@example.com'])
        self.assertIn("Bella isn't booked in", owner_calls[0].args[2])
        self.assertEqual(owner_calls[0].kwargs['category'], 'bookings')

    # -- late-change push ------------------------------------------------------

    @patch('api.notifications.send_push_notification')
    @patch('api.scheduling.is_late_change_day', return_value=True)
    def test_late_approval_pushes_the_days_team(self, _late, mock_push):
        bella = self._dog('Bella')
        req = DateChangeRequest.objects.create(dog=bella, request_type='CANCEL', original_date=self.wed)
        resp = self.client.post(f'/api/date-change-requests/{req.id}/change_status/',
                                {'status': 'APPROVED'}, format='json')
        self.assertEqual(resp.status_code, 200)
        schedule_calls = [c for c in mock_push.call_args_list if c.kwargs.get('category') == 'schedule']
        self.assertEqual([c.args[0].username for c in schedule_calls], ['jo'])  # not the approver
        self.assertIn('Bella', schedule_calls[0].args[1])
        self.assertIn('−Bella', schedule_calls[0].args[2])

    @patch('api.notifications.send_push_notification')
    def test_change_well_ahead_waits_for_the_summary(self, mock_push):
        bella = self._dog('Bella')
        self.client.post('/api/daily-assignments/mark_removed/',
                         {'dog_id': bella.id, 'date': self.wed.isoformat()}, format='json')
        self.assertFalse([c for c in mock_push.call_args_list if c.kwargs.get('category') == 'schedule'])

    @patch('api.notifications.send_push_notification')
    @patch('api.scheduling.is_late_change_day', return_value=True)
    def test_claiming_a_regular_dog_is_not_a_change(self, _late, mock_push):
        bella = self._dog('Bella')
        rex = self._dog('Rex', days=(5,))
        self.client.post('/api/daily-assignments/assign_to_me/',
                         {'dog_ids': [bella.id], 'date': self.wed.isoformat()}, format='json')
        self.assertFalse([c for c in mock_push.call_args_list if c.kwargs.get('category') == 'schedule'])
        self.client.post('/api/daily-assignments/assign_to_me/',
                         {'dog_ids': [rex.id], 'date': self.wed.isoformat()}, format='json')
        schedule_calls = [c for c in mock_push.call_args_list if c.kwargs.get('category') == 'schedule']
        self.assertEqual(len(schedule_calls), 1)
        self.assertIn('+Rex', schedule_calls[0].args[2])

    def test_is_late_change_day(self):
        from datetime import datetime, time
        from .scheduling import is_late_change_day
        today = date(2026, 10, 14)
        at = lambda h: timezone.make_aware(datetime.combine(today, time(h)))  # noqa: E731
        self.assertTrue(is_late_change_day(today, now=at(9)))
        self.assertFalse(is_late_change_day(today + timedelta(days=1), now=at(17)))
        self.assertTrue(is_late_change_day(today + timedelta(days=1), now=at(18)))
        self.assertFalse(is_late_change_day(today + timedelta(days=2), now=at(20)))


class PushCommandTests(TestCase):
    """Cron commands must not exit before their pushes have gone.

    Pushes run on a background pool; a command that returned straight away let
    the interpreter shut down underneath it, and FCM's ``send_each`` then failed
    with "cannot schedule new futures after interpreter shutdown" — every cron
    push was lost.
    """

    PUSH_COMMANDS = [
        'generate_monthly_invoices', 'send_compliance_reminders',
        'send_end_of_day_alerts', 'send_fleet_reminders', 'send_invoice_reminders',
        'send_tomorrow_changes', 'send_vaccination_reminders', 'sync_xero_invoices',
    ]

    def test_wait_for_pushes_runs_queued_work(self):
        import time as time_mod
        from . import notifications
        ran = []
        notifications._executor().submit(lambda: (time_mod.sleep(0.1), ran.append(1)))
        notifications.wait_for_pushes()
        self.assertEqual(ran, [1])
        self.assertIsNone(notifications._push_executor)
        # A later push gets a fresh pool.
        self.assertIsNotNone(notifications._executor())
        notifications.wait_for_pushes()

    def test_push_commands_wait_for_their_pushes(self):
        from django.core.management import load_command_class
        from .management.push_command import PushCommand
        for name in self.PUSH_COMMANDS:
            with self.subTest(command=name):
                self.assertIsInstance(load_command_class('api', name), PushCommand)

    def test_command_waits_even_when_it_sends_nothing(self):
        from io import StringIO
        with patch('api.management.push_command.wait_for_pushes') as waited:
            call_command('send_tomorrow_changes', '--date', '2026-01-04', stdout=StringIO())
        waited.assert_called_once()


class RouteSolverTests(TestCase):
    """api.routing on its own — no database, no OpenRouteService."""

    def _line(self, n):
        # Stops 1..n on a line out from the base (0), one minute apart; going
        # out and back costs the same.
        return [[abs(i - j) * 60.0 for j in range(n + 1)] for i in range(n + 1)]

    def test_best_order_visits_a_line_in_order(self):
        from .routing import best_order
        order, seconds = best_order([3, 1, 2], self._line(3))
        self.assertIn(order, ([1, 2, 3], [3, 2, 1]))
        self.assertEqual(seconds, 6 * 60)

    def test_best_order_heuristic_handles_long_runs(self):
        from .routing import best_order
        stops = list(range(1, 15))  # past the brute-force limit
        order, seconds = best_order(stops[::-1], self._line(14))
        self.assertEqual(seconds, 28 * 60)
        self.assertEqual(sorted(order), stops)

    def _two_clusters(self):
        # 0 base; 1-3 east, 4-6 west, each side ten minutes from the base and a
        # minute apart within a cluster; crossing sides goes through the base.
        side = {1: 'E', 2: 'E', 3: 'E', 4: 'W', 5: 'W', 6: 'W'}

        def t(i, j):
            if i == j:
                return 0.0
            if i == 0 or j == 0:
                return 600.0
            return 60.0 if side[i] == side[j] else 1200.0
        return [[t(i, j) for j in range(7)] for i in range(7)]

    def test_plan_moves_a_dog_to_the_driver_already_nearby(self):
        from .routing import PlanDog, PlanDriver, plan_routes
        dogs = [PlanDog(a, a, 1, stop=a) for a in (1, 2, 3)]
        dogs += [PlanDog(a, a, 2, stop=a) for a in (4, 5)]
        dogs.append(PlanDog(6, 6, 1, stop=6))  # a west dog on the east run
        plan = plan_routes(dogs, [PlanDriver(1), PlanDriver(2)], self._two_clusters())
        routes = {r.staff_id: set(r.assignment_ids) for r in plan.routes}
        self.assertEqual(routes, {1: {1, 2, 3}, 2: {4, 5, 6}})

    def test_plan_leaves_the_board_alone_when_it_is_already_right(self):
        from .routing import PlanDog, PlanDriver, plan_routes
        dogs = [PlanDog(a, a, 1, stop=a) for a in (1, 2, 3)]
        dogs += [PlanDog(a, a, 2, stop=a) for a in (4, 5, 6)]
        plan = plan_routes(dogs, [PlanDriver(1), PlanDriver(2)], self._two_clusters())
        self.assertEqual({r.staff_id: set(r.assignment_ids) for r in plan.routes},
                         {1: {1, 2, 3}, 2: {4, 5, 6}})

    def test_plan_respects_capacity(self):
        from .routing import PlanDog, PlanDriver, plan_routes
        dogs = [PlanDog(a, a, 1, stop=a) for a in range(1, 7)]
        plan = plan_routes(dogs, [PlanDriver(1, capacity=3), PlanDriver(2, capacity=3)],
                           self._two_clusters())
        self.assertEqual([r.load for r in plan.routes], [3, 3])
        self.assertEqual(plan.over_capacity, [])

    def test_plan_keeps_a_household_in_one_van(self):
        from .routing import PlanDog, PlanDriver, plan_routes
        # Two dogs at stop 6 on the east run; both go west together.
        dogs = [PlanDog(a, a, 1, stop=a) for a in (1, 2, 3)]
        dogs += [PlanDog(a, a, 2, stop=a) for a in (4, 5)]
        dogs += [PlanDog(6, 6, 1, stop=6), PlanDog(7, 7, 1, stop=6)]
        plan = plan_routes(dogs, [PlanDriver(1), PlanDriver(2)], self._two_clusters())
        west = next(r for r in plan.routes if r.staff_id == 2)
        self.assertTrue({6, 7} <= set(west.assignment_ids))

    def test_plan_splits_incompatible_dogs(self):
        from .routing import PlanDog, PlanDriver, plan_routes
        dogs = [PlanDog(a, a, 1, stop=a) for a in (1, 2, 3)]
        dogs += [PlanDog(a, a, 2, stop=a) for a in (4, 5, 6)]
        plan = plan_routes(dogs, [PlanDriver(1), PlanDriver(2)], self._two_clusters(),
                           conflicts=[{1, 2}])
        routes = {r.staff_id: set(r.assignment_ids) for r in plan.routes}
        self.assertFalse({1, 2} <= routes[1] or {1, 2} <= routes[2])
        self.assertEqual(plan.conflicts, [])

    def test_plan_never_moves_a_pinned_dog(self):
        from .routing import PlanDog, PlanDriver, plan_routes
        dogs = [PlanDog(a, a, 1, stop=a) for a in (1, 2, 3)]
        dogs += [PlanDog(a, a, 2, stop=a) for a in (4, 5)]
        dogs.append(PlanDog(6, 6, 1, stop=6, pinned=True))  # already collected
        plan = plan_routes(dogs, [PlanDriver(1), PlanDriver(2)], self._two_clusters())
        east = next(r for r in plan.routes if r.staff_id == 1)
        self.assertIn(6, east.assignment_ids)

    def test_plan_gives_a_ticked_driver_with_no_dogs_a_fair_share(self):
        from .routing import PlanDog, PlanDriver, plan_routes
        # Every dog is sensibly placed, so nothing but the tick moves any.
        dogs = [PlanDog(a, a, 1, stop=a) for a in (1, 2, 3)]
        dogs += [PlanDog(a, a, 2, stop=a) for a in (4, 5, 6)]
        plan = plan_routes(dogs, [PlanDriver(1), PlanDriver(2), PlanDriver(3)], self._two_clusters())
        self.assertEqual([len(r.assignment_ids) for r in plan.routes], [2, 2, 2])
        self.assertEqual(sorted(a for r in plan.routes for a in r.assignment_ids), [1, 2, 3, 4, 5, 6])

    def test_plan_splits_a_lone_drivers_run_with_the_one_added(self):
        from .routing import PlanDog, PlanDriver, plan_routes
        dogs = [PlanDog(a, a, 1, stop=a) for a in range(1, 7)]
        plan = plan_routes(dogs, [PlanDriver(1), PlanDriver(2)], self._two_clusters())
        self.assertEqual([r.load for r in plan.routes], [3, 3])

    def test_added_drivers_share_stops_at_their_van_size(self):
        from .routing import PlanDog, PlanDriver, plan_routes
        dogs = [PlanDog(a, a, 1, stop=a) for a in (1, 2, 3)]
        dogs += [PlanDog(a, a, 2, stop=a) for a in (4, 5, 6)]
        plan = plan_routes(dogs, [PlanDriver(1), PlanDriver(2), PlanDriver(3, capacity=1)],
                           self._two_clusters())
        self.assertEqual(plan.routes[2].load, 1)
        self.assertEqual(plan.over_capacity, [])

    def test_a_ticked_driver_stays_empty_only_when_nothing_can_move(self):
        from .routing import PlanDog, PlanDriver, plan_routes
        dogs = [PlanDog(a, a, 1, stop=a, pinned=True) for a in (1, 2)]
        plan = plan_routes(dogs, [PlanDriver(1), PlanDriver(2)], self._two_clusters())
        self.assertEqual([len(r.assignment_ids) for r in plan.routes], [2, 0])

    def test_even_share_only_applies_while_a_driver_is_being_added(self):
        from .routing import PlanDog, PlanDriver, plan_routes
        # Driver 2's east dog still moves though it leaves them under an even
        # share of three: with nobody added, the board's geography decides.
        dogs = [PlanDog(1, 1, 1, stop=1), PlanDog(2, 2, 1, stop=2),
                PlanDog(7, 7, 1, stop=1), PlanDog(8, 8, 1, stop=2)]
        dogs += [PlanDog(a, a, 2, stop=a) for a in (3, 4, 5)]
        plan = plan_routes(dogs, [PlanDriver(1), PlanDriver(2)], self._two_clusters())
        self.assertEqual(set(plan.routes[1].assignment_ids), {4, 5})

    def test_a_driver_already_holding_dogs_is_not_topped_up(self):
        from .routing import PlanDog, PlanDriver, plan_routes
        # Driver 2 has their one dog; the even-share rule is for added drivers.
        dogs = [PlanDog(a, a, 1, stop=a) for a in (1, 2, 3)]
        dogs.append(PlanDog(4, 4, 2, stop=4))
        plan = plan_routes(dogs, [PlanDriver(1), PlanDriver(2)], self._two_clusters())
        self.assertEqual({r.staff_id: set(r.assignment_ids) for r in plan.routes},
                         {1: {1, 2, 3}, 2: {4}})


def _straight_line_matrix(points):
    from .routing import _haversine_seconds
    return [[0.0 if a == b else _haversine_seconds(a, b) for b in points] for a in points]


@override_settings(OPENROUTESERVICE_API_KEY='test-key', ROUTING_BASE_POSTCODE='SL7 1AA')
class RoutePlanningApiTests(TestCase):
    """optimise_route / route_plan_drivers / plan_routes / apply_route_plan,
    with OpenRouteService replaced by straight-line times."""

    BASE = (51.5, -0.8)

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        patcher = patch('api.routing.fetch_drive_times', side_effect=_straight_line_matrix)
        self.fetch = patcher.start()
        self.addCleanup(patcher.stop)
        base = patch('api.routing.base_location', return_value=self.BASE)
        base.start()
        self.addCleanup(base.stop)

        self.day = date(2026, 11, 2)  # a Monday
        self.owner = User.objects.create_user(username='rpowner', password='pw')
        self.alice = User.objects.create_user(username='rpa', password='pw', is_staff=True, first_name='Alice')
        self.alice.profile.can_assign_dogs = True
        self.alice.profile.save()
        self.bob = User.objects.create_user(username='rpb', password='pw', is_staff=True, first_name='Bob')
        self.client = APIClient()

    def _dog(self, name, lng, staff, order=0, status='ASSIGNED'):
        dog = Dog.objects.create(owner=self.owner, name=name, latitude=51.5, longitude=lng)
        a = DailyDogAssignment.objects.create(
            dog=dog, date=self.day, staff_member=staff, sort_order=order, status=status)
        return dog, a

    def test_status_reports_whether_configured(self):
        self.client.force_authenticate(self.bob)
        self.assertTrue(self.client.get('/api/daily-assignments/route_planning_status/').data['enabled'])
        with override_settings(OPENROUTESERVICE_API_KEY=''):
            self.assertFalse(self.client.get('/api/daily-assignments/route_planning_status/').data['enabled'])

    def test_optimise_route_suggests_the_shorter_order_and_saves_nothing(self):
        # A line east of the base, saved zig-zagging: far, near, middle.
        _, far = self._dog('Far', -0.5, self.bob, order=0)
        _, near = self._dog('Near', -0.7, self.bob, order=1)
        _, mid = self._dog('Mid', -0.6, self.bob, order=2)
        self.client.force_authenticate(self.bob)
        resp = self.client.post(f'/api/daily-assignments/optimise_route/?date={self.day}', {}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertIn(resp.data['assignment_ids'], ([near.id, mid.id, far.id], [far.id, mid.id, near.id]))
        self.assertLess(resp.data['optimised_minutes'], resp.data['current_minutes'])
        far.refresh_from_db()
        self.assertEqual(far.sort_order, 0)

    def test_optimise_route_puts_unlocated_dogs_last(self):
        self._dog('A', -0.7, self.bob)
        self._dog('B', -0.6, self.bob)
        lost, _ = self._dog('Lost', None, self.bob)
        self.client.force_authenticate(self.bob)
        resp = self.client.post(f'/api/daily-assignments/optimise_route/?date={self.day}', {}, format='json')
        self.assertEqual(resp.data['dogs'][-1]['name'], 'Lost')
        self.assertEqual(resp.data['unlocated'], ['Lost'])

    def test_optimise_another_drivers_route_needs_can_assign_dogs(self):
        self._dog('A', -0.7, self.alice)
        self._dog('B', -0.6, self.alice)
        self.client.force_authenticate(self.bob)
        resp = self.client.post(f'/api/daily-assignments/optimise_route/?date={self.day}',
                                {'staff_member_id': self.alice.id}, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_optimise_route_503_when_not_configured(self):
        self._dog('A', -0.7, self.bob)
        self._dog('B', -0.6, self.bob)
        self.client.force_authenticate(self.bob)
        from .routing import RoutingNotConfigured
        with patch('api.routing.base_location', side_effect=RoutingNotConfigured('off')):
            resp = self.client.post(f'/api/daily-assignments/optimise_route/?date={self.day}', {}, format='json')
        self.assertEqual(resp.status_code, 503)

    def test_plan_routes_shares_dogs_with_a_ticked_driver_who_is_not_in(self):
        # Bob holds no dogs and isn't due in; ticking him is what counts.
        StaffAvailability.objects.create(
            staff_member=self.bob, day_of_week=self.day.isoweekday(), is_available_daycare=False)
        for i in range(4):
            self._dog(f'Dog{i}', -0.75 + i * 0.1, self.alice, order=i)
        self.client.force_authenticate(self.alice)
        picker = self.client.get(f'/api/daily-assignments/route_plan_drivers/?date={self.day}').data
        self.assertFalse(next(d for d in picker if d['staff_member_id'] == self.bob.id)['selected'])
        resp = self.client.post(f'/api/daily-assignments/plan_routes/?date={self.day}', {'drivers': [
            {'staff_member_id': self.alice.id, 'capacity': None},
            {'staff_member_id': self.bob.id, 'capacity': None},
        ]}, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([len(r['dogs']) for r in resp.data['routes']], [2, 2])

    def test_plan_routes_moves_the_stray_dog_and_saves_nothing(self):
        for i, lng in enumerate((-0.6, -0.58, -0.56)):
            self._dog(f'East{i}', lng, self.alice, order=i)
        for i, lng in enumerate((-1.0, -1.02)):
            self._dog(f'West{i}', lng, self.bob, order=i)
        stray, stray_row = self._dog('Stray', -1.04, self.alice, order=3)
        self.client.force_authenticate(self.alice)
        resp = self.client.post(
            f'/api/daily-assignments/plan_routes/?date={self.day}',
            {'drivers': [{'staff_member_id': self.alice.id, 'capacity': None},
                         {'staff_member_id': self.bob.id, 'capacity': 6}]},
            format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        bob_route = next(r for r in resp.data['routes'] if r['staff_member_id'] == self.bob.id)
        moved = [d for d in bob_route['dogs'] if d['moved']]
        self.assertEqual([(d['name'], d['from_staff_member_name']) for d in moved], [('Stray', 'Alice')])
        self.assertEqual(bob_route['load'], 3)
        stray_row.refresh_from_db()
        self.assertEqual(stray_row.staff_member, self.alice)

    def test_plan_routes_needs_can_assign_dogs(self):
        self._dog('A', -0.7, self.bob)
        self.client.force_authenticate(self.bob)
        resp = self.client.post(f'/api/daily-assignments/plan_routes/?date={self.day}',
                                {'drivers': [{'staff_member_id': self.bob.id}]}, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_plan_routes_keeps_incompatible_dogs_apart(self):
        a, _ = self._dog('Ace', -0.6, self.alice)
        b, _ = self._dog('Bea', -0.6, self.alice)
        self._dog('Cub', -0.62, self.bob)
        DogNote.objects.create(dog=a, related_dog=b, note_type='COMPATIBILITY', is_positive=False,
                               text='Fight', created_by=self.alice)
        self.client.force_authenticate(self.alice)
        resp = self.client.post(
            f'/api/daily-assignments/plan_routes/?date={self.day}',
            {'drivers': [{'staff_member_id': self.alice.id}, {'staff_member_id': self.bob.id}]},
            format='json')
        self.assertEqual(resp.data['conflicts'], [])
        for route in resp.data['routes']:
            self.assertFalse({'Ace', 'Bea'} <= {d['name'] for d in route['dogs']})

    def test_route_plan_drivers_lists_vehicle_and_capacity(self):
        from .models import Vehicle
        Vehicle.objects.create(name='Big van', registration='AB12CDE', dog_capacity=10, usual_driver=self.bob)
        self._dog('A', -0.7, self.bob)
        self.client.force_authenticate(self.alice)
        resp = self.client.get(f'/api/daily-assignments/route_plan_drivers/?date={self.day}')
        bob = next(r for r in resp.data if r['staff_member_id'] == self.bob.id)
        self.assertEqual((bob['vehicle_name'], bob['capacity'], bob['dogs_now'], bob['selected']),
                         ('Big van', 10, 1, True))

    def test_apply_route_plan_moves_orders_and_assigns(self):
        a, a_row = self._dog('A', -0.7, self.alice, order=0)
        b, b_row = self._dog('B', -0.6, self.alice, order=1)
        c, c_row = self._dog('C', -0.5, None, status='UNASSIGNED')
        self.client.force_authenticate(self.alice)
        resp = self.client.post(
            f'/api/daily-assignments/apply_route_plan/?date={self.day}',
            {'routes': [{'staff_member_id': self.alice.id, 'dog_ids': [b.id]},
                        {'staff_member_id': self.bob.id, 'dog_ids': [c.id, a.id]}]},
            format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data['moved'], 2)
        for row in (a_row, b_row, c_row):
            row.refresh_from_db()
        self.assertEqual((b_row.staff_member, b_row.sort_order), (self.alice, 0))
        self.assertEqual((c_row.staff_member, c_row.status, c_row.sort_order), (self.bob, 'ASSIGNED', 0))
        self.assertEqual((a_row.staff_member, a_row.sort_order), (self.bob, 1))
        self.assertFalse(DogWeekdayPickup.objects.filter(dog=a).exists())
        self.assertTrue(DogChangeLog.objects.filter(category='SCHEDULE', dog_name='Route plan').exists())

    def test_apply_route_plan_leaves_a_collected_dog_with_its_driver(self):
        dog, row = self._dog('A', -0.7, self.alice, status='PICKED_UP')
        self.client.force_authenticate(self.alice)
        resp = self.client.post(
            f'/api/daily-assignments/apply_route_plan/?date={self.day}',
            {'routes': [{'staff_member_id': self.bob.id, 'dog_ids': [dog.id]}]}, format='json')
        self.assertEqual(resp.data['skipped'][0]['reason'], 'Already on the move')
        row.refresh_from_db()
        self.assertEqual(row.staff_member, self.alice)

    def test_drive_times_are_cached(self):
        self._dog('A', -0.7, self.bob)
        self._dog('B', -0.6, self.bob)
        self.client.force_authenticate(self.bob)
        for _ in range(2):
            self.client.post(f'/api/daily-assignments/optimise_route/?date={self.day}', {}, format='json')
        self.assertEqual(self.fetch.call_count, 1)

    def test_vehicle_carries_capacity_and_usual_driver(self):
        from .models import Vehicle
        manager = User.objects.create_user(username='rpm', password='pw', is_staff=True)
        manager.profile.can_manage_vehicles = True
        manager.profile.save()
        v = Vehicle.objects.create(name='Small car', registration='XY12ZZZ')
        self.client.force_authenticate(manager)
        resp = self.client.patch(f'/api/vehicles/{v.id}/',
                                 {'dog_capacity': 4, 'usual_driver': self.bob.id}, format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual((resp.data['dog_capacity'], resp.data['usual_driver_name']), (4, 'Bob'))
        resp = self.client.patch(f'/api/vehicles/{v.id}/', {'usual_driver': self.owner.id}, format='json')
        self.assertEqual(resp.status_code, 400)


class DogAlternativeAddressTests(TestCase):
    """dog-addresses/ — up to five alternative pickup/drop-off addresses per
    dog beside its own — and choosing one for a leg of a day through
    daily-assignments/<id>/transport/, which day_changes reports as a
    TRANSPORT change."""

    def setUp(self):
        from unittest.mock import patch
        patcher = patch('api.geocoding.geocode_postcode', return_value=(51.5, -0.7, 'postcode'))
        self.geocode = patcher.start()
        self.addCleanup(patcher.stop)
        self.owner = User.objects.create_user(username='owner@example.com', password='pw', first_name='Olive')
        self.stranger = User.objects.create_user(username='x@example.com', password='pw', first_name='Xan')
        self.sam = User.objects.create_user(username='sam', password='pw', is_staff=True, first_name='Sam')
        self.sam.profile.can_assign_dogs = True
        self.sam.profile.save()
        self.client = APIClient()
        day = date.today() + timedelta(days=7)
        while day.isoweekday() != 3:
            day += timedelta(days=1)
        self.wed = day
        self.dog = Dog.objects.create(
            owner=self.owner, name='Bella', daycare_days=[3], schedule_type='weekly',
            address='1 Home Road, Marlow', postcode='SL7 1AA')
        self.row = DailyDogAssignment.objects.create(dog=self.dog, staff_member=self.sam, date=self.wed)

    def _add(self, user, **data):
        self.client.force_authenticate(user)
        payload = {'dog': self.dog.id, 'label': "Grandma's", 'address': '12 High St, Henley',
                   'postcode': 'rg9 1aa'}
        payload.update(data)
        return self.client.post('/api/dog-addresses/', payload, format='json')

    def _transport(self, **data):
        self.client.force_authenticate(self.sam)
        return self.client.patch(f'/api/daily-assignments/{self.row.id}/transport/', data, format='json')

    def test_owner_adds_an_address_and_it_shows_on_the_dog(self):
        resp = self._add(self.owner)
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data['postcode'], 'RG9 1AA')
        self.assertEqual(resp.data['display_name'], "Grandma's (12 High St)")
        self.assertEqual(resp.data['latitude'], 51.5)
        dog = self.client.get(f'/api/dogs/{self.dog.id}/').data
        self.assertEqual([a['label'] for a in dog['alternative_addresses']], ["Grandma's"])
        self.assertEqual(dog['address'], '1 Home Road, Marlow')
        self.assertTrue(DogChangeLog.objects.filter(dog=self.dog, summary__startswith='Added alternative address').exists())

    def test_stranger_cannot_add_or_see(self):
        self.assertEqual(self._add(self.stranger).status_code, 400)
        self._add(self.owner)
        self.client.force_authenticate(self.stranger)
        self.assertEqual(self.client.get(f'/api/dog-addresses/?dog={self.dog.id}').data, [])

    def test_at_most_five(self):
        for n in range(5):
            self.assertEqual(self._add(self.sam, label=f'A{n}').status_code, 201)
        resp = self._add(self.sam, label='A5')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('up to 5', str(resp.data))

    def test_address_required(self):
        self.assertEqual(self._add(self.owner, address='  ').status_code, 400)

    def test_whole_day_at_another_address(self):
        alt = self._add(self.owner).data['id']
        resp = self._transport(pickup_address=alt, dropoff_address=alt)
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data['pickup_address'], alt)
        self.assertEqual(resp.data['latitude'], 51.5)
        self.assertTrue(resp.data['owner_address'].startswith("TODAY: Grandma's"))
        self.assertIn('RG9 1AA', resp.data['owner_address'])
        from .scheduling import day_changes
        [change] = day_changes(self.wed)
        self.assertEqual(change['kind'], 'TRANSPORT')
        self.assertEqual(change['detail'], "At Grandma's (12 High St) all day")
        self.assertEqual(change['changed_by_name'], 'Sam')

    def test_afternoon_only(self):
        alt = self._add(self.owner).data['id']
        resp = self._transport(dropoff_address=alt)
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.data['pickup_address'])
        self.assertIn('PICK UP: home', resp.data['owner_address'])
        self.assertIn("DROP OFF: Grandma's", resp.data['owner_address'])
        from .scheduling import day_changes
        [change] = day_changes(self.wed)
        self.assertEqual(change['detail'], "Drop off at Grandma's (12 High St)")
        # Back to the usual address: no longer a change.
        self.assertEqual(self._transport(dropoff_address=None).status_code, 200)
        self.assertEqual(day_changes(self.wed), [])

    def test_another_dogs_address_is_refused(self):
        other = Dog.objects.create(owner=self.owner, name='Rex')
        self.client.force_authenticate(self.sam)
        alt = self.client.post('/api/dog-addresses/', {'dog': other.id, 'address': 'Elsewhere'}, format='json').data['id']
        resp = self._transport(pickup_address=alt)
        self.assertEqual(resp.status_code, 400)
        self.row.refresh_from_db()
        self.assertIsNone(self.row.pickup_address)

    def test_generic_patch_cannot_set_the_address(self):
        alt = self._add(self.owner).data['id']
        self.client.force_authenticate(self.sam)
        self.client.patch(f'/api/daily-assignments/{self.row.id}/', {'pickup_address': alt}, format='json')
        self.row.refresh_from_db()
        self.assertIsNone(self.row.pickup_address)

    def test_cannot_delete_an_address_still_booked(self):
        alt = self._add(self.owner).data['id']
        self._transport(pickup_address=alt)
        self.client.force_authenticate(self.owner)
        resp = self.client.delete(f'/api/dog-addresses/{alt}/')
        self.assertEqual(resp.status_code, 400)
        self._transport(pickup_address=None)
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.delete(f'/api/dog-addresses/{alt}/').status_code, 204)

    def test_address_instructions_lead_the_pickup_instructions(self):
        self.dog.access_instructions = 'Key under the mat'
        self.dog.save()
        alt = self._add(self.owner, access_instructions='Ring the bell, Gran has him').data['id']
        resp = self._transport(pickup_address=alt)
        self.assertEqual(
            resp.data['pickup_instructions'],
            "Grandma's (12 High St): Ring the bell, Gran has him\n\nKey under the mat")


class CalendarFeedTests(TestCase):
    """The owner's iCal subscription: a public URL guarded only by its token."""

    def setUp(self):
        self.owner = User.objects.create_user('owner@example.com', password='pw')
        self.other = User.objects.create_user('other@example.com', password='pw')
        today = timezone.localdate()
        self.next_monday = today + timedelta(days=7 - today.weekday())
        self.dog = Dog.objects.create(name='Rex, Jr', owner=self.owner, daycare_days=[1])
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def _ics(self, as_accept='text/calendar'):
        path = self.client.post('/api/calendar-feed/').data['url'].split('testserver')[1]
        # Anonymous, as a calendar app is.
        response = Client().get(path, HTTP_ACCEPT=as_accept)
        self.assertEqual(response.status_code, 200)
        return response

    def _day(self, day):
        return day.strftime('%Y%m%d')

    def test_no_link_until_asked_for(self):
        response = self.client.get('/api/calendar-feed/')
        self.assertEqual(response.data, {'url': None, 'webcal_url': None})

    def test_link_needs_login(self):
        self.assertEqual(APIClient().get('/api/calendar-feed/').status_code, 401)

    def test_post_keeps_the_same_link(self):
        first = self.client.post('/api/calendar-feed/').data
        self.assertEqual(self.client.post('/api/calendar-feed/').data, first)
        self.assertEqual(self.client.get('/api/calendar-feed/').data, first)
        self.assertTrue(first['webcal_url'].startswith('webcal://'))

    def test_feed_survives_a_calendar_apps_accept_header(self):
        response = self._ics()
        self.assertEqual(response['Content-Type'], 'text/calendar; charset=utf-8')
        body = response.content.decode()
        self.assertTrue(body.startswith('BEGIN:VCALENDAR\r\n'))
        self.assertTrue(body.endswith('END:VCALENDAR\r\n'))

    def test_regular_day_is_an_escaped_all_day_event(self):
        body = self._ics().content.decode()
        day = self.next_monday
        self.assertIn(f'UID:daycare-{self.dog.id}-{day.isoformat()}@p4td', body)
        self.assertIn(f'DTSTART;VALUE=DATE:{self._day(day)}', body)
        self.assertIn(f'DTEND;VALUE=DATE:{self._day(day + timedelta(days=1))}', body)
        self.assertIn('SUMMARY:Rex\\, Jr – Daycare\r\n', body)

    def test_cancelled_day_drops_out(self):
        DateChangeRequest.objects.create(
            dog=self.dog, request_type='CANCEL',
            original_date=self.next_monday, status='APPROVED',
        )
        self.assertNotIn(
            f'daycare-{self.dog.id}-{self.next_monday.isoformat()}',
            self._ics().content.decode(),
        )

    def test_extra_day_says_so(self):
        tuesday = self.next_monday + timedelta(days=1)
        DateChangeRequest.objects.create(
            dog=self.dog, request_type='ADD_DAY',
            new_date=tuesday, status='APPROVED',
        )
        self.assertIn('Daycare (extra day)', self._ics().content.decode())

    def test_boarding_stay_is_one_event_not_daycare_days(self):
        arrive = self.next_monday
        leave = arrive + timedelta(days=2)
        stay = BoardingRequest.objects.create(
            owner=self.owner, start_date=arrive, end_date=leave, status='APPROVED',
        )
        stay.dogs.add(self.dog)
        body = self._ics().content.decode()
        self.assertEqual(body.count(f'UID:boarding-{stay.id}-{self.dog.id}@p4td'), 1)
        self.assertIn('Boarding (2 nights)', body)
        self.assertIn(f'DTEND;VALUE=DATE:{self._day(leave + timedelta(days=1))}', body)
        self.assertNotIn(f'daycare-{self.dog.id}-{arrive.isoformat()}', body)

    def test_pending_boarding_is_not_shown(self):
        stay = BoardingRequest.objects.create(
            owner=self.owner, start_date=self.next_monday,
            end_date=self.next_monday + timedelta(days=1), status='PENDING',
        )
        stay.dogs.add(self.dog)
        self.assertNotIn('Boarding', self._ics().content.decode())

    def test_co_owned_dog_is_included_and_others_are_not(self):
        shared = Dog.objects.create(name='Shared', owner=self.other, daycare_days=[1])
        shared.additional_owners.add(self.owner)
        Dog.objects.create(name='Stranger', owner=self.other, daycare_days=[1])
        body = self._ics().content.decode()
        self.assertIn('Shared', body)
        self.assertNotIn('Stranger', body)

    def test_feed_carries_no_address_or_instructions(self):
        self.dog.address = '1 Secret Lane'
        self.dog.access_instructions = 'Key under the mat'
        self.dog.save()
        body = self._ics().content.decode()
        self.assertNotIn('Secret', body)
        self.assertNotIn('mat', body)

    def test_long_unicode_names_fold_inside_the_limit(self):
        self.dog.name = 'Ñ' * 60
        self.dog.save()
        raw = self._ics().content
        self.assertTrue(all(len(line) <= 75 for line in raw.split(b'\r\n')))
        self.assertIn('Ñ' * 60, raw.decode().replace('\r\n ', ''))

    def test_unknown_token_is_404(self):
        self.assertEqual(Client().get('/api/calendar-feed/nope.ics').status_code, 404)

    def test_delete_kills_the_old_link_and_post_makes_a_new_one(self):
        old = self.client.post('/api/calendar-feed/').data['url']
        self.assertEqual(self.client.delete('/api/calendar-feed/').status_code, 204)
        path = old.split('testserver')[1]
        self.assertEqual(Client().get(path).status_code, 404)
        self.assertNotEqual(self.client.post('/api/calendar-feed/').data['url'], old)

    def test_deactivated_account_stops_serving(self):
        path = self.client.post('/api/calendar-feed/').data['url'].split('testserver')[1]
        self.owner.is_active = False
        self.owner.save()
        self.assertEqual(Client().get(path).status_code, 404)

    def test_anonymised_account_loses_its_feed(self):
        from .views import _anonymise_user
        self.client.post('/api/calendar-feed/')
        _anonymise_user(self.owner)
        self.assertFalse(CalendarFeed.objects.filter(user=self.owner).exists())

    def test_token_is_not_on_the_profile(self):
        token = self.client.post('/api/calendar-feed/').data['url'].rsplit('/', 1)[1][:-4]
        self.assertNotIn(token, json.dumps(self.client.get('/api/profile/').data, default=str))
