import 'package:drift/native.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/cache/cache_database.dart';
import 'package:synkora_chat/synkora_chat.dart';

/// The way back to the chat from a screen an answer opened: an app with a chat
/// screen, a wallet screen the answer links to, and the button above both.
class _Client extends SynkoraClient {
  _Client(this.replies)
      : super(widgetKey: 'wk_test', baseUrl: 'https://example.test');

  final List<List<SseEvent>> replies;
  int configLoads = 0;

  @override
  Future<WidgetConfig> loadConfig() async {
    configLoads++;
    return WidgetConfig.fromJson({
      'widget_id': 'w1',
      'agent_name': 'Muse',
      'theme': {
        'layout': 'assistant',
        'categories': [
          {'id': 'pay', 'label': 'Payments'},
        ],
      },
      'suggestion_prompts': [
        {
          'title': 'How can I top up?',
          'prompt': 'How can I top up?',
          'category': 'pay'
        },
      ],
    });
  }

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
  }) =>
      Stream.fromIterable(
          replies.isEmpty ? [DoneEvent('c1')] : replies.removeAt(0));
}

const _pages = [SitePage(path: '/wallet', title: 'Wallet')];
const _answer =
    'Tap Top-up, then enter the amount.\n\n[Open Wallet](/wallet)\n';

