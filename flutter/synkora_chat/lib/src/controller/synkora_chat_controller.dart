import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:ui' show Locale;

import 'package:flutter/foundation.dart';
import 'package:path_provider/path_provider.dart';

import '../cache/cache_database.dart';
import '../cache/local_cache.dart';
import '../client/blocks.dart';
import '../client/models.dart';
import '../client/synkora_client.dart';
import '../l10n/synkora_chat_strings.dart';

/// How long before an inactive session is automatically closed.
const _kInactivityDuration = Duration(hours: 1);

// After a dropped connection: how often and how long to look for the saved reply.
const _kRecoverAttempts = 3;
const _kRecoverInterval = Duration(seconds: 2);

/// Public state API for the chat. Extend ChangeNotifier so any Flutter
/// widget can listen with ListenableBuilder or AnimatedBuilder.
class SynkoraChatController extends ChangeNotifier {
  final SynkoraClient _client;
  late final LocalCache _cache;

  /// Text the controller itself puts in the conversation (support hand-off notices).
  /// [SynkoraChatWidget] keeps it in step with its own language.
  SynkoraChatStrings strings = SynkoraChatStrings.en;

  /// Language the chat runs in, as a BCP-47 tag, or null if none was set.
  String? get language => _client.language;

  String? userId;
  final String? sessionId;

  /// Whether to open on the start screen instead of the last conversation
  /// (which stays in the list of past chats). Left null, the assistant layout
  /// opens on its start screen and the classic layout on the last
  /// conversation.
  final bool? startWithNewChat;

  /// The layout the widget was told to show, when not the one in the widget's
  /// own settings. [SynkoraChatWidget] sets it from its `layout`.
  SynkoraChatLayout? layoutOverride;
  WidgetUser? user;
  String? userHash;

  SynkoraChatController({
    required SynkoraClient client,
    this.userId,
    this.sessionId,
    this.user,
    this.userHash,
    String? identityToken,
    this.startWithNewChat,
    CacheDatabase? cacheDatabase,
  }) : _client = client {
    _cache = LocalCache(cacheDatabase ?? CacheDatabase());
    _client.setIdentity(
        userId: user?.id ?? userId, userHash: userHash, token: identityToken);
  }

  /// Refresh the identified user / identity proof after construction — e.g. when
  /// your app fetches a fresh userHash or identityToken asynchronously, after the
  /// controller (and [SynkoraChatWidget]) were already built once.
  ///
  /// Without calling this, a rebuilt [SynkoraChatWidget] with new userHash/
  /// identityToken/user/userId props is NOT picked up: the controller — and the
  /// underlying [SynkoraClient]'s stored identity headers — otherwise keep
  /// whatever was passed in at the very first build, indefinitely, since
  /// [userHash] and identityToken are otherwise only ever set once in the
  /// constructor. [SynkoraChatWidget] calls this automatically via
  /// didUpdateWidget when it owns the controller; call it yourself if you
  /// construct and own a [SynkoraChatController] directly.
  void updateIdentity({
    WidgetUser? user,
    String? userId,
    String? userHash,
    String? identityToken,
  }) {
    final oldIdentityKey = _identityKey;

    this.user = user;
    this.userId = userId;
    this.userHash = userHash;
    _client.setIdentity(
        userId: user?.id ?? userId, userHash: userHash, token: identityToken);

    // SECURITY: if this controller is being reused for a different person
    // (e.g. the host app didn't rebuild it fresh across a logout/login), the
    // in-memory _messages list may still hold the previous identity's chat.
    // The local cache is scoped by identityKey so it can't cross-contaminate
    // on disk, but the already-loaded in-memory state must be dropped and
    // reloaded for the new identity too -- never let it carry over as-is.
    if (_identityKey != oldIdentityKey) {
      _inactivityTimer?.cancel();
      _inactivityTimer = null;
      _handoffPollTimer?.cancel();
      _handoffPollTimer = null;
      _seenOperatorMsgIds.clear();
      _messages = [];
      _conversationId = null;
      _isHandoffActive = false;
      _pendingApproval = null;
      _sessions = [];
      _notify();
      unawaited(init());
    }
  }

  /// Runs the chat in [locale]: widget text is loaded in that language, the agent
  /// answers in it by default, and system notices use [strings] (the built-in table
  /// for the language unless you pass your own).
  ///
  /// Safe to call before or after [init]; if the language changes once the config
  /// is loaded, the config is fetched again so translated text appears.
  void setLocale(Locale locale, {SynkoraChatStrings? strings}) {
    final tag = locale.toLanguageTag();
    final changed = _client.language != tag;
    final newStrings = strings ?? SynkoraChatStrings.forLocale(locale);
    final stringsChanged = !identical(this.strings, newStrings);
    _client.language = tag;
    _client.strings = newStrings;
    this.strings = newStrings;
    if (changed && _config != null) unawaited(_reloadConfig());
    if (changed || stringsChanged) _notify();
  }

  Future<void> _reloadConfig() async {
    final requested = _client.language;
    try {
      final fresh = await _client.loadConfig();
      // A newer language may have been chosen while this was loading.
      if (_disposed || _client.language != requested) return;
      _config = fresh;
      _notify();
    } catch (_) {
      // Keep showing the text we already have; the next init() retries.
    }
  }

  /// Resolves the identity that scopes the local message cache. Falls back to
  /// [sessionId] for unidentified chats, and finally to a constant so cache
  /// operations always have a stable key. See LocalCache's class doc.
  String get _identityKey => user?.id ?? userId ?? sessionId ?? 'anon';

  // ---------------------------------------------------------------------------
  // Programmatic message trigger (for external button-driven sends)
  // ---------------------------------------------------------------------------

