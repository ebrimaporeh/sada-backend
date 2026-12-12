"""Cookie-auth Stage 1 (docs/security-audit.md section 5): the flag-gated
HttpOnly cookies, CSRF-enforcing cookie authentication, /auth/csrf/, cookie
refresh and logout. Bearer behaviour and the flag-off behaviour are covered
alongside so a regression in either shows up here."""
from django.conf import settings
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken

from apps.users.models import User

ACCESS = '__Host-dl_access'
REFRESH = '__Secure-dl_refresh'
CREDS = {'email': 'cookie@example.com', 'password': 'StrongPass@1'}


class CookieTestBase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email=CREDS['email'], password=CREDS['password'], email_verified=True)
        # Real CSRF enforcement, like a browser (the test client skips it by default).
        self.client = APIClient(enforce_csrf_checks=True)

    def login(self, client=None):
        client = client or self.client
        return client.post(reverse('auth-login'), CREDS)

    def csrf(self, client=None):
        client = client or self.client
        return client.get(reverse('auth-csrf')).data['data']['csrfToken']


@override_settings(AUTH_COOKIES_ENABLED=True)
class CookieAttributeTests(CookieTestBase):
    def assert_cookie_attrs(self, response, *, expected_path_access='/'):
        access, refresh = response.cookies[ACCESS], response.cookies[REFRESH]
        for c in (access, refresh):
            self.assertTrue(c['httponly'])
            self.assertTrue(c['secure'])
            self.assertEqual(c['samesite'], 'Lax')
            self.assertEqual(c['domain'], '')  # host-only
        self.assertEqual(access['path'], '/')
        self.assertEqual(refresh['path'], '/api/v1/auth/')
        self.assertEqual(int(access['max-age']), int(settings.SIMPLE_JWT['ACCESS_TOKEN_LIFETIME'].total_seconds()))
        self.assertEqual(int(refresh['max-age']), int(settings.SIMPLE_JWT['REFRESH_TOKEN_LIFETIME'].total_seconds()))

    def test_login_sets_cookies_and_returns_no_body_tokens(self):
        response = self.login()
        self.assertEqual(response.status_code, 200)
        self.assert_cookie_attrs(response)
        self.assertNotIn('tokens', response.data['data'])
        self.assertNotIn(response.cookies[REFRESH].value, response.content.decode())

    def test_google_login_sets_cookies(self):
        from unittest.mock import patch
        info = {'email': 'g@example.com', 'email_verified': True, 'sub': 'gid-1', 'given_name': 'G', 'family_name': 'U'}
        with patch('apps.authentication.views.verify_google_token', return_value=info):
            response = self.client.post(reverse('auth-google'), {'id_token': 'x'})
        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        self.assert_cookie_attrs(response)
        self.assertNotIn('tokens', response.data['data'])

    def test_password_change_replaces_cookies(self):
        self.login()
        token = self.csrf()
        response = self.client.post(reverse('auth-change-password'), {
            'old_password': CREDS['password'], 'new_password': 'NewStrong@2', 'new_password_confirm': 'NewStrong@2',
        }, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        self.assert_cookie_attrs(response)
        self.assertNotIn('tokens', response.data['data'])
        # The old refresh cookie was revoked; the new one must work.
        self.assertEqual(self.client.post(reverse('auth-token-refresh')).status_code, 200)

    @override_settings(AUTH_COOKIES_ENABLED=False)
    def test_flag_off_sets_no_cookies(self):
        response = self.login()
        self.assertEqual(response.status_code, 200)
        self.assertIn('access', response.data['data']['tokens'])
        self.assertNotIn(ACCESS, response.cookies)
        self.assertNotIn(REFRESH, response.cookies)


@override_settings(AUTH_COOKIES_ENABLED=True)
class CookieAuthenticationTests(CookieTestBase):
    def setUp(self):
        super().setUp()
        self.login()
        self.url = reverse('auth-change-password')  # authenticated POST; bad body -> 400 if auth + CSRF pass
        self.body = {'old_password': 'wrong', 'new_password': 'NewStrong@2', 'new_password_confirm': 'NewStrong@2'}

    def test_get_with_cookie_needs_no_csrf(self):
        response = self.client.get(reverse('user-me'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['email'] if 'data' in response.data else response.data['email'], CREDS['email'])

    def test_post_with_cookie_without_csrf_is_403(self):
        self.assertEqual(self.client.post(self.url, self.body).status_code, status.HTTP_403_FORBIDDEN)

    def test_post_with_cookie_and_wrong_csrf_is_403(self):
        self.csrf()
        self.assertEqual(self.client.post(self.url, self.body, HTTP_X_CSRFTOKEN='nope').status_code, 403)

    def test_post_with_cookie_and_valid_csrf_passes(self):
        token = self.csrf()
        response = self.client.post(self.url, self.body, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)  # authenticated; wrong old password

    def test_untrusted_origin_is_403_even_with_valid_token(self):
        token = self.csrf()
        response = self.client.post(self.url, self.body, HTTP_X_CSRFTOKEN=token, HTTP_ORIGIN='https://evil.example')
        self.assertEqual(response.status_code, 403)

    def test_trusted_origin_passes(self):
        token = self.csrf()
        response = self.client.post(self.url, self.body, HTTP_X_CSRFTOKEN=token, HTTP_ORIGIN='https://dolelma.org')
        self.assertEqual(response.status_code, 400)

    def test_bearer_post_needs_no_csrf_and_ignores_cookies(self):
        bearer = APIClient(enforce_csrf_checks=True)
        access = str(RefreshToken.for_user(self.user).access_token)
        response = bearer.post(self.url, self.body, HTTP_AUTHORIZATION=f'Bearer {access}')
        self.assertEqual(response.status_code, 400)

    def test_invalid_bearer_is_401_not_rescued_by_cookie(self):
        response = self.client.get(reverse('user-me'), HTTP_AUTHORIZATION='Bearer garbage')
        self.assertEqual(response.status_code, 401)

    def test_garbage_access_cookie_is_unauthenticated(self):
        client = APIClient(enforce_csrf_checks=True)
        client.cookies[ACCESS] = 'garbage'
        self.assertEqual(client.get(reverse('user-me')).status_code, 401)

    def test_inactive_user_cookie_is_unauthenticated(self):
        self.user.is_active = False
        self.user.save()
        self.assertEqual(self.client.get(reverse('user-me')).status_code, 401)

    def test_anonymous_public_post_never_demands_csrf(self):
        # Login is AllowAny and unauthenticated: no cookie, no CSRF token.
        anon = APIClient(enforce_csrf_checks=True)
        self.assertEqual(anon.post(reverse('auth-login'), CREDS).status_code, 200)

    def test_garbage_cookie_does_not_break_public_post(self):
        client = APIClient(enforce_csrf_checks=True)
        client.cookies[ACCESS] = 'garbage'
        self.assertEqual(client.post(reverse('auth-login'), CREDS).status_code, 200)

    @override_settings(AUTH_COOKIES_ENABLED=False)
    def test_flag_off_ignores_access_cookie(self):
        self.assertEqual(self.client.get(reverse('user-me')).status_code, 401)


class CsrfEndpointTests(CookieTestBase):
    def test_returns_token_in_body_and_sets_cookie(self):
        response = self.client.get(reverse('auth-csrf'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['data']['csrfToken'])
        self.assertIn('csrftoken', response.cookies)
        self.assertEqual(response['Cache-Control'], 'no-store')


@override_settings(AUTH_COOKIES_ENABLED=True)
class CookieRefreshTests(CookieTestBase):
    def test_cookie_refresh_rotates_sets_cookies_and_returns_no_tokens(self):
        login = self.login()
        old_refresh = login.cookies[REFRESH].value
        response = self.client.post(reverse('auth-token-refresh'))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('access', response.data)
        self.assertNotIn('refresh', response.data)
        self.assertNotIn('tokens', response.data)
        self.assertNotIn(old_refresh, response.content.decode())
        self.assertNotEqual(response.cookies[REFRESH].value, old_refresh)
        self.assertTrue(response.cookies[ACCESS].value)
        self.assertEqual(response.cookies[REFRESH]['path'], '/api/v1/auth/')
        self.assertTrue(response.cookies[REFRESH]['httponly'])
        # The old token was blacklisted by rotation.
        self.assertTrue(BlacklistedToken.objects.filter(token__token=old_refresh).exists())
        replay = APIClient()
        self.assertEqual(replay.post(reverse('auth-token-refresh'), {'refresh': old_refresh}).status_code, 401)

    def test_cookie_refresh_needs_no_authorization_header(self):
        self.login()
        self.assertEqual(self.client.post(reverse('auth-token-refresh')).status_code, 200)

    def test_body_refresh_token_is_ignored_in_cookie_mode(self):
        refresh = str(RefreshToken.for_user(self.user))
        response = APIClient().post(reverse('auth-token-refresh'), {'refresh': refresh})
        self.assertEqual(response.status_code, 401)
        self.assertNotIn('access', response.data)

    def test_invalid_cookie_refresh_is_401_and_clears_cookies(self):
        client = APIClient()
        client.cookies[REFRESH] = 'garbage'
        response = client.post(reverse('auth-token-refresh'))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.cookies[REFRESH]['max-age'], 0)

    def test_inactive_user_cannot_refresh(self):
        self.login()
        self.user.is_active = False
        self.user.save()
        self.assertEqual(self.client.post(reverse('auth-token-refresh')).status_code, 401)

    @override_settings(AUTH_COOKIES_ENABLED=False)
    def test_flag_off_refresh_ignores_cookie_and_matches_old_behaviour(self):
        client = APIClient()
        client.cookies[REFRESH] = str(RefreshToken.for_user(self.user))
        self.assertEqual(client.post(reverse('auth-token-refresh')).status_code, 400)  # body token required
        refresh = str(RefreshToken.for_user(self.user))
        response = client.post(reverse('auth-token-refresh'), {'refresh': refresh})
        self.assertEqual(response.status_code, 200)
        self.assertIn('refresh', response.data)
        self.assertNotIn(REFRESH, response.cookies)


@override_settings(AUTH_COOKIES_ENABLED=True)
class CookieLogoutTests(CookieTestBase):
    def assert_cleared(self, response):
        for name, path in ((ACCESS, '/'), (REFRESH, '/api/v1/auth/')):
            self.assertEqual(response.cookies[name]['max-age'], 0)
            self.assertEqual(response.cookies[name]['path'], path)
            self.assertEqual(response.cookies[name].value, '')

    def test_logout_from_cookie_blacklists_and_clears(self):
        login = self.login()
        refresh = login.cookies[REFRESH].value
        response = self.client.post(reverse('auth-logout'), HTTP_X_CSRFTOKEN=self.csrf())
        self.assertEqual(response.status_code, 200)
        self.assert_cleared(response)
        self.assertTrue(BlacklistedToken.objects.filter(token__token=refresh).exists())
        self.assertEqual(APIClient().post(reverse('auth-token-refresh'), {'refresh': refresh}).status_code, 401)

    def test_logout_without_csrf_is_403_and_keeps_session(self):
        login = self.login()
        refresh = login.cookies[REFRESH].value
        self.assertEqual(self.client.post(reverse('auth-logout')).status_code, 403)
        self.assertFalse(BlacklistedToken.objects.filter(token__token=refresh).exists())

    def test_logout_from_body_with_bearer_blacklists_and_clears(self):
        login = self.login()
        tokens = {'access': login.cookies[ACCESS].value, 'refresh': login.cookies[REFRESH].value}
        bearer = APIClient(enforce_csrf_checks=True)
        response = bearer.post(
            reverse('auth-logout'), {'refresh': tokens['refresh']}, HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
        )
        self.assertEqual(response.status_code, 200)
        self.assert_cleared(response)
        self.assertTrue(BlacklistedToken.objects.filter(token__token=tokens['refresh']).exists())

    def test_logout_with_no_token_anywhere_is_400_but_clears_cookies(self):
        login = self.login()
        tokens = {'access': login.cookies[ACCESS].value, 'refresh': login.cookies[REFRESH].value}
        bearer = APIClient(enforce_csrf_checks=True)
        response = bearer.post(reverse('auth-logout'), HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
        self.assertEqual(response.status_code, 400)
        self.assert_cleared(response)

    @override_settings(AUTH_COOKIES_ENABLED=False)
    def test_flag_off_logout_behaves_as_before(self):
        tokens = self.login().data['data']['tokens']
        bearer = APIClient()
        auth = {'HTTP_AUTHORIZATION': f"Bearer {tokens['access']}"}
        self.assertEqual(bearer.post(reverse('auth-logout'), **auth).status_code, 400)
        client = APIClient()
        client.cookies[REFRESH] = tokens['refresh']  # ignored when the flag is off
        self.assertEqual(client.post(reverse('auth-logout'), **auth).status_code, 400)
        response = bearer.post(reverse('auth-logout'), {'refresh': tokens['refresh']}, **auth)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(ACCESS, response.cookies)


class SettingsTests(APITestCase):
    def test_defaults(self):
        self.assertIs(settings.AUTH_COOKIES_ENABLED, False)
        self.assertTrue(settings.CORS_ALLOW_CREDENTIALS)
        self.assertIn('https://dolelma.org', settings.CSRF_TRUSTED_ORIGINS)
        self.assertIn('x-csrftoken', settings.CORS_ALLOW_HEADERS)
