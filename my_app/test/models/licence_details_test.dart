import 'package:flutter_test/flutter_test.dart';
import 'package:paws4thoughtdogs/models/consents.dart';
import 'package:paws4thoughtdogs/models/dog.dart';

void main() {
  final allYes = {for (final item in consentItems) item.key: true};

  test('the dog carries what the owner owes and what is awaiting approval', () {
    final dog = Dog.fromJson({
      'id': 7,
      'missing_details': ['last_worm_treatment_date', 'consents'],
      'details_awaiting_approval': ['registered_vet'],
    });
    expect(dog.needsDetails, isTrue);
    expect(dog.missingDetails, ['last_worm_treatment_date', 'consents']);
    expect(dog.detailsAwaitingApproval, ['registered_vet']);
  });

  test('the list reads as a sentence', () {
    expect(licenceDetailList(['registered_vet']), 'Registered vet');
    expect(licenceDetailList(['registered_vet', 'last_worm_treatment_date', 'consents']),
        'Registered vet, Last worming and Consent answers');
  });

  group('licenceDetailsStillBlank', () {
    test('only what is owed can block a save', () {
      expect(
        licenceDetailsStillBlank(
          ['last_flea_treatment_date', 'consents'],
          vet: '', // not owed (on file or awaiting approval): never blocks
          fleaTreatment: null,
          wormTreatment: null,
          enrichmentPlan: '',
          consents: {...allYes}..remove(consentItems.first.key),
        ),
        ['last_flea_treatment_date', 'consents'],
      );
    });

    test('a No is an answer and whitespace is blank', () {
      expect(
        licenceDetailsStillBlank(
          ['registered_vet', 'enrichment_plan', 'consents'],
          vet: '  ',
          fleaTreatment: null,
          wormTreatment: null,
          enrichmentPlan: 'Ball games',
          consents: {for (final item in consentItems) item.key: false},
        ),
        ['registered_vet'],
      );
    });
  });
}
