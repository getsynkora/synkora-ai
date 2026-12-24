// Rich parts of an answer: a card, a carousel of cards, a map, a list of
// details, a progress list, a summary of amounts and a set of choices.
//
// The server sends them as JSON next to the answer's text (see the README,
// "Rich answers"). Everything here is data; nothing knows what the cards are
// about. Parsing is forgiving on purpose: a block this version does not know,
// or one that lacks what it needs, is left out and the rest still shows.

/// The most blocks one answer may carry.
const int kChatBlocksPerAnswer = 12;

const int _maxItems = 10;
const int _maxRows = 12;
const int _maxChoices = 8;
const int _maxRoutePoints = 400;
const int _maxMarkers = 10;

const int _maxId = 64;
const int _maxTitle = 120;
const int _maxText = 240;
const int _maxValue = 40;
const int _maxLabel = 80;
const int _maxReply = 500;
const int _maxUrl = 2000;
const int _maxIcon = 32;

/// One rich part of an answer.
sealed class ChatBlock {
  /// Set by the server on a block it will send again later (a progress list
  /// that moves on): a later block with the same id takes this one's place.
  final String? id;

  /// Shown above the answer's text instead of below it.
  final bool beforeText;

  const ChatBlock({this.id, this.beforeText = false});

  /// The blocks in [json] that this version can show, in order. Anything else
  /// (not a list, an unknown type, a block without what it needs) is skipped.
  static List<ChatBlock> listFromJson(Object? json) {
    if (json is! List) return const [];
    final blocks = <ChatBlock>[];
    for (final entry in json) {
      if (blocks.length == kChatBlocksPerAnswer) break;
      final block = fromJson(entry);
      if (block != null) blocks.add(block);
    }
    return List.unmodifiable(blocks);
  }

  /// One block, or null when [json] is not a block this version can show.
  static ChatBlock? fromJson(Object? json) {
    final j = _map(json);
    if (j == null) return null;
    final id = _whole(j['id'], _maxId);
    final beforeText = j['placement'] == 'before';
    switch (j['type']) {
      case 'card':
        return ChatCardBlock._parse(j, id, beforeText);
      case 'carousel':
        return ChatCarouselBlock._parse(j, id, beforeText);
      case 'map':
        return ChatMapBlock._parse(j, id: id, beforeText: beforeText);
      case 'details':
        return ChatDetailsBlock._parse(j, id, beforeText);
      case 'progress':
        return ChatProgressBlock._parse(j, id, beforeText);
      case 'summary':
        return ChatSummaryBlock._parse(j, id, beforeText);
      case 'choices':
        return ChatChoicesBlock._parse(j, id, beforeText);
      default:
        return null;
    }
  }

  /// [current] with [incoming] added: a block whose id is already there takes
  /// that block's place, the others follow at the end.
  static List<ChatBlock> merge(
      List<ChatBlock> current, List<ChatBlock> incoming) {
    final merged = [...current];
    for (final block in incoming) {
      final at = block.id == null
          ? -1
          : merged.indexWhere((known) => known.id == block.id);
      if (at >= 0) {
        merged[at] = block;
      } else if (merged.length < kChatBlocksPerAnswer) {
        merged.add(block);
      }
    }
    return List.unmodifiable(merged);
  }
}

/// How a row or a note is coloured.
enum ChatBlockTone { normal, warning, positive, negative }

/// A button on a block: it says [reply] as the user, or opens [href].
class ChatBlockAction {
  final String label;
  final String? reply;
  final String? href;

  const ChatBlockAction({required this.label, this.reply, this.href});

  static ChatBlockAction? _parse(Object? json) {
    final j = _map(json);
    final label = _text(j?['label'], _maxLabel);
    if (j == null || label == null) return null;
    final href = _whole(j['href'], _maxUrl);
    return ChatBlockAction(
      label: label,
      href: href,
      reply: href == null ? _text(j['reply'], _maxReply) : null,
    );
  }
}

/// One item with a title: a picture or icon, two lines of text and a value.
class ChatCardBlock extends ChatBlock {
  final String title;
  final String? subtitle;
  final String? value;
  final String? imageUrl;
  final String? icon;

  /// Drawn with a coloured border: the item the conversation is about.
  final bool highlight;

  const ChatCardBlock({
    required this.title,
    this.subtitle,
    this.value,
    this.imageUrl,
    this.icon,
    this.highlight = false,
    super.id,
    super.beforeText,
  });

  static ChatCardBlock? _parse(
      Map<String, dynamic> j, String? id, bool beforeText) {
    final title = _text(j['title'], _maxTitle);
    if (title == null) return null;
    return ChatCardBlock(
      title: title,
      subtitle: _text(j['subtitle'], _maxText),
      value: _value(j['value']),
      imageUrl: _imageUrl(j['image_url']),
      icon: _whole(j['icon'], _maxIcon),
      highlight: j['highlight'] == true,
      id: id,
      beforeText: beforeText,
    );
  }
}

