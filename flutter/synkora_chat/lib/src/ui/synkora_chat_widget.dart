import 'dart:async';
import 'dart:math' as math;
import 'dart:ui' show PlatformDispatcher;

import 'package:flutter/material.dart';
import 'package:flutter/scheduler.dart';
import 'package:flutter/services.dart' show HapticFeedback;
import 'package:flutter_markdown/flutter_markdown.dart';
import 'package:lottie/lottie.dart';

import '../client/blocks.dart';
import '../client/models.dart';
import '../client/synkora_client.dart';
import '../controller/synkora_chat_controller.dart';
import '../l10n/synkora_chat_strings.dart';
import '../theme/chat_text_styles.dart';
import '../version.dart';
import 'attachment_picker.dart';
import 'chat_home.dart';
import 'markdown_segments.dart';
import 'message_bubble.dart';
// suggestion_chips.dart intentionally kept for custom emptyStateWidget use

part 'assistant_blocks.dart';
part 'assistant_layout.dart';
part 'assistant_messages.dart';
part 'page_opening.dart';
part 'return_button.dart';

// Brand palette
const _kTeal = Color(0xFF10717C);
const _kBg = Color(0xFFF5F7F8);
const _kPanel = Color(0xFFFFFFFF);
const _kInk = Color(0xFF1A1A2E);
const _kMuted = Color(0xFF94A3B8);
const _kBorder = Color(0x14000000);

// Main bottom-tab indexes
const _kTabHome = 0;
const _kTabChat = 1;

// Overlay views that sit above the tab UI (no bottom nav shown)
enum _OverlayView { none, chatMessages, preChatForm }

/// Drop-in chat widget. Place anywhere in your widget tree.
///
/// ```dart
/// SynkoraChatWidget(
///   widgetKey: 'wk_xxx',
///   baseUrl: 'https://your-synkora.com',
/// )
/// ```
class SynkoraChatWidget extends StatefulWidget {
  final String widgetKey;
  final String baseUrl;
  final String? userId;
  final String? sessionId;
  final WidgetUser? user;
  final String? userHash;
  final String? identityToken;
  final SynkoraChatController? controller;
  final Color? primaryColor;
  final VoidCallback? onClose;
  final Widget? emptyStateWidget;

  /// Called with the link when a link in an answer is tapped; your app then
  /// opens it. Leave null to have the chat open the pages in [pages] itself
  /// (see [SitePage.route]).
  final void Function(String href)? onLinkTap;

  /// Language of the chat. Fixed text switches to it (English and German are
  /// built in), widget text such as the title and suggested prompts is loaded
  /// in it, and the agent answers in it by default.
  ///
  /// Leave null to follow the host app's language.
  final Locale? locale;

  /// Your own text, for a language that is not built in or to reword a few
  /// strings. See [SynkoraChatStrings.custom].
  final SynkoraChatStrings? strings;

  /// Which layout to show. Leave null to use the widget's own setting
  /// (`layout` in its theme config); classic until that has loaded.
  final SynkoraChatLayout? layout;

  /// Pages of your app this user can open. In the assistant layout the agent
  /// links its answers to them, and only those links become buttons. Tapping
  /// one opens the page: the route named like the page's path, or what
  /// [SitePage.route] says. It goes on top of the chat, or with a
  /// [returnButton] in the chat's place (see [SynkoraChatReturn]). With
  /// [onLinkTap] your app opens it instead.
  ///
  /// A page of one record names the record's id in braces, for example
  /// `SitePage(path: '/trip_details/{id}', title: 'Trip details')`; a link to
  /// `/trip_details/2f6c…` then opens with that id in the path.
  final List<SitePage>? pages;

  /// The home screen of the assistant layout, shown before a chat starts: a
  /// greeting, starter questions as tiles, a help search and Home / Messages
  /// tabs. Give one to add the user's recent items or change its colour.
  final SynkoraChatHome? home;

  /// False: the assistant layout opens on its plain start screen, without the
  /// home screen.
  final bool showHome;

  /// Whether to open on the start screen instead of the last conversation;
  /// see [SynkoraChatController.startWithNewChat]. For the controller this
  /// widget builds; a [controller] of your own says it itself.
  final bool? startWithNewChat;

  /// The floating way back to the chat once an answer has opened a page: a
  /// button over every screen of your app that the user can drag, and drag
  /// away to close. Give a [SynkoraChatReturn] with the observer of your
  /// app's navigator to have it; leave null to go without.
  final SynkoraChatReturn? returnButton;

  /// Lets the user pick a picture for a message, where the widget's settings
  /// on the server allow pictures. The chat's own picker opens the phone's
  /// camera or photo library; pass your own to use another screen, or null to
  /// go without pictures.
  final SynkoraChatAttachmentPicker? pickAttachment;

  /// Draws the map of a rich answer with your app's own map (see
  /// [ChatMapBlock]). Without one the chat draws the route as a plain line.
  final SynkoraChatMapBuilder? mapBuilder;

  const SynkoraChatWidget({
    super.key,
    required this.widgetKey,
    required this.baseUrl,
    this.userId,
    this.sessionId,
    this.user,
    this.userHash,
    this.identityToken,
    this.controller,
    this.primaryColor,
    this.onClose,
    this.emptyStateWidget,
    this.onLinkTap,
    this.locale,
    this.strings,
    this.layout,
    this.pages,
    this.home,
    this.showHome = true,
    this.returnButton,
    this.pickAttachment = pickSynkoraChatImage,
    this.startWithNewChat,
    this.mapBuilder,
  }) : _overScreen = false;

  /// A second view of a chat that is already open, for [showSynkoraChatSheet]:
  /// it shows the controller's conversation as it is, without loading it again.
  const SynkoraChatWidget._overScreen({
    required this.widgetKey,
    required this.baseUrl,
    required SynkoraChatController this.controller,
    this.primaryColor,
    this.onClose,
    this.onLinkTap,
    this.locale,
    this.strings,
    this.layout,
    this.pages,
    this.mapBuilder,
    this.pickAttachment = pickSynkoraChatImage,
  })  : userId = null,
        sessionId = null,
        user = null,
        userHash = null,
        identityToken = null,
        emptyStateWidget = null,
        home = null,
        showHome = false,
        returnButton = null,
        startWithNewChat = null,
        _overScreen = true;

  final bool _overScreen;

  /// For tests: builds the controller of a widget that is given none, in
  /// place of the one that talks to the server.
  @visibleForTesting
  static SynkoraChatController Function(SynkoraChatWidget widget)?
      debugBuildController;

  @override
  State<SynkoraChatWidget> createState() => _SynkoraChatWidgetState();
}

