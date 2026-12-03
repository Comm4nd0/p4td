import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:paws4thoughtdogs/utils/monday_first_localizations.dart';

/// 1 June 2026 is a Monday, so on a Monday-first grid it sits in the first
/// column, under the first weekday header.
final _june = DateTime(2026, 6, 1);

Future<void> _open(
  WidgetTester tester,
  Future<void> Function(BuildContext context) show,
) async {
  await tester.pumpWidget(MaterialApp(
    localizationsDelegates: appLocalizationsDelegates,
    home: Builder(
      builder: (context) => Scaffold(
        body: Center(
          child: FilledButton(onPressed: () => show(context), child: const Text('Open')),
        ),
      ),
    ),
  ));
  await tester.tap(find.text('Open'));
  await tester.pumpAndSettle();
}

/// The first row of weekday initials, left to right.
List<String> _weekdayHeader(WidgetTester tester) {
  const initials = {'M', 'T', 'W', 'F', 'S'};
  final texts = tester
      .widgetList<Text>(find.byType(Text))
      .where((t) => initials.contains(t.data))
      .toList();
  return [for (final t in texts.take(7)) t.data!];
}

void main() {
  test('the week starts on Monday', () {
    expect(const MondayFirstMaterialLocalizations().firstDayOfWeekIndex, 1);
  });

  testWidgets('the date picker starts its week on Monday', (tester) async {
    await _open(
      tester,
      (context) => showDatePicker(
        context: context,
        initialDate: _june,
        firstDate: DateTime(2026, 1, 1),
        lastDate: DateTime(2026, 12, 31),
      ),
    );

    expect(_weekdayHeader(tester), ['M', 'T', 'W', 'T', 'F', 'S', 'S']);
    // Monday the 1st is in the first column, not the second.
    final first = tester.getCenter(find.text('1')).dx;
    final seventh = tester.getCenter(find.text('7')).dx;
    final eighth = tester.getCenter(find.text('8')).dx;
    expect(first, eighth);
    expect(first, lessThan(seventh));
  });

  testWidgets('the date range picker (boarding dates) starts its week on Monday',
      (tester) async {
    await _open(
      tester,
      (context) => showDateRangePicker(
        context: context,
        firstDate: _june,
        lastDate: DateTime(2026, 6, 30),
        currentDate: _june,
      ),
    );

    expect(_weekdayHeader(tester), ['M', 'T', 'W', 'T', 'F', 'S', 'S']);
  });

  testWidgets('without it Flutter starts the week on Sunday', (tester) async {
    await tester.pumpWidget(MaterialApp(
      home: Builder(
        builder: (context) => Scaffold(
          body: FilledButton(
            onPressed: () => showDatePicker(
              context: context,
              initialDate: _june,
              firstDate: DateTime(2026, 1, 1),
              lastDate: DateTime(2026, 12, 31),
            ),
            child: const Text('Open'),
          ),
        ),
      ),
    ));
    await tester.tap(find.text('Open'));
    await tester.pumpAndSettle();

    expect(_weekdayHeader(tester).first, 'S');
  });
}
