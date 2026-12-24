## 1.23.0

The assistant layout follows the new screens: a chat header that says what the
assistant is doing, a menu in place of the header buttons, a Messages tab that
lists the conversations, pictures on a message, rich answers (cards, a map,
progress, a fare summary, choices), and a floating button that can be dragged
away. Apps that use the defaults need no change; see "Upgrade notes" below.

- **Changed:** the chat's header shows the assistant's mark and name with a
  line under it: "AI assistant · Typing…", the step that is running, "Replies
  instantly" or "Chat closed". The edit and clock buttons and the close cross
  are gone. A menu at its end holds "Start new conversation", "End chat" and,
  where the chat has no home screen, "Messages" and "Close".
- **New:** "End chat" asks how it went and closes the conversation. A closed
  conversation can be read but not written to: "Chat ended, the conversation is
  read only" takes the place of the message box, and a line under the last
  message says when it was closed.
- **Changed:** the Messages tab is a screen of its own that lists the
  conversations: the ones going on, then the ended ones, each with what was
  asked first, the latest thing said and when, and a "Start new conversation"
  button. The drawer of earlier chats is gone. Deleting a conversation is no
  longer offered there; `SynkoraChatController.deleteSession` is unchanged.
- **Changed:** the user's own message is dark on a light grey bubble, answers
  are plain text without a bubble or an avatar, and the day the conversation
  began stands above the first message. While an answer is on its way the
  place where it will be shows what the assistant is working on.
- **Changed:** the message box is one rounded line with the send button
  inside it.
- **New:** pictures on a message, where the widget's settings on the server
  allow them (`attachments.enabled`): a paperclip in the message box, the
  picked pictures above it, and the picture in the sent message. See "Pictures
  on a message" in the README. `SynkoraChatWidget.pickAttachment` takes a
  picker of your own, or null for none. New dependency: `image_picker`.
- **New:** rich answers. The server can send cards, a carousel, a map, a
  details list, a progress list, a summary and choices with an answer; see
  "Rich answers" in the README. `SynkoraChatWidget.mapBuilder` draws maps with
  your app's own map, and `SynkoraChatBlocksView` shows the parts in a chat
  screen of your own.
- **New:** the floating button can be dragged to a close target at the bottom
  of the screen. A bar then says the assistant was closed, with "Undo".
- **Changed:** the floating button now shows on every screen after an answer
  opened a page (not only on that page), except the screens named in
  `hideOnRoutes`, until the user is back in the chat, closes it, or the
  conversation ends.
- **Changed:** a page opened from an answer takes the chat's place, so Back on
  that page goes to the screen the chat was opened from and not back into the
  conversation. `SynkoraChatReturn(keepChatUnderPage: true)` keeps the chat
  under the page as before.
- **Changed:** the chat sheet that the floating button opens is taller: it
  reaches up to just under the page's top bar (it took 0.78 of the screen
  under the status bar). `showSynkoraChatSheet(heightFactor:)` still sets a
  height of your own.
- **Fixed:** an answer no longer fails when a character arrives split between
  two network chunks.
- **New:** the list of conversations reads `last_message`,
  `last_message_role` and `closed_at` when the server sends them.

### Upgrade notes

- **iOS:** for "Take a photo", add `NSCameraUsageDescription` to `Info.plist`
  if your app does not have it. Without pictures (`pickAttachment: null`, or
  the server setting off) nothing is needed.
- **A controller of your own:** it has to outlive the chat screen for the
  floating button to stay; a controller disposed with the screen ends it.
- **Your own `onLinkTap` navigation:** to have Back skip the chat, open the
  page in the chat's place (`pushReplacementNamed`).

## 1.22.1

Home and the chat are now the two tabs of the assistant layout, and you can
move between them. No change is needed in your app.

- **Fixed:** "New chat" opened the home screen again, which has no message
  box, so a user could not start a chat by typing. It now opens the chat's
  start screen with the message box.
- **Changed:** the Messages tab opens the chat itself: its start screen with
  the topics and the message box, or the conversation that is open. Earlier
  chats stay behind the clock button in the chat's header. Before, the tab
  opened the list of earlier chats over the home screen.
- **New:** an arrow at the start of the chat's header goes back to Home. While
  a chat is open, Home shows it on a "Recent message" card (what was asked
  first and the latest thing said) that leads back into it, and the Messages
  tab carries a dot. A question picked on Home joins the open chat.