class _SynkoraChatWidgetState extends State<SynkoraChatWidget>
    with _PageOpening {
  late SynkoraChatController _controller;

  @override
  SynkoraChatController get _chat => _controller;

  @override
  Route<dynamic>? _chatRoute;
  bool _ownsController = false;
  bool _resolvedInitialView = false;
  int _tabIndex = _kTabHome;
  _OverlayView _overlay = _OverlayView.none;
  final _inputController = TextEditingController();
  final _scrollController = ScrollController();
  final _focusNode = FocusNode();
  StreamSubscription<String>? _messageTriggerSub;

  bool _lastHandoffActive = false;
  bool _lastHadPendingApproval = false;

  // Deduplicate scroll callbacks — one per frame is enough.
  bool _scrollPending = false;

  // Cached formatted agent name — avoids string work on every streaming chunk.
  String? _lastAgentNameRaw;
  String _cachedAgentName = '';

  SynkoraChatStrings get _s => _controller.strings;

  @override
  void initState() {
    super.initState();
    if (widget.controller != null) {
      _controller = widget.controller!;
    } else {
      _ownsController = true;
      _controller = SynkoraChatWidget.debugBuildController?.call(widget) ??
          SynkoraChatController(
            client: SynkoraClient(
              widgetKey: widget.widgetKey,
              baseUrl: widget.baseUrl,
            ),
            userId: widget.user?.id ?? widget.userId,
            sessionId: widget.sessionId,
            user: widget.user,
            userHash: widget.userHash,
            identityToken: widget.identityToken,
            startWithNewChat: widget.startWithNewChat,
          );
    }
    // Before init(), so the first config request already asks for the right language.
    _syncLanguage(useContext: false);
    if (widget.layout != null) _controller.layoutOverride = widget.layout;
    if (widget.pages != null) _controller.setPages(widget.pages!);
    _controller.addListener(_onControllerUpdate);
    if (widget._overScreen) {
      // The chat underneath loaded this conversation and still listens for
      // messages the app sends; this view only shows it.
      _resolvedInitialView = true;
      if (_controller.hasConversationContent) {
        _tabIndex = _kTabChat;
        _overlay = _OverlayView.chatMessages;
      }
      return;
    }
    _controller.init();
    _messageTriggerSub = _controller.messageTriggerStream.listen(_sendPrompt);
  }

  // Whether this chat's screen was the one in front, last time we looked;
  // null before the first look.
  bool? _inFront;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    _syncLanguage();
    if (widget._overScreen) return;
    // In the chat, opened again or back from a screen an answer opened: the
    // way back is no longer needed.
    _chatRoute = ModalRoute.of(context);
    final inFront = _chatRoute?.isCurrent ?? true;
    if (inFront && _inFront != true) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (mounted && (_chatRoute?.isCurrent ?? true)) _endReturns();
      });
    }
    _inFront = inFront;
  }

  /// What a tapped link does, or null when nothing could open it.
  void Function(String href)? get _linkTap => widget.onLinkTap == null &&
          (widget._overScreen || _controller.pages.isEmpty)
      ? null
      : _openLink;

  /// The language this widget last gave the controller.
  String? _appliedLanguage;

  /// Tells the controller which language to run in: the [SynkoraChatWidget.locale]
  /// if one was given, otherwise the host app's language.
  void _syncLanguage({bool useContext = true}) {
    final explicit = widget.locale;
    // A controller the host already put in a language keeps it, unless this
    // widget was given a locale or strings of its own.
    if (!_ownsController &&
        explicit == null &&
        widget.strings == null &&
        _controller.language != null &&
        _controller.language != _appliedLanguage) {
      return;
    }
    final locale = explicit ??
        (useContext ? Localizations.maybeLocaleOf(context) : null) ??
        PlatformDispatcher.instance.locale;
    _controller.setLocale(locale, strings: widget.strings);
    _appliedLanguage = _controller.language;
  }

  @override
  void didUpdateWidget(covariant SynkoraChatWidget oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.locale != oldWidget.locale ||
        widget.strings != oldWidget.strings) {
      _syncLanguage();
    }
    if (widget.pages != null && widget.pages != oldWidget.pages) {
      _controller.setPages(widget.pages!);
    }
    if (widget.layout != oldWidget.layout) {
      _controller.layoutOverride = widget.layout;
    }
    // Only relevant when this widget owns the controller (built its own via
    // initState above) -- if the caller passed their own controller, they're
    // responsible for calling updateIdentity() themselves.
    if (_ownsController &&
        (widget.userHash != oldWidget.userHash ||
            widget.identityToken != oldWidget.identityToken ||
            widget.user != oldWidget.user ||
            widget.userId != oldWidget.userId)) {
      _controller.updateIdentity(
        user: widget.user,
        userId: widget.user?.id ?? widget.userId,
        userHash: widget.userHash,
        identityToken: widget.identityToken,
      );
    }
  }

  void _onControllerUpdate() {
    if (!_resolvedInitialView && !_controller.isLoading) {
      _resolvedInitialView = true;
      if (_controller.hasConversationContent) {
        _tabIndex = _kTabChat;
        _overlay = _OverlayView.chatMessages;
      }
      if (mounted) setState(() {});
    }

    final handoffChanged = _controller.isHandoffActive != _lastHandoffActive;
    final approvalChanged =
        (_controller.pendingApproval != null) != _lastHadPendingApproval;
    _lastHandoffActive = _controller.isHandoffActive;
    _lastHadPendingApproval = _controller.pendingApproval != null;

    if (!_scrollPending &&
        (_controller.messages.isNotEmpty ||
            handoffChanged ||
            approvalChanged)) {
      _scrollPending = true;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        _scrollPending = false;
        if (!mounted || !_scrollController.hasClients) return;
        final pos = _scrollController.position;
        final max = pos.maxScrollExtent;
        if (_controller.isStreaming) {
          // During streaming, jumpTo avoids overlapping 200ms animations
          // that pile up at chunk rate (~10–30 chunks/s) and cause jank.
          _scrollController.jumpTo(max);
        } else {
          _scrollController.animateTo(
            max,
            duration: const Duration(milliseconds: 200),
            curve: Curves.easeOut,
          );
        }
      });
    }
  }

  @override
  void dispose() {
    _messageTriggerSub?.cancel();
    _controller.removeListener(_onControllerUpdate);
    // A chat that sent the user to a screen is still open from the floating
    // button; the controller this widget built is then kept for it.
    final kept = _leaveToReturn(builtByChat: _ownsController);
    if (_ownsController && !kept) _controller.dispose();
    _inputController.dispose();
    _scrollController.dispose();
    _focusNode.dispose();
    super.dispose();
  }

  void _send() {
    final text = _inputController.text.trim();
    if (text.isEmpty || _controller.isStreaming) return;
    if (_controller.shouldShowPreChatForm) {
      _pendingSendText = text;
      _inputController.clear();
      setState(() => _overlay = _OverlayView.preChatForm);
      return;
    }
    setState(() {
      _tabIndex = _kTabChat;
      _overlay = _OverlayView.chatMessages;
    });
    _inputController.clear();
    _controller.send(text);
  }

  String? _pendingSendText;

  void _closeOverlay() {
    setState(() => _overlay = _OverlayView.none);
  }

  Future<void> _openSession(WidgetSession session) async {
    setState(() => _overlay = _OverlayView.chatMessages);
    await _controller.resumeSession(session.id);
  }

  Future<void> _newSession() async {
    await _controller.startNewSession();
    setState(() {
      _tabIndex = _kTabChat;
      _overlay = _OverlayView.chatMessages;
    });
  }

  Future<void> _closeSession(WidgetSession session) async {
    await _controller.closeSession(session.id);
    await _controller.loadSessions();
  }

  Future<void> _sendPrompt(String prompt) async {
    setState(() {
      _tabIndex = _kTabChat;
      _overlay = _OverlayView.chatMessages;
    });
    await _controller.send(prompt);
  }

  /// "New chat": the conversation on screen is kept under "Your conversations";
  /// the next message opens a new one. Nothing is deleted, so nothing to confirm.
  Future<void> _newChat() async {
    await _controller.startNewSession();
    if (mounted) setState(() => _overlay = _OverlayView.chatMessages);
  }

  Color get _primary =>
      widget.primaryColor ?? _controller.config?.theme.primaryColor ?? _kTeal;

  /// Returns black or white depending on the luminance of [bg].
  Color _onColor(Color bg) =>
      bg.computeLuminance() > 0.4 ? const Color(0xFF1A1A2E) : Colors.white;

  String _formatAgentName(String raw) {
    if (raw == _lastAgentNameRaw) return _cachedAgentName;
    _lastAgentNameRaw = raw;
    _cachedAgentName = raw
        .replaceAll('_', ' ')
        .split(' ')
        .map((w) => w.isEmpty ? w : '${w[0].toUpperCase()}${w.substring(1)}')
        .join(' ');
    return _cachedAgentName;
  }

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: _controller,
      builder: (context, _) {
        final config = _controller.config;
        final hasInitError = !_controller.isLoading &&
            config == null &&
            _controller.error != null;

        // Until the widget's settings arrive the layout is unknown: show a plain
        // screen rather than the classic one, so an assistant widget never
        // flashes the classic layout first.
        if (widget.layout == null && config == null && _controller.isLoading) {
          return const Scaffold(
            backgroundColor: Colors.white,
            body: Center(
              child: SizedBox(
                width: 22,
                height: 22,
                child: CircularProgressIndicator(
                    strokeWidth: 2, color: Color(0xFFCBD5E1)),
              ),
            ),
          );
        }
        final layout =
            widget.layout ?? config?.theme.layout ?? SynkoraChatLayout.classic;
        if (layout == SynkoraChatLayout.assistant) {
          return SynkoraChatStringsScope(
            strings: _controller.strings,
            child: _MapBuilderScope(
              builder: widget.mapBuilder,
              child: _AssistantLayout(
                controller: _controller,
                baseUrl: widget.baseUrl,
                // an app that builds its own controller gives the user there
                userName: widget.user?.name ?? _controller.user?.name,
                onClose: widget.onClose,
                onLinkTap: _linkTap,
                pages: _controller.pages,
                home: widget.showHome
                    ? widget.home ?? const SynkoraChatHome()
                    : null,
                askHowItWent: !widget._overScreen,
                pickAttachment: widget.pickAttachment,
              ),
            ),
          );
        }

        final isOverlay = _overlay != _OverlayView.none;
        final inMessages = _overlay == _OverlayView.chatMessages;
        final showInputBar = inMessages &&
            !_controller.isCurrentSessionClosed &&
            !_controller.isHandoffActive &&
            _controller.pendingApproval == null;
        final showHandoff = inMessages && _controller.isHandoffActive;

        return SynkoraChatStringsScope(
          strings: _controller.strings,
          child: Scaffold(
            backgroundColor: _kBg,
            appBar: _buildAppBar(config),
            bottomNavigationBar: isOverlay
                ? null
                : _BottomNav(
                    currentIndex: _tabIndex,
                    primaryColor: _primary,
                    onTap: (i) {
                      if (i == _kTabChat) _controller.loadSessions();
                      setState(() => _tabIndex = i);
                    },
                  ),
            body: hasInitError
                ? _ConnectionErrorState(
                    message: _controller.error!,
                    baseUrl: widget.baseUrl,
                    onRetry: _controller.retry,
                    primaryColor: _primary,
                  )
                : Column(
                    children: [
                      Expanded(
                        child: _controller.isLoading
                            ? _LoadingIndicator(primaryColor: _primary)
                            : _buildBody(config),
                      ),
                      if (showInputBar)
                        _InputBar(
                          controller: _inputController,
                          focusNode: _focusNode,
                          placeholder: _placeholderFor(config),
                          primaryColor: _primary,
                          isStreaming: _controller.isStreaming,
                          onSend: _send,
                          agentName: _formatAgentName(config?.agentName ?? ''),
                        ),
                      if (showHandoff) const _HandoffFooter(),
                    ],
                  ),
          ),
        );
      },
    );
  }

  PreferredSizeWidget _buildAppBar(WidgetConfig? config) {
    final agentName = _formatAgentName(config?.agentName ?? '');
    final fg = _onColor(_primary);
    final fgSubtle = fg.withValues(alpha: 0.65);
    final isOverlay = _overlay != _OverlayView.none;

    return AppBar(
      backgroundColor: _primary,
      foregroundColor: fg,
      elevation: 0,
      toolbarHeight: 60,
      automaticallyImplyLeading: false,
      leading: isOverlay
          ? IconButton(
              icon: Icon(Icons.arrow_back, color: fg),
              onPressed: _closeOverlay,
            )
          : null,
      title: Row(
        children: [
          _AppBarAvatar(
            avatarUrl: config?.agentAvatarUrl,
            primaryColor: _primary,
            foregroundColor: fg,
          ),
          const SizedBox(width: 10),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              mainAxisAlignment: MainAxisAlignment.center,
              children: [
                Text(
                  agentName,
                  overflow: TextOverflow.ellipsis,
                  style: ChatTextStyles.txtStyleSemiB16.copyWith(color: fg),
                ),
                Text(
                  _appBarSubtitle,
                  style: ChatTextStyles.txtStyleRegular12
                      .copyWith(color: fgSubtle),
                ),
              ],
            ),
          ),
        ],
      ),
      actions: [
        // New chat — only shown inside a messages view
        if (_overlay == _OverlayView.chatMessages &&
            _controller.hasConversationContent)
          IconButton(
            icon: Icon(Icons.add_comment_outlined, color: fg),
            tooltip: _s.newChat,
            onPressed: _newChat,
          ),
        if (widget.onClose != null)
          IconButton(
            icon: Icon(Icons.close, color: fg),
            onPressed: widget.onClose,
          ),
      ],
    );
  }

  /// The configured placeholder, or the translated default when none was set
  /// (the server sends an empty one, older configs the English default).
  String _placeholderFor(WidgetConfig? config) {
    final configured = config?.theme.placeholder;
    if (configured == null ||
        configured.isEmpty ||
        configured == WidgetTheme.defaults.placeholder) {
      return _s.messagePlaceholder;
    }
    return configured;
  }

  String get _appBarSubtitle {
    if (_overlay == _OverlayView.preChatForm) return _s.headerBeforeWeStart;
    if (_overlay == _OverlayView.chatMessages) {
      if (_controller.isHandoffActive) return _s.headerConnectedToSupport;
      if (_controller.pendingApproval != null)
        return _s.headerWaitingForApproval;
      if (_controller.hasConversationContent) return _s.headerOnline;
      return _s.headerReadyToChat;
    }
    if (_tabIndex == _kTabChat) return _s.headerYourConversations;
    return _s.headerWelcome;
  }

  Widget _buildBody(WidgetConfig? config) {
    // Overlay views take priority
    if (_overlay == _OverlayView.chatMessages) {
      return _buildChatView(config);
    }

    if (_overlay == _OverlayView.preChatForm) {
      return _PreChatFormScreen(
        config: _controller.config!.preChatForm,
        primaryColor: _primary,
        onSubmit: ({String? name, String? email, String? phone}) {
          _controller.submitPreChatForm(name: name, email: email, phone: phone);
          final pending = _pendingSendText;
          _pendingSendText = null;
          setState(() {
            _overlay = _OverlayView.none;
            _tabIndex = _kTabChat;
          });
          if (pending != null) _controller.send(pending);
        },
        onSkip: () {
          _controller.submitPreChatForm();
          final pending = _pendingSendText;
          _pendingSendText = null;
          setState(() {
            _overlay = _OverlayView.none;
            _tabIndex = _kTabChat;
          });
          if (pending != null) _controller.send(pending);
        },
      );
    }

    // Main tabs
    if (_tabIndex == _kTabHome) {
      // Find last ongoing (active) session for the home card
      final ongoingSession =
          _controller.sessions.where((s) => s.isActive).isNotEmpty
              ? _controller.sessions.firstWhere((s) => s.isActive)
              : (_controller.sessions.isNotEmpty
                  ? _controller.sessions.first
                  : null);

      return _HomeScreen(
        config: config,
        primaryColor: _primary,
        hasConversationContent: _controller.hasConversationContent,
        customBody: widget.emptyStateWidget,
        recentSession: ongoingSession,
        onStartChat: _newSession,
        onResumeSession: (s) => _openSession(s),
        onSuggestion: _sendPrompt,
      );
    }

    // Chat tab → sessions list
    return _SessionsScreen(
      sessions: _controller.sessions,
      isLoading: _controller.sessionsLoading,
      primaryColor: _primary,
      agentName: _formatAgentName(config?.agentName ?? _s.defaultAgentName),
      agentAvatarUrl: config?.agentAvatarUrl,
      onSessionTap: _openSession,
      onNewSession: _newSession,
      onSessionClose: _closeSession,
    );
  }

  Widget _buildChatView(WidgetConfig? config) {
    if (_controller.isCurrentSessionClosed) {
      return Column(
        children: [
          Expanded(
              child: _MessageList(
            messages: _controller.messages,
            scrollController: _scrollController,
            primaryColor: _primary,
            agentAvatarUrl: config?.agentAvatarUrl,
            agentName: _formatAgentName(config?.agentName ?? ''),
            onLinkTap: _linkTap,
          )),
          const _ChatClosedBanner(),
        ],
      );
    }

    if (_controller.messages.isEmpty) {
      return _ChatEmptyState(
        onOpenHome: () => setState(() => _tabIndex = _kTabHome),
        primaryColor: _primary,
      );
    }

    final hasPendingApproval = _controller.pendingApproval != null;
    final extraItems = hasPendingApproval ? 1 : 0;

    return ListView.builder(
      controller: _scrollController,
      padding: const EdgeInsets.only(top: 12, bottom: 12),
      itemCount: _controller.messages.length + extraItems,
      itemBuilder: (context, i) {
        final msgs = _controller.messages;
        if (hasPendingApproval && i == msgs.length) {
          final approval = _controller.pendingApproval!;
          return _ApprovalCard(
            event: approval,
            primaryColor: _primary,
            onApprove: () =>
                _controller.respondApproval(approval.approvalId, 'approved'),
            onReject: () =>
                _controller.respondApproval(approval.approvalId, 'rejected'),
          );
        }
        final msg = msgs[i];
        if (msg.content.isEmpty && !msg.isStreaming) {
          return const SizedBox.shrink();
        }
        final next = i + 1 < msgs.length ? msgs[i + 1] : null;
        final isLastInGroup = next == null || next.role != msg.role;
        // RepaintBoundary: non-streaming bubbles skip GPU repaint on every chunk.
        return RepaintBoundary(
          key: ValueKey(msg.id),
          child: MessageBubble(
            message: msg,
            primaryColor: _primary,
            agentAvatarUrl: config?.agentAvatarUrl,
            agentName: _formatAgentName(config?.agentName ?? ''),
            showAvatar: msg.role != MessageRole.user && isLastInGroup,
            onLinkTap: _linkTap,
          ),
        );
      },
    );
  }
}

