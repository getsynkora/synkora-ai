import 'package:flutter/widgets.dart';
import 'package:image_picker/image_picker.dart';

import '../client/models.dart';

/// Where a picture for a message comes from.
enum SynkoraChatAttachmentSource { camera, library }

/// Lets the user pick one picture for a message; null when they pick none.
///
/// The chat has one of its own ([pickSynkoraChatImage]). Pass another to
/// `SynkoraChatWidget(pickAttachment: …)` to use your app's own camera or
/// gallery screen.
typedef SynkoraChatAttachmentPicker = Future<ChatAttachment?> Function(
    BuildContext context, SynkoraChatAttachmentSource source);

/// The chat's own picker: the phone's camera or photo library. The picture is
/// scaled down and saved as a JPEG before it is sent, so a photo of several
/// megabytes becomes a few hundred kilobytes.
Future<ChatAttachment?> pickSynkoraChatImage(
    BuildContext context, SynkoraChatAttachmentSource source) async {
  final picked = await ImagePicker().pickImage(
    source: source == SynkoraChatAttachmentSource.camera
        ? ImageSource.camera
        : ImageSource.gallery,
    maxWidth: 1600,
    maxHeight: 1600,
    imageQuality: 80,
  );
  if (picked == null) return null;
  final name = picked.name.toLowerCase();
  final mime = picked.mimeType ??
      (name.endsWith('.png')
          ? 'image/png'
          : name.endsWith('.webp')
              ? 'image/webp'
              : name.endsWith('.heic') || name.endsWith('.heif')
                  ? 'image/heic'
                  : 'image/jpeg');
  return ChatAttachment(
      name: picked.name, mimeType: mime, bytes: await picked.readAsBytes());
}
