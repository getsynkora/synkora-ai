part of 'synkora_chat_widget.dart';

// The rich parts of an answer in the assistant layout: a card, a carousel of
// cards, a map, rows of details, a progress list, a summary of amounts and a
// set of choices. What they hold is in client/blocks.dart; this file draws
// them. Every word shown comes from the block or from SynkoraChatStrings.

/// Draws the map of a rich answer with the host app's own map. It gets the
/// route and the marked places, and fills the box it is given.
typedef SynkoraChatMapBuilder = Widget Function(
    BuildContext context, ChatMapBlock map);

/// Hands [SynkoraChatWidget.mapBuilder] down to the blocks of an answer.
class _MapBuilderScope extends InheritedWidget {
  final SynkoraChatMapBuilder? builder;

  const _MapBuilderScope({required this.builder, required super.child});

  static SynkoraChatMapBuilder? of(BuildContext context) =>
      context.dependOnInheritedWidgetOfExactType<_MapBuilderScope>()?.builder;

  @override
  bool updateShouldNotify(_MapBuilderScope old) => old.builder != builder;
}

// A value at the far end of a row takes at most this much of it; the label
// before it has the rest.
const double _bValueWidth = 150;

const _bSurface = Color(0xFFF5F5F5);
const _bMapSurface = Color(0xFFF2F4F7);
const _bWarnBg = Color(0xFFFEF0C7);
const _bWarnFg = Color(0xFF93370D);

/// Icon names a block may use, on top of those of the starter questions.
const _bIcons = <String, IconData>{
  'camera': Icons.photo_camera_outlined,
  'photo': Icons.photo_camera_outlined,
  'image': Icons.image_outlined,
  'upload': Icons.cloud_upload_outlined,
  'skip': Icons.fast_forward_outlined,
  'clock': Icons.schedule_rounded,
  'time': Icons.schedule_rounded,
  'info': Icons.info_outline_rounded,
  'check': Icons.check_circle_outline_rounded,
  'flag': Icons.flag_outlined,
  'phone': Icons.phone_outlined,
  'agent': Icons.support_agent_rounded,
};

Widget? _bIcon(String? name, {double size = 18, Color color = _aMuted}) {
  if (name == null) return null;
  final icon = _bIcons[name.trim().toLowerCase()];
  return icon != null
      ? Icon(icon, size: size, color: color)
      : _aIcon(name, size: size, color: color);
}

/// The rich parts of one answer, one under the other.
///
/// The assistant layout shows them with each answer. An app that builds its
/// own chat screen on a [SynkoraChatController] can use it too:
///
/// ```dart
/// SynkoraChatBlocksView(
///   blocks: controller.blocksFor(message.id),
///   busy: controller.isStreaming,
///   onAsk: controller.send,
/// )
/// ```
class SynkoraChatBlocksView extends StatelessWidget {
  final List<ChatBlock> blocks;

  /// The widget's accent colours; the second one colours links and what is
  /// in progress, the first one the highlighted card and the progress bar.
  final List<Color> accents;

  /// An answer is on its way: nothing here may send another message.
  final bool busy;
  final void Function(String text) onAsk;
  final void Function(String href)? onLinkTap;

  /// Asks for a picture: `photo` (the camera) or `upload` (the library).
  /// Without it the choices that need a picture are left out.
  final void Function(String source)? onAttach;

  /// Draws maps; else [SynkoraChatWidget.mapBuilder], else a plain route.
  final SynkoraChatMapBuilder? mapBuilder;

  /// The host's pages: with them, a link to another in-app path is not shown.
  final Set<String> pagePaths;

  const SynkoraChatBlocksView({
    super.key,
    required this.blocks,
    this.accents = _aDefaultAccents,
    required this.busy,
    required this.onAsk,
    this.onLinkTap,
    this.onAttach,
    this.mapBuilder,
    this.pagePaths = const {},
  });

  Color get _accent => accents.length > 1 ? accents[1] : accents.first;

  // The same rule the links in an answer's text follow.
  bool _opens(String? href) =>
      href != null &&
      onLinkTap != null &&
      SitePage.isOpenableLink(href) &&
      !(pagePaths.isNotEmpty &&
          SitePage.isInAppPath(href) &&
          !SitePage.pathIsKnown(pagePaths, href));

  /// What a button does now, or null when it can do nothing.
  VoidCallback? _run(ChatBlockAction action, {required String fallbackReply}) {
    final href = action.href;
    if (href != null) return _opens(href) ? () => onLinkTap!(href) : null;
    return busy ? null : () => onAsk(action.reply ?? fallbackReply);
  }