// ---------------------------------------------------------------------------
// App bar avatar
// ---------------------------------------------------------------------------

class _AppBarAvatar extends StatelessWidget {
  final String? avatarUrl;
  final Color primaryColor;
  final Color foregroundColor;

  const _AppBarAvatar({
    this.avatarUrl,
    required this.primaryColor,
    required this.foregroundColor,
  });

  @override
  Widget build(BuildContext context) {
    if (avatarUrl != null && avatarUrl!.isNotEmpty) {
      return CircleAvatar(
        radius: 18,
        backgroundImage: NetworkImage(avatarUrl!),
        backgroundColor: foregroundColor.withValues(alpha: 0.15),
      );
    }
    return CircleAvatar(
      radius: 18,
      backgroundColor: foregroundColor.withValues(alpha: 0.15),
      child: Icon(Icons.auto_awesome, size: 16, color: foregroundColor),
    );
  }
}

// ---------------------------------------------------------------------------
// Home screen
// ---------------------------------------------------------------------------

class _HomeScreen extends StatelessWidget {
  final WidgetConfig? config;
  final Color primaryColor;
  final bool hasConversationContent;
  final Widget? customBody;
  final WidgetSession? recentSession;
  final VoidCallback onStartChat;
  final Future<void> Function(WidgetSession) onResumeSession;
  final void Function(String) onSuggestion;

