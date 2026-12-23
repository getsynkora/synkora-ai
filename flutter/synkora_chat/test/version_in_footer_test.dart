import 'dart:io';

import 'package:drift/native.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/cache/cache_database.dart';
import 'package:synkora_chat/synkora_chat.dart';

class _Client extends SynkoraClient {
  _Client() : super(widgetKey: 'wk_test', baseUrl: 'https://example.test');

  @override
  Future<WidgetConfig> loadConfig() async => WidgetConfig.fromJson({
    'widget_id': 'w1',
    'agent_name': 'Muse',
    'theme': {'layout': 'assistant'},
  });

  @override
  Future<WidgetChatHistory> loadHistoryBundle({
    String? userId,
    String? sessionId,
    String? conversationId,
    int limit = 50,
  }) async => WidgetChatHistory(conversationId: null, messages: const []);
}

void main() {
  test('the version in code is the version in pubspec.yaml', () {
    final pubspec = File('pubspec.yaml').readAsStringSync();
    final version = RegExp(
      r'^version:\s*(\S+)',
      multiLine: true,
    ).firstMatch(pubspec)![1];
    expect(synkoraChatVersion, version);
  });

  testWidgets('the chat shows its version under the input', (tester) async {
    await tester.binding.setSurfaceSize(const Size(400, 860));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    final controller = SynkoraChatController(
      client: _Client(),
      cacheDatabase: CacheDatabase(NativeDatabase.memory()),
    );
    await tester.pumpWidget(
      MaterialApp(
        home: SynkoraChatWidget(
          showHome: false,
          controller: controller,
          widgetKey: 'wk_test',
          baseUrl: 'https://example.test',
        ),
      ),
    );
    await tester.pumpAndSettle();

    final version = find.text('v$synkoraChatVersion');
    expect(version, findsOneWidget);
    expect(
      tester.getTopLeft(version).dy,
      greaterThan(tester.getBottomLeft(find.byType(TextField)).dy),
    );

    await tester.pumpWidget(const SizedBox());
    controller.dispose();
  });
}
