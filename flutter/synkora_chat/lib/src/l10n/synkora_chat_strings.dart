import 'package:flutter/widgets.dart';

part 'synkora_chat_strings_more.dart';

/// Every piece of fixed text the chat shows, for one language.
///
/// English, German, Czech, Greek, Spanish, French, Croatian, Italian, Dutch,
/// Russian, Swedish and Ukrainian are built in. Pick one with
/// `SynkoraChatWidget(locale: Locale('de'))`, or leave `locale` empty to follow
/// the host app's language. Text that comes from the widget configuration on the
/// server (title, welcome message, suggested prompts) is translated there instead.
///
/// To change a few words, or add a language, build your own table. Anything you
/// leave out falls back to English:
///
/// ```dart
/// SynkoraChatWidget(
///   locale: const Locale('fr'),
///   strings: SynkoraChatStrings.custom('fr', {
///     'cancel': 'Annuler',
///     'message_placeholder': 'Écrivez un message…',
///   }),
/// )
/// ```
class SynkoraChatStrings {
  const SynkoraChatStrings._(this.languageCode, this._table);

  /// A table for [languageCode] with your own text in [overrides]; keys you do not
  /// set come from [base] (English unless you pass another table).
  factory SynkoraChatStrings.custom(
    String languageCode,
    Map<String, String> overrides, {
    SynkoraChatStrings? base,
  }) {
    return SynkoraChatStrings._(languageCode, {
      ...(base ?? en)._table,
      ...overrides,
    });
  }

  /// ISO 639-1 code of this table, e.g. `de`.
  final String languageCode;
  final Map<String, String> _table;

  static const List<String> supportedLanguageCodes = [
    'en', 'de', 'cs', 'el', 'es', 'fr', 'hr', 'it', 'nl', 'ru', 'sv', 'uk', //
  ];

  /// The built-in table for [locale]'s language, or English if there is none.
  static SynkoraChatStrings forLocale(Locale locale) =>
      _builtIn[locale.languageCode.toLowerCase()] ?? en;

  /// The strings of the nearest [SynkoraChatStringsScope] (English outside one).
  static SynkoraChatStrings of(BuildContext context) =>
      context
          .dependOnInheritedWidgetOfExactType<SynkoraChatStringsScope>()
          ?.strings ??
      en;

  /// Keys every built-in table defines (used by tests to keep languages in sync).
  Iterable<String> get keys => _table.keys;

  /// The raw text for [key] with its `{placeholders}` unfilled, or null if this
  /// table does not define it.
  String? template(String key) => _table[key];

  String _t(String key, [Map<String, String> args = const {}]) {
    var text = _table[key] ?? en._table[key] ?? key;
    args.forEach((name, value) => text = text.replaceAll('{$name}', value));
    return text;
  }

  // Header and navigation
  String get newChat => _t('new_chat');
  String get navHome => _t('nav_home');
  String get navChat => _t('nav_chat');
  String get headerBeforeWeStart => _t('before_we_start');
  String get headerConnectedToSupport => _t('connected_to_support');
  String get headerWaitingForApproval => _t('waiting_for_approval');
  String get headerOnline => _t('online');
  String get headerReadyToChat => _t('ready_to_chat');
  String get headerYourConversations => _t('your_conversations');
  String get headerWelcome => _t('welcome');
  String get defaultAgentName => _t('default_agent_name');

  // Home screen
  String get greetingFallback => _t('greeting_fallback');
  String get subGreetingFallback => _t('sub_greeting_fallback');
  String get startNewConversation => _t('start_new_conversation');
  String get replyTime => _t('reply_time');
  String get recentMessage => _t('recent_message');
  String get conversation => _t('conversation');
  String get faqs => _t('faqs');

  // Sessions
  String get noPreviousSessions => _t('no_previous_sessions');
  String get startNewChatToBegin => _t('start_new_chat_to_begin');
  String get sessionActive => _t('session_active');
  String get sessionClosed => _t('session_closed');
  String get endSession => _t('end_session');

  // Clear-chat dialog
  String get cancel => _t('cancel');
  String get clear => _t('clear');

  // Pre-chat form
  String get preChatIntro => _t('pre_chat_intro');
  String get nameLabel => _t('name_label');
  String get nameHint => _t('name_hint');
  String get emailLabel => _t('email_label');
  String get emailHint => _t('email_hint');
  String get phoneLabel => _t('phone_label');
  String get startChatting => _t('start_chatting');
  String get skip => _t('skip');

