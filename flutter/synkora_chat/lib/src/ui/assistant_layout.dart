part of 'synkora_chat_widget.dart';

// The "assistant" layout: a help panel with a greeting, starter questions
// grouped by category, step-by-step answers and action buttons. Chosen by the
// widget's `layout: "assistant"` setting (or SynkoraChatWidget.layout).
//
// Answers are ordinary markdown. Two conventions turn links into buttons:
//   * a link on a line of its own becomes an action button, e.g.
//       [Open Fleets](/fleets)
//     Tapping it calls SynkoraChatWidget.onLinkTap, so the host app can
//     navigate to its own page.
//   * a link whose target is `#ask`, on a line of its own (or as a list item),
//     becomes a suggested question; tapping it asks that question.
//       - [How do I add vehicles?](#ask)
// Numbered lists are shown as steps with round number badges, and `code` as a
// small chip (for screen and button names).

const _aInk = Color(0xFF181D27);
const _aBody = Color(0xFF414651);
const _aMuted = Color(0xFF717680);
const _aSubtle = Color(0xFFA4A7AE);
const _aBorder = Color(0xFFE9EAEB);
const _aBorderStrong = Color(0xFFD5D7DA);
const _aHover = Color(0xFFFAFAFA);
// the quiet grey of the user's bubble and the round buttons
const _aFill = Color(0xFFF2F4F7);
const _aFillBorder = Color(0xFFE4E7EC);
const _aStepBg = Color(0xFFEFEDFD);
const _aStepFg = Color(0xFF5B4FD6);
const _aChipBg = Color(0xFFF4F3FF);
const _aDone = Color(0xFF079455);
const _aDoneBg = Color(0xFFECFDF3);
const _aFailed = Color(0xFFB42318);
const _aFailedBg = Color(0xFFFEF3F2);
const _aWarn = Color(0xFFDC6803);

/// Default accent gradient: blue, violet, pink, orange.
const _aDefaultAccents = [
  Color(0xFF2EA8FF),
  Color(0xFF6D6BF6),
  Color(0xFFC44FE0),
  Color(0xFFF0569A),
  Color(0xFFFF9A4D),
];


TextStyle _aText(double size,
        {FontWeight weight = FontWeight.w400,
        Color color = _aBody,
        double? height}) =>
    TextStyle(
        fontFamily: 'GlassdoorSans',
        fontSize: size,
        fontWeight: weight,
        color: color,
        height: height);

/// Icon names a category or suggestion prompt may use. Anything else is shown
/// as text (an emoji, for example), or left out when it is longer than that.
const _aIcons = <String, IconData>{
  'settings': Icons.settings_outlined,
  'setup': Icons.settings_outlined,
  'search': Icons.search_rounded,
  'find': Icons.search_rounded,
  'chart': Icons.insert_chart_outlined_rounded,
  'analyze': Icons.insert_chart_outlined_rounded,
  'building': Icons.apartment_rounded,
  'fleet': Icons.apartment_rounded,
  'car': Icons.directions_car_outlined,
  'vehicle': Icons.directions_car_outlined,
  'bike': Icons.pedal_bike_outlined,
  'scooter': Icons.electric_scooter_outlined,
  'coins': Icons.savings_outlined,
  'pricing': Icons.savings_outlined,
  'pin': Icons.location_on_outlined,
  'map': Icons.map_outlined,
  'users': Icons.group_outlined,
  'team': Icons.group_outlined,
  'user': Icons.person_outline_rounded,
  'wallet': Icons.account_balance_wallet_outlined,
  'payment': Icons.account_balance_wallet_outlined,
  'card': Icons.credit_card_rounded,
  'receipt': Icons.receipt_long_outlined,
  'navigation': Icons.near_me_outlined,
  'help': Icons.help_outline_rounded,
  'chat': Icons.chat_bubble_outline_rounded,
  'calendar': Icons.calendar_today_outlined,
  'bell': Icons.notifications_none_rounded,
  'lock': Icons.lock_outline_rounded,
  'unlock': Icons.lock_open_rounded,
  'battery': Icons.battery_std_outlined,
  'alert': Icons.warning_amber_rounded,
  'warning': Icons.warning_amber_rounded,
  'more': Icons.more_horiz_rounded,
  'star': Icons.star_outline_rounded,
};

Widget? _aIcon(String name, {double size = 18, Color color = _aMuted}) {
  final icon = _aIcons[name.trim().toLowerCase()];
  if (icon != null) return Icon(icon, size: size, color: color);
  final text = name.trim();
  if (text.isEmpty || text.characters.length > 2) return null;
  return Text(text, style: TextStyle(fontSize: size - 2));
}

class _AssistantLayout extends StatefulWidget {
  final SynkoraChatController controller;
  final String baseUrl;
  final String? userName;
  final VoidCallback? onClose;
  final void Function(String href)? onLinkTap;
  final List<SitePage> pages;
  final SynkoraChatHome? home;

  /// Whether closing asks how the chat went. Not when the chat is only looked
  /// at over another screen.
  final bool askHowItWent;

  /// Lets the user pick a picture for a message; null goes without the paperclip.
  final SynkoraChatAttachmentPicker? pickAttachment;

  const _AssistantLayout({
    required this.controller,
    required this.baseUrl,
    this.userName,
    this.onClose,
    this.onLinkTap,
    this.pages = const [],
    this.home,
    this.askHowItWent = true,
    this.pickAttachment,
  });

  @override
  State<_AssistantLayout> createState() => _AssistantLayoutState();
}

enum _AView { home, messages, chat }

class _AssistantLayoutState extends State<_AssistantLayout> {
  final _input = TextEditingController();
  final _scroll = ScrollController();
  final _focus = FocusNode();
  String? _activeCategory;
  String? _pendingText;
  // the "+" list of every topic, opened under the chips
  final _topicsMenu = OverlayPortalController();
  final _topicsLink = LayerLink();
  final _topicsGroup = Object();
  bool _scrollPending = false;
  // With a home screen there are two tabs, Home and Messages (the user's conversations), and
  // the chat itself, opened from either. Home is in front until a chat is opened.
  _AView _view = _AView.home;
  bool _hadMessages = false;
  // pictures picked for the next message
  final List<ChatAttachment> _picked = [];

  SynkoraChatController get _c => widget.controller;
  WidgetTheme get _theme => _c.config?.theme ?? WidgetTheme.defaults;
  List<Color> get _accents =>
      _theme.accentColors.length >= 2 ? _theme.accentColors : _aDefaultAccents;
  LinearGradient get _gradient => LinearGradient(colors: _accents);

  @override
  void initState() {
    super.initState();
    _c.addListener(_onUpdate);
    _input.addListener(() => setState(() {}));
    _focus.addListener(() => setState(() {}));
    // Opened on a conversation that is already loaded (back from another screen): the controller
    // has nothing new to announce, so nothing else would move the list off its first message.
    _hadMessages = _c.messages.isNotEmpty;
    _view = _hadMessages || widget.home == null ? _AView.chat : _AView.home;
    if (_hadMessages) _jumpToLatest();
  }

  @override
  void dispose() {
    _c.removeListener(_onUpdate);
    _input.dispose();
    _scroll.dispose();
    _focus.dispose();
    super.dispose();
  }