void main() {
  late SynkoraChatController controller;
  late _Client client;
  final nav = GlobalKey<NavigatorState>();
  // Screens of the app where the button must never show.
  final allowed = ValueNotifier(true);

  void openChatSheet() => showSynkoraChatSheet(nav.currentContext!,
      controller: controller,
      widgetKey: 'wk_test',
      baseUrl: 'https://example.test',
      pages: _pages,
      onLinkTap: (_) {});

  Widget wallet(BuildContext context) => Scaffold(
        appBar: AppBar(title: const Text('Payment')),
        body: Center(
          child: TextButton(
            onPressed: () => showModalBottomSheet<void>(
                context: context,
                builder: (_) =>
                    const SizedBox(height: 200, child: Text('Top-up amount'))),
            child: const Text('Top-up'),
          ),
        ),
      );

  /// Opens the app on its chat, asks, and gets the answer with "Open Wallet".
  Future<void> ask(WidgetTester tester) async {
    await tester.binding.setSurfaceSize(const Size(400, 860));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    allowed.value = true;
    client = _Client([
      [TextChunkEvent(_answer), DoneEvent('c1')]
    ]);
    controller = SynkoraChatController(
        client: client,
        user: const WidgetUser(id: 'u1'),
        cacheDatabase: CacheDatabase(NativeDatabase.memory()));
    await tester.pumpWidget(MaterialApp(
      navigatorKey: nav,
      builder: (context, child) => Stack(children: [
        child!,
        ValueListenableBuilder(
          valueListenable: allowed,
          builder: (_, ok, __) => SynkoraChatReturnButton(
              controller: controller, allowed: ok, onTap: openChatSheet),
        ),
      ]),
      home: SynkoraChatWidget(
          showHome: false,
          controller: controller,
          widgetKey: 'wk_test',
          baseUrl: 'https://example.test',
          pages: _pages,
          onLinkTap: (_) =>
              nav.currentState!.push(MaterialPageRoute<void>(builder: wallet))),
    ));
    await tester.pumpAndSettle();
    await tester.tap(find.text('How can I top up?'));
    await tester.pumpAndSettle();
  }

  Future<void> finish(WidgetTester tester) async {
    await tester.pumpWidget(const SizedBox());
    controller.dispose();
  }

  final button = find.byKey(const ValueKey('snkr-return'));

  testWidgets('shows only after an answer sent the user to a screen',
      (tester) async {
    await ask(tester);
    expect(button, findsNothing, reason: 'in the chat, nothing was opened yet');

    await tester.tap(find.text('Open Wallet'));
    await tester.pumpAndSettle();
    expect(find.text('Payment'), findsOneWidget);
    expect(button, findsOneWidget);
    await finish(tester);
  });

  testWidgets('stays off a screen the app excludes', (tester) async {
    await ask(tester);
    await tester.tap(find.text('Open Wallet'));
    await tester.pumpAndSettle();

    allowed.value = false;
    await tester.pumpAndSettle();
    expect(button, findsNothing);

    allowed.value = true;
    await tester.pumpAndSettle();
    expect(button, findsOneWidget);
    await finish(tester);
  });

  testWidgets('opens the same conversation over the screen, and comes back',
      (tester) async {
    await ask(tester);
    await tester.tap(find.text('Open Wallet'));
    await tester.pumpAndSettle();
    final loads = client.configLoads;

    await tester.tap(button);
    await tester.pumpAndSettle();
    expect(find.textContaining('Tap Top-up, then enter the amount.'),
        findsWidgets);
    expect(find.text('Payment'), findsOneWidget,
        reason: 'the screen stays underneath');
    expect(button, findsNothing, reason: 'not over the open chat');
    expect(client.configLoads, loads, reason: 'the chat is not loaded again');

    // closing it does not ask how the chat went, and the button is back
    await tester.tap(find.byTooltip('Close').last);
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('snkr-survey-5')), findsNothing);
    expect(find.text('Payment'), findsOneWidget);
    expect(button, findsOneWidget);
    await finish(tester);
  });

  testWidgets('goes over a sheet the screen has open and leaves it there',
      (tester) async {
    await ask(tester);
    await tester.tap(find.text('Open Wallet'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Top-up'));
    await tester.pumpAndSettle();
    expect(find.text('Top-up amount'), findsOneWidget);
    expect(button, findsOneWidget, reason: 'above the screen\'s own sheet');

    await tester.tap(button);
    await tester.pumpAndSettle();
    expect(find.textContaining('Tap Top-up, then enter the amount.'),
        findsWidgets);

    await tester.tap(find.byTooltip('Close').last);
    await tester.pumpAndSettle();
    expect(find.text('Top-up amount'), findsOneWidget);
    expect(button, findsOneWidget);
    await finish(tester);
  });

  testWidgets('is gone once the user is back in the chat', (tester) async {
    await ask(tester);
    await tester.tap(find.text('Open Wallet'));
    await tester.pumpAndSettle();
    expect(button, findsOneWidget);

    nav.currentState!.pop();
    await tester.pumpAndSettle();
    expect(find.text('Open Wallet'), findsOneWidget);
    expect(button, findsNothing);
    expect(controller.awaitsReturn, isFalse);
    await finish(tester);
  });

  testWidgets('is gone when the time is up or a new chat starts',
      (tester) async {
    await ask(tester);
    controller.returnExpiry = const Duration(minutes: 10);
    await tester.tap(find.text('Open Wallet'));
    await tester.pumpAndSettle();
    await tester.pump(const Duration(minutes: 9));
    expect(button, findsOneWidget);
    await tester.pump(const Duration(minutes: 2));
    expect(button, findsNothing);

    controller.markSentToScreen();
    await tester.pump();
    expect(button, findsOneWidget);
    await controller.startNewSession();
    await tester.pumpAndSettle();
    expect(button, findsNothing);
    await finish(tester);
  });

  testWidgets('a chat opening later does not disturb the waiting button',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(400, 860));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    client = _Client([]);
    controller = SynkoraChatController(
        client: client,
        user: const WidgetUser(id: 'u1'),
        cacheDatabase: CacheDatabase(NativeDatabase.memory()));
    await tester.pumpWidget(MaterialApp(
      navigatorKey: nav,
      builder: (context, child) => Stack(children: [
        child!,
        SynkoraChatReturnButton(controller: controller, onTap: openChatSheet),
      ]),
      home: const Scaffold(body: Text('Map')),
    ));
    // the app's first screen is up; the chat opens as a screen of its own
    nav.currentState!.push(MaterialPageRoute<void>(
        builder: (_) => SynkoraChatWidget(
            showHome: false,
            controller: controller,
            widgetKey: 'wk_test',
            baseUrl: 'https://example.test',
            pages: _pages)));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    expect(find.text('How can I top up?'), findsOneWidget);
    expect(button, findsNothing, reason: 'the chat sent the user nowhere');
    await finish(tester);
  });

  testWidgets('can be dragged to the other side', (tester) async {
    await ask(tester);
    await tester.tap(find.text('Open Wallet'));
    await tester.pumpAndSettle();
    expect(tester.getCenter(button).dx, greaterThan(200));

    await tester.drag(button, const Offset(-250, -300));
    await tester.pumpAndSettle();
    expect(tester.getCenter(button).dx, lessThan(200));
    expect(tester.getCenter(button).dy, lessThan(560));
    await finish(tester);
  });
}
