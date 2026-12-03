import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:paws4thoughtdogs/models/consents.dart';
import 'package:paws4thoughtdogs/models/dog.dart';
import 'package:paws4thoughtdogs/models/intake_request.dart';
import 'package:paws4thoughtdogs/widgets/dog_health_fields.dart';
import 'package:picons/picons.dart';

void main() {
  testWidgets('required consents stop the form until every question has a Yes or No',
      (tester) async {
    final formKey = GlobalKey<FormState>();
    var answers = <String, bool>{};
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: SingleChildScrollView(
          child: StatefulBuilder(
            builder: (context, setState) => Form(
              key: formKey,
              child: ConsentAnswersField(
                answers: answers,
                onChanged: (next) => setState(() => answers = next),
                requireAll: true,
              ),
            ),
          ),
        ),
      ),
    ));

    expect(formKey.currentState!.validate(), isFalse);
    await tester.pump();
    expect(find.text('Please answer Yes or No to every question'), findsOneWidget);

    // A No is an answer as much as a Yes.
    for (final item in consentItems) {
      final row = find.byKey(ValueKey('consent-${item.key}'));
      await tester.ensureVisible(row);
      await tester.tap(find.descendant(
          of: row, matching: find.text(item.key == 'off_lead' ? 'No' : 'Yes')));
      await tester.pump();
    }
    expect(answers.length, consentItems.length);
    expect(answers['off_lead'], isFalse);
    expect(find.text('Please answer Yes or No to every question'), findsNothing);
    expect(formKey.currentState!.validate(), isTrue);
  });

  testWidgets('optional consents never block the form', (tester) async {
    final formKey = GlobalKey<FormState>();
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: SingleChildScrollView(
          child: Form(
            key: formKey,
            child: ConsentAnswersField(answers: const {}, onChanged: (_) {}),
          ),
        ),
      ),
    ));

    expect(formKey.currentState!.validate(), isTrue);
  });

  test('the summary names what was refused and what is missing', () {
    final all = {for (final item in consentItems) item.key: true};
    expect(consentSummary(all), 'Yes to all 8');
    expect(consentSummary(const {}), 'Not answered');
    expect(
      consentSummary({...all, 'off_lead': false}..remove('crate')),
      'No to: Off the lead · 1 not answered',
    );
  });

  test('unknown keys and non-yes/no answers from the server are ignored', () {
    expect(parseConsents({'off_lead': true, 'swim': true, 'crate': 'yes'}), {'off_lead': true});
    expect(parseConsents(null), isEmpty);
  });

  testWidgets('a treatment date shows in full and can be cleared', (tester) async {
    DateTime? date = DateTime(2026, 11, 3);
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: StatefulBuilder(
          builder: (context, setState) => OptionalDateField(
            label: 'Last flea treatment',
            icon: PiconsDuotone.bug,
            value: date,
            onChanged: (picked) => setState(() => date = picked),
          ),
        ),
      ),
    ));

    expect(find.text('03/11/2026'), findsOneWidget);
    await tester.tap(find.byTooltip('Clear'));
    await tester.pump();
    expect(date, isNull);
    expect(find.text('Not set'), findsOneWidget);
  });

  test('the booking form sends the dates, consents and enrichment for each dog', () {
    final json = IntakeDog(
      name: 'Buddy',
      lastFleaTreatmentDate: DateTime(2026, 11, 3),
      consents: const {'off_lead': false},
      enrichmentPlan: 'Fetch',
    ).toJson();

    expect(json['last_flea_treatment_date'], '2026-11-03');
    expect(json.containsKey('last_worm_treatment_date'), isFalse);
    expect(json['consents'], {'off_lead': false});
    expect(json['enrichment_plan'], 'Fetch');
  });

  test('a dog from an older server reads as no dates and nothing answered', () {
    final dog = Dog.fromJson({'id': 7, 'name': 'Buddy', 'owner': 2});

    expect(dog.lastFleaTreatmentDate, isNull);
    expect(dog.lastWormTreatmentDate, isNull);
    expect(dog.consents, isEmpty);
    expect(dog.enrichmentPlan, isNull);
  });
}