  void _onUpdate() {
    // a conversation arrived (the saved one, a picked one, a message the app sent in): show it
    final hasMessages = _c.messages.isNotEmpty;
    if (hasMessages && !_hadMessages && _view == _AView.home && mounted) {
      setState(() => _view = _AView.chat);
    }
    _hadMessages = hasMessages;
    if (_scrollPending || !hasMessages) return;
    _scrollPending = true;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _scrollPending = false;
      if (!mounted || !_scroll.hasClients) return;
      final position = _scroll.position;
      final max = position.maxScrollExtent;
      if (_c.isStreaming) {
        _scroll.jumpTo(max);
      } else if (max - position.pixels > position.viewportDimension) {
        // a whole conversation just arrived (history, a chat picked from the list): go straight
        // to its latest message instead of sliding over all of it
        _jumpToLatest();
      } else {
        _scroll.animateTo(max,
            duration: const Duration(milliseconds: 200), curve: Curves.easeOut);
      }
    });
  }

  /// Puts the latest message in view. The list builds its rows lazily, so the end it reports
  /// moves as rows near it are laid out: repeat for a few frames until it stops moving.
  void _jumpToLatest([int framesLeft = 6]) {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted || !_scroll.hasClients) return;
      final max = _scroll.position.maxScrollExtent;
      if (_scroll.position.pixels >= max) return;
      _scroll.jumpTo(max);
      if (framesLeft > 1) _jumpToLatest(framesLeft - 1);
    });
  }

  bool get _busy => _c.isStreaming;

  void _ask(String text) {
    final question = text.trim();
    final pictures = List<ChatAttachment>.of(_picked);
    if ((question.isEmpty && pictures.isEmpty) || _busy) return;
    _input.clear();
    _picked.clear();
    _view = _AView.chat;
    if (_c.shouldShowPreChatForm && pictures.isEmpty) {
      setState(() => _pendingText = question);
      return;
    }
    _c.send(question, attachments: pictures);
  }

  bool get _canAttach =>
      (_c.config?.attachments.enabled ?? false) && widget.pickAttachment != null;

  // The pictures the user picks wait above the message box until the message is sent.
  Future<void> _attach(SynkoraChatAttachmentSource source) async {
    final rules = _c.config?.attachments;
    final pick = widget.pickAttachment;
    if (rules == null || !rules.enabled || pick == null || _busy) return;
    final s = SynkoraChatStrings.of(context);
    final messenger = ScaffoldMessenger.maybeOf(context);
    void say(String text) => messenger
      ?..hideCurrentSnackBar()
      ..showSnackBar(SnackBar(content: Text(text)));
    if (_picked.length >= rules.maxCount) {
      say(s.attachTooMany(rules.maxCount));
      return;
    }
    _focus.unfocus();
    final ChatAttachment? picture;
    try {
      picture = await pick(context, source);
    } catch (_) {
      say(s.attachFailed);
      return;
    }
    if (picture == null || !mounted) return;
    final bytes = picture.bytes;
    if (bytes == null || bytes.isEmpty || !picture.mimeType.startsWith('image/')) {
      say(s.attachFailed);
      return;
    }
    if (bytes.length > rules.maxBytes) {
      say(s.attachTooLarge);
      return;
    }
    setState(() {
      _picked.add(picture!);
      _view = _AView.chat;
    });
  }

  // "Take photo" or "Choose a picture", from the paperclip.
  Future<void> _chooseAttachment() async {
    final s = SynkoraChatStrings.of(context);
    _focus.unfocus();
    final source = await showModalBottomSheet<SynkoraChatAttachmentSource>(
      context: context,
      backgroundColor: Colors.white,
      shape: const RoundedRectangleBorder(
          borderRadius: BorderRadius.vertical(top: Radius.circular(24))),
      builder: (sheet) => SafeArea(
        child: Padding(
          padding: const EdgeInsets.symmetric(vertical: 8),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              for (final (source, icon, label) in [
                (
                  SynkoraChatAttachmentSource.camera,
                  Icons.photo_camera_outlined,
                  s.attachTakePhoto
                ),
                (
                  SynkoraChatAttachmentSource.library,
                  Icons.photo_library_outlined,
                  s.attachChoosePhoto
                ),
              ])
                ListTile(
                  key: ValueKey('snkr-attach-${source.name}'),
                  leading: Icon(icon, color: _aInk),
                  title: Text(label,
                      style: _aText(15, weight: FontWeight.w500, color: _aInk)),
                  onTap: () => Navigator.of(sheet).pop(source),
                ),
            ],
          ),
        ),
      ),
    );
    if (source != null && mounted) await _attach(source);
  }

  void _finishPreChat({String? name, String? email, String? phone}) {
    _c.submitPreChatForm(name: name, email: email, phone: phone);
    final pending = _pendingText;
    setState(() => _pendingText = null);
    if (pending != null) _c.send(pending);
  }

  // A new chat opens on the start screen with the message box.
  Future<void> _newChat() async {
    await _c.startNewSession();
    if (!mounted) return;
    setState(() {
      _picked.clear();
      _view = _AView.chat;
    });
    _focus.requestFocus();
  }

  void _showChat() => setState(() => _view = _AView.chat);

  void _leaveChat(_AView to) {
    _focus.unfocus();
    if (_topicsMenu.isShowing) _topicsMenu.hide();
    setState(() => _view = to);
  }

  void _showHome() => _leaveChat(_AView.home);

  // The user's conversations: the Messages tab.
  void _showMessages() {
    unawaited(_c.loadSessions());
    _leaveChat(_AView.messages);
  }

  // A conversation picked in Messages opens in the chat.
  Future<void> _openConversation(String id) async {
    if (_busy) return;
    if (id != _c.conversationId) {
      _picked.clear();
      await _c.resumeSession(id);
    }
    if (mounted) _showChat();
  }

  // "End chat": asks how it went, then the conversation is closed and can only be read.
  Future<void> _endChat() async {
    if (_busy || _c.conversationId == null) return;
    await _askHowItWent(always: true);
    await _c.closeSession();
  }

  void _pickCategory(String id) {
    _topicsMenu.hide();
    setState(() => _activeCategory = id);
  }

  String get _activeCategoryId {
    final categories = _theme.categories;
    if (categories.isEmpty) return '';
    final active = _activeCategory;
    if (categories.any((c) => c.id == active)) return active!;
    // the first chip, else the first topic
    return categories
        .firstWhere(_c.isTopicPinned, orElse: () => categories.first)
        .id;
  }

  List<SuggestionPrompt> get _starters {
    final prompts = _c.config?.suggestionPrompts ?? const <SuggestionPrompt>[];
    final active = _activeCategoryId;
    if (active.isEmpty) return prompts;
    // with a home screen, the questions without a topic are its tiles
    final withoutTopic = widget.home == null;
    return prompts
        .where((p) => p.category == active || (withoutTopic && p.category.isEmpty))
        .toList();
  }

  String _firstName() {
    final name = (widget.userName ?? '').trim();
    return name.isEmpty ? '' : name.split(RegExp(r'\s+')).first;
  }

  String _greeting(SynkoraChatStrings s) {
    final first = _firstName();
    final custom = _theme.greeting.trim();
    // A greeting with {name} needs a name; without one, the plain greeting is used.
    if (custom.isNotEmpty && (first.isNotEmpty || !custom.contains('{name}'))) {
      return custom.replaceAll('{name}', first);
    }
    return s.assistantGreeting(first);
  }

  // The chat that is open, for Home's "Recent message" card: what the user asked first and
  // the latest thing said. Null when no chat is open.
  ({String title, String preview})? _openChatSummary(SynkoraChatStrings s) {
    final messages = _c.messages;
    if (messages.isEmpty) return null;
    final asked = messages.where((m) => m.role == MessageRole.user);
    final title = asked.isEmpty ? s.conversation : _aPlain(asked.first.content);
    // the words of the latest message, without the buttons and questions that close it
    final preview = _aPlain(_AnswerParts.parse(messages.last.content).markdown);
    return (title: title.isEmpty ? s.conversation : title, preview: preview);
  }

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final config = _c.config;
    final hasInitError = !_c.isLoading && config == null && _c.error != null;
    final title = _theme.assistantName.isNotEmpty
        ? _theme.assistantName
        : (_theme.title.isNotEmpty ? _theme.title : s.assistantName);
    final canType = !_c.isCurrentSessionClosed &&
        !_c.isHandoffActive &&
        _c.pendingApproval == null;

    // the Home tab and the Messages tab; the chat opens from either
    final home = widget.home;
    final ready = config != null && !hasInitError && _pendingText == null;
    if (ready && _view == _AView.messages) {
      return _AssistantMessages(
        controller: _c,
        assistantName: title,
        accent: _accents[1],
        openChat: _openChatSummary(s),
        tabs: home != null,
        onBack: home != null ? _showHome : _showChat,
        onHome: _showHome,
        onOpen: _openConversation,
        onNew: _newChat,
      );
    }
    if (home != null && ready && _view == _AView.home) {
      final prompts = config.suggestionPrompts;
      return _AssistantHome(
        home: home,
        openChat: _openChatSummary(s),
        unseen: _c.hasUnseenAnswer,
        assistantName: title,
        onOpenChat: _showChat,
        welcome: s.homeWelcome(_firstName()),
        tiles: prompts.where((p) => p.category.isEmpty).take(6).toList(),
        categories: _theme.categories,
        prompts: prompts,
        accent: _accents[1],
        tint:
            home.headerColor ?? Color.lerp(Colors.white, _accents.first, 0.35)!,
        onAsk: _ask,
        onClose: widget.onClose,
        onMessages: _showMessages,
      );
    }

    return Scaffold(
      backgroundColor: Colors.white,
      resizeToAvoidBottomInset: true,
      body: SafeArea(
        bottom: false,
        child: Column(
          children: [
            _header(s, title),
            Expanded(
              child: hasInitError
                  ? _ConnectionErrorState(
                      message: _c.error!,
                      baseUrl: widget.baseUrl,
                      onRetry: _c.retry,
                      primaryColor: _accents[1],
                    )
                  : _c.isLoading && config == null
                      ? _LoadingIndicator(primaryColor: _accents[1])
                      : _body(s, config),
            ),
            if (!hasInitError)
              _footer(s, canType: canType && _pendingText == null),
          ],
        ),
      ),
    );
  }

  // What the assistant is doing, under its name: answering, idle, closed.
  String _status(SynkoraChatStrings s) {
    if (_c.isCurrentSessionClosed) return s.chatClosed;
    if (_c.isHandoffActive) return s.headerConnectedToSupport;
    if (!_busy) return s.statusRepliesInstantly;
    final steps = _c.activity;
    final running = steps.isEmpty || steps.last.done ? '' : steps.last.label;
    return running.isEmpty ? s.statusTyping : running;
  }

  Widget _header(SynkoraChatStrings s, String title) {
    final canEnd = _c.canListSessions &&
        _c.conversationId != null &&
        _c.messages.isNotEmpty &&
        !_c.isCurrentSessionClosed;
    final menu = <(String, IconData, String)>[
      if (_c.messages.isNotEmpty)
        ('new', Icons.add_rounded, s.startNewConversation),
      if (widget.home == null && _c.canListSessions)
        ('messages', Icons.chat_bubble_outline_rounded, s.homeTabMessages),
      if (canEnd) ('end', Icons.check_circle_outline_rounded, s.endChat),
      if (widget.home == null && widget.onClose != null)
        ('close', Icons.close_rounded, s.close),
    ];
    return SizedBox(
      height: 64,
      child: Padding(
        padding: const EdgeInsets.only(left: 12, right: 4),
        child: Row(
          children: [
            if (widget.home != null) ...[
              Semantics(
                button: true,
                label: s.homeTabHome,
                child: InkWell(
                  key: const ValueKey('snkr-to-home'),
                  customBorder: const CircleBorder(),
                  onTap: _showHome,
                  child: Container(
                    width: 40,
                    height: 40,
                    decoration: const BoxDecoration(
                        color: _aFill, shape: BoxShape.circle),
                    child: const Icon(Icons.chevron_left_rounded,
                        size: 26, color: _aInk),
                  ),
                ),
              ),
              const SizedBox(width: 10),
            ] else
              const SizedBox(width: 4),
            // the mark turns while an answer is on its way
            _AssistantMark(size: 30, colors: _accents, spinning: _busy),
            const SizedBox(width: 10),
            Expanded(
              child: Column(
                mainAxisAlignment: MainAxisAlignment.center,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(title,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: _aText(17,
                          weight: FontWeight.w600, color: _aInk, height: 1.25)),
                  Text('${s.assistantRole} · ${_status(s)}',
                      key: const ValueKey('snkr-chat-status'),
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: _aText(12.5, color: _aMuted, height: 1.3)),
                ],
              ),
            ),
            if (menu.isNotEmpty)
              PopupMenuButton<String>(
                key: const ValueKey('snkr-chat-menu'),
                tooltip: s.moreOptions,
                icon: const Icon(Icons.more_vert_rounded, color: _aInk),
                color: Colors.white,
                surfaceTintColor: Colors.white,
                position: PopupMenuPosition.under,
                shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(14)),
                onSelected: (picked) {
                  switch (picked) {
                    case 'new':
                      _newChat();
                    case 'messages':
                      _showMessages();
                    case 'end':
                      _endChat();
                    case 'close':
                      _closeChat();
                  }
                },
                itemBuilder: (_) => [
                  for (final (value, icon, label) in menu)
                    PopupMenuItem<String>(
                      key: ValueKey('snkr-menu-$value'),
                      value: value,
                      // nothing new starts or ends while an answer is arriving
                      enabled: !_busy || value == 'close' || value == 'messages',
                      child: Row(
                        children: [
                          Icon(icon, size: 20, color: _aBody),
                          const SizedBox(width: 10),
                          Flexible(
                            child: Text(label,
                                style: _aText(15,
                                    weight: FontWeight.w500, color: _aInk)),
                          ),
                        ],
                      ),
                    ),
                ],
              ),
          ],
        ),
      ),
    );
  }

  Widget _body(SynkoraChatStrings s, WidgetConfig? config) {
    if (_pendingText != null && config != null) {
      return _PreChatFormScreen(
        config: config.preChatForm,
        primaryColor: _accents[1],
        onSubmit: _finishPreChat,
        onSkip: _finishPreChat,
      );
    }
    final messages = _c.messages;
    if (messages.isEmpty) return _welcome(s);

    final approval = _c.pendingApproval;
    final closed = _c.isCurrentSessionClosed;
    final extra = (approval != null ? 1 : 0) + (closed ? 1 : 0);
    // a picture is on its way until the answer to it starts
    final sendingId = _busy &&
            messages.last.isStreaming &&
            messages.last.content.isEmpty &&
            messages.length > 1
        ? messages[messages.length - 2].id
        : null;
    final lastAnswerId = messages
        .lastWhere((m) => m.role != MessageRole.user, orElse: () => messages.first)
        .id;
    return ListView.builder(
      controller: _scroll,
      padding: const EdgeInsets.fromLTRB(20, 8, 20, 8),
      // the day the conversation began, then its messages
      itemCount: messages.length + extra + 1,
      itemBuilder: (context, at) {
        if (at == 0) {
          return _DateLine(date: messages.first.timestamp, label: _theme.badge);
        }
        final i = at - 1;
        if (i >= messages.length) {
          if (approval != null && i == messages.length) {
            return _ApprovalCard(
              event: approval,
              primaryColor: _accents[1],
              onApprove: () =>
                  _c.respondApproval(approval.approvalId, 'approved'),
              onReject: () =>
                  _c.respondApproval(approval.approvalId, 'rejected'),
            );
          }
          return _ClosedLine(at: _closedAt());
        }
        final msg = messages[i];
        final plan = _c.planFor(msg.id);
        final blocks = _c.blocksFor(msg.id);
        // the latest answer can be rated, and one already rated shows its mark
        final rateable = msg.role == MessageRole.assistant &&
            !msg.isStreaming &&
            msg.serverId != null &&
            plan == null &&
            (msg.rating != null || msg.id == lastAnswerId);
        if (msg.content.isEmpty &&
            msg.attachments.isEmpty &&
            blocks.isEmpty &&
            !msg.isStreaming &&
            plan == null) {
          return const SizedBox.shrink();
        }
        return RepaintBoundary(
          key: ValueKey(msg.id),
          child: msg.role == MessageRole.user
              ? _UserRow(
                  text: msg.content,
                  pictures: msg.attachments,
                  sending: msg.id == sendingId,
                )
              : _AnswerRow(
                  message: msg,
                  blocks: blocks,
                  // a choice that asks for a picture, where pictures can be sent
                  onAttach: _canAttach
                      ? (source) => _attach(source == 'photo'
                          ? SynkoraChatAttachmentSource.camera
                          : SynkoraChatAttachmentSource.library)
                      : null,
                  activity: msg.isStreaming ? _c.activity : _c.stepsFor(msg.id),
                  accents: _accents,
                  busy: _busy,
                  onAsk: _ask,
                  onLinkTap: widget.onLinkTap,
                  pagePaths: {for (final page in widget.pages) page.path},
                  plan: plan,
                  onConfirmPlan: () => _c.confirmPlan(msg.id),
                  onCancelPlan: () => _c.cancelPlan(msg.id),
                  onEditMessage: (text) => _c.editPlanMessage(msg.id, text),
                  canConfirmPlan: plan == null || _c.canConfirmPlan(plan),
                  onRate: rateable
                      ? (rating) => _c.rateAnswer(msg.id, rating)
                      : null,
                ),
        );
      },
    );
  }

  // When the open conversation was closed, when the list of conversations knows.
  DateTime? _closedAt() {
    for (final session in _c.sessions) {
      if (session.id == _c.conversationId) return session.closedAt;
    }
    return null;
  }

  Widget _welcome(SynkoraChatStrings s) {
    final subtitle =
        _theme.subtitle.isNotEmpty ? _theme.subtitle : s.assistantSubtitle;
    final starters = _starters;
    return SingleChildScrollView(
      padding: const EdgeInsets.fromLTRB(16, 24, 16, 16),
      child: Column(
        children: [
          SizedBox(
            height: 96,
            child: Stack(
              alignment: Alignment.center,
              clipBehavior: Clip.none,
              children: [
                // a soft glow behind the mark
                Positioned(
                  child: Container(
                    width: 240,
                    height: 150,
                    decoration: BoxDecoration(
                      gradient: RadialGradient(
                        colors: [
                          _accents.first.withValues(alpha: 0.16),
                          _accents.first.withValues(alpha: 0)
                        ],
                      ),
                    ),
                  ),
                ),
                Positioned(
                  left: null,
                  child: Transform.translate(
                    offset: const Offset(30, -10),
                    child: Container(
                      width: 200,
                      height: 130,
                      decoration: BoxDecoration(
                        gradient: RadialGradient(
                          colors: [
                            _accents[_accents.length - 2]
                                .withValues(alpha: 0.14),
                            _accents.last.withValues(alpha: 0)
                          ],
                        ),
                      ),
                    ),
                  ),
                ),
                _AssistantMark(size: 64, colors: _accents, glow: true),
              ],
            ),
          ),
          const SizedBox(height: 10),
          ShaderMask(
            shaderCallback: (rect) => _gradient.createShader(rect),
            child: Text(
              _greeting(s),
              textAlign: TextAlign.center,
              style: _aText(24,
                  weight: FontWeight.w600, color: Colors.white, height: 1.33),
            ),
          ),
          const SizedBox(height: 6),
          ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 420),
            child: Text(subtitle,
                textAlign: TextAlign.center,
                style: _aText(14, color: _aMuted, height: 1.43)),
          ),
          if (_theme.categories.isNotEmpty) ...[
            const SizedBox(height: 16),
            _topics(s),
          ],
          const SizedBox(height: 20),
          for (final prompt in starters) ...[
            _StarterButton(
                prompt: prompt,
                onTap: () => _ask(
                    prompt.prompt.isNotEmpty ? prompt.prompt : prompt.title)),
            const SizedBox(height: 6),
          ],
        ],
      ),
    );
  }

  // The chips (the pinned topics, and the one in use), then a "+" that lists
  // every topic, where each can be kept as a chip or not.
  Widget _topics(SynkoraChatStrings s) {
    final categories = _theme.categories;
    final active = _activeCategoryId;
    final counts = <String, int>{};
    for (final p
        in _c.config?.suggestionPrompts ?? const <SuggestionPrompt>[]) {
      if (p.category.isNotEmpty)
        counts[p.category] = (counts[p.category] ?? 0) + 1;
    }
    return TapRegion(
      groupId: _topicsGroup,
      onTapOutside: (_) {
        if (_topicsMenu.isShowing) setState(_topicsMenu.hide);
      },
      child: OverlayPortal(
        controller: _topicsMenu,
        overlayChildBuilder: (_) => Align(
          alignment: Alignment.topLeft,
          child: CompositedTransformFollower(
            link: _topicsLink,
            targetAnchor: Alignment.bottomCenter,
            followerAnchor: Alignment.topCenter,
            offset: const Offset(0, 8),
            child: TapRegion(
              groupId: _topicsGroup,
              child: SynkoraChatStringsScope(
                strings: _c.strings,
                child: ListenableBuilder(
                  listenable: _c,
                  builder: (_, __) => _TopicsMenu(
                    categories: categories,
                    active: _activeCategoryId,
                    counts: counts,
                    isPinned: _c.isTopicPinned,
                    onPick: _pickCategory,
                    onToggle: _c.toggleTopic,
                  ),
                ),
              ),
            ),
          ),
        ),
        child: CompositedTransformTarget(
          link: _topicsLink,
          child: Wrap(
            alignment: WrapAlignment.center,
            spacing: 6,
            runSpacing: 6,
            children: [
              for (final category in categories)
                if (_c.isTopicPinned(category) || category.id == active)
                  _CategoryChip(
                    category: category,
                    active: category.id == active,
                    gradient: _gradient,
                    onTap: () => _pickCategory(category.id),
                  ),
              _MoreTopicsButton(
                open: _topicsMenu.isShowing,
                tooltip: s.assistantMoreTopics,
                onTap: () => setState(_topicsMenu.toggle),
              ),
            ],
          ),
        ),
      ),
    );
  }

  // Asks once how the chat went. [always]: also over another screen, when the user ends
  // the conversation there.
  Future<void> _askHowItWent({bool always = false}) async {
    if (!(always || widget.askHowItWent) || !_c.canRateConversation) return;
    _c.markConversationSurveyed();
    _focus.unfocus();
    final score = await showModalBottomSheet<int>(
      context: context,
      backgroundColor: Colors.white,
      shape: const RoundedRectangleBorder(
          borderRadius: BorderRadius.vertical(top: Radius.circular(24))),
      builder: (sheet) => SynkoraChatStringsScope(
          strings: SynkoraChatStrings.of(context),
          child: _SatisfactionSheet(accent: _accents[1])),
    );
    if (score != null) unawaited(_c.rateConversation(score));
  }

  // Closing the chat: ask once how it went, then hand over to the host app
  Future<void> _closeChat() async {
    await _askHowItWent();
    widget.onClose?.call();
  }

  Widget _footer(SynkoraChatStrings s, {required bool canType}) {
    final bottomInset = MediaQuery.of(context).viewPadding.bottom;
    if (_c.isHandoffActive) {
      return Padding(
          padding: EdgeInsets.only(bottom: bottomInset),
          child: const _HandoffFooter());
    }
    // a conversation that has ended can only be read
    if (_c.isCurrentSessionClosed) {
      return Container(
        key: const ValueKey('snkr-chat-ended'),
        width: double.infinity,
        padding: EdgeInsets.fromLTRB(24, 22, 24, 22 + bottomInset),
        decoration: const BoxDecoration(
          color: Colors.white,
          borderRadius: BorderRadius.vertical(top: Radius.circular(24)),
          boxShadow: [
            BoxShadow(
                color: Color(0x140A0D12), blurRadius: 16, offset: Offset(0, -4))
          ],
        ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(s.chatEnded,
                textAlign: TextAlign.center,
                style: _aText(18, weight: FontWeight.w600, color: _aInk)),
            const SizedBox(height: 6),
            Text(s.conversationReadOnly,
                textAlign: TextAlign.center,
                style: _aText(14, color: _aMuted, height: 1.4)),
          ],
        ),
      );
    }
    final hasText = _input.text.trim().isNotEmpty;
    final canSend = canType && (hasText || _picked.isNotEmpty) && !_busy;
    final attach = _canAttach && canType;
    // the paperclip until there is something to send
    final showSend = !attach || hasText || _picked.isNotEmpty || _busy;
    final focused = _focus.hasFocus;
    return _TypingGlow(
      // a soft glow rises behind the input, and a little above it, while the
      // assistant is working on an answer
      on: _busy,
      child: Padding(
        padding: EdgeInsets.fromLTRB(16, 10, 16, 12 + bottomInset),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          mainAxisSize: MainAxisSize.min,
          children: [
            if (_picked.isNotEmpty) ...[
              SizedBox(
                height: 64,
                child: ListView.separated(
                  scrollDirection: Axis.horizontal,
                  itemCount: _picked.length,
                  separatorBuilder: (_, __) => const SizedBox(width: 8),
                  itemBuilder: (_, i) => _PickedPicture(
                    picture: _picked[i],
                    removeLabel: s.attachRemove,
                    onRemove: () => setState(() => _picked.removeAt(i)),
                  ),
                ),
              ),
              const SizedBox(height: 8),
            ],
            // one pill: the text, and the paperclip or the send button at its end
            AnimatedContainer(
              duration: const Duration(milliseconds: 120),
              padding: const EdgeInsets.fromLTRB(22, 6, 8, 6),
              decoration: BoxDecoration(
                color: Colors.white,
                borderRadius: BorderRadius.circular(28),
                border: Border.all(
                    color: focused ? _accents[1] : _aBorderStrong,
                    width: focused ? 1.5 : 1),
                boxShadow: const [
                  BoxShadow(
                      color: Color(0x0D0A0D12),
                      blurRadius: 2,
                      offset: Offset(0, 1))
                ],
              ),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.end,
                children: [
                  Expanded(
                    child: TextField(
                      controller: _input,
                      focusNode: _focus,
                      enabled: canType,
                      minLines: 1,
                      maxLines: 5,
                      textInputAction: TextInputAction.send,
                      onSubmitted: (_) => _ask(_input.text),
                      style: _aText(16, color: _aInk, height: 1.4),
                      cursorColor: _accents[1],
                      decoration: InputDecoration(
                        isCollapsed: true,
                        border: InputBorder.none,
                        hintText: _placeholder(s),
                        hintStyle: _aText(16, color: _aMuted, height: 1.4),
                        contentPadding: const EdgeInsets.symmetric(vertical: 9),
                      ),
                    ),
                  ),
                  const SizedBox(width: 8),
                  if (showSend)
                    Semantics(
                      button: true,
                      label: s.send,
                      child: GestureDetector(
                        key: const ValueKey('snkr-send'),
                        onTap: canSend ? () => _ask(_input.text) : null,
                        child: AnimatedContainer(
                          duration: const Duration(milliseconds: 120),
                          width: 40,
                          height: 40,
                          decoration: BoxDecoration(
                            shape: BoxShape.circle,
                            gradient: canSend
                                ? LinearGradient(
                                    colors: _accents,
                                    begin: Alignment.topLeft,
                                    end: Alignment.bottomRight)
                                : null,
                            // nothing to send yet: a pale tint of the accent
                            color: canSend
                                ? null
                                : Color.lerp(Colors.white, _accents[1], 0.16),
                          ),
                          child: const Icon(Icons.arrow_upward_rounded,
                              size: 20, color: Colors.white),
                        ),
                      ),
                    )
                  else
                    Semantics(
                      button: true,
                      label: s.attachPicture,
                      child: InkWell(
                        key: const ValueKey('snkr-attach'),
                        customBorder: const CircleBorder(),
                        onTap: _chooseAttachment,
                        child: const SizedBox(
                          width: 40,
                          height: 40,
                          child: Icon(Icons.attach_file_rounded,
                              size: 22, color: _aMuted),
                        ),
                      ),
                    ),
                ],
              ),
            ),
            if (_theme.disclaimer.isNotEmpty) ...[
              const SizedBox(height: 8),
              Text(_theme.disclaimer,
                  textAlign: TextAlign.center,
                  style: _aText(12, color: _aMuted, height: 1.45)),
            ],
            // which version of the chat this build has
            const SizedBox(height: 4),
            Text('v$synkoraChatVersion',
                textAlign: TextAlign.center,
                style: _aText(10, color: _aSubtle, height: 1.2)),
          ],
        ),
      ),
    );
  }

  String _placeholder(SynkoraChatStrings s) {
    final p = _theme.placeholder.trim();
    return p.isEmpty || p == 'Type a message...' ? s.messagePlaceholder : p;
  }
}

