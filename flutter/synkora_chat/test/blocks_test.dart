import 'package:drift/native.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/cache/cache_database.dart';
import 'package:synkora_chat/synkora_chat.dart';

import 'blocks_fixture.dart';

// The rich parts of an answer: what the server may send, what reaches the
// controller, and how each part is drawn.

T _only<T extends ChatBlock>(Map<String, dynamic> json) =>
    ChatBlock.listFromJson([json]).single as T;

class _ScriptedClient extends SynkoraClient {
  _ScriptedClient(this.replies, {this.history = const []})
      : super(widgetKey: 'wk_test', baseUrl: 'https://example.test');

  final List<List<SseEvent>> replies;
  final List<ChatMessage> history;

  @override
  Future<WidgetConfig> loadConfig() async => WidgetConfig.fromJson({
        'widget_id': 'w1',
        'agent_name': 'Muse',
        'theme': {'layout': 'assistant'},
        'suggestion_prompts': [],
      });

  @override
  Future<WidgetChatHistory> loadHistoryBundle({
    String? userId,
    String? sessionId,
    String? conversationId,
    int limit = 50,
  }) async =>
      WidgetChatHistory(
          conversationId: history.isEmpty ? null : 'c1', messages: history);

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
      Stream.fromIterable(replies.removeAt(0));
}