  const _HomeScreen({
    required this.config,
    required this.primaryColor,
    required this.hasConversationContent,
    required this.customBody,
    required this.recentSession,
    required this.onStartChat,
    required this.onResumeSession,
    required this.onSuggestion,
  });

  String _greeting(SynkoraChatStrings s) {
    final raw = config?.theme.welcomeMessage ?? '';
    if (raw.isNotEmpty) return raw.split('\n').first.trim();
    return s.greetingFallback;
  }

  String _subGreeting(SynkoraChatStrings s) {
    final raw = config?.theme.welcomeMessage ?? '';
    final parts = raw.split('\n');
    if (parts.length > 1) return parts.skip(1).join('\n').trim();
    return s.subGreetingFallback;
  }

  String _relativeTime(DateTime dt, SynkoraChatStrings s) {
    final diff = DateTime.now().difference(dt);
    if (diff.inMinutes < 1) return s.now;
    if (diff.inMinutes < 60) return s.minutesAgo(diff.inMinutes);
    if (diff.inHours < 24) return s.hoursAgo(diff.inHours);
    if (diff.inDays == 1) return s.daysAgo(1);
    return s.daysAgo(diff.inDays);
  }

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final prompts = config?.suggestionPrompts ?? [];

    return SingleChildScrollView(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          // Gradient hero
          Container(
            padding: const EdgeInsets.fromLTRB(24, 32, 24, 40),
            decoration: BoxDecoration(
              gradient: LinearGradient(
                begin: Alignment.topCenter,
                end: Alignment.bottomCenter,
                colors: [
                  primaryColor,
                  primaryColor.withValues(alpha: 0.75),
                ],
              ),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  _greeting(s),
                  style: ChatTextStyles.txtStyleBold34
                      .copyWith(color: Colors.white, height: 1.15),
                ),
                const SizedBox(height: 4),
                Text(
                  _subGreeting(s),
                  style: ChatTextStyles.txtStyleBold34
                      .copyWith(color: Colors.white70, height: 1.15),
                ),
              ],
            ),
          ),

          // White content area
          Container(
            color: _kBg,
            padding: const EdgeInsets.fromLTRB(16, 0, 16, 24),
            child: Column(
              children: [
                // Pull cards up to overlap the hero slightly
                const SizedBox(height: 0),

                // Start new conversation card
                _HomeCard(
                  onTap: onStartChat,
                  child: Row(
                    children: [
                      Expanded(
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Text(
                              s.startNewConversation,
                              style: ChatTextStyles.txtStyleSemiB16
                                  .copyWith(color: _kInk),
                            ),
                            const SizedBox(height: 2),
                            Text(
                              s.replyTime,
                              style: ChatTextStyles.txtStyleRegular13
                                  .copyWith(color: _kMuted),
                            ),
                          ],
                        ),
                      ),
                      Icon(Icons.arrow_forward, color: primaryColor, size: 20),
                    ],
                  ),
                ),

                // Recent message card
                if (recentSession != null) ...[
                  const SizedBox(height: 10),
                  _HomeCard(
                    onTap: () => onResumeSession(recentSession!),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          s.recentMessage,
                          style: ChatTextStyles.txtStyleSemiB14
                              .copyWith(color: _kInk),
                        ),
                        const SizedBox(height: 8),
                        Row(
                          children: [
                            CircleAvatar(
                              radius: 16,
                              backgroundColor:
                                  primaryColor.withValues(alpha: 0.12),
                              child: Icon(Icons.auto_awesome,
                                  size: 14, color: primaryColor),
                            ),
                            const SizedBox(width: 10),
                            Expanded(
                              child: Text(
                                recentSession!.firstMessage ?? s.conversation,
                                maxLines: 1,
                                overflow: TextOverflow.ellipsis,
                                style: ChatTextStyles.txtStyleRegular13
                                    .copyWith(color: _kMuted),
                              ),
                            ),
                            const SizedBox(width: 8),
                            Text(
                              _relativeTime(recentSession!.lastActivityAt, s),
                              style: ChatTextStyles.txtStyleRegular12
                                  .copyWith(color: _kMuted),
                            ),
                          ],
                        ),
                      ],
                    ),
                  ),
                ],

                // Custom body OR FAQs / suggestions
                if (customBody != null) ...[
                  const SizedBox(height: 10),
                  customBody!,
                ] else if (prompts.isNotEmpty) ...[
                  const SizedBox(height: 10),
                  _HomeCard(
                    onTap: null,
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          s.faqs,
                          style: ChatTextStyles.txtStyleSemiB16
                              .copyWith(color: _kInk),
                        ),
                        const SizedBox(height: 12),
                        ...prompts.map((p) => _FaqRow(
                              prompt: p,
                              primaryColor: primaryColor,
                              onTap: () => onSuggestion(p.prompt),
                            )),
                      ],
                    ),
                  ),
                ],
              ],
            ),
          ),
        ],
      ),
    );
  }
}

