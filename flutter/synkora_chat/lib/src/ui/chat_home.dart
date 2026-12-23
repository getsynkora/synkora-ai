import 'package:flutter/widgets.dart';

/// The home screen of the assistant layout, shown before a chat starts: a
/// greeting, the starter questions as tiles, the user's recent items (rides,
/// orders…), a help search over the topics, and Home / Messages tabs.
///
/// The layout shows it without being asked. Pass one to
/// `SynkoraChatWidget(home: …)` to add the recent items or change its colour;
/// `showHome: false` goes without the home screen.
class SynkoraChatHome {
  /// Heading of the recent-items card, for example "Help with recent rides".
  /// The card is left out when [recentItems] is empty.
  final String recentTitle;

  /// The user's recent items, newest first; the first three are shown.
  final List<SynkoraChatHomeItem> recentItems;

  /// Label of the card's action, for example "View all"; shown with
  /// [onRecentAction].
  final String? recentActionLabel;
  final VoidCallback? onRecentAction;

  /// Colour the top of the screen fades down from. Defaults to a light tint
  /// of the widget's accent colour.
  final Color? headerColor;

  const SynkoraChatHome({
    this.recentTitle = '',
    this.recentItems = const [],
    this.recentActionLabel,
    this.onRecentAction,
    this.headerColor,
  });
}

/// One of the user's recent items on the home screen. Tapping it starts a chat
/// with [message].
class SynkoraChatHomeItem {
  /// For example "Trip #455654".
  final String title;

  /// For example "Apr 20, 2025 · 8:45pm".
  final String? subtitle;

  /// Shown at the end of the row, for example "$15".
  final String? trailing;

  /// What the user says when they pick this item, for example
  /// "I need help with trip #455654".
  final String message;

  /// A small picture or icon before the title.
  final Widget? leading;

  const SynkoraChatHomeItem({
    required this.title,
    required this.message,
    this.subtitle,
    this.trailing,
    this.leading,
  });
}
