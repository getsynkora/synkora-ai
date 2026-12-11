import 'package:flutter/material.dart';
import 'package:flutter_markdown/flutter_markdown.dart';

import '../client/models.dart';
import '../l10n/synkora_chat_strings.dart';
import '../theme/chat_text_styles.dart';
import 'markdown_segments.dart';

const _kInk = Color(0xFF1A1A2E);
const _kMuted = Color(0xFF94A3B8);
const _kTableBorder = Color(0x1E0F172A);
const _kTableRow = Color(0x080F172A);

/// A table column wraps its text past this width, so one long cell can't make
/// the table endlessly wide.
const _kMaxTableColumnWidth = 220.0;

class MessageBubble extends StatelessWidget {
  final ChatMessage message;
  final Color primaryColor;
  final String? agentAvatarUrl;
  final String? agentName;
  final bool showAvatar;
  final void Function(String href)? onLinkTap;
  final void Function(String text)? onChipTap;

  const MessageBubble({
    super.key,
    required this.message,
    required this.primaryColor,
    this.agentAvatarUrl,
    this.agentName,
    this.showAvatar = true,
    this.onLinkTap,
    this.onChipTap,
  });

  bool get _isUser => message.role == MessageRole.user;
  bool get _isOperator => message.role == MessageRole.operator;

  String _formatTime(DateTime dt, SynkoraChatStrings s) {
    final diff = DateTime.now().difference(dt);
    if (diff.inMinutes < 1) return s.now;
    if (diff.inMinutes < 60) return s.minutesAgo(diff.inMinutes);
    if (diff.inHours < 24) return s.hoursAgo(diff.inHours);
    return s.daysAgo(diff.inDays);
  }

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    if (_isOperator)
      return _OperatorBubble(message: message, showAvatar: showAvatar);

    if (_isUser) {
      return _UserBubble(
        message: message,
        primaryColor: primaryColor,
        timeLabel: _formatTime(message.timestamp, s),
      );
    }

    return _AgentBubble(
      message: message,
      primaryColor: primaryColor,
      agentAvatarUrl: agentAvatarUrl,
      agentName: agentName ?? s.defaultAgentName,
      showAvatar: showAvatar,
      timeLabel: _formatTime(message.timestamp, s),
      onLinkTap: onLinkTap,
      onChipTap: onChipTap,
    );
  }
}

// ---------------------------------------------------------------------------
// Agent bubble — white card, teal avatar left, "Name · time" below
// ---------------------------------------------------------------------------

class _AgentBubble extends StatelessWidget {
  final ChatMessage message;
  final Color primaryColor;
  final String? agentAvatarUrl;
  final String agentName;
  final bool showAvatar;
  final String timeLabel;
  final void Function(String href)? onLinkTap;
  final void Function(String text)? onChipTap;