  Widget? _view(ChatBlock block) {
    switch (block) {
      case ChatCardBlock():
        return _BlockCard(block: block, tint: accents.first);
      case ChatCarouselBlock():
        return _BlockCarousel(
          block: block,
          accent: _accent,
          mapBuilder: mapBuilder,
          // a button that opens a page nobody can open is not shown
          actionFor: (item) {
            final action = item.action;
            if (action == null) return null;
            if (action.href != null && !_opens(action.href)) return null;
            return (
              label: action.label,
              onTap: _run(action, fallbackReply: item.title)
            );
          },
        );
      case ChatMapBlock():
        return ClipRRect(
          borderRadius: BorderRadius.circular(16),
          child: SizedBox(
            height: 170,
            child: _BlockMap(map: block, accent: _accent, builder: mapBuilder),
          ),
        );
      case ChatDetailsBlock():
        final link = block.link;
        return _BlockDetails(
          block: block,
          accent: _accent,
          mapBuilder: mapBuilder,
          onLink: link != null && _opens(link.href)
              ? () => onLinkTap!(link.href!)
              : null,
        );
      case ChatProgressBlock():
        return _BlockProgress(
            block: block, accent: _accent, tint: accents.first, live: busy);
      case ChatSummaryBlock():
        return _BlockSummary(block: block);
      case ChatChoicesBlock():
        final attach = onAttach;
        final items = [
          for (final item in block.items)
            if (item.action == ChatChoiceAction.reply || attach != null) item,
        ];
        if (items.isEmpty) return null;
        return _BlockChoices(
          block: block,
          items: items,
          onPick: busy
              ? null
              : (item) {
                  switch (item.action) {
                    case ChatChoiceAction.reply:
                      onAsk(item.reply);
                    case ChatChoiceAction.photo:
                      attach!('photo');
                    case ChatChoiceAction.upload:
                      attach!('upload');
                  }
                },
        );
    }
  }

  @override
  Widget build(BuildContext context) {
    final views = [
      for (final block in blocks)
        if (_view(block) case final view?) view,
    ];
    if (views.isEmpty) return const SizedBox.shrink();
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      mainAxisSize: MainAxisSize.min,
      children: [
        for (final (i, view) in views.indexed) ...[
          if (i > 0) const SizedBox(height: 12),
          view,
        ],
      ],
    );
  }
}

BoxDecoration _bBox(
        {double radius = 16, Color border = _aBorder, double width = 1}) =>
    BoxDecoration(
      color: Colors.white,
      borderRadius: BorderRadius.circular(radius),
      border: Border.all(color: border, width: width),
    );

/// A picture from the server. While it loads, and when it cannot be loaded,
/// a plain surface stands in for it.
class _BlockImage extends StatelessWidget {
  final String url;
  const _BlockImage(this.url);

  @override
  Widget build(BuildContext context) {
    return Image.network(
      url,
      fit: BoxFit.cover,
      width: double.infinity,
      height: double.infinity,
      excludeFromSemantics: true,
      loadingBuilder: (_, child, progress) =>
          progress == null ? child : const ColoredBox(color: _bSurface),
      errorBuilder: (_, __, ___) => const ColoredBox(
        color: _bSurface,
        child: Center(
            child: Icon(Icons.image_outlined, size: 22, color: _aSubtle)),
      ),
    );
  }
}

class _BlockCard extends StatelessWidget {
  final ChatCardBlock block;
  final Color tint;
  const _BlockCard({required this.block, required this.tint});

  @override
  Widget build(BuildContext context) {
    final image = block.imageUrl;
    final icon = _bIcon(block.icon, size: 24, color: _aBody);
    final value = block.value;
    return Container(
      padding: const EdgeInsets.all(12),
      decoration: block.highlight
          ? _bBox(border: Color.lerp(tint, Colors.white, 0.45)!, width: 2)
          : _bBox(),
      child: Row(
        children: [
          if (image != null || icon != null) ...[
            Container(
              width: 56,
              height: 56,
              clipBehavior: Clip.antiAlias,
              decoration: _bBox(radius: 12),
              child: image != null ? _BlockImage(image) : Center(child: icon),
            ),
            const SizedBox(width: 12),
          ],
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(block.title,
                    maxLines: 2,
                    overflow: TextOverflow.ellipsis,
                    style: _aText(15,
                        weight: FontWeight.w600, color: _aInk, height: 1.35)),
                if (block.subtitle != null) ...[
                  const SizedBox(height: 2),
                  Text(block.subtitle!,
                      maxLines: 2,
                      overflow: TextOverflow.ellipsis,
                      style: _aText(13, color: _aMuted, height: 1.4)),
                ],
              ],
            ),
          ),
          if (value != null) ...[
            const SizedBox(width: 10),
            ConstrainedBox(
              constraints: const BoxConstraints(maxWidth: 130),
              child: Text(value,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: _aText(17, weight: FontWeight.w700, color: _aInk)),
            ),
          ],
        ],
      ),
    );
  }
}

typedef _ItemAction = ({String label, VoidCallback? onTap});

class _BlockCarousel extends StatefulWidget {
  final ChatCarouselBlock block;
  final Color accent;
  final SynkoraChatMapBuilder? mapBuilder;

  /// The button of an item, or null when it has none to show.
  final _ItemAction? Function(ChatCarouselItem item) actionFor;

  const _BlockCarousel({
    required this.block,
    required this.accent,
    required this.actionFor,
    this.mapBuilder,
  });

  @override
  State<_BlockCarousel> createState() => _BlockCarouselState();
}