- **Changed:** with the home screen, starter questions without a topic are
  its tiles only; the chat's start screen lists the questions of the chosen
  topic. Without the home screen nothing changes.
- **Changed:** the user's own message is white on a dark bubble again, as it
  was before 1.18.1, instead of dark on light grey.
- **New:** icon names `battery`, `unlock`, `alert` (or `warning`) and `more`
  for topics and starter questions.

## 1.22.0

The assistant layout now needs no code in your app beyond the widget and its
page list; the way back from a page takes one observer.

- **Changed:** the assistant layout opens on its home screen without being
  asked: the greeting, the starter questions as tiles, the help search over
  the topics and the Home / Messages tabs. `home:` is now only for adding the
  user's recent items or changing the colour. `showHome: false` keeps the
  plain start screen.
- **Changed:** the assistant layout opens on that screen instead of the last
  conversation, which stays under Messages. Before, this needed
  `startWithNewChat: true`. To open on the last conversation, pass
  `startWithNewChat: false` (on your `SynkoraChatController`, or on the widget
  when it builds the controller). The classic layout is unchanged.
- **New:** the chat opens a linked page itself. Without `onLinkTap`, tapping a
  page button pushes the route named like the page's path on your app's
  navigator, on top of the chat, so Back returns to the conversation. A page
  whose route has another name or needs arguments says so:
  `SitePage(path: '/trips/{id}', title: 'Trip', route: (ids) =>
  SiteRoute('/trip', arguments: {'tripId': ids['id']}))`. With `onLinkTap`
  your app opens links as before.
- **New:** the chat places its own way back. Give your navigator a
  `SynkoraChatRouteObserver` and the chat
  `returnButton: SynkoraChatReturn(observer: ...)`: on a page an answer
  opened, the floating button appears without your app placing it. It shows
  on that page and above its sheets, stays away from any other screen the
  user moves on to, and goes once the user is back in the chat. Keep it off a
  sheet or screen by route name with `hideOnRoutes: {'card_entry'}`. Without
  `returnButton` there is no button. An app that places
  `SynkoraChatReturnButton` itself keeps its own; the chat then adds none.
- **New:** `example/lib/host_app.dart`, a complete host app, and the README
  section "Add the chat to your app" with every step.
- **Fixed:** a widget told to use the assistant layout with `layout:` now
  sends its page list even when the widget's own settings say classic.

## 1.21.0

- **New:** the chat's own text (buttons, labels, the home screen, rating, the
  survey, errors) is built in for ten more languages: Czech, Greek, Spanish,
  French, Croatian, Italian, Dutch, Russian, Swedish and Ukrainian, next to
  English and German. The chat follows the app's language as before.
- **Fixed:** two fallback errors ("Unknown error", "Network error") were
  English in every language; they now use the translated error texts.
- **Changed:** after an answer is rated, the text beside the thumbs thanks the
  user: "Thanks, glad that helped!" for a thumbs up, "Thanks for telling us.
  We'll use it to improve." for a thumbs down. Before, it kept saying "Rate
  this answer".
- **Fixed:** the topics menu was grey instead of white: its shadow showed
  through the menu.

## 1.20.0

- **New:** a way back to the chat from a screen an answer opened.
  `SynkoraChatReturnButton` is a floating button for the app's root; it shows
  only after a link in an answer opened a screen of the app, and goes once the
  user is back in the chat, the conversation ends or
  `SynkoraChatController.returnExpiry` (10 minutes) passes. The app says with
  `allowed` on which screens it may show. `showSynkoraChatSheet` opens the same
  conversation as a sheet over the screen in front, on top of any sheet that
  screen has open, without loading the chat again.

## 1.19.1

- **Fixed:** the greeting (start screen and home screen) uses the user's name
  when the app gives the user through its own `SynkoraChatController` rather
  than through the widget.

## 1.19.0

- **New:** a home screen for the assistant layout. Pass
  `SynkoraChatWidget(home: SynkoraChatHome(...))` to open on a greeting, the
  starter questions as tiles, the user's recent items (rides, orders…, given
  by your app), a help search over the topics, and Home / Messages tabs.
  Without `home` the usual start screen opens.
