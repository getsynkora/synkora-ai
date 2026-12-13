import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/synkora_chat.dart';

void main() {
  test('an expired visitor session is dropped and the message sent again',
      () async {
    final bodies = <Map<String, dynamic>>[];
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    server.listen((request) async {
      final body = jsonDecode(await utf8.decoder.bind(request).join())
          as Map<String, dynamic>;
      bodies.add(body);
      if (body['session_token'] != null) {
        request.response.statusCode = 403;
        request.response.write('{"detail":"Invalid anonymous session"}');
      } else {
        request.response.headers.contentType =
            ContentType('text', 'event-stream');
        request.response.write('data: {"type":"chunk","content":"Hi"}\n\n'
            'data: {"type":"done","conversation_id":"new"}\n\n');
      }
      await request.response.close();
    });
    addTearDown(() => server.close(force: true));

    final client = SynkoraClient(
        widgetKey: 'wk_test', baseUrl: 'http://127.0.0.1:${server.port}')
      ..restoreAnonymousSession('expired-token');

    final events =
        await client.sendMessage('Hello again', conversationId: 'old').toList();

    expect(bodies, hasLength(2));
    expect(bodies[0]['conversation_id'], 'old');
    expect(bodies[1].containsKey('session_token'), isFalse);
    expect(bodies[1].containsKey('conversation_id'), isFalse);
    expect(client.sessionToken, isNull);
    expect(events.whereType<ErrorEvent>(), isEmpty);
    expect(events.whereType<TextChunkEvent>().single.content, 'Hi');
  });
}
