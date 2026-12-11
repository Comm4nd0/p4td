import 'package:flutter/material.dart';
import 'package:picons/picons.dart';

/// Lets staff or an owner choose the calendar week that begins a dog's
/// alternating fortnightly schedule. The stored date is normalized to Monday.
class FortnightlyStartWeekField extends StatelessWidget {
  final DateTime? value;
  final ValueChanged<DateTime> onChanged;
  final String? errorText;
  final bool enabled;

  const FortnightlyStartWeekField({
    super.key,
    required this.value,
    required this.onChanged,
    this.errorText,
    this.enabled = true,
  });

  String _dateLabel(DateTime date) {
    final day = date.day.toString().padLeft(2, '0');
    final month = date.month.toString().padLeft(2, '0');
    return '$day/$month/${date.year}';
  }

  @override
  Widget build(BuildContext context) {
    final monday = value == null
        ? null
        : DateTime(value!.year, value!.month, value!.day)
            .subtract(Duration(days: value!.weekday - 1));

    return InkWell(
      onTap: !enabled
          ? null
          : () async {
              final now = DateTime.now();
              final initial = monday ?? DateTime(now.year, now.month, now.day);
              final picked = await showDatePicker(
                context: context,
                initialDate: initial,
                firstDate: DateTime(now.year - 10),
                lastDate: DateTime(now.year + 5),
                helpText: 'Choose a date in the first attendance week',
              );
              if (picked == null) return;
              final selectedDay =
                  DateTime(picked.year, picked.month, picked.day);
              onChanged(
                selectedDay.subtract(Duration(days: selectedDay.weekday - 1)),
              );
            },
      child: InputDecorator(
        decoration: InputDecoration(
          labelText: 'First attendance week',
          helperText:
              'Choose any date in their first attendance week. These days repeat every other week.',
          errorText: errorText,
          prefixIcon: const Picon(PiconsDuotone.calendarDots),
          suffixIcon:
              monday == null ? null : const Picon(PiconsDuotone.checkCircle),
        ),
        child: Text(
          monday == null ? 'Choose a week' : 'Week of ${_dateLabel(monday)}',
          style: TextStyle(
            color: monday == null
                ? Theme.of(context).colorScheme.onSurfaceVariant
                : Theme.of(context).colorScheme.onSurface,
          ),
        ),
      ),
    );
  }
}