void main() {
  group('what the server may send', () {
    test('every kind of block is read', () {
      final blocks = ChatBlock.listFromJson(everyBlock);
      expect(blocks.map((b) => b.runtimeType), [
        ChatCardBlock,
        ChatCarouselBlock,
        ChatMapBlock,
        ChatDetailsBlock,
        ChatProgressBlock,
        ChatSummaryBlock,
        ChatChoicesBlock,
      ]);

      final card = blocks[0] as ChatCardBlock;
      expect(card.title, 'Trip #455654');
      expect(card.value, r'$15');
      expect(card.imageUrl, 'https://cdn.example.test/scooter.png');
      expect(card.highlight, isTrue);
      expect(card.beforeText, isTrue);

      final carousel = blocks[1] as ChatCarouselBlock;
      expect(carousel.title, 'Your recent trips');
      expect(carousel.beforeText, isFalse);
      expect(carousel.items, hasLength(2));
      expect(carousel.items[0].badge, '15 min');
      expect(carousel.items[0].map!.route, hasLength(3));
      expect(carousel.items[0].action!.reply, 'Trip #455654');
      expect(carousel.items[1].map, isNull);
      expect(carousel.items[1].action!.reply, isNull);

      final map = blocks[2] as ChatMapBlock;
      expect(map.route.first.lat, 52.52);
      expect(map.markers.map((m) => m.kind),
          [ChatMapMarkerKind.start, ChatMapMarkerKind.end]);
      expect(map.markers.last.label, 'Locked · 8:55pm');

      final details = blocks[3] as ChatDetailsBlock;
      expect(details.map, isNotNull);
      expect(details.rows.map((r) => r.tone), [
        ChatBlockTone.normal,
        ChatBlockTone.normal,
        ChatBlockTone.warning,
      ]);
      expect(details.link!.href, '/receipts/455654');

      final progress = blocks[4] as ChatProgressBlock;
      expect(progress.id, 'review');
      expect(progress.doneCount, 2);
      expect(progress.position, 3);
      expect(progress.allDone, isFalse);
      expect(progress.doneLabel, 'Review complete');

      final summary = blocks[5] as ChatSummaryBlock;
      expect(summary.rows.first.oldValue, r'$15.00');
      expect(summary.rows.first.noteTone, ChatBlockTone.positive);
      expect(summary.total!.value, r'$5.00');

      final choices = blocks[6] as ChatChoicesBlock;
      expect(choices.items.map((c) => c.action), [
        ChatChoiceAction.photo,
        ChatChoiceAction.upload,
        ChatChoiceAction.reply,
      ]);
      // what the user says is the label unless the server gives other words
      expect(choices.items[0].reply, 'Take photo');
      expect(choices.items[2].reply, 'I have no photo');
    });

    test('what is not a list of blocks gives none', () {
      expect(ChatBlock.listFromJson(null), isEmpty);
      expect(ChatBlock.listFromJson('carousel'), isEmpty);
      expect(ChatBlock.listFromJson({'type': 'card', 'title': 'x'}), isEmpty);
      expect(ChatBlock.listFromJson(const []), isEmpty);
    });

    test('unknown and broken blocks are skipped, the rest stays', () {
      final blocks = ChatBlock.listFromJson([
        {'type': 'hologram', 'title': 'from a newer server'},
        'text',
        42,
        null,
        {'title': 'no type'},
        {'type': 'card'}, // no title
        {'type': 'card', 'title': '   '},
        {'type': 'card', 'title': 7},
        {'type': 'carousel', 'title': 'Empty', 'items': []},
        {'type': 'carousel', 'items': 'none'},
        {'type': 'map', 'route': []},
        {'type': 'details', 'rows': []},
        {'type': 'progress', 'title': 'No steps', 'steps': []},
        {
          'type': 'progress',
          'steps': [
            {'label': 'No title'}
          ]
        },
        {
          'type': 'summary',
          'rows': [
            {'label': 'No value'}
          ]
        },
        {
          'type': 'choices',
          'items': [
            {'icon': 'star'}
          ]
        },
        {'type': 'card', 'title': 'Kept'},
      ]);
      expect(blocks, hasLength(1));
      expect((blocks.single as ChatCardBlock).title, 'Kept');
    });

    test('a wrong part of a block is dropped, not the block', () {
      final carousel = _only<ChatCarouselBlock>({
        'type': 'carousel',
        'items': [
          {
            'title': 'Good',
            'map': 'here',
            'action': {'reply': 'no label'}
          },
          {'subtitle': 'no title'},
          'text',
        ],
      });
      expect(carousel.items, hasLength(1));
      expect(carousel.items.single.map, isNull);
      expect(carousel.items.single.action, isNull);

      final details = _only<ChatDetailsBlock>({
        'type': 'details',
        'rows': [
          {'label': 'Started', 'value': 845, 'tone': 'loud'},
          {'value': 'no label'},
        ],
        // a link that only says something is not a link
        'link': {'label': 'More', 'reply': 'Tell me more'},
      });
      expect(details.rows.single.value, '845');
      expect(details.rows.single.tone, ChatBlockTone.normal);
      expect(details.link, isNull);

      final progress = _only<ChatProgressBlock>({
        'type': 'progress',
        'title': 'Checking',
        'steps': [
          {'label': 'One', 'state': 'finished'},
        ],
      });
      expect(progress.steps.single.state, ChatProgressState.pending);
    });

    test('pictures load over https only', () {
      String? image(String url) =>
          _only<ChatCardBlock>({'type': 'card', 'title': 'x', 'image_url': url})
              .imageUrl;
      expect(image('https://cdn.example.test/a.png'), isNotNull);
      expect(image('http://cdn.example.test/a.png'), isNull);
      expect(image('//cdn.example.test/a.png'), isNull);
      expect(image('/a.png'), isNull);
      expect(image('data:image/png;base64,AAAA'), isNull);
      expect(image('javascript:alert(1)'), isNull);
      expect(image('file:///etc/passwd'), isNull);
      expect(image('https:///a.png'), isNull);
      expect(image('https://cdn.example.test/${'a' * 3000}'), isNull);
    });

    test('places off the map are left out', () {
      final map = _only<ChatMapBlock>({
        'type': 'map',
        'route': [
          [52.52, 13.40],
          [91, 13.40],
          [52.52, 181],
          ['52.52', 13.40],
          [double.nan, 13.40],
          [52.52],
          [52.53, 13.41],
        ],
        'markers': [
          {'lat': 52.52, 'lng': 13.40},
          {'lat': -100, 'lng': 13.40},
          {'lng': 13.40},
        ],
      });
      expect(map.route, hasLength(2));
      expect(map.markers, hasLength(1));
      expect(map.markers.single.kind, ChatMapMarkerKind.point);

      // one point is no line; with a marker the block still stands
      final pin = _only<ChatMapBlock>({
        'type': 'map',
        'route': [
          [52.52, 13.40]
        ],
        'markers': [
          {'lat': 52.52, 'lng': 13.40, 'label': 'Here'}
        ],
      });
      expect(pin.route, isEmpty);
      expect(pin.markers.single.label, 'Here');
    });

    test('too much is cut down', () {
      expect(
          ChatBlock.listFromJson([
            for (var i = 0; i < 40; i++) {'type': 'card', 'title': 'Card $i'}
          ]),
          hasLength(kChatBlocksPerAnswer));

      final carousel = _only<ChatCarouselBlock>({
        'type': 'carousel',
        'items': [
          for (var i = 0; i < 40; i++) {'title': 'Item $i'}
        ],
      });
      expect(carousel.items, hasLength(10));

      final choices = _only<ChatChoicesBlock>({
        'type': 'choices',
        'items': [
          for (var i = 0; i < 40; i++) {'label': 'Choice $i'}
        ],
      });
      expect(choices.items, hasLength(8));

      final card = _only<ChatCardBlock>({
        'type': 'card',
        'title': 'T' * 5000,
        'subtitle': 'é' * 5000,
        'value': '9' * 5000,
        'icon': 'i' * 500,
      });
      expect(card.title, hasLength(120));
      expect(card.subtitle!.runes, hasLength(240));
      expect(card.value, hasLength(40));
      expect(card.icon, isNull);

      final map = _only<ChatMapBlock>({
        'type': 'map',
        'route': [
          for (var i = 0; i < 5000; i++) [52 + i / 100000, 13.4]
        ],
        'markers': [
          for (var i = 0; i < 50; i++) {'lat': 52.0, 'lng': 13.4}
        ],
      });
      expect(map.route, hasLength(400));
      // still from its first point to its last
      expect(map.route.first.lat, 52);
      expect(map.route.last.lat, closeTo(52.04999, 1e-9));
      expect(map.markers, hasLength(10));
    });

    test('a later block with the same id takes the first one\'s place', () {
      ChatProgressBlock progress(String state) => _only({
            'type': 'progress',
            'id': 'review',
            'title': 'Reviewing',
            'steps': [
              {'label': 'Check', 'state': state}
            ],
          });
      final card = _only<ChatCardBlock>({'type': 'card', 'title': 'Trip'});
      final first = ChatBlock.merge(const [], [card, progress('running')]);
      final second = ChatBlock.merge(first, [
        progress('done'),
        _only({'type': 'card', 'title': 'Next'})
      ]);
      expect(second.map((b) => b.runtimeType),
          [ChatCardBlock, ChatProgressBlock, ChatCardBlock]);
      expect((second[1] as ChatProgressBlock).allDone, isTrue);
      // blocks without an id never replace one another
      expect((second[0] as ChatCardBlock).title, 'Trip');
      expect((second[2] as ChatCardBlock).title, 'Next');
    });
  });

  group('in the controller', () {
    Future<SynkoraChatController> start(List<List<SseEvent>> replies,
        {List<ChatMessage> history = const []}) async {
      final controller = SynkoraChatController(
          client: _ScriptedClient(replies, history: history),
          cacheDatabase: CacheDatabase(NativeDatabase.memory()));
      addTearDown(controller.dispose);
      await controller.init();
      return controller;
    }

    ChatBlock progress(String state) => _only({
          'type': 'progress',
          'id': 'review',
          'title': 'Reviewing',
          'steps': [
            {'label': 'Check', 'state': state}
          ],
        });

    test('blocks stay with the answer they came with', () async {
      final controller = await start([
        [
          TextChunkEvent('Checking.'),
          BlocksEvent([progress('running')]),
          BlocksEvent([
            progress('done'),
            _only<ChatCardBlock>({'type': 'card', 'title': 'Trip'})
          ]),
          DoneEvent('c1', messageId: 'm2'),
        ],
        [TextChunkEvent('Anything else?'), DoneEvent('c1', messageId: 'm4')],
      ]);

      await controller.send('Refund');
      final first = controller.messages.last;
      expect(first.isStreaming, isFalse);
      final blocks = controller.blocksFor(first.id);
      expect(
          blocks.map((b) => b.runtimeType), [ChatProgressBlock, ChatCardBlock]);
      expect((blocks.first as ChatProgressBlock).allDone, isTrue);

      await controller.send('Thanks');
      expect(controller.blocksFor(controller.messages.last.id), isEmpty);
      expect(controller.blocksFor(first.id), hasLength(2));
      expect(controller.blocksFor('no such message'), isEmpty);
    });

    test('an answer with blocks tells its listeners', () async {
      final controller = await start([
        [
          BlocksEvent([progress('running')]),
          DoneEvent('c1')
        ],
      ]);
      final seen = <int>[];
      controller.addListener(() {
        final messages = controller.messages;
        if (messages.isNotEmpty) {
          seen.add(controller.blocksFor(messages.last.id).length);
        }
      });
      await controller.send('Refund');
      expect(seen, contains(1));
    });

    test('a conversation loaded from the server has its saved blocks',
        () async {
      final controller = await start(const [], history: [
        ChatMessage(
            id: 'm1',
            role: MessageRole.user,
            content: 'Refund',
            timestamp: DateTime(2026),
            serverId: 'm1'),
        ChatMessage(
            id: 'm2',
            role: MessageRole.assistant,
            content: 'Done.',
            timestamp: DateTime(2026),
            serverId: 'm2',
            blocks: [progress('done')]),
      ]);
      await controller.resumeSession('c1');
      expect(controller.messages, hasLength(2));
      expect(controller.blocksFor('m1'), isEmpty);
      expect(controller.blocksFor('m2'), hasLength(1));
    });
  });

  group('on screen', () {
    final asked = <String>[];
    final opened = <String>[];
    final attached = <String>[];

    setUp(() {
      asked.clear();
      opened.clear();
      attached.clear();
    });

    Future<void> show(
      WidgetTester tester,
      List<Map<String, dynamic>> blocks, {
      bool busy = false,
      bool links = true,
      bool attach = true,
      SynkoraChatMapBuilder? mapBuilder,
      Set<String> pagePaths = const {},
      Size size = const Size(390, 1600),
      TextDirection direction = TextDirection.ltr,
    }) async {
      tester.view.physicalSize = size;
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);
      await tester.pumpWidget(MaterialApp(
        home: Directionality(
          textDirection: direction,
          child: Scaffold(
            body: SingleChildScrollView(
              padding: const EdgeInsets.all(16),
              child: SynkoraChatBlocksView(
                blocks: ChatBlock.listFromJson(blocks),
                busy: busy,
                onAsk: asked.add,
                onLinkTap: links ? opened.add : null,
                onAttach: attach ? attached.add : null,
                mapBuilder: mapBuilder,
                pagePaths: pagePaths,
              ),
            ),
          ),
        ),
      ));
      await tester.pump();
    }

    Map<String, dynamic> block(String type) =>
        everyBlock.firstWhere((b) => b['type'] == type);

    testWidgets('no blocks take no room', (tester) async {
      await show(tester, const []);
      expect(tester.getSize(find.byType(SynkoraChatBlocksView)).height, 0);
    });

    testWidgets('a card shows its title, second line and value',
        (tester) async {
      await show(tester, [block('card')]);
      expect(find.text('Trip #455654'), findsOneWidget);
      expect(find.text('Apr 20, 2025 · 8:45pm'), findsOneWidget);
      expect(find.text(r'$15'), findsOneWidget);
      expect(tester.takeException(), isNull);
    });

    testWidgets('a carousel swipes from card to card and says the pick',
        (tester) async {
      await show(tester, [block('carousel')]);
      expect(find.text('Your recent trips'), findsOneWidget);
      expect(find.text('15 min'), findsOneWidget);
      expect(find.bySemanticsLabel('1 of 2'), findsOneWidget);

      await tester.tap(find.text('Select this trip').first);
      expect(asked, ['Trip #455654']);

      await tester.fling(find.byKey(const ValueKey('snkr-block-carousel')),
          const Offset(-300, 0), 1200);
      await tester.pumpAndSettle();
      expect(find.bySemanticsLabel('2 of 2'), findsOneWidget);

      // a button without words of its own says the card's title
      await tester.tap(find.text('Select this trip').last);
      expect(asked, ['Trip #455654', 'Trip #455612']);
    });

    testWidgets('a single card fills the width and has no dots',
        (tester) async {
      final one = {
        ...block('carousel'),
        'items': [(block('carousel')['items'] as List).first],
      };
      await show(tester, [one]);
      expect(find.byKey(const ValueKey('snkr-block-dots')), findsNothing);
      expect(
          tester
              .getSize(find.byKey(const ValueKey('snkr-block-carousel')))
              .width,
          390 - 32);
    });

    testWidgets('a carousel button can open a page instead', (tester) async {
      Map<String, dynamic> withHref(String href) => {
            'type': 'carousel',
            'items': [
              {
                'title': 'Receipt',
                'action': {'label': 'Open receipt', 'href': href},
              },
            ],
          };
      await show(tester, [withHref('/receipts/1')]);
      await tester.tap(find.text('Open receipt'));
      expect(opened, ['/receipts/1']);
      expect(asked, isEmpty);

      // nobody to open it, a page the app does not have, a link that is none
      await show(tester, [withHref('/receipts/1')], links: false);
      expect(find.text('Open receipt'), findsNothing);
      await show(tester, [withHref('/receipts/1')], pagePaths: {'/wallet'});
      expect(find.text('Open receipt'), findsNothing);
      await show(tester, [withHref('javascript:alert(1)')]);
      expect(find.text('Open receipt'), findsNothing);
      expect(find.text('Receipt'), findsOneWidget);
    });

    testWidgets('the map is drawn as a route with its labels', (tester) async {
      await show(tester, [block('map')]);
      expect(find.byKey(const ValueKey('snkr-block-route')), findsOneWidget);
      expect(find.text('Start · 8:45pm'), findsOneWidget);
      expect(find.text('Locked · 8:55pm'), findsOneWidget);
      // labels stay inside the map
      final box =
          tester.getRect(find.byKey(const ValueKey('snkr-block-route')));
      for (final label in ['Start · 8:45pm', 'Locked · 8:55pm']) {
        final rect = tester.getRect(find.text(label));
        expect(box.contains(rect.topLeft) && box.contains(rect.bottomRight),
            isTrue,
            reason: label);
      }
      expect(tester.takeException(), isNull);
    });

    testWidgets('a single marked place is drawn too', (tester) async {
      await show(tester, [
        {
          'type': 'map',
          'markers': [
            {'lat': 52.52, 'lng': 13.4, 'label': 'Parked here'}
          ],
        }
      ]);
      expect(find.text('Parked here'), findsOneWidget);
      expect(tester.takeException(), isNull);
    });

    testWidgets('the app can draw the maps itself', (tester) async {
      final drawn = <ChatMapBlock>[];
      await show(
        tester,
        [block('map'), block('details'), block('carousel')],
        mapBuilder: (context, map) {
          drawn.add(map);
          return const ColoredBox(
              color: Colors.green, child: Center(child: Text('own map')));
        },
      );
      // the map on its own, the one of the details, the one of the first card
      // (the second card has a picture)
      expect(find.text('own map'), findsNWidgets(3));
      expect(find.byKey(const ValueKey('snkr-block-route')), findsNothing);
      expect(drawn.first.route, hasLength(3));
      expect(drawn.first.markers.last.label, 'Locked · 8:55pm');
    });

    testWidgets('details list their rows, note and link', (tester) async {
      await show(tester, [block('details')]);
      expect(find.text('What the trip log shows'), findsOneWidget);
      expect(find.text('Ride started'), findsOneWidget);
      expect(find.text('8:45pm'), findsOneWidget);
      expect(find.text('Trip closed by the system'), findsOneWidget);
      expect(find.text('5 minutes were billed after the scooter was locked.'),
          findsOneWidget);
      await tester.tap(find.text('View full receipt'));
      expect(opened, ['/receipts/455654']);

      // a link nobody can open is not offered
      await show(tester, [block('details')], links: false);
      expect(find.text('View full receipt'), findsNothing);
      expect(find.text('Ride started'), findsOneWidget);
    });

    testWidgets('progress shows where the work is', (tester) async {
      await show(tester, [block('progress')], busy: true);
      expect(find.text('Reviewing your refund request'), findsOneWidget);
      expect(find.text('Usually takes under a minute'), findsOneWidget);
      expect(find.text('3 of 4'), findsOneWidget);
      expect(find.text('Done'), findsNWidgets(2));
      expect(find.text('In progress'), findsOneWidget);
      expect(find.text('Refund decision'), findsOneWidget);
      // the running step turns only while the answer is being worked on
      expect(find.byType(CircularProgressIndicator), findsOneWidget);

      await show(tester, [block('progress')]);
      expect(find.byType(CircularProgressIndicator), findsNothing);
      await tester.pumpAndSettle();
    });

    testWidgets('finished progress folds to one line that opens',
        (tester) async {
      final done = {
        ...block('progress'),
        'steps': [
          for (final step in block('progress')['steps'] as List)
            {...step as Map<String, dynamic>, 'state': 'done'},
        ],
      };
      await show(tester, [done]);
      expect(find.text('Review complete · 4 of 4'), findsOneWidget);
      expect(find.text('Trip log retrieved'), findsNothing);
      expect(find.text('Reviewing your refund request'), findsNothing);

      await tester.tap(find.text('Details'));
      await tester.pump();
      expect(find.text('Trip log retrieved'), findsOneWidget);
      expect(find.text('Done'), findsNWidgets(4));

      await tester.tap(find.text('Hide details'));
      await tester.pump();
      expect(find.text('Trip log retrieved'), findsNothing);

      // without words for the end, the title stays
      await show(tester, [
        {...done, 'done_label': null}
      ]);
      expect(
          find.text('Reviewing your refund request · 4 of 4'), findsOneWidget);
    });

    testWidgets('a failed step says so', (tester) async {
      await show(tester, [
        {
          'type': 'progress',
          'title': 'Refund',
          'steps': [
            {'label': 'Trip log retrieved', 'state': 'done'},
            {'label': 'Card refund', 'state': 'failed'},
          ],
        }
      ]);
      expect(find.text('Failed'), findsOneWidget);
      expect(find.text('1 of 2'), findsOneWidget);
    });

    testWidgets('a summary strikes the old amounts and totals up',
        (tester) async {
      await show(tester, [block('summary')]);
      expect(find.text('Final fare'), findsOneWidget);
      expect(find.text(r'Reduced by $5.00'), findsOneWidget);
      expect(tester.widget<Text>(find.text(r'$15.00')).style!.decoration,
          TextDecoration.lineThrough);
      expect(tester.widget<Text>(find.text(r'$10.00')).style!.decoration,
          isNot(TextDecoration.lineThrough));
      expect(find.text('Refund due'), findsOneWidget);
      expect(find.text(r'$5.00'), findsOneWidget);
    });

    testWidgets('choices say their words or ask for a picture', (tester) async {
      await show(tester, [block('choices')]);
      expect(find.text('Do you have a photo or screenshot?'), findsOneWidget);
      await tester.tap(find.text('Take photo'));
      await tester.tap(find.text('Upload parking image'));
      await tester.tap(find.text('Skip'));
      expect(attached, ['photo', 'upload']);
      expect(asked, ['I have no photo']);
    });

    testWidgets(
        'choices that need a picture are left out when none can be given',
        (tester) async {
      await show(tester, [block('choices')], attach: false);
      expect(find.text('Take photo'), findsNothing);
      expect(find.text('Upload parking image'), findsNothing);
      expect(find.text('Skip'), findsOneWidget);

      // nothing left to choose: the question goes too
      await show(
          tester,
          [
            {
              'type': 'choices',
              'title': 'Send a photo?',
              'items': [
                {'label': 'Take photo', 'action': 'photo'}
              ],
            }
          ],
          attach: false);
      expect(find.text('Send a photo?'), findsNothing);
    });

    testWidgets('nothing sends a message while an answer is on its way',
        (tester) async {
      await show(tester, [block('carousel'), block('choices')], busy: true);
      await tester.tap(find.text('Select this trip').first);
      await tester.tap(find.text('Skip'));
      await tester.tap(find.text('Take photo'));
      expect(asked, isEmpty);
      expect(attached, isEmpty);
    });

    testWidgets('long text fits a narrow phone', (tester) async {
      final long = 'A very long piece of text that goes on and on ' * 4;
      final blocks = [
        {
          'type': 'card',
          'title': long,
          'subtitle': long,
          'value': r'$1,234,567.89 USD total',
          'icon': 'scooter',
          'highlight': true,
        },
        {
          'type': 'carousel',
          'title': long,
          'items': [
            for (var i = 0; i < 3; i++)
              {
                'title': long,
                'subtitle': long,
                'value': r'$1,234,567.89',
                'badge': long,
                'map': routeMap(),
                'action': {'label': long},
              },
          ],
        },
        {
          'type': 'details',
          'title': long,
          'rows': [
            {'icon': 'clock', 'label': long, 'value': long},
            {'label': long, 'value': long, 'tone': 'negative'},
          ],
          'note': long,
          'link': {'label': long, 'href': '/x'},
        },
        {
          'type': 'progress',
          'title': long,
          'subtitle': long,
          'steps': [
            {'label': long, 'state': 'done'},
            {'label': long, 'state': 'running'},
            {'label': long, 'state': 'failed'},
          ],
        },
        {
          'type': 'summary',
          'rows': [
            {'label': long, 'value': long, 'old_value': long, 'note': long},
          ],
          'total': {'label': long, 'value': long},
        },
        {
          'type': 'choices',
          'title': long,
          'subtitle': long,
          'items': [
            {'label': long, 'icon': 'camera'},
          ],
        },
      ];
      for (final direction in TextDirection.values) {
        await show(tester, blocks,
            size: const Size(280, 4000), direction: direction);
        expect(tester.takeException(), isNull, reason: '$direction');
      }
    });

    testWidgets('the new words are in the chat\'s language', (tester) async {
      tester.view.physicalSize = const Size(390, 1200);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);
      final done = {
        ...block('progress'),
        'steps': [
          {'label': 'Trip log retrieved', 'state': 'done'},
        ],
      };
      await tester.pumpWidget(MaterialApp(
        home: Scaffold(
          body: SynkoraChatStringsScope(
            strings: SynkoraChatStrings.forLocale(const Locale('de')),
            child: SynkoraChatBlocksView(
              blocks: ChatBlock.listFromJson([done]),
              busy: false,
              onAsk: (_) {},
            ),
          ),
        ),
      ));
      expect(find.text('Review complete · 1 von 1'), findsOneWidget);
      expect(find.text('Details'), findsOneWidget);
      await tester.tap(find.text('Details'));
      await tester.pump();
      expect(find.text('Details ausblenden'), findsOneWidget);
    });
  });
}
