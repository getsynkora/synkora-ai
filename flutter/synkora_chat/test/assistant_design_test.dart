import 'package:drift/native.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/cache/cache_database.dart';
import 'package:synkora_chat/synkora_chat.dart';

/// The assistant layout with topics, and scripted replies.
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
  late _Client client;
  late SynkoraChatController controller;

  Future<void> pump(WidgetTester tester,
      [List<List<SseEvent>> replies = const []]) async {
    await tester.binding.setSurfaceSize(const Size(400, 860));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    client = _Client([...replies]);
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
  }

  Future<void> finish(WidgetTester tester) async {
    await tester.pumpWidget(const SizedBox());
    controller.dispose();
  }

  testWidgets('topics: chips on a fresh chat, the rest under the +',
      (tester) async {
    await pump(tester);

    expect(find.text('Trips'), findsOneWidget);
    expect(find.text('Payments'), findsOneWidget);
    expect(find.text('Safety'), findsNothing); // a "more" topic
    expect(find.text('Where is my driver?'), findsOneWidget);

    // picking a chip shows its questions
    await tester.tap(find.text('Payments'));
    await tester.pumpAndSettle();
    expect(find.text('Add a card'), findsOneWidget);
    expect(find.text('Where is my driver?'), findsNothing);

    // the + lists every topic with its guides
    await tester.tap(find.byTooltip('More topics'));
    await tester.pumpAndSettle();
    // the menu is a white box: its shadow must not show through it
    final menu = tester.widget<Container>(find
        .ancestor(
            of: find.text('Show as chip'), matching: find.byType(Container))
        .first);
    expect((menu.decoration! as BoxDecoration).color, Colors.white);
    expect(find.text('Safety'), findsOneWidget);
    expect(find.text('2 guides'), findsOneWidget);
    expect(find.text('1 guide'), findsNWidgets(2));

    // show Safety as a chip
    await tester.tap(find.bySemanticsLabel('Show Safety as a chip'));
    await tester.pumpAndSettle();
    expect(controller.isTopicPinned(controller.config!.theme.categories[2]),
        isTrue);

    // picking from the list closes it and shows that topic's questions
    await tester.tap(find.text('Safety').last);
    await tester.pumpAndSettle();
    expect(find.text('Report an incident'), findsOneWidget);
    expect(find.text('Topics'), findsNothing);
    expect(find.text('Safety'), findsOneWidget); // now a chip
    await finish(tester);
  });

  testWidgets('topics are only on a fresh chat', (tester) async {
    await pump(tester, [
      [TextChunkEvent('Your driver is 2 minutes away.'), DoneEvent('c1')]
    ]);
    await tester.tap(find.text('Where is my driver?'));
    await tester.pumpAndSettle();

    expect(find.text('Your driver is 2 minutes away.'), findsOneWidget);
    expect(find.text('Trips'), findsNothing);
    expect(find.byTooltip('More topics'), findsNothing);
    await finish(tester);
  });

  testWidgets('a table in an answer is a card with a row count',
      (tester) async {
    await pump(tester, [
      [
        TextChunkEvent('Your last trips:\n\n'
            '| Driver | Fare | Paid | Status |\n'
            '|---|---|---|---|\n'
            '| Anna Berg<br>Berlin | €12.40 | 80% | `Refunded` |\n'
            '| Tom Lee<br>Hamburg | -€3.00 | 20% | `Paid` |\n'),
        DoneEvent('c1'),
      ]
    ]);
    await tester.tap(find.text('Where is my driver?'));
    await tester.pumpAndSettle();

    expect(find.text('DRIVER'), findsOneWidget); // quiet headers
    expect(find.text('2 rows'), findsOneWidget);
    expect(find.text('AB'), findsOneWidget); // initials for the person
    expect(find.text('Berlin'), findsOneWidget); // the line after <br>
    expect(find.text('Refunded'), findsOneWidget); // a badge, no backticks
    // figures on the right: the fare ends where its header ends
    final fare = tester.getRect(find.textContaining('€12.40'));
    final head = tester.getRect(find.text('FARE'));
    expect((fare.right - head.right).abs(), lessThan(1));
    // a negative amount is red
    final negative = tester.widget<RichText>(find.byWidgetPredicate(
        (w) => w is RichText && w.text.toPlainText() == '-€3.00'));
    final colors = <Color?>[];
    void walk(InlineSpan span) {
      colors.add(span.style?.color);
      if (span is TextSpan) span.children?.forEach(walk);
    }

    walk(negative.text);
    expect(colors, contains(const Color(0xFFD92D20)));
    await finish(tester);
  });

  testWidgets('a drafted message can be edited and is sent with the confirm',
      (tester) async {
    await pump(tester, [
      [
        TextChunkEvent('I can text the rider.'),
        ConfirmationRequiredEvent(const ChangePlan(
          title: 'Send SMS to rider',
          steps: [PlanStep('Send the SMS.')],
          confirmLabel: 'Send SMS',
          message: 'Your driver is on the way.',
          messageLimit: 40,
        )),
        DoneEvent('c1'),
      ],
      [DoneEvent('c1')],
    ]);
    await tester.tap(find.text('Where is my driver?'));
    await tester.pumpAndSettle();

    expect(find.text('Message'), findsOneWidget);
    expect(find.text('26 / 40'), findsOneWidget);
    expect(
        find.text('Change the text here before you send it.'), findsOneWidget);

    // too long: cannot confirm
    // the composer is the other text field; the draft holds the message
    final draft =
        find.byWidgetPredicate((w) => w is TextField && w.maxLength == 40);
    expect(tester.widget<TextField>(draft).controller!.text,
        'Your driver is on the way.');
    await tester.enterText(draft, '');
    await tester.pump();
    FilledButton confirm() =>
        tester.widget(find.widgetWithText(FilledButton, 'Send SMS'));
    expect(confirm().onPressed, isNull);

    await tester.enterText(draft, 'Driver arrives in 3 min.');
    await tester.pump();
    expect(confirm().onPressed, isNotNull);

    await tester.tap(find.widgetWithText(FilledButton, 'Send SMS'));
    await tester.pumpAndSettle();

    expect(client.sent.last,
        'Confirmed: Send SMS to rider\n\nMessage:\nDriver arrives in 3 min.');
    expect(find.text('Sent as written above.'), findsOneWidget);
    expect(find.text('Confirmed'), findsOneWidget); // the run is over
    await finish(tester);
  });

  test('a plan reads its message and limit from the event', () {
    final plan = const ChangePlan(
        title: 't', steps: [PlanStep('a')], confirmLabel: 'c', message: 'hi');
    expect(plan.drafted, isTrue);
    expect(plan.copyWith(message: '').drafted, isTrue);
    expect(const ChangePlan(title: 't', steps: [], confirmLabel: 'c').drafted,
        isFalse);
  });

  test('an AssistantCategory reads "more"', () {
    expect(
        AssistantCategory.fromJson({'id': 'a', 'label': 'A', 'more': true})
            .more,
        isTrue);
    expect(AssistantCategory.fromJson({'id': 'a', 'label': 'A'}).more, isFalse);
  });
}