/// The day a conversation began, and what kind it is: "21 APR 2025 · SUPPORT".
class _DateLine extends StatelessWidget {
  final DateTime date;
  final String label;
  const _DateLine({required this.date, this.label = ''});

  @override
  Widget build(BuildContext context) {
    final day = _aDay(context, date.toLocal());
    final text = label.trim().isEmpty ? day : '$day · ${label.trim()}';
    return Padding(
      padding: const EdgeInsets.only(top: 6, bottom: 22),
      child: Text(text.toUpperCase(),
          key: const ValueKey('snkr-date-line'),
          textAlign: TextAlign.center,
          style: _aText(12, weight: FontWeight.w500, color: _aMuted)
              .copyWith(letterSpacing: 0.6)),
    );
  }
}

/// The line that ends a closed conversation: "Chat closed · 9:15 AM".
class _ClosedLine extends StatelessWidget {
  final DateTime? at;
  const _ClosedLine({this.at});

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final time = at == null ? '' : _aTime(context, at!.toLocal());
    return Padding(
      padding: const EdgeInsets.only(top: 8, bottom: 14),
      child: Text(time.isEmpty ? s.chatClosed : '${s.chatClosed} · $time',
          key: const ValueKey('snkr-closed-line'),
          textAlign: TextAlign.center,
          style: _aText(13, color: _aMuted)),
    );
  }
}

/// A message as one line of plain words, for a preview: links as their text, no markdown marks.
String _aPlain(String text) => text
    .replaceAllMapped(RegExp(r'\[([^\]]*)\]\([^)]*\)'), (m) => m[1]!)
    .replaceAll(RegExp(r'[*_`#>|]'), '')
    .replaceAll(RegExp(r'\s+'), ' ')
    .trim();

/// A day in the reader's language ("Apr 21, 2025"); the app's own date words when it has
/// them, else numbers.
String _aDay(BuildContext context, DateTime date) {
  final words =
      Localizations.of<MaterialLocalizations>(context, MaterialLocalizations);
  if (words != null) return words.formatShortDate(date);
  String two(int n) => n.toString().padLeft(2, '0');
  return '${date.year}-${two(date.month)}-${two(date.day)}';
}

/// A time of day in the reader's language and clock ("8:45 PM", "20:45").
String _aTime(BuildContext context, DateTime date) {
  final words =
      Localizations.of<MaterialLocalizations>(context, MaterialLocalizations);
  if (words != null) {
    return words.formatTimeOfDay(TimeOfDay.fromDateTime(date),
        alwaysUse24HourFormat:
            MediaQuery.maybeAlwaysUse24HourFormatOf(context) ?? false);
  }
  String two(int n) => n.toString().padLeft(2, '0');
  return '${two(date.hour)}:${two(date.minute)}';
}

/// A picture picked for the next message, with a way to take it off again.
class _PickedPicture extends StatelessWidget {
  final ChatAttachment picture;
  final String removeLabel;
  final VoidCallback onRemove;
  const _PickedPicture(
      {required this.picture, required this.removeLabel, required this.onRemove});

  @override
  Widget build(BuildContext context) {
    return SizedBox(
      width: 64,
      height: 64,
      child: Stack(
        children: [
          Positioned.fill(
            child: ClipRRect(
              borderRadius: BorderRadius.circular(12),
              child: Image.memory(picture.bytes!,
                  fit: BoxFit.cover, gaplessPlayback: true),
            ),
          ),
          Positioned(
            top: 2,
            right: 2,
            child: Semantics(
              button: true,
              label: removeLabel,
              child: GestureDetector(
                key: const ValueKey('snkr-attach-remove'),
                onTap: onRemove,
                child: Container(
                  width: 22,
                  height: 22,
                  decoration: const BoxDecoration(
                      color: Color(0xCC181D27), shape: BoxShape.circle),
                  child: const Icon(Icons.close_rounded,
                      size: 14, color: Colors.white),
                ),
              ),
            ),
          ),
        ],
      ),
    );
  }
}

class _MoreTopicsButton extends StatelessWidget {
  final bool open;
  final String tooltip;
  final VoidCallback onTap;

  const _MoreTopicsButton(
      {required this.open, required this.tooltip, required this.onTap});

  @override
  Widget build(BuildContext context) {
    return Tooltip(
      message: open ? '' : tooltip,
      child: Semantics(
        button: true,
        label: tooltip,
        expanded: open,
        child: GestureDetector(
          onTap: onTap,
          child: AnimatedContainer(
            duration: const Duration(milliseconds: 120),
            width: 32,
            height: 32,
            decoration: BoxDecoration(
              color: open ? const Color(0xFFF5F5F5) : Colors.white,
              shape: BoxShape.circle,
              border: Border.all(color: open ? _aBorderStrong : _aBorder),
            ),
            child: AnimatedRotation(
              turns: open ? 0.125 : 0,
              duration: const Duration(milliseconds: 180),
              child: const Icon(Icons.add_rounded,
                  size: 18, color: Color(0xFF535862)),
            ),
          ),
        ),
      ),
    );
  }
}

/// Every topic, with how many guides it has: a row opens its starter
/// questions, the tick keeps it as a chip or not.
class _TopicsMenu extends StatelessWidget {
  final List<AssistantCategory> categories;
  final String active;
  final Map<String, int> counts;
  final bool Function(AssistantCategory) isPinned;
  final void Function(String id) onPick;
  final void Function(String id) onToggle;