  final _messageTriggerController = StreamController<String>.broadcast();

  /// Stream the widget listens to for externally-triggered messages.
  Stream<String> get messageTriggerStream => _messageTriggerController.stream;

  /// Send a message programmatically — e.g. from a button outside the widget.
  /// When [SynkoraChatWidget] is used, it also switches the view to the chat screen.
  /// No-ops if [text] is blank or if already streaming.
  ///
  /// With [newSession] the message opens its own conversation instead of being
  /// added to the one on screen (e.g. a refund request sent from another page).
  Future<void> triggerMessage(String text, {bool newSession = false}) async {
    if (text.trim().isEmpty || _isStreaming) return;
    if (newSession) await startNewSession();
    _messageTriggerController.add(text);
  }

  // ---------------------------------------------------------------------------
  // State
  // ---------------------------------------------------------------------------

  List<ChatMessage> _messages = [];
  bool _isStreaming = false;
  bool _isLoading = false;
  String? _conversationId;
  WidgetConfig? _config;
  String? _error;
  String? _lastMessage; // for retry

  // Sessions list
  List<WidgetSession> _sessions = [];
  bool _sessionsLoading = false;

  // When true, the next send() creates a new session instead of resuming
  bool _forceNewOnNextSend = false;

  // Handoff / approval state
  bool _isHandoffActive = false;
  ApprovalRequiredEvent? _pendingApproval;
  Timer? _handoffPollTimer;
  final Set<String> _seenOperatorMsgIds = {};

  // Throttle streaming renders to ~20fps so MarkdownBody doesn't re-parse
  // the growing content on every chunk (which is O(n²) over a full response).
  // Chunks still accumulate in the StringBuffer every call; only notifyListeners
  // is gated. Flushed immediately on DoneEvent/ErrorEvent so final state is instant.
  Timer? _renderFlushTimer;

  // Pre-chat form collected values (name, email, phone)
  String? _preChatName;
  String? _preChatEmail;
  String? _preChatPhone;
  bool _preChatSubmitted = false;

  // Inactivity timer
  Timer? _inactivityTimer;

  List<ChatMessage> get messages => List.unmodifiable(_messages);
  bool get isStreaming => _isStreaming;
  bool get isLoading => _isLoading;
  String? get conversationId => _conversationId;
  WidgetConfig? get config => _config;

  /// What the agent is doing for the current reply (searching, using a tool),
  /// newest last. Filled in the assistant layout; cleared when a reply starts.
  List<AgentStep> get activity => List.unmodifiable(_activity);
  List<AgentStep> _activity = const [];

  /// What the agent did for the finished assistant message [messageId], kept
  /// above its answer. Empty for replies without steps.
  List<AgentStep> stepsFor(String messageId) => _steps[messageId] ?? const [];
  final Map<String, List<AgentStep>> _steps = {};
  int _replyCount = 0;

  bool get _assistantLayout =>
      (layoutOverride ?? _config?.theme.layout) == SynkoraChatLayout.assistant;

  /// Pages of the host app this user can open; see [setPages].
  List<SitePage> get pages => _pages;
  List<SitePage> _pages = const [];

  /// Tell the assistant which pages of your app it may link to (e.g. after the
  /// user's permissions change). Invalid entries are dropped; at most 100 kept.
  void setPages(List<SitePage> pages) {
    _pages = List.unmodifiable(pages.where((p) => p.isValid).take(100));
  }

  // ---------------------------------------------------------------------------
  // Topics: which ones the user has switched from how they come (a chip
  // hidden, a "more" one shown), kept on this device
  // ---------------------------------------------------------------------------

  List<String> _switchedTopics = const [];
  List<String> get switchedTopics => _switchedTopics;

  /// Whether [category] shows as a chip.
  bool isTopicPinned(AssistantCategory category) =>
      !category.more != _switchedTopics.contains(category.id);

  void toggleTopic(String id) {
    _switchedTopics = _switchedTopics.contains(id)
        ? [..._switchedTopics.where((t) => t != id)]
        : [..._switchedTopics, id];
    _notify();
    unawaited(_saveTopics());
  }

  Future<File?> _topicsFile() async {
    try {
      final dir = await getApplicationSupportDirectory();
      final name = _client.widgetKey.replaceAll(RegExp(r'[^A-Za-z0-9]'), '');
      return File(
          '${dir.path}/synkora_topics_${name.length > 24 ? name.substring(0, 24) : name}.json');
    } catch (_) {
      return null; // no storage here (e.g. tests): kept for this run only
    }
  }

  Future<void> _loadTopics() async {
    try {
      final file = await _topicsFile();
      if (file == null || !await file.exists()) return;
      final list = jsonDecode(await file.readAsString());
      if (list is List) {
        _switchedTopics = [
          for (final id in list)
            if (id is String) id
        ];
        _notify();
      }
    } catch (_) {}
  }

  Future<void> _saveTopics() async {
    try {
      final file = await _topicsFile();
      await file?.writeAsString(jsonEncode(_switchedTopics));
    } catch (_) {}
  }

  void _addStep(String label, {String? key}) {
    final clean = label
        .replaceFirst(RegExp(r'^[^\p{L}\p{N}]+', unicode: true), '')
        .replaceFirst(RegExp(r'\.{3}$'), '…')
        .trim();
    if (clean.isEmpty) return;
    // The same thing again (e.g. two tool searches in a row) stays one step
    if (_activity.isNotEmpty && _activity.last.label == clean) {
      _activity = [
        ..._activity.take(_activity.length - 1),
        AgentStep(label: clean, key: key)
      ];
      _notify();
      return;
    }
    _activity = [
      // a plain status is over once the next step starts
      for (final step in _activity) step.key == null ? step.finished() : step,
      AgentStep(label: clean, key: key),
    ];
    _notify();
  }