class _BlockCarouselState extends State<_BlockCarousel> {
  static const double _gap = 12;
  final _scroll = ScrollController();
  // one card and the gap after it, as laid out last
  double _extent = 1;
  int _page = 0;

  @override
  void initState() {
    super.initState();
    _scroll.addListener(_onScroll);
  }

  @override
  void dispose() {
    _scroll.dispose();
    super.dispose();
  }

  void _onScroll() {
    final position = _scroll.position;
    final last = widget.block.items.length - 1;
    final page = position.pixels >= position.maxScrollExtent - 1
        ? last
        : (position.pixels / _extent).round().clamp(0, last);
    if (page != _page) setState(() => _page = page);
  }

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final items = widget.block.items;
    final title = widget.block.title;
    final single = items.length == 1;
    return LayoutBuilder(builder: (context, box) {
      // the next card shows at the edge, so it is clear there is more
      final width = single
          ? box.maxWidth
          : math.min(box.maxWidth, (box.maxWidth * 0.82).clamp(200.0, 340.0));
      _extent = width + _gap;
      return Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        mainAxisSize: MainAxisSize.min,
        children: [
          if (title != null || !single)
            Padding(
              padding: const EdgeInsets.only(bottom: 10),
              child: Row(
                children: [
                  Expanded(
                    child: Text(title ?? '',
                        maxLines: 2,
                        overflow: TextOverflow.ellipsis,
                        style:
                            _aText(15, weight: FontWeight.w600, color: _aInk)),
                  ),
                  if (!single)
                    Semantics(
                      label: s.blockStepOf(_page + 1, items.length),
                      child: ExcludeSemantics(
                        child: Row(
                          key: const ValueKey('snkr-block-dots'),
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            for (var i = 0; i < items.length; i++)
                              AnimatedContainer(
                                duration: const Duration(milliseconds: 150),
                                margin:
                                    const EdgeInsetsDirectional.only(start: 4),
                                width: i == _page ? 20 : 5,
                                height: 5,
                                decoration: BoxDecoration(
                                  color: i == _page ? _aInk : _aBorderStrong,
                                  borderRadius: BorderRadius.circular(3),
                                ),
                              ),
                          ],
                        ),
                      ),
                    ),
                ],
              ),
            ),
          SingleChildScrollView(
            key: const ValueKey('snkr-block-carousel'),
            controller: _scroll,
            scrollDirection: Axis.horizontal,
            // the card after the one in view runs on to the edge of the screen
            clipBehavior: Clip.none,
            physics: single
                ? const NeverScrollableScrollPhysics()
                : _CardSnapPhysics(_extent),
            child: IntrinsicHeight(
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  for (final (i, item) in items.indexed)
                    Padding(
                      padding: EdgeInsetsDirectional.only(
                          end: i == items.length - 1 ? 0 : _gap),
                      child: SizedBox(
                        width: width,
                        child: _CarouselCard(
                          item: item,
                          accent: widget.accent,
                          mapBuilder: widget.mapBuilder,
                          action: widget.actionFor(item),
                        ),
                      ),
                    ),
                ],
              ),
            ),
          ),
        ],
      );
    });
  }
}

/// Comes to rest on a card, never between two.
class _CardSnapPhysics extends ScrollPhysics {
  final double extent;
  const _CardSnapPhysics(this.extent, {super.parent});

  @override
  _CardSnapPhysics applyTo(ScrollPhysics? ancestor) =>
      _CardSnapPhysics(extent, parent: buildParent(ancestor));

  @override
  Simulation? createBallisticSimulation(
      ScrollMetrics position, double velocity) {
    // past an end: the usual way back
    if ((velocity <= 0 && position.pixels <= position.minScrollExtent) ||
        (velocity >= 0 && position.pixels >= position.maxScrollExtent)) {
      return super.createBallisticSimulation(position, velocity);
    }
    final tolerance = toleranceFor(position);
    var page = position.pixels / extent;
    if (velocity < -tolerance.velocity) {
      page -= 0.5;
    } else if (velocity > tolerance.velocity) {
      page += 0.5;
    }
    final target = (page.roundToDouble() * extent)
        .clamp(position.minScrollExtent, position.maxScrollExtent);
    if (target == position.pixels) return null;
    return ScrollSpringSimulation(spring, position.pixels, target, velocity,
        tolerance: tolerance);
  }

  @override
  bool get allowImplicitScrolling => false;
}

class _CarouselCard extends StatelessWidget {
  final ChatCarouselItem item;
  final Color accent;
  final SynkoraChatMapBuilder? mapBuilder;
  final _ItemAction? action;

  const _CarouselCard({
    required this.item,
    required this.accent,
    this.mapBuilder,
    this.action,
  });

