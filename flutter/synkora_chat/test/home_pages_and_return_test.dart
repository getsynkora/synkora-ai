import 'package:drift/native.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/cache/cache_database.dart';
import 'package:synkora_chat/synkora_chat.dart';

/// What the chat does with a widget key, a user and a page list: it opens on
/// the home screen and opens a linked page itself on top of the chat. With
/// the app's route observer it also offers a way back from that page.
class _Client extends SynkoraClient {
  _Client({this.layout = 'assistant', List<List<SseEvent>>? replies})
      : replies = replies ??
            [
              [TextChunkEvent(_answer), DoneEvent('c1')]
            ],
        super(widgetKey: 'wk_test', baseUrl: 'https://example.test');

  final String layout;
  final List<List<SseEvent>> replies;

  @override
  Future<WidgetConfig> loadConfig() async => WidgetConfig.fromJson({
        'widget_id': 'w1',
        'agent_name': 'Muse',
        'theme': {'layout': layout},
        'suggestion_prompts': [
          {'title': 'How can I top up?', 'prompt': 'How can I top up?'},
        ],
      });

  // The user's last conversation, as the server has it.
  @override
  Future<WidgetChatHistory> loadHistoryBundle({
    String? userId,
    String? sessionId,
    String? conversationId,
    int limit = 50,
  }) async =>
      WidgetChatHistory(conversationId: 'old', messages: [
        ChatMessage(
            id: 'm1',
            role: MessageRole.user,
            content: 'an earlier question',
            timestamp: DateTime(2026, 1, 1, 10)),
        ChatMessage(
            id: 'm2',
            role: MessageRole.assistant,
            content: 'an earlier answer',
            timestamp: DateTime(2026, 1, 1, 10, 1)),
      ]);

