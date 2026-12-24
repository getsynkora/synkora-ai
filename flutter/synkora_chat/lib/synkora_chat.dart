/// Synkora Chat Flutter SDK.
///
/// Drop-in usage:
/// ```dart
/// SynkoraChatWidget(
///   widgetKey: 'wk_xxx',
///   baseUrl: 'https://your-synkora.com',
/// )
/// ```
///
/// Headless usage:
/// ```dart
/// final controller = SynkoraChatController(
///   client: SynkoraClient(widgetKey: 'wk_xxx', baseUrl: '...'),
/// );
/// await controller.init();
/// ```
library synkora_chat;

export 'src/client/blocks.dart';
export 'src/client/models.dart';
export 'src/client/synkora_client.dart';
export 'src/controller/synkora_chat_controller.dart';
export 'src/l10n/synkora_chat_strings.dart';
export 'src/theme/chat_text_styles.dart';
export 'src/ui/attachment_picker.dart';
export 'src/ui/chat_home.dart';
export 'src/ui/suggestion_chips.dart';
export 'src/ui/synkora_chat_widget.dart';
export 'src/version.dart';