  @override
  Widget build(BuildContext context) {
    final image = item.imageUrl;
    final map = item.map;
    final action = this.action;
    return Container(
      padding: const EdgeInsets.all(14),
      decoration: _bBox(radius: 20),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          if (image != null || map != null) ...[
            ClipRRect(
              borderRadius: BorderRadius.circular(14),
              child: SizedBox(
                height: 124,
                child: Stack(
                  fit: StackFit.expand,
                  children: [
                    if (image != null)
                      _BlockImage(image)
                    else
                      _BlockMap(map: map!, accent: accent, builder: mapBuilder),
                    if (item.badge != null)
                      PositionedDirectional(
                        top: 8,
                        start: 8,
                        child: Container(
                          padding: const EdgeInsets.symmetric(
                              horizontal: 9, vertical: 4),
                          decoration: BoxDecoration(
                            color: Colors.white,
                            borderRadius: BorderRadius.circular(999),
                            boxShadow: const [
                              BoxShadow(
                                  color: Color(0x1A0A0D12),
                                  blurRadius: 4,
                                  offset: Offset(0, 1))
                            ],
                          ),
                          child: Text(item.badge!,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: _aText(12,
                                  weight: FontWeight.w600, color: _aInk)),
                        ),
                      ),
                  ],
                ),
              ),
            ),
            const SizedBox(height: 12),
          ],
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Expanded(
                child: Text(item.title,
                    maxLines: 2,
                    overflow: TextOverflow.ellipsis,
                    style: _aText(15,
                        weight: FontWeight.w600, color: _aInk, height: 1.35)),
              ),
              if (item.value != null) ...[
                const SizedBox(width: 8),
                ConstrainedBox(
                  constraints: const BoxConstraints(maxWidth: 110),
                  child: Text(item.value!,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: _aText(15,
                          weight: FontWeight.w700, color: _aInk, height: 1.35)),
                ),
              ],
            ],
          ),
          if (item.subtitle != null) ...[
            const SizedBox(height: 2),
            Text(item.subtitle!,
                maxLines: 2,
                overflow: TextOverflow.ellipsis,
                style: _aText(13, color: _aMuted, height: 1.4)),
          ],
          if (action != null) ...[
            // the buttons of all cards line up, whatever the text above them
            const Spacer(),
            const SizedBox(height: 12),
            OutlinedButton(
              onPressed: action.onTap,
              style: OutlinedButton.styleFrom(
                backgroundColor: Colors.white,
                foregroundColor: _aInk,
                disabledForegroundColor: _aSubtle,
                side: const BorderSide(color: _aBorderStrong),
                minimumSize: const Size(0, 44),
                padding: const EdgeInsets.symmetric(horizontal: 14),
                shape: const StadiumBorder(),
              ),
              child: Text(action.label,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(
                      fontFamily: 'GlassdoorSans',
                      fontSize: 15,
                      fontWeight: FontWeight.w500)),
            ),
          ],
        ],
      ),
    );
  }
}

class _BlockDetails extends StatelessWidget {
  final ChatDetailsBlock block;
  final Color accent;
  final SynkoraChatMapBuilder? mapBuilder;

  /// Opens [ChatDetailsBlock.link]; null when it cannot be opened.
  final VoidCallback? onLink;

  const _BlockDetails({
    required this.block,
    required this.accent,
    this.mapBuilder,
    this.onLink,
  });

  @override
  Widget build(BuildContext context) {
    final map = block.map;
    final link = block.link;
    final body = <Widget>[
      if (block.title != null)
        Padding(
          padding: const EdgeInsets.only(bottom: 6),
          child: Text(block.title!,
              style: _aText(14,
                  weight: FontWeight.w600, color: _aInk, height: 1.4)),
        ),
      for (final row in block.rows) _DetailRow(row: row),
      if (block.note != null)
        Padding(
          padding: const EdgeInsets.only(top: 6),
          child: Text(block.note!,
              style: _aText(12.5, color: _aMuted, height: 1.45)),
        ),
      if (link != null && onLink != null)
        Padding(
          padding: const EdgeInsets.only(top: 6),
          child: Align(
            alignment: AlignmentDirectional.centerStart,
            child: InkWell(
              onTap: onLink,
              borderRadius: BorderRadius.circular(6),
              child: Padding(
                padding: const EdgeInsets.symmetric(vertical: 4),
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Flexible(
                      child: Text(link.label,
                          style: _aText(14,
                              weight: FontWeight.w500, color: accent)),
                    ),
                    const SizedBox(width: 4),
                    Icon(Icons.arrow_forward_rounded, size: 16, color: accent),
                  ],
                ),
              ),
            ),
          ),
        ),
    ];
    return Container(
      clipBehavior: Clip.antiAlias,
      decoration: _bBox(),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        mainAxisSize: MainAxisSize.min,
        children: [
          if (map != null)
            SizedBox(
              height: 150,
              child: _BlockMap(map: map, accent: accent, builder: mapBuilder),
            ),
          if (body.isNotEmpty)
            Padding(
              padding: const EdgeInsets.fromLTRB(14, 12, 14, 12),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                mainAxisSize: MainAxisSize.min,
                children: body,
              ),
            ),
        ],
      ),
    );
  }
}

class _DetailRow extends StatelessWidget {
  final ChatDetailRow row;
  const _DetailRow({required this.row});

