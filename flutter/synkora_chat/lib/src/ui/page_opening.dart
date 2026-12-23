part of 'synkora_chat_widget.dart';

// Opening a page of the app from an answer, and the way back.
//
// Without an `onLinkTap` the chat opens a linked page itself: the route named
// by the page (SitePage.route, or the link's path) is pushed on the app's
// navigator, on top of the chat, so Back returns to the conversation.
//
// With a SynkoraChatRouteObserver the chat also offers a way back: a floating
// button on the page the answer opened. The observer is how the chat knows
// which screen is in front, so the button never shows on a screen the chat did
// not open.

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
/// It shows on a page an answer opened and on sheets and dialogs over that
/// page. It stays away from every other screen, from the routes in
/// [hideOnRoutes], and goes once the user is back in the chat.
class SynkoraChatReturn {
  /// The observer your app's navigator also has in `navigatorObservers`.
  final SynkoraChatRouteObserver observer;

  /// Names of routes (`RouteSettings.name`) the button must stay away from,
  /// for example a sheet where card details are entered. It hides while such
  /// a route is in front, also when that is a sheet over the page.
  final Set<String> hideOnRoutes;

  /// Gap kept to the edges of the screen, on top of its safe area.
  final EdgeInsets margin;

  const SynkoraChatReturn({
    required this.observer,
    this.hideOnRoutes = const {},
    this.margin = const EdgeInsets.fromLTRB(16, 16, 16, 88),
  });
}

mixin _PageOpening on State<SynkoraChatWidget> {
  SynkoraChatController get _chat;

  /// The route this chat is on.
  Route<dynamic>? get _chatRoute;

  OverlayEntry? _returnEntry;
  final ValueNotifier<bool> _returnAllowed = ValueNotifier(false);
  SynkoraChatRouteObserver? _observed;

  // Routes a link in an answer opened, while they are still there.
  final Set<Route<dynamic>> _opened = {};
  // A link was tapped and the app has not shown its page yet.
  bool _awaitingPage = false;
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

  // An app that closes the chat to open the page leaves nothing to return to.
  bool get _chatIsOpen => _chatRoute?.isActive ?? true;

  /// A link in an answer was tapped.
  void _openLink(String href) {
    final page =
        SitePage.isInAppPath(href) ? SitePage.find(_chat.pages, href) : null;
    final byApp = widget.onLinkTap;
    if (byApp != null) {
      // The app opens it; the chat notes that it sent the user to a screen.
      byApp(href);
      if (page != null) _sentToScreen(null);
      return;
    }
    // A chat shown over a screen leaves opening to the chat underneath.
    if (page == null || widget._overScreen) return;
    final navigator = _navigator();
    if (navigator == null) return;
    final route = page.routeFor(href);
    final before = _routes()?.front;
    try {
      navigator.pushNamed<Object?>(route.name, arguments: route.arguments);
    } catch (error) {
      debugPrint('synkora_chat: could not open "${route.name}" ($error). '
          'Give the page a SitePage.route, or handle links with onLinkTap.');
      return;
    }
    final pushed = _routes()?.front;
    _sentToScreen(pushed == before ? null : pushed);
  }

  /// [opened]: the page's route when the chat pushed it; null when the app
  /// opens it, which the observer then reports.
  void _sentToScreen(Route<dynamic>? opened) {
    _chat.markSentToScreen();
    final routes = _routes();
    if (routes == null || !_chatIsOpen) return;
    if (opened != null) {
      _opened.add(opened);
    } else {
      _awaitingPage = true;
    }
    if (_observed != routes) {
      _observed?.removeListener(_look);
      _observed = routes..addListener(_look);
    }
    _showReturnButton();
    _look();
  }

  void _showReturnButton() {
    if (_returnEntry != null) return;
    final overlay = _navigator()?.overlay;
    final settings = widget.returnButton;
    if (overlay == null || settings == null) return;
    final entry = OverlayEntry(
      builder: (_) => ValueListenableBuilder<bool>(
        valueListenable: _returnAllowed,
        builder: (_, allowed, __) => SynkoraChatReturnButton._byChat(
          controller: _chat,
          allowed: allowed,
          margin: settings.margin,
          onTap: _openChatOverScreen,
        ),
      ),
    );
    _returnEntry = entry;
    overlay.insert(entry);
  }

  void _openChatOverScreen() {
    final overlay = _navigator()?.overlay;
    if (overlay == null) return;
    showSynkoraChatSheet(
      overlay.context,
      controller: _chat,
      widgetKey: widget.widgetKey,
      baseUrl: widget.baseUrl,
      pages: widget.pages,
      primaryColor: widget.primaryColor,
      locale: widget.locale,
      strings: widget.strings,
      layout: widget.layout,
      onLinkTap: (href) {
        // a link to the page already in front: the sheet has closed, done
        final page = SitePage.isInAppPath(href)
            ? SitePage.find(_chat.pages, href)
            : null;
        final name = _observed?.screen?.settings.name;
        if (page != null && name != null && name == page.routeFor(href).name) {
          return;
        }
        _openLink(href);
      },
    );
  }

  // The app's routes changed: may the button show on what is in front now?
  void _look() {
    final routes = _observed;
    if (!mounted || routes == null) return;
    if (!_chat.awaitsReturn || !_chatIsOpen) {
      _awaitingPage = false;
      _opened.clear();
      _returnAllowed.value = false;
      return;
    }
    final front = routes.front;
    _opened.removeWhere((route) => !route.isActive);
    // The app opened the page itself: it is the first new route in front.
    if (_awaitingPage &&
        front != null &&
        front != _chatRoute &&
        front is! PopupRoute) {
      _opened.add(front);
      _awaitingPage = false;
    }
    final hidden = widget.returnButton?.hideOnRoutes ?? const <String>{};
    final screen = routes.screen;
    _returnAllowed.value = front != null &&
        screen != null &&
        _opened.contains(screen) &&
        !hidden.contains(screen.settings.name) &&
        !hidden.contains(front.settings.name);
  }

  void _disposePageOpening() {
    _observed?.removeListener(_look);
    _returnEntry?.remove();
    _returnEntry?.dispose();
    _returnEntry = null;
    _returnAllowed.dispose();
  }
}
