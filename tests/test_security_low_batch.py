"""SEC-28 (Google sign-in), SEC-29 (return_url), SEC-32 (API docs),
SEC-39 (campaign delete), SEC-34 (stuck webhook events)."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import clear_url_caches, reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.test import APITestCase

from apps.campaigns.models import Campaign
from apps.design_studio.models import Embed
from apps.donations.models import Donation
from apps.payments.models import Payout, WebhookEvent
from apps.users.models import User
from services import campaign_service, donation_service
from services.embed_service import is_allowed_return_url
from services.google_oauth_service import get_or_create_google_user
from services.payment_service import sweep_stuck_webhook_events
from tests.test_design_studio_api import make_org_and_owner
from tests.test_payments import make_campaign


class GoogleSignInTest(TestCase):
    def google(self, email):
        return {'email': email, 'name': 'Vic Tim', 'google_sub': 'sub-1'}

    def test_email_match_is_case_insensitive(self):
        existing = User.objects.create_user(email='victim@example.com', password='RealPass@123')
        user, created = get_or_create_google_user(self.google('Victim@Example.com'))
        self.assertFalse(created)
        self.assertEqual(user.pk, existing.pk)
        self.assertEqual(User.objects.filter(email__iexact='victim@example.com').count(), 1)

    def test_new_user_is_created_with_the_given_email(self):
        user, created = get_or_create_google_user(self.google('new@example.com'))
        self.assertTrue(created)
        self.assertEqual(user.email, 'new@example.com')

    def test_inactive_account_cannot_sign_in(self):
        User.objects.create_user(email='gone@example.com', password='RealPass@123', is_active=False)
        with self.assertRaises(ValidationError):
            get_or_create_google_user(self.google('gone@example.com'))
        self.assertIsNone(User.objects.get(email='gone@example.com').google_sub)


class ReturnUrlAllowlistTest(SimpleTestCase):
    def test_accepts_plain_http_and_https(self):
        self.assertTrue(is_allowed_return_url('https://example.com/home'))
        self.assertTrue(is_allowed_return_url('http://example.com'))

    def test_rejects_other_schemes_missing_host_and_credentials(self):
        for url in ('javascript:alert(1)', 'ftp://example.com', 'data:text/html,x', '//example.com',
                    'https://', 'https://user:pw@example.com', 'https://example.com@evil.com', ''):
            self.assertFalse(is_allowed_return_url(url), url)

    @override_settings(RETURN_URL_ALLOWED_HOSTS=['example.com'])
    def test_host_allowlist_when_configured(self):
        self.assertTrue(is_allowed_return_url('https://example.com/x'))
        self.assertTrue(is_allowed_return_url('https://shop.example.com/x'))
        self.assertFalse(is_allowed_return_url('https://notexample.com/x'))
        self.assertFalse(is_allowed_return_url('https://example.com.evil.com/x'))


class ReturnUrlEnforcementTest(APITestCase):
    def setUp(self):
        self.owner, self.org = make_org_and_owner()
        self.client.force_authenticate(self.owner)
        embed = self.client.get(reverse('organization-embed', args=[self.org.id])).data['data']['embed']
        self.embed_id = embed['id']

    @override_settings(RETURN_URL_ALLOWED_HOSTS=['example.com'])
    def test_embed_update_rejects_a_host_outside_the_allowlist(self):
        url = reverse('embed-detail', args=[self.embed_id])
        self.assertEqual(self.client.patch(url, {'return_url': 'https://evil.com/'}, format='json').status_code, 400)
        self.assertEqual(self.client.patch(url, {'return_url': 'ftp://example.com/'}, format='json').status_code, 400)
        self.assertEqual(self.client.patch(url, {'return_url': 'https://example.com/'}, format='json').status_code, 200)

    @patch('services.modempay_service.create_payment_intent')
    @override_settings(RETURN_URL_ALLOWED_HOSTS=['example.com'])
    def test_donation_does_not_freeze_a_disallowed_stored_url(self, mock_create):
        mock_create.return_value = {
            'status': True, 'data': {'payment_link': 'https://pay.modempay.com/abc', 'intent_secret': 's'},
        }
        Embed.objects.filter(pk=self.embed_id).update(return_url='https://evil.com/')
        donation, _, _ = donation_service.create_donation(None, {
            'campaign_id': make_campaign().id, 'amount': Decimal('100.00'), 'provider': 'wave',
            'phone': '+220877000000', 'embed_id': self.embed_id,
        })
        self.assertEqual(donation.source_url, '')


class ApiDocsTest(APITestCase):
    def test_docs_served_when_enabled(self):
        self.assertEqual(self.client.get('/api/schema/').status_code, status.HTTP_200_OK)

    def test_docs_routes_absent_in_production_settings(self):
        # config/urls.py gates on settings.API_DOCS_ENABLED at import time,
        # so reload it with the flag off.
        import importlib
        import config.urls as urls
        try:
            with override_settings(API_DOCS_ENABLED=False):
                importlib.reload(urls)
                names = {getattr(p, 'name', None) for p in urls.urlpatterns}
                self.assertFalse({'schema', 'swagger-ui', 'redoc'} & names)
        finally:
            importlib.reload(urls)
            clear_url_caches()


class DeleteCampaignWithMoneyTest(TestCase):
    def test_draft_with_a_donation_cannot_be_deleted(self):
        campaign = make_campaign(status=Campaign.Status.DRAFT)
        Donation.objects.create(campaign=campaign, amount=Decimal('10'), provider='wave',
                                phone='+220877000000', payment_reference='SD-DEL1', gateway='modempay')
        with self.assertRaises(DRFValidationError):
            campaign_service.delete_campaign(campaign)
        self.assertTrue(Campaign.objects.filter(pk=campaign.pk).exists())
        self.assertTrue(Donation.objects.filter(payment_reference='SD-DEL1').exists())

    def test_rejected_with_a_payout_cannot_be_deleted(self):
        campaign = make_campaign(status=Campaign.Status.REJECTED)
        Payout.objects.create(campaign=campaign, amount=Decimal('10'), provider='wave', phone='+220877000000',
                              reference='PO-DEL1')
        with self.assertRaises(DRFValidationError):
            campaign_service.delete_campaign(campaign)
        self.assertTrue(Payout.objects.filter(reference='PO-DEL1').exists())

    def test_database_blocks_a_raw_cascade_too(self):
        from django.db.models import ProtectedError
        campaign = make_campaign(status=Campaign.Status.DRAFT)
        Donation.objects.create(campaign=campaign, amount=Decimal('10'), provider='wave',
                                phone='+220877000000', payment_reference='SD-DEL2', gateway='modempay')
        with self.assertRaises(ProtectedError):
            campaign.delete()

    def test_empty_draft_is_still_deletable(self):
        campaign = make_campaign(status=Campaign.Status.DRAFT)
        campaign_service.delete_campaign(campaign)
        self.assertFalse(Campaign.objects.filter(pk=campaign.pk).exists())


class StuckWebhookEventSweepTest(TestCase):
    def make_event(self, event_id, status, age_minutes):
        event = WebhookEvent.objects.create(gateway='modempay', event_id=event_id, status=status)
        WebhookEvent.objects.filter(pk=event.pk).update(updated_at=timezone.now() - timedelta(minutes=age_minutes))
        return event

    def test_only_old_received_events_are_reset_to_failed(self):
        stuck = self.make_event('a', WebhookEvent.Status.RECEIVED, 30)
        fresh = self.make_event('b', WebhookEvent.Status.RECEIVED, 1)
        done = self.make_event('c', WebhookEvent.Status.PROCESSED, 60)
        self.assertEqual(sweep_stuck_webhook_events(), {'recovered': 1})
        for event, expected in ((stuck, 'failed'), (fresh, 'received'), (done, 'processed')):
            event.refresh_from_db()
            self.assertEqual(event.status, expected)


class GoogleLinkUnverifiedAccountTest(TestCase):
    def google(self, email='victim@example.com'):
        return {'email': email, 'name': 'Vic Tim', 'google_sub': 'sub-1'}

    def test_linking_an_unverified_account_verifies_it_and_clears_the_password(self):
        from apps.audit.models import AuditLog
        victim = User.objects.create_user(email='victim@example.com', password='AttackerSet@1')
        User.objects.filter(pk=victim.pk).update(email_verified=False)
        user, created = get_or_create_google_user(self.google())
        user.refresh_from_db()
        self.assertFalse(created)
        self.assertTrue(user.email_verified)
        self.assertFalse(user.has_usable_password())
        self.assertFalse(user.check_password('AttackerSet@1'))
        self.assertEqual(user.google_sub, 'sub-1')
        self.assertTrue(AuditLog.objects.filter(
            action=AuditLog.Action.USER_PROFILE_UPDATED, metadata__reason='google_link_unverified').exists())

    def test_linking_a_verified_account_keeps_its_password(self):
        victim = User.objects.create_user(email='victim@example.com', password='RealPass@123')
        User.objects.filter(pk=victim.pk).update(email_verified=True)
        user, _ = get_or_create_google_user(self.google())
        user.refresh_from_db()
        self.assertTrue(user.check_password('RealPass@123'))
        self.assertEqual(user.google_sub, 'sub-1')