  @override
  Widget build(BuildContext context) {
    final (Color? background, Color? colour) = switch (row.tone) {
      ChatBlockTone.normal => (null, null),
      ChatBlockTone.warning => (_bWarnBg, _bWarnFg),
      ChatBlockTone.positive => (_aDoneBg, _aDone),
      ChatBlockTone.negative => (_aFailedBg, _aFailed),
    };
    final icon = _bIcon(row.icon, size: 16, color: colour ?? _aMuted);
    return Container(
      margin: EdgeInsets.symmetric(vertical: background == null ? 0 : 3),
      padding: EdgeInsets.symmetric(
          horizontal: background == null ? 0 : 10,
          vertical: background == null ? 5 : 8),
      decoration: background == null
          ? null
          : BoxDecoration(
              color: background, borderRadius: BorderRadius.circular(8)),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          if (icon != null) ...[
            Padding(padding: const EdgeInsets.only(top: 2), child: icon),
            const SizedBox(width: 8),
          ],
          Expanded(
            child: Text(row.label,
                style: _aText(13.5, color: colour ?? _aBody, height: 1.4)),
          ),
          if (row.value != null) ...[
            const SizedBox(width: 10),
            ConstrainedBox(
              constraints: const BoxConstraints(maxWidth: _bValueWidth),
              child: Text(row.value!,
                  textAlign: TextAlign.end,
                  style: _aText(13.5,
                      weight: FontWeight.w600,
                      color: colour ?? _aInk,
                      height: 1.4)),
            ),
          ],
        ],
      ),
    );
  }
}

class _BlockProgress extends StatefulWidget {
  final ChatProgressBlock block;
  final Color accent;
  final Color tint;

  /// The answer is still being worked on: the running step turns.
  final bool live;

  const _BlockProgress({
    required this.block,
    required this.accent,
    required this.tint,
    required this.live,
  });

  @override
  State<_BlockProgress> createState() => _BlockProgressState();
}

class _BlockProgressState extends State<_BlockProgress> {
  // a finished list is one line until the user asks for its steps
  bool _open = false;

  @override
  Widget build(BuildContext context) {
    final s = SynkoraChatStrings.of(context);
    final block = widget.block;
    final total = block.steps.length;
    if (block.allDone) {
      return Container(
        decoration: _bBox(radius: 12),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          mainAxisSize: MainAxisSize.min,
          children: [
            Padding(
              padding: const EdgeInsetsDirectional.fromSTEB(14, 4, 4, 4),
              child: Row(
                children: [
                  const _StepMark(state: ChatProgressState.done),
                  const SizedBox(width: 10),
                  Expanded(
                    child: Text(
                        '${block.doneLabel ?? block.title} · '
                        '${s.blockStepOf(total, total)}',
                        style: _aText(14,
                            weight: FontWeight.w500,
                            color: _aInk,
                            height: 1.4)),
                  ),
                  TextButton(
                    key: const ValueKey('snkr-block-progress-toggle'),
                    onPressed: () => setState(() => _open = !_open),
                    style: TextButton.styleFrom(
                      foregroundColor: widget.accent,
                      minimumSize: const Size(0, 40),
                      padding: const EdgeInsets.symmetric(horizontal: 10),
                    ),
                    child: Text(_open ? s.blockHideDetails : s.blockDetails,
                        style: const TextStyle(
                            fontFamily: 'GlassdoorSans',
                            fontSize: 13.5,
                            fontWeight: FontWeight.w500)),
                  ),
                ],
              ),
            ),
            if (_open)
              Padding(
                padding: const EdgeInsets.fromLTRB(14, 0, 14, 12),
                child: _steps(s),
              ),
          ],
        ),
      );
    }
    final position = block.position;
    // the running step counts as partly done
    final done = (block.doneCount + (block.isRunning ? 0.6 : 0)) / total;
    return Container(
      padding: const EdgeInsets.all(16),
      decoration: _bBox(),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        mainAxisSize: MainAxisSize.min,
        children: [
          Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(block.title,
                        style: _aText(15,
                            weight: FontWeight.w600,
                            color: _aInk,
                            height: 1.35)),
                    if (block.subtitle != null) ...[
                      const SizedBox(height: 2),
                      Text(block.subtitle!,
                          style: _aText(12.5, color: _aMuted, height: 1.4)),
                    ],
                  ],
                ),
              ),
              if (position > 0) ...[
                const SizedBox(width: 10),
                Text(s.blockStepOf(position, total),
                    style: _aText(13,
                        weight: FontWeight.w500, color: widget.accent)),
              ],
            ],
          ),
          const SizedBox(height: 12),
          ClipRRect(
            borderRadius: BorderRadius.circular(3),
            child: SizedBox(
              height: 6,
              child: Stack(
                fit: StackFit.expand,
                children: [
                  const ColoredBox(color: _aBorder),
                  FractionallySizedBox(
                    alignment: AlignmentDirectional.centerStart,
                    widthFactor: done.clamp(0.0, 1.0),
                    child: ColoredBox(color: widget.tint),
                  ),
                ],
              ),
            ),
          ),
          const SizedBox(height: 10),
          _steps(s),
        ],
      ),
    );
  }

  Widget _steps(SynkoraChatStrings s) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      mainAxisSize: MainAxisSize.min,
      children: [
        for (final step in widget.block.steps)
          Padding(
            padding: const EdgeInsets.symmetric(vertical: 5),
            child: Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                _StepMark(
                    state: step.state,
                    accent: widget.accent,
                    turning: widget.live),
                const SizedBox(width: 10),
                Expanded(
                  child: Text(step.label,
                      style: switch (step.state) {
                        ChatProgressState.done =>
                          _aText(14, color: _aBody, height: 1.4),
                        ChatProgressState.running => _aText(14,
                            weight: FontWeight.w600, color: _aInk, height: 1.4),
                        ChatProgressState.pending =>
                          _aText(14, color: _aSubtle, height: 1.4),
                        ChatProgressState.failed =>
                          _aText(14, color: _aFailed, height: 1.4),
                      }),
                ),
                if (step.state != ChatProgressState.pending) ...[
                  const SizedBox(width: 10),
                  Padding(
                    padding: const EdgeInsets.only(top: 2),
                    child: Text(
                      switch (step.state) {
                        ChatProgressState.running => s.assistantStepRunning,
                        ChatProgressState.failed => s.assistantStepFailed,
                        _ => s.assistantStepDone,
                      },
                      style: switch (step.state) {
                        ChatProgressState.running => _aText(12,
                            weight: FontWeight.w500, color: widget.accent),
                        ChatProgressState.failed => _aText(12, color: _aFailed),
                        _ => _aText(12, color: _aMuted),
                      },
                    ),
                  ),
                ],
              ],
            ),
          ),
      ],
    );
  }
}

