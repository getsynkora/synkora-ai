# synkora_chat

Flutter SDK for embedding [Synkora](https://synkora.com) AI agent chat into your app. Includes a drop-in `SynkoraChatWidget` and a headless `SynkoraChatController` for custom UIs.

## Features

- Drop-in chat UI with streaming responses
- Headless controller for fully custom interfaces
- Local message cache (SQLite via Drift) — messages persist across sessions
- Markdown rendering in assistant messages
- Rich answers: cards, carousels, maps, progress and choices sent by the server
- Suggestion chip prompts configured from the Synkora dashboard
- Identity verification via HMAC user hash
- Conversation history loading

## Installation

```yaml
dependencies:
  synkora_chat: ^1.23.0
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
conversation; with the floating button of step 4 the page takes the chat's
place instead. Which route opens:

| Your app | What to do |
|---|---|
| Has a named route equal to the path (`/wallet`) | Nothing |
| Names the route differently, or it takes arguments | Give the page a `route` |
| Does not use named routes (go_router, own navigation) | Open links yourself: `onLinkTap: (href) => ...` |

If your app passes `onLinkTap`, it decides where Back from the page goes:
push the page on top of the chat to return into the conversation, or open it
in the chat's place (`pushReplacementNamed`) and give the chat the floating
button of step 4 as the way back.

### Step 4. The way back from a page (optional)

On a page an answer opened, the answer is out of sight. The chat can float a
button over the app that opens the same conversation as a sheet over the screen
in front. It needs to know which screen that is, which is what the observer is
for:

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

What it does:

- It appears once an answer has opened a page, and stays on every screen of
  the app from then on, above their sheets.
- The user can drag it anywhere. While it is dragged a close target shows at
  the bottom; dropped there, the button goes and a bar offers **Undo** for a
  few seconds.
- It also goes when the chat is opened again, the conversation ends, or ten
  minutes pass (`SynkoraChatController.returnExpiry`).
- The page takes the chat's place on the navigator, so Back from the page
  goes to the screen the chat was opened from, not into the conversation.

The chat stays under the page, and Back returns into it, when the chat is your
app's first screen or sits in another navigator than the page, or when you ask
for it:

```dart
SynkoraChatReturn(observer: chatRoutes, keepChatUnderPage: true)
```

If you give the chat a `controller` of your own, keep it alive after the chat's
screen is gone: the button works for as long as the controller does, and goes
when you dispose it. A controller the widget builds itself is kept until the
button goes.

To keep the button off a sheet or screen, such as a scanner, give that route a
name and list it:

```dart
showModalBottomSheet(
  context: context,
  routeSettings: const RouteSettings(name: 'card_entry'),
  builder: ...,
);

SynkoraChatReturn(observer: chatRoutes, hideOnRoutes: {'card_entry'})
```

Without `returnButton` there is no button, and a page opens on top of the
chat. To place and control the button yourself, put `SynkoraChatReturnButton`
above your navigator and open the chat with `showSynkoraChatSheet`; it drags
and closes the same way, and `allowed` says on which screens it may show.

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

### Step 6. Pictures on a message (optional)

Where the widget's settings on the server allow pictures, the message box
carries a paperclip: the user takes a photo or chooses one from the library,
sees it above the message box, and sends it with or without words. The picture
is scaled down on the phone before it is sent. Where the server does not allow
pictures there is no paperclip, and nothing else changes.

The chat opens the phone's own camera and photo library. For the camera, iOS
needs a reason in your app's `Info.plist` (most apps that scan a code or take a
photo have it already):

```xml
<key>NSCameraUsageDescription</key>
<string>Take a photo for a chat message.</string>
```

To use a camera or gallery screen of your own, or to go without pictures:

```dart
SynkoraChatWidget(
  // your own picker: return the picture, or null when the user picks none
  pickAttachment: (context, source) async {
    final file = await myPicker(source == SynkoraChatAttachmentSource.camera);
    if (file == null) return null;
    return ChatAttachment(
        name: file.name, mimeType: 'image/jpeg', bytes: await file.readAsBytes());
  },
  // pickAttachment: null,   // no pictures
)
```

### Sending a message from another screen

```dart
controller.triggerMessage('I want a refund for my last trip');
```

In the assistant layout a chat that has just been opened starts a new
conversation with it. In a chat that is already in a conversation, pass
`newSession: true` to keep it apart.

## Rich answers

Next to its text an answer can carry **blocks**: a card, a carousel of cards,
a map, rows of details, a progress list, a summary of amounts and a set of
choices. The assistant layout draws them with the answer. The package knows
nothing about what they hold; every word in them comes from the server.

### How they arrive

- **While the answer streams**: an event `{"type": "blocks", "blocks": [ … ]}`
  in the chat stream, at any point before `done`, and more than once if
  needed. Blocks are shown in the order they arrive.
- **In a saved conversation**: the same list as `blocks` on the message in the
  chat history.

A server that sends neither works as before.

Every block may also have:

| Key | Meaning |
| --- | --- |
| `id` | A block sent again later with the same `id` takes the earlier one's place (a progress list that moves on). Up to 64 characters. |
| `placement` | `"before"` shows the block above the answer's text. Anything else: below it. |

A block of an unknown `type`, or one without what it needs, is skipped and the
rest still shows. Limits: 12 blocks an answer, 10 carousel cards, 12 rows or
steps, 8 choices, 400 route points, 10 markers; titles are cut at 120
characters, the words on a button at 80, values at 40, other text at 240. Pictures load over `https` only.
A link (`href`) opens the same way a link in the answer's text does: a path
from your [pages](#step-3-list-the-pages-answers-may-open) or a web address;
a button whose link cannot be opened is not shown.

### Card

One item: a picture or an icon, two lines and a value. `highlight` draws the
coloured border of the item the conversation is about.

```json
{
  "type": "card",
  "title": "Trip #455654",
  "subtitle": "Apr 20, 2025 · 8:45pm",
  "value": "$15",
  "image_url": "https://cdn.example.com/scooter.png",
  "icon": "scooter",
  "highlight": true,
  "placement": "before"
}
```

Only `title` is required.

### Carousel

Cards the user swipes through. Each can have a picture or a map, a badge over
it, and a button. The button says `reply` as the user (the card's `title`
when there is no `reply`), or opens `href`.

```json
{
  "type": "carousel",
  "title": "Your recent trips",
  "items": [
    {
      "title": "Trip #455654",
      "subtitle": "Yesterday, Apr 20 · 8:45pm",
      "value": "$15.00",
      "badge": "15 min",
      "map": { "route": [[52.5200, 13.4050], [52.5235, 13.4110]] },
      "action": { "label": "Select this trip", "reply": "Trip #455654" }
    },
    {
      "title": "Trip #455612",
      "value": "$7.00",
      "image_url": "https://cdn.example.com/trip-455612.png",
      "action": { "label": "Open receipt", "href": "/receipts/455612" }
    }
  ]
}
```

An item needs a `title`; the carousel needs at least one item.

### Map

A route as `[latitude, longitude]` pairs and the places marked on it. A
marker's `kind` is `start`, `end` or `point`. A map needs a route of two
points or more, or at least one marker.

```json
{
  "type": "map",
  "route": [[52.5200, 13.4050], [52.5210, 13.4090], [52.5235, 13.4110]],
  "markers": [
    { "lat": 52.5200, "lng": 13.4050, "label": "Start · 8:45pm", "kind": "start" },
    { "lat": 52.5235, "lng": 13.4110, "label": "Locked · 8:55pm", "kind": "end" }
  ]
}
```

The same object, without `type`, is the `map` of a carousel card or of a
details block.

The package brings no map of its own: it draws the route as a line with its
markers and labels. To show it on your app's map, give the chat a builder; it
gets the route and the markers and fills the box it is given:

```dart
SynkoraChatWidget(
  mapBuilder: (context, map) => MyAppMap(
    route: [for (final p in map.route) LatLng(p.lat, p.lng)],
    markers: map.markers,
  ),
  ...
)
```

`showSynkoraChatSheet` takes the same `mapBuilder`.

### Details

Facts in rows, with an optional map above and a link below. A row's `tone` is
`default`, `warning`, `positive` or `negative`.

```json
{
  "type": "details",
  "title": "What the trip log shows",
  "map": { "route": [[52.5200, 13.4050], [52.5235, 13.4110]] },
  "rows": [
    { "icon": "clock", "label": "Ride started", "value": "8:45pm" },
    { "icon": "lock", "label": "Scooter locked", "value": "8:55pm" },
    { "icon": "info", "label": "Trip closed by the system", "value": "9:00pm", "tone": "warning" }
  ],
  "note": "5 minutes were billed after the scooter was locked.",
  "link": { "label": "View full receipt", "href": "/receipts/455654" }
}
```

It needs at least one row (with a `label`) or a map.

### Progress

Work in steps. A step's `state` is `done`, `running`, `pending` or `failed`.
The block shows where the work is ("3 of 4") and a bar. Send it again with
the same `id` as steps finish. Once every step is `done` it folds to one line,
`done_label` (or the `title`) and the count, that the user can open.

```json
{
  "type": "progress",
  "id": "refund-review",
  "title": "Reviewing your refund request",
  "subtitle": "Usually takes under a minute",
  "done_label": "Review complete",
  "steps": [
    { "label": "Trip log retrieved", "state": "done" },
    { "label": "Lock time matched with your photo", "state": "done" },
    { "label": "Recalculating the fare", "state": "running" },
    { "label": "Refund decision", "state": "pending" }
  ]
}
```

It needs a `title` and at least one step.

### Summary

Amounts, what they were before (struck through) and a total. `note_tone`
takes the same values as a row's `tone`.

```json
{
  "type": "summary",
  "rows": [
    { "label": "Final fare", "value": "$10.00", "old_value": "$15.00", "note": "↓ Reduced by $5.00", "note_tone": "positive" },
    { "label": "Ride time", "value": "10 min", "old_value": "15 min", "note": "↓ Corrected" }
  ],
  "total": { "label": "Refund due", "value": "$5.00" }
}
```

A row needs `label` and `value`; the block needs a row or a `total`.

### Choices

A question with its answers as buttons, one under the other. A choice's
`action` is `reply` (the default: it says `reply`, or its `label`, as the
user), `photo` (take a picture) or `upload` (pick one). The last two are
shown only where the chat can attach a picture.

```json
{
  "type": "choices",
  "title": "Do you have a photo or screenshot?",
  "subtitle": "A parking photo or receipt screenshot helps me confirm faster.",
  "items": [
    { "label": "Take photo", "icon": "camera", "action": "photo" },
    { "label": "Upload parking image", "icon": "upload", "action": "upload" },
    { "label": "Skip", "icon": "skip", "reply": "I don't have a photo" }
  ]
}
```

### Icons

`icon` takes the names the starter questions take (`scooter`, `lock`,
`wallet`, `card`, `receipt`, `map`, `pin`, `alert`…), and `camera`, `image`,
`upload`, `skip`, `clock`, `info`, `check`, `flag`, `phone`, `agent`. An
emoji works too. An unknown name shows no icon.

### In your own chat screen

An app that builds its screen on `SynkoraChatController` gets the blocks of a
message from `controller.blocksFor(message.id)` and can draw them with
`SynkoraChatBlocksView`:

```dart
SynkoraChatBlocksView(
  blocks: controller.blocksFor(message.id),
  busy: controller.isStreaming,
  onAsk: controller.send,
  onLinkTap: openInMyApp,
)
```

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
