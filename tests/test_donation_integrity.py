"""SEC-15 (paid amount/currency must match) and SEC-16 (late success after a
failed event is credited once)."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.donations.models import Donation
from apps.ledger.models import LedgerEntry
from services import donation_service
from tests.test_payments import make_campaign


def make_donation(campaign, reference='SD-INT1', **kwargs):
    defaults = dict(
        campaign=campaign, amount=Decimal('200.00'), provider='wave', phone='+220877000000',
        payment_reference=reference, gateway='modempay', status=Donation.Status.PENDING,
        provider_reference='sec_x',
    )
    defaults.update(kwargs)
    return Donation.objects.create(**defaults)


class PaidAmountCheckTest(APITestCase):
    def setUp(self):
        self.campaign = make_campaign()
        self.donation = make_donation(self.campaign)

    def assert_not_credited(self):
        self.donation.refresh_from_db()
        self.campaign.refresh_from_db()
        self.assertEqual(self.donation.status, Donation.Status.PENDING)
        self.assertTrue(self.donation.needs_review)
        self.assertEqual(self.campaign.raised, Decimal('0'))
        self.assertFalse(LedgerEntry.objects.filter(
            transaction__source_type='donation', transaction__source_id=str(self.donation.id)).exists())

    def test_matching_amount_is_credited(self):
        result = donation_service.confirm_donation_by_reference('SD-INT1', paid_amount=200, paid_currency='GMD')
        self.assertEqual(result.status, Donation.Status.PAID)
        self.campaign.refresh_from_db()
        self.assertEqual(self.campaign.raised, Decimal('200.00'))

    def test_lower_amount_is_flagged_not_credited_and_logged(self):
        with self.assertLogs('services.donation_service', level='ERROR'):
            donation_service.confirm_donation_by_reference('SD-INT1', paid_amount=150, paid_currency='GMD')
        self.assert_not_credited()
        self.assertIn('150', self.donation.review_reason)

    def test_wrong_currency_is_flagged(self):
        with self.assertLogs('services.donation_service', level='ERROR'):
            donation_service.confirm_donation_by_reference('SD-INT1', paid_amount=200, paid_currency='USD')
        self.assert_not_credited()

    @patch('services.modempay_service.retrieve_payment_intent')
    def test_fetched_intent_without_amount_is_flagged(self, mock_retrieve):
        mock_retrieve.return_value = {'status': 'successful', 'id': 'ch_1'}
        with self.assertLogs('services.donation_service', level='ERROR'):
            donation_service.confirm_donation_by_reference('SD-INT1')
        self.assert_not_credited()

    @patch('services.modempay_service.retrieve_payment_intent')
    @patch('services.modempay_service.find_transaction_by_donation_reference', return_value=None)
    @patch('services.modempay_service.verify_and_parse_webhook')
    def test_mismatched_fetched_amount_is_acknowledged_but_not_credited(self, mock_verify, _find, mock_retrieve):
        # The webhook claims the right amount; the gateway's own record says otherwise.
        mock_verify.return_value = {
            'event': 'charge.succeeded',
            'payload': {'id': 'ch_short', 'amount': 200, 'currency': 'GMD',
                        'metadata': {'donation_reference': 'SD-INT1'}},
        }
        mock_retrieve.return_value = {'status': 'successful', 'id': 'ch_short', 'amount': 199, 'currency': 'GMD'}
        url = reverse('gateway-webhook', kwargs={'gateway_code': 'modempay'})
        with self.assertLogs('services.donation_service', level='ERROR'):
            response = self.client.post(url, {'any': 'payload'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_not_credited()

    @patch('services.modempay_service.retrieve_payment_intent')
    def test_sweep_skips_flagged_donation(self, mock_retrieve):
        Donation.objects.filter(pk=self.donation.pk).update(needs_review=True, provider_reference='sec_x')
        self.assertEqual(donation_service.sweep_pending_donations(older_than_minutes=0)['checked'], 0)
        mock_retrieve.assert_not_called()

    @patch('services.modempay_service.find_transaction_by_donation_reference', return_value=None)
    @patch('services.modempay_service.retrieve_payment_intent')
    def test_reconcile_checks_intent_amount(self, mock_retrieve, _find):
        Donation.objects.filter(pk=self.donation.pk).update(provider_reference='sec_x')
        mock_retrieve.return_value = {'status': 'successful', 'id': 'ch_1', 'amount': 20, 'currency': 'GMD'}
        with self.assertLogs('services.donation_service', level='ERROR'):
            donation_service.reconcile_donation_by_reference('SD-INT1')
        self.assert_not_credited()


class ModemPayWebhookFetchTest(APITestCase):
    """The ModemPay webhook is never trusted for the amount: it is fetched."""

    def setUp(self):
        self.campaign = make_campaign()
        self.donation = make_donation(self.campaign, 'SD-FETCH1')
        self.url = reverse('gateway-webhook', kwargs={'gateway_code': 'modempay'})

    def post_webhook(self, payload):
        with patch('services.modempay_service.verify_and_parse_webhook') as verify, \
                patch('services.modempay_service.find_transaction_by_donation_reference', return_value=None):
            verify.return_value = {'event': 'charge.succeeded', 'payload': payload}
            return self.client.post(self.url, {'any': 'payload'}, format='json')

    @patch('services.modempay_service.retrieve_payment_intent')
    def test_webhook_without_amount_credits_using_fetched_intent(self, mock_retrieve):
        mock_retrieve.return_value = {'status': 'successful', 'id': 'ch_1', 'amount': 200, 'currency': 'GMD'}
        # Realistic payload: no amount, no currency.
        response = self.post_webhook({'id': 'ch_1', 'metadata': {'donation_reference': 'SD-FETCH1'}})
        self.assertEqual(response.status_code, 200)
        mock_retrieve.assert_called_once_with('sec_x')
        self.donation.refresh_from_db()
        self.assertEqual(self.donation.status, Donation.Status.PAID)
        self.assertFalse(self.donation.needs_review)

    @patch('services.modempay_service.retrieve_payment_intent')
    def test_webhook_amount_is_ignored_even_if_it_looks_right(self, mock_retrieve):
        mock_retrieve.return_value = {'status': 'successful', 'id': 'ch_1', 'amount': 20, 'currency': 'GMD'}
        with self.assertLogs('services.donation_service', level='ERROR'):
            response = self.post_webhook({
                'id': 'ch_1', 'amount': 200, 'currency': 'GMD', 'metadata': {'donation_reference': 'SD-FETCH1'},
            })
        self.assertEqual(response.status_code, 200)
        self.donation.refresh_from_db()
        self.assertEqual(self.donation.status, Donation.Status.PENDING)
        self.assertTrue(self.donation.needs_review)

    @patch('services.modempay_service.retrieve_payment_intent', return_value=None)
    def test_failed_fetch_leaves_pending_unflagged_for_the_sweep(self, _mock):
        response = self.post_webhook({'id': 'ch_1', 'metadata': {'donation_reference': 'SD-FETCH1'}})
        self.assertEqual(response.status_code, 200)
        self.donation.refresh_from_db()
        self.assertEqual(self.donation.status, Donation.Status.PENDING)
        self.assertFalse(self.donation.needs_review)
        self.campaign.refresh_from_db()
        self.assertEqual(self.campaign.raised, Decimal('0'))

    @patch('services.modempay_service.retrieve_payment_intent')
    def test_sweep_credits_it_once_the_fetch_works(self, mock_retrieve):
        mock_retrieve.return_value = None
        self.post_webhook({'id': 'ch_1', 'metadata': {'donation_reference': 'SD-FETCH1'}})
        Donation.objects.filter(pk=self.donation.pk).update(created_at=timezone.now() - timedelta(minutes=30))
        mock_retrieve.return_value = {'status': 'successful', 'id': 'ch_1', 'amount': 200, 'currency': 'GMD'}
        with patch('services.modempay_service.find_transaction_by_donation_reference', return_value=None):
            donation_service.sweep_pending_donations(older_than_minutes=15)
        self.donation.refresh_from_db()
        self.assertEqual(self.donation.status, Donation.Status.PAID)

    @patch('services.modempay_service.retrieve_payment_intent')
    def test_fetch_showing_not_yet_successful_leaves_pending(self, mock_retrieve):
        mock_retrieve.return_value = {'status': 'processing', 'id': 'ch_1', 'amount': 200, 'currency': 'GMD'}
        self.post_webhook({'id': 'ch_1', 'metadata': {'donation_reference': 'SD-FETCH1'}})
        self.donation.refresh_from_db()
        self.assertEqual(self.donation.status, Donation.Status.PENDING)
        self.assertFalse(self.donation.needs_review)


class LateSuccessAfterFailureTest(APITestCase):
    def setUp(self):
        self.campaign = make_campaign()
        self.donation = make_donation(self.campaign, 'SD-LATE1')

    def test_failed_then_success_is_credited_once(self):
        self.assertTrue(donation_service.fail_donation_by_reference('SD-LATE1'))
        self.donation.refresh_from_db()
        self.assertEqual(self.donation.status, Donation.Status.FAILED)

        result = donation_service.confirm_donation_by_reference('SD-LATE1', paid_amount=200, paid_currency='GMD')
        self.assertEqual(result.status, Donation.Status.PAID)
        # A redelivery/second confirmation does nothing more.
        self.assertIsNone(donation_service.confirm_donation_by_reference('SD-LATE1', paid_amount=200, paid_currency='GMD'))

        self.campaign.refresh_from_db()
        self.assertEqual(self.campaign.raised, Decimal('200.00'))
        self.assertEqual(self.campaign.donors_count, 1)
        self.assertEqual(LedgerEntry.objects.filter(
            transaction__source_type='donation', transaction__source_id=str(self.donation.id)).count(), 2)

    def test_failed_then_mismatched_success_is_not_credited(self):
        donation_service.fail_donation_by_reference('SD-LATE1')
        with self.assertLogs('services.donation_service', level='ERROR'):
            donation_service.confirm_donation_by_reference('SD-LATE1', paid_amount=1, paid_currency='GMD')
        self.donation.refresh_from_db()
        self.assertEqual(self.donation.status, Donation.Status.FAILED)
        self.assertTrue(self.donation.needs_review)

    def test_refunded_donation_is_never_resurrected(self):
        Donation.objects.filter(pk=self.donation.pk).update(status=Donation.Status.REFUNDED)
        self.assertIsNone(donation_service.confirm_donation_by_reference('SD-LATE1', paid_amount=200, paid_currency='GMD'))

    @patch('services.modempay_service.retrieve_payment_intent')
    @patch('services.modempay_service.find_transaction_by_donation_reference', return_value=None)
    @patch('services.modempay_service.verify_and_parse_webhook')
    def test_webhook_failed_then_succeeded(self, mock_verify, _find, mock_retrieve):
        mock_retrieve.return_value = {'status': 'successful', 'id': 'ch_late', 'amount': 200, 'currency': 'GMD'}
        url = reverse('gateway-webhook', kwargs={'gateway_code': 'modempay'})
        ref = {'donation_reference': 'SD-LATE1'}
        mock_verify.return_value = {'event': 'charge.failed', 'payload': {'id': 'ch_late', 'metadata': ref}}
        self.client.post(url, {'a': 1}, format='json')
        mock_verify.return_value = {
            'event': 'charge.succeeded',
            'payload': {'id': 'ch_late', 'metadata': ref},
        }
        self.assertEqual(self.client.post(url, {'a': 1}, format='json').status_code, 200)
        self.donation.refresh_from_db()
        self.assertEqual(self.donation.status, Donation.Status.PAID)


class WholeDalasiTest(APITestCase):
    def setUp(self):
        self.campaign = make_campaign()

    def post(self, amount, gateway='modempay'):
        return self.client.post(reverse('donation-create'), {
            'campaign_id': str(self.campaign.id), 'amount': amount, 'gateway': gateway,
            'provider': 'wave', 'phone': '+220877000000',
        }, format='json')

    def test_fractional_modempay_amount_is_rejected(self):
        response = self.post('100.50')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Donation.objects.count(), 0)
        self.assertIn('whole number', str(response.data))

    @patch('services.modempay_service.create_payment_intent', return_value=None)
    def test_whole_amount_passes_validation(self, _mock):
        response = self.post('100.00')
        self.assertNotIn('whole number', str(response.data))
