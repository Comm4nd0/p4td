import 'package:flutter/material.dart';
import 'package:picons/picons.dart';

import '../constants/app_colors.dart';
import '../services/data_service.dart';
import '../services/service_locator.dart';
import '../utils/date_formats.dart';
import '../utils/dog_schedule.dart';
import '../utils/snacks.dart' show userMessage;
import 'app_sheets.dart';
import 'day_span.dart';

/// The dialogs behind changing a dog's daycare days — cancel a booked day,
/// move it, or ask for an extra one. One copy for every calendar that offers
/// them (the dog profile, the client dashboard, My Calendar), so the charge
/// warnings and wording can't drift apart between screens.

/// A dog a day is requested for.
typedef DayRequestDog = ({String id, String name});

enum _BookedDayChoice { cancel, move }

bool _isPast(DateTime date) {
  final now = DateTime.now();
  return DateTime(date.year, date.month, date.day)
      .isBefore(DateTime(now.year, now.month, now.day));
}

String _joinNames(List<String> names) {
  if (names.length <= 1) return names.join();
  return '${names.sublist(0, names.length - 1).join(', ')} and ${names.last}';
}

Widget _notice({
  required PiconDuotoneData icon,
  required MaterialColor color,
  required String text,
  bool bold = false,
}) {
  return Container(
    padding: const EdgeInsets.all(12),
    decoration: BoxDecoration(
      color: color[50],
      borderRadius: BorderRadius.circular(8),
      border: Border.all(color: color),
    ),
    child: Row(
      children: [
        Picon(icon, color: color[800]),
        const SizedBox(width: 8),
        Expanded(
          child: Text(
            text,
            style: TextStyle(color: color[800], fontWeight: bold ? FontWeight.bold : null),
          ),
        ),
      ],
    ),
  );
}