- **New:** "Rate this answer". A thumbs up and a thumbs down under the latest
  answer; the rating is saved with the answer and counted in Agent Lens.
- **New:** closing a chat that has an answer asks once "How satisfied are you
  with the support you received?" with five faces and "Not now".
- **Changed:** while the assistant is working, the three grey dots are replaced
  by an animated square, triangle and circle, with a soft glow rising behind
  the message box.
- **New:** answers can link to one record of your app, not only to list pages.
  Give a page whose path names the record's id in braces, for example
  `SitePage(path: '/trip_details/{id}', title: 'Trip details')`. A link such as
  `/trip_details/2f6c…` then becomes a button (or an inline link) and
  `onLinkTap` receives that path. The id may only be letters, digits, `-` and
  `_`.
- **Security:** `onLinkTap` is only called for in-app paths and for `http`,
  `https`, `mailto` and `tel` links. A link of any other kind (`javascript:`,
  `intent:`, `file:` and so on) is shown as plain text and is never passed on.
- With a page list, a link to a page that is not in it no longer opens while
  the answer is still being written.

## 1.18.3

- Assistant layout: the package version is shown in small type at the bottom of
  the chat (for example "v1.18.3"), so it is clear which version a build uses.
  Also available in code as `synkoraChatVersion`.

## 1.18.2

- Assistant layout: a conversation opens at its latest message. Coming back to a loaded
  conversation, or opening a long one, used to show it from its first message.

## 1.18.1

- **Fix:** each message is shown once. Reopening the chat no longer repeats the
  last question and answer (the cached copy was merged with the server's copy
  of the same messages).
- **Fix:** leaving the app while a reply is being written no longer ends in
  "Something went wrong": the saved reply is read back from the server.
- **Fix:** "New chat" starts a new conversation straight away. The "Clear
  current chat" dialog is gone; the previous conversation stays in the list.
- **Fix:** a new or reopened conversation no longer shows the "connected to
  support" banner of the previous one.
- **Fix:** the note written for the support agent at a handoff is not shown in
  the chat.
- **New:** `triggerMessage(text, newSession: true)` sends a message in its own
  conversation.
- **New:** `SynkoraChatController(startWithNewChat: true)` opens on the start
  screen instead of the last conversation, which stays in the list of chats.
- **Assistant layout:** the user's message is a light grey bubble; follow-up
  questions are chips as wide as their text; the input is one pill with the
  send button inside, and a soft glow sits behind it while an answer is on its
  way; the chats drawer and its "New chat" button stay white under any host
  app theme.

## 1.18.0

The assistant layout gets the new Ask AI design.

- **Topics.** On a new chat the topics show as chips under the greeting, with
  a "+" that lists every topic and how many guides it has. Each topic can be
  kept as a chip or not; the choice is kept on the device. Topics marked
  `more` in the widget settings are only under the "+" until the user shows
  them. Picking a topic shows its questions and no longer starts a new chat.
  `SynkoraChatController.isTopicPinned`, `toggleTopic`.
- **Tables.** Tables in answers are cards: quiet headers, figures on the
  right, a second line after `<br>` (with initials for the first column),
  percentages as small bars, negative amounts in red, `statuses` as badges,
  and the row count underneath. Wide tables scroll sideways.
- **Messages you can edit.** When the agent wants to send a message (SMS,
  email), the text is shown above the confirm card and the user can change it,
  with a character counter. Confirm stays off while the text is empty or too
  long. The edited text is what gets sent.
  `ChangePlan.message`, `messageLimit`, `SynkoraChatController.editPlanMessage`.
- **Confirm card.** Steps show "In progress" and "Done"; the footer reads
  "Working: step x of n", then "Confirmed" or "Cancelled".
- **Recent chats.** History opens as a drawer from the left: a new chat
  button, chats grouped into Today and Earlier, the current one highlighted,
  and an × to delete a chat. `SynkoraChatController.deleteSession`.

## 1.17.3

- **Header buttons at the right edge.** In the assistant layout the new chat
  and close buttons sat in the middle of the header next to a short title;
  they now line up at the right edge.
- **History.** For a signed-in user, the assistant layout's header has a
  history button. It lists the user's past conversations (newest first, with
  their first question and when they were last active); picking one opens it.
  `SynkoraChatController.canListSessions`.
- A message sent after reopening a past conversation continues it, even when
  "new chat" was pressed earlier.

