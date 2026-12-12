from django.core import mail
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from apps.users.models import User
from services.auth_service import EMAIL_VERIFICATION_SALT


class RegisterViewTest(APITestCase):
    def setUp(self):
        self.url = reverse('auth-register')
        self.valid_data = {
            'email': 'test@example.com',
            'password': 'StrongPass@1',
            'password_confirm': 'StrongPass@1',
            'first_name': 'Test',
            'last_name': 'User',
            'terms_accepted': True,
        }

    def test_register_success(self):
        response = self.client.post(self.url, self.valid_data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(response.data['success'])
        self.assertNotIn('tokens', response.data['data'])
        self.assertTrue(User.objects.filter(email='test@example.com').exists())

    def test_register_does_not_auto_verify_or_allow_login(self):
        self.client.post(self.url, self.valid_data)
        user = User.objects.get(email='test@example.com')
        self.assertFalse(user.email_verified)
        response = self.client.post(reverse('auth-login'), {
            'email': 'test@example.com',
            'password': 'StrongPass@1',
        })
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_register_records_terms_acceptance(self):
        from apps.users.models import TermsAcceptance
        response = self.client.post(self.url, self.valid_data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = User.objects.get(email='test@example.com')
        self.assertTrue(TermsAcceptance.objects.filter(user=user).exists())

    def test_register_without_accepting_terms_fails(self):
        data = {**self.valid_data, 'terms_accepted': False}
        response = self.client.post(self.url, data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(User.objects.filter(email='test@example.com').exists())

    def test_register_duplicate_email(self):
        User.objects.create_user(email='test@example.com', password='pass')
        response = self.client.post(self.url, self.valid_data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(response.data['success'])

    def test_register_password_mismatch(self):
        data = {**self.valid_data, 'password_confirm': 'WrongPass@1'}
        response = self.client.post(self.url, data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class LoginViewTest(APITestCase):
    def setUp(self):
        self.url = reverse('auth-login')
        self.user = User.objects.create_user(
            email='login@example.com',
            password='StrongPass@1',
            email_verified=True,
        )

    def test_login_success(self):
        response = self.client.post(self.url, {
            'email': 'login@example.com',
            'password': 'StrongPass@1',
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data['success'])
        self.assertIn('access', response.data['data']['tokens'])

    def test_login_wrong_password(self):
        response = self.client.post(self.url, {
            'email': 'login@example.com',
            'password': 'WrongPass@1',
        })
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(response.data['success'])

    def test_login_blocked_when_email_unverified(self):
        User.objects.create_user(
            email='unverified@example.com',
            password='StrongPass@1',
            email_verified=False,
        )
        response = self.client.post(self.url, {
            'email': 'unverified@example.com',
            'password': 'StrongPass@1',
        })
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(response.data['success'])


class LogoutViewTest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='logout@example.com', password='StrongPass@1', email_verified=True)
        self.refresh = RefreshToken.for_user(self.user)
        self.client.force_authenticate(user=self.user)

    def test_logout_blacklists_the_refresh_token(self):
        response = self.client.post(reverse('auth-logout'), {'refresh': str(self.refresh)})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data['success'])
        outstanding = OutstandingToken.objects.get(jti=self.refresh['jti'])
        self.assertTrue(BlacklistedToken.objects.filter(token=outstanding).exists())

    def test_logout_without_a_refresh_token_is_a_400(self):
        response = self.client.post(reverse('auth-logout'), {})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(response.data['success'])

    def test_logout_with_an_already_blacklisted_token_does_not_error(self):
        # Blacklisting is idempotent -- a double-click or retry on the
        # client shouldn't turn into a 500.
        self.client.post(reverse('auth-logout'), {'refresh': str(self.refresh)})
        response = self.client.post(reverse('auth-logout'), {'refresh': str(self.refresh)})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_logout_requires_auth(self):
        self.client.force_authenticate(user=None)
        response = self.client.post(reverse('auth-logout'), {'refresh': str(self.refresh)})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class RefreshTokenTest(APITestCase):
    """SimpleJWT must refuse to mint new tokens for a deactivated account
    (SEC-10/SEC-28: checked after the 5.x upgrade)."""

    def setUp(self):
        self.user = User.objects.create_user(email='refresh@example.com', password='StrongPass@1', email_verified=True)
        self.refresh = str(RefreshToken.for_user(self.user))

    def test_refresh_works_for_an_active_user(self):
        response = self.client.post(reverse('auth-token-refresh'), {'refresh': self.refresh})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('access', response.data)

    def test_refresh_fails_for_an_inactive_user(self):
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])
        response = self.client.post(reverse('auth-token-refresh'), {'refresh': self.refresh})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertNotIn('access', response.data)

    def test_refresh_for_a_deleted_user_is_not_a_server_error(self):
        self.user.delete()
        response = self.client.post(reverse('auth-token-refresh'), {'refresh': self.refresh})
        self.assertLess(response.status_code, 500)
        self.assertNotIn('access', response.data)

    def test_access_token_of_an_inactive_user_is_rejected(self):
        access = str(RefreshToken.for_user(self.user).access_token)
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])
        response = self.client.get('/api/v1/users/me/', HTTP_AUTHORIZATION=f'Bearer {access}')
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