  void _finishStep(String key, {bool failed = false}) {
    _activity = [
      for (final step in _activity)
        step.key == key ? step.finished(failed: failed) : step
    ];
    _notify();
  }

  String? get error => _error;
  bool get isHandoffActive => _isHandoffActive;
  ApprovalRequiredEvent? get pendingApproval => _pendingApproval;
  bool get hasConversationContent =>
      _messages.any((m) => m.content.trim().isNotEmpty);

  /// Whether the pre-chat form should be shown.
  /// True when: form is enabled in config, user is not already identified,
  /// and the form hasn't been submitted/skipped yet in this session.
  bool get shouldShowPreChatForm {
    if (_preChatSubmitted) return false;
    final formConfig = _config?.preChatForm;
    if (formConfig == null || !formConfig.enabled) return false;
    // If user is already identified via userId/user, skip the form
    if (userId != null || user != null) return false;
    return true;
  }

  bool get preChatSubmitted => _preChatSubmitted;

  List<WidgetSession> get sessions => List.unmodifiable(_sessions);
  bool get sessionsLoading => _sessionsLoading;

  /// Whether past conversations can be listed: only for a known user.
  bool get canListSessions => (user?.id ?? userId) != null;

  /// True when the current conversation is closed (read-only).
  bool get isCurrentSessionClosed {
    if (_conversationId == null) return false;
    try {
      final session = _sessions.firstWhere((s) => s.id == _conversationId);
      return !session.isActive;
    } catch (_) {
      return false;
    }
  }

  // ---------------------------------------------------------------------------
  // Init: load config + local cache + server history in parallel
  // ---------------------------------------------------------------------------

  Future<void> init() async {
    unawaited(_loadTopics());
    _isLoading = true;
    _error = null;
    _notify();
    // Known before anything is loaded: asked for, or the layout was given.
    final knownLayout = layoutOverride;
    final onStartScreen = startWithNewChat ??
        (knownLayout == null
            ? null
            : knownLayout == SynkoraChatLayout.assistant);
    if (onStartScreen == true) return _initOnStartScreen();

    try {
      // Clean up messages stuck mid-stream from a previous session
      await _cache.cleanupIncomplete(_client.widgetKey, _identityKey);

      // The local copy gives instant display. It waits for the widget's
      // settings when only they say whether the last conversation is shown.
      final cached = await _cache.loadMessages(_client.widgetKey, _identityKey);
      if (onStartScreen == false) {
        _messages = List.from(cached);
        _notify();
      }

      // Fetch config + session list + server history in parallel
      final historyUserId = user?.id ?? userId;
      final futures = <Future>[
        _client.loadConfig(),
        _client.loadHistoryBundle(userId: historyUserId, sessionId: sessionId),
        if (historyUserId != null) _client.listSessions(userId: historyUserId),
      ];
      final results = await Future.wait(futures);

      _config = results[0] as WidgetConfig;
      if (historyUserId != null && results.length > 2) {
        _sessions = results[2] as List<WidgetSession>;
      }

      // The assistant layout opens on its start screen unless told otherwise.
      if (onStartScreen == null && _assistantLayout) {
        _messages = [];
        _conversationId = null;
        _forceNewOnNextSend = true;
        return;
      }
      if (onStartScreen == null) _messages = List.from(cached);

      // The server's history replaces the cached copy. Merging the two by id kept
      // every message twice: a message sent from this device is cached under a
      // local id ('local_…', 'streaming_…') and comes back under its server id.
      final history = results[1] as WidgetChatHistory;
      _conversationId = history.conversationId ?? _conversationId;
      final serverMessages = history.messages;
      if (serverMessages.isNotEmpty) {
        await _showServerMessages(serverMessages);
      }

      // Auto-open the most recent active session if we don't have a conversation yet
      if (_conversationId == null && _sessions.isNotEmpty) {
        final mostRecent = _sessions.first;
        if (mostRecent.isActive) {
          _conversationId = mostRecent.id;
          _resetInactivityTimer();
        }
      }
    } catch (e) {
      _error = e.toString();
    } finally {
      _isLoading = false;
      _notify();
    }
  }

  /// Opening on the start screen: nothing of the last conversation is loaded
  /// (it stays in the list of past chats) and the first message opens a new one.
  Future<void> _initOnStartScreen() async {
    _messages = [];
    _conversationId = null;
    _forceNewOnNextSend = true;
    try {
      final historyUserId = user?.id ?? userId;
      final results = await Future.wait<dynamic>([
        _client.loadConfig(),
        if (historyUserId != null) _client.listSessions(userId: historyUserId),
      ]);
      _config = results[0] as WidgetConfig;
      if (results.length > 1) _sessions = results[1] as List<WidgetSession>;
    } catch (e) {
      _error = e.toString();
    } finally {
      _isLoading = false;
      _notify();
    }
  }

  // ---------------------------------------------------------------------------
  // Send
  // ---------------------------------------------------------------------------

