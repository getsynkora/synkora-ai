part of 'synkora_chat_widget.dart';

// Opening a page of the app from an answer, and the way back.
//
// Without an `onLinkTap` the chat opens a linked page itself: the route named
// by the page (SitePage.route, or the link's path) is pushed on the app's
// navigator.
//
// With a SynkoraChatRouteObserver the chat also offers a way back: a floating
// button that opens the conversation as a sheet over whatever screen is in
// front. The page then takes the chat's place on the navigator, so Back from
// the page goes to the screen the chat was opened from, and the button stays
// on every screen until the user drags it away, opens the chat again, the
// conversation ends or SynkoraChatController.returnExpiry passes.
//
// The button and the sheet belong to a _ReturnHost, not to the chat's screen:
// that screen is gone by then. The host lives until the return is over.

/// Tells the chat which of your app's screens is in front. Create one, give it
/// to your app's navigator and to the chat:
///
/// ```dart
/// final chatRoutes = SynkoraChatRouteObserver();
///
/// MaterialApp(navigatorObservers: [chatRoutes], ...);
///
/// SynkoraChatWidget(
///   returnButton: SynkoraChatReturn(observer: chatRoutes),
///   ...
/// );
/// ```
class SynkoraChatRouteObserver extends NavigatorObserver with ChangeNotifier {
  final List<Route<dynamic>> _stack = [];

  /// The route in front: a screen, or a sheet or dialog over one.
  Route<dynamic>? get front => _stack.isEmpty ? null : _stack.last;

  /// The screen in front, under any sheet or dialog.
  Route<dynamic>? get screen {
    for (final route in _stack.reversed) {
      if (route is! PopupRoute) return route;
    }
    return null;
  }

  // Routes change while widgets are being built too (the first screen); a
  // listener may not rebuild then, so it hears of it right after the frame.
  void _changed() {
    if (SchedulerBinding.instance.schedulerPhase ==
        SchedulerPhase.persistentCallbacks) {
      SchedulerBinding.instance.addPostFrameCallback((_) => notifyListeners());
    } else {
      notifyListeners();
    }
  }

  @override
  void didPush(Route<dynamic> route, Route<dynamic>? previousRoute) {
    _stack.add(route);
    _changed();
  }

  @override
  void didPop(Route<dynamic> route, Route<dynamic>? previousRoute) {
    _stack.remove(route);
    _changed();
  }

  @override
  void didRemove(Route<dynamic> route, Route<dynamic>? previousRoute) {
    _stack.remove(route);
    _changed();
  }

  @override
  void didReplace({Route<dynamic>? newRoute, Route<dynamic>? oldRoute}) {
    final at = oldRoute == null ? -1 : _stack.indexOf(oldRoute);
    if (newRoute == null) {
      if (at >= 0) _stack.removeAt(at);
    } else if (at >= 0) {
      _stack[at] = newRoute;
    } else {
      _stack.add(newRoute);
    }
    _changed();
  }
}

/// The floating way back to the chat; see [SynkoraChatWidget.returnButton].
///
/// Once an answer has opened a page of your app, a button floats over every
/// screen and opens the same conversation as a sheet over it. The user can
/// drag it anywhere, and drag it onto the close target to send it away. It
/// goes by itself when the chat is opened again, the conversation ends or
/// [SynkoraChatController.returnExpiry] passes, and it stays away from the
/// routes in [hideOnRoutes].
///
/// With it, the page an answer opens takes the chat's place on the navigator:
/// Back from the page goes to the screen the chat was opened from, not into
/// the conversation. The chat stays under the page when it is the app's first
/// screen, when it is on another navigator than the page, or when you ask for
/// it with [keepChatUnderPage].
///
/// A controller of your own has to outlive the chat's screen for the button
/// to keep working: the button goes when the controller is disposed. A
/// controller the widget builds itself is kept until the return is over.
class SynkoraChatReturn {
  /// The observer your app's navigator also has in `navigatorObservers`.
  final SynkoraChatRouteObserver observer;

  /// Names of routes (`RouteSettings.name`) the button must stay away from,
  /// for example a scanner. It hides while such a route is in front, also
  /// when that is a sheet over a screen. Empty by default: the user can drag
  /// the button out of the way or close it.
  final Set<String> hideOnRoutes;

  /// Gap kept to the edges of the screen, on top of its safe area.
  final EdgeInsets margin;

  /// True: a page an answer opens goes on top of the chat, so Back from the
  /// page returns into the conversation. False (the default): the page takes
  /// the chat's place, so Back goes to the screen the chat was opened from.
  final bool keepChatUnderPage;

  const SynkoraChatReturn({
    required this.observer,
    this.hideOnRoutes = const {},
    this.margin = const EdgeInsets.fromLTRB(16, 16, 16, 88),
    this.keepChatUnderPage = false,
  });
}

