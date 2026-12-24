import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter/material.dart';

import 'blocks.dart';

// ---------------------------------------------------------------------------
// Widget config (from GET /api/v1/widgets/config)
// ---------------------------------------------------------------------------

class SuggestionPrompt {
  final String title;
  final String description;
  final String icon;
  final String prompt;

  /// The [AssistantCategory.id] this prompt is listed under in the assistant
  /// layout. Empty: listed under every category.
  final String category;

  const SuggestionPrompt({
    required this.title,
    required this.description,
    required this.icon,
    required this.prompt,
    this.category = '',
  });

  factory SuggestionPrompt.fromJson(Map<String, dynamic> j) => SuggestionPrompt(
        title: j['title'] as String? ?? '',
        description: j['description'] as String? ?? '',
        icon: j['icon'] as String? ?? '',
        prompt: j['prompt'] as String? ?? '',
        category: j['category'] as String? ?? '',
      );
}

/// A kind of help in the assistant layout ("Set up", "Find", ...). Picking one
/// shows the suggestion prompts of that category.
class AssistantCategory {
  final String id;
  final String label;
  final String icon;

  /// Listed under the "+" only, until the user shows it as a chip.
  final bool more;

  const AssistantCategory(
      {required this.id,
      required this.label,
      this.icon = '',
      this.more = false});

  factory AssistantCategory.fromJson(Map<String, dynamic> j) =>
      AssistantCategory(
        id: j['id'] as String? ?? '',
        label: j['label'] as String? ?? '',
        icon: j['icon'] as String? ?? '',
        more: j['more'] == true,
      );
}

/// How the chat looks. [assistant] is the help-panel layout; [classic] the
/// original home/chat tabs.
enum SynkoraChatLayout { classic, assistant }

Color? _parseHex(String? hex) {
  if (hex == null || hex.isEmpty) return null;
  try {
    final cleaned = hex.replaceFirst('#', '');
    return Color(
        int.parse(cleaned.length == 6 ? 'FF$cleaned' : cleaned, radix: 16));
  } catch (_) {
    return null;
  }
}

class WidgetTheme {
  final Color primaryColor;
  final String welcomeMessage;
  final String placeholder;
  final String title;

  // Assistant layout (all optional)
  final SynkoraChatLayout layout;
  final String assistantName;
  final String badge;

  /// May contain `{name}`, filled with the user's first name.
  final String greeting;
  final String subtitle;
  final String disclaimer;

  /// Gradient stops for the assistant layout's accents. Empty: the default.
  final List<Color> accentColors;
  final List<AssistantCategory> categories;

  const WidgetTheme({
    required this.primaryColor,
    required this.welcomeMessage,
    required this.placeholder,
    required this.title,
    this.layout = SynkoraChatLayout.classic,
    this.assistantName = '',
    this.badge = '',
    this.greeting = '',
    this.subtitle = '',
    this.disclaimer = '',
    this.accentColors = const [],
    this.categories = const [],
  });

  factory WidgetTheme.fromJson(Map<String, dynamic> j) {
    return WidgetTheme(
      primaryColor:
          _parseHex(j['primary_color'] as String?) ?? const Color(0xFF79DFBC),
      welcomeMessage: j['welcome_message'] as String? ?? '',
      placeholder: j['placeholder'] as String? ?? 'Type a message...',
      title: j['title'] as String? ?? '',
      layout: j['layout'] == 'assistant'
          ? SynkoraChatLayout.assistant
          : SynkoraChatLayout.classic,
      assistantName: j['assistant_name'] as String? ?? '',
      badge: j['badge'] as String? ?? '',
      greeting: j['greeting'] as String? ?? '',
      subtitle: j['subtitle'] as String? ?? '',
      disclaimer: j['disclaimer'] as String? ?? '',
      accentColors: [
        for (final c in (j['accent_colors'] as List? ?? const []))
          if (_parseHex(c as String?) case final color?) color,
      ],
      categories: [
        for (final c in (j['categories'] as List? ?? const []))
          if (c is Map<String, dynamic>) AssistantCategory.fromJson(c),
      ],
    );
  }

  static WidgetTheme get defaults => const WidgetTheme(
        primaryColor: Color(0xFF79DFBC),
        welcomeMessage: '',
        placeholder: 'Type a message...',
        title: '',
      );
}

class PreChatFormConfig {
  final bool enabled;
  final bool showName;
  final bool showEmail;
  final bool showPhone;
  final bool skippable;

