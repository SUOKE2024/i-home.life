import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:ihome_app/pages/projects_page.dart';
import 'package:ihome_app/services/api.dart';
import 'package:ihome_app/services/offline_cache_service.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../mock_http.dart';
import '../test_helper.dart';

/// Every list the app loads through [ApiClient.getList]. The offline cache
/// key is the path alone, so each of these shares the cross-account leak.
///
/// Call sites: projects_page, dashboard_page, and cad_page (`/projects`);
/// chat_page (rooms and messages); materials_page and project_detail_page;
/// construction_page; crew_page; worker_page; home_page and cad_page
/// (floorplans); custom_furniture_page; kitchen_bath_mep_page. The matching
/// wrappers on [ApiClient] (`getFloorplans`, `getCrews`, `getWorkers`,
/// `getCustomFurnitureDesigns`, `getCrewMatches`, `getWorkerMatches`) call
/// the same [ApiClient.getList].
const _cachedListPaths = <String>[
  '/projects',
  '/chat/rooms/project-1',
  '/chat/messages/room-1',
  '/materials?limit=200',
  '/materials/bom/project-1',
  '/construction/tasks/project-1',
  '/crews',
  '/crews/matches/project-1',
  '/workers?role=electrician',
  '/workers/matches/project-1',
  '/floorplans/project/project-1',
  '/custom-furniture/designs/project/project-1',
  '/mep-kb/plans/project-1',
  '/mep-kb/plans/plan-1/points',
];

const _previousAccess = 'placeholder-access-previous';
const _previousRefresh = 'placeholder-refresh-previous';
const _nextAccess = 'placeholder-access-next';
const _nextRefresh = 'placeholder-refresh-next';

void main() {
  setUp(() async {
    await _resetSession();
  });

  tearDown(() {
    HttpOverrides.global = null;
  });

  test('same account still reads its own list when the network later fails', () async {
    for (final path in _cachedListPaths) {
      await _resetSession();
      await ApiClient().saveToken(_previousAccess, refreshToken: _previousRefresh);
      await _seedList(path);

      HttpOverrides.global = _ConnectionRefusedOverrides();
      final offline = await ApiClient().getList(path);

      expect(offline.isSuccess, isTrue, reason: path);
      expect(jsonEncode(offline.data), contains(_markerFor(path)), reason: path);
    }
  });

  test('logout then another account offline does not receive the cached list', () async {
    for (final path in _cachedListPaths) {
      await _resetSession();
      await ApiClient().saveToken(_previousAccess, refreshToken: _previousRefresh);
      await _seedList(path);

      // Settings logout, expired-session handling, and 401 all go through clearToken.
      await ApiClient().clearToken();
      expect(ApiClient().isLoggedIn, isFalse, reason: path);

      await ApiClient().saveToken(_nextAccess, refreshToken: _nextRefresh);
      HttpOverrides.global = _ConnectionRefusedOverrides();
      final offline = await ApiClient().getList(path);

      expect(offline.isSuccess, isFalse, reason: path);
      expect(offline.data, isNull, reason: path);
      expect(jsonEncode(offline.data), isNot(contains(_markerFor(path))), reason: path);
    }
  });

  test('replacing the session token without a cache wipe does not return the previous list', () async {
    for (final path in _cachedListPaths) {
      await _resetSession();
      await ApiClient().saveToken(_previousAccess, refreshToken: _previousRefresh);
      await _seedList(path);

      // Login, one-click login, and webauthn completion call saveToken directly.
      await ApiClient().saveToken(_nextAccess, refreshToken: _nextRefresh);
      HttpOverrides.global = _ConnectionRefusedOverrides();
      final offline = await ApiClient().getList(path);

      expect(offline.isSuccess, isFalse, reason: path);
      expect(offline.data, isNull, reason: path);
      expect(jsonEncode(offline.data), isNot(contains(_markerFor(path))), reason: path);
    }
  });

  test('clearToken removes every offline cache entry, including the sync queue', () async {
    await ApiClient().saveToken(_previousAccess, refreshToken: _previousRefresh);
    await _seedList('/projects');
    await OfflineCacheService().cacheData('extra-marker', {
      'marker': _markerFor('/projects'),
    });
    await OfflineCacheService().enqueueSyncOperation({
      'kind': 'previous-account-op',
      'marker': _markerFor('/sync'),
    });

    final prefs = await SharedPreferences.getInstance();
    expect(
      prefs.getKeys().where((key) => key.startsWith('offline_cache_')),
      isNotEmpty,
    );

    await ApiClient().clearToken();

    expect(
      prefs.getKeys().where((key) => key.startsWith('offline_cache_')),
      isEmpty,
    );
    for (final key in prefs.getKeys()) {
      expect('${prefs.get(key)}', isNot(contains('previous-home-address')));
      expect('${prefs.get(key)}', isNot(contains('previous-contact-phone')));
      expect('${prefs.get(key)}', isNot(contains('previous-account')));
    }
    expect(ApiClient().isLoggedIn, isFalse);
  });

  test('a 401 on a cached list clears the offline cache with the session', () async {
    await ApiClient().saveToken(_previousAccess, refreshToken: _previousRefresh);
    await _seedList('/projects');

    HttpOverrides.global = MockHttpOverrides({
      '/api/': jsonResponse({'detail': 'unauthorized'}, status: 401),
    });
    final denied = await ApiClient().getList('/projects');
    expect(denied.isSuccess, isFalse);
    expect(denied.statusCode, 401);

    final prefs = await SharedPreferences.getInstance();
    expect(
      prefs.getKeys().where((key) => key.startsWith('offline_cache_')),
      isEmpty,
    );

    await ApiClient().saveToken(_nextAccess, refreshToken: _nextRefresh);
    HttpOverrides.global = _ConnectionRefusedOverrides();
    final offline = await ApiClient().getList('/projects');
    expect(offline.isSuccess, isFalse);
    expect(offline.data, isNull);
  });

  testWidgets('project list screen does not paint the previous account address after logout', (tester) async {
    await ApiClient().saveToken(_previousAccess, refreshToken: _previousRefresh);
    HttpOverrides.global = MockHttpOverrides({
      '/api/': jsonResponse(_projectBody()),
    });

    await tester.pumpWidget(createTestApp(const ProjectsPage()));
    await tester.pumpAndSettle();
    expect(find.textContaining('previous-home-address'), findsOneWidget);

    await ApiClient().clearToken();
    await ApiClient().saveToken(_nextAccess, refreshToken: _nextRefresh);
    HttpOverrides.global = _ConnectionRefusedOverrides();

    await tester.pumpWidget(createTestApp(const ProjectsPage()));
    await tester.pumpAndSettle();

    expect(find.textContaining('previous-home-address'), findsNothing);
    expect(find.textContaining('previous-renovation'), findsNothing);
  });
}