# TEMPORARY (SEC-11): delete with ProxyDebugView once the hop count is confirmed.
class ProxyDebugViewTest(APITestCase):
    url = '/api/v1/auth/debug/client-ip/'

    def test_staff_sees_the_network_path(self):
        staff = User.objects.create_user(email='staff@example.com', password='x', is_staff=True)
        self.client.force_authenticate(user=staff)
        response = self.client.get(self.url, HTTP_X_FORWARDED_FOR='1.1.1.1, 2.2.2.2')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['X-Forwarded-For'], '1.1.1.1, 2.2.2.2')
        self.assertIn('REMOTE_ADDR', response.data)

    def test_returns_proxy_headers_but_never_credentials(self):
        staff = User.objects.create_user(email='staff2@example.com', password='x', is_staff=True)
        self.client.force_authenticate(user=staff)
        response = self.client.get(
            self.url, HTTP_CF_CONNECTING_IP='9.9.9.9', HTTP_X_REAL_IP='8.8.8.8', HTTP_VIA='1.1 edge',
            HTTP_TRUE_CLIENT_IP='7.7.7.7', HTTP_X_ENVOY_EXTERNAL_ADDRESS='6.6.6.6',
            HTTP_FORWARDED='for=5.5.5.5', HTTP_AUTHORIZATION='Bearer secret', HTTP_COOKIE='a=b',
            HTTP_USER_AGENT='ua', HTTP_X_FORWARDED_FOR='1.1.1.1',
        )
        headers = {k.lower(): v for k, v in response.data['proxy_headers'].items()}
        self.assertEqual(headers['cf-connecting-ip'], '9.9.9.9')
        self.assertEqual(headers['x-real-ip'], '8.8.8.8')
        self.assertEqual(headers['via'], '1.1 edge')
        self.assertEqual(headers['true-client-ip'], '7.7.7.7')
        self.assertEqual(headers['x-envoy-external-address'], '6.6.6.6')
        self.assertEqual(headers['forwarded'], 'for=5.5.5.5')
        self.assertEqual(headers['x-forwarded-for'], '1.1.1.1')
        for banned in ('authorization', 'cookie', 'user-agent'):
            self.assertNotIn(banned, headers)

    def test_non_staff_is_forbidden(self):
        user = User.objects.create_user(email='plain@example.com', password='x')
        self.client.force_authenticate(user=user)
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_403_FORBIDDEN)

    def test_anonymous_is_rejected(self):
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_401_UNAUTHORIZED)


class VerifyEmailViewTest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='verifyme@example.com', password='StrongPass@1', email_verified=False)
        self.url = reverse('auth-verify-email')

    def _token(self):
        from django.core import signing
        return signing.dumps(str(self.user.id), salt=EMAIL_VERIFICATION_SALT)

    def test_valid_token_verifies_the_user_and_then_allows_login(self):
        response = self.client.post(self.url, {'token': self._token()})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data['success'])
        self.user.refresh_from_db()
        self.assertTrue(self.user.email_verified)

        login = self.client.post(reverse('auth-login'), {'email': 'verifyme@example.com', 'password': 'StrongPass@1'})
        self.assertEqual(login.status_code, status.HTTP_200_OK)

    def test_missing_token_is_a_400(self):
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_garbage_token_is_rejected(self):
        response = self.client.post(self.url, {'token': 'not-a-real-token'})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertFalse(self.user.email_verified)

    def test_token_for_a_deleted_user_is_rejected(self):
        token = self._token()
        self.user.delete()
        response = self.client.post(self.url, {'token': token})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_verifying_twice_is_harmless(self):
        token = self._token()
        self.client.post(self.url, {'token': token})
        response = self.client.post(self.url, {'token': token})
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class ResendVerificationEmailViewTest(APITestCase):
    def setUp(self):
        self.url = reverse('auth-resend-verification')

    def test_resend_queues_a_new_verification_email(self):
        User.objects.create_user(email='needsverify@example.com', password='StrongPass@1', email_verified=False)
        mail.outbox = []
        response = self.client.post(self.url, {'email': 'needsverify@example.com'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('needsverify@example.com', mail.outbox[0].to)

    def test_already_verified_user_gets_no_email(self):
        User.objects.create_user(email='alreadyverified@example.com', password='StrongPass@1', email_verified=True)
        mail.outbox = []
        response = self.client.post(self.url, {'email': 'alreadyverified@example.com'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 0)

    def test_unknown_email_does_not_leak_whether_it_is_registered(self):
        mail.outbox = []
        response = self.client.post(self.url, {'email': 'nobody@example.com'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data['success'])
        self.assertEqual(len(mail.outbox), 0)

    def test_missing_email_is_a_400(self):
        response = self.client.post(self.url, {})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class RequestPasswordResetViewTest(APITestCase):
    def setUp(self):
        self.url = reverse('auth-password-reset-request')
        self.user = User.objects.create_user(email='resetme@example.com', password='StrongPass@1', email_verified=True)

    def test_valid_email_sends_a_reset_email_to_that_address(self):
        mail.outbox = []
        response = self.client.post(self.url, {'email': 'resetme@example.com'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertIn('resetme@example.com', sent.to)
        self.assertIn('reset', sent.subject.lower())

    def test_unknown_email_looks_identical_to_a_known_one_and_sends_nothing(self):
        # Same status and body as a real account, so the endpoint can't be
        # used to find out which addresses are registered.
        mail.outbox = []
        known = self.client.post(self.url, {'email': 'resetme@example.com'})
        unknown = self.client.post(self.url, {'email': 'nobody@example.com'})
        self.assertEqual(unknown.status_code, status.HTTP_200_OK)
        self.assertEqual(unknown.status_code, known.status_code)
        self.assertEqual(unknown.data, known.data)
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn('nobody@example.com', mail.outbox[0].to)

    def test_deactivated_account_is_not_eligible(self):
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])
        mail.outbox = []
        response = self.client.post(self.url, {'email': 'resetme@example.com'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 0)
