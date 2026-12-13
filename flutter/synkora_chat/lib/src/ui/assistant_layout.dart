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

/// The soft wash behind a finished answer.
const _aWash = LinearGradient(
  begin: Alignment.topLeft,
  end: Alignment.bottomRight,
  colors: [
    Color(0xFFF3F9FF),
    Color(0xFFF8F6FF),
    Color(0xFFFFF5FA),
    Color(0xFFFFF8F1)
  ],
  stops: [0, 0.4, 0.78, 1],
);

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

  const _AssistantLayout({
    required this.controller,
    required this.baseUrl,
    this.userName,
    this.onClose,
    this.onLinkTap,
    this.pages = const [],
  });

  @override
  State<_AssistantLayout> createState() => _AssistantLayoutState();
}

class _AssistantLayoutState extends State<_AssistantLayout> {
  final _input = TextEditingController();
  final _scroll = ScrollController();
  final _focus = FocusNode();
  String? _activeCategory;
  String? _pendingText;
  bool _scrollPending = false;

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
    if (_scrollPending || _c.messages.isEmpty) return;
    _scrollPending = true;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _scrollPending = false;
      if (!mounted || !_scroll.hasClients) return;
      final max = _scroll.position.maxScrollExtent;
      if (_c.isStreaming) {
        _scroll.jumpTo(max);
      } else {
        _scroll.animateTo(max,
            duration: const Duration(milliseconds: 200), curve: Curves.easeOut);
      }
    });
  }

  bool get _busy => _c.isStreaming;

  void _ask(String text) {
    final question = text.trim();
    if (question.isEmpty || _busy) return;
    _input.clear();
    if (_c.shouldShowPreChatForm) {
      setState(() => _pendingText = question);
      return;
    }
    _c.send(question);
  }

  void _finishPreChat({String? name, String? email, String? phone}) {
    _c.submitPreChatForm(name: name, email: email, phone: phone);
    final pending = _pendingText;
    setState(() => _pendingText = null);
    if (pending != null) _c.send(pending);
  }

  Future<void> _newChat() async {
    await _c.startNewSession();
    _focus.requestFocus();
  }

  // Past conversations in a sheet; picking one opens it here.
  Future<void> _openHistory() async {
    _focus.unfocus();
    unawaited(_c.loadSessions());
    final picked = await showModalBottomSheet<String>(
      context: context,
      backgroundColor: Colors.white,
      isScrollControlled: true,
      shape: const RoundedRectangleBorder(
          borderRadius: BorderRadius.vertical(top: Radius.circular(16))),
      builder: (_) => _HistorySheet(controller: _c),
    );
    if (picked == null || !mounted || _busy) return;
    if (picked != _c.conversationId) await _c.resumeSession(picked);
  }

  void _pickCategory(String id) {
    setState(() => _activeCategory = id);
    // With a chat open, a category takes you back to its starter questions.
    if (_c.messages.isNotEmpty && !_busy) _newChat();
  }

  String get _activeCategoryId {
    final categories = _theme.categories;
    if (categories.isEmpty) return '';
    final active = _activeCategory;
    return categories.any((c) => c.id == active)
        ? active!
        : categories.first.id;
  }

  List<SuggestionPrompt> get _starters {
    final prompts = _c.config?.suggestionPrompts ?? const <SuggestionPrompt>[];
    final active = _activeCategoryId;
    if (active.isEmpty) return prompts;
    return prompts
        .where((p) => p.category.isEmpty || p.category == active)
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

    return Scaffold(
      backgroundColor: Colors.white,
      resizeToAvoidBottomInset: true,
      body: SafeArea(
        bottom: false,
        child: Column(
          children: [
            Container(
                height: 3, decoration: BoxDecoration(gradient: _gradient)),
            _header(s, title),
            const Divider(height: 1, thickness: 1, color: _aBorder),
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

  Widget _header(SynkoraChatStrings s, String title) {
    return SizedBox(
      height: 56,
      child: Padding(
        padding: const EdgeInsets.only(left: 16, right: 8),
        child: Row(
          children: [
            _AssistantMark(size: 24, colors: _accents),
            const SizedBox(width: 8),
            // The title takes all the free space, so the buttons sit at the right edge.
            Expanded(
              child: Row(
                children: [
                  Flexible(
                    child: Text(title,
                        overflow: TextOverflow.ellipsis,
                        style:
                            _aText(16, weight: FontWeight.w600, color: _aInk)),
                  ),
                  if (_theme.badge.isNotEmpty) ...[
                    const SizedBox(width: 8),
                    Container(
                      padding: const EdgeInsets.symmetric(
                          horizontal: 8, vertical: 2),
                      decoration: BoxDecoration(
                          color: const Color(0xFFF5F5F5),
                          borderRadius: BorderRadius.circular(999)),
                      child: Text(_theme.badge,
                          style: _aText(11,
                              weight: FontWeight.w600,
                              color: const Color(0xFF535862))),
                    ),
                  ],
                ],
              ),
            ),
            if (_c.canListSessions)
              _HeaderButton(
                  icon: Icons.history_rounded,
                  tooltip: s.headerYourConversations,
                  onTap: _busy ? null : _openHistory),
            if (_c.messages.isNotEmpty)
              _HeaderButton(
                  icon: Icons.edit_outlined,
                  tooltip: s.newChat,
                  onTap: _busy ? null : _newChat),
            if (widget.onClose != null)
              _HeaderButton(
                  icon: Icons.close_rounded,
                  tooltip: s.close,
                  onTap: widget.onClose),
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
    return ListView.builder(
      controller: _scroll,
      padding: const EdgeInsets.fromLTRB(16, 16, 16, 8),
      itemCount: messages.length + extra,
      itemBuilder: (context, i) {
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
          return const _ChatClosedBanner();
        }
        final msg = messages[i];
        final plan = _c.planFor(msg.id);
        if (msg.content.isEmpty && !msg.isStreaming && plan == null)
          return const SizedBox.shrink();
        return RepaintBoundary(
          key: ValueKey(msg.id),
          child: msg.role == MessageRole.user
              ? _UserRow(text: msg.content)
              : _AnswerRow(
                  message: msg,
                  activity: msg.isStreaming ? _c.activity : _c.stepsFor(msg.id),
                  accents: _accents,
                  busy: _busy,
                  onAsk: _ask,
                  onLinkTap: widget.onLinkTap,
                  pagePaths: {for (final page in widget.pages) page.path},
                  plan: plan,
                  onConfirmPlan: () => _c.confirmPlan(msg.id),
                  onCancelPlan: () => _c.cancelPlan(msg.id),
                ),
        );
      },
    );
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

  Widget _footer(SynkoraChatStrings s, {required bool canType}) {
    final bottomInset = MediaQuery.of(context).viewPadding.bottom;
    if (_c.isHandoffActive) {
      return Padding(
          padding: EdgeInsets.only(bottom: bottomInset),
          child: const _HandoffFooter());
    }
    final categories = _theme.categories;
    final canSend = canType && _input.text.trim().isNotEmpty && !_busy;
    final focused = _focus.hasFocus;
    return Container(
      decoration:
          const BoxDecoration(border: Border(top: BorderSide(color: _aBorder))),
      padding: EdgeInsets.fromLTRB(16, 10, 16, 12 + bottomInset),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        mainAxisSize: MainAxisSize.min,
        children: [
          if (categories.isNotEmpty) ...[
            SingleChildScrollView(
              scrollDirection: Axis.horizontal,
              child: Row(
                children: [
                  for (final category in categories) ...[
                    _CategoryChip(
                      category: category,
                      active: category.id == _activeCategoryId,
                      gradient: _gradient,
                      onTap: () => _pickCategory(category.id),
                    ),
                    const SizedBox(width: 6),
                  ],
                ],
              ),
            ),
            const SizedBox(height: 10),
          ],
          // the composer: its edge turns into the gradient while typing
          AnimatedContainer(
            duration: const Duration(milliseconds: 120),
            padding: EdgeInsets.all(focused ? 1.5 : 1),
            decoration: BoxDecoration(
              gradient: focused ? _gradient : null,
              color: focused ? null : _aBorderStrong,
              borderRadius: BorderRadius.circular(12),
              boxShadow: focused
                  ? [
                      BoxShadow(
                          color: _accents[1].withValues(alpha: 0.16),
                          blurRadius: 12,
                          spreadRadius: 2)
                    ]
                  : const [
                      BoxShadow(
                          color: Color(0x0D0A0D12),
                          blurRadius: 2,
                          offset: Offset(0, 1))
                    ],
            ),
            child: Container(
              padding: const EdgeInsets.fromLTRB(12, 8, 8, 8),
              decoration: BoxDecoration(
                  color: Colors.white,
                  borderRadius: BorderRadius.circular(focused ? 10.5 : 11)),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  TextField(
                    controller: _input,
                    focusNode: _focus,
                    enabled: canType,
                    minLines: 1,
                    maxLines: 5,
                    textInputAction: TextInputAction.send,
                    onSubmitted: (_) => _ask(_input.text),
                    style: _aText(15, color: _aInk, height: 1.4),
                    cursorColor: _accents[1],
                    decoration: InputDecoration(
                      isCollapsed: true,
                      border: InputBorder.none,
                      hintText: _placeholder(s),
                      hintStyle: _aText(15, color: _aMuted, height: 1.4),
                      contentPadding: const EdgeInsets.symmetric(vertical: 6),
                    ),
                  ),
                  const SizedBox(height: 4),
                  Row(
                    children: [
                      const Spacer(),
                      Semantics(
                        button: true,
                        label: s.send,
                        child: GestureDetector(
                          onTap: canSend ? () => _ask(_input.text) : null,
                          child: AnimatedContainer(
                            duration: const Duration(milliseconds: 120),
                            width: 34,
                            height: 34,
                            decoration: BoxDecoration(
                              shape: BoxShape.circle,
                              gradient: canSend
                                  ? LinearGradient(
                                      colors: _accents,
                                      begin: Alignment.topLeft,
                                      end: Alignment.bottomRight)
                                  : null,
                              color: canSend ? null : _aBorderStrong,
                            ),
                            child: const Icon(Icons.send_rounded,
                                size: 17, color: Colors.white),
                          ),
                        ),
                      ),
                    ],
                  ),
                ],
              ),
            ),
          ),
          if (_theme.disclaimer.isNotEmpty) ...[
            const SizedBox(height: 8),
            Text(_theme.disclaimer,
                textAlign: TextAlign.center,
                style: _aText(11, color: _aSubtle, height: 1.45)),
          ],
        ],
      ),
    );
  }

  String _placeholder(SynkoraChatStrings s) {
    final p = _theme.placeholder.trim();
    return p.isEmpty || p == 'Type a message...' ? s.messagePlaceholder : p;
  }
}

class _HeaderButton extends StatelessWidget {
  final IconData icon;
  final String tooltip;
  final VoidCallback? onTap;

  const _HeaderButton({required this.icon, required this.tooltip, this.onTap});

  @override
  Widget build(BuildContext context) {
    return IconButton(
      tooltip: tooltip,
      onPressed: onTap,
      icon: Icon(icon, size: 20),
      color: const Color(0xFF535862),
      disabledColor: _aSubtle,
      style: IconButton.styleFrom(
          shape:
              RoundedRectangleBorder(borderRadius: BorderRadius.circular(8))),
    );
  }
}

// The user's past conversations, newest first. Pops with the picked one's id.
class _HistorySheet extends StatelessWidget {
  final SynkoraChatController controller;

  const _HistorySheet({required this.controller});

  String _when(DateTime at, SynkoraChatStrings s) {
    final diff = DateTime.now().difference(at);
    if (diff.inMinutes < 1) return s.now;
    if (diff.inMinutes < 60) return s.minutesAgo(diff.inMinutes);
    if (diff.inHours < 24) return s.hoursAgo(diff.inHours);
    if (diff.inDays < 7) return s.daysAgo(diff.inDays);
    return s.weeksAgo(diff.inDays ~/ 7);
  }

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final maxHeight = MediaQuery.of(context).size.height * 0.7;
    return SafeArea(
      child: ConstrainedBox(
        constraints: BoxConstraints(maxHeight: maxHeight),
        child: ListenableBuilder(
          listenable: controller,
          builder: (context, _) {
            final sessions = controller.sessions;
            final Widget body;
            if (sessions.isEmpty && controller.sessionsLoading) {
              body = const Padding(
                padding: EdgeInsets.all(32),
                child: Center(child: CircularProgressIndicator(strokeWidth: 2)),
              );
            } else if (sessions.isEmpty) {
              body = Padding(
                padding: const EdgeInsets.all(32),
                child: Center(
                    child: Text(s.noPreviousSessions,
                        style: _aText(14, color: _aMuted))),
              );
            } else {
              body = Flexible(
                child: ListView.separated(
                  shrinkWrap: true,
                  padding: const EdgeInsets.fromLTRB(16, 0, 16, 16),
                  itemCount: sessions.length,
                  separatorBuilder: (_, __) => const SizedBox(height: 6),
                  itemBuilder: (context, i) {
                    final session = sessions[i];
                    final current = session.id == controller.conversationId;
                    final preview = (session.firstMessage ?? '').trim();
                    return Material(
                      color: current ? _aChipBg : Colors.white,
                      shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(10),
                        side: BorderSide(color: current ? _aStepBg : _aBorder),
                      ),
                      child: InkWell(
                        borderRadius: BorderRadius.circular(10),
                        onTap: () => Navigator.of(context).pop(session.id),
                        child: Padding(
                          padding: const EdgeInsets.symmetric(
                              horizontal: 12, vertical: 10),
                          child: Row(
                            children: [
                              Expanded(
                                child: Column(
                                  crossAxisAlignment: CrossAxisAlignment.start,
                                  children: [
                                    Text(
                                        preview.isEmpty
                                            ? s.conversation
                                            : preview,
                                        maxLines: 1,
                                        overflow: TextOverflow.ellipsis,
                                        style: _aText(14,
                                            weight: FontWeight.w500,
                                            color: _aInk)),
                                    const SizedBox(height: 2),
                                    Text(_when(session.lastActivityAt, s),
                                        style: _aText(12, color: _aMuted)),
                                  ],
                                ),
                              ),
                              const Icon(Icons.chevron_right_rounded,
                                  size: 18, color: _aSubtle),
                            ],
                          ),
                        ),
                      ),
                    );
                  },
                ),
              );
            }
            return Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Padding(
                  padding: const EdgeInsets.fromLTRB(20, 16, 8, 8),
                  child: Row(
                    children: [
                      Expanded(
                        child: Text(s.headerYourConversations,
                            style: _aText(16,
                                weight: FontWeight.w600, color: _aInk)),
                      ),
                      _HeaderButton(
                          icon: Icons.close_rounded,
                          tooltip: s.close,
                          onTap: () => Navigator.of(context).pop()),
                    ],
                  ),
                ),
                body,
              ],
            );
          },
        ),
      ),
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

  const _UserRow({required this.text});

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.only(bottom: 14),
      child: Align(
        alignment: Alignment.centerRight,
        child: ConstrainedBox(
          constraints:
              BoxConstraints(maxWidth: MediaQuery.of(context).size.width * 0.8),
          child: Container(
            padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
            decoration: const BoxDecoration(
              color: _aInk,
              borderRadius: BorderRadius.only(
                topLeft: Radius.circular(14),
                topRight: Radius.circular(4),
                bottomLeft: Radius.circular(14),
                bottomRight: Radius.circular(14),
              ),
            ),
            child: SelectableText(text,
                style: _aText(15, color: Colors.white, height: 1.4)),
          ),
        ),
      ),
    );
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
        !pagePaths.contains(href.split(RegExp(r'[?#]')).first);
    final kept = <String>[];
    final actions = <({String label, String href})>[];
    final questions = <String>[];
    for (final line in content.split('\n')) {
      final match = _lineLink.firstMatch(line);
      if (match == null) {
        kept.add(line.replaceAllMapped(_anyLink,
            (m) => unknownPage(m.group(2)!) ? m.group(1)! : m.group(0)!));
        continue;
      }
      final label = match.group(1)!.trim();
      final href = match.group(2)!.trim();
      if (unknownPage(href)) continue;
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
  final List<AgentStep> activity;
  final List<Color> accents;
  final bool busy;
  final void Function(String question) onAsk;
  final void Function(String href)? onLinkTap;
  final Set<String> pagePaths;
  final ChangePlan? plan;
  final VoidCallback? onConfirmPlan;
  final VoidCallback? onCancelPlan;

  const _AnswerRow({
    required this.message,
    this.activity = const [],
    required this.accents,
    required this.busy,
    required this.onAsk,
    this.onLinkTap,
    this.pagePaths = const {},
    this.plan,
    this.onConfirmPlan,
    this.onCancelPlan,
  });

  @override
  Widget build(BuildContext context) {
    final streaming = message.isStreaming;
    return Padding(
      padding: const EdgeInsets.only(bottom: 14),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Padding(
            padding: const EdgeInsets.only(top: 6),
            child:
                _AssistantMark(size: 26, colors: accents, spinning: streaming),
          ),
          const SizedBox(width: 8),
          Flexible(
            child: streaming && message.content.isEmpty
                ? (activity.isEmpty
                    ? const _AssistantTyping()
                    : _AssistantSteps(steps: activity, accent: accents[1]))
                : _withSteps(_AnswerBubble(
                    content: message.content,
                    done: !streaming,
                    busy: busy,
                    onAsk: onAsk,
                    onLinkTap: onLinkTap,
                    pagePaths: pagePaths,
                    footer: plan == null
                        ? null
                        : _PlanCard(
                            plan: plan!,
                            accent: accents[1],
                            busy: busy,
                            onConfirm: onConfirmPlan,
                            onCancel: onCancelPlan,
                          ),
                  )),
          ),
        ],
      ),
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

  const _AnswerBubble({
    required this.content,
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
    if (tap != null) tap(href);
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
    return Stack(
      children: [
        Positioned.fill(
          child: FadeTransition(
            opacity: _arrive,
            child: Container(
              decoration: BoxDecoration(
                  gradient: _aWash, borderRadius: BorderRadius.circular(16)),
            ),
          ),
        ),
        Padding(
          padding: const EdgeInsets.fromLTRB(16, 12, 16, 16),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              if (parts.markdown.isNotEmpty)
                MarkdownBody(
                  data: parts.markdown,
                  selectable: true,
                  softLineBreak: true,
                  styleSheet: _answerStyle(),
                  bulletBuilder: _bullet,
                  onTapLink: (text, href, title) {
                    if (href != null) _openLink(href);
                  },
                ),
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
                            Material(
                              color: Colors.white,
                              shape: RoundedRectangleBorder(
                                borderRadius: BorderRadius.circular(8),
                                side: const BorderSide(color: _aBorder),
                              ),
                              clipBehavior: Clip.antiAlias,
                              child: InkWell(
                                onTap: widget.busy
                                    ? null
                                    : () => widget.onAsk(question),
                                child: Padding(
                                  padding: const EdgeInsets.symmetric(
                                      horizontal: 12, vertical: 10),
                                  child: Text(question,
                                      style: _aText(14,
                                          weight: FontWeight.w600,
                                          color: const Color(0xFF2B5BD7))),
                                ),
                              ),
                            ),
                            const SizedBox(height: 6),
                          ],
                        ],
                      ],
                    ),
                  ),
                ),
            ],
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

/// What the agent is doing while the answer is on its way: the current step
/// turns, finished ones are ticked.
/// The card for a change the agent wants to make: its title, the steps and the
/// agent's confirm label. Once confirmed it shows progress and ticks each step
/// off as the tool call doing it finishes.
class _PlanCard extends StatelessWidget {
  final ChangePlan plan;
  final Color accent;
  final bool busy;
  final VoidCallback? onConfirm;
  final VoidCallback? onCancel;

  const _PlanCard(
      {required this.plan,
      required this.accent,
      required this.busy,
      this.onConfirm,
      this.onCancel});

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final proposed = plan.status == ChangePlanStatus.proposed;
    final confirmed = plan.status == ChangePlanStatus.confirmed;
    final body = _aText(14,
        color: plan.status == ChangePlanStatus.cancelled ? _aSubtle : _aBody,
        height: 1.5);
    return Container(
      padding: const EdgeInsets.fromLTRB(16, 14, 16, 14),
      decoration: BoxDecoration(
        color: Colors.white,
        borderRadius: BorderRadius.circular(14),
        border: Border.all(color: _aBorder),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Row(
            children: [
              const Icon(Icons.verified_user_outlined, size: 20, color: _aWarn),
              const SizedBox(width: 10),
              Expanded(
                  child: Text(plan.title,
                      style:
                          _aText(15, weight: FontWeight.w600, color: _aInk))),
            ],
          ),
          if (confirmed) ...[
            const SizedBox(height: 14),
            ClipRRect(
              borderRadius: BorderRadius.circular(999),
              child: TweenAnimationBuilder<double>(
                tween: Tween(end: plan.progress),
                duration: const Duration(milliseconds: 400),
                builder: (context, value, _) => LinearProgressIndicator(
                  value: value,
                  minHeight: 6,
                  color: accent,
                  backgroundColor: _aStepBg,
                ),
              ),
            ),
          ],
          const SizedBox(height: 8),
          for (final step in plan.steps)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 5),
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  SizedBox(width: 22, height: 22, child: _mark(step.state)),
                  const SizedBox(width: 10),
                  Expanded(
                    child: MarkdownBody(
                      data: step.text,
                      styleSheet: MarkdownStyleSheet(
                        p: body,
                        code:
                            _aText(13.5, weight: FontWeight.w600, color: _aInk)
                                .copyWith(backgroundColor: _aChipBg),
                      ),
                    ),
                  ),
                  if (step.state == PlanStepState.done ||
                      step.state == PlanStepState.failed)
                    Padding(
                      padding: const EdgeInsets.only(left: 8, top: 1),
                      child: Text(
                        step.state == PlanStepState.done
                            ? s.assistantStepDone
                            : s.assistantStepFailed,
                        style: _aText(13,
                            color: step.state == PlanStepState.done
                                ? _aMuted
                                : _aFailed),
                      ),
                    ),
                ],
              ),
            ),
          if (proposed) ...[
            const SizedBox(height: 12),
            Wrap(
              spacing: 10,
              runSpacing: 10,
              children: [
                FilledButton(
                  onPressed: busy ? null : onConfirm,
                  style: FilledButton.styleFrom(
                    backgroundColor: _aInk,
                    minimumSize: const Size(0, 40),
                    shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(10)),
                  ),
                  child: Text(plan.confirmLabel,
                      style: _aText(14,
                          weight: FontWeight.w600, color: Colors.white)),
                ),
                OutlinedButton(
                  onPressed: busy ? null : onCancel,
                  style: OutlinedButton.styleFrom(
                    side: const BorderSide(color: _aBorderStrong),
                    minimumSize: const Size(0, 40),
                    shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(10)),
                  ),
                  child: Text(s.assistantCancel,
                      style: _aText(14, weight: FontWeight.w600, color: _aInk)),
                ),
              ],
            ),
          ] else ...[
            const SizedBox(height: 12),
            const Divider(height: 1, color: _aBorder),
            const SizedBox(height: 12),
            Row(
              children: [
                if (confirmed) ...[
                  const Icon(Icons.check_rounded, size: 18, color: _aDone),
                  const SizedBox(width: 6),
                ],
                Text(
                  confirmed ? s.assistantConfirmed : s.assistantCancelled,
                  style: _aText(14,
                      weight: FontWeight.w600,
                      color: confirmed ? _aDone : _aMuted),
                ),
              ],
            ),
          ],
        ],
      ),
    );
  }

  Widget _mark(PlanStepState state) {
    switch (state) {
      case PlanStepState.running:
        return Padding(
          padding: const EdgeInsets.all(4),
          child: CircularProgressIndicator(
              strokeWidth: 2, color: accent, backgroundColor: _aBorder),
        );
      case PlanStepState.done:
        return const DecoratedBox(
          decoration: BoxDecoration(color: _aDoneBg, shape: BoxShape.circle),
          child: Icon(Icons.check_rounded, size: 14, color: _aDone),
        );
      case PlanStepState.failed:
        return const DecoratedBox(
          decoration: BoxDecoration(color: _aFailedBg, shape: BoxShape.circle),
          child: Icon(Icons.close_rounded, size: 14, color: _aFailed),
        );
      case PlanStepState.pending:
        return Center(
          child: Container(
              width: 5,
              height: 5,
              decoration:
                  const BoxDecoration(color: _aSubtle, shape: BoxShape.circle)),
        );
    }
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

class _AssistantTyping extends StatefulWidget {
  const _AssistantTyping();

  @override
  State<_AssistantTyping> createState() => _AssistantTypingState();
}

class _AssistantTypingState extends State<_AssistantTyping>
    with SingleTickerProviderStateMixin {
  late final AnimationController _ctrl = AnimationController(
      vsync: this, duration: const Duration(milliseconds: 1000))
    ..repeat();

  @override
  void dispose() {
    _ctrl.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return SizedBox(
      height: 40,
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 16),
        child: AnimatedBuilder(
          animation: _ctrl,
          builder: (context, _) => Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              for (var i = 0; i < 3; i++) ...[
                Builder(builder: (context) {
                  final t = ((_ctrl.value - i * 0.15) % 1.0);
                  final lift =
                      t < 0.4 ? (t / 0.4) : (t < 0.8 ? (0.8 - t) / 0.4 : 0.0);
                  return Transform.translate(
                    offset: Offset(0, -3 * lift),
                    child: Opacity(
                      opacity: 0.3 + 0.7 * lift,
                      child: Container(
                        width: 6,
                        height: 6,
                        decoration: const BoxDecoration(
                            color: _aSubtle, shape: BoxShape.circle),
                      ),
                    ),
                  );
                }),
                if (i < 2) const SizedBox(width: 4),
              ],
            ],
          ),
        ),
      ),
    );
  }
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
