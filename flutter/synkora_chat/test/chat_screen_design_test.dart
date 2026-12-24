// The designer's chat screen: the header with what the assistant is doing, the menu that ends a
// chat, the read-only bar of an ended one, the Messages tab, and pictures on a message.
import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:drift/native.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/cache/cache_database.dart';
import 'package:synkora_chat/synkora_chat.dart';

// a 1x1 PNG
final _png = base64Decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==');

class _Client extends SynkoraClient {
  _Client({this.pictures = true})
      : super(widgetKey: 'wk_test', baseUrl: 'https://example.test');

  final bool pictures;
  final sent = <String>[];
  final sentPictures = <List<ChatAttachment>>[];
  final closed = <String>[];

  /// Holds the answer back until completed, to look at the screen while it is on its way.
  Completer<void>? gate;

  @override
  Future<WidgetConfig> loadConfig() async => WidgetConfig.fromJson({
        'widget_id': 'w1',
        'agent_name': 'Help',
        if (pictures) 'attachments': {'enabled': true, 'max_bytes': 1000},
        'theme': {'layout': 'assistant', 'assistant_name': 'Help', 'badge': 'Support'},
        'suggestion_prompts': [
          {'title': 'Report an issue', 'prompt': 'I want to report an issue'},
        ],
      });

  @override
  Future<WidgetChatHistory> loadHistoryBundle({
    String? userId,
    String? sessionId,
    String? conversationId,
    int limit = 50,
  }) async {
    if (conversationId == 'old') {
      return WidgetChatHistory(conversationId: 'old', messages: [
        ChatMessage(
            id: 'o1',
            role: MessageRole.user,
            content: 'Scooter would not unlock',
            timestamp: DateTime(2025, 4, 12, 9)),
      ]);
    }
    return const WidgetChatHistory(conversationId: null, messages: []);
  }

  @override
  Future<List<WidgetSession>> listSessions({
    required String userId,
    int page = 1,
    int pageSize = 20,
  }) async {
    final now = DateTime.now();
    WidgetSession ended(String id, String first, int days) => WidgetSession(
        id: id,
        firstMessage: first,
        lastActivityAt: now.subtract(Duration(days: days)),
        status: 'closed',
        createdAt: now.subtract(Duration(days: days)));
    return [
      WidgetSession(
          id: 'going',
          firstMessage: 'Parking fee dispute',
          lastMessage: 'Can you share your parking photo?',
          lastActivityAt: now.subtract(const Duration(hours: 2)),
          status: 'active',
          createdAt: now.subtract(const Duration(hours: 3))),
      ended('old', 'Scooter would not unlock', 12),
      ended('older', 'Change phone number', 25),
      ended('oldest', 'Wrong name on receipt', 40),
    ];
  }

  @override
  Future<bool> closeSession(
      {required String sessionId, required String userId}) async {
    closed.add(sessionId);
    return true;
  }

  @override
  Stream<SseEvent> sendMessageWithPictures(
    String message,
    List<ChatAttachment> attachments, {
    String? conversationId,
    String? sessionId,
    WidgetUser? user,
    String? userHash,
    bool forceNew = false,
    String? userEmail,
    String? userPhone,
    List<SitePage> pages = const [],
  }) async* {
    sent.add(message);
    sentPictures.add(attachments);
    await gate?.future;
    yield TextChunkEvent('Sure, here is how.');
    yield DoneEvent('c1', messageId: 'm1');
  }
}