  const _TopicsMenu({
    required this.categories,
    required this.active,
    required this.counts,
    required this.isPinned,
    required this.onPick,
    required this.onToggle,
  });

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final width = MediaQuery.of(context).size.width;
    // The box is filled white itself: a shadow is painted under the whole box,
    // so a box with no fill of its own shows the shadow through as grey.
    return Material(
      type: MaterialType.transparency,
      child: Container(
        width: width < 300 ? width - 24 : 270,
        padding: const EdgeInsets.all(8),
        decoration: BoxDecoration(
          color: Colors.white,
          borderRadius: BorderRadius.circular(14),
          border: Border.all(color: _aBorder),
          boxShadow: const [
            BoxShadow(
                color: Color(0x290A0D12),
                blurRadius: 28,
                offset: Offset(0, 12),
                spreadRadius: -6),
            BoxShadow(
                color: Color(0x0F0A0D12),
                blurRadius: 8,
                offset: Offset(0, 4),
                spreadRadius: -4),
          ],
        ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Padding(
              padding: const EdgeInsets.fromLTRB(8, 4, 8, 6),
              child: Row(
                children: [
                  Expanded(
                      child: Text(s.assistantTopics,
                          style: _aText(12,
                              weight: FontWeight.w500, color: _aMuted))),
                  Text(s.assistantShowAsChip,
                      style:
                          _aText(12, weight: FontWeight.w500, color: _aMuted)),
                ],
              ),
            ),
            for (final category in categories) _row(s, category),
          ],
        ),
      ),
    );
  }

  Widget _row(SynkoraChatStrings s, AssistantCategory category) {
    final on = category.id == active;
    final pinned = isPinned(category);
    final icon = _aIcon(category.icon, size: 16, color: on ? _aInk : _aMuted);
    return Row(
      children: [
        Expanded(
          child: Material(
            color: on ? const Color(0xFFF5F5F5) : Colors.transparent,
            borderRadius: BorderRadius.circular(8),
            child: InkWell(
              borderRadius: BorderRadius.circular(8),
              onTap: () => onPick(category.id),
              child: SizedBox(
                height: 38,
                child: Padding(
                  padding: const EdgeInsets.symmetric(horizontal: 8),
                  child: Row(
                    children: [
                      if (icon != null) ...[icon, const SizedBox(width: 10)],
                      Expanded(
                        child: Text(category.label,
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: _aText(14,
                                weight: on ? FontWeight.w600 : FontWeight.w500,
                                color: _aInk)),
                      ),
                      Text(s.assistantGuides(counts[category.id] ?? 0),
                          style: _aText(12, color: _aMuted)),
                    ],
                  ),
                ),
              ),
            ),
          ),
        ),
        const SizedBox(width: 4),
        Semantics(
          button: true,
          toggled: pinned,
          label: s.assistantPinTopic(category.label),
          child: InkWell(
            borderRadius: BorderRadius.circular(8),
            onTap: () => onToggle(category.id),
            child: SizedBox(
              width: 38,
              height: 38,
              child: Center(
                child: AnimatedContainer(
                  duration: const Duration(milliseconds: 120),
                  width: 18,
                  height: 18,
                  decoration: BoxDecoration(
                    color: pinned ? _aInk : Colors.white,
                    borderRadius: BorderRadius.circular(5),
                    border: Border.all(color: pinned ? _aInk : _aBorderStrong),
                  ),
                  child: pinned
                      ? const Icon(Icons.check_rounded,
                          size: 13, color: Colors.white)
                      : null,
                ),
              ),
            ),
          ),
        ),
      ],
    );
  }
}

class _StarterButton extends StatelessWidget {
  final SuggestionPrompt prompt;
  final VoidCallback onTap;

  const _StarterButton({required this.prompt, required this.onTap});

  @override
  Widget build(BuildContext context) {
    final icon = _aIcon(prompt.icon);
    return Material(
      color: Colors.white,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(10),
        side: const BorderSide(color: _aBorder),
      ),
      clipBehavior: Clip.antiAlias,
      child: InkWell(
        onTap: onTap,
        highlightColor: _aHover,
        child: ConstrainedBox(
          constraints: const BoxConstraints(minHeight: 48),
          child: Padding(
            padding: const EdgeInsets.fromLTRB(12, 10, 10, 10),
            child: Row(
              children: [
                if (icon != null) ...[icon, const SizedBox(width: 10)],
                Expanded(
                  child: Text(
                      prompt.title.isNotEmpty ? prompt.title : prompt.prompt,
                      style: _aText(14,
                          weight: FontWeight.w600, color: _aInk, height: 1.35)),
                ),
                const Icon(Icons.chevron_right_rounded,
                    size: 20, color: _aMuted),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

class _CategoryChip extends StatelessWidget {
  final AssistantCategory category;
  final bool active;
  final LinearGradient gradient;
  final VoidCallback onTap;

  const _CategoryChip(
      {required this.category,
      required this.active,
      required this.gradient,
      required this.onTap});

  @override
  Widget build(BuildContext context) {
    final icon = _aIcon(category.icon,
        size: 16, color: active ? gradient.colors[1] : _aMuted);
    return GestureDetector(
      onTap: onTap,
      child: AnimatedContainer(
        duration: const Duration(milliseconds: 120),
        padding: const EdgeInsets.all(1),
        decoration: BoxDecoration(
          gradient: active ? gradient : null,
          color: active ? null : _aBorder,
          borderRadius: BorderRadius.circular(999),
        ),
        child: Container(
          height: 30,
          padding: const EdgeInsets.only(left: 10, right: 12),
          decoration: BoxDecoration(
              color: Colors.white, borderRadius: BorderRadius.circular(999)),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              if (icon != null) ...[icon, const SizedBox(width: 6)],
              Text(category.label,
                  style: _aText(13,
                      weight: active ? FontWeight.w600 : FontWeight.w500,
                      color: active ? _aInk : _aBody)),
            ],
          ),
        ),
      ),
    );
  }
}

class _UserRow extends StatelessWidget {
  final String text;
  final List<ChatAttachment> pictures;

  /// The pictures are still on their way to the server.
  final bool sending;
  const _UserRow(
      {required this.text, this.pictures = const [], this.sending = false});

  static const _shape = BorderRadius.only(
    topLeft: Radius.circular(18),
    topRight: Radius.circular(18),
    bottomLeft: Radius.circular(18),
    bottomRight: Radius.circular(4),
  );

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final width = MediaQuery.of(context).size.width;
    final words = text.trim().isEmpty
        ? null
        : SelectableText(text, style: _aText(15, color: _aInk, height: 1.4));
    return Padding(
      padding: const EdgeInsets.only(bottom: 18),
      child: Align(
        alignment: AlignmentDirectional.centerEnd,
        child: ConstrainedBox(
          constraints: BoxConstraints(
              maxWidth: pictures.isEmpty ? width * 0.8 : width * 0.62),
          child: pictures.isEmpty
              ? Container(
                  padding:
                      const EdgeInsets.symmetric(horizontal: 16, vertical: 11),
                  decoration: BoxDecoration(
                    color: _aFill,
                    borderRadius: _shape,
                    border: Border.all(color: _aFillBorder),
                  ),
                  child: words,
                )
              : Column(
                  crossAxisAlignment: CrossAxisAlignment.end,
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    // the pictures, then what the user wrote about them
                    Container(
                      key: const ValueKey('snkr-picture-message'),
                      clipBehavior: Clip.antiAlias,
                      decoration: BoxDecoration(
                        color: _aFill,
                        borderRadius: BorderRadius.circular(16),
                        border: Border.all(color: _aFillBorder),
                      ),
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          for (final picture in pictures)
                            AspectRatio(
                              aspectRatio: 4 / 3,
                              child: _picture(picture),
                            ),
                          if (words != null)
                            Padding(
                              padding:
                                  const EdgeInsets.fromLTRB(12, 10, 12, 12),
                              child: words,
                            ),
                        ],
                      ),
                    ),
                    const SizedBox(height: 6),
                    Text(
                        '${s.attachPhoto} · ${sending ? s.attachSending : s.attachDelivered}',
                        style: _aText(11.5, color: _aMuted)),
                  ],
                ),
        ),
      ),
    );
  }

  Widget _picture(ChatAttachment picture) {
    const missing = ColoredBox(
        color: _aFillBorder,
        child: Icon(Icons.image_outlined, color: _aSubtle, size: 28));
    final bytes = picture.bytes;
    if (bytes != null) {
      return Image.memory(bytes,
          fit: BoxFit.cover,
          gaplessPlayback: true,
          errorBuilder: (_, __, ___) => missing);
    }
    final url = picture.url;
    if (url == null) return missing;
    return Image.network(url,
        fit: BoxFit.cover, errorBuilder: (_, __, ___) => missing);
  }
}

/// An answer, split into its markdown and the buttons that close it.
class _AnswerParts {
  final String markdown;
  final List<({String label, String href})> actions;
  final List<String> questions;

  const _AnswerParts(this.markdown, this.actions, this.questions);

  static final _lineLink =
      RegExp(r'^\s*(?:[-*+]\s+|\d+[.)]\s+)?\[([^\]]+)\]\(([^)\s]+)\)\s*$');

  static final _anyLink = RegExp(r'\[([^\]]+)\]\(([^)\s]+)\)');

  /// [pagePaths]: the host's pages. When given, a link to any other in-app
  /// path is dropped (on a line of its own) or left as plain text.
  factory _AnswerParts.parse(String content,
      {Set<String> pagePaths = const {}}) {
    bool unknownPage(String href) =>
        pagePaths.isNotEmpty &&
        SitePage.isInAppPath(href) &&
        !SitePage.pathIsKnown(pagePaths, href);
    // A link the host app is never handed (javascript: and the like) is not
    // shown as a link either.
    bool dropped(String href) =>
        unknownPage(href) || (href != '#ask' && !SitePage.isOpenableLink(href));
    final kept = <String>[];
    final actions = <({String label, String href})>[];
    final questions = <String>[];
    for (final line in content.split('\n')) {
      final match = _lineLink.firstMatch(line);
      if (match == null) {
        kept.add(line.replaceAllMapped(
            _anyLink, (m) => dropped(m.group(2)!) ? m.group(1)! : m.group(0)!));
        continue;
      }
      final label = match.group(1)!.trim();
      final href = match.group(2)!.trim();
      if (dropped(href)) continue;
      if (href == '#ask') {
        questions.add(label);
      } else {
        actions.add((label: label, href: href));
      }
    }
    return _AnswerParts(kept.join('\n').trimRight(), actions, questions);
  }
}

class _AnswerRow extends StatelessWidget {
  final ChatMessage message;

  /// The cards, map, progress and choices of this answer.
  final List<ChatBlock> blocks;

  /// Asks for a picture (`photo` or `upload`); null where none can be sent.
  final void Function(String source)? onAttach;
  final List<AgentStep> activity;
  final List<Color> accents;
  final bool busy;
  final void Function(String question) onAsk;
  final void Function(String href)? onLinkTap;
  final Set<String> pagePaths;
  final ChangePlan? plan;
  final VoidCallback? onConfirmPlan;
  final VoidCallback? onCancelPlan;
  final void Function(String text)? onEditMessage;
  final bool canConfirmPlan;

  /// Rates this answer (1 up, -1 down); null when it cannot be rated.
  final void Function(int rating)? onRate;

  const _AnswerRow({
    required this.message,
    this.blocks = const [],
    this.onAttach,
    this.activity = const [],
    required this.accents,
    required this.busy,
    required this.onAsk,
    this.onLinkTap,
    this.pagePaths = const {},
    this.plan,
    this.onConfirmPlan,
    this.onCancelPlan,
    this.onEditMessage,
    this.canConfirmPlan = true,
    this.onRate,
  });

  @override
  Widget build(BuildContext context) {
    final streaming = message.isStreaming;
    final waiting = streaming && message.content.isEmpty;
    final before = [
      for (final block in blocks)
        if (block.beforeText) block
    ];
    final after = [
      for (final block in blocks)
        if (!block.beforeText) block
    ];
    return Padding(
      padding: const EdgeInsets.only(bottom: 18),
      child: waiting
          ? Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                // what has arrived so far stays in view while the rest is worked on
                if (blocks.isNotEmpty) ...[
                  _blocks(blocks),
                  const SizedBox(height: 12),
                ],
                // the shapes turn while the assistant works; the step it is on beside them
                Row(
                  children: [
                    const SizedBox(
                        width: 26,
                        height: 22,
                        child: Center(child: _TypingShapes())),
                    const SizedBox(width: 8),
                    Flexible(
                      child: Text(
                          activity.isEmpty || activity.last.done
                              ? SynkoraChatStrings.of(context).statusWorking
                              : activity.last.label,
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: _aText(15, color: _aBody, height: 1.4)),
                    ),
                  ],
                ),
                if (activity.length > 1) ...[
                  const SizedBox(height: 8),
                  _AssistantSteps(steps: activity, accent: accents[1]),
                ],
              ],
            )
          : _withRating(_withSteps(Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                if (before.isNotEmpty) _blocks(before),
                if (before.isNotEmpty &&
                    (message.content.isNotEmpty || plan != null))
                  const SizedBox(height: 12),
                // an answer that is only cards has no text to show
                if (message.content.isNotEmpty || plan != null)
                  _AnswerBubble(
                    content: message.content,
                    accent: accents[1],
                    done: !streaming,
                    busy: busy,
                    onAsk: onAsk,
                    onLinkTap: onLinkTap,
                    pagePaths: pagePaths,
                    footer: plan == null ? null : _planCards(plan!),
                  ),
                if (after.isNotEmpty &&
                    (message.content.isNotEmpty ||
                        plan != null ||
                        before.isNotEmpty))
                  const SizedBox(height: 12),
                if (after.isNotEmpty) _blocks(after),
              ],
            ))),
    );
  }

  Widget _blocks(List<ChatBlock> list) => SynkoraChatBlocksView(
        blocks: list,
        accents: accents,
        busy: busy,
        onAsk: onAsk,
        onLinkTap: onLinkTap,
        onAttach: onAttach,
        pagePaths: pagePaths,
      );

  // A drafted message the user can rewrite, then the card to confirm the change
  Widget _planCards(ChangePlan plan) {
    final card = _PlanCard(
      plan: plan,
      accent: accents[1],
      busy: busy,
      canConfirm: canConfirmPlan,
      onConfirm: onConfirmPlan,
      onCancel: onCancelPlan,
    );
    if (!plan.drafted) return card;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        _DraftCard(plan: plan, accent: accents[1], onChanged: onEditMessage),
        const SizedBox(height: 8),
        card,
      ],
    );
  }

  // Thumbs up and down under an answer that can be rated
  Widget _withRating(Widget answer) {
    final rate = onRate;
    if (rate == null) return answer;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        answer,
        _RateAnswer(rating: message.rating, accent: accents[1], onRate: rate),
      ],
    );
  }

  // The steps stay above the answer: live while it streams, folded once done
  Widget _withSteps(Widget answer) {
    if (activity.isEmpty) return answer;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        _AssistantSteps(
            steps: activity,
            accent: accents[1],
            foldable: !message.isStreaming),
        answer,
      ],
    );
  }
}