  /// Send [text]. A [quiet] message (an answer to a confirmation card) gets no
  /// chat bubble of its own.
  /// [attachments]: pictures to go with the message; with one, [text] may be
  /// empty.
  Future<void> send(String text,
      {bool quiet = false,
      List<ChatAttachment> attachments = const []}) async {
    if (_isStreaming || (text.trim().isEmpty && attachments.isEmpty)) return;
    _lastMessage = text;
    _error = null;
    _resetInactivityTimer();

    // Optimistic: render user message + streaming placeholder in one frame before
    // any async work so the UI responds instantly on tap.
    final userMsg = ChatMessage(
      id: 'local_${DateTime.now().millisecondsSinceEpoch}',
      role: MessageRole.user,
      content: text,
      timestamp: DateTime.now(),
      attachments: attachments,
    );
    // Unique even for two replies in the same millisecond (steps and cards are kept by id)
    final streamingId =
        'streaming_${DateTime.now().millisecondsSinceEpoch}_${_replyCount++}';
    final streamingMsg = ChatMessage(
      id: streamingId,
      role: MessageRole.assistant,
      content: '',
      timestamp: DateTime.now(),
      isStreaming: true,
    );
    _messages = quiet
        ? [..._messages, streamingMsg]
        : [..._messages, userMsg, streamingMsg];
    _isStreaming = true;
    _activity = const [];
    _notify(); // immediate — user sees their message + dots in the same frame

    // Persist user message to local cache async — non-blocking, cache is not
    // the source of truth (server history is fetched on reload).
    if (!quiet) {
      unawaited(
        _cache.upsertMessage(
          _client.widgetKey,
          _identityKey,
          userMsg,
          convId: _conversationId,
        ),
      );
    }

    final buffer = StringBuffer();

    try {
      // If only userId is provided (no WidgetUser), synthesise a minimal user
      // context so the API stamps external_user_id + source on the conversation.
      // If pre-chat form was filled, include name from form.
      final effectiveUser = user ??
          (userId != null ? WidgetUser(id: userId!, name: _preChatName) : null);

      final shouldForceNew = _forceNewOnNextSend;
      _forceNewOnNextSend = false;

      final pages = _assistantLayout ? _pages : const <SitePage>[];
      final stream = attachments.isEmpty
          ? _client.sendMessage(
              text,
              conversationId: _conversationId,
              sessionId: sessionId,
              user: effectiveUser,
              userHash: userHash,
              forceNew: shouldForceNew,
              userEmail: _preChatEmail,
              userPhone: _preChatPhone,
              pages: pages,
            )
          : _client.sendMessageWithPictures(
              text,
              attachments,
              conversationId: _conversationId,
              sessionId: sessionId,
              user: effectiveUser,
              userHash: userHash,
              forceNew: shouldForceNew,
              userEmail: _preChatEmail,
              userPhone: _preChatPhone,
              pages: pages,
            );

      await for (final event in stream) {
        if (event is TextChunkEvent) {
          buffer.write(event.content);
          // Throttle renders to ~20fps: schedule one UI update per 50ms window.
          // Chunks still accumulate in the buffer on every call — only the
          // notifyListeners/rebuild is gated so MarkdownBody re-parses at most
          // 20 times/sec instead of once per chunk (O(n) vs O(n²) total work).
          _renderFlushTimer ??= Timer(const Duration(milliseconds: 50), () {
            _renderFlushTimer = null;
            _updateStreamingMessage(streamingId, buffer.toString());
          });
        } else if (event is DoneEvent) {
          _countSavedUserText(text);
          // Cancel any pending throttled render — finalizeStreamingMessage
          // will render the complete content immediately below.
          _renderFlushTimer?.cancel();
          _renderFlushTimer = null;
          final isNewConversation = event.conversationId != null &&
              event.conversationId != _conversationId;
          _conversationId = event.conversationId ?? _conversationId;
          _resetInactivityTimer();
          if (_activity.isNotEmpty) {
            _steps[streamingId] = List.unmodifiable([
              for (final step in _activity) step.done ? step : step.finished(),
            ]);
          }
          _finalizeStreamingMessage(streamingId, buffer.toString(),
              serverId: event.messageId);
          if (isNewConversation) {
            // Refresh session list so the new session appears immediately
            unawaited(loadSessions());
          }
          await _cache.upsertMessage(
            _client.widgetKey,
            _identityKey,
            _messages.firstWhere((m) => m.id == streamingId),
            convId: _conversationId,
          );
        } else if (event is ErrorEvent) {
          _renderFlushTimer?.cancel();
          _renderFlushTimer = null;
          if (await _recoverReplyFromServer(text)) return;
          _removeMessage(streamingId);
          _error = event.message;
          _appendAssistantErrorMessage(event.message);
          _isStreaming = false;
          _notify();
          return;
        } else if (event is ApprovalRequiredEvent) {
          _renderFlushTimer?.cancel();
          _renderFlushTimer = null;
          _removeMessage(streamingId);
          _pendingApproval = event;
          _isStreaming = false;
          _notify();
          return;
        } else if (event is HandoffInitiatedEvent) {
          _renderFlushTimer?.cancel();
          _renderFlushTimer = null;
          _isHandoffActive = true;
          // Finalize any partial streaming content before handoff message
          if (buffer.isNotEmpty) {
            _finalizeStreamingMessage(streamingId, buffer.toString());
          } else {
            _removeMessage(streamingId);
          }
          // event.summary is the note written for the support agent; the user
          // reads the standard line instead.
          _appendSystemMessage(
            'handoff_${DateTime.now().millisecondsSinceEpoch}',
            strings.headerConnectedToSupport,
            MessageRole.operator,
          );
          _isStreaming = false;
          _notify();
          _startHandoffPolling();
          return;
        } else if (event is StatusEvent) {
          if (_assistantLayout) {
            _addStep(event.content);
          } else if (event.content.isNotEmpty) {
            // Status events are rare (one per tool/RAG call) — render immediately,
            // not subject to the chunk throttle.
            _updateStreamingMessage(streamingId, event.content);
          }
        } else if (event is ToolStatusEvent) {
          if (_assistantLayout) _onToolStatus(event);
        } else if (event is ConfirmationRequiredEvent) {
          // shown on a card under this answer
          _plans[streamingId] = event.plan;
          _notify();
        } else if (event is BlocksEvent) {
          // cards, a map, a progress list… shown with this answer
          _blocks[streamingId] =
              ChatBlock.merge(_blocks[streamingId] ?? const [], event.blocks);
          _notify();
        } else if (event is OperatorMessageEvent) {
          // Operator messages pushed via SSE during handoff (deduped by message_id).
          if (event.messageId.isNotEmpty &&
              !_seenOperatorMsgIds.contains(event.messageId)) {
            _seenOperatorMsgIds.add(event.messageId);
            _appendSystemMessage(
              event.messageId,
              event.content,
              MessageRole.operator,
            );
            _notify();
          }
        } else if (event is HandoffResolvedEvent) {
          _isHandoffActive = false;
          _stopHandoffPolling();
          _appendSystemMessage(
            'handoff_resolved_${DateTime.now().millisecondsSinceEpoch}',
            strings.supportSessionEnded,
            MessageRole.operator,
          );
          _notify();
        }
      }
    } catch (e) {
      _renderFlushTimer?.cancel();
      _renderFlushTimer = null;
      if (!await _recoverReplyFromServer(text)) {
        _removeMessage(streamingId);
        _error = e.toString();
        _appendAssistantErrorMessage(_error!);
      }
    } finally {
      _isStreaming = false;
      // a confirmed plan only follows the run that carries it out
      final planId = _activePlanId;
      if (planId != null && _plans[planId] != null) {
        _plans[planId] = _plans[planId]!.copyWith(finished: true);
      }
      _activePlanId = null;
      _runningPlanSteps.clear();
      _notify();
    }
  }

