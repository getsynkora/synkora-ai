import 'dart:convert';
import 'dart:typed_data';

import 'package:dio/dio.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synkora_mobile/src/config/app_environment.dart';
import 'package:synkora_mobile/src/services/auth_service.dart';

class _FakeHttpAdapter implements HttpClientAdapter {
  _FakeHttpAdapter(this.handler);

  final ResponseBody Function(RequestOptions options) handler;

  @override
  void close({bool force = false}) {}

  @override
  Future<ResponseBody> fetch(
    RequestOptions options,
    Stream<Uint8List>? requestStream,
    Future<void>? cancelFuture,
  ) async {
    return handler(options);
  }
}

ResponseBody _jsonResponse(Map<String, dynamic> data, {int statusCode = 200}) {
  return ResponseBody.fromString(
    jsonEncode(data),
    statusCode,
    headers: {
      Headers.contentTypeHeader: [Headers.jsonContentType],
    },
  );
}

Dio _dioWithAdapter(ResponseBody Function(RequestOptions options) handler) {
  final dio = Dio(BaseOptions(baseUrl: 'http://10.0.2.2:5001'));
  dio.httpClientAdapter = _FakeHttpAdapter(handler);
  return dio;
}

void main() {
  group('SynkoraAuthService.signInWithProvider', () {
    test('exchanges the callback code for tokens on success', () async {
      final dio = _dioWithAdapter((options) {
        expect(options.path, '/api/v1/auth/token-exchange');
        expect(options.method, 'POST');
        expect((options.data as Map)['code'], 'abc123');
        return _jsonResponse({
          'access_token': 'access-1',
          'refresh_token': 'refresh-1',
          'expires_in': 3600,
        });
      });

      final service = SynkoraAuthService(
        dio: dio,
        webAuthenticate: ({required url, required callbackUrlScheme}) async {
          expect(callbackUrlScheme, AppEnvironment.mobileOAuthRedirectScheme);
          expect(url, contains('/api/v1/auth/google/login'));
          return 'synkora://auth-callback?login=success&provider=google&exchange_code=abc123';
        },
      );

      final tokens = await service.signInWithProvider('google');

      expect(tokens.accessToken, 'access-1');
      expect(tokens.refreshToken, 'refresh-1');
    });

    test(
      'starts with an S256 challenge and redeems the code with its verifier',
      () async {
        String? challenge;
        Map<dynamic, dynamic>? exchangeBody;
        Uri? exchangeUri;
        final dio = _dioWithAdapter((options) {
          exchangeBody = options.data as Map;
          exchangeUri = options.uri;
          return _jsonResponse({
            'access_token': 'access-1',
            'refresh_token': 'refresh-1',
            'expires_in': 3600,
          });
        });
        final service = SynkoraAuthService(
          dio: dio,
          webAuthenticate: ({required url, required callbackUrlScheme}) async {
            final query = Uri.parse(url).queryParameters;
            expect(query['redirect_url'], 'synkora://auth-callback');
            expect(query['code_challenge_method'], 'S256');
            challenge = query['code_challenge'];
            // The verifier itself must never appear in the browser URL.
            expect(query.containsKey('code_verifier'), isFalse);
            return 'synkora://auth-callback?login=success&provider=google&exchange_code=abc123';
          },
        );

        await service.signInWithProvider('google');

        expect(challenge, matches(RegExp(r'^[A-Za-z0-9_-]{43}$')));
        final verifier = exchangeBody!['code_verifier'] as String;
        expect(verifier, matches(RegExp(r'^[A-Za-z0-9_-]{43}$')));
        expect(SynkoraAuthService.pkceChallengeFor(verifier), challenge);
        expect(exchangeBody!['code'], 'abc123');
        // Neither the code nor the verifier travels in the exchange URL.
        expect(exchangeUri!.query, isEmpty);
      },
    );

    test('uses a new verifier for every sign-in attempt', () async {
      final challenges = <String>[];
      final verifiers = <String>[];
      final dio = _dioWithAdapter((options) {
        verifiers.add((options.data as Map)['code_verifier'] as String);
        return _jsonResponse({
          'access_token': 'access-1',
          'refresh_token': 'refresh-1',
          'expires_in': 3600,
        });
      });
      final service = SynkoraAuthService(
        dio: dio,
        webAuthenticate: ({required url, required callbackUrlScheme}) async {
          challenges.add(Uri.parse(url).queryParameters['code_challenge']!);
          return 'synkora://auth-callback?login=success&provider=google&exchange_code=abc123';
        },
      );

      await service.signInWithProvider('google');
      await service.signInWithProvider('google');

      expect(challenges.toSet(), hasLength(2));
      expect(verifiers.toSet(), hasLength(2));
    });

    test('throws with the provider error message when login fails', () async {
      final dio = _dioWithAdapter((options) {
        fail('token-exchange should not be called when login failed');
      });
      final service = SynkoraAuthService(
        dio: dio,
        webAuthenticate: ({required url, required callbackUrlScheme}) async {
          return 'synkora://auth-callback?login=error&message=Sign-in%20failed';
        },
      );

      await expectLater(
        () => service.signInWithProvider('google'),
        throwsA(predicate((e) => e.toString().contains('Sign-in failed'))),
      );
    });

    test(
      'wraps browser/authentication failures in a friendly exception',
      () async {
        final dio = _dioWithAdapter((options) {
          fail(
            'token-exchange should not be called when the browser flow throws',
          );
        });
        final service = SynkoraAuthService(
          dio: dio,
          webAuthenticate: ({required url, required callbackUrlScheme}) async {
            throw Exception('user cancelled');
          },
        );

        await expectLater(
          () => service.signInWithProvider('google'),
          throwsException,
        );
      },
    );
  });

  group('PKCE helpers', () {
    test('challenge matches the RFC 7636 appendix B example', () {
      expect(
        SynkoraAuthService.pkceChallengeFor(
          'dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk',
        ),
        'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM',
      );
    });

    test('challenge is correct for inputs spanning more than one block', () {
      // base64url(sha256(...)) computed independently with Python's hashlib.
      expect(
        SynkoraAuthService.pkceChallengeFor('v' * 64),
        'w1TpKUdYE9hUAcNSeeSRFioHDxfUxuHho_JHAfZ_vDM',
      );
      expect(
        SynkoraAuthService.pkceChallengeFor('a' * 128),
        'aDbPE7rEAOkQUHHNavRwhN-srU5eMCyUv-0k4BOvtz4',
      );
      expect(
        SynkoraAuthService.pkceChallengeFor('abc'),
        'ungWv48Bz-pBQUDeXa4iI7ADYaOWF3qctBD_YfIAFa0',
      );
    });

    test('verifiers are 43 base64url characters and differ each time', () {
      final verifiers = {
        for (var i = 0; i < 50; i++) SynkoraAuthService.generatePkceVerifier(),
      };
      expect(verifiers, hasLength(50));
      for (final verifier in verifiers) {
        expect(verifier, matches(RegExp(r'^[A-Za-z0-9_-]{43}$')));
      }
    });
  });
}
