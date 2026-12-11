import '../models/date_change_request.dart';
import '../models/dog.dart';

/// Pure, side-effect-free helpers for a dog's daycare schedule.
///
/// These were extracted verbatim from `DogHomeScreen` (audit item F15) so the
/// scheduling business logic can be unit-tested in isolation and reused without
/// dragging in widget/networking state. They take all their inputs explicitly
/// (including `now`) and never read the clock or touch any service.

/// True when request [a] supersedes request [b]: created later, with the
/// (numeric) id as a tie-break so two requests created in the same instant
/// still order stably.
bool requestSupersedes(DateChangeRequest a, DateChangeRequest b) {
  if (!a.createdAt.isAtSameMomentAs(b.createdAt)) {
    return a.createdAt.isAfter(b.createdAt);
  }
  final aId = int.tryParse(a.id);
  final bId = int.tryParse(b.id);
  if (aId != null && bId != null && aId != bId) return aId > bId;
  return a.id.compareTo(b.id) > 0;
}

/// For each date, the latest active (non-denied) request touching it and
/// whether that request adds or removes the day. A change acts on two dates:
/// it removes its original date and adds its new date.
Map<DateTime, ({DateChangeRequest request, bool isAdd})> _latestRequestByDate(
    List<DateChangeRequest> requests) {
  final latest = <DateTime, ({DateChangeRequest request, bool isAdd})>{};
  void consider(DateTime? raw, DateChangeRequest r, {required bool isAdd}) {
    if (raw == null) return;
    final day = DateTime(raw.year, raw.month, raw.day);
    final current = latest[day];
    if (current == null || requestSupersedes(r, current.request)) {
      latest[day] = (request: r, isAdd: isAdd);
    }
  }

  for (final r in requests.where((r) => r.status != RequestStatus.denied)) {
    if (r.requestType == RequestType.cancel ||
        r.requestType == RequestType.change) {
      consider(r.originalDate, r, isAdd: false);
    }
    if (r.requestType == RequestType.addDay ||
        r.requestType == RequestType.change) {
      consider(r.newDate, r, isAdd: true);
    }
  }
  return latest;
}

/// Whether the recurring schedule includes [date]. For fortnightly routines,
/// [fortnightlyStartDate] names any date in the first attendance week; the
/// selected weekdays repeat every other Monday-based calendar week.
bool isRegularAttendanceDate({
  required DateTime date,
  required Set<int> daycareWeekdays,
  ScheduleType scheduleType = ScheduleType.weekly,
  DateTime? fortnightlyStartDate,
}) {
  if (scheduleType == ScheduleType.adHoc ||
      !daycareWeekdays.contains(date.weekday)) {
    return false;
  }
  if (scheduleType == ScheduleType.weekly) return true;
  if (fortnightlyStartDate == null) return false;

  // Use UTC calendar dates for week arithmetic so a local DST change cannot
  // turn a Monday-to-Monday interval into 6 days 23 hours.
  final day = DateTime.utc(date.year, date.month, date.day);
  final start = DateTime.utc(
    fortnightlyStartDate.year,
    fortnightlyStartDate.month,
    fortnightlyStartDate.day,
  );
  final dayWeek = day.subtract(Duration(days: day.weekday - 1));
  final startWeek = start.subtract(Duration(days: start.weekday - 1));
  final weeks = dayWeek.difference(startWeek).inDays ~/ 7;
  return weeks >= 0 && weeks.isEven;
}

