import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';

/// Flutter's built-in date pickers (`showDatePicker`, `showDateRangePicker`)
/// take the first day of the week from [MaterialLocalizations], and the
/// default — US English — starts it on Sunday. Every calendar the app draws
/// itself starts on Monday, so a boarding stay picked from a Sunday-first grid
/// sat one column out from the calendar it then appeared on.
///
/// Registered once on the app's `MaterialApp` (see [appLocalizationsDelegates]),
/// so every picker in the app, present and future, starts its week on Monday.
class MondayFirstMaterialLocalizations extends DefaultMaterialLocalizations {
  const MondayFirstMaterialLocalizations();

  /// 0 is Sunday; the pickers rotate their weekday header and grid from here.
  @override
  int get firstDayOfWeekIndex => 1;

  static const LocalizationsDelegate<MaterialLocalizations> delegate =
      _MondayFirstDelegate();
}

class _MondayFirstDelegate extends LocalizationsDelegate<MaterialLocalizations> {
  const _MondayFirstDelegate();

  // The same locales the default it replaces supports.
  @override
  bool isSupported(Locale locale) => locale.languageCode == 'en';

  @override
  Future<MaterialLocalizations> load(Locale locale) =>
      SynchronousFuture<MaterialLocalizations>(const MondayFirstMaterialLocalizations());

  @override
  bool shouldReload(_MondayFirstDelegate old) => false;
}

/// What the app's `MaterialApp` passes as `localizationsDelegates`. Listed
/// ahead of Flutter's own defaults, so this one wins.
const List<LocalizationsDelegate<dynamic>> appLocalizationsDelegates = [
  MondayFirstMaterialLocalizations.delegate,
];
