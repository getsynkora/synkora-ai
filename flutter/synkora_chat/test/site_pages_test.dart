import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_chat/synkora_chat.dart';

void main() {
  group('SitePage', () {
    test('accepts an in-app path with a title', () {
      expect(const SitePage(path: '/fleets', title: 'Fleets').isValid, isTrue);
      expect(const SitePage(path: '/settings/payment?tab=card', title: 'Payment').isValid, isTrue);
    });

    test('rejects other sites, bad paths and missing titles', () {
      expect(const SitePage(path: 'https://evil.example', title: 'X').isValid, isFalse);
      expect(const SitePage(path: '//evil.example', title: 'X').isValid, isFalse);
      expect(const SitePage(path: '/a b', title: 'X').isValid, isFalse);
      expect(const SitePage(path: '/x)[y](z', title: 'X').isValid, isFalse);
      expect(const SitePage(path: '/fleets', title: ' ').isValid, isFalse);
    });

    test('is sent as path, title and description', () {
      expect(
        const SitePage(path: '/fleets', title: 'Fleets', description: 'Locations').toJson(),
        {'path': '/fleets', 'title': 'Fleets', 'description': 'Locations'},
      );
    });
  });

  test('the controller keeps only valid pages, at most a hundred', () {
    final controller = SynkoraChatController(
      client: SynkoraClient(widgetKey: 'wk_test', baseUrl: 'https://api.test'),
    );
    controller.setPages([
      const SitePage(path: '/fleets', title: 'Fleets'),
      const SitePage(path: 'https://evil.example', title: 'Elsewhere'),
      for (var i = 0; i < 150; i++) SitePage(path: '/p$i', title: 'P$i'),
    ]);

    expect(controller.pages.first.path, '/fleets');
    expect(controller.pages.any((p) => p.path.startsWith('https')), isFalse);
    expect(controller.pages, hasLength(100));
  });
}
