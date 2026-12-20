import 'dart:convert';
import 'dart:io';

import 'package:drift/native.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/src/cache/cache_database.dart';
import 'package:synkora_chat/synkora_chat.dart';

/// A stand-in server: one conversation whose saved messages are [history], and
/// a chat endpoint that answers with [chatReply] (an SSE body).
Future<HttpServer> _serve({
  required List<Map<String, dynamic>> Function() history,
  String Function()? chatReply,
}) async {
  final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
  server.listen((request) async {
    final path = request.uri.path;
    if (path.endsWith('/widgets/chat')) {
      await utf8.decoder.bind(request).join();
      request.response.headers.contentType =
          ContentType('text', 'event-stream');
      request.response.write(chatReply!());
    } else {
      request.response.headers.contentType = ContentType.json;
      if (path.endsWith('/chat/history')) {
        request.response.write(
            jsonEncode({'conversation_id': 'conv-1', 'messages': history()}));
      } else if (path.endsWith('/sessions')) {
        request.response.write(jsonEncode({'sessions': []}));
      } else {
        request.response.write('{}');
      }
    }
    await request.response.close();
  });
  return server;
}

Map<String, dynamic> _saved(
        String id, String role, String content, int minute) =>
    {
      'id': id,
      'role': role,
      'content': content,
      'created_at': DateTime.utc(2026, 12, 20, 10, minute).toIso8601String(),
    };

SynkoraChatController _controller(HttpServer server, CacheDatabase db) =>
    SynkoraChatController(
      client: SynkoraClient(
          widgetKey: 'wk_test', baseUrl: 'http://127.0.0.1:${server.port}'),
      userId: 'rider-1',
      cacheDatabase: db,
    );

void main() {
  test('reopening the chat shows each message once', () async {
    final saved = <Map<String, dynamic>>[];
    final server = await _serve(
      history: () => saved,
      chatReply: () => 'data: {"type":"chunk","content":"Open the wallet."}\n\n'
          'data: {"type":"done","conversation_id":"conv-1"}\n\n',
    );
    addTearDown(() => server.close(force: true));
    final db = CacheDatabase(NativeDatabase.memory());

    // First visit: the question and its answer are cached under local ids.
    final first = _controller(server, db);
    await first.init();
    await first.send('How do I top up my wallet?');
    expect(first.messages, hasLength(2));

    // The server now has the same pair under its own ids.
    saved
      ..add(_saved('srv-1', 'user', 'How do I top up my wallet?', 1))
      ..add(_saved('srv-2', 'assistant', 'Open the wallet.', 2));

    // Coming back builds a new controller over the same cache.
    final second = _controller(server, db);
    await second.init();

    expect(second.messages.map((m) => m.content),
        ['How do I top up my wallet?', 'Open the wallet.']);
  });

  test('a reply lost to a dropped connection is read back from the server',
      () async {
    final saved = <Map<String, dynamic>>[];
    final server = await _serve(
      history: () => saved,
      // The stream breaks before any answer arrives, as when the app is backgrounded.
      chatReply: () {
        saved
          ..add(_saved('srv-1', 'user', 'yes submit', 1))
          ..add(_saved('srv-2', 'assistant', 'Your request is submitted.', 2));
        return 'data: {"type":"error","error":"connection lost"}\n\n';
      },
    );
    addTearDown(() => server.close(force: true));

    final controller =
        _controller(server, CacheDatabase(NativeDatabase.memory()));
    await controller.init();
    // the conversation is known from an earlier message
    saved.add(_saved('srv-0', 'assistant', 'Shall I submit it?', 0));
    await controller.resumeSession('conv-1');

    await controller.send('yes submit');

    expect(controller.error, isNull);
    expect(controller.messages.map((m) => m.content),
        ['Shall I submit it?', 'yes submit', 'Your request is submitted.']);
  });

  test('an earlier answer to the same text is not taken for the lost reply',
      () async {
    final saved = <Map<String, dynamic>>[];
    var calls = 0;
    final server = await _serve(
      history: () => saved,
      chatReply: () {
        if (++calls == 1) {
          saved
            ..add(_saved('srv-1', 'user', 'yes', 1))
            ..add(_saved('srv-2', 'assistant', 'Done.', 2));
          return 'data: {"type":"chunk","content":"Done."}\n\n'
              'data: {"type":"done","conversation_id":"conv-1"}\n\n';
        }
        // the second "yes" fails on the server and is never answered
        return 'data: {"type":"error","error":"Too many requests"}\n\n';
      },
    );
    addTearDown(() => server.close(force: true));

    final controller =
        _controller(server, CacheDatabase(NativeDatabase.memory()));
    await controller.init();
    await controller.send('yes');
    await controller.send('yes');

    expect(controller.error, isNotNull);
  });

  test('with startWithNewChat the chat opens on the start screen', () async {
    final saved = [
      _saved('srv-1', 'user', 'How do I verify my account?', 1),
      _saved('srv-2', 'assistant', 'Go to Account.', 2),
    ];
    final server = await _serve(
      history: () => saved,
      chatReply: () => 'data: {"type":"chunk","content":"Hi"}\n\n'
          'data: {"type":"done","conversation_id":"conv-2"}\n\n',
    );
    addTearDown(() => server.close(force: true));

    final controller = SynkoraChatController(
      client: SynkoraClient(
          widgetKey: 'wk_test', baseUrl: 'http://127.0.0.1:${server.port}'),
      userId: 'rider-1',
      startWithNewChat: true,
      cacheDatabase: CacheDatabase(NativeDatabase.memory()),
    );
    await controller.init();

    // the last conversation is not on screen and is not continued
    expect(controller.messages, isEmpty);
    expect(controller.conversationId, isNull);

    await controller.send('Hello');
    expect(controller.conversationId, 'conv-2');
    expect(controller.messages.map((m) => m.content), ['Hello', 'Hi']);
  });

  test('a new chat does not inherit the support handoff of the last one',
      () async {
    final server = await _serve(
      history: () => const [],
      chatReply: () =>
          'data: {"type":"handoff_initiated","summary":"Rider asked for a human; refund 1402","conversation_id":"conv-1"}\n\n',
    );
    addTearDown(() => server.close(force: true));

    final controller =
        _controller(server, CacheDatabase(NativeDatabase.memory()));
    await controller.init();
    await controller.send('I want a human');

    expect(controller.isHandoffActive, isTrue);
    // the note written for the support agent is not shown to the rider
    expect(controller.messages.map((m) => m.content).join(' '),
        isNot(contains('refund 1402')));

    await controller.startNewSession();

    expect(controller.isHandoffActive, isFalse);
    expect(controller.messages, isEmpty);
    controller.dispose();
  });
}