class _HomeCard extends StatelessWidget {
  final Widget child;
  final VoidCallback? onTap;

  const _HomeCard({required this.child, required this.onTap});

  @override
  Widget build(BuildContext context) {
    return GestureDetector(
      onTap: onTap,
      child: Container(
        margin: const EdgeInsets.only(top: 10),
        padding: const EdgeInsets.all(16),
        decoration: BoxDecoration(
          color: _kPanel,
          borderRadius: BorderRadius.circular(16),
          boxShadow: const [
            BoxShadow(
              color: Color(0x0A000000),
              blurRadius: 10,
              offset: Offset(0, 2),
            ),
          ],
        ),
        child: child,
      ),
    );
  }
}

class _FaqRow extends StatelessWidget {
  final SuggestionPrompt prompt;
  final Color primaryColor;
  final VoidCallback onTap;

  const _FaqRow({
    required this.prompt,
    required this.primaryColor,
    required this.onTap,
  });

  @override
  Widget build(BuildContext context) {
    return Column(
      children: [
        InkWell(
          onTap: onTap,
          borderRadius: BorderRadius.circular(8),
          child: Padding(
            padding: const EdgeInsets.symmetric(vertical: 12),
            child: Row(
              children: [
                if (prompt.icon.isNotEmpty) ...[
                  Text(prompt.icon, style: ChatTextStyles.txtStyleRegular16),
                  const SizedBox(width: 10),
                ],
                Expanded(
                  child: Text(
                    prompt.title,
                    style:
                        ChatTextStyles.txtStyleRegular14.copyWith(color: _kInk),
                  ),
                ),
                Icon(Icons.chevron_right, color: _kMuted, size: 18),
              ],
            ),
          ),
        ),
        const Divider(height: 1, color: _kBorder),
      ],
    );
  }
}

// ---------------------------------------------------------------------------
// Sessions screen
// ---------------------------------------------------------------------------

class _SessionsScreen extends StatelessWidget {
  final List<WidgetSession> sessions;
  final bool isLoading;
  final Color primaryColor;
  final String agentName;
  final String? agentAvatarUrl;
  final Future<void> Function(WidgetSession) onSessionTap;
  final VoidCallback onNewSession;
  final Future<void> Function(WidgetSession) onSessionClose;

  const _SessionsScreen({
    required this.sessions,
    required this.isLoading,
    required this.primaryColor,
    required this.agentName,
    this.agentAvatarUrl,
    required this.onSessionTap,
    required this.onNewSession,
    required this.onSessionClose,
  });

  String _relativeTime(DateTime dt, SynkoraChatStrings s) {
    final diff = DateTime.now().difference(dt);
    if (diff.inMinutes < 1) return s.now;
    if (diff.inMinutes < 60) return s.minutesAgo(diff.inMinutes);
    if (diff.inHours < 24) return s.hoursAgo(diff.inHours);
    if (diff.inDays == 1) return s.daysAgo(1);
    if (diff.inDays < 7) return s.daysAgo(diff.inDays);
    final w = (diff.inDays / 7).floor();
    return s.weeksAgo(w);
  }

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    if (isLoading) {
      return const Center(child: CircularProgressIndicator());
    }

    if (sessions.isEmpty) {
      return Center(
        child: Column(
          mainAxisAlignment: MainAxisAlignment.center,
          children: [
            Icon(Icons.chat_bubble_outline, size: 48, color: _kMuted),
            const SizedBox(height: 16),
            Text(
              s.noPreviousSessions,
              style: ChatTextStyles.txtStyleSemiB14.copyWith(color: _kMuted),
            ),
            const SizedBox(height: 8),
            Text(
              s.startNewChatToBegin,
              style: ChatTextStyles.txtStyleRegular12.copyWith(color: _kMuted),
            ),
            const SizedBox(height: 24),
            FilledButton.icon(
              onPressed: onNewSession,
              style: FilledButton.styleFrom(
                backgroundColor: primaryColor,
                foregroundColor: Colors.white,
                shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(24)),
              ),
              icon: const Icon(Icons.add, size: 18),
              label: Text(s.newChat,
                  style: ChatTextStyles.txtStyleSemiB14
                      .copyWith(color: Colors.white)),
            ),
          ],
        ),
      );
    }

    return Stack(
      children: [
        ListView.builder(
          padding: const EdgeInsets.fromLTRB(16, 12, 16, 80),
          itemCount: sessions.length,
          itemBuilder: (context, i) {
            final session = sessions[i];
            return _SessionCard(
              session: session,
              primaryColor: primaryColor,
              agentName: agentName,
              agentAvatarUrl: agentAvatarUrl,
              timeLabel: _relativeTime(session.lastActivityAt, s),
              onTap: () => onSessionTap(session),
              onClose: session.isActive ? () => onSessionClose(session) : null,
            );
          },
        ),
        Positioned(
          bottom: 16,
          right: 16,
          child: FloatingActionButton.extended(
            onPressed: onNewSession,
            backgroundColor: primaryColor,
            foregroundColor: Colors.white,
            icon: const Icon(Icons.add, size: 20),
            label: Text(s.newChat,
                style: ChatTextStyles.txtStyleSemiB13
                    .copyWith(color: Colors.white)),
          ),
        ),
      ],
    );
  }
}

class _SessionCard extends StatelessWidget {
  final WidgetSession session;
  final Color primaryColor;
  final String agentName;
  final String? agentAvatarUrl;
  final String timeLabel;
  final VoidCallback onTap;
  final VoidCallback? onClose;