class _AnswerBubble extends StatefulWidget {
  final String content;
  final bool done;
  final bool busy;
  final void Function(String question) onAsk;
  final void Function(String href)? onLinkTap;
  final Set<String> pagePaths;

  /// Shown under the answer, e.g. the card to confirm a change.
  final Widget? footer;
  final Color accent;

  const _AnswerBubble({
    required this.content,
    required this.accent,
    required this.done,
    required this.busy,
    required this.onAsk,
    this.onLinkTap,
    this.pagePaths = const {},
    this.footer,
  });

  @override
  State<_AnswerBubble> createState() => _AnswerBubbleState();
}

class _AnswerBubbleState extends State<_AnswerBubble>
    with SingleTickerProviderStateMixin {
  // runs once when the answer finishes: the wash fades in, the buttons pop in
  late final AnimationController _arrive = AnimationController(
    vsync: this,
    duration: const Duration(milliseconds: 520),
    value: widget.done ? 1 : 0,
  );

  @override
  void didUpdateWidget(covariant _AnswerBubble old) {
    super.didUpdateWidget(old);
    if (widget.done && !old.done) {
      final still = MediaQuery.maybeDisableAnimationsOf(context) ?? false;
      still ? _arrive.value = 1 : _arrive.forward(from: 0);
    }
  }

  @override
  void dispose() {
    _arrive.dispose();
    super.dispose();
  }

  void _openLink(String href) {
    final tap = widget.onLinkTap;
    if (tap == null || !SitePage.isOpenableLink(href)) return;
    // With a page list from the host, only its pages open (also while the
    // answer is still arriving).
    if (widget.pagePaths.isNotEmpty &&
        SitePage.isInAppPath(href) &&
        !SitePage.pathIsKnown(widget.pagePaths, href)) {
      return;
    }
    tap(href);
  }

  @override
  Widget build(BuildContext context) {
    // Buttons only once the answer is complete, so a half-written link never shows as one.
    final parts = widget.done
        ? _AnswerParts.parse(widget.content, pagePaths: widget.pagePaths)
        : _AnswerParts(widget.content, const [], const []);
    final pop = CurvedAnimation(
        parent: _arrive,
        curve: const Interval(0.25, 1, curve: Curves.easeOutBack));
    return Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              if (parts.markdown.isNotEmpty)
                for (final (i, segment)
                    in splitMarkdownTables(parts.markdown).indexed) ...[
                  if (i > 0) const SizedBox(height: 12),
                  if (segment.isTable)
                    _AnswerTable(markdown: segment.text, accent: widget.accent)
                  else
                    MarkdownBody(
                      data: segment.text,
                      selectable: true,
                      softLineBreak: true,
                      styleSheet: _answerStyle(),
                      bulletBuilder: _bullet,
                      onTapLink: (text, href, title) {
                        if (href != null) _openLink(href);
                      },
                    ),
                ],
              if (widget.footer != null) ...[
                if (parts.markdown.isNotEmpty) const SizedBox(height: 14),
                widget.footer!,
              ],
              if (parts.actions.isNotEmpty || parts.questions.isNotEmpty)
                FadeTransition(
                  opacity: pop,
                  child: ScaleTransition(
                    scale: Tween(begin: 0.94, end: 1.0).animate(pop),
                    alignment: Alignment.topLeft,
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.stretch,
                      children: [
                        if (parts.actions.isNotEmpty) ...[
                          const SizedBox(height: 16),
                          Wrap(
                            spacing: 8,
                            runSpacing: 8,
                            children: [
                              for (final action in parts.actions)
                                OutlinedButton(
                                  onPressed: () => _openLink(action.href),
                                  style: OutlinedButton.styleFrom(
                                    backgroundColor: Colors.white,
                                    foregroundColor: _aInk,
                                    side:
                                        const BorderSide(color: _aBorderStrong),
                                    padding: const EdgeInsets.only(
                                        left: 14, right: 10),
                                    minimumSize: const Size(0, 38),
                                    shape: RoundedRectangleBorder(
                                        borderRadius:
                                            BorderRadius.circular(10)),
                                  ),
                                  child: Row(
                                    mainAxisSize: MainAxisSize.min,
                                    children: [
                                      Text(action.label,
                                          style: _aText(14,
                                              weight: FontWeight.w600,
                                              color: _aInk)),
                                      const SizedBox(width: 4),
                                      const Icon(Icons.chevron_right_rounded,
                                          size: 18, color: _aBody),
                                    ],
                                  ),
                                ),
                            ],
                          ),
                        ],
                        if (parts.questions.isNotEmpty) ...[
                          const SizedBox(height: 12),
                          for (final question in parts.questions) ...[
                            Align(
                              alignment: AlignmentDirectional.centerStart,
                              child: Material(
                                color: Colors.white,
                                shape: const StadiumBorder(
                                    side: BorderSide(color: Color(0xFFE4E4F0))),
                                clipBehavior: Clip.antiAlias,
                                child: InkWell(
                                  onTap: widget.busy
                                      ? null
                                      : () => widget.onAsk(question),
                                  child: Padding(
                                    padding: const EdgeInsets.symmetric(
                                        horizontal: 16, vertical: 10),
                                    child: Text(question,
                                        style: _aText(15,
                                            weight: FontWeight.w600,
                                            color: _aInk)),
                                  ),
                                ),
                              ),
                            ),
                            const SizedBox(height: 8),
                          ],
                        ],
                      ],
                    ),
                  ),
                ),
            ],
          );
  }

  MarkdownStyleSheet _answerStyle() {
    final body = _aText(15, color: _aBody, height: 1.5);
    return MarkdownStyleSheet(
      p: body,
      strong: body.copyWith(fontWeight: FontWeight.w600, color: _aInk),
      em: body.copyWith(fontStyle: FontStyle.italic),
      a: body.copyWith(
          color: const Color(0xFF2B5BD7), decoration: TextDecoration.underline),
      // a screen or button name, as a small chip
      code: _aText(14, weight: FontWeight.w600, color: _aInk)
          .copyWith(backgroundColor: _aChipBg),
      codeblockDecoration: BoxDecoration(
          color: const Color(0xFFF5F5F5),
          borderRadius: BorderRadius.circular(8)),
      codeblockPadding: const EdgeInsets.all(12),
      h1: _aText(18, weight: FontWeight.w600, color: _aInk, height: 1.4),
      h2: _aText(16, weight: FontWeight.w600, color: _aInk, height: 1.4),
      h3: _aText(15, weight: FontWeight.w600, color: _aInk, height: 1.4),
      listBullet: body,
      listIndent: 32,
      listBulletPadding: const EdgeInsets.only(right: 10, top: 1),
      blockSpacing: 12,
      blockquoteDecoration: const BoxDecoration(
          border: Border(left: BorderSide(color: _aBorderStrong, width: 3))),
      blockquotePadding: const EdgeInsets.only(left: 12),
      tableBody: _aText(14, color: _aBody),
      tableHead: _aText(14, weight: FontWeight.w600, color: _aInk),
      tableBorder: TableBorder.all(color: _aBorder),
      tableCellsPadding: const EdgeInsets.all(8),
    );
  }

  Widget _bullet(MarkdownBulletParameters p) {
    if (p.style == BulletStyle.orderedList) {
      // steps: numbered badges down the left
      return Container(
        width: 22,
        height: 22,
        alignment: Alignment.center,
        decoration:
            const BoxDecoration(color: _aStepBg, shape: BoxShape.circle),
        child: Text('${p.index + 1}',
            style: _aText(11, weight: FontWeight.w600, color: _aStepFg)),
      );
    }
    return Container(
      width: 22,
      height: 22,
      alignment: Alignment.center,
      child: Container(
          width: 5,
          height: 5,
          decoration:
              const BoxDecoration(color: _aSubtle, shape: BoxShape.circle)),
    );
  }
}

/// The card for a change the agent wants to make: its title, the message it
/// sends (if any), the steps and the agent's confirm label. Once confirmed the
/// steps become a checklist that is ticked off as the work is done.
class _PlanCard extends StatelessWidget {
  final ChangePlan plan;
  final Color accent;
  final bool busy;
  final bool canConfirm;
  final VoidCallback? onConfirm;
  final VoidCallback? onCancel;

  const _PlanCard(
      {required this.plan,
      required this.accent,
      required this.busy,
      this.canConfirm = true,
      this.onConfirm,
      this.onCancel});

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final proposed = plan.status == ChangePlanStatus.proposed;
    final going = plan.status == ChangePlanStatus.confirmed;
    final finished = plan.steps
        .where((x) =>
            x.state == PlanStepState.done || x.state == PlanStepState.failed)
        .length;
    final allDone = going && (plan.finished || finished >= plan.steps.length);
    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: Colors.white,
        borderRadius: BorderRadius.circular(10),
        border: Border.all(color: _aBorder),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Row(
            children: [
              const Icon(Icons.verified_user_outlined, size: 16, color: _aWarn),
              const SizedBox(width: 8),
              Expanded(
                  child: Text(plan.title,
                      style:
                          _aText(14, weight: FontWeight.w600, color: _aInk))),
            ],
          ),
          // the message it will send, as it stands now
          if (plan.drafted && plan.message.trim().isNotEmpty)
            Container(
              margin: const EdgeInsets.only(top: 8),
              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
              decoration: BoxDecoration(
                color: _aHover,
                borderRadius: BorderRadius.circular(8),
                border: Border(left: BorderSide(color: accent, width: 3)),
              ),
              child: Text(plan.message.trim(),
                  style: _aText(13, color: _aBody, height: 1.4)),
            ),
          if (going) ...[
            const SizedBox(height: 12),
            ClipRRect(
              borderRadius: BorderRadius.circular(999),
              child: TweenAnimationBuilder<double>(
                tween: Tween(end: plan.progress),
                duration: const Duration(milliseconds: 500),
                builder: (context, value, _) => LinearProgressIndicator(
                  value: value,
                  minHeight: 6,
                  color: accent,
                  backgroundColor: _aBorder,
                ),
              ),
            ),
          ],
          const SizedBox(height: 8),
          for (final step in plan.steps) _step(s, step, going),
          if (proposed) ...[
            const SizedBox(height: 12),
            Wrap(
              spacing: 8,
              runSpacing: 8,
              children: [
                FilledButton(
                  onPressed: busy || !canConfirm ? null : onConfirm,
                  style: FilledButton.styleFrom(
                    backgroundColor: _aInk,
                    disabledBackgroundColor: _aInk.withValues(alpha: 0.5),
                    minimumSize: const Size(0, 38),
                    shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(8)),
                  ),
                  child: Text(plan.confirmLabel,
                      style: _aText(14,
                          weight: FontWeight.w600, color: Colors.white)),
                ),
                OutlinedButton(
                  onPressed: busy ? null : onCancel,
                  style: OutlinedButton.styleFrom(
                    side: const BorderSide(color: _aBorderStrong),
                    minimumSize: const Size(0, 38),
                    shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(8)),
                  ),
                  child: Text(s.assistantCancel,
                      style: _aText(14, weight: FontWeight.w600, color: _aInk)),
                ),
              ],
            ),
          ] else ...[
            const SizedBox(height: 12),
            const Divider(height: 1, color: _aBorder),
            const SizedBox(height: 10),
            Row(
              children: [
                if (!going) ...[
                  const Icon(Icons.close_rounded, size: 16, color: _aMuted),
                  const SizedBox(width: 6),
                ] else if (allDone) ...[
                  const Icon(Icons.check_rounded, size: 16, color: _aDone),
                  const SizedBox(width: 6),
                ],
                Expanded(
                  child: Text(
                    !going
                        ? s.assistantCancelled
                        : allDone
                            ? s.assistantConfirmed
                            : s.assistantWorking(
                                finished + 1, plan.steps.length),
                    style: _aText(13,
                        weight: FontWeight.w500,
                        color: !going
                            ? _aMuted
                            : allDone
                                ? _aDone
                                : _aInk),
                  ),
                ),
              ],
            ),
          ],
        ],
      ),
    );
  }

  Widget _step(SynkoraChatStrings s, PlanStep step, bool going) {
    final state = step.state;
    final color = !going
        ? (plan.status == ChangePlanStatus.cancelled ? _aSubtle : _aBody)
        : switch (state) {
            PlanStepState.pending => _aSubtle,
            PlanStepState.running => _aInk,
            PlanStepState.done => _aBody,
            PlanStepState.failed => _aFailed,
          };
    final text = _aText(13,
        color: color,
        weight: going && state == PlanStepState.running
            ? FontWeight.w500
            : FontWeight.w400,
        height: 1.5);
    final label = !going
        ? null
        : switch (state) {
            PlanStepState.running => s.assistantStepRunning,
            PlanStepState.done => s.assistantStepDone,
            PlanStepState.failed => s.assistantStepFailed,
            PlanStepState.pending => null,
          };
    return Padding(
      padding: EdgeInsets.symmetric(vertical: going ? 4 : 2),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          going
              ? SizedBox(width: 20, height: 20, child: _mark(state))
              : SizedBox(
                  width: 4,
                  height: 20,
                  child: Center(
                    child: Container(
                        width: 4,
                        height: 4,
                        decoration: const BoxDecoration(
                            color: _aSubtle, shape: BoxShape.circle)),
                  ),
                ),
          const SizedBox(width: 8),
          Expanded(
            child: MarkdownBody(
              data: step.text,
              styleSheet: MarkdownStyleSheet(
                p: text,
                code: _aText(12.5, weight: FontWeight.w600, color: _aInk)
                    .copyWith(backgroundColor: _aChipBg),
              ),
            ),
          ),
          if (label != null)
            Padding(
              padding: const EdgeInsets.only(left: 8, top: 1),
              child: Text(label,
                  style: _aText(12,
                      weight: state == PlanStepState.running
                          ? FontWeight.w500
                          : FontWeight.w400,
                      color: state == PlanStepState.running
                          ? _aInk
                          : state == PlanStepState.failed
                              ? _aFailed
                              : _aMuted)),
            ),
        ],
      ),
    );
  }

  Widget _mark(PlanStepState state) {
    switch (state) {
      case PlanStepState.running:
        return Container(
          padding: const EdgeInsets.all(5),
          decoration:
              const BoxDecoration(color: _aChipBg, shape: BoxShape.circle),
          child: const CircularProgressIndicator(
              strokeWidth: 1.8, color: _aInk, backgroundColor: _aStepBg),
        );
      case PlanStepState.done:
        return const DecoratedBox(
          decoration: BoxDecoration(color: _aDoneBg, shape: BoxShape.circle),
          child: Icon(Icons.check_rounded, size: 13, color: _aDone),
        );
      case PlanStepState.failed:
        return const DecoratedBox(
          decoration: BoxDecoration(color: _aFailedBg, shape: BoxShape.circle),
          child: Icon(Icons.close_rounded, size: 13, color: _aFailed),
        );
      case PlanStepState.pending:
        return DecoratedBox(
          decoration: BoxDecoration(
              shape: BoxShape.circle,
              border: Border.all(color: _aBorderStrong)),
        );
    }
  }
}

