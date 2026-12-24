part of 'synkora_chat_widget.dart';

// The Messages tab of the assistant layout: the user's conversations, the ones still going
// on first, then the ones that have ended, and a button that starts a new one.

/// The Home and Messages tabs under both screens.
class _AssistantTabs extends StatelessWidget {
  /// Whether Messages is the tab in front (else Home).
  final bool onMessages;
  final bool dot;
  final Color accent;

  /// The other tab was picked.
  final VoidCallback onPick;

  const _AssistantTabs({
    required this.onMessages,
    required this.dot,
    required this.accent,
    required this.onPick,
  });

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    Widget tab(IconData icon, String label,
            {required bool on, bool dot = false, Key? key}) =>
        Expanded(
          child: InkWell(
            key: key,
            onTap: on ? null : onPick,
            child: Padding(
              padding: const EdgeInsets.only(top: 8, bottom: 6),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                children: [
                  Stack(
                    clipBehavior: Clip.none,
                    children: [
                      Icon(icon, size: 22, color: on ? _aInk : _aSubtle),
                      if (dot)
                        Positioned(
                          right: -2,
                          top: -1,
                          child: Container(
                            key: const ValueKey('snkr-home-chat-dot'),
                            width: 7,
                            height: 7,
                            decoration: BoxDecoration(
                                color: accent, shape: BoxShape.circle),
                          ),
                        ),
                    ],
                  ),
                  const SizedBox(height: 2),
                  Text(label,
                      style: _aText(11,
                          weight: on ? FontWeight.w600 : FontWeight.w400,
                          color: on ? _aInk : _aSubtle)),
                ],
              ),
            ),
          ),
        );
    return DecoratedBox(
      decoration: const BoxDecoration(
          color: Colors.white,
          border: Border(top: BorderSide(color: _aBorder))),
      child: SafeArea(
        top: false,
        child: Row(
          children: [
            tab(Icons.home_outlined, s.homeTabHome,
                on: !onMessages, key: const ValueKey('snkr-tab-home')),
            tab(Icons.chat_bubble_outline_rounded, s.homeTabMessages,
                on: onMessages,
                dot: dot,
                key: const ValueKey('snkr-tab-messages')),
          ],
        ),
      ),
    );
  }
}

class _AssistantMessages extends StatefulWidget {
  final SynkoraChatController controller;
  final String assistantName;
  final Color accent;

  /// The chat that is open, which this device knows best.
  final ({String title, String preview})? openChat;

  /// Whether the Home and Messages tabs are shown (the layout has a home screen).
  final bool tabs;
  final VoidCallback onBack;
  final VoidCallback onHome;
  final void Function(String conversationId) onOpen;
  final VoidCallback onNew;

  const _AssistantMessages({
    required this.controller,
    required this.assistantName,
    required this.accent,
    required this.openChat,
    required this.tabs,
    required this.onBack,
    required this.onHome,
    required this.onOpen,
    required this.onNew,
  });

  @override
  State<_AssistantMessages> createState() => _AssistantMessagesState();
}

class _AssistantMessagesState extends State<_AssistantMessages> {
  // ended conversations shown before "View all"
  static const _fewEnded = 2;
  bool _allEnded = false;

  SynkoraChatController get _c => widget.controller;

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final busy = _c.isStreaming;
    final sessions = _c.sessions;
    final openId = _c.conversationId;
    final open = widget.openChat;
    // The open chat belongs in the list even before the server lists it (its first
    // message was only just sent).
    final listed = sessions.any((x) => x.id == openId);
    final active = [
      for (final x in sessions)
        if (x.isActive) x,
    ];
    final ended = [
      for (final x in sessions)
        if (!x.isActive) x,
    ];
    final unlistedOpen = open != null && !listed;
    final activeCount = active.length + (unlistedOpen ? 1 : 0);
    final shownEnded = _allEnded ? ended : ended.take(_fewEnded).toList();
    final empty = activeCount == 0 && ended.isEmpty;