void main() {
  late _Client client;
  late SynkoraChatController controller;
  var picks = 0;

  Future<void> open(WidgetTester tester,
      {bool pictures = true, Uint8List? picked, bool home = true}) async {
    await tester.binding.setSurfaceSize(const Size(400, 800));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    client = _Client(pictures: pictures);
    picks = 0;
    controller = SynkoraChatController(
        client: client,
        user: const WidgetUser(id: 'rider-1', name: 'Alex Rider'),
        cacheDatabase: CacheDatabase(NativeDatabase.memory()));
    await tester.pumpWidget(MaterialApp(
      home: SynkoraChatWidget(
        controller: controller,
        showHome: home,
        widgetKey: 'wk_test',
        baseUrl: 'https://example.test',
        onClose: () {},
        pickAttachment: (context, source) async {
          picks++;
          return ChatAttachment(
              name: 'parking.png', mimeType: 'image/png', bytes: picked ?? _png);
        },
      ),
    ));
    await tester.pumpAndSettle();
  }

  Future<void> finish(WidgetTester tester) async {
    await tester.pumpWidget(const SizedBox());
    controller.dispose();
  }

  Future<void> menu(WidgetTester tester, String item) async {
    await tester.tap(find.byKey(const ValueKey('snkr-chat-menu')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(ValueKey('snkr-menu-$item')));
    await tester.pumpAndSettle();
  }

  String status(WidgetTester tester) =>
      tester.widget<Text>(find.byKey(const ValueKey('snkr-chat-status'))).data!;

  testWidgets('the header says what the assistant is doing', (tester) async {
    await open(tester);
    client.gate = Completer<void>();
    await tester.tap(find.text('Report an issue'));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 100));

    // on its way: the name, "Typing…", and the working line where the answer will be
    expect(find.text('Help'), findsOneWidget);
    expect(status(tester), 'AI assistant · Typing…');
    expect(find.text('Analyzing data sources…'), findsOneWidget);
    // the day the conversation began, and its kind
    expect(
        tester.widget<Text>(find.byKey(const ValueKey('snkr-date-line'))).data,
        endsWith(' · SUPPORT'));

    client.gate!.complete();
    await tester.pumpAndSettle();
    expect(status(tester), 'AI assistant · Replies instantly');
    expect(find.text('Sure, here is how.'), findsOneWidget);
    await finish(tester);
  });

  testWidgets('"End chat" asks how it went, then the chat can only be read',
      (tester) async {
    await open(tester);
    await tester.tap(find.text('Report an issue'));
    await tester.pumpAndSettle();
    expect(find.byType(TextField), findsOneWidget);

    await menu(tester, 'end');
    expect(find.text('How satisfied are you with the support you received?'),
        findsOneWidget);
    await tester.tap(find.text('Not now'));
    await tester.pumpAndSettle();

    expect(client.closed, ['c1']);
    expect(status(tester), 'AI assistant · Chat closed');
    // a bar in place of the message box, and a line that ends the conversation
    expect(find.byKey(const ValueKey('snkr-chat-ended')), findsOneWidget);
    expect(find.text('Chat ended'), findsOneWidget);
    expect(find.byType(TextField), findsNothing);
    expect(find.byKey(const ValueKey('snkr-closed-line')), findsOneWidget);
    // nothing left to end; a new conversation can start
    await tester.tap(find.byKey(const ValueKey('snkr-chat-menu')));
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('snkr-menu-end')), findsNothing);
    expect(find.byKey(const ValueKey('snkr-menu-new')), findsOneWidget);
    await finish(tester);
  });

  testWidgets('Messages: the ones going on, then the ended ones',
      (tester) async {
    await open(tester);
    await tester.tap(find.byKey(const ValueKey('snkr-tab-messages')));
    await tester.pumpAndSettle();

    expect(find.text('Active'), findsOneWidget);
    expect(find.text('Resolved'), findsOneWidget);
    expect(find.text('Parking fee dispute'), findsOneWidget);
    // the latest thing said, under the assistant's name
    expect(find.text('Help: Can you share your parking photo?'), findsOneWidget);
    expect(find.text('2h'), findsOneWidget);
    // two ended ones, the rest behind "View all resolved"
    expect(find.text('Scooter would not unlock'), findsOneWidget);
    expect(find.text('Change phone number'), findsOneWidget);
    expect(find.text('Wrong name on receipt'), findsNothing);
    await tester.tap(find.byKey(const ValueKey('snkr-messages-all-ended')));
    await tester.pumpAndSettle();
    expect(find.text('Wrong name on receipt'), findsOneWidget);

    // an ended one opens to be read
    await tester.tap(find.text('Scooter would not unlock'));
    await tester.pumpAndSettle();
    expect(controller.conversationId, 'old');
    expect(find.byKey(const ValueKey('snkr-chat-ended')), findsOneWidget);
    await finish(tester);
  });

  testWidgets('the open chat is listed first, before the server lists it',
      (tester) async {
    await open(tester);
    await tester.tap(find.text('Report an issue'));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('snkr-to-home')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('snkr-tab-messages')));
    await tester.pumpAndSettle();

    expect(find.text('I want to report an issue'), findsOneWidget);
    expect(find.text('Help: Sure, here is how.'), findsOneWidget);
    expect(tester.getTopLeft(find.text('I want to report an issue')).dy,
        lessThan(tester.getTopLeft(find.text('Parking fee dispute')).dy));

    await tester.tap(find.text('I want to report an issue'));
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('snkr-messages')), findsNothing);
    expect(find.text('Sure, here is how.'), findsOneWidget);
    await finish(tester);
  });

  group('pictures', () {
    Future<void> toChat(WidgetTester tester) async {
      await tester.tap(find.byKey(const ValueKey('snkr-tab-messages')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const ValueKey('snkr-messages-new')));
      await tester.pumpAndSettle();
    }

    Future<void> pick(WidgetTester tester) async {
      await tester.tap(find.byKey(const ValueKey('snkr-attach')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const ValueKey('snkr-attach-library')));
      await tester.pumpAndSettle();
    }

    testWidgets('a picture goes with the message, and shows in it',
        (tester) async {
      await open(tester);
      await toChat(tester);

      // the paperclip until there is something to send
      expect(find.byKey(const ValueKey('snkr-attach')), findsOneWidget);
      expect(find.byKey(const ValueKey('snkr-send')), findsNothing);
      await pick(tester);
      expect(picks, 1);
      expect(find.byKey(const ValueKey('snkr-attach-remove')), findsOneWidget);
      expect(find.byKey(const ValueKey('snkr-send')), findsOneWidget);

      await tester.enterText(find.byType(TextField), 'Parked here');
      await tester.tap(find.byKey(const ValueKey('snkr-send')));
      await tester.pumpAndSettle();

      expect(client.sent, ['Parked here']);
      expect(client.sentPictures.single.single.name, 'parking.png');
      expect(client.sentPictures.single.single.toJson()['data'],
          base64Encode(_png));
      expect(find.byKey(const ValueKey('snkr-picture-message')), findsOneWidget);
      expect(find.text('Photo · Delivered'), findsOneWidget);
      // and the box is empty again
      expect(find.byKey(const ValueKey('snkr-attach-remove')), findsNothing);
      await finish(tester);
    });

    testWidgets('a picture alone can be sent, and one picked can be taken off',
        (tester) async {
      await open(tester);
      await toChat(tester);
      await pick(tester);

      await tester.tap(find.byKey(const ValueKey('snkr-attach-remove')));
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('snkr-attach')), findsOneWidget);

      await pick(tester);
      await tester.tap(find.byKey(const ValueKey('snkr-send')));
      await tester.pumpAndSettle();
      expect(client.sent, ['']);
      expect(client.sentPictures.single, hasLength(1));
      await finish(tester);
    });

    testWidgets('a picture over the server\'s limit is not added',
        (tester) async {
      await open(tester, picked: Uint8List(1001));
      await toChat(tester);
      await pick(tester);

      expect(find.text('That picture is too large.'), findsOneWidget);
      expect(find.byKey(const ValueKey('snkr-attach-remove')), findsNothing);
      await finish(tester);
    });

    testWidgets('no paperclip when the server does not take pictures',
        (tester) async {
      await open(tester, pictures: false);
      await toChat(tester);

      expect(find.byKey(const ValueKey('snkr-attach')), findsNothing);
      expect(find.byKey(const ValueKey('snkr-send')), findsOneWidget);
      await finish(tester);
    });
  });

  test('a picture in history must be an https image', () {
    expect(
        ChatAttachment.fromJson(
            {'url': 'https://files.test/a.jpg', 'mime_type': 'image/jpeg'})?.url,
        'https://files.test/a.jpg');
    expect(
        ChatAttachment.fromJson(
            {'url': 'http://files.test/a.jpg', 'mime_type': 'image/jpeg'}),
        isNull);
    expect(
        ChatAttachment.fromJson(
            {'url': 'https://files.test/a.pdf', 'mime_type': 'application/pdf'}),
        isNull);
    expect(ChatAttachment.fromJson('nope'), isNull);
  });

  test('the server says whether pictures are allowed', () {
    expect(AttachmentRules.fromJson(null).enabled, isFalse);
    final rules = AttachmentRules.fromJson({'enabled': true, 'max_count': 2});
    expect(rules.enabled, isTrue);
    expect(rules.maxCount, 2);
    expect(rules.maxBytes, 4 * 1024 * 1024);
  });
}
