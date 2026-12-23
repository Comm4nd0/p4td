import 'dart:async';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:paws4thoughtdogs/services/crash_reporting.dart';
import 'package:paws4thoughtdogs/services/no_connection_exception.dart';

void main() {
  test('bugs are reported', () {
    expect(CrashReporting.isWorthReporting(StateError('bad state')), isTrue);
    expect(CrashReporting.isWorthReporting(const FormatException('x')), isTrue);
    expect(CrashReporting.isWorthReporting(TypeError()), isTrue);
  });

  test('no signal and photos that would not load are not', () {
    for (final error in <Object>[
      const NoConnectionException(),
      const SocketException('no route'),
      TimeoutException('slow'),
      http.ClientException('Connection closed'),
      HttpException('404', uri: Uri.parse('https://x.test/api/private-media/token/a.jpg')),
    ]) {
      expect(CrashReporting.isWorthReporting(error), isFalse, reason: '$error');
    }
  });
}
