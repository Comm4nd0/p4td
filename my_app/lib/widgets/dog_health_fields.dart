import 'package:flutter/material.dart';
import 'package:picons/picons.dart';

import '../constants/app_colors.dart';
import '../models/consents.dart';
import '../utils/date_formats.dart';

/// Form fields for the parts of a dog's record every dog form shares — the
/// booking form, staff's Add Dog and the dog's own details: an optional date
/// (flea treatment, worming) and the licence consents.

/// A date: tap to pick (never in the future), the cross clears it.
///
/// With [required] it is part of the form's validation, like the consents:
/// the form won't submit until a date is picked.
class OptionalDateField extends StatelessWidget {
  final String label;
  final PiconDuotoneData icon;
  final DateTime? value;
  final ValueChanged<DateTime?> onChanged;
  final bool required;

  /// Shown under the field when the screen validates by hand rather than
  /// through a Form (the dog's own details).
  final String? errorText;

  const OptionalDateField({
    super.key,
    required this.label,
    required this.icon,
    required this.value,
    required this.onChanged,
    this.required = false,
    this.errorText,
  });

  @override
  Widget build(BuildContext context) {
    if (!required) return _field(context, null);
    return FormField<DateTime>(
      validator: (_) => value == null ? 'Required' : null,
      builder: (state) => _field(context, state),
    );
  }

  Widget _field(BuildContext context, FormFieldState<DateTime>? state) {
    final value = this.value;
    void changed(DateTime? date) {
      onChanged(date);
      if (state != null && state.hasError) state.reset();
    }

    return InkWell(
      onTap: () async {
        final now = DateTime.now();
        final picked = await showDatePicker(
          context: context,
          initialDate: value ?? now,
          firstDate: DateTime(now.year - 20),
          lastDate: now,
          helpText: label,
        );
        if (picked != null) changed(picked);
      },
      child: InputDecorator(
        decoration: InputDecoration(
          labelText: label,
          prefixIcon: Picon(icon),
          errorText: state?.errorText ?? errorText,
          suffixIcon: value == null
              ? null
              : IconButton(
                  tooltip: 'Clear',
                  icon: const Picon(PiconsDuotone.x),
                  onPressed: () => changed(null),
                ),
        ),
        child: Text(value == null ? 'Not set' : ukLongDate(value)),
      ),
    );
  }
}

/// The licence consents as a Yes/No question each (`models/consents.dart`).
///
/// With [requireAll] it is part of the form's validation: the form won't
/// submit until every question has an answer — a No counts, a blank doesn't.
class ConsentAnswersField extends StatelessWidget {
  final Map<String, bool> answers;
  final ValueChanged<Map<String, bool>> onChanged;
  final bool requireAll;

  /// Mark the unanswered questions red without a Form — for a screen that
  /// validates by hand (the dog's own details).
  final bool showMissing;

  /// Who the questions are put to: "your dog" for an owner, the dog's name
  /// or "the owner" for staff recording a paper form.
  final String intro;

  const ConsentAnswersField({
    super.key,
    required this.answers,
    required this.onChanged,
    this.requireAll = false,
    this.showMissing = false,
    this.intro = 'Do you consent to your dog…',
  });

  @override
  Widget build(BuildContext context) {
    return FormField<Map<String, bool>>(
      validator: (_) => requireAll && unansweredConsents(answers).isNotEmpty
          ? 'Please answer Yes or No to every question'
          : null,
      builder: (state) {
        final flagged = state.hasError || (showMissing && unansweredConsents(answers).isNotEmpty);
        final missing = flagged ? unansweredConsents(answers).toSet() : const <ConsentItem>{};
        return Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Text(intro, style: const TextStyle(fontSize: 14, color: Colors.grey)),
            const SizedBox(height: 4),
            for (final item in consentItems)
              Padding(
                padding: const EdgeInsets.symmetric(vertical: 6),
                child: Row(
                  children: [
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(
                            item.question,
                            style: TextStyle(
                              fontSize: 14,
                              color: missing.contains(item) ? AppColors.error : null,
                            ),
                          ),
                          Text(
                            'Licence condition ${item.condition}',
                            style: TextStyle(fontSize: 11, color: Colors.grey[600]),
                          ),
                        ],
                      ),
                    ),
                    const SizedBox(width: 8),
                    SegmentedButton<bool>(
                      key: ValueKey('consent-${item.key}'),
                      segments: const [
                        ButtonSegment(value: true, label: Text('Yes')),
                        ButtonSegment(value: false, label: Text('No')),
                      ],
                      selected: {if (answers.containsKey(item.key)) answers[item.key]!},
                      emptySelectionAllowed: true,
                      showSelectedIcon: false,
                      style: const ButtonStyle(visualDensity: VisualDensity.compact),
                      onSelectionChanged: (selection) {
                        final next = Map<String, bool>.of(answers);
                        if (selection.isEmpty) {
                          next.remove(item.key);
                        } else {
                          next[item.key] = selection.first;
                        }
                        onChanged(next);
                        if (state.hasError) state.reset();
                      },
                    ),
                  ],
                ),
              ),
            if (flagged)
              Text(
                state.errorText ?? 'Please answer Yes or No to every question',
                style: const TextStyle(color: AppColors.error, fontSize: 12),
              ),
          ],
        );
      },
    );
  }
}
