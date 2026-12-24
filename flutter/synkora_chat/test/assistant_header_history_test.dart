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
  final deleted = <String>[];

  @override
  Future<bool> deleteSession(
      {required String sessionId, required String userId}) async {
    deleted.add(sessionId);
    return true;
  }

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
        showHome: false,
        controller: controller,
        widgetKey: 'wk_test',
        baseUrl: 'https://example.test',
        onClose: () {},
      ),
    ));
    await tester.pumpAndSettle();
  }

  Future<void> openMenu(WidgetTester tester) async {
    await tester.tap(find.byKey(const ValueKey('snkr-chat-menu')));
    await tester.pumpAndSettle();
  }

  testWidgets('one menu at the right edge, in place of the header buttons',
      (tester) async {
    await pump(tester);

    final menu = tester.getRect(find.byKey(const ValueKey('snkr-chat-menu')));
    expect(menu.right, greaterThan(400 - 40));
    // no cross, no history clock, no pencil
    expect(find.byIcon(Icons.close_rounded), findsNothing);
    expect(find.byIcon(Icons.history_rounded), findsNothing);
    expect(find.byIcon(Icons.edit_outlined), findsNothing);

    await openMenu(tester);
    expect(find.text('Messages'), findsOneWidget);
    expect(find.text('Close'), findsOneWidget);
    // nothing to end or start again before a conversation exists
    expect(find.text('End chat'), findsNothing);
    expect(find.text('Start new conversation'), findsNothing);
    await finish(tester, controller);
  });

  testWidgets('Messages lists the conversations and opens the one picked',
      (tester) async {
    await pump(tester);
    await openMenu(tester);
    await tester.tap(find.text('Messages'));
    await tester.pumpAndSettle();

    // a screen of its own: no drawer
    expect(find.byKey(const ValueKey('snkr-messages')), findsOneWidget);
    expect(find.text('Active'), findsOneWidget);
    // newest first
    expect(tester.getTopLeft(find.text('How do I top up my wallet?')).dy,
        lessThan(tester.getTopLeft(find.text('I was charged twice')).dy));

    await tester.tap(find.text('I was charged twice'));
    await tester.pumpAndSettle();

    expect(client.loaded.last, 'c1');
    expect(controller.conversationId, 'c1');
    expect(controller.messages.single.content, 'I was charged twice');
    expect(find.byKey(const ValueKey('snkr-messages')), findsNothing);
    await finish(tester, controller);
  });

  testWidgets('"Start new conversation" in Messages starts a fresh chat',
      (tester) async {
    await pump(tester);
    await controller.resumeSession('c1');
    await tester.pumpAndSettle();
    await openMenu(tester);
    await tester.tap(find.text('Messages'));
    await tester.pumpAndSettle();

    await tester.tap(find.byKey(const ValueKey('snkr-messages-new')));
    await tester.pumpAndSettle();

    expect(controller.messages, isEmpty);
    expect(find.byKey(const ValueKey('snkr-messages')), findsNothing);
    await finish(tester, controller);
  });

  testWidgets('the menu starts a new conversation from an open one',
      (tester) async {
    await pump(tester);
    await controller.resumeSession('c1');
    await tester.pumpAndSettle();

    await openMenu(tester);
    await tester.tap(find.text('Start new conversation'));
    await tester.pumpAndSettle();

    expect(controller.messages, isEmpty);
    await finish(tester, controller);
  });

  testWidgets('no Messages for an anonymous visitor', (tester) async {
    client = _HistoryClient();
    controller = SynkoraChatController(
        client: client, cacheDatabase: CacheDatabase(NativeDatabase.memory()));
    await tester.pumpWidget(MaterialApp(
      home: SynkoraChatWidget(
          showHome: false,
          controller: controller,
          widgetKey: 'wk_test',
          baseUrl: 'https://example.test'),
    ));
    await tester.pumpAndSettle();

    // nothing the menu could offer: no menu
    expect(find.byKey(const ValueKey('snkr-chat-menu')), findsNothing);
    await finish(tester, controller);
  });
}