  const _AgentBubble({
    required this.message,
    required this.primaryColor,
    required this.agentAvatarUrl,
    required this.agentName,
    required this.showAvatar,
    required this.timeLabel,
    this.onLinkTap,
    this.onChipTap,
  });

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.fromLTRB(12, 4, 48, 4),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          // Avatar column — always reserve space for alignment
          SizedBox(
            width: 36,
            child: showAvatar
                ? _AgentAvatar(
                    avatarUrl: agentAvatarUrl,
                    primaryColor: primaryColor,
                  )
                : null,
          ),
          const SizedBox(width: 8),
          Flexible(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                // White card bubble
                Container(
                  decoration: BoxDecoration(
                    color: Colors.white,
                    borderRadius: const BorderRadius.only(
                      topLeft: Radius.circular(4),
                      topRight: Radius.circular(16),
                      bottomLeft: Radius.circular(16),
                      bottomRight: Radius.circular(16),
                    ),
                    boxShadow: const [
                      BoxShadow(
                        color: Color(0x12000000),
                        blurRadius: 8,
                        offset: Offset(0, 2),
                      ),
                    ],
                  ),
                  padding:
                      const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
                  child: message.isStreaming && message.content.isEmpty
                      ? _TypingDots(color: primaryColor)
                      : _MarkdownContent(
                          content: message.content,
                          primaryColor: primaryColor,
                          onLinkTap: onLinkTap,
                        ),
                ),
                if (message.actionButton != null) ...[
                  const SizedBox(height: 8),
                  _ActionBtn(
                      btn: message.actionButton!, onLinkTap: onLinkTap),
                ],
                if (message.afterChips?.isNotEmpty == true) ...[
                  const SizedBox(height: 8),
                  _AfterChipsRow(
                      chips: message.afterChips!, onChipTap: onChipTap),
                ],
                if (showAvatar) ...[
                  const SizedBox(height: 4),
                  Text(
                    '$agentName · $timeLabel',
                    style: ChatTextStyles.txtStyleRegular11.copyWith(
                      color: _kMuted,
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

// ---------------------------------------------------------------------------
// User bubble — teal pill right, "You · time" below
// ---------------------------------------------------------------------------

class _UserBubble extends StatelessWidget {
  final ChatMessage message;
  final Color primaryColor;
  final String timeLabel;

  const _UserBubble({
    required this.message,
    required this.primaryColor,
    required this.timeLabel,
  });

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.fromLTRB(48, 4, 12, 4),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.end,
        children: [
          Row(
            mainAxisAlignment: MainAxisAlignment.end,
            crossAxisAlignment: CrossAxisAlignment.end,
            children: [
              Flexible(
                child: Container(
                  decoration: BoxDecoration(
                    color: primaryColor,
                    borderRadius: const BorderRadius.only(
                      topLeft: Radius.circular(16),
                      topRight: Radius.circular(4),
                      bottomLeft: Radius.circular(16),
                      bottomRight: Radius.circular(16),
                    ),
                  ),
                  padding:
                      const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
                  child: Text(
                    message.content,
                    style: ChatTextStyles.txtStyleRegular15.copyWith(
                      color: primaryColor.computeLuminance() > 0.4
                          ? const Color(0xFF1A1A2E)
                          : Colors.white,
                      height: 1.4,
                    ),
                  ),
                ),
              ),
              const SizedBox(width: 8),
              const _UserAvatar(),
            ],
          ),
          const SizedBox(height: 4),
          Padding(
            padding: const EdgeInsets.only(right: 44),
            child: Text(
              '${SynkoraChatStrings.of(context).you} · $timeLabel',
              style: ChatTextStyles.txtStyleRegular11.copyWith(color: _kMuted),
            ),
          ),
        ],
      ),
    );
  }
}

// ---------------------------------------------------------------------------
// Operator bubble — amber tinted, "Support · time" below
// ---------------------------------------------------------------------------

class _OperatorBubble extends StatelessWidget {
  final ChatMessage message;
  final bool showAvatar;

  const _OperatorBubble({required this.message, required this.showAvatar});

  String _formatTime(DateTime dt, SynkoraChatStrings s) {
    final diff = DateTime.now().difference(dt);
    if (diff.inMinutes < 1) return s.now;
    if (diff.inMinutes < 60) return s.minutesAgo(diff.inMinutes);
    if (diff.inHours < 24) return s.hoursAgo(diff.inHours);
    return s.daysAgo(diff.inDays);
  }

  @override
  Widget build(BuildContext context) {
    final strings = SynkoraChatStrings.of(context);
    return Padding(
      padding: const EdgeInsets.fromLTRB(12, 4, 48, 4),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          SizedBox(
            width: 36,
            child: showAvatar
                ? CircleAvatar(
                    radius: 18,
                    backgroundColor: const Color(0xFFFEF3C7),
                    child: const Icon(
                      Icons.support_agent,
                      size: 17,
                      color: Color(0xFFB45309),
                    ),
                  )
                : null,
          ),
          const SizedBox(width: 8),
          Flexible(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Container(
                  decoration: BoxDecoration(
                    color: const Color(0xFFFFFBEB),
                    borderRadius: const BorderRadius.only(
                      topLeft: Radius.circular(4),
                      topRight: Radius.circular(16),
                      bottomLeft: Radius.circular(16),
                      bottomRight: Radius.circular(16),
                    ),
                    border: Border.all(color: const Color(0xFFFDE68A)),
                    boxShadow: const [
                      BoxShadow(
                        color: Color(0x08000000),
                        blurRadius: 6,
                        offset: Offset(0, 2),
                      ),
                    ],
                  ),
                  padding:
                      const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
                  child: Text(
                    message.content,
                    style: ChatTextStyles.txtStyleRegular15.copyWith(
                      color: const Color(0xFF78350F),
                      height: 1.4,
                    ),
                  ),
                ),
                if (showAvatar) ...[
                  const SizedBox(height: 4),
                  Text(
                    '${strings.support} · ${_formatTime(message.timestamp, strings)}',
                    style: ChatTextStyles.txtStyleRegular11
                        .copyWith(color: _kMuted),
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

// ---------------------------------------------------------------------------
// Avatars
// ---------------------------------------------------------------------------

class _AgentAvatar extends StatelessWidget {
  final String? avatarUrl;
  final Color primaryColor;

  const _AgentAvatar({this.avatarUrl, required this.primaryColor});

  @override
  Widget build(BuildContext context) {
    if (avatarUrl != null && avatarUrl!.isNotEmpty) {
      return CircleAvatar(
        radius: 18,
        backgroundImage: NetworkImage(avatarUrl!),
        backgroundColor: primaryColor.withValues(alpha: 0.15),
      );
    }
    return CircleAvatar(
      radius: 18,
      backgroundColor: primaryColor,
      child: const Icon(Icons.auto_awesome, size: 14, color: Colors.white),
    );
  }
}

class _UserAvatar extends StatelessWidget {
  const _UserAvatar();

  @override
  Widget build(BuildContext context) {
    return CircleAvatar(
      radius: 16,
      backgroundColor: const Color(0xFFE2E8F0),
      child: const Icon(Icons.person, size: 17, color: Color(0xFF64748B)),
    );
  }
}

// ---------------------------------------------------------------------------
// Markdown content
// ---------------------------------------------------------------------------

// StatefulWidget so the MarkdownStyleSheet is built once and cached in state,
// not reconstructed (~15 TextStyle allocations) on every 50ms throttle tick.
class _MarkdownContent extends StatefulWidget {
  final String content;
  final Color primaryColor;
  final void Function(String href)? onLinkTap;

  const _MarkdownContent({
    required this.content,
    required this.primaryColor,
    this.onLinkTap,
  });

  @override
  State<_MarkdownContent> createState() => _MarkdownContentState();
}

class _MarkdownContentState extends State<_MarkdownContent> {
  MarkdownStyleSheet? _styleSheet;
  // Tables scroll sideways, where there is no width to share out, so their
  // columns take their natural width (capped) instead of flexing.
  MarkdownStyleSheet? _tableStyleSheet;
  Color? _lastPrimaryColor;
  ThemeData? _lastTheme;

  MarkdownStyleSheet _buildStyleSheet(ThemeData theme) =>
      MarkdownStyleSheet.fromTheme(theme).copyWith(
        p: ChatTextStyles.txtStyleRegular15.copyWith(color: _kInk, height: 1.4),
        strong: ChatTextStyles.txtStyleSemiB15.copyWith(color: _kInk),
        em: ChatTextStyles.txtStyleRegular15
            .copyWith(color: _kInk, fontStyle: FontStyle.italic),
        code: TextStyle(
          backgroundColor: const Color(0xFFE2E8F0),
          fontSize: 13,
          color: widget.primaryColor,
          fontFamily: 'monospace',
        ),
        codeblockDecoration: BoxDecoration(
          color: const Color(0xFFF3F4F6),
          borderRadius: BorderRadius.circular(8),
        ),
        tableBorder: TableBorder.all(color: _kTableBorder, width: 1),
        tableHead: ChatTextStyles.txtStyleSemiB13.copyWith(color: _kInk),
        tableBody: ChatTextStyles.txtStyleRegular13
            .copyWith(color: _kInk, height: 1.3),
        tableHeadAlign: TextAlign.left,
        tableCellsPadding:
            const EdgeInsets.symmetric(horizontal: 10, vertical: 8),
        tableColumnWidth: const FlexColumnWidth(),
        tableCellsDecoration: const BoxDecoration(color: _kTableRow),
        a: TextStyle(
          color: widget.primaryColor,
          decoration: TextDecoration.underline,
          decorationColor: widget.primaryColor,
        ),
      );

  void _ensureStyleSheet(ThemeData theme) {
    if (_styleSheet == null ||
        widget.primaryColor != _lastPrimaryColor ||
        theme != _lastTheme) {
      _lastPrimaryColor = widget.primaryColor;
      _lastTheme = theme;
      _styleSheet = _buildStyleSheet(theme);
      _tableStyleSheet = _styleSheet!.copyWith(
        tableColumnWidth: const MinColumnWidth(
          IntrinsicColumnWidth(),
          FixedColumnWidth(_kMaxTableColumnWidth),
        ),
      );
    }
  }

  @override
  void didUpdateWidget(_MarkdownContent old) {
    super.didUpdateWidget(old);
    if (old.primaryColor != widget.primaryColor) {
      // Force rebuild on next build() call.
      _styleSheet = null;
    }
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    _ensureStyleSheet(theme);

    final segments = splitMarkdownTables(widget.content);
    if (!segments.any((segment) => segment.isTable)) {
      return _markdown(widget.content, _styleSheet!);
    }

    // Only the tables scroll sideways; the text around them wraps at the
    // bubble's width as usual.
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      mainAxisSize: MainAxisSize.min,
      children: [
        for (var i = 0; i < segments.length; i++) ...[
          if (i > 0) const SizedBox(height: 10),
          segments[i].isTable
              ? _ScrollableTable(
                  child: _markdown(segments[i].text, _tableStyleSheet!),
                )
              : _markdown(segments[i].text, _styleSheet!),
        ],
      ],
    );
  }

  Widget _markdown(String data, MarkdownStyleSheet styleSheet) => MarkdownBody(
        data: data,
        styleSheet: styleSheet,
        shrinkWrap: true,
        onTapLink: (text, href, title) {
          if (href != null && widget.onLinkTap != null) widget.onLinkTap!(href);
        },
      );
}

/// A table that scrolls sideways when it is wider than the bubble, with a
/// visible scrollbar so the hidden columns are discoverable.
class _ScrollableTable extends StatefulWidget {
  final Widget child;
  const _ScrollableTable({required this.child});

  @override
  State<_ScrollableTable> createState() => _ScrollableTableState();
}

class _ScrollableTableState extends State<_ScrollableTable> {
  final _controller = ScrollController();

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return Scrollbar(
      controller: _controller,
      thumbVisibility: true,
      child: SingleChildScrollView(
        controller: _controller,
        scrollDirection: Axis.horizontal,
        padding: const EdgeInsets.only(bottom: 8),
        child: widget.child,
      ),
    );
  }
}

// ---------------------------------------------------------------------------
// Typing dots
// ---------------------------------------------------------------------------

// Action button that opens a URL — matches the web widget .snkr-action-btn style
class _ActionBtn extends StatelessWidget {
  final ActionButton btn;
  final void Function(String href)? onLinkTap;
  const _ActionBtn({required this.btn, this.onLinkTap});

  @override
  Widget build(BuildContext context) {
    return GestureDetector(
      onTap: () => onLinkTap?.call(btn.url),
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 9),
        decoration: BoxDecoration(
          color: const Color(0xFFF5F3FF),
          border: Border.all(color: const Color(0xFFE4E2F7)),
          borderRadius: BorderRadius.circular(10),
        ),
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(
              btn.label,
              style: const TextStyle(
                fontSize: 14,
                fontWeight: FontWeight.w600,
                color: Color(0xFF4B46D6),
              ),
            ),
            const SizedBox(width: 6),
            const Icon(Icons.arrow_forward, size: 14, color: Color(0xFF4B46D6)),
          ],
        ),
      ),
    );
  }
}

// After-answer suggestion chip row
class _AfterChipsRow extends StatelessWidget {
  final List<String> chips;
  final void Function(String text)? onChipTap;
  const _AfterChipsRow({required this.chips, this.onChipTap});

  @override
  Widget build(BuildContext context) {
    return Wrap(
      spacing: 6,
      runSpacing: 6,
      children: chips
          .map(
            (chip) => GestureDetector(
              onTap: () => onChipTap?.call(chip),
              child: Container(
                padding:
                    const EdgeInsets.symmetric(horizontal: 12, vertical: 7),
                decoration: BoxDecoration(
                  color: Colors.white,
                  border: Border.all(color: const Color(0xFFE4E2F7)),
                  borderRadius: BorderRadius.circular(20),
                ),
                child: Text(
                  chip,
                  style: const TextStyle(
                    fontSize: 13,
                    color: Color(0xFF4B46D6),
                    fontWeight: FontWeight.w500,
                  ),
                ),
              ),
            ),
          )
          .toList(),
    );
  }
}

class _TypingDots extends StatefulWidget {
  final Color color;
  const _TypingDots({required this.color});

  @override
  State<_TypingDots> createState() => _TypingDotsState();
}

class _TypingDotsState extends State<_TypingDots>
    with SingleTickerProviderStateMixin {
  late final AnimationController _controller;

  @override
  void initState() {
    super.initState();
    _controller = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 900),
    )..repeat();
  }

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return AnimatedBuilder(
      animation: _controller,
      builder: (context, _) {
        return Row(
          mainAxisSize: MainAxisSize.min,
          children: List.generate(3, (i) {
            final t = (_controller.value - i * 0.15).clamp(0.0, 1.0);
            final scale = 0.6 + 0.4 * (t < 0.5 ? t * 2 : (1 - t) * 2);
            return Padding(
              padding: const EdgeInsets.symmetric(horizontal: 2),
              child: Transform.scale(
                scale: scale,
                child: Container(
                  width: 7,
                  height: 7,
                  decoration: BoxDecoration(
                    color: widget.color.withValues(alpha: 0.7),
                    shape: BoxShape.circle,
                  ),
                ),
              ),
            );
          }),
        );
      },
    );
  }
}