class _StepMark extends StatelessWidget {
  final ChatProgressState state;
  final Color accent;
  final bool turning;

  const _StepMark({
    required this.state,
    this.accent = _aStepFg,
    this.turning = false,
  });

  @override
  Widget build(BuildContext context) {
    final still = MediaQuery.maybeDisableAnimationsOf(context) ?? false;
    final (Color? fill, Widget? mark) = switch (state) {
      ChatProgressState.done => (
          _aDoneBg,
          const Icon(Icons.check_rounded, size: 13, color: _aDone)
        ),
      ChatProgressState.failed => (
          _aFailedBg,
          const Icon(Icons.close_rounded, size: 13, color: _aFailed)
        ),
      ChatProgressState.running => (
          accent.withValues(alpha: 0.12),
          turning && !still
              ? SizedBox(
                  width: 10,
                  height: 10,
                  child: CircularProgressIndicator(
                      strokeWidth: 1.8, color: accent))
              : Icon(Icons.more_horiz_rounded, size: 13, color: accent)
        ),
      ChatProgressState.pending => (null, null),
    };
    return Container(
      width: 20,
      height: 20,
      alignment: Alignment.center,
      decoration: BoxDecoration(
        shape: BoxShape.circle,
        color: fill,
        border:
            fill == null ? Border.all(color: _aBorderStrong, width: 1.5) : null,
      ),
      child: mark,
    );
  }
}

class _BlockSummary extends StatelessWidget {
  final ChatSummaryBlock block;
  const _BlockSummary({required this.block});

  @override
  Widget build(BuildContext context) {
    final total = block.total;
    return Container(
      padding: const EdgeInsets.all(16),
      decoration: _bBox(),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        mainAxisSize: MainAxisSize.min,
        children: [
          for (final (i, row) in block.rows.indexed) ...[
            if (i > 0) const Divider(height: 24, thickness: 1, color: _aBorder),
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(row.label,
                          style: _aText(15,
                              weight: FontWeight.w500,
                              color: _aInk,
                              height: 1.4)),
                      if (row.note != null) ...[
                        const SizedBox(height: 2),
                        Text(row.note!,
                            style: _aText(13,
                                color: switch (row.noteTone) {
                                  ChatBlockTone.normal => _aMuted,
                                  ChatBlockTone.warning => _aWarn,
                                  ChatBlockTone.positive => _aDone,
                                  ChatBlockTone.negative => _aFailed,
                                },
                                height: 1.4)),
                      ],
                    ],
                  ),
                ),
                const SizedBox(width: 12),
                ConstrainedBox(
                  constraints: const BoxConstraints(maxWidth: _bValueWidth),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.end,
                    children: [
                      Text(row.value,
                          textAlign: TextAlign.end,
                          style: _aText(18,
                              weight: FontWeight.w700,
                              color: _aInk,
                              height: 1.3)),
                      if (row.oldValue != null) ...[
                        const SizedBox(height: 2),
                        Text(row.oldValue!,
                            textAlign: TextAlign.end,
                            style: _aText(13, color: _aSubtle, height: 1.4)
                                .copyWith(
                                    decoration: TextDecoration.lineThrough,
                                    decorationColor: _aSubtle)),
                      ],
                    ],
                  ),
                ),
              ],
            ),
          ],
          if (total != null) ...[
            if (block.rows.isNotEmpty) const SizedBox(height: 14),
            Container(
              padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
              decoration: BoxDecoration(
                  color: _aHover, borderRadius: BorderRadius.circular(10)),
              child: Row(
                children: [
                  Expanded(
                    child: Text(total.label,
                        style: _aText(15,
                            weight: FontWeight.w600,
                            color: _aInk,
                            height: 1.4)),
                  ),
                  const SizedBox(width: 12),
                  ConstrainedBox(
                    constraints: const BoxConstraints(maxWidth: _bValueWidth),
                    child: Text(total.value,
                        textAlign: TextAlign.end,
                        style: _aText(17,
                            weight: FontWeight.w700,
                            color: _aInk,
                            height: 1.3)),
                  ),
                ],
              ),
            ),
          ],
        ],
      ),
    );
  }
}

