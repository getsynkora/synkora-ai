import 'package:drift/native.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/cache/cache_database.dart';
import 'package:synkora_chat/synkora_chat.dart';

/// The assistant layout with scripted replies, for the home screen.
class _Client extends SynkoraClient {
  _Client(this.replies)
      : super(widgetKey: 'wk_test', baseUrl: 'https://example.test');

  final List<List<SseEvent>> replies;
  final sent = <String>[];

  @override
  Future<WidgetConfig> loadConfig() async => WidgetConfig.fromJson({
        'widget_id': 'w1',
        'agent_name': 'Muse',
        'theme': {
          'layout': 'assistant',
          'categories': [
            {'id': 'trips', 'label': 'Trips'},
            {'id': 'pay', 'label': 'Payments'},
            {'id': 'safety', 'label': 'Safety', 'more': true},
          ],
        },
        'suggestion_prompts': [
          {'title': 'Report an issue', 'prompt': 'I want to report an issue', 'icon': 'alert'},
          {'title': 'Lost item', 'prompt': 'I lost an item'},
          {
            'title': 'Where is my driver?',
            'prompt': 'Where is my driver?',
            'category': 'trips'
          },
          {
            'title': 'Cancel a trip',
            'prompt': 'Cancel a trip',
            'category': 'trips'
          },
          {'title': 'Add a card', 'prompt': 'Add a card', 'category': 'pay'},
          {
            'title': 'Report an incident',
            'prompt': 'Report an incident',
            'category': 'safety'
          },
        ],
      });

  @override
  Future<WidgetChatHistory> loadHistoryBundle({
    String? userId,
    String? sessionId,
    String? conversationId,
    int limit = 50,
  }) async =>
      const WidgetChatHistory(conversationId: null, messages: []);

  @override
  Stream<SseEvent> sendMessage(
    String message, {
    String? conversationId,
    String? sessionId,
    WidgetUser? user,
    String? userHash,
    bool forceNew = false,
    String? userEmail,
    String? userPhone,
    List<SitePage> pages = const [],
  }) {
    sent.add(message);
    return Stream.fromIterable(
        replies.isEmpty ? [DoneEvent('c1')] : replies.removeAt(0));
  }
}

void main() {
  late SynkoraChatController controller;
  late _Client client;
  var viewAll = 0;

  Future<void> open(WidgetTester tester, {bool home = true}) async {
    viewAll = 0;
    await tester.binding.setSurfaceSize(const Size(400, 860));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    client = _Client([
      [TextChunkEvent('Sure.'), DoneEvent('c1', messageId: 'm1')]
    ]);
    controller = SynkoraChatController(
        client: client, cacheDatabase: CacheDatabase(NativeDatabase.memory()));
    await tester.pumpWidget(MaterialApp(
      home: SynkoraChatWidget(
        controller: controller,
        widgetKey: 'wk_test',
        baseUrl: 'https://example.test',
        user: const WidgetUser(id: 'u1', name: 'Alex Rider'),
        showHome: home,
        home: home
            ? SynkoraChatHome(
                recentTitle: 'Help with recent rides',
                recentActionLabel: 'View all',
                onRecentAction: () => viewAll++,
                recentItems: const [
                  SynkoraChatHomeItem(
                      title: 'Trip #455654',
                      subtitle: 'Apr 20, 2025',
                      trailing: r'$15',
                      message: 'I need help with trip #455654'),
                ],
              )
            : null,
      ),
    ));
    await tester.pumpAndSettle();
  }

  Future<void> finish(WidgetTester tester) async {
    await tester.pumpWidget(const SizedBox());
    controller.dispose();
  }

  testWidgets('the home screen greets the user and lists what they can do',
      (tester) async {
    await open(tester);

    expect(find.text('Welcome back, Alex 👋'), findsOneWidget);
    expect(find.text('How can I help you today?'), findsOneWidget);
    expect(find.text('Report an issue'), findsOneWidget);
    expect(find.text('Help with recent rides'), findsOneWidget);
    expect(find.text('Trip #455654'), findsOneWidget);
    expect(find.text('Payments'), findsOneWidget);
    expect(find.text('Home'), findsOneWidget);
    expect(find.text('Messages'), findsOneWidget);

    await tester.tap(find.text('View all'));
    expect(viewAll, 1);
    await finish(tester);
  });

  testWidgets('a tile starts a chat with its question', (tester) async {
    await open(tester);

    await tester.tap(find.text('Report an issue'));
    await tester.pumpAndSettle();

    expect(client.sent, ['I want to report an issue']);
    expect(find.byKey(const ValueKey('snkr-home')), findsNothing);
    expect(find.text('Sure.'), findsOneWidget);
    await finish(tester);
  });

  testWidgets('a recent item starts a chat about it', (tester) async {
    await open(tester);

    await tester.tap(find.text('Trip #455654'));
    await tester.pumpAndSettle();

    expect(client.sent, ['I need help with trip #455654']);
    await finish(tester);
  });

  testWidgets('a topic opens its questions, and the search finds them',
      (tester) async {
    await open(tester);

    expect(find.text('Add a card'), findsNothing);
    await tester.ensureVisible(find.text('Payments'));
    await tester.tap(find.text('Payments'));
    await tester.pumpAndSettle();
    expect(find.text('Add a card'), findsOneWidget);

    await tester.enterText(
        find.byKey(const ValueKey('snkr-home-search')), 'cancel');
    await tester.pumpAndSettle();
    expect(find.text('Cancel a trip'), findsOneWidget);
    expect(find.text('Ask "cancel"'), findsOneWidget);
    await finish(tester);
  });

  testWidgets('greets by the name the app gave its own controller',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(400, 860));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    controller = SynkoraChatController(
        client: _Client(const []),
        user: const WidgetUser(id: 'u2', name: 'Sam Lee'),
        cacheDatabase: CacheDatabase(NativeDatabase.memory()));
    await tester.pumpWidget(MaterialApp(
      home: SynkoraChatWidget(
          controller: controller,
          widgetKey: 'wk_test',
          baseUrl: 'https://example.test',
          home: const SynkoraChatHome()),
    ));
    await tester.pumpAndSettle();

    expect(find.text('Welcome back, Sam 👋'), findsOneWidget);
    await finish(tester);
  });

  testWidgets('with showHome off the usual start screen opens', (tester) async {
    await open(tester, home: false);

    expect(find.byKey(const ValueKey('snkr-home')), findsNothing);
    expect(find.text('How can I help you today?'), findsNothing);
    await finish(tester);
  });
}