/// Compute the dog's upcoming booked daycare dates, from today up to (but not
/// including) [monthsAhead] months from [now] (three by default).
///
/// Recurring days come from [daycareWeekdays] (1 = Monday ... 7 = Sunday).
/// Active (non-denied) [requests] adjust the set:
///  - cancellations and the *original* date of a change remove a date,
///  - additional days and the *new* date of a change add a date (only when it
///    falls within the [now, now + 3 months) window).
///
/// When several requests touch the same date, the most recent one wins — a
/// day can be cancelled and later added back (or added and then cancelled),
/// so no single request permanently vetoes the date. This mirrors the
/// server's roster projection.
///
/// [staffRemovedDates] are days staff have taken the dog off for the day
/// (server-side REMOVED assignments with no matching cancellation request).
/// They are dropped from the result so the profile matches the staff
/// dashboard. The server deletes these markers when a later re-add is
/// approved, so they always represent the latest word on their date.
///
/// [staffAssignedDates] are days the dog is on the day's board (server-side
/// non-REMOVED assignments) — assigning a dog to a staff member books it in
/// like an extra day, request or not. They are added after the requests are
/// applied, as the server's roster projection does.
///
/// The returned list is normalised to midnight and sorted ascending.
List<DateTime> upcomingDaycareDates({
  required DateTime now,
  required Set<int> daycareWeekdays,
  ScheduleType scheduleType = ScheduleType.weekly,
  DateTime? fortnightlyStartDate,
  required List<DateChangeRequest> requests,
  Iterable<DateTime> staffRemovedDates = const [],
  Iterable<DateTime> staffAssignedDates = const [],
  int monthsAhead = 3,
}) {
  final today = DateTime(now.year, now.month, now.day);
  final windowEnd = DateTime(now.year, now.month + monthsAhead, now.day);

  DateTime norm(DateTime d) => DateTime(d.year, d.month, d.day);

  final latestByDate = _latestRequestByDate(requests);

  final removedDates = <DateTime>{};
  final addedDates = <DateTime>{};
  latestByDate.forEach((day, entry) {
    if (entry.isAdd) {
      // Added dates may fall on non-recurring weekdays; only surface the
      // ones inside the visible window.
      if (!day.isBefore(today) && day.isBefore(windowEnd)) addedDates.add(day);
    } else {
      removedDates.add(day);
    }
  });

  final dates = <DateTime>{};
  var current = today;
  while (current.isBefore(windowEnd)) {
    if (isRegularAttendanceDate(
      date: current,
      daycareWeekdays: daycareWeekdays,
      scheduleType: scheduleType,
      fortnightlyStartDate: fortnightlyStartDate,
    )) {
      dates.add(norm(current));
    }
    current = DateTime(current.year, current.month, current.day + 1);
  }
  dates.addAll(addedDates);
  dates.removeAll(removedDates);
  dates.addAll(staffAssignedDates
      .map(norm)
      .where((d) => !d.isBefore(today) && d.isBefore(windowEnd)));

  // Staff "remove from day" actions create REMOVED assignments without a
  // cancellation request, so subtract them too — otherwise the profile keeps
  // showing the dog as booked on a day the dashboard has already dropped.
  dates.removeAll(staffRemovedDates.map(norm));

  final result = dates.toList()..sort();
  return result;
}

/// The [bookedDates] that are extra days rather than regular ones: any date
/// outside the dog's recurring schedule, plus any day an approved request added.
/// The second part keeps a moved day extra when it lands on the dog's own
/// weekday in another week, as the server records it.
Set<DateTime> extraDaycareDates({
  required Set<DateTime> bookedDates,
  required Set<int> daycareWeekdays,
  ScheduleType scheduleType = ScheduleType.weekly,
  DateTime? fortnightlyStartDate,
  required List<DateChangeRequest> requests,
}) {
  final approvedAdds = <DateTime>{};
  _latestRequestByDate(requests).forEach((day, entry) {
    if (entry.isAdd && entry.request.status == RequestStatus.approved) {
      approvedAdds.add(day);
    }
  });
  return bookedDates
      .where((d) =>
          !isRegularAttendanceDate(
            date: d,
            daycareWeekdays: daycareWeekdays,
            scheduleType: scheduleType,
            fortnightlyStartDate: fortnightlyStartDate,
          ) ||
          approvedAdds.contains(d))
      .toSet();
}

/// The days to mark as cancelled: an approved cancellation, the original date
/// of an approved move, or a day staff took the dog off ([staffRemovedDates]).
/// A day back in [bookedDates] isn't cancelled, whatever came before: the dog
/// is on the board, so the calendar must say so.
Set<DateTime> cancelledDaycareDates({
  required Set<DateTime> bookedDates,
  required List<DateChangeRequest> requests,
  Iterable<DateTime> staffRemovedDates = const [],
}) {
  final cancelled = {
    for (final d in staffRemovedDates) DateTime(d.year, d.month, d.day),
  };
  _latestRequestByDate(requests).forEach((day, entry) {
    if (!entry.isAdd && entry.request.status == RequestStatus.approved) {
      cancelled.add(day);
    }
  });
  return cancelled.difference(bookedDates);
}

/// Whether [date] is "confirmed" — i.e. within one month of [now].
///
/// Confirmed dates can no longer be changed free of charge; the owner will
/// still be charged for them.
bool isDateConfirmed(DateTime date, {required DateTime now}) {
  final oneMonthLater = DateTime(now.year, now.month + 1, now.day);
  return date.isBefore(oneMonthLater);
}

/// Latest date selectable on the dog's daycare calendar.
///
/// Staff can edit which days a dog is at (or not at) daycare effectively
/// without limit — years into the future. Owners are still capped a few
/// months ahead, since their changes are *requests* that staff must approve.
DateTime calendarLastDay(DateTime now, {required bool isStaff}) => isStaff
    ? DateTime(now.year + 5, now.month, now.day)
    : DateTime(now.year, now.month + 3, now.day);

/// Earliest date selectable on the dog's daycare calendar.
///
/// Past days are attendance history that feeds invoicing, so only staff who
/// can manage payments may pick them (a year back, matching the server's
/// past-attendance window). Everyone else starts at today. The profile
/// calendar also scrolls back for anyone once the dog's past attendance has
/// loaded — read-only, since its taps on past days need [canEditPastDates].
DateTime calendarFirstDay(DateTime now, {required bool canEditPastDates}) =>
    canEditPastDates
        ? DateTime(now.year - 1, now.month, now.day)
        : DateTime(now.year, now.month, now.day);