class _BlockChoices extends StatelessWidget {
  final ChatChoicesBlock block;

  /// The choices that can be shown here.
  final List<ChatChoice> items;

  /// Null while an answer is on its way.
  final void Function(ChatChoice item)? onPick;

  const _BlockChoices({
    required this.block,
    required this.items,
    required this.onPick,
  });

  @override
  Widget build(BuildContext context) {
    final pick = onPick;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      mainAxisSize: MainAxisSize.min,
      children: [
        if (block.title != null)
          Text(block.title!,
              style: _aText(15,
                  weight: FontWeight.w600, color: _aInk, height: 1.4)),
        if (block.subtitle != null) ...[
          const SizedBox(height: 2),
          Text(block.subtitle!,
              style: _aText(13, color: _aMuted, height: 1.45)),
        ],
        if (block.title != null || block.subtitle != null)
          const SizedBox(height: 10),
        for (final (i, item) in items.indexed) ...[
          if (i > 0) const SizedBox(height: 8),
          _BlockChip(
            label: item.label,
            icon: _bIcon(item.icon, size: 16, color: _aInk),
            onTap: pick == null ? null : () => pick(item),
          ),
        ],
      ],
    );
  }
}

/// One choice: a pill with its words, and an icon before them when it has one.
class _BlockChip extends StatelessWidget {
  final String label;
  final Widget? icon;
  final VoidCallback? onTap;

  const _BlockChip({required this.label, this.icon, this.onTap});

  @override
  Widget build(BuildContext context) {
    return Material(
      color: Colors.white,
      shape: const StadiumBorder(side: BorderSide(color: _aBorderStrong)),
      clipBehavior: Clip.antiAlias,
      child: InkWell(
        onTap: onTap,
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 9),
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              if (icon != null) ...[icon!, const SizedBox(width: 6)],
              Flexible(
                child: Text(label,
                    style: _aText(14, weight: FontWeight.w600, color: _aInk)),
              ),
            ],
          ),
        ),
      ),
    );
  }
}

/// A map: the host app's own when it gave a builder, else the route as a
/// plain line with its marked places.
class _BlockMap extends StatelessWidget {
  final ChatMapBlock map;
  final Color accent;
  final SynkoraChatMapBuilder? builder;

  const _BlockMap({required this.map, required this.accent, this.builder});

  @override
  Widget build(BuildContext context) {
    final custom = builder ?? _MapBuilderScope.of(context);
    if (custom != null) return custom(context, map);
    return _RouteSketch(map: map, accent: accent);
  }
}

/// Where the route and the marked places fall in a box of a given size.
class _MapFit {
  final List<Offset> route;
  final List<Offset> markers;

  const _MapFit._(this.route, this.markers);

  factory _MapFit(ChatMapBlock map, Size size) {
    final places = [...map.route, for (final m in map.markers) m.at];
    var minLat = places.first.lat, maxLat = minLat;
    for (final p in places) {
      minLat = math.min(minLat, p.lat);
      maxLat = math.max(maxLat, p.lat);
    }
    // a degree east is shorter than a degree north, the more so far from
    // the equator
    final squeeze = math.cos((minLat + maxLat) / 2 * math.pi / 180);
    Offset flat(ChatMapPoint p) => Offset(p.lng * squeeze, -p.lat);
    final flats = places.map(flat).toList();
    var bounds = Rect.fromPoints(flats.first, flats.first);
    for (final p in flats) {
      bounds = bounds.expandToInclude(Rect.fromPoints(p, p));
    }
    // room for the markers, and above and under them for their labels
    final labelled = map.markers.any((marker) => marker.label != null);
    final side = math.min(26.0, size.width * 0.2);
    final edge = labelled
        ? math.min(42.0, size.height * 0.36)
        : math.min(18.0, size.height * 0.2);
    final inset = EdgeInsets.symmetric(horizontal: side, vertical: edge);
    final inner = inset.deflateSize(size);
    final scale = math.min(
      bounds.width > 0 ? inner.width / bounds.width : double.infinity,
      bounds.height > 0 ? inner.height / bounds.height : double.infinity,
    );
    final middle =
        Offset(inset.left + inner.width / 2, inset.top + inner.height / 2);
    Offset place(Offset p) => scale.isFinite
        ? middle + (p - bounds.center) * scale
        : middle; // a single place
    return _MapFit._(
      flats.take(map.route.length).map(place).toList(),
      flats.skip(map.route.length).map(place).toList(),
    );
  }
}

