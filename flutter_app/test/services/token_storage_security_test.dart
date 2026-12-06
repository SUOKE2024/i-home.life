import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:ihome_app/services/api.dart';

import '../mock_http.dart';
import '../test_helper.dart';

/// Session tokens must not be recoverable from the shared-preferences store.
///
/// `ApiClient.saveToken` is the single write used by password login
/// (`login_page.dart`), passkey login (`webauthnLoginComplete`), one-tap login
/// (`oneClickLogin`), and refresh rotation (`refreshTokens`). On Android that
/// store is `SharedPreferences` file `FlutterSharedPreferences` via
/// `putString` with the `flutter.` key prefix. On iOS it is `UserDefaults.set`.
/// Neither call encrypts the string. These tests fail while that write still
/// happens and pass once both tokens are kept out of that store.
void main() {
  setUp(() async {
    setupTestEnv();
    await ApiClient().clearToken();
  });

  tearDown(() {
    HttpOverrides.global = null;
  });

  test('saveToken does not leave the access or refresh token in shared preferences', () async {
    const access = 'placeholder-access-token';
    const refresh = 'placeholder-refresh-token';

    await ApiClient().saveToken(access, refreshToken: refresh);

    await _expectTokenUnrecoverable(access);
    await _expectTokenUnrecoverable(refresh);
  });

  test('refresh rotation does not leave the new tokens in shared preferences', () async {
    const access = 'placeholder-access-token';
    const refresh = 'placeholder-refresh-token';
    const rotatedAccess = 'placeholder-rotated-access';
    const rotatedRefresh = 'placeholder-rotated-refresh';

    await ApiClient().saveToken(access, refreshToken: refresh);
    HttpOverrides.global = MockHttpOverrides({
      'auth/refresh': jsonResponse({
        'access_token': rotatedAccess,
        'refresh_token': rotatedRefresh,
      }),
    });

    final refreshed = await ApiClient().refreshTokens();
    expect(refreshed, isTrue);

    await _expectTokenUnrecoverable(access);
    await _expectTokenUnrecoverable(refresh);
    await _expectTokenUnrecoverable(rotatedAccess);
    await _expectTokenUnrecoverable(rotatedRefresh);
  });
}

/// A reader of the preferences document must not recover [token].
///
/// Shared preferences stores strings as themselves (`Editor.putString` copies
/// the value into the map that is later written as XML text). A single base64
/// layer is also rejected so renaming the key or encoding the same characters
/// does not hide the token.
Future<void> _expectTokenUnrecoverable(String token) async {
  final prefs = await SharedPreferences.getInstance();
  for (final key in prefs.getKeys()) {
    final value = prefs.get(key);
    final texts = _candidateTexts(value);
    for (final text in texts) {
      expect(
        text.contains(token),
        isFalse,
        reason: 'shared preferences key $key still yields the session token',
      );
    }
  }
}

List<String> _candidateTexts(Object? value) {
  if (value == null) return const [];
  if (value is List) {
    return value.map((item) => item.toString()).toList();
  }
  final text = value.toString();
  final out = <String>[text];
  try {
    final decoded = utf8.decode(base64.decode(text));
    out.add(decoded);
  } catch (_) {
    // Not a base64 string. The raw value was already recorded.
  }
  return out;
}
