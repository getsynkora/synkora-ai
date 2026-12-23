// A host app with the assistant chat fully set up: the home screen, answers
// that open pages of the app, and the way back from such a page.
//
// Every step your own app needs is marked "STEP n" and matches the README
// section "Add the chat to your app". Nothing here is special to this example:
// the routes, names and texts are this app's own and yours will differ.
//
// Run it with your widget key and server:
//   flutter run -t lib/host_app.dart \
//     --dart-define=SYNKORA_WIDGET_KEY=wk_xxx \
//     --dart-define=SYNKORA_BASE_URL=https://your-synkora.com

import 'package:flutter/material.dart';
import 'package:synkora_chat/synkora_chat.dart';

const _widgetKey = String.fromEnvironment('SYNKORA_WIDGET_KEY');
const _baseUrl = String.fromEnvironment('SYNKORA_BASE_URL');

// STEP 4a. One observer for the whole app. It tells the chat which screen is
// in front, so the return button only shows where it should.
final chatRoutes = SynkoraChatRouteObserver();

// This app's route names.
abstract final class Routes {
  static const home = '/';
  static const help = '/help';
  static const wallet = '/wallet';
  static const order = '/order';
  static const cardEntry = 'card_entry'; // a sheet, named so it can be excluded
}

// STEP 3. The pages of this app an answer may link to. The agent is told
// about them and only links to these.
final chatPages = <SitePage>[
  // A plain page: the link "/wallet" opens the route named "/wallet".
  const SitePage(
    path: Routes.wallet,
    title: 'Wallet',
    description: 'Balance, top-up, cards',
  ),
  // One record: the link "/orders/1042" opens this app's "/order" route and
  // hands it the id the way that route expects it.
  SitePage(
    path: '/orders/{id}',
    title: 'Order',
    description: 'One order: items, status, receipt. id is the order number',
    route: (ids) => SiteRoute(Routes.order, arguments: {'orderId': ids['id']}),
  ),
];

void main() => runApp(const HostApp());

class HostApp extends StatelessWidget {
  const HostApp({super.key});

  @override
  Widget build(BuildContext context) => MaterialApp(
        title: 'Host app',
        // STEP 4b. Give the observer to the navigator.
        navigatorObservers: [chatRoutes],
        routes: {
          Routes.home: (_) => const _HomeScreen(),
          Routes.help: (_) => const _HelpScreen(),
          Routes.wallet: (_) => const _WalletScreen(),
          Routes.order: (context) => _OrderScreen(
              orderId: (ModalRoute.of(context)!.settings.arguments
                  as Map)['orderId'] as String),
        },
      );
}

/// STEP 1 and 2. The chat screen: the widget, and who the user is.
class _HelpScreen extends StatelessWidget {
  const _HelpScreen();

  @override
  Widget build(BuildContext context) => SynkoraChatWidget(
        widgetKey: _widgetKey,
        baseUrl: _baseUrl,
        // In your app: the signed-in user, and the hash your server made.
        user: const WidgetUser(id: 'user_123', name: 'Alice'),
        onClose: () => Navigator.of(context).pop(),

        // STEP 3. No onLinkTap: the chat opens these pages itself, on top of
        // the chat, so Back returns to the conversation.
        pages: chatPages,

        // STEP 4c. The way back from a page an answer opened.
        returnButton: SynkoraChatReturn(
          observer: chatRoutes,
          hideOnRoutes: const {Routes.cardEntry},
        ),

        // STEP 5 (optional). The home screen shows without this; it only adds
        // the user's recent items. In your app they come from your own data.
        home: const SynkoraChatHome(
          recentTitle: 'Help with a recent order',
          recentItems: [
            SynkoraChatHomeItem(
              title: 'Order 1042',
              subtitle: 'Yesterday',
              trailing: r'$15',
              message: 'I need help with order 1042',
            ),
          ],
        ),
      );
}

class _HomeScreen extends StatelessWidget {
  const _HomeScreen();

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(title: const Text('Host app')),
        body: Center(
          child: FilledButton(
            onPressed: () => Navigator.of(context).pushNamed(Routes.help),
            child: const Text('Help'),
          ),
        ),
      );
}

class _WalletScreen extends StatelessWidget {
  const _WalletScreen();

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(title: const Text('Wallet')),
        body: Center(
          child: FilledButton(
            // The sheet has a route name, and that name is in hideOnRoutes:
            // the return button stays away while card details are entered.
            onPressed: () => showModalBottomSheet<void>(
              context: context,
              routeSettings: const RouteSettings(name: Routes.cardEntry),
              builder: (_) => const SizedBox(
                  height: 280, child: Center(child: Text('Card number'))),
            ),
            child: const Text('Add card'),
          ),
        ),
      );
}

class _OrderScreen extends StatelessWidget {
  final String orderId;

  const _OrderScreen({required this.orderId});

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(title: Text('Order $orderId')),
      );
}