/// Opens [page] for [href] on [navigator]: on top of the screen in front, or
/// in its place with [replace]. False when the app has no such route.
bool _pushPage(NavigatorState navigator, SitePage page, String href,
    {bool replace = false}) {
  final route = page.routeFor(href);
  try {
    if (replace) {
      navigator.pushReplacementNamed<Object?, Object?>(route.name,
          arguments: route.arguments);
    } else {
      navigator.pushNamed<Object?>(route.name, arguments: route.arguments);
    }
    return true;
  } catch (error) {
    debugPrint('synkora_chat: could not open "${route.name}" ($error). '
        'Give the page a SitePage.route, or handle links with onLinkTap.');
    return false;
  }
}

/// Holds the floating button, and opens the chat as a sheet, from the moment
/// an answer sent the user to a screen until that return is over. There is
/// one at a time: a chat that sends the user away takes over from the last.
class _ReturnHost {
  _ReturnHost._(this.chat, this.navigator, this.routes, this.from);

  static _ReturnHost? _active;

  final SynkoraChatController chat;

  /// The app's navigator: the button floats over it and pages open on it.
  final NavigatorState navigator;
  final SynkoraChatRouteObserver routes;

  /// The chat as the app set it up: what the sheet is opened with.
  SynkoraChatWidget from;

  /// The chat's own screen as [navigator] has it, while that screen is
  /// still there, and the chat widget on it.
  Route<dynamic>? chatRoute;
  Object? _chatScreen;

  // The user has been on another screen since the chat sent them away, so
  // the chat's screen in front again means they are back in it.
  bool _left = false;

  // The chat's own screen is gone and it had built the controller: it is
  // disposed here, once the return is over.
  bool _keepsChat = false;
  bool _stopped = false;
  OverlayEntry? _entry;
  final ValueNotifier<bool> _allowed = ValueNotifier(false);

  /// [chat] sent the user to a screen: offer the way back from now on.
  static void start({
    required SynkoraChatController chat,
    required NavigatorState navigator,
    required SynkoraChatRouteObserver routes,
    required SynkoraChatWidget from,
    required Route<dynamic>? chatRoute,
    required Object chatScreen,
  }) {
    var host = _active;
    if (host != null &&
        (host.chat != chat ||
            host.navigator != navigator ||
            host.routes != routes)) {
      // another chat was waiting: this one takes over
      final other = host.chat;
      host._stop();
      if (other != chat) other.endReturn();
      host = null;
    }
    if (host == null) {
      host = _active = _ReturnHost._(chat, navigator, routes, from);
      host._begin();
    }
    host.from = from;
    host.chatRoute = chatRoute;
    host._chatScreen = chatScreen;
    host._left = false;
    host._look();
  }

  void _begin() {
    chat.addListener(_changed);
    routes.addListener(_changed);
    final overlay = navigator.overlay;
    if (overlay == null) return;
    final entry = OverlayEntry(
      builder: (_) => ValueListenableBuilder<bool>(
        valueListenable: _allowed,
        builder: (_, allowed, __) => SynkoraChatReturnButton._byChat(
          controller: chat,
          allowed: allowed,
          margin: from.returnButton?.margin ??
              const EdgeInsets.fromLTRB(16, 16, 16, 88),
          onTap: _openSheet,
        ),
      ),
    );
    _entry = entry;
    overlay.insert(entry);
  }

  // The chat speaks while screens are being built too (it does when a chat
  // opens); what the button may do is then settled right after the frame.
  void _changed() {
    if (SchedulerBinding.instance.schedulerPhase ==
        SchedulerPhase.persistentCallbacks) {
      SchedulerBinding.instance.addPostFrameCallback((_) => _look());
    } else {
      _look();
    }
  }

  // The chat or the app's routes changed: is there still a way back to
  // offer, and may the button show on what is in front now?
  void _look() {
    if (_stopped) return;
    if (!chat.awaitsReturn || !navigator.mounted) {
      // an open sheet still shows the conversation: it closes first
      if (chat.isReturnSheetOpen && navigator.mounted) {
        _allowed.value = false;
      } else {
        _stop();
      }
      return;
    }
    final front = routes.front;
    final screen = routes.screen;
    final ownScreen = chatRoute;
    final inChat =
        ownScreen != null && ownScreen.isActive && screen == ownScreen;
    if (!inChat) {
      _left = true;
    } else if (_left) {
      // back in the chat: the way back is no longer needed
      chat.endReturn();
      return;
    }
    final hidden = from.returnButton?.hideOnRoutes ?? const <String>{};
    _allowed.value = front != null &&
        screen != null &&
        !inChat &&
        !hidden.contains(screen.settings.name) &&
        !hidden.contains(front.settings.name);
  }

  void _openSheet() {
    final overlay = navigator.overlay;
    if (!navigator.mounted || overlay == null) return;
    showSynkoraChatSheet(
      overlay.context,
      controller: chat,
      widgetKey: from.widgetKey,
      baseUrl: from.baseUrl,
      pages: from.pages,
      primaryColor: from.primaryColor,
      locale: from.locale,
      strings: from.strings,
      layout: from.layout,
      mapBuilder: from.mapBuilder,
      pickAttachment: from.pickAttachment,
      onLinkTap: _openFromSheet,
    );
  }

