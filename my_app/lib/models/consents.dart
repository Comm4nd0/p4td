/// The animal activity licence's client-form consents: one Yes/No answer per
/// condition, kept on the dog as `consents` (`{key: true/false}`; a missing
/// key is unanswered).
///
/// The server holds the same keys in `api/consents.py` and refuses any other,
/// so change both together. Keys are stored — never rename one.
///
/// Conditions on the same form that aren't a Yes/No live on their own fields:
/// 7.1 (enrichment) is `Dog.enrichmentPlan`, 9.8 (which vet) is
/// `Dog.registeredVet` and 17.1 (emergency contact) is
/// `Dog.emergencyContactNumber`.
class ConsentItem {
  final String key;

  /// The licence condition number, shown beside the question.
  final String condition;

  /// The question as the owner reads it, after "Do you consent to your dog…".
  final String question;

  /// A few words for summaries and the review screen.
  final String short;

  const ConsentItem(this.key, this.condition, this.question, this.short);
}

const List<ConsentItem> consentItems = [
  ConsentItem('fed_together', '6.1', 'Being fed together with other dogs', 'Fed together'),
  ConsentItem(
    'vet_treatment',
    '9.7',
    'Us seeking a veterinary assessment and emergency treatment, and giving any '
        'medicines prescribed by a vet',
    'Vet & emergency treatment',
  ),
  ConsentItem('board_with_other_dogs', '13.1', 'Boarding with other dogs', 'Board with other dogs'),
  ConsentItem(
    'share_household_room',
    '13.2 & 16.1',
    'Sharing a room with dogs from the same household (each dog still has its own '
        'room in case they need separating)',
    'Share room with household dogs',
  ),
  ConsentItem(
    'crate',
    '13.6',
    'The use of a crate (only if already used to one)',
    'Use of a crate',
  ),
  ConsentItem('walk_outside', '15.2', 'Being walked outside the home and garden', 'Walked outside'),
  ConsentItem('off_lead', '15.2', 'Being let off the lead', 'Off the lead'),
  ConsentItem(
    'walk_with_other_dogs',
    '15.2',
    'Being walked with dogs from other households',
    'Walked with other dogs',
  ),
];

/// Reads `consents` as the API sends it, keeping only known keys with a
/// true/false answer.
Map<String, bool> parseConsents(Object? json) {
  if (json is! Map) return const {};
  final known = {for (final item in consentItems) item.key};
  return {
    for (final entry in json.entries)
      if (known.contains(entry.key) && entry.value is bool) entry.key as String: entry.value as bool,
  };
}

/// The questions in [answers] still without a Yes or No.
List<ConsentItem> unansweredConsents(Map<String, bool> answers) =>
    [for (final item in consentItems) if (!answers.containsKey(item.key)) item];

/// One line for [answers]: "Yes to all 8", or what was refused and what is
/// still missing, e.g. "No to: Off the lead, Use of a crate · 2 not answered".
String consentSummary(Map<String, bool> answers) {
  final refused = [for (final item in consentItems) if (answers[item.key] == false) item.short];
  final missing = unansweredConsents(answers).length;
  if (refused.isEmpty && missing == 0) return 'Yes to all ${consentItems.length}';
  if (missing == consentItems.length) return 'Not answered';
  return [
    if (refused.isEmpty) 'Yes to the rest' else 'No to: ${refused.join(', ')}',
    if (missing > 0) '$missing not answered',
  ].join(' · ');
}

/// Each question with its answer, one per line, for a full listing.
String consentListing(Map<String, bool> answers) => [
      for (final item in consentItems)
        '${switch (answers[item.key]) { true => 'Yes', false => 'No', null => '—' }}  ${item.short}',
    ].join('\n');

/// The licence details every dog must have on file (`Dog.missingDetails`,
/// server `Dog.LICENCE_DETAIL_FIELDS`), in the order they are listed, as
/// the owner reads them.
const Map<String, String> licenceDetailLabels = {
  'registered_vet': 'Registered vet',
  'last_flea_treatment_date': 'Last flea treatment',
  'last_worm_treatment_date': 'Last worming',
  'enrichment_plan': 'Enrichment plan',
  'consents': 'Consent answers',
};

/// Which of [owed] (`Dog.missingDetails`) a dog form still leaves blank —
/// what stops an owner saving. Details the dog already has, or that are
/// waiting for staff approval, aren't in [owed] and so never block.
List<String> licenceDetailsStillBlank(
  List<String> owed, {
  required String vet,
  required DateTime? fleaTreatment,
  required DateTime? wormTreatment,
  required String enrichmentPlan,
  required Map<String, bool> consents,
}) {
  bool blank(String field) => switch (field) {
        'registered_vet' => vet.trim().isEmpty,
        'last_flea_treatment_date' => fleaTreatment == null,
        'last_worm_treatment_date' => wormTreatment == null,
        'enrichment_plan' => enrichmentPlan.trim().isEmpty,
        'consents' => unansweredConsents(consents).isNotEmpty,
        _ => false,
      };
  return [for (final field in owed) if (blank(field)) field];
}

/// "Registered vet, Last worming and Consent answers" for [fields].
String licenceDetailList(List<String> fields) {
  final labels = [for (final f in fields) licenceDetailLabels[f] ?? f];
  if (labels.length < 2) return labels.join();
  return '${labels.sublist(0, labels.length - 1).join(', ')} and ${labels.last}';
}