  const PreChatFormConfig({
    required this.enabled,
    required this.showName,
    required this.showEmail,
    required this.showPhone,
    required this.skippable,
  });

  factory PreChatFormConfig.fromJson(Map<String, dynamic> j) =>
      PreChatFormConfig(
        enabled: j['enabled'] as bool? ?? false,
        showName: j['show_name'] as bool? ?? true,
        showEmail: j['show_email'] as bool? ?? true,
        showPhone: j['show_phone'] as bool? ?? false,
        skippable: j['skippable'] as bool? ?? true,
      );

  static PreChatFormConfig get disabled => const PreChatFormConfig(
        enabled: false,
        showName: false,
        showEmail: false,
        showPhone: false,
        skippable: true,
      );
}

class WidgetConfig {
  final String widgetId;
  final String agentName;
  final String agentDescription;
  final String? agentAvatarUrl;
  final WidgetTheme theme;
  final List<SuggestionPrompt> suggestionPrompts;
  final PreChatFormConfig preChatForm;

  /// Whether the user may add pictures to a message, and the limits. The server
  /// says so; one that does not know about pictures leaves it off.
  final AttachmentRules attachments;

  const WidgetConfig({
    required this.widgetId,
    required this.agentName,
    required this.agentDescription,
    this.agentAvatarUrl,
    required this.theme,
    required this.suggestionPrompts,
    required this.preChatForm,
    this.attachments = const AttachmentRules(),
  });

  factory WidgetConfig.fromJson(Map<String, dynamic> j) {
    final prompts = (j['suggestion_prompts'] as List<dynamic>?)
            ?.map((e) => SuggestionPrompt.fromJson(e as Map<String, dynamic>))
            .toList() ??
        [];
    final themeJson = j['theme'] as Map<String, dynamic>? ?? {};
    final preChatJson = j['pre_chat_form'] as Map<String, dynamic>? ?? {};
    return WidgetConfig(
      widgetId: j['widget_id'] as String? ?? '',
      agentName: j['agent_name'] as String? ?? 'AI Assistant',
      agentDescription: j['agent_description'] as String? ?? '',
      agentAvatarUrl: j['agent_avatar'] as String?,
      theme: WidgetTheme.fromJson(themeJson),
      suggestionPrompts: prompts,
      preChatForm: PreChatFormConfig.fromJson(preChatJson),
      attachments: AttachmentRules.fromJson(j['attachments']),
    );
  }
}

/// What the server accepts as pictures on a message.
class AttachmentRules {
  final bool enabled;

  /// Largest picture, in bytes, after the device has scaled it down.
  final int maxBytes;

  /// Most pictures on one message.
  final int maxCount;

  const AttachmentRules({
    this.enabled = false,
    this.maxBytes = 4 * 1024 * 1024,
    this.maxCount = 4,
  });

  factory AttachmentRules.fromJson(Object? j) {
    if (j is! Map) return const AttachmentRules();
    final bytes = (j['max_bytes'] as num?)?.toInt();
    final count = (j['max_count'] as num?)?.toInt();
    return AttachmentRules(
      enabled: j['enabled'] == true,
      maxBytes: bytes != null && bytes > 0 ? bytes : 4 * 1024 * 1024,
      maxCount: count != null && count > 0 ? count : 4,
    );
  }
}

/// A picture on a message.
class ChatAttachment {
  final String name;

  /// For example `image/jpeg`.
  final String mimeType;

  /// The picture itself: on the device that sent it, until the app restarts.
  final Uint8List? bytes;

  /// Where the server serves it, for a message loaded from history.
  final String? url;

  const ChatAttachment({
    required this.name,
    required this.mimeType,
    this.bytes,
    this.url,
  });

  /// Null for anything that is not a picture this chat can show.
  static ChatAttachment? fromJson(Object? j) {
    if (j is! Map) return null;
    final url = j['url'];
    final mime = j['mime_type'];
    if (url is! String || !url.startsWith('https://')) return null;
    if (mime is! String || !mime.startsWith('image/')) return null;
    final name = j['name'];
    return ChatAttachment(
        name: name is String ? name : '', mimeType: mime, url: url);
  }

  /// As sent with a message.
  Map<String, dynamic> toJson() => {
        'name': name,
        'mime_type': mimeType,
        'data': base64Encode(bytes ?? const <int>[]),
      };
}

