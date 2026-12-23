import 'package:drift/native.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/cache/cache_database.dart';
import 'package:synkora_chat/synkora_chat.dart';

/// A long conversation already saved on the server.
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
  }) async =>
      WidgetChatHistory(conversationId: 'c1', messages: [
        for (var i = 0; i < 30; i++)
          ChatMessage(
            id: 'm$i',
            role: i.isEven ? MessageRole.user : MessageRole.assistant,
            // rows of different heights, as real answers are
            content: 'message $i\n${List.filled(i % 7 + 1, 'a line of text').join('\n')}',
            timestamp: DateTime(2026, 1, 1, 10, i),
          ),
      ]);
}

void main() {
  Future<SynkoraChatController> open(WidgetTester tester,
      [SynkoraChatController? existing]) async {
    await tester.binding.setSurfaceSize(const Size(400, 860));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    final controller = existing ??
        SynkoraChatController(
            client: _Client(),
            startWithNewChat: false,
            cacheDatabase: CacheDatabase(NativeDatabase.memory()));
    await tester.pumpWidget(MaterialApp(
      home: SynkoraChatWidget(
          showHome: false,
          controller: controller,
          widgetKey: 'wk_test',
          baseUrl: 'https://example.test'),
    ));
    await tester.pumpAndSettle();
    return controller;
  }

  testWidgets('a long conversation opens at its latest message',
      (tester) async {
    final controller = await open(tester);

    expect(find.textContaining('message 29'), findsOneWidget);
    expect(find.textContaining('message 0\n'), findsNothing);

    await tester.pumpWidget(const SizedBox());
    controller.dispose();
  });

  testWidgets('coming back to the loaded conversation shows the latest message',
      (tester) async {
    final controller = await open(tester);

    // the host app shows another screen, then the chat again with the same controller
    await tester.pumpWidget(const MaterialApp(home: SizedBox()));
    await tester.pumpAndSettle();
    await open(tester, controller);

    expect(find.textContaining('message 29'), findsOneWidget);
    expect(find.textContaining('message 0\n'), findsNothing);

    await tester.pumpWidget(const SizedBox());
    controller.dispose();
  });
}