class _RouteSketch extends StatelessWidget {
  final ChatMapBlock map;
  final Color accent;
  const _RouteSketch({required this.map, required this.accent});

  @override
  Widget build(BuildContext context) {
    return LayoutBuilder(builder: (context, box) {
      final size = box.biggest;
      if (!size.isFinite || size.isEmpty) return const SizedBox.shrink();
      final fit = _MapFit(map, size);
      return Stack(
        key: const ValueKey('snkr-block-route'),
        fit: StackFit.expand,
        children: [
          CustomPaint(painter: _RoutePainter(map, fit, accent)),
          for (final (i, marker) in map.markers.indexed)
            if (marker.label != null)
              CustomSingleChildLayout(
                delegate: _LabelPlace(fit.markers[i],
                    below: marker.kind == ChatMapMarkerKind.start),
                child: _MarkerLabel(
                  text: marker.label!,
                  filled: marker.kind == ChatMapMarkerKind.end,
                  accent: accent,
                ),
              ),
        ],
      );
    });
  }
}

class _RoutePainter extends CustomPainter {
  final ChatMapBlock map;
  final _MapFit fit;
  final Color accent;

  _RoutePainter(this.map, this.fit, this.accent);

  @override
  void paint(Canvas canvas, Size size) {
    canvas.drawRect(Offset.zero & size, Paint()..color = _bMapSurface);
    if (fit.route.isNotEmpty) {
      final path = Path()..addPolygon(fit.route, false);
      final line = Paint()
        ..style = PaintingStyle.stroke
        ..strokeCap = StrokeCap.round
        ..strokeJoin = StrokeJoin.round;
      canvas.drawPath(
          path,
          line
            ..color = Colors.white
            ..strokeWidth = 7);
      canvas.drawPath(
          path,
          line
            ..color = accent
            ..strokeWidth = 3.5);
    }
    if (map.markers.isEmpty) {
      // no places marked: where the route starts and where it ends
      _dot(canvas, fit.route.first, ChatMapMarkerKind.start);
      _dot(canvas, fit.route.last, ChatMapMarkerKind.end);
      return;
    }
    for (final (i, marker) in map.markers.indexed) {
      _dot(canvas, fit.markers[i], marker.kind);
    }
  }

  void _dot(Canvas canvas, Offset at, ChatMapMarkerKind kind) {
    final fill = Paint();
    final ring = Paint()..style = PaintingStyle.stroke;
    switch (kind) {
      case ChatMapMarkerKind.start:
        canvas.drawCircle(at, 6, fill..color = Colors.white);
        canvas.drawCircle(
            at,
            6,
            ring
              ..color = accent
              ..strokeWidth = 3);
      case ChatMapMarkerKind.end:
        canvas.drawCircle(at, 7, fill..color = Colors.white);
        canvas.drawCircle(at, 5, fill..color = accent);
      case ChatMapMarkerKind.point:
        canvas.drawCircle(at, 6, fill..color = Colors.white);
        canvas.drawCircle(at, 4, fill..color = _aInk);
    }
  }

  @override
  bool shouldRepaint(_RoutePainter old) =>
      old.map != map || old.accent != accent || old.fit.route != fit.route;
}

/// Puts a label next to its marker, inside the box.
class _LabelPlace extends SingleChildLayoutDelegate {
  final Offset marker;

  /// Under the marker when there is room (the start of a route, which the
  /// line then leaves upwards or sideways), else above it.
  final bool below;
  _LabelPlace(this.marker, {this.below = false});

  @override
  BoxConstraints getConstraintsForChild(BoxConstraints constraints) =>
      BoxConstraints.loose(
          Size(math.max(0, constraints.maxWidth - 16), constraints.maxHeight));

  @override
  Offset getPositionForChild(Size size, Size child) {
    final x = (marker.dx - child.width / 2)
        .clamp(8.0, math.max(8.0, size.width - child.width - 8))
        .toDouble();
    final above = marker.dy - child.height - 10;
    final under = marker.dy + 10;
    final fitsUnder = under + child.height <= size.height - 6;
    final y =
        below ? (fitsUnder ? under : above) : (above >= 6 ? above : under);
    return Offset(x,
        y.clamp(6.0, math.max(6.0, size.height - child.height - 6)).toDouble());
  }

  @override
  bool shouldRelayout(_LabelPlace old) =>
      old.marker != marker || old.below != below;
}

class _MarkerLabel extends StatelessWidget {
  final String text;
  final bool filled;
  final Color accent;

  const _MarkerLabel(
      {required this.text, required this.filled, required this.accent});

  @override
  Widget build(BuildContext context) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 9, vertical: 4),
      decoration: BoxDecoration(
        color: filled ? accent : Colors.white,
        borderRadius: BorderRadius.circular(999),
        boxShadow: const [
          BoxShadow(
              color: Color(0x1A0A0D12), blurRadius: 4, offset: Offset(0, 1))
        ],
      ),
      child: Text(text,
          maxLines: 1,
          overflow: TextOverflow.ellipsis,
          style: _aText(11.5,
              weight: FontWeight.w600, color: filled ? Colors.white : _aInk)),
    );
  }
}
