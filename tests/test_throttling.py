"""Regression coverage for throttling/base.py::_DevBypassAnonThrottle (now keyed
on settings.THROTTLE_BYPASS, never DEBUG -- SEC-02) --
found uncovered during a security audit. security.md flags this as its
#0 priority item: every anti-abuse rate limit in the app (login,
register, donation-create, report-create, resend-verification,
password-reset-request) silently disables itself whenever settings.DEBUG
is True, *regardless of which settings module is active*. That behavior
had no test at all, so a refactor could break either half (the dev
bypass, or the production-mode throttle it's bypassing) with nothing to
catch it.
"""
from django.conf import settings
from django.core.cache import cache
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from apps.users.models import User


class LoginThrottleTest(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(email='throttle-test@example.com', password='wrong-is-fine')

    def _attempt(self):
        return self.client.post('/api/v1/auth/login/', {
            'email': 'throttle-test@example.com', 'password': 'definitely-wrong',
        }, format='json')

    @override_settings(THROTTLE_BYPASS=True)
    def test_bypass_true_never_throttles(self):
        # 15 > LoginThrottle's 10/15min limit -- none of these should 429
        # if THROTTLE_BYPASS is actually bypassing it as documented.
        for _ in range(15):
            response = self._attempt()
            self.assertNotEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @override_settings(THROTTLE_BYPASS=False)
    def test_bypass_false_throttles_after_ten_attempts(self):
        for _ in range(10):
            response = self._attempt()
            self.assertNotEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        response = self._attempt()
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @override_settings(DEBUG=True, THROTTLE_BYPASS=False)
    def test_debug_true_alone_does_not_disable_throttles(self):
        # SEC-02: DEBUG must have no effect on anti-abuse limits.
        for _ in range(10):
            self._attempt()
        self.assertEqual(self._attempt().status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_testing_settings_enable_the_bypass(self):
        self.assertTrue(settings.THROTTLE_BYPASS)


SECRET = 's3cret-' + 'x' * 40


@override_settings(THROTTLE_BYPASS=False, CLOUDFLARE_ORIGIN_SECRET=SECRET)
class ProxyAndEmailThrottleTest(APITestCase):
    def setUp(self):
        cache.clear()
        User.objects.create_user(email='victim@example.com', password='pw-irrelevant')

    def _attempt(self, email='victim@example.com', **extra):
        return self.client.post('/api/v1/auth/login/', {'email': email, 'password': 'wrong'},
                                format='json', **extra)

    def _cf(self, ip, verified=True):
        extra = {'HTTP_CF_CONNECTING_IP': ip}
        if verified:
            extra['HTTP_X_ORIGIN_VERIFY'] = SECRET
        return extra

    def test_forged_cf_header_without_the_secret_does_not_reset_the_ip_limit(self):
        # Everything without the secret is keyed on REMOTE_ADDR, whatever
        # CF-Connecting-IP / X-Forwarded-For claim.
        for i in range(10):
            self._attempt(email=f'u{i}@example.com', HTTP_X_FORWARDED_FOR=f'6.6.6.{i}', **self._cf(f'7.7.7.{i}', verified=False))
        response = self._attempt(email='another@example.com', **self._cf('8.8.8.8', verified=False))
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_verified_requests_are_throttled_per_real_client_ip(self):
        for i in range(10):
            self._attempt(email=f'u{i}@example.com', **self._cf('179.64.95.155'))
        blocked = self._attempt(email='another@example.com', **self._cf('179.64.95.155'))
        self.assertEqual(blocked.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        other = self._attempt(email='another@example.com', **self._cf('197.234.1.1'))
        self.assertNotEqual(other.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_per_email_limit_holds_across_ips(self):
        for i in range(10):
            self._attempt(**self._cf(f'198.51.100.{i}'))
        response = self._attempt(**self._cf('198.51.100.200'))
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_per_email_key_ignores_case_and_whitespace(self):
        for i in range(10):
            self._attempt(email=' Victim@Example.com ', **self._cf(f'198.51.100.{i}'))
        response = self._attempt(**self._cf('198.51.100.201'))
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_other_accounts_are_unaffected_by_one_accounts_limit(self):
        for i in range(10):
            self._attempt(**self._cf(f'198.51.100.{i}'))
        response = self._attempt(email='someone-else@example.com', **self._cf('198.51.100.202'))
        self.assertNotEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_missing_email_does_not_crash_the_throttle(self):
        response = self.client.post('/api/v1/auth/login/', {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


@override_settings(THROTTLE_BYPASS=False, THROTTLE_IP_LIMITS=False)
class IpLimitsOffTest(APITestCase):
    """THROTTLE_IP_LIMITS=False: IP-keyed throttles off, account-keyed ones on."""

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(email='acct@example.com', password='pw-irrelevant', email_verified=True)

    def _login(self, email):
        return self.client.post('/api/v1/auth/login/', {'email': email, 'password': 'wrong'}, format='json')

    def test_many_accounts_from_one_ip_are_not_throttled(self):
        for i in range(15):
            self.assertNotEqual(self._login(f'user{i}@example.com').status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_the_per_email_limit_still_applies(self):
        for _ in range(10):
            self.assertNotEqual(self._login('acct@example.com').status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(self._login('acct@example.com').status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_other_ip_throttles_are_off_for_anonymous_requests(self):
        # PasswordResetRequestThrottle is 5/hour per IP.
        for i in range(8):
            response = self.client.post('/api/v1/auth/password-reset/', {'email': f'x{i}@example.com'}, format='json')
            self.assertNotEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_per_user_throttles_still_apply_to_authenticated_requests(self):
        from throttling.base import StepUpRequestThrottle
        from unittest.mock import Mock
        request = Mock()
        request.user = self.user
        request.META = {'REMOTE_ADDR': '1.2.3.4'}
        throttle = StepUpRequestThrottle()
        self.assertFalse(throttle._skip_ip_limit(request))

    def test_the_default_is_on(self):
        with override_settings(THROTTLE_IP_LIMITS=True):
            for _ in range(10):
                self.client.post('/api/v1/auth/password-reset/', {'email': 'same@example.com'}, format='json')
            response = self.client.post('/api/v1/auth/password-reset/', {'email': 'same@example.com'}, format='json')
            self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)


class ThrottleCacheOutageTest(APITestCase):
    """A dead throttle cache must not 500 login (fail open, logged); step-up
    codes live in the separate 'shared' cache and must still fail closed."""

    class _DeadCache:
        def __getattr__(self, name):
            def boom(*a, **k):
                raise ConnectionError('redis down')
            return boom

    def setUp(self):
        User.objects.create_user(email='outage@example.com', password='right-pass-1', email_verified=True)

    @override_settings(THROTTLE_BYPASS=False)
    def test_login_still_works_and_the_outage_is_logged(self):
        from unittest.mock import patch
        with patch('rest_framework.throttling.SimpleRateThrottle.cache', self._DeadCache()):
            with self.assertLogs('throttling.base', level='ERROR') as logs:
                response = self.client.post('/api/v1/auth/login/', {
                    'email': 'outage@example.com', 'password': 'right-pass-1'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(any('Throttle cache unavailable' in m for m in logs.output))

    def test_step_up_still_fails_closed_when_the_shared_cache_is_down(self):
        from unittest.mock import patch
        from django.core.cache import caches
        from services import step_up_service
        with patch.object(step_up_service, '_cache', return_value=self._DeadCache()):
            with self.assertRaises(step_up_service.StepUpUnavailable):
                step_up_service.issue_code('payout:1')
        self.assertEqual(step_up_service.StepUpUnavailable.status_code, 503)


class ProductionSettingsTest(APITestCase):
    """settings.production must refuse to import with DEBUG on (SEC-02)."""

    def _import_production(self, **env):
        import os, subprocess, sys
        from pathlib import Path
        base = dict(os.environ)
        base.update({'DJANGO_SETTINGS_MODULE': 'settings.production', 'SECRET_KEY': 'x' * 50,
                     'CORS_ALLOWED_ORIGINS': 'https://example.com', 'ALLOWED_HOSTS': 'example.com',
                     'SUPABASE_VERIFICATION_BUCKET': 'private-bucket',
                     'REDIS_URL': 'redis://localhost:6379/0',
                     'CLOUDFLARE_ORIGIN_SECRET': 'p' * 40,
                     'DEBUG': 'False',  # explicit: a local .env may set DEBUG=True
                     **env})
        return subprocess.run(
            [sys.executable, '-c', 'import django; django.setup(); from django.conf import settings; '
             'print(settings.DEBUG, settings.THROTTLE_BYPASS, settings.CACHES["default"]["BACKEND"], '
             'len(settings.CLOUDFLARE_ORIGIN_SECRET))'],
            cwd=Path(__file__).resolve().parent.parent, env=base, capture_output=True, text=True)

    def test_refuses_to_start_with_debug_true(self):
        for value in ('True', 'true', '1', 'yes'):
            result = self._import_production(DEBUG=value)
            self.assertNotEqual(result.returncode, 0, value)
            self.assertIn('DEBUG must not be enabled in production', result.stderr)

    def test_refuses_to_start_without_redis_url(self):
        for value in ('', '   '):
            result = self._import_production(REDIS_URL=value)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('REDIS_URL must be set in production', result.stderr)

    def test_refuses_to_start_without_a_strong_origin_secret(self):
        for value in ('', '   ', 'short-secret'):
            result = self._import_production(CLOUDFLARE_ORIGIN_SECRET=value)
            self.assertNotEqual(result.returncode, 0, repr(value))
            self.assertIn('CLOUDFLARE_ORIGIN_SECRET must be set in production', result.stderr)

    def test_starts_with_debug_off_redis_and_the_origin_secret(self):
        result = self._import_production()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(),
                         'False False django.core.cache.backends.redis.RedisCache 40')