    return Scaffold(
      backgroundColor: Colors.white,
      body: SafeArea(
        bottom: false,
        child: Column(
          children: [
            SizedBox(
              height: 56,
              width: double.infinity,
              child: Stack(
                alignment: Alignment.center,
                children: [
                  Text(s.homeTabMessages,
                      style: _aText(20, weight: FontWeight.w600, color: _aInk)),
                  PositionedDirectional(
                    start: 8,
                    child: IconButton(
                      key: const ValueKey('snkr-messages-back'),
                      tooltip:
                          MaterialLocalizations.of(context).backButtonTooltip,
                      onPressed: widget.onBack,
                      icon: const Icon(Icons.chevron_left_rounded,
                          size: 28, color: _aInk),
                    ),
                  ),
                ],
              ),
            ),
            Expanded(
              child: empty && _c.sessionsLoading
                  ? Center(
                      child: SizedBox(
                          width: 22,
                          height: 22,
                          child: CircularProgressIndicator(
                              strokeWidth: 2, color: widget.accent)))
                  : ListView(
                      key: const ValueKey('snkr-messages'),
                      padding: const EdgeInsets.only(bottom: 20),
                      children: [
                        if (empty)
                          Padding(
                            padding: const EdgeInsets.fromLTRB(24, 48, 24, 28),
                            child: Text(s.assistantNoChats,
                                textAlign: TextAlign.center,
                                style: _aText(15, color: _aMuted, height: 1.4)),
                          ),
                        if (activeCount > 0)
                          _heading(s.messagesActive, activeCount),
                        if (unlistedOpen)
                          _row(
                            s,
                            id: openId,
                            title: open.title,
                            preview: '${widget.assistantName}: ${open.preview}',
                            when: s.timeNow,
                            current: true,
                            ended: false,
                            busy: busy,
                          ),
                        for (final x in active)
                          _row(
                            s,
                            id: x.id,
                            title: x.id == openId && open != null
                                ? open.title
                                : _title(s, x),
                            preview: x.id == openId && open != null
                                ? '${widget.assistantName}: ${open.preview}'
                                : _preview(x),
                            when: _when(context, s, x.lastActivityAt),
                            current: x.id == openId,
                            ended: false,
                            busy: busy,
                          ),
                        if (ended.isNotEmpty) ...[
                          const SizedBox(height: 12),
                          _heading(s.messagesResolved, ended.length),
                          for (final x in shownEnded)
                            _row(
                              s,
                              id: x.id,
                              title: _title(s, x),
                              preview: _preview(x),
                              when: _when(context, s, x.lastActivityAt),
                              current: x.id == openId,
                              ended: true,
                              busy: busy,
                            ),
                          if (ended.length > _fewEnded && !_allEnded)
                            InkWell(
                              key: const ValueKey('snkr-messages-all-ended'),
                              onTap: () => setState(() => _allEnded = true),
                              child: Padding(
                                padding:
                                    const EdgeInsets.fromLTRB(24, 16, 16, 16),
                                child: Row(
                                  children: [
                                    Expanded(
                                      child: Text(s.messagesViewAllResolved,
                                          style: _aText(15,
                                              weight: FontWeight.w500,
                                              color: _aInk)),
                                    ),
                                    Text('${ended.length}',
                                        style: _aText(14, color: _aMuted)),
                                    const SizedBox(width: 8),
                                    const Icon(Icons.chevron_right_rounded,
                                        size: 20, color: _aMuted),
                                  ],
                                ),
                              ),
                            ),
                        ],
                        Padding(
                          padding: const EdgeInsets.fromLTRB(24, 12, 24, 0),
                          child: OutlinedButton.icon(
                            key: const ValueKey('snkr-messages-new'),
                            onPressed: busy ? null : widget.onNew,
                            icon: const Icon(Icons.add_rounded, size: 20),
                            label: Text(s.startNewConversation,
                                style: _aText(15,
                                    weight: FontWeight.w500, color: _aInk)),
                            style: OutlinedButton.styleFrom(
                              foregroundColor: _aInk,
                              backgroundColor: Colors.white,
                              minimumSize: const Size.fromHeight(52),
                              side: const BorderSide(color: _aBorderStrong),
                              shape: const StadiumBorder(),
                            ),
                          ),
                        ),
                      ],
                    ),
            ),
            if (widget.tabs)
              _AssistantTabs(
                onMessages: true,
                dot: _c.hasUnseenAnswer,
                accent: widget.accent,
                onPick: widget.onHome,
              ),
          ],
        ),
      ),
    );
  }

  String _title(SynkoraChatStrings s, WidgetSession x) {
    final first = (x.firstMessage ?? '').trim();
    return first.isEmpty ? s.conversation : first;
  }

  String _preview(WidgetSession x) {
    final last = _aPlain(_AnswerParts.parse(x.lastMessage ?? '').markdown);
    if (last.isEmpty) return '';
    return x.lastMessageByUser ? last : '${widget.assistantName}: $last';
  }

  // "Now", "5m", "2h", "Yesterday", then the day
  String _when(BuildContext context, SynkoraChatStrings s, DateTime at) {
    final now = DateTime.now();
    final local = at.toLocal();
    final passed = now.difference(local);
    if (passed.inMinutes < 1) return s.timeNow;
    if (passed.inHours < 1) return s.timeMinutes(passed.inMinutes);
    final today = DateTime(now.year, now.month, now.day);
    final day = DateTime(local.year, local.month, local.day);
    if (day == today) return s.timeHours(passed.inHours);
    if (today.difference(day).inDays == 1) return s.timeYesterday;
    final words =
        Localizations.of<MaterialLocalizations>(context, MaterialLocalizations);
    if (words == null) return _aDay(context, local);
    return local.year == now.year
        ? words.formatShortMonthDay(local)
        : words.formatMediumDate(local);
  }

  Widget _heading(String label, int count) {
    return Padding(
      padding: const EdgeInsets.fromLTRB(24, 12, 24, 10),
      child: Row(
        children: [
          Text(label, style: _aText(18, weight: FontWeight.w600, color: _aInk)),
          const SizedBox(width: 8),
          Container(
            padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 1),
            decoration: BoxDecoration(
                color: _aFill, borderRadius: BorderRadius.circular(999)),
            child: Text('$count',
                style: _aText(12, weight: FontWeight.w500, color: _aBody)),
          ),
        ],
      ),
    );
  }

  Widget _row(
    SynkoraChatStrings s, {
    required String? id,
    required String title,
    required String preview,
    required String when,
    required bool current,
    required bool ended,
    required bool busy,
  }) {
    final unseen = current && _c.hasUnseenAnswer;
    final ink = ended ? _aMuted : _aInk;
    return Material(
      // the conversation that is open stands out
      color: current && !ended
          ? Color.lerp(Colors.white, widget.accent, 0.07)
          : Colors.white,
      child: InkWell(
        key: ValueKey('snkr-messages-row-${id ?? 'open'}'),
        onTap: busy && !current
            ? null
            : () => id == null ? widget.onBack() : widget.onOpen(id),
        child: Container(
          padding: const EdgeInsets.fromLTRB(24, 14, 20, 14),
          decoration: const BoxDecoration(
              border: Border(bottom: BorderSide(color: _aBorder))),
          child: Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Container(
                width: 44,
                height: 44,
                alignment: Alignment.center,
                decoration: BoxDecoration(
                    color: current && !ended ? Colors.white : _aFill,
                    shape: BoxShape.circle),
                child: Icon(Icons.sms_outlined,
                    size: 20, color: ended ? _aSubtle : _aInk),
              ),
              const SizedBox(width: 14),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Row(
                      children: [
                        Expanded(
                          child: Text(title,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: _aText(15.5,
                                  weight: FontWeight.w600, color: ink)),
                        ),
                        const SizedBox(width: 10),
                        Text(when,
                            style: _aText(12.5,
                                weight:
                                    unseen ? FontWeight.w600 : FontWeight.w400,
                                color: unseen ? widget.accent : _aMuted)),
                        if (unseen) ...[
                          const SizedBox(width: 6),
                          Container(
                            key: const ValueKey('snkr-messages-unseen'),
                            width: 8,
                            height: 8,
                            decoration: BoxDecoration(
                                color: widget.accent, shape: BoxShape.circle),
                          ),
                        ],
                        if (ended) ...[
                          const SizedBox(width: 6),
                          const Icon(Icons.chevron_right_rounded,
                              size: 20, color: _aSubtle),
                        ],
                      ],
                    ),
                    if (preview.isNotEmpty) ...[
                      const SizedBox(height: 3),
                      Text(preview,
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: _aText(13.5,
                              color: ended ? _aSubtle : _aBody, height: 1.35)),
                    ],
                  ],
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