  /// The rich parts of the assistant message [messageId] (cards, a map, a
  /// progress list…): those that arrived with it here, else those the server
  /// saved with it.
  List<ChatBlock> blocksFor(String messageId) {
    final arrived = _blocks[messageId];
    if (arrived != null) return arrived;
    for (final message in _messages) {
      if (message.id == messageId) return message.blocks;
    }
    return const [];
  }

  final Map<String, List<ChatBlock>> _blocks = {};

  /// The confirmation card shown under the assistant message [messageId], if any.
  ChangePlan? planFor(String messageId) => _plans[messageId];
  final Map<String, ChangePlan> _plans = {};
  String? _activePlanId;
  final Map<String, int> _runningPlanSteps = {};

  /// Go ahead with the changes on the card under [messageId].
  Future<void> confirmPlan(String messageId) =>
      _answerPlan(messageId, confirmed: true);

  /// Make none of the changes on the card under [messageId].
  Future<void> cancelPlan(String messageId) =>
      _answerPlan(messageId, confirmed: false);

  /// The user rewrote the message on the card under [messageId].
  void editPlanMessage(String messageId, String text) {
    final plan = _plans[messageId];
    if (plan == null || plan.status != ChangePlanStatus.proposed) return;
    _plans[messageId] = plan.copyWith(message: text);
    _notify();
  }

  /// Whether [plan] can be confirmed: its message, if it has one, is not
  /// empty and within its limit.
  bool canConfirmPlan(ChangePlan plan) {
    if (!plan.drafted) return true;
    final text = plan.message.trim();
    return text.isNotEmpty &&
        (plan.messageLimit == 0 || plan.message.length <= plan.messageLimit);
  }

  Future<void> _answerPlan(String messageId, {required bool confirmed}) async {
    final plan = _plans[messageId];
    if (plan == null ||
        plan.status != ChangePlanStatus.proposed ||
        _isStreaming ||
        (confirmed && !canConfirmPlan(plan))) return;
    final message = plan.message.trim();
    _plans[messageId] = plan.copyWith(
        message: message,
        status: confirmed
            ? ChangePlanStatus.confirmed
            : ChangePlanStatus.cancelled);
    _notify();
    final send = this.send(
        '${confirmed ? 'Confirmed' : 'Cancelled'}: ${plan.title}'
        '${confirmed && message.isNotEmpty ? '\n\nMessage:\n$message' : ''}',
        quiet: true);
    if (confirmed) _activePlanId = messageId;
    await send;
  }

  /// The plan step a tool call carries out: the step number it starts with
  /// ("2. …"), or else the step that shares most of its words with the call's
  /// description. -1 when none.
  static int _planStepFor(ChangePlan plan, String description) {
    bool open(int i) => plan.steps[i].state == PlanStepState.pending;
    final numbered = RegExp(r'^\s*(\d+)[.):]\s*').firstMatch(description);
    if (numbered != null) {
      final index = int.parse(numbered.group(1)!) - 1;
      if (index >= 0 && index < plan.steps.length && open(index)) return index;
    }
    final words = _planWords(description);
    if (words.isEmpty) return -1;
    var best = -1;
    var bestScore = 0.0;
    for (var i = 0; i < plan.steps.length; i++) {
      if (!open(i)) continue;
      final stepWords = _planWords(plan.steps[i].text);
      if (stepWords.isEmpty) continue;
      final shared = words.where(stepWords.contains).length;
      final score = shared /
          (words.length < stepWords.length ? words.length : stepWords.length);
      if (score > bestScore) {
        best = i;
        bestScore = score;
      }
    }
    return bestScore >= 0.6 ? best : -1;
  }

  static List<String> _planWords(String text) => _planKey(text)
      .replaceFirst(RegExp(r'^\d+[.):]\s*'), '')
      .split(RegExp(r'[^\p{L}\p{N}]+', unicode: true))
      .where((w) => w.length > 2)
      .map((w) => w.replaceFirst(RegExp(r'(ing|ed|es|s)$'), ''))
      .toList();

