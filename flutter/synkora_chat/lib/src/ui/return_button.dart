part of 'synkora_chat_widget.dart';

// The way back to the chat from a screen an answer opened.
//
// An answer can carry a button that opens a screen of the host app ("Open
// Wallet"). On that screen the steps of the answer are out of sight. This
// button floats over the app from that moment, and opens the same conversation
// as a sheet over the screen, so the user can read a step, close the sheet, do
// it and look again.
//
// It shows only after the chat sent the user to a screen: never before, and no
// longer once they are back in the chat, the conversation ends or
// SynkoraChatController.returnExpiry passes. The host app says on which
// screens it may show.

/// A floating button back to the chat. Put it in a [Stack] above the app's
/// navigator, so it stays while screens change and sits above their sheets:
///
/// ```dart
/// MaterialApp(
///   builder: (context, child) => Stack(children: [
///     child!,
///     SynkoraChatReturnButton(
///       controller: chat,
///       allowed: !screensWithoutIt.contains(currentRoute),
///       onTap: () => showSynkoraChatSheet(navigatorKey.currentContext!, ...),
///     ),
///   ]),
/// )
/// ```
class SynkoraChatReturnButton extends StatefulWidget {
  final SynkoraChatController controller;

  /// Whether the screen now in front may show the button. Pass false on
  /// screens where a floating button would be in the way: a map during a
  /// ride, a scanner, entering payment details.
  final bool allowed;

  /// Open the chat here, usually with [showSynkoraChatSheet].
  final VoidCallback onTap;

  /// Gap kept to the edges of the screen, on top of its safe area.
  final EdgeInsets margin;

  const SynkoraChatReturnButton({
    super.key,
    required this.controller,
    required this.onTap,
    this.allowed = true,
    this.margin = const EdgeInsets.fromLTRB(16, 16, 16, 88),
  }) : _byChat = false;

  /// The one the chat places itself. It stays away when the app has placed a
  /// button of its own for the same chat.
  const SynkoraChatReturnButton._byChat({
    required this.controller,
    required this.onTap,
    required this.allowed,
    required this.margin,
  })  : _byChat = true,
        super(key: const ValueKey('snkr-return-by-chat'));

  final bool _byChat;

  @override
  State<SynkoraChatReturnButton> createState() =>
      _SynkoraChatReturnButtonState();
}

class _SynkoraChatReturnButtonState extends State<SynkoraChatReturnButton> {
  static const double _size = 56;

  // Chats the app has placed a button for, and how many.
  static final Map<SynkoraChatController, int> _placedByApp = Map.identity();

  void _count(SynkoraChatController chat, int by) {
    if (widget._byChat) return;
    final left = (_placedByApp[chat] ?? 0) + by;
    left > 0 ? _placedByApp[chat] = left : _placedByApp.remove(chat);
  }

  // Where the user dragged it: which side, and how far up from the bottom
  // (0 = lowest, 1 = highest). Null until dragged: bottom right.
  bool _onRight = true;
  double _up = 0;
  // Its place while a finger is on it.
  Offset? _dragging;

  // What the controller last said: whether there is a way back to offer, and
  // whether an answer is waiting. The controller speaks on every word of a
  // streaming answer; the button redraws only when one of these changes.
  bool _wanted = false;
  bool _unseen = false;

  @override
  void initState() {
    super.initState();
    widget.controller.addListener(_onChat);
    _count(widget.controller, 1);
    _read();
  }

  @override
  void didUpdateWidget(covariant SynkoraChatReturnButton old) {
    super.didUpdateWidget(old);
    if (old.controller != widget.controller) {
      old.controller.removeListener(_onChat);
      _count(old.controller, -1);
      widget.controller.addListener(_onChat);
      _count(widget.controller, 1);
      _read();
    }
  }

  @override
  void dispose() {
    widget.controller.removeListener(_onChat);
    _count(widget.controller, -1);
    super.dispose();
  }

  bool _read() {
    final c = widget.controller;
    final wanted = c.awaitsReturn && !c.isReturnSheetOpen;
    final unseen = c.hasUnseenAnswer;
    if (wanted == _wanted && unseen == _unseen) return false;
    _wanted = wanted;
    _unseen = unseen;
    return true;
  }

  void _onChat() {
    if (!mounted) return;
    // The controller may speak while a chat screen is being built (it does
    // when a chat opens); this button is outside that screen, so it takes the
    // change in once the build is over.
    if (SchedulerBinding.instance.schedulerPhase ==
        SchedulerPhase.persistentCallbacks) {
      SchedulerBinding.instance.addPostFrameCallback((_) => _onChat());
      return;
    }
    if (_read()) setState(() {});
  }

