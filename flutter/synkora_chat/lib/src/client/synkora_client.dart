import 'dart:async';
import 'dart:convert';

import 'package:dio/dio.dart';

import '../l10n/synkora_chat_strings.dart';
import 'blocks.dart';
import 'models.dart';

/// Low-level API client.
/// Handles config fetch, SSE streaming, and history loading.
class SynkoraClient {
  final String widgetKey;
  final String baseUrl;

  late final Dio _dio;
  String? identityToken;
  String? sessionToken;

  /// Text for the errors shown inside the chat. [SynkoraChatController.setLocale]
  /// keeps it in step with [language].
  SynkoraChatStrings strings = SynkoraChatStrings.en;

  /// Language of the host UI as a BCP-47 tag (e.g. `de`, `pt-BR`). Widget text is
  /// loaded in it, and the agent answers in it by default.
  String? language;
  final void Function(String token)? onSessionToken;

  /// Restore a capability saved by the host app, alongside its conversation ID.
  void restoreAnonymousSession(String token) {
    sessionToken = token;
    _dio.options.headers['X-Widget-Session-Token'] = token;
  }

  /// Call when your backend refreshes the short-lived identity assertion.
  void setIdentity({String? userId, String? userHash, String? token}) {
    identityToken = token;
    _dio.options.headers.remove('X-Widget-User-Id');
    _dio.options.headers.remove('X-Widget-User-Hash');
    _dio.options.headers.remove('X-Widget-Identity-Token');
    if (userId != null) _dio.options.headers['X-Widget-User-Id'] = userId;
    if (userHash != null) _dio.options.headers['X-Widget-User-Hash'] = userHash;
    if (token != null) _dio.options.headers['X-Widget-Identity-Token'] = token;
  }

  SynkoraClient(
      {required this.widgetKey, required String baseUrl, this.onSessionToken})
      : baseUrl = baseUrl.endsWith('/')
            ? baseUrl.substring(0, baseUrl.length - 1)
            : baseUrl {
    _dio = Dio(
      BaseOptions(
        baseUrl: this.baseUrl,
        connectTimeout: const Duration(seconds: 10),
        // SSE streams can run for minutes on long LLM responses — no timeout.
        receiveTimeout: null,
        headers: {'X-Widget-API-Key': widgetKey, 'Accept': 'application/json'},
      ),
    );
  }

  // ---------------------------------------------------------------------------
  // Config
  // ---------------------------------------------------------------------------

  Future<WidgetConfig> loadConfig() async {
    try {
      final response = await _dio.get<Map<String, dynamic>>(
        '/api/v1/widgets/config',
        queryParameters: {if (language != null) 'lang': language},
      );
      return WidgetConfig.fromJson(response.data!);
    } on DioException catch (e) {
      throw Exception(await _describeDioError(e));
    }
  }

  // ---------------------------------------------------------------------------
  // Chat (SSE stream)
  // ---------------------------------------------------------------------------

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
      sendMessageWithPictures(
        message,
        const [],
        conversationId: conversationId,
        sessionId: sessionId,
        user: user,
        userHash: userHash,
        forceNew: forceNew,
        userEmail: userEmail,
        userPhone: userPhone,
        pages: pages,
      );

