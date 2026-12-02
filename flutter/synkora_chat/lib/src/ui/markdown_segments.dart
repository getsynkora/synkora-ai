/// A run of a reply's markdown: either a table or everything between tables.
class MarkdownSegment {
  final String text;
  final bool isTable;

  const MarkdownSegment(this.text, {required this.isTable});

  @override
  bool operator ==(Object other) =>
      other is MarkdownSegment &&
      other.text == text &&
      other.isTable == isTable;

  @override
  int get hashCode => Object.hash(text, isTable);

  @override
  String toString() =>
      'MarkdownSegment(isTable: $isTable, ${text.length} chars)';
}

final _fence = RegExp(r'^\s*(```|~~~)');
final _separatorRow = RegExp(r'^\s*\|?[\s:|-]*-[\s:|-]*$');

bool _isSeparatorRow(String line) =>
    line.contains('|') && _separatorRow.hasMatch(line);

/// Splits [markdown] into tables and the text around them, so a wide table can
/// scroll sideways on its own while the text still wraps at the bubble's width.
///
/// A table is a line with a `|` followed by a separator row (`|---|---|`), plus
/// the non-blank `|` lines after it. Pipes inside code fences are left alone.
List<MarkdownSegment> splitMarkdownTables(String markdown) {
  final lines = markdown.split('\n');
  final segments = <MarkdownSegment>[];
  final text = <String>[];
  var inFence = false;

  void flushText() {
    final joined = text.join('\n');
    if (joined.trim().isNotEmpty)
      segments.add(MarkdownSegment(joined, isTable: false));
    text.clear();
  }

  var i = 0;
  while (i < lines.length) {
    final line = lines[i];
    if (_fence.hasMatch(line)) inFence = !inFence;

    final startsTable = !inFence &&
        line.contains('|') &&
        i + 1 < lines.length &&
        _isSeparatorRow(lines[i + 1]);
    if (!startsTable) {
      text.add(line);
      i++;
      continue;
    }

    flushText();
    final table = <String>[line, lines[i + 1]];
    i += 2;
    while (i < lines.length &&
        lines[i].trim().isNotEmpty &&
        lines[i].contains('|')) {
      table.add(lines[i]);
      i++;
    }
    segments.add(MarkdownSegment(table.join('\n'), isTable: true));
  }
  flushText();
  return segments;
}