class WidgetChatHistory {
  final String? conversationId;
  final List<ChatMessage> messages;

  const WidgetChatHistory({
    required this.conversationId,
    required this.messages,
  });
}

// ---------------------------------------------------------------------------
// Chat message
// ---------------------------------------------------------------------------

enum MessageRole { user, assistant, operator }

class ChatMessage {
  final String id;
  final MessageRole role;
  final String content;
  final DateTime timestamp;
  final bool isStreaming;

  /// The id the server saved this message under; null until it is known (a
  /// message that was only written on this device has none). An answer can be
  /// rated once it has one.
  final String? serverId;

  /// The user's own rating of this answer: 1 (thumbs up), -1 (thumbs down) or
  /// null.
  final int? rating;

  /// Pictures the user added to this message.
  final List<ChatAttachment> attachments;

  /// The rich parts the server saved with this answer (cards, a map, a
  /// progress list…); see [ChatBlock]. Those of an answer that is arriving
  /// are with the controller: `SynkoraChatController.blocksFor`.
  final List<ChatBlock> blocks;

  const ChatMessage({
    required this.id,
    required this.role,
    required this.content,
    required this.timestamp,
    this.isStreaming = false,
    this.serverId,
    this.rating,
    this.attachments = const [],
    this.blocks = const [],
  });

  bool get isOperator => role == MessageRole.operator;

  ChatMessage copyWith(
          {String? content, bool? isStreaming, String? serverId, int? rating}) =>
      ChatMessage(
        id: id,
        role: role,
        content: content ?? this.content,
        timestamp: timestamp,
        isStreaming: isStreaming ?? this.isStreaming,
        serverId: serverId ?? this.serverId,
        rating: rating ?? this.rating,
        attachments: attachments,
        blocks: blocks,
      );
}

// ---------------------------------------------------------------------------
// SSE events (from POST /api/v1/widgets/chat stream)
// ---------------------------------------------------------------------------

sealed class SseEvent {}

/// Where a link to a page goes in the app's navigator: the name of a route and
/// what to hand it. See [SitePage.route].
class SiteRoute {
  final String name;
  final Object? arguments;

  const SiteRoute(this.name, {this.arguments});
}

/// A page of the host app the user can open. The assistant layout's answers
/// link to these, and only links to these paths become buttons.
class SitePage {
  final String path;
  final String title;
  final String description;

  /// Where a link to this page goes when the chat opens pages itself (no
  /// `onLinkTap` on the widget). It gets the ids named in [path], for example
  /// `{'id': '2f6c…'}` for `/trips/{id}`.
  ///
  /// Leave null when the app has a route named like the link's path; that
  /// route then opens, with the ids as its arguments (none for a plain page).
  final SiteRoute Function(Map<String, String> ids)? route;

  const SitePage({
    required this.path,
    required this.title,
    this.description = '',
    this.route,
  });

  static final _path = RegExp(r'^/(?!/)[^\s<>()\[\]`]{0,199}$');

  // A page of one record names the record's id as a whole path segment:
  // /trips/{id}
  static final _placeholder = RegExp(r'^\{[a-z][a-z0-9_]{0,30}\}$');
  static final _recordId = RegExp(r'^[A-Za-z0-9_-]{1,64}$');
  static final _otherLink = RegExp(r'^(https?://|mailto:|tel:)', caseSensitive: false);

  /// Whether [path] is an in-app path like `/fleets`.
  static bool isInAppPath(String path) =>
      path.startsWith('/') && !path.startsWith('//');