  /// [sendMessage] with pictures the user added; [message] may be empty then.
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
  }) {
    final controller = StreamController<SseEvent>();

    _streamChat(
      message: message,
      attachments: attachments,
      conversationId: conversationId,
      sessionId: sessionId,
      user: user,
      userHash: userHash,
      forceNew: forceNew,
      userEmail: userEmail,
      userPhone: userPhone,
      pages: pages,
      controller: controller,
    );

    return controller.stream;
  }

  Future<void> _streamChat({
    required String message,
    required StreamController<SseEvent> controller,
    String? conversationId,
    String? sessionId,
    WidgetUser? user,
    String? userHash,
    bool forceNew = false,
    String? userEmail,
    String? userPhone,
    List<SitePage> pages = const [],
    List<ChatAttachment> attachments = const [],
    bool retried = false,
  }) async {
    final cancelToken = CancelToken();
    var handedOff = false;

    // Cancel token is stored so dispose() can cancel in-flight requests
    _activeCancelTokens.add(cancelToken);

    try {
      final body = <String, dynamic>{
        'message': message,
        'source': 'flutter',
        if (conversationId != null) 'conversation_id': conversationId,
        if (sessionId != null) 'session_id': sessionId,
        if (user != null) 'user': user.toJson(),
        if (userHash != null) 'user_hash': userHash,
        if (identityToken != null) 'identity_token': identityToken,
        if (sessionToken != null) 'session_token': sessionToken,
        if (forceNew) 'force_new': true,
        if (userEmail != null) 'user_email': userEmail,
        if (userPhone != null) 'user_phone': userPhone,
        if (language != null) 'language': language,
        if (pages.isNotEmpty)
          'pages': [for (final page in pages) page.toJson()],
        if (attachments.isNotEmpty)
          'attachments': [for (final a in attachments) a.toJson()],
      };

      final response = await _dio.post<ResponseBody>(
        '/api/v1/widgets/chat',
        data: body,
        options: Options(
          responseType: ResponseType.stream,
          headers: {'Accept': 'text/event-stream'},
        ),
        cancelToken: cancelToken,
      );

      final buffer = StringBuffer();

      // The network cuts the stream wherever it likes, also in the middle of
      // a character; the decoder keeps such a half until the rest arrives.
      await for (final text in utf8.decoder.bind(response.data!.stream)) {
        buffer.write(text);
        final raw = buffer.toString();

        // Split on double newline (SSE message separator)
        final parts = raw.split('\n\n');

        // Keep the last part as it may be incomplete
        buffer.clear();
        buffer.write(parts.last);

        for (int i = 0; i < parts.length - 1; i++) {
          final block = parts[i].trim();
          if (block.isEmpty) continue;

          // Extract the data line
          String? dataLine;
          for (final line in block.split('\n')) {
            if (line.startsWith('data:')) {
              dataLine = line.substring(5).trim();
              break;
            }
          }

          if (dataLine == null || dataLine.isEmpty) continue;

          try {
            final parsed = jsonDecode(dataLine) as Map<String, dynamic>;
            final metadata = parsed['metadata'];
            if (metadata is Map && metadata['session_token'] is String) {
              restoreAnonymousSession(metadata['session_token'] as String);
              onSessionToken?.call(sessionToken!);
            }
            final event = _parseEvent(parsed);
            if (event != null) {
              controller.add(event);
            }
          } catch (_) {
            // Ignore malformed SSE lines
          }
        }
      }
    } on DioException catch (e) {
      // An expired anonymous session (they last a day) is dropped once and the
      // message sent again as a new conversation.
      if (!retried &&
          e.response?.statusCode == 403 &&
          sessionToken != null &&
          user == null &&
          identityToken == null) {
        sessionToken = null;
        _dio.options.headers.remove('X-Widget-Session-Token');
        handedOff = true;
        _activeCancelTokens.remove(cancelToken);
        unawaited(_streamChat(
          message: message,
          controller: controller,
          sessionId: sessionId,
          forceNew: forceNew,
          userEmail: userEmail,
          userPhone: userPhone,
          pages: pages,
          attachments: attachments,
          retried: true,
        ));
        return;
      }
      if (e.type != DioExceptionType.cancel) {
        controller.add(ErrorEvent(_genericChatErrorMessage(e)));
      }
    } catch (_) {
      controller.add(ErrorEvent(_genericUnexpectedErrorMessage));
    } finally {
      if (!handedOff) {
        _activeCancelTokens.remove(cancelToken);
        await controller.close();
      }
    }
  }

  SseEvent? _parseEvent(Map<String, dynamic> json) {
    final type = json['type'] as String?;
    switch (type) {
      case 'chunk':
        return TextChunkEvent(json['content'] as String? ?? '');
      case 'tool_status':
        return ToolStatusEvent(
          toolName: json['tool_name'] as String? ?? '',
          status: json['status'] as String? ?? '',
          description: json['description'] as String? ?? '',
          durationMs: json['duration_ms'] as int?,
        );
      case 'done':
        // conversation_id may be top-level or inside metadata
        final convId = json['conversation_id'] as String? ??
            (json['metadata'] as Map<String, dynamic>?)?['conversation_id']
                as String?;
        return DoneEvent(convId,
            messageId: (json['metadata'] as Map<String, dynamic>?)?['message_id']
                as String?);
      case 'error':
        // The server puts the reason in `error` (for example a used-up plan quota).
        return ErrorEvent(json['error'] as String? ??
            json['message'] as String? ??
            json['content'] as String? ??
            strings.errorGeneric);
      case 'approval_required':
        return ApprovalRequiredEvent(
          approvalId: json['approval_id'] as String? ?? '',
          toolName: json['tool_name'] as String? ?? '',
          toolArgs: (json['tool_args'] as Map<String, dynamic>?) ?? {},
          expiresAt: json['expires_at'] as String?,
          message: json['message'] as String? ?? '',
        );
      case 'handoff_initiated':
        return HandoffInitiatedEvent(json['summary'] as String? ?? '');
      case 'handoff_resolved':
        return HandoffResolvedEvent();
      case 'operator_message':
        return OperatorMessageEvent(
          content: json['content'] as String? ?? '',
          messageId: json['message_id'] as String? ?? '',
        );
      case 'status':
        return StatusEvent(json['content'] as String? ?? '');
      case 'blocks':
        final blocks = ChatBlock.listFromJson(json['blocks']);
        return blocks.isEmpty ? null : BlocksEvent(blocks);
      case 'confirmation_required':
        final title = json['title'] as String? ?? '';
        final steps = [
          for (final step in (json['steps'] as List? ?? const []))
            PlanStep('$step')
        ];
        if (title.isEmpty || steps.isEmpty) return null;
        final message = json['message'];
        final limit = json['message_limit'];
        return ConfirmationRequiredEvent(ChangePlan(
          title: title,
          steps: steps,
          confirmLabel: json['confirm_label'] as String? ?? title,
          message: message is String ? message.trim() : '',
          messageLimit: limit is int && limit > 0 ? limit : 0,
        ));
      default:
        return null;
    }
  }

  // ---------------------------------------------------------------------------
  // History
  // ---------------------------------------------------------------------------

  Future<WidgetChatHistory> loadHistoryBundle({
    String? userId,
    String? sessionId,
    String? conversationId,
    int limit = 50,
  }) async {
    try {
      final queryParams = <String, dynamic>{
        'limit': limit,
        if (conversationId != null) 'conversation_id': conversationId,
        if (conversationId == null && userId != null)
          'external_user_id': userId,
        if (conversationId == null && sessionId != null)
          'session_id': sessionId,
      };

      final response = await _dio.get<Map<String, dynamic>>(
        '/api/v1/widgets/chat/history',
        queryParameters: queryParams,
      );

      final root = response.data ?? const <String, dynamic>{};
      final payload = (root['data'] as Map<String, dynamic>?) ?? root;
      final messages = (payload['messages'] as List<dynamic>? ?? [])
          .map((m) => _messageFromJson(m as Map<String, dynamic>))
          .toList();

      return WidgetChatHistory(
        conversationId: payload['conversation_id'] as String?,
        messages: messages,
      );
    } catch (_) {
      return const WidgetChatHistory(conversationId: null, messages: []);
    }
  }

  Future<List<ChatMessage>> loadHistory({
    String? userId,
    String? sessionId,
    int limit = 50,
  }) async {
    final history = await loadHistoryBundle(
      userId: userId,
      sessionId: sessionId,
      limit: limit,
    );
    return history.messages;
  }

  // ---------------------------------------------------------------------------
  // Sessions
  // ---------------------------------------------------------------------------

  Future<List<WidgetSession>> listSessions({
    required String userId,
    int page = 1,
    int pageSize = 20,
  }) async {
    try {
      final response = await _dio.get<Map<String, dynamic>>(
        '/api/v1/widgets/sessions',
        queryParameters: {'page': page, 'page_size': pageSize},
        options: Options(headers: {
          'X-Widget-API-Key': widgetKey,
          'X-Widget-User-Id': userId,
        }),
      );
      final root = response.data ?? const <String, dynamic>{};
      final payload = (root['data'] as Map<String, dynamic>?) ?? root;
      final list = payload['sessions'] as List<dynamic>? ?? [];
      return list
          .map((e) => WidgetSession.fromJson(e as Map<String, dynamic>))
          .toList();
    } catch (_) {
      return [];
    }
  }

  Future<bool> closeSession({
    required String sessionId,
    required String userId,
  }) async {
    try {
      await _dio.post<void>(
        '/api/v1/widgets/sessions/$sessionId/close',
        options: Options(headers: {
          'X-Widget-API-Key': widgetKey,
          'X-Widget-User-Id': userId,
        }),
      );
      return true;
    } catch (_) {
      return false;
    }
  }

  /// The user's thumbs up (1) or down (-1) on one answer of their conversation.
  Future<bool> rateAnswer({
    required String conversationId,
    required String messageId,
    required int rating,
  }) async {
    try {
      await _dio.post<void>(
        '/api/v1/widgets/sessions/$conversationId/answer-rating',
        data: {'message_id': messageId, 'rating': rating},
      );
      return true;
    } catch (_) {
      return false;
    }
  }

  /// The user's answer, 1 (very unhappy) to 5 (very happy), to how satisfied
  /// they are with the support they received in a conversation.
  Future<bool> rateConversation({
    required String conversationId,
    required int score,
  }) async {
    try {
      await _dio.post<void>(
        '/api/v1/widgets/sessions/$conversationId/satisfaction',
        data: {'score': score},
      );
      return true;
    } catch (_) {
      return false;
    }
  }

  /// Delete one of the user's own chats (it leaves their recent chats).
  Future<bool> deleteSession({
    required String sessionId,
    required String userId,
  }) async {
    try {
      await _dio.delete<void>(
        '/api/v1/widgets/sessions/$sessionId',
        options: Options(headers: {
          'X-Widget-API-Key': widgetKey,
          'X-Widget-User-Id': userId,
        }),
      );
      return true;
    } catch (_) {
      return false;
    }
  }

  // ---------------------------------------------------------------------------
  // Approvals
  // ---------------------------------------------------------------------------

  Future<void> respondApproval({
    required String approvalId,
    required String decision,
  }) async {
    await _dio.post<void>(
      '/api/v1/widgets/chat/approvals/$approvalId/respond',
      data: {'decision': decision},
    );
  }

  Future<String> _describeDioError(DioException error) async {
    final statusCode = error.response?.statusCode;
    final normalizedBase = baseUrl.replaceFirst(RegExp(r'^https?://'), '');

    if (error.type == DioExceptionType.connectionTimeout ||
        error.type == DioExceptionType.connectionError ||
        error.type == DioExceptionType.unknown) {
      return 'Cannot reach Synkora at $normalizedBase. Make sure the API is running and that this app can access $baseUrl.';
    }

    // The server's own {"detail": "..."} is always more specific and
    // accurate than anything we could guess from the status code alone —
    // prefer it whenever present.
    final serverDetail = await _extractErrorDetail(error.response?.data);

    if (statusCode == 401) {
      return serverDetail ??
          'Synkora rejected this widget key. Check that the widget key is valid and belongs to the target instance.';
    }

    if (statusCode == 403) {
      // 403 means the widget key WAS accepted — the rejection is a separate
      // check (domain allowlist, identity verification, rate limit). Do not
      // tell the caller the key is invalid here; that sends debugging in
      // exactly the wrong direction.
      return serverDetail ??
          "Synkora rejected this request (403). The widget key is valid, but the request failed a domain, "
              "identity, or permission check — check the widget's allowed domains, mobile_allowed setting, and "
              "identity verification requirements.";
    }

    if (statusCode == 404) {
      return 'Synkora responded, but the widget API route was not found at $normalizedBase. Check that your base URL points to the API server.';
    }

    if (statusCode != null && statusCode >= 500) {
      return serverDetail ??
          'Synkora is reachable, but returned a server error ($statusCode). Check the API logs and try again.';
    }

    return serverDetail ?? error.message ?? strings.errorConnection;
  }

  String get _genericUnexpectedErrorMessage => strings.errorGeneric;

  /// End-user-facing chat error text. Deliberately never mentions Synkora,
  /// status codes, or any other backend/implementation detail — the widget
  /// is embedded inside a third-party app, and the person seeing this is
  /// that app's end user, not the developer integrating the widget. Detailed
  /// diagnostics for developers belong in _describeDioError (used by
  /// loadConfig, which developers call directly during integration/testing),
  /// never in a message shown inside the live chat itself.
  String _genericChatErrorMessage(DioException error) {
    if (error.type == DioExceptionType.connectionTimeout ||
        error.type == DioExceptionType.connectionError ||
        error.type == DioExceptionType.unknown) {
      return strings.errorConnection;
    }
    final statusCode = error.response?.statusCode;
    if (statusCode == 429) {
      return strings.errorTooFast;
    }
    return _genericUnexpectedErrorMessage;
  }

  /// Best-effort extraction of the FastAPI `{"detail": "..."}` body from a
  /// failed response, whichever shape Dio delivered it in — already-decoded
  /// JSON for normal requests, or a raw byte stream for the SSE chat call
  /// (which sets responseType: ResponseType.stream even for error responses).
  Future<String?> _extractErrorDetail(dynamic data) async {
    try {
      if (data is Map) {
        final detail = data['detail'];
        return detail is String ? detail : null;
      }
      if (data is ResponseBody) {
        final bytes = await data.stream
            .fold<List<int>>(<int>[], (acc, chunk) => acc..addAll(chunk));
        final decoded = jsonDecode(utf8.decode(bytes));
        if (decoded is Map && decoded['detail'] is String) {
          return decoded['detail'] as String;
        }
        return null;
      }
      if (data is String) {
        final decoded = jsonDecode(data);
        if (decoded is Map && decoded['detail'] is String) {
          return decoded['detail'] as String;
        }
        return null;
      }
    } catch (_) {
      // Malformed/non-JSON body — fall through to the generic message.
    }
    return null;
  }

  MessageRole _parseRole(String? role) {
    switch (role?.toUpperCase()) {
      case 'USER':
        return MessageRole.user;
      case 'OPERATOR':
        return MessageRole.operator;
      default:
        // Unknown or null role → treat as assistant (agent message, left bubble).
        // Defaulting to user would render unrecognised server roles as right-aligned
        // blue bubbles, which is always wrong for AI/operator content.
        return MessageRole.assistant;
    }
  }

  ChatMessage _messageFromJson(Map<String, dynamic> j) {
    return ChatMessage(
      id: j['id'] as String? ??
          j['message_id'] as String? ??
          DateTime.now().millisecondsSinceEpoch.toString(),
      role: _parseRole(j['role'] as String?),
      content: j['content'] as String? ?? '',
      timestamp:
          DateTime.tryParse(j['created_at'] as String? ?? '') ?? DateTime.now(),
      serverId: j['id'] as String? ?? j['message_id'] as String?,
      rating: (j['rating'] as num?)?.toInt(),
      attachments: [
        for (final a in j['attachments'] as List<dynamic>? ?? const [])
          if (ChatAttachment.fromJson(a) case final picture?) picture,
      ],
      blocks: ChatBlock.listFromJson(j['blocks']),
    );
  }

  // ---------------------------------------------------------------------------
  // Lifecycle
  // ---------------------------------------------------------------------------

  final _activeCancelTokens = <CancelToken>{};

  void dispose() {
    for (final token in _activeCancelTokens) {
      token.cancel('SynkoraClient disposed');
    }
    _activeCancelTokens.clear();
    _dio.close();
  }
}
