import 'dart:io' show HttpException;
import 'dart:ui' show PlatformDispatcher;

import 'package:firebase_crashlytics/firebase_crashlytics.dart';
import 'package:flutter/foundation.dart';

import 'no_connection_exception.dart';

/// Sends crashes and unhandled errors to Firebase Crashlytics, from release
/// builds only.
///
/// Reports carry the error, the stack and the phone's model and OS version.
/// Never add who is signed in (`setUserIdentifier`), a dog's name or anything
/// typed into a form: the privacy policy tells clients that crash reports
/// don't identify them.
class CrashReporting {
  const CrashReporting._();

  /// Call once, after `Firebase.initializeApp()`.
  static Future<void> start() async {
    final crashlytics = FirebaseCrashlytics.instance;
    // Debug and profile runs crash all day by design.
    await crashlytics.setCrashlyticsCollectionEnabled(kReleaseMode);
    if (!kReleaseMode) return;

    final previous = FlutterError.onError;
    FlutterError.onError = (details) {
      previous?.call(details);
      // A widget that failed to build or lay out. The app carries on, so this
      // is recorded as a non-fatal.
      if (isWorthReporting(details.exception)) {
        crashlytics.recordFlutterError(details);
      }
    };
    PlatformDispatcher.instance.onError = (error, stack) {
      if (isWorthReporting(error)) {
        crashlytics.recordError(error, stack, fatal: true);
      }
      return true;
    };
  }

  /// No signal is not a bug, and staff are on the road all day. A photo that
  /// would not load is not one either — and its message holds the photo's
  /// link, which has no business in a crash report.
  @visibleForTesting
  static bool isWorthReporting(Object error) =>
      error is! NoConnectionException &&
      error is! HttpException &&
      !NoConnectionException.isNetworkError(error) &&
      !error.toString().contains('ClientException');
}