  // A link in the sheet; the sheet has closed.
  void _openFromSheet(String href) {
    final page =
        SitePage.isInAppPath(href) ? SitePage.find(chat.pages, href) : null;
    // the page already in front: done
    final name = routes.screen?.settings.name;
    if (page != null && name != null && name == page.routeFor(href).name) {
      return;
    }
    final byApp = from.onLinkTap;
    if (byApp != null) {
      byApp(href);
    } else if (page != null && navigator.mounted) {
      _pushPage(navigator, page, href);
    }
  }

  /// The chat widget [chatScreen] is going away. True when its controller,
  /// which that widget had built, is kept here for the sheet.
  bool takeOver({required Object chatScreen, required bool builtByChat}) {
    if (_stopped) return false;
    if (_chatScreen == chatScreen) {
      _chatScreen = null;
      chatRoute = null;
    }
    // still to be shown: on the button, or in a sheet that is open now
    if (!builtByChat || !(chat.awaitsReturn || chat.isReturnSheetOpen)) {
      return false;
    }
    return _keepsChat = true;
  }

  void _stop() {
    if (_stopped) return;
    _stopped = true;
    if (_active == this) _active = null;
    chat.removeListener(_changed);
    routes.removeListener(_changed);
    _entry?.remove();
    _entry?.dispose();
    _entry = null;
    _allowed.dispose();
    // not while the chat is still telling its listeners that the return ended
    if (_keepsChat) scheduleMicrotask(chat.dispose);
  }
}

mixin _PageOpening on State<SynkoraChatWidget> {
  SynkoraChatController get _chat;

  /// The route this chat is on.
  Route<dynamic>? get _chatRoute;

  bool _warned = false;

  // The app's navigator: pages open on it and the button floats over it.
  NavigatorState? _navigator() =>
      Navigator.maybeOf(context, rootNavigator: true);

  /// The observer, once the app's navigator has it.
  SynkoraChatRouteObserver? _routes() {
    final observer = widget.returnButton?.observer;
    if (observer == null || observer.navigator != null) return observer;
    if (!_warned) {
      _warned = true;
      debugPrint('synkora_chat: the return button is off, because the '
          'SynkoraChatRouteObserver is not in your app\'s navigatorObservers.');
    }
    return null;
  }

  /// A link in an answer was tapped.
  void _openLink(String href) {
    final page =
        SitePage.isInAppPath(href) ? SitePage.find(_chat.pages, href) : null;
    final byApp = widget.onLinkTap;
    if (byApp != null) {
      // The app opens it; the chat notes that it sent the user to a screen.
      byApp(href);
      if (page != null) _sentToScreen();
      return;
    }
    // A chat shown over a screen leaves opening to its onLinkTap.
    if (page == null || widget._overScreen) return;
    final navigator = _navigator();
    if (navigator == null) return;
    if (_pushPage(navigator, page, href, replace: _leavesChat(navigator))) {
      _sentToScreen();
    }
  }

  /// Whether the page takes this chat's place on [navigator], so Back from
  /// the page goes to the screen the chat was opened from. Only with a way
  /// back to the conversation (the floating button), and only when this
  /// chat's route is the one in front on that navigator and something is
  /// under it: the app's first screen is never taken away.
  bool _leavesChat(NavigatorState navigator) {
    final settings = widget.returnButton;
    final route = _chatRoute;
    return settings != null &&
        !settings.keepChatUnderPage &&
        _routes() != null &&
        route != null &&
        route.navigator == navigator &&
        route.isCurrent &&
        !route.isFirst;
  }

  void _sentToScreen() {
    _chat.markSentToScreen();
    final settings = widget.returnButton;
    final routes = _routes();
    final navigator = _navigator();
    if (settings == null || routes == null || navigator == null) return;
    _ReturnHost.start(
      chat: _chat,
      navigator: navigator,
      routes: routes,
      from: widget,
      chatRoute: _screenOn(navigator),
      chatScreen: this,
    );
  }

  /// This chat's screen as [navigator] has it: the route the chat is on, or
  /// the route holding the navigator the chat is in.
  Route<dynamic>? _screenOn(NavigatorState navigator) {
    var route = _chatRoute;
    while (route != null && route.navigator != navigator) {
      final inner = route.navigator;
      if (inner == null || !inner.mounted) return null;
      route = ModalRoute.of(inner.context);
    }
    return route;
  }

  /// The user is in this chat: no way back is needed, to it or to a chat
  /// they had left for a screen before.
  void _endReturns() {
    final waiting = _ReturnHost._active?.chat;
    if (waiting != null && waiting != _chat) waiting.endReturn();
    _chat.endReturn();
  }

  /// This chat's screen is going away. True when the floating button keeps
  /// the controller this chat had built, for the sheet.
  bool _leaveToReturn({required bool builtByChat}) {
    final host = _ReturnHost._active;
    if (host == null || host.chat != _chat) return false;
    return host.takeOver(chatScreen: this, builtByChat: builtByChat);
  }
}