  @override
  Future<List<WidgetSession>> listSessions({
    required String userId,
    int page = 1,
    int pageSize = 20,
  }) async =>
      const [];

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

const _answer = 'Tap Top-up, then enter the amount.\n\n'
    '[Open Wallet](/wallet)\n\n[Open trip](/trips/ab12)\n';

SiteRoute _tripRoute(Map<String, String> ids) =>
    SiteRoute('/trip', arguments: {'tripId': ids['id']});

const _pages = [
  SitePage(path: '/wallet', title: 'Wallet'),
  SitePage(path: '/trips/{id}', title: 'Trip', route: _tripRoute),
];

void main() {
  late SynkoraChatController controller;
  Object? tripArguments;

  // The app: named routes, as most apps have. The wallet has a sheet of its
  // own, a sheet for card details, and a way on to a screen the chat never
  // opened.
  Route<dynamic>? routes(RouteSettings settings) {
    Widget screen(BuildContext context) => switch (settings.name) {
          '/wallet' => Scaffold(
              appBar: AppBar(title: const Text('Payment')),
              body: Column(children: [
                TextButton(
                  onPressed: () => showModalBottomSheet<void>(
                      context: context,
                      builder: (_) => const SizedBox(
                          height: 200, child: Text('Top-up amount'))),
                  child: const Text('Top-up'),
                ),
                TextButton(
                  onPressed: () => showModalBottomSheet<void>(
                      context: context,
                      routeSettings: const RouteSettings(name: 'card_entry'),
                      builder: (_) => const SizedBox(
                          height: 200, child: Text('Card number'))),
                  child: const Text('Add card'),
                ),
                TextButton(
                  onPressed: () => Navigator.of(context).pushNamed('/scanner'),
                  child: const Text('Scan'),
                ),
              ]),
            ),
          '/trip' => Scaffold(appBar: AppBar(title: const Text('Trip'))),
          '/scanner' => Scaffold(appBar: AppBar(title: const Text('Scanner'))),
          _ => const SizedBox(),
        };
    if (settings.name == '/trip') tripArguments = settings.arguments;
    if (!const {'/wallet', '/trip', '/scanner'}.contains(settings.name)) {
      return null;
    }
    return MaterialPageRoute<void>(settings: settings, builder: screen);
  }

  // The observer the app gives its navigator and the chat.
  late SynkoraChatRouteObserver chatRoutes;

  Future<void> open(
    WidgetTester tester, {
    _Client? client,
    bool? startWithNewChat,
    List<SitePage> pages = _pages,
    bool returnButton = true,
    bool observerInNavigator = true,
    Set<String> hideOnRoutes = const {},
    TransitionBuilder? builder,
  }) async {
    chatRoutes = SynkoraChatRouteObserver();
    await tester.binding.setSurfaceSize(const Size(400, 860));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    tripArguments = null;
    controller = SynkoraChatController(
        client: client ?? _Client(),
        user: const WidgetUser(id: 'u1', name: 'Alex Rider'),
        startWithNewChat: startWithNewChat,
        cacheDatabase: CacheDatabase(NativeDatabase.memory()));
    await tester.pumpWidget(MaterialApp(
      onGenerateRoute: routes,
      navigatorObservers: [if (observerInNavigator) chatRoutes],
      builder: builder,
      home: SynkoraChatWidget(
          controller: controller,
          widgetKey: 'wk_test',
          baseUrl: 'https://example.test',
          pages: pages,
          returnButton: returnButton
              ? SynkoraChatReturn(
                  observer: chatRoutes, hideOnRoutes: hideOnRoutes)
              : null),
    ));
    await tester.pumpAndSettle();
  }

  Future<void> ask(WidgetTester tester) async {
    await tester.tap(find.text('How can I top up?'));
    await tester.pumpAndSettle();
  }

  Future<void> finish(WidgetTester tester) async {
    await tester.pumpWidget(const SizedBox());
    controller.dispose();
  }

  final home = find.byKey(const ValueKey('snkr-home'));
  final button = find.byKey(const ValueKey('snkr-return'));

  group('opening', () {
    testWidgets('the assistant opens on its home screen, not the last chat',
        (tester) async {
      await open(tester);

      expect(home, findsOneWidget);
      expect(find.text('Welcome back, Alex 👋'), findsOneWidget);
      expect(find.text('an earlier answer'), findsNothing);
      await finish(tester);
    });

    testWidgets('startWithNewChat: false brings the last chat back',
        (tester) async {
      await open(tester, startWithNewChat: false);

      expect(home, findsNothing);
      expect(find.textContaining('an earlier answer'), findsOneWidget);
      await finish(tester);
    });

    testWidgets('the classic layout still opens on the last chat',
        (tester) async {
      await open(tester, client: _Client(layout: 'classic'));

      expect(home, findsNothing);
      expect(controller.messages.map((m) => m.content),
          ['an earlier question', 'an earlier answer']);
      await finish(tester);
    });

    testWidgets('a message the app sends in opens its own conversation',
        (tester) async {
      await open(tester);
      await controller.triggerMessage('I want a refund for my last trip');
      await tester.pumpAndSettle();

      expect(controller.messages.first.content,
          'I want a refund for my last trip');
      expect(find.text('an earlier answer'), findsNothing);
      await finish(tester);
    });
  });

  group('a link in an answer', () {
    testWidgets('opens the page on top of the chat; Back returns to it',
        (tester) async {
      await open(tester);
      await ask(tester);

      await tester.tap(find.text('Open Wallet'));
      await tester.pumpAndSettle();
      expect(find.text('Payment'), findsOneWidget);

      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(find.text('Payment'), findsNothing);
      expect(find.textContaining('Tap Top-up, then enter the amount.'),
          findsOneWidget);
      await finish(tester);
    });

    testWidgets('a page can name its own route and what to hand it',
        (tester) async {
      await open(tester);
      await ask(tester);

      await tester.tap(find.text('Open trip'));
      await tester.pumpAndSettle();
      expect(find.text('Trip'), findsOneWidget);
      expect(tripArguments, {'tripId': 'ab12'});
      await finish(tester);
    });

    testWidgets('a page the app has no route for opens nothing',
        (tester) async {
      await open(tester, pages: const [
        SitePage(path: '/wallet', title: 'Wallet'),
        SitePage(path: '/trips/{id}', title: 'Trip'),
      ]);
      await ask(tester);

      // no route is named /trips/ab12
      await tester.tap(find.text('Open trip'));
      await tester.pumpAndSettle();
      expect(tester.takeException(), isNull);
      expect(find.textContaining('Tap Top-up'), findsOneWidget);
      expect(button, findsNothing);
      await finish(tester);
    });

    test('by default a page opens the route named like the link', () {
      const trip = SitePage(path: '/trips/{id}', title: 'Trip');
      final route = trip.routeFor('/trips/ab12?from=chat');
      expect(route.name, '/trips/ab12');
      expect(route.arguments, {'id': 'ab12'});
      expect(
          const SitePage(path: '/wallet', title: 'Wallet')
              .routeFor('/wallet')
              .arguments,
          isNull);
    });
  });

  group('the way back', () {
    Future<void> toWallet(WidgetTester tester) async {
      await ask(tester);
      expect(button, findsNothing, reason: 'in the chat, nothing opened yet');
      await tester.tap(find.text('Open Wallet'));
      await tester.pumpAndSettle();
    }

    testWidgets('is shown by the chat on the page it opened', (tester) async {
      await open(tester);
      await toWallet(tester);
      expect(button, findsOneWidget);

      // it opens the same conversation over the page
      await tester.tap(button);
      await tester.pumpAndSettle();
      expect(find.textContaining('Tap Top-up, then enter the amount.'),
          findsWidgets);
      expect(find.text('Payment'), findsOneWidget);
      expect(button, findsNothing, reason: 'not over the open chat');

      // a link there to the page already in front only closes the sheet
      await tester.tap(find.text('Open Wallet').last);
      await tester.pumpAndSettle();
      expect(find.text('Payment'), findsOneWidget);
      expect(button, findsOneWidget);
      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(find.text('Payment'), findsNothing,
          reason: 'no second wallet was opened');
      await finish(tester);
    });

    testWidgets('sits above a sheet of the page', (tester) async {
      await open(tester);
      await toWallet(tester);
      await tester.tap(find.text('Top-up'));
      await tester.pumpAndSettle();

      expect(find.text('Top-up amount'), findsOneWidget);
      expect(button, findsOneWidget);
      expect(tester.getRect(button).bottom, lessThanOrEqualTo(860 - 16),
          reason: 'on screen');
      await tester.tap(button);
      await tester.pumpAndSettle();
      expect(find.textContaining('Tap Top-up, then enter the amount.'),
          findsWidgets);
      await finish(tester);
    });

    testWidgets('stays off a route the app names', (tester) async {
      await open(tester, hideOnRoutes: const {'card_entry'});
      await toWallet(tester);
      await tester.tap(find.text('Add card'));
      await tester.pumpAndSettle();

      expect(find.text('Card number'), findsOneWidget);
      expect(button, findsNothing);

      // and is back once the card sheet closes
      await tester.tapAt(const Offset(200, 100));
      await tester.pumpAndSettle();
      expect(find.text('Card number'), findsNothing);
      expect(button, findsOneWidget);
      await finish(tester);
    });

    testWidgets('stays off a screen the user moved on to', (tester) async {
      await open(tester);
      await toWallet(tester);
      await tester.tap(find.text('Scan'));
      await tester.pumpAndSettle();

      expect(find.text('Scanner'), findsOneWidget);
      expect(button, findsNothing);

      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(button, findsOneWidget, reason: 'back on the wallet');
      await finish(tester);
    });

    testWidgets('is gone once the user is back in the chat', (tester) async {
      await open(tester);
      await toWallet(tester);
      await tester.pageBack();
      await tester.pumpAndSettle();

      expect(button, findsNothing);
      expect(controller.awaitsReturn, isFalse);
      await finish(tester);
    });

    testWidgets('is not there without a SynkoraChatReturn', (tester) async {
      await open(tester, returnButton: false);
      await toWallet(tester);

      expect(find.text('Payment'), findsOneWidget, reason: 'the page opens');
      expect(button, findsNothing);
      await finish(tester);
    });

    testWidgets('is not there when the navigator lacks the observer',
        (tester) async {
      await open(tester, observerInNavigator: false);
      await toWallet(tester);

      expect(tester.takeException(), isNull);
      expect(find.text('Payment'), findsOneWidget, reason: 'the page opens');
      expect(button, findsNothing);
      await finish(tester);
    });

    testWidgets('is not doubled when the app places its own', (tester) async {
      late SynkoraChatController placedFor;
      await open(
        tester,
        builder: (context, child) => Stack(children: [
          child!,
          Builder(builder: (_) {
            placedFor = controller;
            return SynkoraChatReturnButton(
                controller: controller, onTap: () {});
          }),
        ]),
      );
      await toWallet(tester);

      expect(placedFor, same(controller));
      expect(button, findsOneWidget);
      await finish(tester);
    });

    testWidgets('also works when the app opens the page itself',
        (tester) async {
      final nav = GlobalKey<NavigatorState>();
      final chatRoutes = SynkoraChatRouteObserver();
      await tester.binding.setSurfaceSize(const Size(400, 860));
      addTearDown(() => tester.binding.setSurfaceSize(null));
      controller = SynkoraChatController(
          client: _Client(),
          user: const WidgetUser(id: 'u1'),
          cacheDatabase: CacheDatabase(NativeDatabase.memory()));
      await tester.pumpWidget(MaterialApp(
        navigatorKey: nav,
        navigatorObservers: [chatRoutes],
        onGenerateRoute: routes,
        home: SynkoraChatWidget(
            controller: controller,
            widgetKey: 'wk_test',
            baseUrl: 'https://example.test',
            pages: _pages,
            returnButton: SynkoraChatReturn(observer: chatRoutes),
            // a route without a name, pushed a moment later
            onLinkTap: (_) => Future<void>.delayed(
                const Duration(milliseconds: 50),
                () => nav.currentState!.push(MaterialPageRoute<void>(
                    builder: (_) => const Scaffold(body: Text('Payment')))))),
      ));
      await tester.pumpAndSettle();
      await toWallet(tester);
      await tester.pumpAndSettle(const Duration(milliseconds: 100));

      expect(find.text('Payment'), findsOneWidget);
      expect(button, findsOneWidget);
      await finish(tester);
    });

    testWidgets('is never shown by an app that closes the chat for the page',
        (tester) async {
      final nav = GlobalKey<NavigatorState>();
      final chatRoutes = SynkoraChatRouteObserver();
      await tester.binding.setSurfaceSize(const Size(400, 860));
      addTearDown(() => tester.binding.setSurfaceSize(null));
      controller = SynkoraChatController(
          client: _Client(),
          user: const WidgetUser(id: 'u1'),
          cacheDatabase: CacheDatabase(NativeDatabase.memory()));
      Widget chat(BuildContext _) => SynkoraChatWidget(
          controller: controller,
          widgetKey: 'wk_test',
          baseUrl: 'https://example.test',
          pages: _pages,
          returnButton: SynkoraChatReturn(observer: chatRoutes),
          onLinkTap: (href) {
            nav.currentState!.pop();
            nav.currentState!.pushNamed(href);
          });
      await tester.pumpWidget(MaterialApp(
        navigatorKey: nav,
        navigatorObservers: [chatRoutes],
        onGenerateRoute: routes,
        home: const Scaffold(body: Text('Map')),
      ));
      nav.currentState!.push(MaterialPageRoute<void>(builder: chat));
      await tester.pumpAndSettle();
      await ask(tester);

      await tester.tap(find.text('Open Wallet'));
      // every frame of the two transitions
      for (var i = 0; i < 40; i++) {
        await tester.pump(const Duration(milliseconds: 16));
        expect(button, findsNothing);
      }
      await tester.pumpAndSettle();
      expect(find.text('Payment'), findsOneWidget);
      expect(button, findsNothing);
      await finish(tester);
    });
  });
}
