import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:ihome_app/main.dart' show ThemeState;
import 'package:ihome_app/pages/settings_page.dart';
import 'package:ihome_app/services/api.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../mock_http.dart';
import '../test_helper.dart';

/// Obvious placeholders. These are not credentials.
const _accessToken = 'access-token-placeholder';
const _refreshToken = 'refresh-token-placeholder';

/// Keys written by ApiClient.saveToken. Sign-out must revoke this pair.
const _accessKey = 'paseto_token';
const _refreshKey = 'paseto_refresh_token';

void main() {
  setUp(() async {
    setupTestEnv();
    await ApiClient().clearToken();
    await ApiClient().saveToken(_accessToken, refreshToken: _refreshToken);
  });

  tearDown(() {
    HttpOverrides.global = null;
  });

  testWidgets('confirmed sign-out revokes the stored refresh family before clearing it', (tester) async {
    var tokensPresentWhenLogoutSent = false;
    final http = _installHttp(
      logoutStatus: 200,
      onLogout: () async {
        final prefs = await SharedPreferences.getInstance();
        tokensPresentWhenLogoutSent =
            prefs.getString(_accessKey) == _accessToken &&
                prefs.getString(_refreshKey) == _refreshToken;
      },
    );

    await tester.binding.setSurfaceSize(const Size(800, 1400));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    await tester.pumpWidget(_settingsApp());
    await tester.pumpAndSettle();

    await _confirmSignOut(tester);

    final logout = _logoutRequest(http);
    expect(logout, isNotNull, reason: 'sign-out must POST /auth/logout');
    expect(logout!.method, 'POST');
    expect(logout.path, endsWith('/auth/logout'));
    expect(logout.header('authorization'), 'Bearer $_accessToken');
    expect(logout.json?['refresh_token'], _refreshToken);
    expect(
      tokensPresentWhenLogoutSent,
      isTrue,
      reason: 'local tokens must still be stored when the logout request is sent',
    );

    final prefs = await SharedPreferences.getInstance();
    expect(prefs.getString(_accessKey), isNull);
    expect(prefs.getString(_refreshKey), isNull);
    expect(ApiClient().isLoggedIn, isFalse);
  });

  testWidgets('sign-out keeps local tokens when the server does not revoke them', (tester) async {
    final http = _installHttp(logoutStatus: 500);

    await tester.binding.setSurfaceSize(const Size(800, 1400));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    await tester.pumpWidget(_settingsApp());
    await tester.pumpAndSettle();

    await _confirmSignOut(tester);

    final logout = _logoutRequest(http);
    expect(logout, isNotNull, reason: 'sign-out must still contact /auth/logout');
    expect(logout!.header('authorization'), 'Bearer $_accessToken');
    expect(logout.json?['refresh_token'], _refreshToken);

    final prefs = await SharedPreferences.getInstance();
    expect(prefs.getString(_accessKey), _accessToken);
    expect(prefs.getString(_refreshKey), _refreshToken);
    expect(ApiClient().token, _accessToken);
  });
}

MockHttpOverrides _installHttp({
  required int logoutStatus,
  Future<void> Function()? onLogout,
}) {
  final http = MockHttpOverrides(
    {
      '/auth/me': jsonResponse({
        'id': 'user-placeholder',
        'phone': '13800138000',
        'name': '测试用户',
        'role': 'homeowner',
        'is_active': true,
        'is_verified': false,
        'created_at': '2026-01-01T00:00:00Z',
      }),
      '/auth/logout': jsonResponse(
        {'detail': logoutStatus == 200 ? '登出成功' : '登出失败'},
        status: logoutStatus,
      ),
    },
    onRequest: (record) async {
      if (record.path.endsWith('/auth/logout') && onLogout != null) {
        await onLogout();
      }
    },
  );
  HttpOverrides.global = http;
  return http;
}

MockRequestRecord? _logoutRequest(MockHttpOverrides http) {
  for (final record in http.requests) {
    if (record.path.endsWith('/auth/logout')) return record;
  }
  return null;
}

Widget _settingsApp() {
  return ChangeNotifierProvider<ThemeState>(
    create: (_) => ThemeState(),
    child: createTestApp(const SettingsPage()),
  );
}

Future<void> _confirmSignOut(WidgetTester tester) async {
  final tile = find.widgetWithText(ListTile, '退出登录');
  await tester.scrollUntilVisible(tile, 200);
  await tester.ensureVisible(tile);
  await tester.pumpAndSettle();
  await tester.tap(tile);
  await tester.pumpAndSettle();

  expect(find.text('确定要退出登录吗？'), findsOneWidget);
  await tester.tap(find.widgetWithText(TextButton, '退出'));
  await tester.pump();
  await tester.pump(const Duration(seconds: 1));
  // AuthGate may land on LoginPage; drain plugin errors from biometrics probing.
  await tester.pumpAndSettle(const Duration(milliseconds: 50));
  Object? error;
  while ((error = tester.takeException()) != null) {
    // Missing plugin implementations on the test binding are not the assertion.
  }
}