/// A booked day was tapped: cancel it or move it to another date. Staff apply
/// the change at once, owners send a request for approval.
///
/// Returns true when something was submitted, so the caller knows to reload.
Future<bool> showBookedDayRequest(
  BuildContext context, {
  required String dogId,
  required String dogName,
  required DateTime date,
  bool isStaff = false,
  bool canEditPastDates = false,
}) async {
  final messenger = ScaffoldMessenger.of(context);
  final isPast = _isPast(date);
  // The late-change warning is about upcoming days; past days get their own
  // invoicing note instead.
  final isConfirmed = !isPast && isDateConfirmed(date, now: DateTime.now());

  final choice = await showDialog<_BookedDayChoice>(
    context: context,
    builder: (context) => AlertDialog(
      title: const Text('Date Change Request'),
      content: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text('Date: ${ukDateWithDay(date)}'),
          const SizedBox(height: 16),
          if (isPast) ...[
            _notice(
              icon: PiconsDuotone.info,
              color: Colors.blue,
              text: 'This day is in the past. Changes update $dogName\'s attendance record, '
                  'which invoices are billed from.',
            ),
            const SizedBox(height: 16),
          ],
          if (isConfirmed) ...[
            _notice(
              icon: PiconsDuotone.warning,
              color: Colors.orange,
              text: 'This date is within 1 month. You will still be charged for this day.',
            ),
            const SizedBox(height: 16),
          ],
          const Text('What would you like to do?'),
        ],
      ),
      actions: [
        TextButton(
          onPressed: () => Navigator.pop(context),
          child: const Text('Back'),
        ),
        OutlinedButton(
          onPressed: () => Navigator.pop(context, _BookedDayChoice.cancel),
          style: OutlinedButton.styleFrom(foregroundColor: Colors.red),
          child: const Text('Cancel Date'),
        ),
        FilledButton(
          onPressed: () => Navigator.pop(context, _BookedDayChoice.move),
          child: const Text('Change Date'),
        ),
      ],
    ),
  );
  if (choice == null || !context.mounted) return false;

  DateTime? newDate;
  if (choice == _BookedDayChoice.cancel) {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Confirm Cancellation'),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(isPast
                ? 'Remove ${ukDateWithDay(date)} from $dogName\'s attendance record? '
                    'The day will no longer be billed.'
                : 'Are you sure you want to cancel your daycare booking for ${ukDateWithDay(date)}?'),
            if (isConfirmed) ...[
              const SizedBox(height: 16),
              _notice(
                icon: PiconsDuotone.warning,
                color: Colors.red,
                text: 'You will still be charged for this day.',
                bold: true,
              ),
            ],
          ],
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context),
            child: const Text('Back'),
          ),
          FilledButton(
            onPressed: () => Navigator.pop(context, true),
            style: FilledButton.styleFrom(backgroundColor: Colors.red),
            child: const Text('Confirm Cancellation'),
          ),
        ],
      ),
    );
    if (confirmed != true) return false;
  } else {
    final now = DateTime.now();
    // Payment managers may move a day to (or from) a past date — attendance
    // corrections; everyone else picks from today onwards.
    final firstDate = calendarFirstDay(now, canEditPastDates: canEditPastDates);
    final lastDate = calendarLastDay(now, isStaff: isStaff);
    // Same weekday next week, kept inside what the picker allows.
    var suggested = addCalendarDays(date, 7);
    if (suggested.isAfter(lastDate)) suggested = lastDate;
    if (suggested.isBefore(firstDate)) suggested = firstDate;
    newDate = await showDatePicker(
      context: context,
      initialDate: suggested,
      firstDate: firstDate,
      lastDate: lastDate,
      helpText: 'Select new date',
    );
    if (newDate == null || !context.mounted) return false;
    final picked = newDate;

    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Confirm Date Change'),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Expanded(
                  child: Column(
                    children: [
                      Text('From', style: TextStyle(color: Colors.grey[600], fontSize: 12)),
                      const SizedBox(height: 4),
                      Text(ukDateWithDay(date), style: const TextStyle(fontWeight: FontWeight.bold)),
                    ],
                  ),
                ),
                const Picon(PiconsDuotone.arrowRight),
                Expanded(
                  child: Column(
                    children: [
                      Text('To', style: TextStyle(color: Colors.grey[600], fontSize: 12)),
                      const SizedBox(height: 4),
                      Text(ukDateWithDay(picked), style: const TextStyle(fontWeight: FontWeight.bold)),
                    ],
                  ),
                ),
              ],
            ),
            if (isConfirmed) ...[
              const SizedBox(height: 16),
              _notice(
                icon: PiconsDuotone.info,
                color: Colors.orange,
                text: 'The original date is within 1 month. You will still be charged for that day.',
              ),
            ],
          ],
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context),
            child: const Text('Back'),
          ),
          FilledButton(
            onPressed: () => Navigator.pop(context, true),
            child: const Text('Confirm Change'),
          ),
        ],
      ),
    );
    if (confirmed != true) return false;
  }

  try {
    await getIt<DataService>().submitDateChangeRequest(
      dogId: dogId,
      originalDate: date,
      newDate: newDate,
    );
  } catch (e) {
    if (messenger.mounted) {
      messenger.showSnackBar(SnackBar(
        content: Text('Failed to submit request: ${userMessage(e)}'),
        backgroundColor: AppColors.error,
      ));
    }
    return false;
  }
  if (messenger.mounted) {
    messenger.showSnackBar(SnackBar(
      content: Text(newDate == null
          ? 'Cancellation request submitted'
          : 'Date change request submitted'),
      backgroundColor: AppColors.success,
    ));
  }
  return true;
}

