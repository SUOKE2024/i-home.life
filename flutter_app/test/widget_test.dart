import 'package:flutter/material.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:ihome_app/main.dart';

void main() {
  testWidgets('App smoke test', (WidgetTester tester) async {
    // 模拟未登录状态
    SharedPreferences.setMockInitialValues({});
    FlutterSecureStorage.setMockInitialValues({});
    await tester.pumpWidget(const IHomeApp());
    // 等待 AuthGate 异步检查完成，进入 LoginPage
    await tester.pumpAndSettle();
    // LoginPage 显示品牌 LOGO（DESIGN.md C 端消费风：品牌资产优先，替代纯文本品牌区）
    final logoFinder = find.byWidgetPredicate(
      (w) =>
          w is Image &&
          w.image is AssetImage &&
          (w.image as AssetImage).assetName == 'assets/images/suoke-logo.png',
    );
    expect(logoFinder, findsOneWidget);
    expect(find.byType(CircularProgressIndicator), findsNothing);
  });
}