  /// Whether a link in an answer may be handed to the host app: an in-app
  /// path, or a web, mail or phone link. Anything else (`javascript:`,
  /// `intent:`, `file:` and so on) is never passed on.
  static bool isOpenableLink(String href) =>
      (isInAppPath(href) && !href.contains(r'\')) || _otherLink.hasMatch(href);

  /// Whether the in-app link [href] (query and fragment aside) is one of
  /// [paths]. A path with a part in braces, such as `/trips/{id}`, is the
  /// page of one record and matches any id in that place.
  static bool pathIsKnown(Iterable<String> paths, String href) {
    final path = _pathOf(href);
    return paths.any((known) => _idsIn(known, path) != null);
  }

  /// The page of [pages] the in-app link [href] leads to, or null.
  static SitePage? find(Iterable<SitePage> pages, String href) {
    final path = _pathOf(href);
    for (final page in pages) {
      if (_idsIn(page.path, path) != null) return page;
    }
    return null;
  }

  /// The route a link [href] to this page opens: what [route] says, or the
  /// route named like the link's path with the ids as arguments.
  SiteRoute routeFor(String href) {
    final linked = _pathOf(href);
    final ids = _idsIn(path, linked) ?? const <String, String>{};
    final own = route;
    if (own != null) return own(ids);
    return SiteRoute(linked, arguments: ids.isEmpty ? null : ids);
  }

  static String _pathOf(String href) => href.split(RegExp(r'[?#]')).first;

  // The ids [path] carries where [known] names them in braces; empty for a
  // plain page, null when [path] is not [known].
  static Map<String, String>? _idsIn(String known, String path) {
    if (known == path) return const {};
    if (!known.contains('{')) return null;
    final want = known.split('/');
    final parts = path.split('/');
    if (want.length != parts.length) return null;
    final ids = <String, String>{};
    for (var i = 0; i < want.length; i++) {
      if (_placeholder.hasMatch(want[i])) {
        if (!_recordId.hasMatch(parts[i])) return null;
        ids[want[i].substring(1, want[i].length - 1)] = parts[i];
      } else if (want[i] != parts[i]) {
        return null;
      }
    }
    return ids;
  }

  bool get _bracesArePlaceholders {
    final cut = path.indexOf('?');
    if (cut >= 0 && path.substring(cut).contains('{')) return false;
    return (cut >= 0 ? path.substring(0, cut) : path).split('/').every((part) =>
        (!part.contains('{') && !part.contains('}')) ||
        _placeholder.hasMatch(part));
  }

  bool get isValid =>
      _path.hasMatch(path) && _bracesArePlaceholders && title.trim().isNotEmpty;

  Map<String, dynamic> toJson() =>
      {'path': path, 'title': title, 'description': description};
}

/// One thing the agent did while working on a reply, e.g. "Searching
/// knowledge bases…". [key] is the tool name for a tool step.
class AgentStep {
  final String label;
  final String? key;
  final bool done;
  final bool failed;

  const AgentStep(
      {required this.label, this.key, this.done = false, this.failed = false});

  AgentStep finished({bool failed = false}) =>
      AgentStep(label: label, key: key, done: true, failed: failed);
}

enum PlanStepState { pending, running, done, failed }

enum ChangePlanStatus { proposed, confirmed, cancelled }

/// One change in a [ChangePlan], as the agent wrote it.
class PlanStep {
  final String text;
  final PlanStepState state;

  const PlanStep(this.text, {this.state = PlanStepState.pending});

  PlanStep copyWith(PlanStepState state) => PlanStep(text, state: state);
}

/// What the agent wants to change, shown for the user to confirm or cancel
/// before anything happens (the assistant layout's confirmation card).
class ChangePlan {
  final String title;
  final List<PlanStep> steps;
  final String confirmLabel;
  final ChangePlanStatus status;

  /// When the change sends a message (SMS, email): its text, which the user
  /// can edit until they confirm. Empty otherwise.
  final String message;

  /// The longest [message] may be, in characters (0: no limit).
  final int messageLimit;

  /// The agent drafted a message for this change (even if the user has since
  /// cleared it).
  bool get drafted => _drafted ?? message.isNotEmpty;
  final bool? _drafted;

  /// The run that carried out a confirmed plan is over.
  final bool finished;

  const ChangePlan({
    required this.title,
    required this.steps,
    required this.confirmLabel,
    this.status = ChangePlanStatus.proposed,
    this.message = '',
    this.messageLimit = 0,
    this.finished = false,
  }) : _drafted = null;

  const ChangePlan._copy({
    required this.title,
    required this.steps,
    required this.confirmLabel,
    required this.status,
    required this.message,
    required this.messageLimit,
    required this.finished,
    required bool drafted,
  }) : _drafted = drafted;

  /// Share of the steps that are finished, 0 to 1.
  double get progress => steps.isEmpty
      ? 0
      : steps
              .where((s) =>
                  s.state == PlanStepState.done ||
                  s.state == PlanStepState.failed)
              .length /
          steps.length;

  ChangePlan copyWith(
          {List<PlanStep>? steps,
          ChangePlanStatus? status,
          String? message,
          bool? finished}) =>
      ChangePlan._copy(
        title: title,
        steps: steps ?? this.steps,
        confirmLabel: confirmLabel,
        status: status ?? this.status,
        message: message ?? this.message,
        messageLimit: messageLimit,
        finished: finished ?? this.finished,
        drafted: drafted,
      );
}

class ConfirmationRequiredEvent extends SseEvent {
  final ChangePlan plan;
  ConfirmationRequiredEvent(this.plan);
}

/// Rich parts for the answer that is arriving. More than one may come during
/// an answer: see [ChatBlock.merge].
class BlocksEvent extends SseEvent {
  final List<ChatBlock> blocks;
  BlocksEvent(this.blocks);
}

class TextChunkEvent extends SseEvent {
  final String content;
  TextChunkEvent(this.content);
}

class ToolStatusEvent extends SseEvent {
  final String toolName;
  final String status;
  final String description;
  final int? durationMs;
  ToolStatusEvent({
    required this.toolName,
    required this.status,
    required this.description,
    this.durationMs,
  });
}

class DoneEvent extends SseEvent {
  final String? conversationId;

  /// The id the server saved the answer under, when it sent one.
  final String? messageId;
  DoneEvent(this.conversationId, {this.messageId});
}

class ErrorEvent extends SseEvent {
  final String message;
  ErrorEvent(this.message);
}

class ApprovalRequiredEvent extends SseEvent {
  final String approvalId;
  final String toolName;
  final Map<String, dynamic> toolArgs;
  final String? expiresAt;
  final String message;
  ApprovalRequiredEvent({
    required this.approvalId,
    required this.toolName,
    required this.toolArgs,
    this.expiresAt,
    required this.message,
  });
}

class HandoffInitiatedEvent extends SseEvent {
  final String summary;
  HandoffInitiatedEvent(this.summary);
}

class HandoffResolvedEvent extends SseEvent {}

class OperatorMessageEvent extends SseEvent {
  final String content;
  final String messageId;
  OperatorMessageEvent({required this.content, required this.messageId});
}

class StatusEvent extends SseEvent {
  final String content;
  StatusEvent(this.content);
}

// ---------------------------------------------------------------------------
// Widget user context (for identity verification / conversation continuity)
// ---------------------------------------------------------------------------

class WidgetUser {
  final String id;
  final String? name;
  final String? email;
  final String? phone;
  final String? orgId;

  const WidgetUser(
      {required this.id, this.name, this.email, this.phone, this.orgId});

  Map<String, dynamic> toJson() => {
        'id': id,
        if (name != null) 'name': name,
        if (email != null) 'email': email,
        if (phone != null) 'phone': phone,
        if (orgId != null) 'org_id': orgId,
      };
}

// ---------------------------------------------------------------------------
// Widget session (from GET /api/v1/widgets/sessions)
// ---------------------------------------------------------------------------

class WidgetSession {
  final String id;
  final String? firstMessage;
  final DateTime lastActivityAt;
  final String status; // "active" | "closed"
  final DateTime createdAt;

  /// The latest thing said in it, and whether the user said it; null when the
  /// server does not send it.
  final String? lastMessage;
  final bool lastMessageByUser;

  /// When it was closed, when that is known.
  final DateTime? closedAt;

  const WidgetSession({
    required this.id,
    this.firstMessage,
    required this.lastActivityAt,
    required this.status,
    required this.createdAt,
    this.lastMessage,
    this.lastMessageByUser = false,
    this.closedAt,
  });

  /// This conversation, closed now.
  WidgetSession closed() => WidgetSession(
        id: id,
        firstMessage: firstMessage,
        lastActivityAt: lastActivityAt,
        status: 'closed',
        createdAt: createdAt,
        lastMessage: lastMessage,
        lastMessageByUser: lastMessageByUser,
        closedAt: DateTime.now(),
      );

  bool get isActive => status == 'active';

  factory WidgetSession.fromJson(Map<String, dynamic> j) {
    return WidgetSession(
      id: j['id'] as String,
      firstMessage: j['first_message'] as String?,
      lastActivityAt:
          DateTime.tryParse(j['last_activity_at'] as String? ?? '') ??
              DateTime.now(),
      status: j['status'] as String? ?? 'active',
      createdAt:
          DateTime.tryParse(j['created_at'] as String? ?? '') ?? DateTime.now(),
      lastMessage: j['last_message'] as String?,
      lastMessageByUser:
          (j['last_message_role'] as String?)?.toUpperCase() == 'USER',
      closedAt: DateTime.tryParse(j['closed_at'] as String? ?? ''),
    );
  }
}