  const _SessionCard({
    required this.session,
    required this.primaryColor,
    required this.agentName,
    this.agentAvatarUrl,
    required this.timeLabel,
    required this.onTap,
    this.onClose,
  });

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    return GestureDetector(
      onTap: onTap,
      child: Container(
        margin: const EdgeInsets.only(bottom: 10),
        padding: const EdgeInsets.all(14),
        decoration: BoxDecoration(
          color: _kPanel,
          borderRadius: BorderRadius.circular(16),
          boxShadow: const [
            BoxShadow(
              color: Color(0x0A000000),
              blurRadius: 8,
              offset: Offset(0, 2),
            ),
          ],
        ),
        child: Row(
          children: [
            // Agent avatar
            agentAvatarUrl != null && agentAvatarUrl!.isNotEmpty
                ? CircleAvatar(
                    radius: 22,
                    backgroundImage: NetworkImage(agentAvatarUrl!),
                    backgroundColor: primaryColor.withValues(alpha: 0.12),
                  )
                : CircleAvatar(
                    radius: 22,
                    backgroundColor: primaryColor.withValues(alpha: 0.12),
                    child:
                        Icon(Icons.auto_awesome, size: 18, color: primaryColor),
                  ),
            const SizedBox(width: 12),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  // Agent name
                  Text(
                    agentName,
                    style:
                        ChatTextStyles.txtStyleSemiB14.copyWith(color: _kInk),
                  ),
                  const SizedBox(height: 2),
                  // Last message preview
                  Text(
                    session.firstMessage ?? s.conversation,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: ChatTextStyles.txtStyleRegular12
                        .copyWith(color: _kMuted),
                  ),
                  const SizedBox(height: 2),
                  Text(
                    session.isActive ? s.sessionActive : s.sessionClosed,
                    style: ChatTextStyles.txtStyleRegular12.copyWith(
                      color:
                          session.isActive ? const Color(0xFF22C55E) : _kMuted,
                    ),
                  ),
                ],
              ),
            ),
            Column(
              crossAxisAlignment: CrossAxisAlignment.end,
              children: [
                Text(
                  timeLabel,
                  style:
                      ChatTextStyles.txtStyleRegular12.copyWith(color: _kMuted),
                ),
                if (onClose != null) ...[
                  const SizedBox(height: 4),
                  GestureDetector(
                    onTap: onClose,
                    child: Text(
                      s.endSession,
                      style: ChatTextStyles.txtStyleSemiB12.copyWith(
                        color: const Color(0xFFE53935),
                      ),
                    ),
                  ),
                ],
              ],
            ),
          ],
        ),
      ),
    );
  }
}

// ---------------------------------------------------------------------------
// Pre-chat form
// ---------------------------------------------------------------------------

class _PreChatFormScreen extends StatefulWidget {
  final PreChatFormConfig config;
  final Color primaryColor;
  final void Function({String? name, String? email, String? phone}) onSubmit;
  final VoidCallback onSkip;

  const _PreChatFormScreen({
    required this.config,
    required this.primaryColor,
    required this.onSubmit,
    required this.onSkip,
  });

  @override
  State<_PreChatFormScreen> createState() => _PreChatFormScreenState();
}

class _PreChatFormScreenState extends State<_PreChatFormScreen> {
  final _nameCtrl = TextEditingController();
  final _emailCtrl = TextEditingController();
  final _phoneCtrl = TextEditingController();

  @override
  void dispose() {
    _nameCtrl.dispose();
    _emailCtrl.dispose();
    _phoneCtrl.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final cfg = widget.config;
    return SingleChildScrollView(
      padding: const EdgeInsets.fromLTRB(20, 24, 20, 24),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            s.headerBeforeWeStart,
            style: ChatTextStyles.txtStyleBoldB16.copyWith(color: _kInk),
          ),
          const SizedBox(height: 6),
          Text(
            s.preChatIntro,
            style: ChatTextStyles.txtStyleRegular13.copyWith(color: _kMuted),
          ),
          const SizedBox(height: 24),
          if (cfg.showName) ...[
            _FormField(
                label: s.nameLabel,
                controller: _nameCtrl,
                hint: s.nameHint,
                primaryColor: widget.primaryColor),
            const SizedBox(height: 14),
          ],
          if (cfg.showEmail) ...[
            _FormField(
              label: s.emailLabel,
              controller: _emailCtrl,
              hint: s.emailHint,
              keyboardType: TextInputType.emailAddress,
              primaryColor: widget.primaryColor,
            ),
            const SizedBox(height: 14),
          ],
          if (cfg.showPhone) ...[
            _FormField(
              label: s.phoneLabel,
              controller: _phoneCtrl,
              hint: '+1 555 000 0000',
              keyboardType: TextInputType.phone,
              primaryColor: widget.primaryColor,
            ),
            const SizedBox(height: 14),
          ],
          const SizedBox(height: 8),
          SizedBox(
            width: double.infinity,
            child: ElevatedButton(
              onPressed: () => widget.onSubmit(
                name: _nameCtrl.text,
                email: _emailCtrl.text,
                phone: _phoneCtrl.text,
              ),
              style: ElevatedButton.styleFrom(
                backgroundColor: widget.primaryColor,
                foregroundColor: Colors.white,
                padding: const EdgeInsets.symmetric(vertical: 14),
                shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(12)),
                elevation: 0,
              ),
              child: Text(
                s.startChatting,
                style: ChatTextStyles.txtStyleSemiB14
                    .copyWith(color: Colors.white),
              ),
            ),
          ),
          if (cfg.skippable) ...[
            const SizedBox(height: 10),
            Center(
              child: TextButton(
                onPressed: widget.onSkip,
                child: Text(
                  s.skip,
                  style:
                      ChatTextStyles.txtStyleRegular13.copyWith(color: _kMuted),
                ),
              ),
            ),
          ],
        ],
      ),
    );
  }
}

class _FormField extends StatelessWidget {
  final String label;
  final TextEditingController controller;
  final String hint;
  final TextInputType? keyboardType;
  final Color primaryColor;

  const _FormField({
    required this.label,
    required this.controller,
    required this.hint,
    this.keyboardType,
    required this.primaryColor,
  });

  @override
  Widget build(BuildContext context) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(label,
            style: ChatTextStyles.txtStyleSemiB12.copyWith(color: _kInk)),
        const SizedBox(height: 6),
        TextField(
          controller: controller,
          keyboardType: keyboardType,
          style: ChatTextStyles.txtStyleRegular14.copyWith(color: _kInk),
          decoration: InputDecoration(
            hintText: hint,
            hintStyle:
                ChatTextStyles.txtStyleRegular14.copyWith(color: _kMuted),
            filled: true,
            fillColor: _kBg,
            contentPadding:
                const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
            border: OutlineInputBorder(
              borderRadius: BorderRadius.circular(10),
              borderSide: const BorderSide(color: _kBorder),
            ),
            enabledBorder: OutlineInputBorder(
              borderRadius: BorderRadius.circular(10),
              borderSide: const BorderSide(color: _kBorder),
            ),
            focusedBorder: OutlineInputBorder(
              borderRadius: BorderRadius.circular(10),
              borderSide: BorderSide(color: primaryColor, width: 1.5),
            ),
          ),
        ),
      ],
    );
  }
}

// ---------------------------------------------------------------------------
// Chat empty state
// ---------------------------------------------------------------------------

class _ChatEmptyState extends StatelessWidget {
  final VoidCallback onOpenHome;
  final Color primaryColor;

  const _ChatEmptyState({required this.onOpenHome, required this.primaryColor});

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    return Center(
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 32),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            SizedBox(
              width: 120,
              height: 120,
              child: Lottie.asset(
                'packages/synkora_chat/lib/src/assets/animations/choose_your_colors.json',
                repeat: true,
              ),
            ),
            const SizedBox(height: 20),
            Text(
              s.askMeAnything,
              style: ChatTextStyles.txtStyleBold20.copyWith(color: _kInk),
            ),
            const SizedBox(height: 8),
            Text(
              s.askMeAnythingBody,
              textAlign: TextAlign.center,
              style: ChatTextStyles.txtStyleRegular14
                  .copyWith(color: _kMuted, height: 1.5),
            ),
            const SizedBox(height: 20),
            OutlinedButton(
              onPressed: onOpenHome,
              style: OutlinedButton.styleFrom(
                foregroundColor: primaryColor,
                side: BorderSide(color: primaryColor.withValues(alpha: 0.4)),
                shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(12)),
              ),
              child: Text(s.browseSuggestions,
                  style: ChatTextStyles.txtStyleSemiB14),
            ),
          ],
        ),
      ),
    );
  }
}