  static String _planKey(String text) => text
      .replaceAll(RegExp(r'[`*_]'), '')
      .replaceAll(RegExp(r'\s+'), ' ')
      .replaceFirst(RegExp(r'[.\s]+$'), '')
      .trim()
      .toLowerCase();

  /// A tool call: a step of the confirmed plan ticks on its card; anything
  /// else joins the live step list. The step text is the agent's own
  /// description of the call, else the tool's.
  void _onToolStatus(ToolStatusEvent event) {
    final key = event.toolName;
    final planId = _activePlanId;
    final plan = planId == null ? null : _plans[planId];
    if (event.status == 'started') {
      if (plan != null) {
        final index = _planStepFor(plan, event.description);
        if (index >= 0) {
          _runningPlanSteps[key] = index;
          _setPlanStep(planId!, index, PlanStepState.running);
          return;
        }
      }
      _addStep(
          event.description.isNotEmpty
              ? event.description
              : key.replaceAll('_', ' '),
          key: key);
      return;
    }
    final failed = event.status == 'error';
    final index = _runningPlanSteps.remove(key);
    if (plan != null && index != null) {
      _setPlanStep(
          planId!, index, failed ? PlanStepState.failed : PlanStepState.done);
      return;
    }
    _finishStep(key, failed: failed);
  }

  void _setPlanStep(String planId, int index, PlanStepState state) {
    final plan = _plans[planId]!;
    _plans[planId] = plan.copyWith(steps: [
      for (var i = 0; i < plan.steps.length; i++)
        i == index ? plan.steps[i].copyWith(state) : plan.steps[i],
    ]);
    _notify();
  }

  /// Called when the user submits or skips the pre-chat form.
  void submitPreChatForm({String? name, String? email, String? phone}) {
    _preChatName = name?.trim().isEmpty == true ? null : name?.trim();
    _preChatEmail = email?.trim().isEmpty == true ? null : email?.trim();
    _preChatPhone = phone?.trim().isEmpty == true ? null : phone?.trim();
    _preChatSubmitted = true;
    _notify();
  }

  void retry() {
    if (_config == null) {
      init();
      return;
    }
    if (_lastMessage != null && !_isStreaming) {
      send(_lastMessage!);
    }
  }

  Future<void> clearSession() async {
    endReturn();
    if (_isStreaming) return;
    _leaveHandoff();
    _messages = [];
    _conversationId = null;
    _error = null;
    _lastMessage = null;
    await _cache.clearMessages(_client.widgetKey, _identityKey);
    _notify();
  }

  // ---------------------------------------------------------------------------
  // Private helpers
  // ---------------------------------------------------------------------------

  void _updateStreamingMessage(String id, String content) {
    _messages = _messages.map((m) {
      if (m.id == id) return m.copyWith(content: content);
      return m;
    }).toList();
    _notify();
  }

  void _finalizeStreamingMessage(String id, String content,
      {String? serverId}) {
    _messages = _messages.map((m) {
      if (m.id == id) {
        return m.copyWith(
            content: content, isStreaming: false, serverId: serverId);
      }
      return m;
    }).toList();
    _notify();
  }

  /// Rate one answer: 1 for a thumbs up, -1 for a thumbs down. Shown at once;
  /// put back if the server does not take it.
  Future<void> rateAnswer(String messageId, int rating) async {
    final index = _messages.indexWhere((m) => m.id == messageId);
    final conversation = _conversationId;
    if (index < 0 || conversation == null) return;
    final before = _messages[index];
    final serverId = before.serverId;
    if (serverId == null || before.rating == rating) return;
    _setRating(messageId, rating);
    final saved = await _client.rateAnswer(
        conversationId: conversation, messageId: serverId, rating: rating);
    if (!saved) _setRating(messageId, before.rating);
  }

  void _setRating(String messageId, int? rating) {
    _messages = [
      for (final m in _messages)
        if (m.id == messageId)
          ChatMessage(
              id: m.id,
              role: m.role,
              content: m.content,
              timestamp: m.timestamp,
              isStreaming: m.isStreaming,
              serverId: m.serverId,
              rating: rating)
        else
          m,
    ];
    _notify();
  }

  // Conversations the user was already asked about, so the survey shows once
  final Set<String> _surveyed = {};

  /// Whether to ask how satisfied the user is with this conversation: it has
  /// an answer, and they have not been asked about it yet.
  bool get canRateConversation {
    final conversation = _conversationId;
    return conversation != null &&
        !_surveyed.contains(conversation) &&
        !_isStreaming &&
        _messages.any((m) =>
            m.role == MessageRole.assistant &&
            !m.isStreaming &&
            m.serverId != null);
  }

  /// The user was shown the survey for this conversation (answered or not).
  void markConversationSurveyed() {
    final conversation = _conversationId;
    if (conversation != null) _surveyed.add(conversation);
  }

  /// The user's answer to the survey, 1 (very unhappy) to 5 (very happy).
  Future<bool> rateConversation(int score) async {
    final conversation = _conversationId;
    if (conversation == null) return false;
    _surveyed.add(conversation);
    return _client.rateConversation(conversationId: conversation, score: score);
  }

  void _removeMessage(String id) {
    _messages = _messages.where((m) => m.id != id).toList();
    _blocks.remove(id);
  }

  void _appendSystemMessage(String id, String content, MessageRole role) {
    _messages = [
      ..._messages,
      ChatMessage(
        id: id,
        role: role,
        content: content,
        timestamp: DateTime.now(),
      ),
    ];
  }

  /// Dismiss the pending approval (e.g. after user approves/rejects via a
  /// different channel, or the approval times out).
  void dismissApproval() {
    _pendingApproval = null;
    _notify();
  }