## 1.17.2

- **Steps stay with the answer.** In the assistant layout the steps no longer
  disappear when the answer starts: they stay above it while it streams and
  after it is done. Two or more fold into "{n} steps", which opens them again.
  `SynkoraChatController.stepsFor(messageId)`.
- **No classic flash while loading.** Until the widget's settings arrive, a
  plain loading screen is shown instead of the classic layout.
- **Expired visitor sessions recover.** When the server refuses a stored
  anonymous session (they last a day), the client drops it and sends the
  message once more as a new conversation, instead of failing with an error.
- Reply ids are unique even within the same millisecond.

## 1.17.1

- **Asking before a change.** When the widget's "Ask before making changes"
  setting is on, the agent shows what it is about to change on a card (title,
  steps, its confirm label and Cancel) and waits. Confirming continues the
  agent without a chat bubble; the card then shows progress and ticks each step
  to Done (or Failed) as it actually completes. `SynkoraChatController.planFor`,
  `confirmPlan` and `cancelPlan`, with `ChangePlan` and `PlanStep`.
- **Steps in the agent's words.** With "Show each step while working" on, each
  tool the agent uses shows as a step in its own words; a failed call shows as
  failed (`AgentStep.failed`).

## 1.17.0

- **Assistant layout.** A help-panel look, turned on per widget with the
  widget's `layout: "assistant"` setting (or `SynkoraChatWidget(layout:
  SynkoraChatLayout.assistant)`). It greets the user by first name, lists the
  agent's suggestion prompts under category chips, and answers with numbered
  steps, name chips and buttons: a link on its own line becomes an action button
  (tapping it calls `onLinkTap`), and a `#ask` link becomes a suggested question.
  The title, badge, greeting, subtitle, categories, accent colours and
  disclaimer come from the widget's settings. Widgets without the setting keep
  the classic layout.
- **What the agent is doing.** In the assistant layout, the agent's progress
  (knowledge search, tools) shows as a live list of steps until the answer
  starts. `SynkoraChatController.activity` exposes the steps as `AgentStep`s.