Future<void> _resetSession() async {
  setupTestEnv();
  await ApiClient().clearToken();
}

Future<void> _seedList(String path) async {
  HttpOverrides.global = MockHttpOverrides({
    '/api/': jsonResponse(_bodyFor(path)),
  });
  final seeded = await ApiClient().getList(path);
  expect(seeded.isSuccess, isTrue, reason: path);
  expect(jsonEncode(seeded.data), contains(_markerFor(path)), reason: path);
}

String _markerFor(String path) => 'previous-account:$path';

Object _bodyFor(String path) {
  if (path == '/projects') return _projectBody();
  return [
    {
      'id': 'row-previous',
      'marker': _markerFor(path),
      'content': 'previous-private-message',
      'last_message': 'previous-private-message',
      'name': 'previous-cached-row',
    },
  ];
}

List<Map<String, Object>> _projectBody() {
  return [
    {
      'id': 'proj-previous',
      'name': 'previous-renovation',
      'address': 'previous-home-address',
      'total_area': 88,
      'status': 'active',
      'latitude': 25.04,
      'longitude': 102.71,
      'contact_name': 'previous-contact-name',
      'contact_phone': 'previous-contact-phone',
      'owner_id': 'previous-owner',
      'marker': _markerFor('/projects'),
    },
  ];
}

/// Network failure classified as a connection error by ApiClient.
///
/// package:http 1.6.0 IOClient.send calls HttpClient.openUrl and, on
/// SocketException, throws ClientException with that exception's message.
/// "Connection refused" skips the retry delay and sets ApiException.isNetwork.
class _ConnectionRefusedOverrides extends HttpOverrides {
  @override
  HttpClient createHttpClient(SecurityContext? context) {
    return _ConnectionRefusedClient();
  }
}

class _ConnectionRefusedClient implements HttpClient {
  @override
  Future<HttpClientRequest> openUrl(String method, Uri url) {
    throw const SocketException('Connection refused');
  }

  @override
  void close({bool force = false}) {}

  @override
  dynamic noSuchMethod(Invocation invocation) {}
}