/// A message the agent drafted for a change, which the user can rewrite in
/// place until the change is confirmed or cancelled.
class _DraftCard extends StatefulWidget {
  final ChangePlan plan;
  final Color accent;
  final void Function(String text)? onChanged;

  const _DraftCard({required this.plan, required this.accent, this.onChanged});

  @override
  State<_DraftCard> createState() => _DraftCardState();
}

class _DraftCardState extends State<_DraftCard> {
  late final _text = TextEditingController(text: widget.plan.message);

  @override
  void dispose() {
    _text.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final plan = widget.plan;
    final locked = plan.status != ChangePlanStatus.proposed;
    final limit = plan.messageLimit;
    final length = locked ? plan.message.length : _text.text.length;
    final over = limit > 0 && length > limit;
    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: Colors.white,
        borderRadius: BorderRadius.circular(10),
        border: Border.all(color: _aBorder),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Row(
            children: [
              const Icon(Icons.chat_outlined, size: 14, color: _aMuted),
              const SizedBox(width: 6),
              Expanded(
                child: Text(s.assistantMessage,
                    style: _aText(12, weight: FontWeight.w500, color: _aMuted)),
              ),
              Text(limit > 0 ? '$length / $limit' : '$length',
                  style: _aText(12,
                          weight: FontWeight.w500,
                          color: over ? const Color(0xFFD92D20) : _aMuted)
                      .copyWith(
                          fontFeatures: const [FontFeature.tabularFigures()])),
            ],
          ),
          const SizedBox(height: 8),
          if (locked)
            SelectableText(plan.message,
                style: _aText(14, color: _aInk, height: 1.43))
          else
            TextField(
              controller: _text,
              minLines: 3,
              maxLines: 6,
              maxLength: limit > 0 ? limit : null,
              buildCounter: (_,
                      {required currentLength,
                      required isFocused,
                      maxLength}) =>
                  null,
              onChanged: (value) {
                setState(() {});
                widget.onChanged?.call(value);
              },
              style: _aText(14, color: _aInk, height: 1.43),
              cursorColor: widget.accent,
              decoration: InputDecoration(
                isDense: true,
                filled: true,
                fillColor: _aHover,
                contentPadding: const EdgeInsets.all(8),
                enabledBorder: OutlineInputBorder(
                    borderRadius: BorderRadius.circular(8),
                    borderSide: const BorderSide(color: _aBorder)),
                focusedBorder: OutlineInputBorder(
                    borderRadius: BorderRadius.circular(8),
                    borderSide: BorderSide(color: widget.accent)),
              ),
            ),
          if (!locked || plan.status == ChangePlanStatus.confirmed) ...[
            const SizedBox(height: 6),
            Text(locked ? s.assistantDraftSent : s.assistantDraftHint,
                style: _aText(12, color: _aMuted)),
          ],
        ],
      ),
    );
  }
}

/// A table in an answer, as a card: quiet headers, figures on the right, a
/// second line after `<br>` (with initials for a person in the first column),
/// percentages as bars, negative amounts in red, `statuses` as badges and the
/// row count below.
class _AnswerTable extends StatelessWidget {
  final String markdown;
  final Color accent;

  const _AnswerTable({required this.markdown, required this.accent});

  static final _figure =
      RegExp(r'^[-−+]?[$€£¥]?\s?\d[\d.,\s]*(%|[a-zA-Z€$]{0,3})?$');
  static final _share = RegExp(r'^(\d{1,3}(?:[.,]\d+)?)\s?%$');
  static final _negative = RegExp(r'^[-−]\s?[$€£¥]?\d');
  static final _code = RegExp(r'`([^`]+)`');

  static List<String> cells(String line) {
    var row = line.trim();
    if (row.startsWith('|')) row = row.substring(1);
    if (row.endsWith('|')) row = row.substring(0, row.length - 1);
    return row.split('|').map((c) => c.trim()).toList();
  }

  static String plain(String text) => text.replaceAll(RegExp(r'[*_`]'), '');

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final lines = markdown.split('\n');
    final headers = cells(lines[0]);
    final separators = cells(lines[1]);
    final rows = [
      for (final line in lines.skip(2))
        [
          for (final cell in cells(line))
            () {
              final parts =
                  cell.split(RegExp(r'<br\s*/?>', caseSensitive: false));
              return (
                main: parts.first.trim(),
                sub: parts.skip(1).join(' ').trim()
              );
            }()
        ]
    ];
    final right = [
      for (var c = 0; c < headers.length; c++)
        RegExp(r'^[^:]*-+:$')
                .hasMatch(c < separators.length ? separators[c] : '') ||
            () {
              final filled = rows
                  .where((r) => c < r.length && r[c].main.isNotEmpty)
                  .toList();
              return filled.isNotEmpty &&
                  filled.every((r) => _figure.hasMatch(plain(r[c].main)));
            }()
    ];
    const head = Color(0xFFFAFAFA);
    return Container(
      clipBehavior: Clip.antiAlias,
      decoration: BoxDecoration(
        color: Colors.white,
        borderRadius: BorderRadius.circular(10),
        border: Border.all(color: _aBorder),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          SingleChildScrollView(
            scrollDirection: Axis.horizontal,
            child: Table(
              defaultColumnWidth: const IntrinsicColumnWidth(),
              defaultVerticalAlignment: TableCellVerticalAlignment.middle,
              border: const TableBorder(
                  horizontalInside: BorderSide(color: _aBorder)),
              children: [
                TableRow(
                  decoration: const BoxDecoration(color: head),
                  children: [
                    for (var c = 0; c < headers.length; c++)
                      Padding(
                        padding: const EdgeInsets.symmetric(
                            horizontal: 12, vertical: 6),
                        child: Text(plain(headers[c]).toUpperCase(),
                            textAlign: right[c] ? TextAlign.right : null,
                            style: _aText(11,
                                    weight: FontWeight.w500, color: _aMuted)
                                .copyWith(letterSpacing: 0.4)),
                      ),
                  ],
                ),
                for (final row in rows)
                  TableRow(children: [
                    for (var c = 0; c < headers.length; c++)
                      _cell(c < row.length ? row[c] : (main: '', sub: ''), c,
                          right[c]),
                  ]),
              ],
            ),
          ),
          Container(
            padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 6),
            decoration: const BoxDecoration(
                color: head, border: Border(top: BorderSide(color: _aBorder))),
            child: Text(s.assistantRows(rows.length),
                style: _aText(12, color: _aMuted)),
          ),
        ],
      ),
    );
  }

  Widget _cell(({String main, String sub}) cell, int column, bool right) {
    final text = plain(cell.main);
    final share = _share.firstMatch(text);
    final shareValue = share == null
        ? null
        : double.tryParse(share.group(1)!.replaceAll(',', '.'));
    final first = column == 0;
    final negative = _negative.hasMatch(text);
    final style = negative
        ? _aText(13, weight: FontWeight.w600, color: const Color(0xFFD92D20))
        : first
            ? _aText(13, weight: FontWeight.w500, color: _aInk)
            : _aText(13, color: const Color(0xFF535862));
    // the text, with `statuses` as small badges
    final spans = <InlineSpan>[];
    var at = 0;
    for (final m in _code.allMatches(cell.main)) {
      final before = plain(cell.main.substring(at, m.start));
      if (before.trim().isNotEmpty) spans.add(TextSpan(text: before));
      spans.add(WidgetSpan(
        alignment: PlaceholderAlignment.middle,
        child: Container(
          margin: EdgeInsets.only(left: spans.isEmpty ? 0 : 4),
          padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 1),
          decoration: BoxDecoration(
              color: const Color(0xFFFFFAEB),
              borderRadius: BorderRadius.circular(6)),
          child: Text(m.group(1)!,
              style: _aText(11, weight: FontWeight.w500, color: _aWarn)),
        ),
      ));
      at = m.end;
    }
    final rest = plain(cell.main.substring(at));
    if (rest.trim().isNotEmpty || spans.isEmpty)
      spans.add(TextSpan(text: rest));
    Widget content = Column(
      crossAxisAlignment:
          right ? CrossAxisAlignment.end : CrossAxisAlignment.start,
      mainAxisSize: MainAxisSize.min,
      children: [
        Text.rich(TextSpan(style: style, children: spans),
            textAlign: right ? TextAlign.right : null),
        if (cell.sub.isNotEmpty)
          Text(plain(cell.sub), style: _aText(12, color: _aMuted)),
        if (shareValue != null && shareValue <= 100)
          Container(
            width: 64,
            height: 4,
            margin: const EdgeInsets.only(top: 4),
            decoration: BoxDecoration(
                color: _aBorder, borderRadius: BorderRadius.circular(999)),
            alignment: Alignment.centerLeft,
            child: FractionallySizedBox(
              widthFactor: shareValue / 100,
              child: Container(
                  decoration: BoxDecoration(
                      color: accent, borderRadius: BorderRadius.circular(999))),
            ),
          ),
      ],
    );
    if (first && cell.sub.isNotEmpty && text.trim().isNotEmpty) {
      final initials = text
          .trim()
          .split(RegExp(r'\s+'))
          .take(2)
          .map((w) => w.characters.first.toUpperCase())
          .join();
      content = Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Container(
            width: 28,
            height: 28,
            alignment: Alignment.center,
            decoration: const BoxDecoration(
                color: Color(0xFFF0F0EE), shape: BoxShape.circle),
            child: Text(initials,
                style: _aText(11,
                    weight: FontWeight.w600, color: const Color(0xFF535862))),
          ),
          const SizedBox(width: 10),
          content,
        ],
      );
    }
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
      child: Align(
          alignment: right ? Alignment.centerRight : Alignment.centerLeft,
          child: content),
    );
  }
}

class _AssistantSteps extends StatefulWidget {
  final List<AgentStep> steps;
  final Color accent;

  /// Finished: more than one step folds into a line that opens them again.
  final bool foldable;

  const _AssistantSteps(
      {required this.steps, required this.accent, this.foldable = false});

  @override
  State<_AssistantSteps> createState() => _AssistantStepsState();
}

class _AssistantStepsState extends State<_AssistantSteps> {
  bool _open = false;

  @override
  Widget build(BuildContext context) {
    final steps = widget.steps;
    final accent = widget.accent;
    final folds = widget.foldable && steps.length > 1;
    return Semantics(
      liveRegion: !widget.foldable,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(4, 10, 4, 4),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            if (folds)
              Padding(
                padding: const EdgeInsets.only(bottom: 6),
                child: Semantics(
                  button: true,
                  expanded: _open,
                  child: InkWell(
                    onTap: () => setState(() => _open = !_open),
                    borderRadius: BorderRadius.circular(6),
                    child: Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        const Icon(Icons.check_rounded,
                            size: 14, color: _aStepFg),
                        const SizedBox(width: 8),
                        Text(
                            SynkoraChatStrings.of(context)
                                .assistantSteps(steps.length),
                            style: _aText(13, color: _aMuted, height: 1.4)),
                        Icon(
                            _open
                                ? Icons.keyboard_arrow_up_rounded
                                : Icons.keyboard_arrow_down_rounded,
                            size: 16,
                            color: _aMuted),
                      ],
                    ),
                  ),
                ),
              ),
            if (!folds || _open)
              for (final step in steps)
                Padding(
                  padding: const EdgeInsets.only(bottom: 6),
                  child: Row(
                    children: [
                      SizedBox(
                        width: 14,
                        height: 14,
                        child: step.failed
                            ? const Icon(Icons.close_rounded,
                                size: 14, color: _aFailed)
                            : step.done
                                ? const Icon(Icons.check_rounded,
                                    size: 14, color: _aStepFg)
                                : CircularProgressIndicator(
                                    strokeWidth: 2,
                                    color: accent,
                                    backgroundColor: _aBorder),
                      ),
                      const SizedBox(width: 8),
                      Flexible(
                        child: Text(step.label,
                            style: _aText(13,
                                color: step.done ? _aMuted : _aBody,
                                height: 1.4)),
                      ),
                    ],
                  ),
                ),
          ],
        ),
      ),
    );
  }
}

/// The home screen (see [SynkoraChatHome]): greeting, the chat that is open,
/// starter tiles, recent items, a help search over the topics, and Home /
/// Messages tabs.
class _AssistantHome extends StatefulWidget {
  final SynkoraChatHome home;