/// Free days were chosen: confirm and ask for them as extra days, for one dog
/// or for several at once (a household's dogs usually come in together).
///
/// Returns true once the requests have been sent — including when some of
/// them failed, since the ones that got through still need a reload.
Future<bool> showExtraDayRequest(
  BuildContext context, {
  required List<DayRequestDog> dogs,
  required Set<DateTime> dates,
  bool isStaff = false,
}) async {
  if (dogs.isEmpty || dates.isEmpty) return false;
  final messenger = ScaffoldMessenger.of(context);
  final sortedDates = dates.toList()..sort();
  final names = _joinNames([for (final dog in dogs) dog.name]);
  final count = sortedDates.length * dogs.length;

  final confirmed = await showDialog<bool>(
    context: context,
    builder: (context) => AlertDialog(
      title: const Text('Confirm Request'),
      content: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text('Request $names to attend daycare on:'),
          const SizedBox(height: 12),
          ...sortedDates.map((date) => Padding(
                padding: const EdgeInsets.only(bottom: 6),
                child: Container(
                  width: double.infinity,
                  padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
                  decoration: BoxDecoration(
                    color: Colors.green[50],
                    borderRadius: BorderRadius.circular(8),
                    border: Border.all(color: Colors.green[300]!),
                  ),
                  child: Row(
                    children: [
                      Picon(PiconsDuotone.plusCircle, color: Colors.green[800], size: 18),
                      const SizedBox(width: 8),
                      Text(
                        ukDateWithDay(date),
                        style: TextStyle(
                          color: Colors.green[800],
                          fontWeight: FontWeight.w500,
                        ),
                      ),
                    ],
                  ),
                ),
              )),
          const SizedBox(height: 8),
          if (!isStaff)
            Text(
              count == 1
                  ? 'This will need to be approved by staff.'
                  : 'Each day will need to be approved by staff.',
              style: TextStyle(color: Colors.grey[600], fontSize: 13),
            ),
          if (isStaff)
            Text(
              'These days will be added immediately.',
              style: TextStyle(color: Colors.green[700], fontSize: 13),
            ),
          if (isStaff && sortedDates.any(_isPast)) ...[
            const SizedBox(height: 4),
            Text(
              'Past days are added to $names\'s attendance record and will be billed on the invoice.',
              style: TextStyle(color: Colors.blue[700], fontSize: 13),
            ),
          ],
        ],
      ),
      actions: [
        TextButton(
          onPressed: () => Navigator.pop(context),
          child: const Text('Back'),
        ),
        FilledButton(
          onPressed: () => Navigator.pop(context, true),
          child: Text('Submit $count Request${count == 1 ? '' : 's'}'),
        ),
      ],
    ),
  );
  if (confirmed != true) return false;

  final dataService = getIt<DataService>();
  var successCount = 0;
  final failed = <String>[];
  Object? firstError;
  for (final dog in dogs) {
    for (final date in sortedDates) {
      try {
        await dataService.submitAdditionalDayRequest(dogId: dog.id, requestedDate: date);
        successCount++;
      } catch (e) {
        // Say which days (and whose), or they can only guess what to send again.
        failed.add(dogs.length == 1 ? ukDateWithDay(date) : '${dog.name} ${ukDateWithDay(date)}');
        firstError ??= e;
      }
    }
  }

  if (messenger.mounted) {
    if (failed.isEmpty) {
      messenger.showSnackBar(SnackBar(
        content: Text(successCount == 1
            ? 'Additional day request submitted'
            : '$successCount additional day requests submitted'),
        backgroundColor: AppColors.success,
      ));
    } else {
      messenger.showSnackBar(SnackBar(
        content: Text(
          '${successCount == 0 ? 'Nothing submitted' : '$successCount submitted'}. '
          'Not submitted: ${failed.join(', ')} '
          '(${userMessage(firstError)})',
        ),
        backgroundColor: AppColors.warning,
        duration: const Duration(seconds: 8),
      ));
    }
  }
  return true;
}

/// An extra day on a calendar that shows several dogs: with one dog free that
/// day it goes straight to the confirmation; with more it asks which first,
/// offering all of them together.
Future<bool> requestExtraDayForDogs(
  BuildContext context, {
  required List<DayRequestDog> eligible,
  required DateTime date,
}) async {
  if (eligible.isEmpty) return false;
  var dogs = eligible;
  if (eligible.length > 1) {
    final picked = await showAppActionSheet<List<DayRequestDog>>(
      context,
      title: 'Extra day on ${ukDateWithDay(date)}',
      message: 'Who is it for?',
      actions: [
        for (final dog in eligible) AppSheetAction(label: dog.name, value: [dog]),
        AppSheetAction(
          label: eligible.length == 2 ? 'Both dogs' : 'All ${eligible.length} dogs',
          value: eligible,
        ),
      ],
    );
    if (picked == null || !context.mounted) return false;
    dogs = picked;
  }
  return showExtraDayRequest(context, dogs: dogs, dates: {date});
}
