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

  group('a page of one record', () {
    test('is valid only with a whole-segment placeholder', () {
      expect(const SitePage(path: '/trips/{id}', title: 'Trip').isValid, isTrue);
      expect(const SitePage(path: '/riders/{id}/profile', title: 'Rider').isValid, isTrue);
      expect(const SitePage(path: '/trips/{id}x', title: 'X').isValid, isFalse);
      expect(const SitePage(path: '/trips/{ID}', title: 'X').isValid, isFalse);
      expect(const SitePage(path: '/trips?search={id}', title: 'X').isValid, isFalse);
    });

    test('matches an id in that place and nothing else', () {
      const paths = ['/trips', '/trips/{id}', '/riders/{id}/profile'];
      for (final href in [
        '/trips',
        '/trips?search=1',
        '/trips/40afd2bd-1c2d-4e5f-8a9b-0123456789ab',
        '/trips/1443#top',
        '/riders/abc/profile',
      ]) {
        expect(SitePage.pathIsKnown(paths, href), isTrue, reason: href);
      }
      for (final href in [
        '/trips/a/b',
        '/trips/..',
        '/trips/%2e%2e',
        '/trips/a%2Fb',
        '/trips/',
        '/riders/abc',
        '/riders/abc/trips',
        '/users/abc',
        '/trips/${'a' * 65}',
      ]) {
        expect(SitePage.pathIsKnown(paths, href), isFalse, reason: href);
      }
    });
  });

  test('only in-app, web, mail and phone links are handed to the host app', () {
    for (final href in ['/trips', '/trips/1?x=1', 'https://example.com', 'HTTP://example.com', 'mailto:a@b.c', 'tel:+123']) {
      expect(SitePage.isOpenableLink(href), isTrue, reason: href);
    }
    for (final href in [
      'javascript:alert(1)',
      'JaVaScRiPt:alert(1)',
      ' javascript:alert(1)',
      'data:text/html,x',
      'intent://x#Intent;end',
      'file:///etc/passwd',
      '//evil.example',
      r'/\evil.example',
      'otoride://wallet',
      '#section',
      '',
    ]) {
      expect(SitePage.isOpenableLink(href), isFalse, reason: href);
    }
  });
}
