# synkora_chat

Flutter SDK for embedding [Synkora](https://synkora.com) AI agent chat into your app. Includes a drop-in `SynkoraChatWidget` and a headless `SynkoraChatController` for custom UIs.

## Features

- Drop-in chat UI with streaming responses
- Headless controller for fully custom interfaces
- Local message cache (SQLite via Drift) — messages persist across sessions
- Markdown rendering in assistant messages
- Suggestion chip prompts configured from the Synkora dashboard
- Identity verification via HMAC user hash
- Conversation history loading

## Installation

```yaml
dependencies:
  synkora_chat: ^1.0.0
```

## Usage

### Drop-in widget

```dart
import 'package:synkora_chat/synkora_chat.dart';

SynkoraChatWidget(
  widgetKey: 'wk_your_key_here',
  baseUrl: 'https://your-synkora-instance.com',
)
```

### With user identity

```dart
SynkoraChatWidget(
  widgetKey: 'wk_your_key_here',
  baseUrl: 'https://your-synkora-instance.com',
  user: WidgetUser(id: 'user_123', name: 'Alice', email: 'alice@example.com'),
  userHash: 'hmac_sha256_of_user_id', // generated server-side
)
```

### Headless (BYO UI)

```dart
final controller = SynkoraChatController(
  client: SynkoraClient(
    widgetKey: 'wk_your_key_here',
    baseUrl: 'https://your-synkora-instance.com',
  ),
);

await controller.init();

// Send a message
controller.send('Hello!');

// Listen for updates
controller.addListener(() {
  final messages = controller.messages;
  final isStreaming = controller.isStreaming;
});

// Clean up
controller.dispose();
```

## Add the chat to your app

These are all the steps for the assistant layout. Steps 1 and 2 give a working
chat with its home screen. Steps 3 and 4 let answers open pages of your app.
A complete app with every step is in
[`example/lib/host_app.dart`](example/lib/host_app.dart).

Nothing about your app is built into the package: the page list, route names
and the user come from your app, and the home screen's questions and topics
come from the widget's settings in the Synkora dashboard.

### Step 1. Show the widget

Put it on a screen of its own and open that screen from your Help button.

```dart
SynkoraChatWidget(
  widgetKey: 'wk_xxx',
  baseUrl: 'https://your-synkora.com',
  onClose: () => Navigator.of(context).pop(),
)
```

The chat opens on its home screen: a greeting, the starter questions as tiles,
a search over the help topics, and Home / Messages tabs. Messages is the chat:
its start screen with the topics and the message box, or the conversation
that is open; earlier chats and "New chat" are behind the clock button in its
header. The arrow in that header goes back to Home, which then shows the open
chat on a "Recent message" card. Starter questions without a topic are the
home screen's tiles; the ones with a topic are listed under it.

| To change | Pass |
|---|---|
| No home screen, plain start screen | `showHome: false` |
| Open on the user's last conversation | `startWithNewChat: false` |
| Colour of the home screen's header | `home: SynkoraChatHome(headerColor: ...)` |

### Step 2. Say who the user is

```dart
SynkoraChatWidget(
  // ...
  user: WidgetUser(id: 'user_123', name: 'Alice'),
  userHash: hashFromYourServer,
)
```

The greeting uses the name, and the user's past chats are found by the id.

### Step 3. List the pages answers may open

```dart
SynkoraChatWidget(
  // ...
  pages: [
    SitePage(path: '/wallet', title: 'Wallet', description: 'Balance, top-up'),
    SitePage(
      path: '/orders/{id}',
      title: 'Order',
      route: (ids) => SiteRoute('/order', arguments: {'orderId': ids['id']}),
    ),
  ],
)
```

The agent links its answers only to these pages, and such a link shows as a
button. Tapping it opens the page on top of the chat, so Back returns to the
conversation. Which route opens:

| Your app | What to do |
|---|---|
| Has a named route equal to the path (`/wallet`) | Nothing |
| Names the route differently, or it takes arguments | Give the page a `route` |
| Does not use named routes (go_router, own navigation) | Open links yourself: `onLinkTap: (href) => ...` |

If your app passes `onLinkTap`, it must not close the chat before opening the
page; otherwise Back cannot return to the conversation.

### Step 4. The way back from a page (optional)

On a page an answer opened, the answer is out of sight. The chat can float a
button over that page that opens the same conversation as a sheet. It needs to
know which screen is in front, which is what the observer is for:

```dart
// once, for the whole app
final chatRoutes = SynkoraChatRouteObserver();

MaterialApp(
  navigatorObservers: [chatRoutes],
  // ...
)

SynkoraChatWidget(
  // ...
  returnButton: SynkoraChatReturn(observer: chatRoutes),
)
```

Where the button shows:

- Only after an answer opened a page, on that page and above its sheets.
- Not on any other screen the user moves on to from there.
- Not once the user is back in the chat, the conversation ends, or ten
  minutes pass (`SynkoraChatController.returnExpiry`).

To keep it off a sheet or screen, such as where card details are entered, give
that route a name and list it:

```dart
showModalBottomSheet(
  context: context,
  routeSettings: const RouteSettings(name: 'card_entry'),
  builder: ...,
);

SynkoraChatReturn(observer: chatRoutes, hideOnRoutes: {'card_entry'})
```

Without `returnButton` there is no button. To place and control it yourself,
put `SynkoraChatReturnButton` above your navigator and open the chat with
`showSynkoraChatSheet`.

### Step 5. The user's recent items on the home screen (optional)

```dart
SynkoraChatWidget(
  // ...
  home: SynkoraChatHome(
    recentTitle: 'Help with recent rides',
    recentItems: [
      for (final trip in yourRecentTrips)
        SynkoraChatHomeItem(
          title: trip.title,
          subtitle: trip.date,
          message: 'I need help with trip ${trip.id}',
        ),
    ],
  ),
)
```

Tapping an item starts a chat with its `message`.

### Sending a message from another screen

```dart
controller.triggerMessage('I want a refund for my last trip');
```

In the assistant layout a chat that has just been opened starts a new
conversation with it. In a chat that is already in a conversation, pass
`newSession: true` to keep it apart.

## Languages

English, German, Czech, Greek, Spanish, French, Croatian, Italian, Dutch,
Russian, Swedish and Ukrainian are built in. The chat follows your app's
language, or set it explicitly:

```dart
SynkoraChatWidget(
  widgetKey: 'wk_xxx',
  baseUrl: 'https://your-synkora.com',
  locale: const Locale('de'),
)
```

What this changes:

- **Fixed text** (buttons, headers, dialogs, time labels) switches to the language.
- **Widget text** (title, welcome message, placeholder, agent description,
  suggested prompts) is loaded in that language. Add it in the dashboard under
  the widget's **Translations**; anything not translated uses the default text.
- **Agent replies** default to that language. If a user writes in another one,
  the agent follows them.

For another language, or to reword a few strings, pass your own table. Anything
you leave out is English (`SynkoraChatStrings.en.keys` lists every key):

```dart
SynkoraChatWidget(
  widgetKey: 'wk_xxx',
  baseUrl: 'https://your-synkora.com',
  locale: const Locale('fr'),
  strings: SynkoraChatStrings.custom('fr', {
    'cancel': 'Annuler',
    'message_placeholder': 'Écrivez un message…',
  }),
)
```

With your own `SynkoraChatController`, call `controller.setLocale(const Locale('de'))`.
A controller you already put in a language keeps it unless the widget is given a
`locale` or `strings`.

## Widget Key

Get your `widgetKey` from the **Synkora dashboard → Agents → Widget** tab.

## Requirements

- Flutter `>=3.19.0`
- Dart SDK `>=3.3.0`