  /// The chat that is open, shown as a "Recent message" card that leads back to it.
  final ({String title, String preview})? openChat;

  /// The open chat has an answer the user has not read.
  final bool unseen;
  final String assistantName;
  final VoidCallback onOpenChat;
  final String welcome;
  final List<SuggestionPrompt> tiles;
  final List<AssistantCategory> categories;
  final List<SuggestionPrompt> prompts;
  final Color accent;
  final Color tint;
  final void Function(String text) onAsk;
  final VoidCallback? onClose;
  final VoidCallback onMessages;

  const _AssistantHome({
    required this.home,
    required this.openChat,
    this.unseen = false,
    required this.assistantName,
    required this.onOpenChat,
    required this.welcome,
    required this.tiles,
    required this.categories,
    required this.prompts,
    required this.accent,
    required this.tint,
    required this.onAsk,
    required this.onClose,
    required this.onMessages,
  });

  @override
  State<_AssistantHome> createState() => _AssistantHomeState();
}

class _AssistantHomeState extends State<_AssistantHome> {
  final _search = TextEditingController();
  String? _open; // the topic whose questions are listed

  @override
  void dispose() {
    _search.dispose();
    super.dispose();
  }

  String _text(SuggestionPrompt p) => p.prompt.isNotEmpty ? p.prompt : p.title;

  void _submitSearch() {
    final text = _search.text.trim();
    if (text.isNotEmpty) widget.onAsk(text);
  }

  static const _card = BoxDecoration(
    color: Colors.white,
    borderRadius: BorderRadius.all(Radius.circular(14)),
    border: Border.fromBorderSide(BorderSide(color: _aBorder)),
  );

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final top = MediaQuery.of(context).viewPadding.top;
    final query = _search.text.trim().toLowerCase();
    final found = query.isEmpty
        ? const <SuggestionPrompt>[]
        : widget.prompts
            .where((p) =>
                p.title.toLowerCase().contains(query) ||
                p.description.toLowerCase().contains(query))
            .take(6)
            .toList();
    final recent = widget.home.recentItems.take(3).toList();

    return Scaffold(
      backgroundColor: Colors.white,
      resizeToAvoidBottomInset: true,
      body: Column(
        children: [
          Expanded(
            child: SingleChildScrollView(
              key: const ValueKey('snkr-home'),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  // the greeting, on a tint that fades into the page
                  Container(
                    padding: EdgeInsets.fromLTRB(16, top + 12, 16, 18),
                    decoration: BoxDecoration(
                      gradient: LinearGradient(
                        begin: Alignment.topCenter,
                        end: Alignment.bottomCenter,
                        colors: [widget.tint, widget.tint, Colors.white],
                        stops: const [0, 0.45, 1],
                      ),
                    ),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        if (widget.onClose != null)
                          Semantics(
                            button: true,
                            label: s.close,
                            child: InkWell(
                              customBorder: const CircleBorder(),
                              onTap: widget.onClose,
                              child: Container(
                                width: 32,
                                height: 32,
                                decoration: const BoxDecoration(
                                    color: Colors.white,
                                    shape: BoxShape.circle),
                                child: const Icon(Icons.close_rounded,
                                    size: 18, color: _aInk),
                              ),
                            ),
                          ),
                        const SizedBox(height: 22),
                        Text(widget.welcome,
                            style: _aText(14, color: _aInk, height: 1.4)),
                        const SizedBox(height: 6),
                        Text(s.homeTitle,
                            style: _aText(28,
                                weight: FontWeight.w700,
                                color: _aInk,
                                height: 1.25)),
                      ],
                    ),
                  ),
                  Padding(
                    padding: const EdgeInsets.fromLTRB(16, 4, 16, 16),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.stretch,
                      children: [
                        if (widget.openChat != null) ...[
                          _openChat(s, widget.openChat!),
                          if (widget.tiles.isNotEmpty) const SizedBox(height: 12),
                        ],
                        if (widget.tiles.isNotEmpty) _tiles(),
                        if (recent.isNotEmpty) ...[
                          const SizedBox(height: 12),
                          _recent(recent),
                        ],
                        const SizedBox(height: 12),
                        _help(s, query, found),
                      ],
                    ),
                  ),
                ],
              ),
            ),
          ),
          _AssistantTabs(
            onMessages: false,
            // the dot says a chat is open behind the tab
            dot: widget.openChat != null,
            accent: widget.accent,
            onPick: widget.onMessages,
          ),
        ],
      ),
    );
  }

  // the chat that is open; picking it goes back to it
  Widget _openChat(
      SynkoraChatStrings s, ({String title, String preview}) chat) {
    return InkWell(
      key: const ValueKey('snkr-home-open-chat'),
      borderRadius: BorderRadius.circular(14),
      onTap: widget.onOpenChat,
      child: Container(
        padding: const EdgeInsets.fromLTRB(14, 10, 10, 12),
        decoration: BoxDecoration(
          color: Color.lerp(Colors.white, widget.accent, 0.06),
          borderRadius: BorderRadius.circular(14),
          border: Border.all(color: Color.lerp(_aBorder, widget.accent, 0.25)!),
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(s.recentMessage,
                style: _aText(12, weight: FontWeight.w500, color: _aMuted)),
            const SizedBox(height: 8),
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Container(
                  width: 36,
                  height: 36,
                  alignment: Alignment.center,
                  decoration: const BoxDecoration(
                      color: _aInk, shape: BoxShape.circle),
                  child: const Icon(Icons.sms_outlined,
                      size: 17, color: Colors.white),
                ),
                const SizedBox(width: 10),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(chat.title,
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: _aText(14,
                              weight: FontWeight.w600, color: _aInk)),
                      if (chat.preview.isNotEmpty)
                        Text('${widget.assistantName}: ${chat.preview}',
                            maxLines: 2,
                            overflow: TextOverflow.ellipsis,
                            style: _aText(12.5, color: _aBody, height: 1.35)),
                    ],
                  ),
                ),
                const SizedBox(width: 8),
                // the conversation is going on now
                Padding(
                  padding: const EdgeInsets.only(top: 2),
                  child: Row(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      Text(s.timeNow,
                          style: _aText(12,
                              weight: FontWeight.w600, color: widget.accent)),
                      const SizedBox(width: 6),
                      Container(
                        width: 8,
                        height: 8,
                        decoration: BoxDecoration(
                            color: widget.accent, shape: BoxShape.circle),
                      ),
                    ],
                  ),
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }

  // the starter questions, two to a row
  Widget _tiles() {
    final tiles = widget.tiles;
    return Column(
      children: [
        for (var i = 0; i < tiles.length; i += 2)
          Padding(
            padding: EdgeInsets.only(top: i == 0 ? 0 : 8),
            child: IntrinsicHeight(
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Expanded(child: _tile(tiles[i])),
                  const SizedBox(width: 8),
                  Expanded(
                      child: i + 1 < tiles.length
                          ? _tile(tiles[i + 1])
                          : const SizedBox()),
                ],
              ),
            ),
          ),
      ],
    );
  }

  Widget _tile(SuggestionPrompt prompt) {
    final icon = _aIcon(prompt.icon, size: 16, color: _aInk);
    return InkWell(
      borderRadius: BorderRadius.circular(12),
      onTap: () => widget.onAsk(_text(prompt)),
      child: Container(
        padding: const EdgeInsets.all(8),
        decoration: BoxDecoration(
          color: Colors.white,
          borderRadius: BorderRadius.circular(12),
          border: Border.all(color: _aBorderStrong),
        ),
        child: Row(
          children: [
            if (icon != null) ...[
              Container(
                width: 28,
                height: 28,
                alignment: Alignment.center,
                decoration: BoxDecoration(
                    color: const Color(0xFFF5F5F5),
                    borderRadius: BorderRadius.circular(8)),
                child: icon,
              ),
              const SizedBox(width: 8),
            ],
            Expanded(
              child: Text(prompt.title,
                  maxLines: 2,
                  overflow: TextOverflow.ellipsis,
                  style: _aText(13,
                      weight: FontWeight.w500, color: _aInk, height: 1.3)),
            ),
          ],
        ),
      ),
    );
  }

  // the user's recent items; picking one starts a chat about it
  Widget _recent(List<SynkoraChatHomeItem> items) {
    final home = widget.home;
    return Container(
      decoration: _card,
      padding: const EdgeInsets.fromLTRB(14, 12, 14, 4),
      child: Column(
        children: [
          Row(
            children: [
              Expanded(
                child: Text(home.recentTitle,
                    style: _aText(14, weight: FontWeight.w600, color: _aInk)),
              ),
              if (home.recentActionLabel != null && home.onRecentAction != null)
                InkWell(
                  onTap: home.onRecentAction,
                  child: Padding(
                    padding: const EdgeInsets.all(4),
                    child: Text(home.recentActionLabel!,
                        style:
                            _aText(12, weight: FontWeight.w500, color: _aInk)),
                  ),
                ),
            ],
          ),
          const SizedBox(height: 4),
          for (var i = 0; i < items.length; i++) ...[
            if (i > 0) const Divider(height: 1, thickness: 1, color: _aBorder),
            InkWell(
              onTap: () => widget.onAsk(items[i].message),
              child: Padding(
                padding: const EdgeInsets.symmetric(vertical: 10),
                child: Row(
                  children: [
                    if (items[i].leading != null) ...[
                      Container(
                        width: 36,
                        height: 36,
                        alignment: Alignment.center,
                        decoration: BoxDecoration(
                            color: const Color(0xFFF5F5F5),
                            borderRadius: BorderRadius.circular(8)),
                        child: items[i].leading,
                      ),
                      const SizedBox(width: 10),
                    ],
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(items[i].title,
                              style: _aText(13,
                                  weight: FontWeight.w500, color: _aInk)),
                          if (items[i].subtitle != null)
                            Text(items[i].subtitle!,
                                style: _aText(12, color: _aMuted)),
                        ],
                      ),
                    ),
                    if (items[i].trailing != null)
                      Text(items[i].trailing!,
                          style: _aText(14,
                              weight: FontWeight.w700, color: _aInk)),
                    const SizedBox(width: 6),
                    const Icon(Icons.chevron_right_rounded,
                        size: 18, color: _aMuted),
                  ],
                ),
              ),
            ),
          ],
        ],
      ),
    );
  }

  // a search over the questions, then the topics; a topic lists its questions
  Widget _help(
      SynkoraChatStrings s, String query, List<SuggestionPrompt> found) {
    Widget row(String label, VoidCallback onTap,
            {IconData end = Icons.chevron_right_rounded, bool bold = false}) =>
        InkWell(
          onTap: onTap,
          child: Padding(
            padding: const EdgeInsets.symmetric(vertical: 12),
            child: Row(
              children: [
                Expanded(
                  child: Text(label,
                      style: _aText(14,
                          weight: bold ? FontWeight.w600 : FontWeight.w400,
                          color: _aInk)),
                ),
                Icon(end, size: 18, color: _aMuted),
              ],
            ),
          ),
        );

    final rows = <Widget>[];
    if (query.isNotEmpty) {
      for (final p in found) {
        rows.add(row(p.title, () => widget.onAsk(_text(p))));
      }
      rows.add(row(s.homeAsk(_search.text.trim()), _submitSearch,
          end: Icons.arrow_upward_rounded, bold: true));
    } else {
      for (final category in widget.categories) {
        final open = _open == category.id;
        rows.add(row(category.label,
            () => setState(() => _open = open ? null : category.id),
            end: open
                ? Icons.keyboard_arrow_down_rounded
                : Icons.chevron_right_rounded,
            bold: open));
        if (open) {
          for (final p
              in widget.prompts.where((p) => p.category == category.id)) {
            rows.add(Padding(
              padding: const EdgeInsets.only(left: 12),
              child: row(p.title, () => widget.onAsk(_text(p))),
            ));
          }
        }
      }
    }

    return Container(
      decoration: _card,
      padding: const EdgeInsets.fromLTRB(14, 12, 14, 2),
      child: Column(
        children: [
          Container(
            height: 40,
            padding: const EdgeInsets.symmetric(horizontal: 10),
            decoration: BoxDecoration(
                color: const Color(0xFFF5F5F5),
                borderRadius: BorderRadius.circular(8)),
            child: Row(
              children: [
                const Icon(Icons.search_rounded, size: 18, color: _aMuted),
                const SizedBox(width: 8),
                Expanded(
                  child: TextField(
                    key: const ValueKey('snkr-home-search'),
                    controller: _search,
                    textInputAction: TextInputAction.send,
                    onChanged: (_) => setState(() {}),
                    onSubmitted: (_) => _submitSearch(),
                    style: _aText(14, color: _aInk),
                    decoration: InputDecoration(
                      isCollapsed: true,
                      border: InputBorder.none,
                      hintText: s.homeSearch,
                      hintStyle: _aText(14, color: _aSubtle),
                    ),
                  ),
                ),
              ],
            ),
          ),
          for (var i = 0; i < rows.length; i++) ...[
            if (i > 0) const Divider(height: 1, thickness: 1, color: _aBorder),
            rows[i],
          ],
        ],
      ),
    );
  }

}

/// "Rate this answer": a thumbs up and a thumbs down under an answer.
class _RateAnswer extends StatelessWidget {
  final int? rating;
  final Color accent;
  final void Function(int rating) onRate;

  const _RateAnswer(
      {required this.rating, required this.accent, required this.onRate});

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    Widget thumb(int value, IconData icon, String label) {
      final picked = rating == value;
      return Semantics(
        button: true,
        selected: picked,
        label: label,
        child: InkWell(
          key: ValueKey('snkr-rate-$value'),
          onTap: () => onRate(value),
          borderRadius: BorderRadius.circular(8),
          child: Container(
            width: 28,
            height: 28,
            decoration: BoxDecoration(
              color: picked ? accent.withValues(alpha: 0.10) : Colors.white,
              borderRadius: BorderRadius.circular(8),
              border: Border.all(
                  color: picked ? accent : _aBorderStrong,
                  width: picked ? 1.5 : 1),
            ),
            child: Icon(icon, size: 15, color: picked ? accent : _aMuted),
          ),
        ),
      );
    }

