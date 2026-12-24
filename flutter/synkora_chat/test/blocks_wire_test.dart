import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/synkora_chat.dart';

import 'blocks_fixture.dart';

// Rich blocks as they travel: in the answer's stream, and in the saved
// conversation. A real local server stands in for the widget API.

/// A widget server that answers a chat with a `blocks` event and keeps the
/// same blocks in the conversation's history.
class _Server {
  _Server._(this._server) {
    _server.listen(_handle);
  }

  final HttpServer _server;

  static Future<_Server> start() async =>
      _Server._(await HttpServer.bind('127.0.0.1', 0));

  String get baseUrl => 'http://127.0.0.1:${_server.port}';

  Future<void> close() => _server.close(force: true);

  Future<void> _handle(HttpRequest request) async {
    final path = request.uri.path;
    final response = request.response;
    if (request.method == 'POST' && path == '/api/v1/widgets/chat') {
      await request.drain<void>();
      response.headers.contentType =
          ContentType('text', 'event-stream', charset: 'utf-8');
      response.bufferOutput = false;
      final bytes = utf8.encode([
        for (final event in [
          {'type': 'chunk', 'content': 'Which trip is this about?'},
          {'type': 'blocks', 'blocks': everyBlock},
          {'type': 'blocks', 'blocks': 'not a list'},
          {
            'type': 'done',
            'conversation_id': 'c1',
            'metadata': {'message_id': 'm2'}
          },
        ])
          'data: ${jsonEncode(event)}\n\n',
      ].join());
      // The network cuts a stream wherever it likes: here in the middle of the
      // first character that takes more than one byte.
      final cut = bytes.indexWhere((byte) => byte >= 0x80) + 1;
      response.add(bytes.sublist(0, cut));
      await response.flush();
      await Future<void>.delayed(const Duration(milliseconds: 20));
      response.add(bytes.sublist(cut));
    } else if (path == '/api/v1/widgets/chat/history') {
      response.headers.contentType = ContentType.json;
      response.write(jsonEncode({
        'data': {
          'conversation_id': 'c1',
          'messages': [
            {'id': 'm1', 'role': 'USER', 'content': 'Refund'},
            {
              'id': 'm2',
              'role': 'ASSISTANT',
              'content': 'Which trip is this about?',
              'blocks': everyBlock,
            },
            {'id': 'm3', 'role': 'ASSISTANT', 'content': 'Plain answer'},
          ],
        },
      }));
    } else {
      response.statusCode = 404;
    }
    await response.close();
  }
}

void main() {
  group('over the wire', () {
    late _Server server;
    late SynkoraClient client;

    setUp(() async {
      server = await _Server.start();
      client = SynkoraClient(widgetKey: 'wk_test', baseUrl: server.baseUrl);
    });

    tearDown(() async {
      client.dispose();
      await server.close();
    });

    test('a blocks event arrives with the answer, however the stream is cut',
        () async {
      final events = await client.sendMessage('Refund').toList();
      expect(events.map((e) => e.runtimeType),
          [TextChunkEvent, BlocksEvent, DoneEvent]);
      final blocks = events.whereType<BlocksEvent>().single.blocks;
      expect(blocks, hasLength(everyBlock.length));
    });

    test('history brings the blocks saved with an answer', () async {
      final history = await client.loadHistoryBundle(conversationId: 'c1');
      expect(history.messages.map((m) => m.blocks.length),
          [0, everyBlock.length, 0]);
    });
  });
}