  // Conversation
  String get messagePlaceholder => _t('message_placeholder');
  String get askMeAnything => _t('ask_me_anything');
  String get askMeAnythingBody => _t('ask_me_anything_body');
  String get browseSuggestions => _t('browse_suggestions');
  String get chatClosed => _t('chat_closed');
  String get conversationReadOnly => _t('conversation_read_only');
  String get handoffBanner => _t('handoff_banner');
  String get supportSessionEnded => _t('support_session_ended');
  String get you => _t('you');
  String get support => _t('support');
  String poweredBy(String name) => _t('powered_by', {'name': name});

  // Tool approval
  String get approvalRequired => _t('approval_required');
  String approvalBody(String tool) => _t('approval_body', {'tool': tool});
  String toolLabel(String tool) => _t('tool_label', {'tool': tool});
  String expiresLabel(String when) => _t('expires_label', {'when': when});
  String get approve => _t('approve');
  String get reject => _t('reject');

  // Errors shown inside the chat
  String get errorConnection => _t('error_connection');
  String get errorTooFast => _t('error_too_fast');
  String get errorGeneric => _t('error_generic');

  // Connection errors
  String get connectionIssue => _t('connection_issue');
  String expectedUrl(String url) => _t('expected_url', {'url': url});
  String get retryConnection => _t('retry_connection');

  // Relative times
  String get now => _t('now');
  String minutesAgo(int minutes) => _t('minutes', {'n': '$minutes'});
  String hoursAgo(int hours) => _t('hours', {'n': '$hours'});
  String daysAgo(int days) => _t('days', {'n': '$days'});
  String weeksAgo(int weeks) => _t('weeks', {'n': '$weeks'});

  // Assistant layout
  String assistantGreeting(String? name) => name == null || name.isEmpty
      ? _t('assistant_greeting')
      : _t('assistant_greeting_named', {'name': name});
  String get assistantSubtitle => _t('assistant_subtitle');
  String get assistantName => _t('assistant_name');
  String get close => _t('close');
  String get send => _t('send');
  String get assistantCancel => _t('assistant_cancel');
  String get assistantConfirmed => _t('assistant_confirmed');
  String get assistantCancelled => _t('assistant_cancelled');
  String get assistantStepDone => _t('assistant_step_done');
  String assistantSteps(int count) => _t('assistant_steps', {'n': '$count'});
  String get assistantStepFailed => _t('assistant_step_failed');
  String get assistantTopics => _t('assistant_topics');
  String get assistantMoreTopics => _t('assistant_more_topics');
  String get assistantShowAsChip => _t('assistant_show_as_chip');
  String assistantPinTopic(String label) =>
      _t('assistant_pin_topic', {'label': label});
  String assistantGuides(int count) => count == 1
      ? _t('assistant_guide')
      : _t('assistant_guides', {'n': '$count'});
  String assistantRows(int count) =>
      count == 1 ? _t('assistant_row') : _t('assistant_rows', {'n': '$count'});
  // Rich answers: the step a progress list is at ("3 of 4"), also read out for
  // the card a carousel shows, and the switch that unfolds a finished list.
  String blockStepOf(int step, int total) =>
      _t('block_step_of', {'n': '$step', 'total': '$total'});
  String get blockDetails => _t('block_details');
  String get blockHideDetails => _t('block_hide_details');
  String get assistantRateAnswer => _t('assistant_rate_answer');
  String get assistantRateUp => _t('assistant_rate_up');
  String get assistantRatedUp => _t('assistant_rated_up');
  String get assistantRatedDown => _t('assistant_rated_down');
  String get assistantRateDown => _t('assistant_rate_down');
  String get surveyTitle => _t('survey_title');
  String get surveyQuestion => _t('survey_question');
  String get surveyVeryUnhappy => _t('survey_very_unhappy');
  String get surveyVeryHappy => _t('survey_very_happy');
  String get surveyNotNow => _t('survey_not_now');
  String homeWelcome(String name) => name.isEmpty
      ? _t('home_welcome')
      : _t('home_welcome_named', {'name': name});
  String get homeTitle => _t('home_title');
  String get homeSearch => _t('home_search');
  String get returnToChat => _t('return_to_chat');
  String get returnDragToClose => _t('return_drag_to_close');
  String get returnReleaseToClose => _t('return_release_to_close');
  String get returnClosed => _t('return_closed');
  String get returnUndo => _t('return_undo');
  String get homeTabHome => _t('home_tab_home');
  String get homeTabMessages => _t('home_tab_messages');
  String get assistantRole => _t('assistant_role');
  String get statusTyping => _t('status_typing');
  String get statusRepliesInstantly => _t('status_replies_instantly');
  String get statusWorking => _t('status_working');
  String get endChat => _t('end_chat');
  String get moreOptions => _t('more_options');
  String get chatEnded => _t('chat_ended');
  String get messagesActive => _t('messages_active');
  String get messagesResolved => _t('messages_resolved');
  String get messagesViewAllResolved => _t('messages_view_all_resolved');
  String get timeNow => _t('time_now');
  String timeMinutes(int n) => _t('time_minutes', {'n': '$n'});
  String timeHours(int n) => _t('time_hours', {'n': '$n'});
  String get timeYesterday => _t('time_yesterday');
  String get attachPicture => _t('attach_picture');
  String get attachTakePhoto => _t('attach_take_photo');
  String get attachChoosePhoto => _t('attach_choose_photo');
  String get attachRemove => _t('attach_remove');
  String get attachPhoto => _t('attach_photo');
  String get attachSending => _t('attach_sending');
  String get attachDelivered => _t('attach_delivered');
  String get attachTooLarge => _t('attach_too_large');
  String attachTooMany(int n) => _t('attach_too_many', {'n': '$n'});
  String get attachFailed => _t('attach_failed');
  String homeAsk(String text) => _t('home_ask', {'text': text});
  String get assistantMessage => _t('assistant_message');
  String get assistantDraftHint => _t('assistant_draft_hint');
  String get assistantDraftSent => _t('assistant_draft_sent');
  String get assistantStepRunning => _t('assistant_step_running');
  String assistantWorking(int step, int total) =>
      _t('assistant_working', {'n': '$step', 'total': '$total'});
  String get assistantRecentChats => _t('assistant_recent_chats');
  String get assistantToday => _t('assistant_today');
  String get assistantEarlier => _t('assistant_earlier');
  String get assistantNoChats => _t('assistant_no_chats');
  String assistantDeleteChat(String title) =>
      _t('assistant_delete_chat', {'title': title});