    return Padding(
      padding: const EdgeInsets.only(top: 8, left: 4),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          thumb(1, Icons.thumb_up_outlined, s.assistantRateUp),
          const SizedBox(width: 6),
          thumb(-1, Icons.thumb_down_outlined, s.assistantRateDown),
          const SizedBox(width: 8),
          Flexible(
            child: Text(
                switch (rating) {
                  1 => s.assistantRatedUp,
                  -1 => s.assistantRatedDown,
                  _ => s.assistantRateAnswer,
                },
                style: _aText(12, color: _aMuted)),
          ),
        ],
      ),
    );
  }
}

/// The sheet shown once when a chat is closed: "How satisfied are you with the
/// support you received?", five faces from very unhappy to very happy.
class _SatisfactionSheet extends StatelessWidget {
  final Color accent;

  const _SatisfactionSheet({required this.accent});

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    return SafeArea(
      top: false,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(20, 10, 20, 12),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Container(
              width: 36,
              height: 4,
              decoration: BoxDecoration(
                  color: _aBorderStrong,
                  borderRadius: BorderRadius.circular(2)),
            ),
            const SizedBox(height: 22),
            Text(s.surveyTitle,
                style: _aText(22, weight: FontWeight.w700, color: _aInk)),
            const SizedBox(height: 8),
            Text(s.surveyQuestion,
                textAlign: TextAlign.center,
                style: _aText(14, color: _aMuted, height: 1.4)),
            const SizedBox(height: 22),
            Row(
              mainAxisAlignment: MainAxisAlignment.spaceBetween,
              children: [
                for (var score = 1; score <= 5; score++)
                  InkWell(
                    key: ValueKey('snkr-survey-$score'),
                    customBorder: const CircleBorder(),
                    onTap: () => Navigator.of(context).pop(score),
                    child: Container(
                      width: 48,
                      height: 48,
                      decoration: const BoxDecoration(
                          color: Color(0xFFF5F5F5), shape: BoxShape.circle),
                      child: CustomPaint(painter: _FacePainter(score)),
                    ),
                  ),
              ],
            ),
            const SizedBox(height: 8),
            Row(
              mainAxisAlignment: MainAxisAlignment.spaceBetween,
              children: [
                Text(s.surveyVeryUnhappy, style: _aText(11, color: _aMuted)),
                Text(s.surveyVeryHappy, style: _aText(11, color: _aMuted)),
              ],
            ),
            const SizedBox(height: 14),
            TextButton(
              onPressed: () => Navigator.of(context).pop(),
              child: Text(s.surveyNotNow,
                  style: _aText(14, weight: FontWeight.w600, color: accent)),
            ),
          ],
        ),
      ),
    );
  }
}

/// One survey face: 1 very unhappy, 2 unhappy, 3 neutral, 4 happy, 5 very happy.
class _FacePainter extends CustomPainter {
  _FacePainter(this.score);

  final int score;

  @override
  void paint(Canvas canvas, Size size) {
    final c = size.center(Offset.zero);
    final ink = Paint()
      ..color = _aInk
      ..isAntiAlias = true;
    final line = Paint()
      ..color = _aInk
      ..style = PaintingStyle.stroke
      ..strokeWidth = 2
      ..strokeCap = StrokeCap.round
      ..isAntiAlias = true;
    // eyes
    canvas.drawCircle(c + const Offset(-6, -4), 1.7, ink);
    canvas.drawCircle(c + const Offset(6, -4), 1.7, ink);
    if (score == 1) {
      // angry brows
      canvas.drawLine(
          c + const Offset(-10, -10), c + const Offset(-3, -7), line);
      canvas.drawLine(c + const Offset(10, -10), c + const Offset(3, -7), line);
    }
    final mouth = Path();
    switch (score) {
      case 1:
      case 2:
        mouth
          ..moveTo(c.dx - 6, c.dy + 8)
          ..quadraticBezierTo(c.dx, c.dy + 2, c.dx + 6, c.dy + 8);
      case 3:
        mouth
          ..moveTo(c.dx - 6, c.dy + 6)
          ..lineTo(c.dx + 6, c.dy + 6);
      case 4:
        mouth
          ..moveTo(c.dx - 6, c.dy + 4)
          ..quadraticBezierTo(c.dx, c.dy + 10, c.dx + 6, c.dy + 4);
      default:
        // an open smile
        mouth
          ..moveTo(c.dx - 7, c.dy + 3)
          ..lineTo(c.dx + 7, c.dy + 3)
          ..quadraticBezierTo(c.dx, c.dy + 13, c.dx - 7, c.dy + 3)
          ..close();
        canvas.drawPath(mouth, ink);
        return;
    }
    canvas.drawPath(mouth, line);
  }

  @override
  bool shouldRepaint(_FacePainter old) => old.score != score;
}

/// Shown beside the typing shapes until the assistant's first step arrives.
/// The typing animation: a square that turns a quarter, then a triangle and a
/// circle that swell in turn, on a 0.9 second loop.
class _TypingShapes extends StatefulWidget {
  const _TypingShapes();

  @override
  State<_TypingShapes> createState() => _TypingShapesState();
}

class _TypingShapesState extends State<_TypingShapes>
    with SingleTickerProviderStateMixin {
  late final AnimationController _ctrl = AnimationController(
      vsync: this, duration: const Duration(milliseconds: 900))
    ..repeat();

  @override
  void dispose() {
    _ctrl.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => RepaintBoundary(
        child: CustomPaint(
          key: const ValueKey('snkr-typing-shapes'),
          size: const Size(24, 12),
          painter: _TypingShapesPainter(_ctrl),
        ),
      );
}

class _TypingShapesPainter extends CustomPainter {
  _TypingShapesPainter(this.t) : super(repaint: t);

  final Animation<double> t;

  static const _square = Color(0xFF02AAD9);
  static const _triangle = Color(0xFF4E26C5);
  static const _circle = Color(0xFFE45ACB);

  // 0 → 1 → 0 between [from] and [to] of the loop, eased; 0 outside it
  static double _pulse(double v, double from, double to) {
    if (v <= from || v >= to) return 0;
    final x = (v - from) / (to - from);
    return Curves.easeInOut.transform(x < 0.5 ? x * 2 : (1 - x) * 2);
  }

  @override
  void paint(Canvas canvas, Size size) {
    final v = t.value;
    // drawn on a 48 x 24 grid: each shape is 18 high, as in the design
    canvas.scale(size.width / 48, size.height / 24);
    final paint = Paint()..isAntiAlias = true;

    // square: a quarter turn in the first half of the loop
    final turn = Curves.easeInOut.transform((v / 0.5).clamp(0.0, 1.0));
    canvas.save();
    canvas.translate(9, 12);
    canvas.rotate(turn * 3.141592653589793 / 2);
    canvas.drawRect(
        const Rect.fromLTWH(-9, -9, 18, 18), paint..color = _square);
    canvas.restore();

    // triangle: points left, swells from its right edge
    final grow = 1 + 0.36 * _pulse(v, 0.13, 0.63);
    canvas.save();
    canvas.translate(30, 12);
    canvas.scale(grow);
    canvas.drawPath(
        Path()
          ..moveTo(-10, 0)
          ..lineTo(0, -9)
          ..lineTo(0, 9)
          ..close(),
        paint..color = _triangle);
    canvas.restore();

    // circle: swells last
    final swell = 1 + 0.33 * _pulse(v, 0.33, 0.77);
    canvas.drawCircle(const Offset(39, 12), 9 * swell, paint..color = _circle);
  }

  @override
  bool shouldRepaint(_TypingShapesPainter old) => false;
}

/// The glow behind the input while the assistant is working: blue through
/// violet to pink, fading out upwards, slowly breathing.
class _TypingGlow extends StatefulWidget {
  final bool on;
  final Widget child;

  const _TypingGlow({required this.on, required this.child});

  @override
  State<_TypingGlow> createState() => _TypingGlowState();
}

class _TypingGlowState extends State<_TypingGlow>
    with SingleTickerProviderStateMixin {
  late final AnimationController _ctrl = AnimationController(
      vsync: this, duration: const Duration(milliseconds: 2600));

  @override
  void initState() {
    super.initState();
    if (widget.on) _ctrl.repeat(reverse: true);
  }

  @override
  void didUpdateWidget(_TypingGlow old) {
    super.didUpdateWidget(old);
    if (widget.on == old.on) return;
    if (widget.on) {
      _ctrl.repeat(reverse: true);
    } else {
      _ctrl.stop();
    }
  }

  @override
  void dispose() {
    _ctrl.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return Stack(
      clipBehavior: Clip.none,
      children: [
        Positioned(
          left: 0,
          right: 0,
          bottom: 0,
          top: -110,
          child: IgnorePointer(
            child: AnimatedOpacity(
              opacity: widget.on ? 1 : 0,
              duration: const Duration(milliseconds: 350),
              child: CustomPaint(
                key: const ValueKey('snkr-typing-glow'),
                painter: _TypingGlowPainter(_ctrl),
              ),
            ),
          ),
        ),
        widget.child,
      ],
    );
  }
}

class _TypingGlowPainter extends CustomPainter {
  _TypingGlowPainter(this.t) : super(repaint: t);

  final Animation<double> t;

  @override
  void paint(Canvas canvas, Size size) {
    final rect = Offset.zero & size;
    final strength = 0.62 + 0.38 * Curves.easeInOut.transform(t.value);
    Color tint(int rgb) => Color(rgb).withValues(alpha: strength);
    canvas.saveLayer(rect, Paint());
    canvas.drawRect(
        rect,
        Paint()
          ..shader = LinearGradient(colors: [
            tint(0xFFA9B6E8),
            tint(0xFFB79BE3),
            tint(0xFFE8A6D6),
            tint(0xFFF8CBD5),
          ], stops: const [
            0.0,
            0.38,
            0.72,
            1.0
          ]).createShader(rect));
    // fade it out upwards
    canvas.drawRect(
        rect,
        Paint()
          ..blendMode = BlendMode.dstIn
          ..shader = const LinearGradient(
            begin: Alignment.topCenter,
            end: Alignment.bottomCenter,
            colors: [Color(0x00FFFFFF), Color(0x66FFFFFF), Color(0xFFFFFFFF)],
            stops: [0.0, 0.45, 1.0],
          ).createShader(rect));
    canvas.restore();
  }

  @override
  bool shouldRepaint(_TypingGlowPainter old) => false;
}

/// The assistant's mark: petals in the accent gradient around a white sparkle.
/// Turns while [spinning] (an answer is on its way) and settles once on show.
class _AssistantMark extends StatefulWidget {
  final double size;
  final List<Color> colors;
  final bool spinning;
  final bool glow;

  const _AssistantMark(
      {required this.size,
      required this.colors,
      this.spinning = false,
      this.glow = false});

  @override
  State<_AssistantMark> createState() => _AssistantMarkState();
}

class _AssistantMarkState extends State<_AssistantMark>
    with SingleTickerProviderStateMixin {
  late final AnimationController _turn = AnimationController(
      vsync: this, duration: const Duration(milliseconds: 1600));

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    if (MediaQuery.maybeDisableAnimationsOf(context) ?? false) return;
    if (widget.spinning) {
      _turn.repeat();
    } else if (_turn.value == 0) {
      _turn.animateTo(1, curve: Curves.easeOutCubic);
    }
  }

  @override
  void didUpdateWidget(covariant _AssistantMark old) {
    super.didUpdateWidget(old);
    if (widget.spinning == old.spinning) return;
    if (MediaQuery.maybeDisableAnimationsOf(context) ?? false) return;
    if (widget.spinning) {
      _turn.repeat();
    } else {
      // finish the current turn and stop
      _turn.animateTo(1,
          duration:
              Duration(milliseconds: ((1 - _turn.value) * 900).round() + 1));
    }
  }

  @override
  void dispose() {
    _turn.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final mark = RotationTransition(
      turns: _turn,
      child: CustomPaint(
          size: Size.square(widget.size), painter: _MarkPainter(widget.colors)),
    );
    if (!widget.glow) return mark;
    return DecoratedBox(
      decoration: BoxDecoration(
        shape: BoxShape.circle,
        boxShadow: [
          BoxShadow(
              color: widget.colors[1].withValues(alpha: 0.28),
              blurRadius: 18,
              offset: const Offset(0, 6))
        ],
      ),
      child: mark,
    );
  }
}

class _MarkPainter extends CustomPainter {
  final List<Color> colors;

  _MarkPainter(this.colors);

  @override
  void paint(Canvas canvas, Size size) {
    final r = size.width / 2;
    final center = Offset(r, r);
    final shader = LinearGradient(
      begin: Alignment.topLeft,
      end: Alignment.bottomRight,
      colors: colors,
    ).createShader(Offset.zero & size);
    final petal = Paint()..shader = shader;
    const petals = 5;
    for (var i = 0; i < petals; i++) {
      final angle = -math.pi / 2 + i * 2 * math.pi / petals;
      final c = center + Offset(math.cos(angle), math.sin(angle)) * r * 0.42;
      canvas.drawCircle(c, r * 0.5, petal);
    }
    canvas.drawCircle(center, r * 0.5, petal);
    // the sparkle
    final s = r * 0.36;
    final star = Path()
      ..moveTo(center.dx, center.dy - s)
      ..quadraticBezierTo(
          center.dx + s * 0.14, center.dy - s * 0.14, center.dx + s, center.dy)
      ..quadraticBezierTo(
          center.dx + s * 0.14, center.dy + s * 0.14, center.dx, center.dy + s)
      ..quadraticBezierTo(
          center.dx - s * 0.14, center.dy + s * 0.14, center.dx - s, center.dy)
      ..quadraticBezierTo(
          center.dx - s * 0.14, center.dy - s * 0.14, center.dx, center.dy - s)
      ..close();
    canvas.drawPath(star, Paint()..color = Colors.white);
  }

  @override
  bool shouldRepaint(covariant _MarkPainter old) => old.colors != colors;
}