  @override
  Widget build(BuildContext context) {
    return Positioned.fill(
      child: !widget.allowed ||
              !_wanted ||
              (widget._byChat && _placedByApp.containsKey(widget.controller))
          ? const SizedBox.shrink()
          : LayoutBuilder(
              builder: (context, box) => _placed(widget.controller, box)),
    );
  }

  Widget _placed(SynkoraChatController c, BoxConstraints box) {
    final media = MediaQuery.of(context);
    // Stay clear of the status bar, the home indicator and an open keyboard.
    final left = media.padding.left + widget.margin.left;
    final right =
        box.maxWidth - media.padding.right - widget.margin.right - _size;
    final top = media.padding.top + widget.margin.top;
    final keyboard = media.viewInsets.bottom;
    final lowest = keyboard > 0
        ? box.maxHeight - keyboard - 16 - _size
        : box.maxHeight - media.padding.bottom - widget.margin.bottom - _size;
    final bottom = lowest < top ? top : lowest;

    final resting =
        Offset(_onRight ? right : left, bottom - _up * (bottom - top));
    final at = _dragging ?? resting;
    final theme = c.config?.theme;
    final accents = theme != null && theme.accentColors.length >= 2
        ? theme.accentColors
        : _aDefaultAccents;

    return Stack(children: [
      AnimatedPositioned(
        duration: _dragging == null
            ? const Duration(milliseconds: 180)
            : Duration.zero,
        curve: Curves.easeOut,
        left: at.dx.clamp(left, right < left ? left : right),
        top: at.dy.clamp(top, bottom),
        width: _size,
        height: _size,
        child: Semantics(
          button: true,
          label: c.strings.returnToChat,
          child: GestureDetector(
            key: const ValueKey('snkr-return'),
            onTap: widget.onTap,
            onPanStart: (_) => setState(() => _dragging = resting),
            onPanUpdate: (drag) =>
                setState(() => _dragging = (_dragging ?? resting) + drag.delta),
            onPanEnd: (_) => setState(() {
              final dropped = _dragging ?? resting;
              _onRight = dropped.dx + _size / 2 > box.maxWidth / 2;
              _up = bottom > top
                  ? ((bottom - dropped.dy) / (bottom - top)).clamp(0.0, 1.0)
                  : 0;
              _dragging = null;
            }),
            child: Stack(clipBehavior: Clip.none, children: [
              DecoratedBox(
                decoration: const BoxDecoration(
                  color: Colors.white,
                  shape: BoxShape.circle,
                  boxShadow: [
                    BoxShadow(
                        color: Color(0x33000000),
                        blurRadius: 16,
                        offset: Offset(0, 6)),
                  ],
                ),
                child: Center(child: _AssistantMark(size: 32, colors: accents)),
              ),
              if (_unseen)
                Positioned(
                  top: 2,
                  right: 2,
                  child: Container(
                    key: const ValueKey('snkr-return-dot'),
                    width: 12,
                    height: 12,
                    decoration: BoxDecoration(
                      color: accents.last,
                      shape: BoxShape.circle,
                      border: Border.all(color: Colors.white, width: 2),
                    ),
                  ),
                ),
            ]),
          ),
        ),
      ),
    ]);
  }
}

/// Opens the chat [controller] already holds as a sheet over the screen in
/// front, leaving that screen visible above it. It goes on top of any sheet
/// the screen itself has open; closing it leaves that sheet as it was.
///
/// A link tapped in the sheet closes it and then calls [onLinkTap].
Future<void> showSynkoraChatSheet(
  BuildContext context, {
  required SynkoraChatController controller,
  required String widgetKey,
  required String baseUrl,
  List<SitePage>? pages,
  void Function(String href)? onLinkTap,
  Color? primaryColor,
  Locale? locale,
  SynkoraChatStrings? strings,
  SynkoraChatLayout? layout,
  double heightFactor = 0.78,
}) async {
  if (controller.isReturnSheetOpen) return;
  controller.setReturnSheetOpen(true);
  try {
    await showModalBottomSheet<void>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      backgroundColor: Colors.white,
      clipBehavior: Clip.antiAlias,
      shape: const RoundedRectangleBorder(
          borderRadius: BorderRadius.vertical(top: Radius.circular(24))),
      builder: (sheet) => FractionallySizedBox(
        heightFactor: heightFactor,
        child: SynkoraChatWidget._overScreen(
          controller: controller,
          widgetKey: widgetKey,
          baseUrl: baseUrl,
          pages: pages,
          primaryColor: primaryColor,
          locale: locale,
          strings: strings,
          layout: layout,
          onClose: () => Navigator.of(sheet).maybePop(),
          onLinkTap: onLinkTap == null
              ? null
              : (href) {
                  Navigator.of(sheet).pop();
                  onLinkTap(href);
                },
        ),
      ),
    );
  } finally {
    controller.setReturnSheetOpen(false);
  }
}