  static final SynkoraChatStrings en = SynkoraChatStrings._('en', {
    'new_chat': 'New chat',
    'nav_home': 'Home',
    'nav_chat': 'Chat',
    'before_we_start': 'Before we start',
    'connected_to_support': 'Connected to support',
    'waiting_for_approval': 'Waiting for approval',
    'online': 'Online',
    'ready_to_chat': 'Ready to chat',
    'your_conversations': 'Your conversations',
    'welcome': 'Welcome',
    'default_agent_name': 'Assistant',
    'greeting_fallback': 'Hello there',
    'sub_greeting_fallback': 'How can we help?',
    'start_new_conversation': 'Start new conversation',
    'reply_time': 'Typically reply within few moments',
    'recent_message': 'Recent message',
    'conversation': 'Conversation',
    'faqs': 'FAQs',
    'no_previous_sessions': 'No previous sessions',
    'start_new_chat_to_begin': 'Start a new chat to begin',
    'session_active': 'Active',
    'session_closed': 'Closed',
    'end_session': 'End',
    'cancel': 'Cancel',
    'clear': 'Clear',
    'pre_chat_intro':
        'Share a bit about yourself so we can help you better. All fields are optional.',
    'name_label': 'Name',
    'name_hint': 'Your name',
    'email_label': 'Email',
    'email_hint': 'you@example.com',
    'phone_label': 'Phone',
    'start_chatting': 'Start chatting',
    'skip': 'Skip',
    'message_placeholder': 'Type a message...',
    'ask_me_anything': 'Ask me anything',
    'ask_me_anything_body':
        'Type a message below or go back to browse suggested prompts.',
    'browse_suggestions': 'Browse suggestions',
    'chat_closed': 'Chat closed',
    'conversation_read_only': 'The conversation is read only',
    'handoff_banner': 'Connected to support — the agent is paused',
    'support_session_ended': 'Support session ended',
    'you': 'You',
    'support': 'Support',
    'powered_by': 'Powered by {name}',
    'approval_required': 'Approval required',
    'approval_body': 'The agent wants to run "{tool}" and needs your approval.',
    'tool_label': 'Tool: {tool}',
    'expires_label': 'Expires: {when}',
    'approve': 'Approve',
    'reject': 'Reject',
    'error_connection':
        "I'm having trouble connecting right now. Please check your connection and try again.",
    'error_too_fast':
        "You're sending messages a little too fast. Please wait a moment and try again.",
    'error_generic': 'Something went wrong. Please try again.',
    'connection_issue': 'Connection issue',
    'expected_url': 'Expected: {url}',
    'retry_connection': 'Retry connection',
    'now': 'Now',
    'minutes': '{n} min',
    'hours': '{n}hr',
    'days': '{n}d',
    'weeks': '{n}w',
    'assistant_greeting': 'How can I help?',
    'assistant_greeting_named': 'Hi {name}, how can I help?',
    'assistant_subtitle':
        'Ask how to do something and I will walk you through it.',
    'assistant_name': 'Ask AI',
    'close': 'Close',
    'send': 'Send',
    'assistant_cancel': 'Cancel',
    'assistant_confirmed': 'Confirmed',
    'assistant_cancelled': 'Cancelled',
    'assistant_step_done': 'Done',
    'assistant_steps': '{n} steps',
    'assistant_step_failed': 'Failed',
    'assistant_topics': 'Topics',
    'assistant_more_topics': 'More topics',
    'assistant_show_as_chip': 'Show as chip',
    'assistant_pin_topic': 'Show {label} as a chip',
    'assistant_guides': '{n} guides',
    'assistant_guide': '1 guide',
    'assistant_rows': '{n} rows',
    'assistant_row': '1 row',
    'block_step_of': '{n} of {total}',
    'block_details': 'Details',
    'block_hide_details': 'Hide details',
    'assistant_rate_answer': 'Rate this answer',
    'assistant_rate_up': 'Helpful',
    'assistant_rated_up': 'Thanks, glad that helped!',
    'assistant_rated_down': 'Thanks for telling us. We\'ll use it to improve.',
    'assistant_rate_down': 'Not helpful',
    'survey_title': 'Thank you',
    'survey_question': 'How satisfied are you with the support you received?',
    'survey_very_unhappy': 'Very unhappy',
    'survey_very_happy': 'Very happy',
    'survey_not_now': 'Not now',
    'home_welcome': 'Welcome 👋',
    'home_welcome_named': 'Welcome back, {name} 👋',
    'home_title': 'How can I help you today?',
    'home_search': 'Search for help',
    'return_to_chat': 'Back to the chat',
    'return_drag_to_close': 'Drag here to close',
    'return_release_to_close': 'Release to close',
    'return_closed': 'AI assistant closed',
    'return_undo': 'Undo',
    'home_tab_home': 'Home',
    'home_tab_messages': 'Messages',
    'assistant_role': 'AI assistant',
    'status_typing': 'Typing…',
    'status_replies_instantly': 'Replies instantly',
    'status_working': 'Analyzing data sources…',
    'end_chat': 'End chat',
    'more_options': 'More options',
    'chat_ended': 'Chat ended',
    'messages_active': 'Active',
    'messages_resolved': 'Resolved',
    'messages_view_all_resolved': 'View all resolved',
    'time_now': 'Now',
    'time_minutes': '{n}m',
    'time_hours': '{n}h',
    'time_yesterday': 'Yesterday',
    'attach_picture': 'Add a picture',
    'attach_take_photo': 'Take photo',
    'attach_choose_photo': 'Choose from library',
    'attach_remove': 'Remove picture',
    'attach_photo': 'Photo',
    'attach_sending': 'Sending…',
    'attach_delivered': 'Delivered',
    'attach_too_large': 'That picture is too large.',
    'attach_too_many': 'You can add up to {n} pictures.',
    'attach_failed': 'Could not add the picture.',
    'home_ask': 'Ask "{text}"',
    'assistant_message': 'Message',
    'assistant_draft_hint': 'Change the text here before you send it.',
    'assistant_draft_sent': 'Sent as written above.',
    'assistant_step_running': 'In progress',
    'assistant_working': 'Working: step {n} of {total}',
    'assistant_recent_chats': 'Recent chats',
    'assistant_today': 'Today',
    'assistant_earlier': 'Earlier',
    'assistant_no_chats':
        'No chats yet. Ask something and it will be kept here.',
    'assistant_delete_chat': 'Delete chat: {title}',
  });