/// Cards side by side that the user swipes through, each with its own button.
class ChatCarouselBlock extends ChatBlock {
  final String? title;
  final List<ChatCarouselItem> items;

  const ChatCarouselBlock({
    required this.items,
    this.title,
    super.id,
    super.beforeText,
  });

  static ChatCarouselBlock? _parse(
      Map<String, dynamic> j, String? id, bool beforeText) {
    final items = <ChatCarouselItem>[];
    for (final entry in _list(j['items'])) {
      if (items.length == _maxItems) break;
      final item = ChatCarouselItem._parse(entry);
      if (item != null) items.add(item);
    }
    if (items.isEmpty) return null;
    return ChatCarouselBlock(
      title: _text(j['title'], _maxTitle),
      items: List.unmodifiable(items),
      id: id,
      beforeText: beforeText,
    );
  }
}

class ChatCarouselItem {
  final String title;
  final String? subtitle;
  final String? value;

  /// A short note over the picture or map, for example a duration.
  final String? badge;
  final String? imageUrl;

  /// Shown at the top of the card when there is no [imageUrl].
  final ChatMapBlock? map;
  final ChatBlockAction? action;

  const ChatCarouselItem({
    required this.title,
    this.subtitle,
    this.value,
    this.badge,
    this.imageUrl,
    this.map,
    this.action,
  });

  static ChatCarouselItem? _parse(Object? json) {
    final j = _map(json);
    final title = _text(j?['title'], _maxTitle);
    if (j == null || title == null) return null;
    final map = _map(j['map']);
    return ChatCarouselItem(
      title: title,
      subtitle: _text(j['subtitle'], _maxText),
      value: _value(j['value']),
      badge: _text(j['badge'], _maxValue),
      imageUrl: _imageUrl(j['image_url']),
      map: map == null ? null : ChatMapBlock._parse(map),
      action: ChatBlockAction._parse(j['action']),
    );
  }
}

/// A place on a map.
class ChatMapPoint {
  final double lat;
  final double lng;

  const ChatMapPoint(this.lat, this.lng);

  /// From `[lat, lng]`.
  static ChatMapPoint? _fromPair(Object? json) =>
      json is List && json.length >= 2 ? _from(json[0], json[1]) : null;

  static ChatMapPoint? _from(Object? lat, Object? lng) {
    if (lat is! num || lng is! num) return null;
    final a = lat.toDouble(), b = lng.toDouble();
    if (!a.isFinite || !b.isFinite || a.abs() > 90 || b.abs() > 180) {
      return null;
    }
    return ChatMapPoint(a, b);
  }
}

enum ChatMapMarkerKind { start, end, point }

class ChatMapMarker {
  final ChatMapPoint at;
  final String? label;
  final ChatMapMarkerKind kind;

  const ChatMapMarker(
      {required this.at, this.label, this.kind = ChatMapMarkerKind.point});

  static ChatMapMarker? _parse(Object? json) {
    final j = _map(json);
    final at = j == null ? null : ChatMapPoint._from(j['lat'], j['lng']);
    if (j == null || at == null) return null;
    return ChatMapMarker(
      at: at,
      label: _text(j['label'], _maxValue),
      kind: switch (j['kind']) {
        'start' => ChatMapMarkerKind.start,
        'end' => ChatMapMarkerKind.end,
        _ => ChatMapMarkerKind.point,
      },
    );
  }
}

/// A route and the places marked along it. On its own, at the top of a
/// carousel card, or at the top of a details block.
class ChatMapBlock extends ChatBlock {
  final List<ChatMapPoint> route;
  final List<ChatMapMarker> markers;

  const ChatMapBlock({
    this.route = const [],
    this.markers = const [],
    super.id,
    super.beforeText,
  });

  static ChatMapBlock? _parse(Map<String, dynamic> j,
      {String? id, bool beforeText = false}) {
    var route = <ChatMapPoint>[
      for (final pair in _list(j['route']))
        if (ChatMapPoint._fromPair(pair) case final point?) point,
    ];
    if (route.length > _maxRoutePoints) {
      // keep its shape and both ends: every n-th point, and the last one
      final step = route.length / (_maxRoutePoints - 1);
      route = [
        for (var i = 0; i < _maxRoutePoints - 1; i++) route[(i * step).floor()],
        route.last,
      ];
    }
    final markers = <ChatMapMarker>[];
    for (final entry in _list(j['markers'])) {
      if (markers.length == _maxMarkers) break;
      final marker = ChatMapMarker._parse(entry);
      if (marker != null) markers.add(marker);
    }
    // a line needs two points; a single place is a marker
    if (route.length < 2) route = const [];
    if (route.isEmpty && markers.isEmpty) return null;
    return ChatMapBlock(
      route: List.unmodifiable(route),
      markers: List.unmodifiable(markers),
      id: id,
      beforeText: beforeText,
    );
  }
}