// ---------------------------------------------------------------------------
// Chat closed banner
// ---------------------------------------------------------------------------

class _ChatClosedBanner extends StatelessWidget {
  const _ChatClosedBanner();

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    return Container(
      width: double.infinity,
      padding: const EdgeInsets.symmetric(vertical: 20),
      decoration: const BoxDecoration(
        color: _kPanel,
        border: Border(top: BorderSide(color: _kBorder)),
      ),
      child: Column(
        children: [
          Text(
            s.chatClosed,
            style: ChatTextStyles.txtStyleSemiB16.copyWith(color: _kInk),
          ),
          const SizedBox(height: 4),
          Text(
            s.conversationReadOnly,
            style: ChatTextStyles.txtStyleRegular13.copyWith(color: _kMuted),
          ),
        ],
      ),
    );
  }
}

// ---------------------------------------------------------------------------
// Message list (reusable for read-only closed sessions)
// ---------------------------------------------------------------------------

class _MessageList extends StatelessWidget {
  final List<ChatMessage> messages;
  final ScrollController scrollController;
  final Color primaryColor;
  final String? agentAvatarUrl;
  final String agentName;
  final void Function(String href)? onLinkTap;

  const _MessageList({
    required this.messages,
    required this.scrollController,
    required this.primaryColor,
    required this.agentAvatarUrl,
    required this.agentName,
    this.onLinkTap,
  });

  @override
  Widget build(BuildContext context) {
    return ListView.builder(
      controller: scrollController,
      padding: const EdgeInsets.only(top: 12, bottom: 12),
      itemCount: messages.length,
      itemBuilder: (context, i) {
        final msg = messages[i];
        if (msg.content.isEmpty && !msg.isStreaming) {
          return const SizedBox.shrink();
        }
        final next = i + 1 < messages.length ? messages[i + 1] : null;
        final isLastInGroup = next == null || next.role != msg.role;
        return RepaintBoundary(
          key: ValueKey(msg.id),
          child: MessageBubble(
            message: msg,
            primaryColor: primaryColor,
            agentAvatarUrl: agentAvatarUrl,
            agentName: agentName,
            showAvatar: msg.role != MessageRole.user && isLastInGroup,
            onLinkTap: onLinkTap,
          ),
        );
      },
    );
  }
}

// ---------------------------------------------------------------------------
// Approval card
// ---------------------------------------------------------------------------

class _ApprovalCard extends StatelessWidget {
  final ApprovalRequiredEvent event;
  final Color primaryColor;
  final VoidCallback onApprove;
  final VoidCallback onReject;

  const _ApprovalCard({
    required this.event,
    required this.primaryColor,
    required this.onApprove,
    required this.onReject,
  });

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
      child: Container(
        decoration: BoxDecoration(
          color: const Color(0xFFFFFBEB),
          borderRadius: BorderRadius.circular(16),
          border: Border.all(color: const Color(0xFFFDE68A)),
        ),
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Icon(Icons.approval_outlined,
                    size: 18, color: Color(0xFFB45309)),
                const SizedBox(width: 8),
                Text(
                  s.approvalRequired,
                  style: ChatTextStyles.txtStyleSemiB14
                      .copyWith(color: const Color(0xFF78350F)),
                ),
              ],
            ),
            const SizedBox(height: 8),
            Text(
              event.message.isNotEmpty
                  ? event.message
                  : s.approvalBody(event.toolName),
              style: ChatTextStyles.txtStyleRegular13.copyWith(
                color: const Color(0xFF78350F),
                height: 1.4,
              ),
            ),
            if (event.toolArgs.isNotEmpty) ...[
              const SizedBox(height: 6),
              Text(
                s.toolLabel(event.toolName),
                style: ChatTextStyles.txtStyleSemiB12
                    .copyWith(color: const Color(0xFFB45309)),
              ),
            ],
            if (event.expiresAt != null) ...[
              const SizedBox(height: 4),
              Text(
                s.expiresLabel('${event.expiresAt}'),
                style: ChatTextStyles.txtStyleRegular11
                    .copyWith(color: const Color(0xFFB45309)),
              ),
            ],
            const SizedBox(height: 12),
            Row(
              children: [
                Expanded(
                  child: OutlinedButton(
                    onPressed: onReject,
                    style: OutlinedButton.styleFrom(
                      foregroundColor: const Color(0xFF78350F),
                      side: const BorderSide(color: Color(0xFFFDE68A)),
                      shape: RoundedRectangleBorder(
                          borderRadius: BorderRadius.circular(10)),
                    ),
                    child: Text(s.reject,
                        style: ChatTextStyles.txtStyleSemiB14
                            .copyWith(color: const Color(0xFF78350F))),
                  ),
                ),
                const SizedBox(width: 8),
                Expanded(
                  child: FilledButton(
                    onPressed: onApprove,
                    style: FilledButton.styleFrom(
                      backgroundColor: const Color(0xFFB45309),
                      foregroundColor: Colors.white,
                      shape: RoundedRectangleBorder(
                          borderRadius: BorderRadius.circular(10)),
                    ),
                    child: Text(s.approve,
                        style: ChatTextStyles.txtStyleSemiB14
                            .copyWith(color: Colors.white)),
                  ),
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }
}

// ---------------------------------------------------------------------------
// Handoff footer
// ---------------------------------------------------------------------------

class _HandoffFooter extends StatelessWidget {
  const _HandoffFooter();

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    return Container(
      color: const Color(0xFFFFFBEB),
      padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
      child: Row(
        children: [
          Container(
            width: 8,
            height: 8,
            decoration: const BoxDecoration(
              color: Color(0xFF22C55E),
              shape: BoxShape.circle,
            ),
          ),
          const SizedBox(width: 10),
          Expanded(
            child: Text(
              s.handoffBanner,
              style: ChatTextStyles.txtStyleSemiB13
                  .copyWith(color: const Color(0xFF78350F)),
            ),
          ),
        ],
      ),
    );
  }
}

// ---------------------------------------------------------------------------
// Error banner
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Input bar
// ---------------------------------------------------------------------------

class _InputBar extends StatelessWidget {
  final TextEditingController controller;
  final FocusNode focusNode;
  final String placeholder;
  final Color primaryColor;
  final bool isStreaming;
  final VoidCallback onSend;
  final String agentName;