- **Links to your app's pages.** Pass `pages: [SitePage(path: '/fleets', title:
  'Fleets')]` (or call `controller.setPages`) with the pages the user can open.
  The agent links its answers to them, and only those links become buttons.
- `SuggestionPrompt.category`, and `WidgetTheme` fields for the assistant
  layout (`layout`, `assistantName`, `badge`, `greeting`, `subtitle`,
  `disclaimer`, `accentColors`, `categories`).

## 1.16.1

- **Fix: replies with a table were cut off on phones.** When a reply contained
  a table, the whole message was put in a sideways-scrolling box wider than the
  screen, so the text around the table ran past the bubble's edge and the
  table's right-hand columns were hidden with no sign they could be scrolled
  to. Now only the table scrolls sideways, with a visible scrollbar, and the
  text wraps inside the bubble as usual. Table columns take their natural width
  (long cells wrap at 220 px), so a small table no longer stretches or scrolls.

## 1.16.0

- **Languages.** `SynkoraChatWidget` now takes a `locale` (and optional
  `strings`). English and German are built in; with no `locale` it follows the
  host app's language, so a German app gets a German chat with no extra setup.
  The language also reaches the server: widget text (title, welcome message,
  placeholder, suggested prompts) is loaded in that language from the widget's
  new **Translations** settings, and the agent answers in it by default. Add
  another language, or reword a few strings, with `SynkoraChatStrings.custom`.
  Headless users get the same through `SynkoraChatController.setLocale`.
  The relative-time labels in the message bubbles and sessions list now follow
  the language (English `5min` in the sessions list is now `5 min`, as in
  the bubbles).
  The error messages shown inside the chat (no connection, sending too fast,
  something went wrong) are translated too.

  **Upgrading.** Nothing needs to change in your code, but note two things:
  - A host app whose language is German (and lists `de` in its `supportedLocales`)
    now gets a German chat automatically. To keep English, pass
    `locale: const Locale('en')`.
  - Widget text and agent replies in the chosen language need a Synkora server
    that includes this release; an older server ignores the language and keeps
    answering in English.

## 1.15.5

- **Security fix (critical): cross-user chat history leak.** The local
  message cache was keyed only by `widgetKey` — the org's static widget
  config, identical for every rider on a given app build — never by the
  person using it. On any device previously used by more than one identified
  user (shared/reused test devices, family devices, etc.), the next person to
  open the chat would instantly see the previous user's entire cached
  conversation, including trip GPS, charges, and refund details, layered
  underneath their own new messages (the server-side history fetch merges by
  message id rather than replacing).
  Fixed by scoping the on-device cache (`Messages` table, schema v2) by
  `(widgetKey, identityKey)` instead of `widgetKey` alone, and by having
  `updateIdentity()` detect an identity change and reload from scratch for
  the new identity instead of leaving the previous identity's already-loaded
  messages in memory. v1 cached rows (unscoped, and therefore untrustworthy)
  are dropped on upgrade — this is a pure cache the server always re-syncs,
  so nothing is lost beyond the instant-display cache warm-up.
  If you construct and own your own `SynkoraChatController` directly (rather
  than letting `SynkoraChatWidget` own it), make sure you call
  `updateIdentity()` — or rebuild with a fresh controller — every time the
  authenticated end user changes, including on logout.

## 1.15.4

- Fix: removed the duplicate error banner shown above the chat when a message
  fails to send. Every case it covered was already shown as an in-chat message
  bubble (the same error text, appended via _appendAssistantErrorMessage) --
  the banner and its "Retry" button were pure duplication. The separate
  full-screen connection-error state (shown when the widget can't load at
  all) is unaffected.

## 1.15.3

- Fix: chat send failures shown inside the live chat no longer mention Synkora,
  HTTP status codes, or any other backend/implementation detail — the widget is
  embedded inside a third-party app, and the person seeing a chat error is that
  app's end user, not the developer integrating the widget. `loadConfig()`
  (used by developers during integration/testing, not shown to end users)
  keeps its detailed diagnostic messages unchanged.

## 1.15.2

- Fix: `SynkoraChatWidget` now picks up updated `userHash`/`identityToken`/`user`/`userId`
  props on rebuild. Previously these were only ever read once, in `initState`, and silently
  ignored on every rebuild after — so an app that fetches its identity proof asynchronously
  and rebuilds the widget with the fresh value kept sending whatever (possibly null/stale)
  value was available at the widget's very first build, indefinitely. Fixed by adding
  `didUpdateWidget` change-detection and a new `SynkoraChatController.updateIdentity()`
  method (also usable directly if you construct/own your own controller).

## 1.15.1

- Fix: error messages from the API no longer collapse a 401 (invalid widget key) and a
  403 (valid key, but blocked by a domain/identity/rate-limit check) into the same
  "Synkora rejected this widget key" message. The real `detail` from the server is now
  surfaced when present, so 403s from misconfigured domains or missing identity proof
  no longer look like an invalid-key problem.

## 1.15.0

- Bottom tab navigation — Home and Chat tabs replace the dropdown menu
- Chat tab shows conversation history (sessions list)
- Session cards now display agent name and avatar
- Tapping a session opens the message view; back arrow returns to sessions list
- New chat button moved to AppBar inside the message view
- Removed duplicate close button from AppBar leading

## 1.14.0

- Full UI redesign — card-style chat bubbles, teal gradient home screen, adaptive AppBar foreground color
- `triggerMessage(String)` on `SynkoraChatController` — send messages programmatically from outside the widget
- Centralized `ChatTextStyles` with GlassdoorSans font family
- "Powered by" footer in input bar
- "Chat closed" read-only banner for ended sessions
- FAQ rows on home screen replacing suggestion chips
- Sessions list redesigned as flat cards

## 1.13.6

- New UI/UX improvements
- History tab refactored
- Session close/end support
- Optional email and full name entry

## 1.13.4

- New UI/UX improvements
- History tab refactored
- Session close/end support
- Optional email and full name entry

## 1.13.3

- Agent Lens support and UI improvements
- Voice widget integration
- Performance and stability improvements

## 1.0.0

- Initial release
- Drop-in `SynkoraChatWidget` for embedding Synkora AI agents in Flutter apps
- `SynkoraChatController` for headless / BYO-UI usage
- `SynkoraClient` — pure-Dart API client with SSE streaming support
- Local message cache via Drift (SQLite)
- Markdown rendering in assistant messages
- Suggestion chip prompts from server config
- Identity verification via HMAC user hash
- Conversation history loading