/// Facts in rows (what happened and when), with an optional map above them
/// and a link below.
class ChatDetailsBlock extends ChatBlock {
  final String? title;
  final ChatMapBlock? map;
  final List<ChatDetailRow> rows;
  final String? note;

  /// A link under the rows; only its `href` form is used.
  final ChatBlockAction? link;

  const ChatDetailsBlock({
    this.title,
    this.map,
    this.rows = const [],
    this.note,
    this.link,
    super.id,
    super.beforeText,
  });

  static ChatDetailsBlock? _parse(
      Map<String, dynamic> j, String? id, bool beforeText) {
    final rows = <ChatDetailRow>[];
    for (final entry in _list(j['rows'])) {
      if (rows.length == _maxRows) break;
      final row = _map(entry);
      final label = _text(row?['label'], _maxTitle);
      if (row == null || label == null) continue;
      rows.add(ChatDetailRow(
        label: label,
        value: _value(row['value']),
        icon: _whole(row['icon'], _maxIcon),
        tone: _tone(row['tone']),
      ));
    }
    final mapJson = _map(j['map']);
    final map = mapJson == null ? null : ChatMapBlock._parse(mapJson);
    if (rows.isEmpty && map == null) return null;
    final link = ChatBlockAction._parse(j['link']);
    return ChatDetailsBlock(
      title: _text(j['title'], _maxTitle),
      map: map,
      rows: List.unmodifiable(rows),
      note: _text(j['note'], _maxText),
      link: link?.href == null ? null : link,
      id: id,
      beforeText: beforeText,
    );
  }
}

class ChatDetailRow {
  final String label;
  final String? value;
  final String? icon;
  final ChatBlockTone tone;

  const ChatDetailRow({
    required this.label,
    this.value,
    this.icon,
    this.tone = ChatBlockTone.normal,
  });
}

enum ChatProgressState { done, running, pending, failed }

class ChatProgressStep {
  final String label;
  final ChatProgressState state;

  const ChatProgressStep(this.label, {this.state = ChatProgressState.pending});
}

/// Work in steps: which are done, which one is running, which are to come.
class ChatProgressBlock extends ChatBlock {
  final String title;
  final String? subtitle;
  final List<ChatProgressStep> steps;

  /// What the block says once every step is done, in place of [title].
  final String? doneLabel;

  const ChatProgressBlock({
    required this.title,
    required this.steps,
    this.subtitle,
    this.doneLabel,
    super.id,
    super.beforeText,
  });

  int get doneCount =>
      steps.where((step) => step.state == ChatProgressState.done).length;

  bool get isRunning =>
      steps.any((step) => step.state == ChatProgressState.running);

  bool get allDone => doneCount == steps.length;

  /// The step the work is at, counted from 1: the running one, else the last
  /// one done.
  int get position {
    final running =
        steps.indexWhere((step) => step.state == ChatProgressState.running);
    return running >= 0 ? running + 1 : doneCount;
  }

  static ChatProgressBlock? _parse(
      Map<String, dynamic> j, String? id, bool beforeText) {
    final title = _text(j['title'], _maxTitle);
    final steps = <ChatProgressStep>[];
    for (final entry in _list(j['steps'])) {
      if (steps.length == _maxRows) break;
      final step = _map(entry);
      final label = _text(step?['label'], _maxTitle);
      if (step == null || label == null) continue;
      steps.add(ChatProgressStep(
        label,
        state: switch (step['state']) {
          'done' => ChatProgressState.done,
          'running' => ChatProgressState.running,
          'failed' => ChatProgressState.failed,
          _ => ChatProgressState.pending,
        },
      ));
    }
    if (title == null || steps.isEmpty) return null;
    return ChatProgressBlock(
      title: title,
      subtitle: _text(j['subtitle'], _maxText),
      steps: List.unmodifiable(steps),
      doneLabel: _text(j['done_label'], _maxTitle),
      id: id,
      beforeText: beforeText,
    );
  }
}

class ChatSummaryRow {
  final String label;
  final String value;

  /// The value this one replaces, shown struck through.
  final String? oldValue;
  final String? note;
  final ChatBlockTone noteTone;

  const ChatSummaryRow({
    required this.label,
    required this.value,
    this.oldValue,
    this.note,
    this.noteTone = ChatBlockTone.normal,
  });

