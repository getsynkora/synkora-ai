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

### A way back from a screen an answer opened

An answer can link to a screen of your app (see `pages`). On that screen the
answer is out of sight. `SynkoraChatReturnButton` offers the chat again: it
shows only after an answer opened a screen, and goes once the user is back in
the chat, the conversation ends or ten minutes pass. Put it above your
navigator and say with `allowed` which screens may show it:

```dart
MaterialApp(
  navigatorKey: navigatorKey,
  builder: (context, child) => Stack(children: [
    child!,
    SynkoraChatReturnButton(
      controller: chat,
      allowed: screenMayShowIt,
      onTap: () => showSynkoraChatSheet(
        navigatorKey.currentContext!,
        controller: chat,
        widgetKey: 'wk_xxx',
        baseUrl: 'https://your-synkora.com',
        pages: pages,
        onLinkTap: openPage,
      ),
    ),
  ]),
)
```

`showSynkoraChatSheet` opens the same conversation as a sheet over the screen.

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
