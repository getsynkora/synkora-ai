import 'package:drift/native.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/cache/cache_database.dart';
import 'package:synkora_chat/synkora_chat.dart';

/// The assistant layout with scripted replies, for rating an answer and the end-of-chat survey.
final rated = <String>[];

class _Client extends SynkoraClient {
  @override
  Future<bool> rateAnswer(
      {required String conversationId,
      required String messageId,
      required int rating}) async {
    rated.add('answer $conversationId $messageId $rating');
    return true;
  }

  @override
  Future<bool> rateConversation(
      {required String conversationId, required int score}) async {
    rated.add('conversation $conversationId $score');
    return true;
  }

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
  var closed = 0;

  Future<void> ask(WidgetTester tester, {String? messageId = 'm1'}) async {
    rated.clear();
    closed = 0;
    await tester.binding.setSurfaceSize(const Size(400, 860));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    controller = SynkoraChatController(
        client: _Client([
          [
            TextChunkEvent('Your refund is on its way.'),
            DoneEvent('c1', messageId: messageId)
          ]
        ]),
        cacheDatabase: CacheDatabase(NativeDatabase.memory()));
    await tester.pumpWidget(MaterialApp(
      home: SynkoraChatWidget(
          showHome: false,
          controller: controller,
          widgetKey: 'wk_test',
          baseUrl: 'https://example.test',
          onClose: () => closed++),
    ));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Where is my driver?'));
    await tester.pumpAndSettle();
  }

  // "Close" in the menu of the chat
  Future<void> close(WidgetTester tester) async {
    await tester.tap(find.byKey(const ValueKey('snkr-chat-menu')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('snkr-menu-close')));
    await tester.pumpAndSettle();
  }

  Future<void> finish(WidgetTester tester) async {
    await tester.pumpWidget(const SizedBox());
    controller.dispose();
  }

  testWidgets('an answer can be rated up or down', (tester) async {
    await ask(tester);

    expect(find.text('Rate this answer'), findsOneWidget);
    await tester.tap(find.byKey(const ValueKey('snkr-rate--1')));
    await tester.pumpAndSettle();
    // a rating is answered with thanks, not with the request to rate
    expect(find.text('Rate this answer'), findsNothing);
    expect(find.text("Thanks for telling us. We'll use it to improve."),
        findsOneWidget);
    await tester.tap(find.byKey(const ValueKey('snkr-rate-1')));
    await tester.pumpAndSettle();
    expect(find.text('Thanks, glad that helped!'), findsOneWidget);

    expect(rated, ['answer c1 m1 -1', 'answer c1 m1 1']);
    expect(controller.messages.last.rating, 1);
    await finish(tester);
  });

  testWidgets('an answer the server gave no id for cannot be rated',
      (tester) async {
    await ask(tester, messageId: null);

    expect(find.text('Rate this answer'), findsNothing);
    await finish(tester);
  });

  testWidgets('closing the chat asks once how it went', (tester) async {
    await ask(tester);

    await close(tester);
    expect(find.text('How satisfied are you with the support you received?'),
        findsOneWidget);
    expect(closed, 0);

    await tester.tap(find.byKey(const ValueKey('snkr-survey-4')));
    await tester.pumpAndSettle();
    expect(rated, ['conversation c1 4']);
    expect(closed, 1);

    // not asked a second time
    await close(tester);
    expect(find.text('Thank you'), findsNothing);
    expect(closed, 2);
    await finish(tester);
  });

  testWidgets('"Not now" closes without a rating', (tester) async {
    await ask(tester);

    await close(tester);
    await tester.tap(find.text('Not now'));
    await tester.pumpAndSettle();

    expect(rated, isEmpty);
    expect(closed, 1);
    await finish(tester);
  });
}