  /// Respond to a pending approval request. [decision] is 'approved' or 'rejected'.
  /// Calls the widget API endpoint, then clears the pending approval locally.
  Future<void> respondApproval(String approvalId, String decision) async {
    try {
      await _client.respondApproval(approvalId: approvalId, decision: decision);
    } catch (_) {
      // Non-fatal — still clear local state so the UI doesn't get stuck
    } finally {
      _pendingApproval = null;
      _notify();
    }
  }

  void _appendAssistantErrorMessage(String message) {
    final clean = message.replaceFirst('Exception: ', '').trim();
    if (clean.isEmpty) return;

    final last = _messages.isNotEmpty ? _messages.last : null;
    if (last != null &&
        last.role == MessageRole.assistant &&
        last.content == clean) {
      return;
    }

    _messages = [
      ..._messages,
      ChatMessage(
        id: 'error_${DateTime.now().millisecondsSinceEpoch}',
        role: MessageRole.assistant,
        content: clean,
        timestamp: DateTime.now(),
      ),
    ];
  }

  // ---------------------------------------------------------------------------
  // Sessions
  // ---------------------------------------------------------------------------

  /// Load sessions list from the server. Requires userId / user to be set.
  Future<void> loadSessions() async {
    final uid = user?.id ?? userId;
    if (uid == null) return;

    _sessionsLoading = true;
    _notify();

    try {
      final fetched = await _client.listSessions(userId: uid);
      _sessions = fetched;
    } catch (_) {
      // Non-fatal — leave existing list intact
    } finally {
      _sessionsLoading = false;
      _notify();
    }
  }

  /// Close the current session (or a specific session by ID).
  Future<void> closeSession([String? sessionId]) async {
    final uid = user?.id ?? userId;
    if (uid == null) return;

    final target = sessionId ?? _conversationId;
    if (target == null) return;
    if (target == _conversationId) endReturn();

    _inactivityTimer?.cancel();
    _inactivityTimer = null;

    await _client.closeSession(sessionId: target, userId: uid);

    // Update local sessions list; a chat closed before the list was loaded is
    // noted too, so it reads as closed straight away
    final now = DateTime.now();
    _sessions = _sessions.any((s) => s.id == target)
        ? [for (final s in _sessions) s.id == target ? s.closed() : s]
        : [
            WidgetSession(
                id: target,
                lastActivityAt: now,
                status: 'closed',
                createdAt: now,
                closedAt: now),
            ..._sessions,
          ];
    _notify();
  }

  /// Delete one of the user's chats. Deleting the open one starts a new chat.
  /// Returns whether the server deleted it.
  Future<bool> deleteSession(String sessionId) async {
    final uid = user?.id ?? userId;
    if (uid == null) return false;
    final ok = await _client.deleteSession(sessionId: sessionId, userId: uid);
    if (!ok) return false;
    _sessions = _sessions.where((s) => s.id != sessionId).toList();
    if (sessionId == _conversationId && !_isStreaming) {
      await startNewSession();
    } else {
      _notify();
    }
    return true;
  }

  /// Resume an existing session: sets conversation ID and loads its messages.
  Future<void> resumeSession(String conversationId) async {
    endReturn();
    if (_isStreaming) return;
    _leaveHandoff();
    _conversationId = conversationId;
    // A "new chat" pressed earlier must not split the resumed conversation.
    _forceNewOnNextSend = false;
    _messages = [];
    _error = null;
    _isLoading = true;
    _notify();

    try {
      final bundle = await _client.loadHistoryBundle(
        conversationId: conversationId,
      );
      // Prefer the bundle's conversation_id, but fall back to what we set
      if (bundle.conversationId != null) {
        _conversationId = bundle.conversationId;
      }
      await _showServerMessages(bundle.messages);
    } catch (_) {
      // Non-fatal — show empty chat, user can still send messages
    } finally {
      _isLoading = false;
      _notify();
    }
    _resetInactivityTimer();
  }

  /// Start a fresh session (clears current messages and conversation ID).
  Future<void> startNewSession() async {
    endReturn();
    if (_isStreaming) return;
    _leaveHandoff();
    _inactivityTimer?.cancel();
    _inactivityTimer = null;
    _messages = [];
    _conversationId = null;
    _error = null;
    _lastMessage = null;
    _forceNewOnNextSend = true;
    await _cache.clearMessages(_client.widgetKey, _identityKey);
    _notify();
  }

  /// The handoff belongs to one conversation. Leaving it (new chat, another
  /// chat opened, chat cleared) must not keep the "connected to support"
  /// banner and the hidden input on the next one.
  void _leaveHandoff() {
    _userTextsOnServer.clear(); // another conversation follows
    _isHandoffActive = false;
    _pendingApproval = null;
    _stopHandoffPolling();
  }

  /// How many times each text is known to be saved on the server as a user
  /// message of this conversation.
  final _userTextsOnServer = <String, int>{};

  bool Function(ChatMessage) _sameUserText(String text) =>
      (m) => m.role == MessageRole.user && m.content.trim() == text.trim();

  void _countSavedUserText(String text) => _userTextsOnServer.update(
        text.trim(),
        (count) => count + 1,
        ifAbsent: () => 1,
      );

  /// Show [serverMessages] as the conversation and make them the cached copy.
  Future<void> _showServerMessages(List<ChatMessage> serverMessages) async {
    _messages = List.of(serverMessages)
      ..sort((a, b) => a.timestamp.compareTo(b.timestamp));
    _userTextsOnServer.clear();
    for (final m in _messages) {
      if (m.role == MessageRole.user) _countSavedUserText(m.content);
    }
    await _cache.clearMessages(_client.widgetKey, _identityKey);
    await _cache.upsertMessages(
      _client.widgetKey,
      _identityKey,
      _messages,
      convId: _conversationId,
    );
  }

