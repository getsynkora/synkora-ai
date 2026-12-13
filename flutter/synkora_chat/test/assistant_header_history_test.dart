import 'package:drift/native.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/cache/cache_database.dart';
import 'package:synkora_chat/synkora_chat.dart';

/// A signed-in user with two past conversations, on the assistant layout.
class _HistoryClient extends SynkoraClient {
  _HistoryClient()
      : super(widgetKey: 'wk_test', baseUrl: 'https://example.test');

  final loaded = <String?>[];

  @override
  Future<WidgetConfig> loadConfig() async => WidgetConfig.fromJson({
        'widget_id': 'w1',
        'agent_name': 'Muse',
        'theme': {'layout': 'assistant', 'assistant_name': 'Help'},
        'suggestion_prompts': [],
      });

  @override
  Future<List<WidgetSession>> listSessions({
    required String userId,
    int page = 1,
    int pageSize = 20,
  }) async {
    final now = DateTime.now();
    return [
      WidgetSession(
          id: 'c2',
          firstMessage: 'How do I top up my wallet?',
          lastActivityAt: now.subtract(const Duration(minutes: 5)),
          status: 'active',
          createdAt: now),
      WidgetSession(
          id: 'c1',
          firstMessage: 'I was charged twice',
          lastActivityAt: now.subtract(const Duration(days: 2)),
          status: 'closed',
          createdAt: now),
    ];
  }

  @override
  Future<WidgetChatHistory> loadHistoryBundle({
    String? userId,
    String? sessionId,
    String? conversationId,
    int limit = 50,
  }) async {
    loaded.add(conversationId);
    if (conversationId == 'c1') {
      return WidgetChatHistory(conversationId: 'c1', messages: [
        ChatMessage(
            id: 'm1',
            role: MessageRole.user,
            content: 'I was charged twice',
            timestamp: DateTime.now()),
      ]);
    }
    return const WidgetChatHistory(conversationId: null, messages: []);
  }
}

void main() {
  // Unmount and dispose inside the test, so no controller timer outlives it.
  Future<void> finish(WidgetTester tester, SynkoraChatController c) async {
    await tester.pumpWidget(const SizedBox());
    c.dispose();
  }

  late _HistoryClient client;
  late SynkoraChatController controller;

  Future<void> pump(WidgetTester tester) async {
    client = _HistoryClient();
    controller = SynkoraChatController(
      client: client,
      user: const WidgetUser(id: 'rider-1', name: 'Sam'),
      cacheDatabase: CacheDatabase(NativeDatabase.memory()),
    );
    await tester.binding.setSurfaceSize(const Size(400, 800));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    await tester.pumpWidget(MaterialApp(
      home: SynkoraChatWidget(
        controller: controller,
        widgetKey: 'wk_test',
        baseUrl: 'https://example.test',
        onClose: () {},
      ),
    ));
    await tester.pumpAndSettle();
  }

  testWidgets('the header buttons sit at the right edge', (tester) async {
    await pump(tester);

    final close = tester.getRect(find.byIcon(Icons.close_rounded));
    final history = tester.getRect(find.byIcon(Icons.history_rounded));
    expect(close.right, greaterThan(400 - 40));
    expect(history.right, lessThanOrEqualTo(close.left));
    expect(history.left, greaterThan(400 / 2));
    await finish(tester, controller);
  });

  testWidgets('history lists past chats and opens the one picked',
      (tester) async {
    await pump(tester);

    await tester.tap(find.byIcon(Icons.history_rounded));
    await tester.pumpAndSettle();
    expect(find.text('Your conversations'), findsOneWidget);
    expect(find.text('How do I top up my wallet?'), findsOneWidget);

    await tester.tap(find.text('I was charged twice'));
    await tester.pumpAndSettle();

    expect(client.loaded.last, 'c1');
    expect(controller.conversationId, 'c1');
    expect(controller.messages.single.content, 'I was charged twice');
    expect(find.text('Your conversations'), findsNothing);
    await finish(tester, controller);
  });

  testWidgets('no history button for an anonymous visitor', (tester) async {
    client = _HistoryClient();
    controller = SynkoraChatController(
        client: client, cacheDatabase: CacheDatabase(NativeDatabase.memory()));
    await tester.pumpWidget(MaterialApp(
      home: SynkoraChatWidget(
          controller: controller,
          widgetKey: 'wk_test',
          baseUrl: 'https://example.test'),
    ));
    await tester.pumpAndSettle();

    expect(find.byIcon(Icons.history_rounded), findsNothing);
    await finish(tester, controller);
  });
}
