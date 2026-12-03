import 'package:flutter/material.dart';
import 'package:picons/picons.dart';

import '../constants/app_colors.dart';
import '../models/consents.dart';
import '../utils/date_formats.dart';

/// Form fields for the parts of a dog's record every dog form shares — the
/// booking form, staff's Add Dog and the dog's own details: an optional date
/// (flea treatment, worming) and the licence consents.

/// An optional date: tap to pick (never in the future), the cross clears it.
class OptionalDateField extends StatelessWidget {
  final String label;
  final PiconDuotoneData icon;
  final DateTime? value;
  final ValueChanged<DateTime?> onChanged;

  const OptionalDateField({
    super.key,
    required this.label,
    required this.icon,
    required this.value,
    required this.onChanged,
  });

  @override
  Widget build(BuildContext context) {
    final value = this.value;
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
        if (picked != null) onChanged(picked);
      },
      child: InputDecorator(
        decoration: InputDecoration(
          labelText: label,
          prefixIcon: Picon(icon),
          suffixIcon: value == null
              ? null
              : IconButton(
                  tooltip: 'Clear',
                  icon: const Picon(PiconsDuotone.x),
                  onPressed: () => onChanged(null),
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

  /// Who the questions are put to: "your dog" for an owner, the dog's name
  /// or "the owner" for staff recording a paper form.
  final String intro;

  const ConsentAnswersField({
    super.key,
    required this.answers,
    required this.onChanged,
    this.requireAll = false,
    this.intro = 'Do you consent to your dog…',
  });

  @override
  Widget build(BuildContext context) {
    return FormField<Map<String, bool>>(
      validator: (_) => requireAll && unansweredConsents(answers).isNotEmpty
          ? 'Please answer Yes or No to every question'
          : null,
      builder: (state) {
        final missing = state.hasError ? unansweredConsents(answers).toSet() : const <ConsentItem>{};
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
            if (state.hasError)
              Text(
                state.errorText!,
                style: const TextStyle(color: AppColors.error, fontSize: 12),
              ),
          ],
        );
      },
    );
  }
}