  /// The connection can drop while the reply is being written (the app went to
  /// the background). The server still finishes and saves the reply, so read
  /// the conversation back instead of showing an error. Returns true when the
  /// reply to [sentText] was found and is now on screen.
  Future<bool> _recoverReplyFromServer(String sentText) async {
    final conversationId = _conversationId;
    if (conversationId == null) return false;
    for (var attempt = 0; attempt < _kRecoverAttempts; attempt++) {
      if (attempt > 0) await Future<void>.delayed(_kRecoverInterval);
      try {
        final bundle = await _client.loadHistoryBundle(
          conversationId: conversationId,
        );
        final messages = bundle.messages;
        // The same text may have been sent and answered before (a second "yes").
        // The reply counts only when the server holds one more copy than it did.
        final sentAt = messages.lastIndexWhere(_sameUserText(sentText));
        final answered = messages.where(_sameUserText(sentText)).length >
                (_userTextsOnServer[sentText.trim()] ?? 0) &&
            messages.skip(sentAt + 1).any((m) => m.role != MessageRole.user);
        if (answered) {
          await _showServerMessages(messages);
          _error = null;
          _isStreaming = false;
          _notify();
          return true;
        }
      } catch (_) {
        // still offline: try again, then fall back to the error message
      }
    }
    return false;
  }

  void _resetInactivityTimer() {
    _inactivityTimer?.cancel();
    _inactivityTimer = Timer(_kInactivityDuration, () async {
      if (_conversationId != null) {
        await closeSession(_conversationId);
      }
    });
  }

  // ---------------------------------------------------------------------------
  // Handoff polling — fetches new operator messages every 4 seconds
  // ---------------------------------------------------------------------------

  void _startHandoffPolling() {
    _handoffPollTimer?.cancel();
    _handoffPollTimer = Timer.periodic(const Duration(seconds: 4), (_) {
      _pollForOperatorMessages();
    });
  }

  void _stopHandoffPolling() {
    _handoffPollTimer?.cancel();
    _handoffPollTimer = null;
    _seenOperatorMsgIds.clear();
  }

  Future<void> _pollForOperatorMessages() async {
    final convId = _conversationId;
    if (convId == null) return;
    try {
      final bundle = await _client.loadHistoryBundle(conversationId: convId);
      for (final msg in bundle.messages) {
        if (msg.role != MessageRole.operator) continue;
        if (_seenOperatorMsgIds.contains(msg.id)) continue;
        _seenOperatorMsgIds.add(msg.id);
        // Only append if not already in _messages
        if (!_messages.any((m) => m.id == msg.id)) {
          _messages = [..._messages, msg];
          _notify();
        }
      }
    } catch (_) {
      // Non-fatal — polling will retry on next tick
    }
  }

  // ---------------------------------------------------------------------------
  // Way back to the chat from a screen an answer opened
  // ---------------------------------------------------------------------------

  /// How long the way back is offered after an answer opened a screen.
  Duration returnExpiry = const Duration(minutes: 10);

  bool _awaitsReturn = false;
  bool _returnSheetOpen = false;
  bool _streamingWhenLeft = false;
  int _messagesWhenLeft = 0;
  Timer? _returnTimer;

  /// True from the moment a link in an answer opened a screen of the app until
  /// the user is back in the chat, the conversation ends or [returnExpiry]
  /// passes. [SynkoraChatReturnButton] shows only while this is true.
  bool get awaitsReturn => _awaitsReturn;

  /// True while the chat is open as a sheet over the screen.
  bool get isReturnSheetOpen => _returnSheetOpen;

  /// An answer arrived, or finished, while the chat was out of sight.
  bool get hasUnseenAnswer =>
      _awaitsReturn &&
      !_returnSheetOpen &&
      ((_streamingWhenLeft && !_isStreaming) ||
          _messages.length > _messagesWhenLeft);

  /// A link in an answer opened a screen of the app.
  void markSentToScreen() {
    _awaitsReturn = true;
    _noteLeft();
    _returnTimer?.cancel();
    _returnTimer = Timer(returnExpiry, endReturn);
    _notify();
  }

  /// Stops offering the way back.
  void endReturn() {
    _returnTimer?.cancel();
    _returnTimer = null;
    if (!_awaitsReturn) return;
    _awaitsReturn = false;
    _notify();
  }

  /// For [showSynkoraChatSheet].
  void setReturnSheetOpen(bool open) {
    if (_returnSheetOpen == open) return;
    _returnSheetOpen = open;
    if (!open) _noteLeft();
    _notify();
  }

  void _noteLeft() {
    _streamingWhenLeft = _isStreaming;
    _messagesWhenLeft = _messages.length;
  }

  // ---------------------------------------------------------------------------
  // Dispose
  // ---------------------------------------------------------------------------

  bool _disposed = false;

  /// notifyListeners() is unsafe to call once dispose() has run (it asserts
  /// in debug mode). updateIdentity() can now kick off an unawaited init()
  /// reload, and every other async method here resumes after awaits too --
  /// any of them may still be in flight when the owning widget is torn down
  /// (e.g. an account switch that disposes this controller mid-request).
  /// Route every notify through this guard instead of calling
  /// notifyListeners() directly.
  void _notify() {
    if (_disposed) return;
    notifyListeners();
  }

  @override
  void dispose() {
    // a floating button still offering the way back hears that it is over
    endReturn();
    _disposed = true;
    _returnTimer?.cancel();
    _inactivityTimer?.cancel();
    _handoffPollTimer?.cancel();
    _renderFlushTimer?.cancel();
    _messageTriggerController.close();
    _client.dispose();
    _cache.close();
    super.dispose();
  }
}
