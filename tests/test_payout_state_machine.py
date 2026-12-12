"""SEC-14: payout transition guards, ledger posting on every completion path,
and unknown gateway outcomes that must not be recorded as failures."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.ledger.models import LedgerEntry, Transaction as LedgerTransaction
from apps.payments.models import Payout
from apps.users.models import User
import services.payment_service as payment_service
from services import modempay_service
from tests.payout_helpers import payout_data
from tests.test_payments import make_campaign


def ledger_count(payout):
    return LedgerTransaction.objects.filter(
        entry_type=LedgerTransaction.EntryType.PAYOUT_COMPLETED, source_id=str(payout.id),
    ).count()


class PayoutFlowBase(APITestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email='sm-owner@example.com', password='pass', is_verified=True)
        self.campaign = make_campaign(owner=self.owner, raised=Decimal('500.00'))
        for target, kwargs in (
            ('services.modempay_service.get_balance', {'return_value': {'available_balance': 1000, 'payout_balance': 1000}}),
            ('services.modempay_service.check_transfer_fee', {'return_value': Decimal('1.00')}),
        ):
            p = patch(target, **kwargs)
            p.start()
            self.addCleanup(p.stop)

    def request(self, disbursement):
        with patch('services.modempay_service.request_disbursement', return_value=disbursement):
            return payment_service.request_payout(self.owner, payout_data(self.owner, self.campaign))

    def make_payout(self, status, **kwargs):
        defaults = dict(
            campaign=self.campaign, requested_by=self.owner, amount=Decimal('100.00'), fee=Decimal('2.00'),
            provider_fee=Decimal('1.00'), net_amount=Decimal('97.00'), reference=f'PO-SM{Payout.objects.count()}',
            status=status, provider='wave', phone='+220877000000',
        )
        defaults.update(kwargs)
        return Payout.objects.create(**defaults)


class SynchronousCompletionLedgerTest(PayoutFlowBase):
    def test_synchronous_completion_posts_the_ledger_once(self):
        payout = self.request({'id': 'tr_sync', 'status': 'completed'})
        self.assertEqual(payout.status, Payout.Status.COMPLETED)
        self.assertEqual(ledger_count(payout), 1)
        entries = LedgerEntry.objects.filter(transaction__source_id=str(payout.id))
        self.assertEqual(
            sum(e.amount for e in entries.filter(direction=LedgerEntry.Direction.DEBIT)),
            sum(e.amount for e in entries.filter(direction=LedgerEntry.Direction.CREDIT)),
        )

    def test_later_webhook_does_not_post_it_again(self):
        payout = self.request({'id': 'tr_sync', 'status': 'completed'})
        payment_service._mark_payout_completed(payout, 'tr_sync')
        payment_service._mark_payout_completed(payout, 'tr_sync')
        self.assertEqual(ledger_count(payout), 1)

    def test_a_completed_payout_missing_its_ledger_entry_is_healed_on_redelivery(self):
        payout = self.make_payout(Payout.Status.COMPLETED)  # as if completed before ledger posting existed
        self.assertEqual(ledger_count(payout), 0)
        payment_service._mark_payout_completed(payout, 'tr_old')
        self.assertEqual(ledger_count(payout), 1)

    def test_processing_to_completed_via_webhook_posts_once(self):
        payout = self.request({'id': 'tr_p', 'status': 'pending'})
        self.assertEqual(payout.status, Payout.Status.PROCESSING)
        payment_service._mark_payout_completed(payout)
        payment_service._mark_payout_completed(payout)
        payout.refresh_from_db()
        self.assertEqual(payout.status, Payout.Status.COMPLETED)
        self.assertEqual(ledger_count(payout), 1)


class TransitionGuardTest(PayoutFlowBase):
    def test_completed_payout_cannot_be_failed(self):
        payout = self.make_payout(Payout.Status.COMPLETED)
        with self.assertLogs('services.payment_service', level='ERROR'):
            payment_service._mark_payout_failed(payout)
        payout.refresh_from_db()
        self.assertEqual(payout.status, Payout.Status.COMPLETED)

    def test_failed_payout_cannot_be_completed(self):
        payout = self.make_payout(Payout.Status.FAILED)
        with self.assertLogs('services.payment_service', level='ERROR'):
            payment_service._mark_payout_completed(payout, 'tr_late')
        payout.refresh_from_db()
        self.assertEqual(payout.status, Payout.Status.FAILED)
        self.assertEqual(ledger_count(payout), 0)

    def test_failed_balance_is_not_freed_by_a_late_failure_on_a_completed_payout(self):
        payout = self.make_payout(Payout.Status.COMPLETED)
        with self.assertLogs('services.payment_service', level='ERROR'):
            payment_service._mark_payout_failed(payout)
        active = Payout.objects.filter(campaign=self.campaign, status=Payout.Status.COMPLETED).count()
        self.assertEqual(active, 1)

    def test_processing_can_complete_or_fail(self):
        done = self.make_payout(Payout.Status.PROCESSING)
        failed = self.make_payout(Payout.Status.PROCESSING)
        payment_service._mark_payout_completed(done, 'tr_ok')
        payment_service._mark_payout_failed(failed)
        done.refresh_from_db()
        failed.refresh_from_db()
        self.assertEqual(done.status, Payout.Status.COMPLETED)
        self.assertEqual(failed.status, Payout.Status.FAILED)

    def test_repeated_failure_is_idempotent(self):
        payout = self.make_payout(Payout.Status.PROCESSING)
        payment_service._mark_payout_failed(payout)
        payment_service._mark_payout_failed(payout)
        payout.refresh_from_db()
        self.assertEqual(payout.status, Payout.Status.FAILED)


class UnknownOutcomeTest(PayoutFlowBase):
    def test_unknown_outcome_stays_processing_and_keeps_the_balance_reserved(self):
        payout = self.request({'id': '', 'status': 'unknown'})
        self.assertEqual(payout.status, Payout.Status.PROCESSING)
        self.assertEqual(payout.provider_reference, '')
        self.assertIn('Awaiting confirmation', payout.notes)
        self.assertEqual(ledger_count(payout), 0)
        # The reserved amount still counts against what can be withdrawn.
        with self.assertRaises(Exception):
            payment_service.request_payout(self.owner, payout_data(self.owner, self.campaign, amount='450.00'))

    def test_definite_no_transfer_is_still_failed(self):
        payout = self.request(None)
        self.assertEqual(payout.status, Payout.Status.FAILED)

    def test_modempay_timeout_and_5xx_are_unknown_not_none(self):
        for status_code in (None, 500, 503):
            error = modempay_service.ModemPayError('boom', status_code)
            client = MagicMock()
            client.transfers.initiate.side_effect = error
            with self.settings(DEMO_MODE=False), patch('services.modempay_service.get_client', return_value=client):
                result = modempay_service.request_disbursement('PO-X', Decimal('50'), '+220877000000', 'wave', 'A B')
            self.assertEqual(result, {'id': '', 'status': 'unknown'}, status_code)

    def test_modempay_4xx_is_still_a_validation_error(self):
        error = modempay_service.ModemPayError('Amount for transfer cannot exceed GMD 5,000.00', 400)
        client = MagicMock()
        client.transfers.initiate.side_effect = error
        with self.settings(DEMO_MODE=False), patch('services.modempay_service.get_client', return_value=client):
            with self.assertRaises(DjangoValidationError):
                modempay_service.request_disbursement('PO-X', Decimal('50'), '+220877000000', 'wave', 'A B')

    @patch('services.modempay_service.retrieve_transfer')
    @patch('services.modempay_service.request_disbursement')
    def test_sweep_resolves_an_unknown_payout_via_the_idempotent_resend(self, mock_send, mock_retrieve):
        payout = self.make_payout(Payout.Status.PROCESSING, provider_reference='')
        Payout.objects.filter(pk=payout.pk).update(created_at=timezone.now() - timedelta(minutes=45))
        mock_send.return_value = {'id': 'tr_found', 'status': 'pending'}
        mock_retrieve.return_value = {'id': 'tr_found', 'status': 'completed'}

        payment_service.sweep_processing_payouts(older_than_minutes=30)

        payout.refresh_from_db()
        self.assertEqual(payout.status, Payout.Status.COMPLETED)
        self.assertEqual(payout.provider_reference, 'tr_found')
        self.assertEqual(ledger_count(payout), 1)
        self.assertEqual(mock_send.call_args.kwargs['reference'], payout.reference)  # same idempotency key

    @patch('services.modempay_service.request_disbursement', return_value={'id': '', 'status': 'unknown'})
    def test_sweep_leaves_it_processing_while_the_outcome_is_still_unknown(self, _mock):
        payout = self.make_payout(Payout.Status.PROCESSING, provider_reference='')
        Payout.objects.filter(pk=payout.pk).update(created_at=timezone.now() - timedelta(minutes=45))
        payment_service.sweep_processing_payouts(older_than_minutes=30)
        payout.refresh_from_db()
        self.assertEqual(payout.status, Payout.Status.PROCESSING)

    @patch('services.modempay_service.request_disbursement')
    def test_unknown_payout_older_than_a_day_is_not_resent(self, mock_send):
        payout = self.make_payout(Payout.Status.PROCESSING, provider_reference='')
        Payout.objects.filter(pk=payout.pk).update(created_at=timezone.now() - timedelta(hours=30))
        with self.assertLogs('services.payment_service', level='ERROR'):
            payment_service.sweep_processing_payouts(older_than_minutes=30)
        mock_send.assert_not_called()
        payout.refresh_from_db()
        self.assertEqual(payout.status, Payout.Status.PROCESSING)

    @patch('services.modempay_service.request_disbursement')
    def test_webhook_success_resolves_an_unknown_payout_without_a_resend(self, mock_send):
        payout = self.make_payout(Payout.Status.PROCESSING, provider_reference='')
        payment_service._mark_payout_completed(payout, 'tr_from_webhook')
        payout.refresh_from_db()
        self.assertEqual(payout.status, Payout.Status.COMPLETED)
        self.assertEqual(payout.provider_reference, 'tr_from_webhook')
        mock_send.assert_not_called()