  const _InputBar({
    required this.controller,
    required this.focusNode,
    required this.placeholder,
    required this.primaryColor,
    required this.isStreaming,
    required this.onSend,
    required this.agentName,
  });

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    return SafeArea(
      child: Container(
        color: _kPanel,
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            const Divider(height: 1, color: _kBorder),
            Padding(
              padding: const EdgeInsets.fromLTRB(12, 10, 12, 6),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.end,
                children: [
                  Expanded(
                    child: TextField(
                      controller: controller,
                      focusNode: focusNode,
                      minLines: 1,
                      maxLines: 5,
                      textInputAction: TextInputAction.send,
                      onSubmitted: (_) => onSend(),
                      style: ChatTextStyles.txtStyleRegular15
                          .copyWith(color: _kInk),
                      decoration: InputDecoration(
                        hintText: placeholder,
                        hintStyle: ChatTextStyles.txtStyleRegular15
                            .copyWith(color: _kMuted),
                        border: OutlineInputBorder(
                          borderRadius: BorderRadius.circular(24),
                          borderSide: const BorderSide(color: _kBorder),
                        ),
                        enabledBorder: OutlineInputBorder(
                          borderRadius: BorderRadius.circular(24),
                          borderSide: const BorderSide(color: _kBorder),
                        ),
                        focusedBorder: OutlineInputBorder(
                          borderRadius: BorderRadius.circular(24),
                          borderSide:
                              BorderSide(color: primaryColor, width: 1.5),
                        ),
                        filled: true,
                        fillColor: _kBg,
                        contentPadding: const EdgeInsets.symmetric(
                            horizontal: 16, vertical: 11),
                      ),
                    ),
                  ),
                  const SizedBox(width: 8),
                  SizedBox(
                    width: 44,
                    height: 44,
                    child: isStreaming
                        ? Center(
                            child: SizedBox(
                              width: 22,
                              height: 22,
                              child: CircularProgressIndicator(
                                strokeWidth: 2,
                                color: primaryColor,
                              ),
                            ),
                          )
                        : Material(
                            color: primaryColor,
                            shape: const CircleBorder(),
                            child: InkWell(
                              customBorder: const CircleBorder(),
                              onTap: onSend,
                              child: const Icon(
                                Icons.arrow_upward_rounded,
                                color: Colors.white,
                                size: 20,
                              ),
                            ),
                          ),
                  ),
                ],
              ),
            ),
            Padding(
              padding: const EdgeInsets.only(bottom: 8),
              child: Text(
                s.poweredBy(agentName),
                style:
                    ChatTextStyles.txtStyleRegular11.copyWith(color: _kMuted),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

// ---------------------------------------------------------------------------
// Connection error
// ---------------------------------------------------------------------------

class _ConnectionErrorState extends StatelessWidget {
  final String message;
  final String baseUrl;
  final VoidCallback onRetry;
  final Color primaryColor;

  const _ConnectionErrorState({
    required this.message,
    required this.baseUrl,
    required this.onRetry,
    required this.primaryColor,
  });

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(20),
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 420),
          child: Container(
            padding: const EdgeInsets.all(20),
            decoration: BoxDecoration(
              color: _kPanel,
              border: Border.all(color: const Color(0x26C45F34)),
              borderRadius: BorderRadius.circular(20),
              boxShadow: const [
                BoxShadow(
                  color: Color(0x12000000),
                  blurRadius: 24,
                  offset: Offset(0, 12),
                ),
              ],
            ),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Container(
                  width: 44,
                  height: 44,
                  decoration: BoxDecoration(
                    color: const Color(0xFFFFF2EC),
                    borderRadius: BorderRadius.circular(14),
                  ),
                  child: const Icon(Icons.wifi_off_rounded,
                      color: Color(0xFFC45F34)),
                ),
                const SizedBox(height: 16),
                Text(
                  s.connectionIssue,
                  style: ChatTextStyles.txtStyleBoldB16.copyWith(color: _kInk),
                ),
                const SizedBox(height: 8),
                Text(
                  message,
                  style: ChatTextStyles.txtStyleRegular14
                      .copyWith(color: _kMuted, height: 1.5),
                ),
                const SizedBox(height: 16),
                Container(
                  width: double.infinity,
                  padding: const EdgeInsets.all(14),
                  decoration: BoxDecoration(
                    color: _kBg,
                    borderRadius: BorderRadius.circular(12),
                    border: Border.all(color: _kBorder),
                  ),
                  child: Text(
                    s.expectedUrl(baseUrl),
                    style:
                        ChatTextStyles.txtStyleSemiB13.copyWith(color: _kInk),
                  ),
                ),
                const SizedBox(height: 16),
                FilledButton(
                  onPressed: onRetry,
                  style: FilledButton.styleFrom(
                    backgroundColor: primaryColor,
                    foregroundColor: Colors.white,
                    minimumSize: const Size.fromHeight(48),
                    shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(14)),
                  ),
                  child: Text(
                    s.retryConnection,
                    style: ChatTextStyles.txtStyleSemiB14
                        .copyWith(color: Colors.white),
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

// ---------------------------------------------------------------------------
// Bottom navigation bar
// ---------------------------------------------------------------------------

class _BottomNav extends StatelessWidget {
  final int currentIndex;
  final Color primaryColor;
  final void Function(int) onTap;

  const _BottomNav({
    required this.currentIndex,
    required this.primaryColor,
    required this.onTap,
  });

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    return Container(
      decoration: const BoxDecoration(
        color: _kPanel,
        border: Border(top: BorderSide(color: _kBorder)),
      ),
      child: SafeArea(
        child: Padding(
          padding: const EdgeInsets.symmetric(vertical: 8),
          child: Row(
            mainAxisAlignment: MainAxisAlignment.spaceAround,
            children: [
              _NavItem(
                icon: Icons.home_rounded,
                label: s.navHome,
                selected: currentIndex == _kTabHome,
                primaryColor: primaryColor,
                onTap: () => onTap(_kTabHome),
              ),
              _NavItem(
                icon: Icons.chat_bubble_rounded,
                label: s.navChat,
                selected: currentIndex == _kTabChat,
                primaryColor: primaryColor,
                onTap: () => onTap(_kTabChat),
              ),
            ],
          ),
        ),
      ),
    );
  }
}

class _NavItem extends StatelessWidget {
  final IconData icon;
  final String label;
  final bool selected;
  final Color primaryColor;
  final VoidCallback onTap;

  const _NavItem({
    required this.icon,
    required this.label,
    required this.selected,
    required this.primaryColor,
    required this.onTap,
  });

  @override
  Widget build(BuildContext context) {
    final color = selected ? primaryColor : _kMuted;
    return GestureDetector(
      onTap: onTap,
      behavior: HitTestBehavior.opaque,
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 4),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(icon, color: color, size: 24),
            const SizedBox(height: 3),
            Text(
              label,
              style: ChatTextStyles.txtStyleSemiB11.copyWith(color: color),
            ),
          ],
        ),
      ),
    );
  }
}

// ---------------------------------------------------------------------------
// Loading indicator
// ---------------------------------------------------------------------------

class _LoadingIndicator extends StatefulWidget {
  final Color primaryColor;
  const _LoadingIndicator({required this.primaryColor});

  @override
  State<_LoadingIndicator> createState() => _LoadingIndicatorState();
}

class _LoadingIndicatorState extends State<_LoadingIndicator>
    with SingleTickerProviderStateMixin {
  late final AnimationController _ctrl;

  @override
  void initState() {
    super.initState();
    _ctrl = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 1800),
    )..repeat();
  }

  @override
  void dispose() {
    _ctrl.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return Center(
      child: AnimatedBuilder(
        animation: _ctrl,
        builder: (context, _) {
          return SizedBox(
            width: 80,
            height: 80,
            child: Stack(
              alignment: Alignment.center,
              children: [
                ...List.generate(3, (i) {
                  final delay = i * 0.33;
                  final t = (_ctrl.value - delay).clamp(0.0, 1.0);
                  final scale = 0.3 + 0.7 * t;
                  final opacity = (1.0 - t).clamp(0.0, 1.0);
                  return Opacity(
                    opacity: opacity,
                    child: Transform.scale(
                      scale: scale,
                      child: Container(
                        width: 80,
                        height: 80,
                        decoration: BoxDecoration(
                          shape: BoxShape.circle,
                          border: Border.all(
                            color: widget.primaryColor
                                .withValues(alpha: opacity * 0.6),
                            width: 2,
                          ),
                        ),
                      ),
                    ),
                  );
                }),
                Container(
                  width: 16,
                  height: 16,
                  decoration: BoxDecoration(
                    shape: BoxShape.circle,
                    color: widget.primaryColor,
                  ),
                  child: const Icon(Icons.auto_awesome,
                      size: 10, color: Colors.white),
                ),
              ],
            ),
          );
        },
      ),
    );
  }
}
