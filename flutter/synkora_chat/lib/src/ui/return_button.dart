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
// SynkoraChatController.returnExpiry passes. The user can drag it anywhere,
// and onto a close target that shows while it is dragged; a bar then offers to
// undo that for a few seconds. The host app may name screens it stays off.

/// A floating button back to the chat. The user can drag it anywhere, and
/// onto the close target that shows meanwhile to send it away (a bar then
/// offers to undo that for a few seconds). Put it in a [Stack] above the
/// app's navigator, so it stays while screens change and sits above their
/// sheets:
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
  // The close target: at rest, and with the button held over it.
  static const double _targetSize = 64;
  static const double _armedSize = 76;
  // How long closing can be undone.
  static const _undoTime = Duration(seconds: 4);
  static const _closeRed = Color(0xFFD92D20);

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
  // Its place while a finger is on it, and whether that is over the close
  // target.
  Offset? _dragging;
  bool _armed = false;

  // Dragged onto the close target: gone, until the undo bar times out and
  // the return is over, or Undo brings it back.
  bool _closed = false;
  Timer? _undoTimer;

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
      _settleClose(old.controller);
      old.controller.removeListener(_onChat);
      _count(old.controller, -1);
      widget.controller.addListener(_onChat);
      _count(widget.controller, 1);
      _read();
    }
  }

  @override
  void dispose() {
    _settleClose(widget.controller);
    widget.controller.removeListener(_onChat);
    _count(widget.controller, -1);
    super.dispose();
  }

  bool _read() {
    final c = widget.controller;
    final wanted = c.awaitsReturn && !c.isReturnSheetOpen;
    final unseen = c.hasUnseenAnswer;
    // the return is over: nothing is left to undo
    final closed = _closed && c.awaitsReturn;
    if (!closed) {
      _undoTimer?.cancel();
      _undoTimer = null;
    }
    if (wanted == _wanted && unseen == _unseen && closed == _closed) {
      return false;
    }
    _wanted = wanted;
    _unseen = unseen;
    _closed = closed;
    return true;
  }

  // The button was dragged onto the close target.
  void _close() {
    _undoTimer?.cancel();
    _undoTimer = Timer(_undoTime, () {
      _undoTimer = null;
      // tells this button too, which then forgets it was closed
      widget.controller.endReturn();
    });
    setState(() {
      _dragging = null;
      _armed = false;
      _closed = true;
    });
  }

  void _undo() {
    _undoTimer?.cancel();
    _undoTimer = null;
    setState(() => _closed = false);
  }

  // This button goes while closing could still be undone: closed it is.
  void _settleClose(SynkoraChatController chat) {
    if (_undoTimer == null) return;
    _undoTimer!.cancel();
    _undoTimer = null;
    _closed = false;
    // not while widgets are being taken down
    scheduleMicrotask(chat.endReturn);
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
              builder: (context, box) => _closed
                  ? _undoBar(widget.controller, box)
                  : _placed(widget.controller, box)),
    );
  }

  List<Color> _accents(SynkoraChatController c) {
    final theme = c.config?.theme;
    return theme != null && theme.accentColors.length >= 2
        ? theme.accentColors
        : _aDefaultAccents;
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
    final accents = _accents(c);

    // The close target sits low in the middle, above its caption. While it is
    // dragged the button may go anywhere on the screen, so it can reach it.
    final target = Offset(
        box.maxWidth / 2,
        box.maxHeight -
            (keyboard > 0 ? keyboard : media.padding.bottom) -
            64 -
            _armedSize / 2);
    final dragged = _dragging;
    final Offset at;
    if (dragged == null) {
      at = Offset(resting.dx.clamp(left, right < left ? left : right),
          resting.dy.clamp(top, bottom));
    } else if (_armed) {
      at = target - const Offset(_size / 2, _size / 2);
    } else {
      final lowest = box.maxHeight - _size;
      final farRight = box.maxWidth - _size;
      at = Offset(dragged.dx.clamp(0.0, farRight < 0 ? 0.0 : farRight),
          dragged.dy.clamp(top, lowest < top ? top : lowest));
    }

    bool overTarget(Offset place) =>
        (place + const Offset(_size / 2, _size / 2) - target).distance <
        _armedSize / 2 + 8;

    return Stack(children: [
      if (dragged != null) Positioned.fill(child: _closeTarget(c, box, target)),
      AnimatedPositioned(
        duration: dragged == null
            ? const Duration(milliseconds: 180)
            : (_armed ? const Duration(milliseconds: 120) : Duration.zero),
        curve: Curves.easeOut,
        left: at.dx,
        top: at.dy,
        width: _size,
        height: _size,
        child: Semantics(
          button: true,
          label: c.strings.returnToChat,
          onDismiss: _close,
          child: GestureDetector(
            key: const ValueKey('snkr-return'),
            onTap: widget.onTap,
            onPanStart: (_) => setState(() => _dragging = resting),
            onPanUpdate: (drag) {
              final place = (_dragging ?? resting) + drag.delta;
              final armed = overTarget(place);
              if (armed && !_armed) HapticFeedback.lightImpact();
              setState(() {
                _dragging = place;
                _armed = armed;
              });
            },
            onPanEnd: (_) {
              if (_armed) return _close();
              setState(() {
                final dropped = _dragging ?? resting;
                _onRight = dropped.dx + _size / 2 > box.maxWidth / 2;
                _up = bottom > top
                    ? ((bottom - dropped.dy) / (bottom - top)).clamp(0.0, 1.0)
                    : 0;
                _dragging = null;
              });
            },
            onPanCancel: () => setState(() {
              _dragging = null;
              _armed = false;
            }),
            child: Stack(clipBehavior: Clip.none, children: [
              DecoratedBox(
                decoration: BoxDecoration(
                  color: Colors.white,
                  shape: BoxShape.circle,
                  // inside the close target it lies flat
                  boxShadow: _armed
                      ? null
                      : const [
                          BoxShadow(
                              color: Color(0x33000000),
                              blurRadius: 16,
                              offset: Offset(0, 6)),
                        ],
                ),
                child: Center(child: _AssistantMark(size: 32, colors: accents)),
              ),
              if (_unseen && !_armed)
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
      // over the button: the mark that letting go here closes it
      if (_armed)
        Positioned(
          left: target.dx + _armedSize / 2 - 22,
          top: target.dy - _armedSize / 2 - 2,
          child: IgnorePointer(
            child: Container(
              key: const ValueKey('snkr-return-close-badge'),
              width: 24,
              height: 24,
              decoration: BoxDecoration(
                color: _closeRed,
                shape: BoxShape.circle,
                border: Border.all(color: Colors.white, width: 2),
              ),
              child: const Icon(Icons.close_rounded,
                  size: 14, color: Colors.white),
            ),
          ),
        ),
    ]);
  }

  // Shown while the button is dragged: the lower part of the screen darkens,
  // with a round target to drop the button on and what that does.
  Widget _closeTarget(SynkoraChatController c, BoxConstraints box, Offset at) {
    final size = _armed ? _armedSize : _targetSize;
    return IgnorePointer(
      child: TweenAnimationBuilder<double>(
        tween: Tween(begin: 0, end: 1),
        duration: const Duration(milliseconds: 150),
        builder: (_, shown, child) => Opacity(opacity: shown, child: child),
        child: Stack(children: [
          Positioned(
            left: 0,
            right: 0,
            bottom: 0,
            height: box.maxHeight * 0.5,
            child: const DecoratedBox(
              decoration: BoxDecoration(
                gradient: LinearGradient(
                  begin: Alignment.topCenter,
                  end: Alignment.bottomCenter,
                  colors: [Color(0x00181D27), Color(0xB3181D27)],
                ),
              ),
            ),
          ),
          Positioned(
            left: at.dx - _armedSize / 2,
            top: at.dy - _armedSize / 2,
            width: _armedSize,
            height: _armedSize,
            child: Center(
              child: AnimatedContainer(
                key: const ValueKey('snkr-return-close-target'),
                duration: const Duration(milliseconds: 120),
                width: size,
                height: size,
                decoration: BoxDecoration(
                  color: _armed ? Colors.white : _aInk,
                  shape: BoxShape.circle,
                  border: Border.all(
                      color: _armed ? _closeRed : const Color(0xB3FFFFFF),
                      width: _armed ? 3 : 1.5),
                ),
                child: _armed
                    ? null
                    : const Icon(Icons.close_rounded,
                        size: 26, color: Colors.white),
              ),
            ),
          ),
          Positioned(
            left: 16,
            right: 16,
            top: at.dy + _armedSize / 2 + 10,
            child: Text(
              _armed
                  ? c.strings.returnReleaseToClose
                  : c.strings.returnDragToClose,
              key: const ValueKey('snkr-return-close-hint'),
              textAlign: TextAlign.center,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: _aText(16, weight: FontWeight.w600, color: Colors.white)
                  .copyWith(decoration: TextDecoration.none),
            ),
          ),
        ]),
      ),
    );
  }

  // After the button was dragged onto the close target: says so, and takes
  // it back.
  Widget _undoBar(SynkoraChatController c, BoxConstraints box) {
    final media = MediaQuery.of(context);
    final keyboard = media.viewInsets.bottom;
    return Stack(children: [
      Positioned(
        left: media.padding.left + 16,
        right: media.padding.right + 16,
        bottom: (keyboard > 0 ? keyboard : media.padding.bottom) + 16,
        child: Container(
          key: const ValueKey('snkr-return-closed'),
          padding: const EdgeInsets.only(left: 20),
          decoration: BoxDecoration(
            color: _aInk,
            borderRadius: BorderRadius.circular(14),
            boxShadow: const [
              BoxShadow(
                  color: Color(0x33000000),
                  blurRadius: 16,
                  offset: Offset(0, 6)),
            ],
          ),
          child: Row(children: [
            Expanded(
              child: Semantics(
                liveRegion: true,
                child: Text(
                  c.strings.returnClosed,
                  maxLines: 2,
                  overflow: TextOverflow.ellipsis,
                  style:
                      _aText(15, weight: FontWeight.w500, color: Colors.white)
                          .copyWith(decoration: TextDecoration.none),
                ),
              ),
            ),
            Semantics(
              button: true,
              child: GestureDetector(
                key: const ValueKey('snkr-return-undo'),
                behavior: HitTestBehavior.opaque,
                onTap: _undo,
                child: Padding(
                  padding:
                      const EdgeInsets.symmetric(horizontal: 20, vertical: 16),
                  child: Text(
                    c.strings.returnUndo,
                    style: _aText(15,
                            weight: FontWeight.w600,
                            color:
                                Color.lerp(_accents(c)[1], Colors.white, 0.45)!)
                        .copyWith(decoration: TextDecoration.none),
                  ),
                ),
              ),
            ),
          ]),
        ),
      ),
    ]);
  }
}

// The space left between the screen's top bar and the chat's sheet.
const _sheetGap = 8.0;

/// Opens the chat [controller] already holds as a sheet over the screen in
/// front, leaving that screen visible above it. It goes on top of any sheet
/// the screen itself has open; closing it leaves that sheet as it was.
///
/// A link tapped in the sheet closes it and then calls [onLinkTap].
///
/// The sheet reaches up to just under the screen's own top bar, which stays in
/// view above it. [heightFactor] sets another height: the share of the screen
/// under the status bar the sheet takes.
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
  SynkoraChatMapBuilder? mapBuilder,
  SynkoraChatAttachmentPicker? pickAttachment = pickSynkoraChatImage,
  double? heightFactor,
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
      builder: (sheet) => LayoutBuilder(
        builder: (context, box) => SizedBox(
          key: const ValueKey('snkr-chat-sheet'),
          // up to just under the screen's top bar, or the share that was asked for
          height: heightFactor == null
              ? math.max(0.0, box.maxHeight - kToolbarHeight - _sheetGap)
              : box.maxHeight * heightFactor,
          child: SynkoraChatWidget._overScreen(
            controller: controller,
            widgetKey: widgetKey,
            baseUrl: baseUrl,
            pages: pages,
            primaryColor: primaryColor,
            locale: locale,
            strings: strings,
            layout: layout,
            mapBuilder: mapBuilder,
            pickAttachment: pickAttachment,
            onClose: () => Navigator.of(sheet).maybePop(),
            onLinkTap: onLinkTap == null
                ? null
                : (href) {
                    Navigator.of(sheet).pop();
                    onLinkTap(href);
                  },
          ),
        ),
      ),
    );
  } finally {
    controller.setReturnSheetOpen(false);
  }
}
