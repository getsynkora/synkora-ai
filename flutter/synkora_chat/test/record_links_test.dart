import 'package:drift/native.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/cache/cache_database.dart';
import 'package:synkora_chat/synkora_chat.dart';

/// The assistant layout with scripted replies, for links to pages and records.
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
  final opened = <String>[];

  Future<void> ask(WidgetTester tester, String answer) async {
    opened.clear();
    await tester.binding.setSurfaceSize(const Size(400, 860));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    controller = SynkoraChatController(
        client: _Client([
          [TextChunkEvent(answer), DoneEvent('c1')]
        ]),
        cacheDatabase: CacheDatabase(NativeDatabase.memory()));
    await tester.pumpWidget(MaterialApp(
      home: SynkoraChatWidget(
          showHome: false,
          controller: controller,
          widgetKey: 'wk_test',
          baseUrl: 'https://example.test',
          pages: const [
            SitePage(path: '/trip_history', title: 'Trip history'),
            SitePage(path: '/trip_details/{id}', title: 'Trip details'),
          ],
          onLinkTap: opened.add),
    ));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Where is my driver?'));
    await tester.pumpAndSettle();
  }

  Future<void> finish(WidgetTester tester) async {
    await tester.pumpWidget(const SizedBox());
    controller.dispose();
  }

  testWidgets('a button to one record opens that record', (tester) async {
    await ask(
        tester,
        'Your last trip cost 12.40.\n\n'
        '[Open trip #EBE035](/trip_details/19b91454-9a26-4453-8fee-9c629debe035)\n'
        '[All trips](/trip_history)\n');

    await tester.tap(find.text('Open trip #EBE035'));
    await tester.tap(find.text('All trips'));
    expect(opened, [
      '/trip_details/19b91454-9a26-4453-8fee-9c629debe035',
      '/trip_history',
    ]);
    await finish(tester);
  });

  testWidgets('links that are not a listed page or are unsafe are not buttons',
      (tester) async {
    await ask(
        tester,
        'Here you go.\n\n'
        '[Wallet](/wallet)\n'
        '[Other trip](/trip_details/a/b)\n'
        '[Click here](javascript:alert(1))\n'
        '[Open app](intent://x)\n'
        '[All trips](/trip_history)\n');

    expect(find.text('Wallet'), findsNothing);
    expect(find.text('Other trip'), findsNothing);
    expect(find.text('Click here'), findsNothing);
    expect(find.text('Open app'), findsNothing);
    expect(find.text('All trips'), findsOneWidget);
    await finish(tester);
  });
}