  /// German, formal address ("Sie").
  static final SynkoraChatStrings de = SynkoraChatStrings._('de', {
    'new_chat': 'Neuer Chat',
    'nav_home': 'Start',
    'nav_chat': 'Chat',
    'before_we_start': 'Bevor wir starten',
    'connected_to_support': 'Mit dem Support verbunden',
    'waiting_for_approval': 'Warten auf Freigabe',
    'online': 'Online',
    'ready_to_chat': 'Bereit zum Chatten',
    'your_conversations': 'Ihre Unterhaltungen',
    'welcome': 'Willkommen',
    'default_agent_name': 'Assistent',
    'greeting_fallback': 'Hallo!',
    'sub_greeting_fallback': 'Wie können wir helfen?',
    'start_new_conversation': 'Neue Unterhaltung starten',
    'reply_time': 'Antwortet in der Regel innerhalb weniger Augenblicke',
    'recent_message': 'Letzte Nachricht',
    'conversation': 'Unterhaltung',
    'faqs': 'Häufige Fragen',
    'no_previous_sessions': 'Noch keine Unterhaltungen',
    'start_new_chat_to_begin': 'Starten Sie einen neuen Chat, um zu beginnen',
    'session_active': 'Aktiv',
    'session_closed': 'Geschlossen',
    'end_session': 'Beenden',
    'cancel': 'Abbrechen',
    'clear': 'Leeren',
    'pre_chat_intro':
        'Erzählen Sie uns ein wenig über sich, damit wir Ihnen besser helfen können. Alle Angaben sind freiwillig.',
    'name_label': 'Name',
    'name_hint': 'Ihr Name',
    'email_label': 'E-Mail',
    'email_hint': 'sie@beispiel.de',
    'phone_label': 'Telefon',
    'start_chatting': 'Chat starten',
    'skip': 'Überspringen',
    'message_placeholder': 'Nachricht eingeben …',
    'ask_me_anything': 'Fragen Sie mich alles',
    'ask_me_anything_body':
        'Geben Sie unten eine Nachricht ein oder gehen Sie zurück, um Vorschläge anzusehen.',
    'browse_suggestions': 'Vorschläge ansehen',
    'chat_closed': 'Chat geschlossen',
    'conversation_read_only': 'Diese Unterhaltung ist schreibgeschützt',
    'handoff_banner': 'Mit dem Support verbunden – der Agent ist pausiert',
    'support_session_ended': 'Support-Sitzung beendet',
    'you': 'Sie',
    'support': 'Support',
    'powered_by': 'Bereitgestellt von {name}',
    'approval_required': 'Freigabe erforderlich',
    'approval_body':
        'Der Agent möchte „{tool}“ ausführen und benötigt Ihre Freigabe.',
    'tool_label': 'Tool: {tool}',
    'expires_label': 'Läuft ab: {when}',
    'approve': 'Freigeben',
    'reject': 'Ablehnen',
    'error_connection':
        'Die Verbindung klappt gerade nicht. Bitte prüfen Sie Ihre Verbindung und versuchen Sie es erneut.',
    'error_too_fast':
        'Sie senden Nachrichten etwas zu schnell. Bitte warten Sie einen Moment und versuchen Sie es erneut.',
    'error_generic': 'Etwas ist schiefgelaufen. Bitte versuchen Sie es erneut.',
    'connection_issue': 'Verbindungsproblem',
    'expected_url': 'Erwartet: {url}',
    'retry_connection': 'Verbindung erneut versuchen',
    'now': 'Jetzt',
    'minutes': '{n} Min.',
    'hours': '{n} Std.',
    'days': '{n} T.',
    'weeks': '{n} Wo.',
    'assistant_greeting': 'Wie kann ich helfen?',
    'assistant_greeting_named': 'Hallo {name}, wie kann ich helfen?',
    'assistant_subtitle':
        'Fragen Sie, wie etwas geht, und ich führe Sie Schritt für Schritt hindurch.',
    'assistant_name': 'KI fragen',
    'close': 'Schließen',
    'send': 'Senden',
    'assistant_cancel': 'Abbrechen',
    'assistant_confirmed': 'Bestätigt',
    'assistant_cancelled': 'Abgebrochen',
    'assistant_step_done': 'Erledigt',
    'assistant_steps': '{n} Schritte',
    'assistant_step_failed': 'Fehlgeschlagen',
    'assistant_topics': 'Themen',
    'assistant_more_topics': 'Weitere Themen',
    'assistant_show_as_chip': 'Als Chip zeigen',
    'assistant_pin_topic': '{label} als Chip zeigen',
    'assistant_guides': '{n} Anleitungen',
    'assistant_guide': '1 Anleitung',
    'assistant_rows': '{n} Zeilen',
    'assistant_row': '1 Zeile',
    'block_step_of': '{n} von {total}',
    'block_details': 'Details',
    'block_hide_details': 'Details ausblenden',
    'assistant_rate_answer': 'Antwort bewerten',
    'assistant_rate_up': 'Hilfreich',
    'assistant_rated_up': 'Danke, schön, dass es geholfen hat!',
    'assistant_rated_down':
        'Danke für den Hinweis. Wir nutzen ihn, um besser zu werden.',
    'assistant_rate_down': 'Nicht hilfreich',
    'survey_title': 'Vielen Dank',
    'survey_question':
        'Wie zufrieden sind Sie mit der Hilfe, die Sie erhalten haben?',
    'survey_very_unhappy': 'Sehr unzufrieden',
    'survey_very_happy': 'Sehr zufrieden',
    'survey_not_now': 'Nicht jetzt',
    'home_welcome': 'Willkommen 👋',
    'home_welcome_named': 'Willkommen zurück, {name} 👋',
    'home_title': 'Wie kann ich Ihnen heute helfen?',
    'home_search': 'Hilfe durchsuchen',
    'return_to_chat': 'Zurück zum Chat',
    'return_drag_to_close': 'Zum Schließen hierher ziehen',
    'return_release_to_close': 'Zum Schließen loslassen',
    'return_closed': 'KI-Assistent geschlossen',
    'return_undo': 'Rückgängig',
    'home_tab_home': 'Start',
    'home_tab_messages': 'Nachrichten',
    'assistant_role': 'KI-Assistent',
    'status_typing': 'Schreibt…',
    'status_replies_instantly': 'Antwortet sofort',
    'status_working': 'Datenquellen werden analysiert…',
    'end_chat': 'Chat beenden',
    'more_options': 'Weitere Optionen',
    'chat_ended': 'Chat beendet',
    'messages_active': 'Aktiv',
    'messages_resolved': 'Erledigt',
    'messages_view_all_resolved': 'Alle erledigten anzeigen',
    'time_now': 'Jetzt',
    'time_minutes': '{n} Min.',
    'time_hours': '{n} Std.',
    'time_yesterday': 'Gestern',
    'attach_picture': 'Bild hinzufügen',
    'attach_take_photo': 'Foto aufnehmen',
    'attach_choose_photo': 'Aus Mediathek wählen',
    'attach_remove': 'Bild entfernen',
    'attach_photo': 'Foto',
    'attach_sending': 'Wird gesendet…',
    'attach_delivered': 'Zugestellt',
    'attach_too_large': 'Dieses Bild ist zu groß.',
    'attach_too_many': 'Du kannst bis zu {n} Bilder hinzufügen.',
    'attach_failed': 'Das Bild konnte nicht hinzugefügt werden.',
    'home_ask': '„{text}“ fragen',
    'assistant_message': 'Nachricht',
    'assistant_draft_hint': 'Ändern Sie den Text hier, bevor Sie ihn senden.',
    'assistant_draft_sent': 'So gesendet, wie oben geschrieben.',
    'assistant_step_running': 'In Arbeit',
    'assistant_working': 'In Arbeit: Schritt {n} von {total}',
    'assistant_recent_chats': 'Letzte Chats',
    'assistant_today': 'Heute',
    'assistant_earlier': 'Früher',
    'assistant_no_chats':
        'Noch keine Chats. Stellen Sie eine Frage, sie wird hier gespeichert.',
    'assistant_delete_chat': 'Chat löschen: {title}',
  });

  static final Map<String, SynkoraChatStrings> _builtIn = {
    'en': en,
    'de': de,
    for (final more in _moreLanguages.entries)
      more.key: SynkoraChatStrings._(more.key, more.value),
  };
}

/// Makes [strings] the text of every chat widget below it.
class SynkoraChatStringsScope extends InheritedWidget {
  const SynkoraChatStringsScope({
    super.key,
    required this.strings,
    required super.child,
  });

  final SynkoraChatStrings strings;

  @override
  bool updateShouldNotify(SynkoraChatStringsScope oldWidget) =>
      oldWidget.strings != strings;
}