  static ChatSummaryRow? _parse(Object? json) {
    final j = _map(json);
    final label = _text(j?['label'], _maxTitle);
    final value = _value(j?['value']);
    if (j == null || label == null || value == null) return null;
    return ChatSummaryRow(
      label: label,
      value: value,
      oldValue: _value(j['old_value']),
      note: _text(j['note'], _maxTitle),
      noteTone: _tone(j['note_tone']),
    );
  }
}

/// Amounts side by side with what they were before, and the total they come
/// to.
class ChatSummaryBlock extends ChatBlock {
  final List<ChatSummaryRow> rows;
  final ChatSummaryRow? total;

  const ChatSummaryBlock({
    this.rows = const [],
    this.total,
    super.id,
    super.beforeText,
  });

  static ChatSummaryBlock? _parse(
      Map<String, dynamic> j, String? id, bool beforeText) {
    final rows = <ChatSummaryRow>[];
    for (final entry in _list(j['rows'])) {
      if (rows.length == _maxRows) break;
      final row = ChatSummaryRow._parse(entry);
      if (row != null) rows.add(row);
    }
    final total = ChatSummaryRow._parse(j['total']);
    if (rows.isEmpty && total == null) return null;
    return ChatSummaryBlock(
      rows: List.unmodifiable(rows),
      total: total,
      id: id,
      beforeText: beforeText,
    );
  }
}

/// What tapping a choice does: say [ChatChoice.reply] as the user, or ask the
/// app for a picture from the camera ([photo]) or the library ([upload]).
enum ChatChoiceAction { reply, photo, upload }

class ChatChoice {
  final String label;
  final String? icon;

  /// What the user says when they pick it; the [label] when not given.
  final String reply;
  final ChatChoiceAction action;

  const ChatChoice({
    required this.label,
    required this.reply,
    this.icon,
    this.action = ChatChoiceAction.reply,
  });
}

/// A question with its answers as buttons, one under the other.
class ChatChoicesBlock extends ChatBlock {
  final String? title;
  final String? subtitle;
  final List<ChatChoice> items;

  const ChatChoicesBlock({
    required this.items,
    this.title,
    this.subtitle,
    super.id,
    super.beforeText,
  });

  static ChatChoicesBlock? _parse(
      Map<String, dynamic> j, String? id, bool beforeText) {
    final items = <ChatChoice>[];
    for (final entry in _list(j['items'])) {
      if (items.length == _maxChoices) break;
      final item = _map(entry);
      final label = _text(item?['label'], _maxLabel);
      if (item == null || label == null) continue;
      items.add(ChatChoice(
        label: label,
        icon: _whole(item['icon'], _maxIcon),
        reply: _text(item['reply'], _maxReply) ?? label,
        action: switch (item['action']) {
          'photo' => ChatChoiceAction.photo,
          'upload' => ChatChoiceAction.upload,
          _ => ChatChoiceAction.reply,
        },
      ));
    }
    if (items.isEmpty) return null;
    return ChatChoicesBlock(
      title: _text(j['title'], _maxTitle),
      subtitle: _text(j['subtitle'], _maxText),
      items: List.unmodifiable(items),
      id: id,
      beforeText: beforeText,
    );
  }
}

Map<String, dynamic>? _map(Object? json) {
  if (json is Map<String, dynamic>) return json;
  if (json is! Map) return null;
  return {
    for (final entry in json.entries)
      if (entry.key is String) entry.key as String: entry.value,
  };
}

List<dynamic> _list(Object? json) => json is List ? json : const [];

/// Text, trimmed and cut to [max] characters; null when there is none.
String? _text(Object? json, int max) {
  if (json is! String) return null;
  final text = json.trim();
  if (text.isEmpty) return null;
  if (text.length <= max) return text;
  final runes = text.runes;
  return runes.length <= max ? text : String.fromCharCodes(runes.take(max));
}

/// Text that is only of use complete (a link, an id): null when it is longer
/// than [max].
String? _whole(Object? json, int max) {
  final text = _text(json, max + 1);
  return text == null || text.length > max ? null : text;
}

/// A value shown as it is: text, or a plain number.
String? _value(Object? json) => json is num ? '$json' : _text(json, _maxValue);

/// Pictures load over https only.
String? _imageUrl(Object? json) {
  final url = _whole(json, _maxUrl);
  if (url == null) return null;
  final uri = Uri.tryParse(url);
  return uri != null && uri.scheme == 'https' && uri.host.isNotEmpty
      ? url
      : null;
}

ChatBlockTone _tone(Object? json) => switch (json) {
      'warning' => ChatBlockTone.warning,
      'positive' => ChatBlockTone.positive,
      'negative' => ChatBlockTone.negative,
      _ => ChatBlockTone.normal,
    };
