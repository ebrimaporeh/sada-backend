"""ModemPay webhooks that need no action are acknowledged with 200 (so the
gateway stops retrying) -- but only when the signature is valid."""
import hashlib
import hmac
import json
from decimal import Decimal

from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APITestCase

from apps.donations.models import Donation
from apps.ledger.models import LedgerEntry
from tests.test_payments import make_campaign

SECRET = 'test-webhook-secret'


@override_settings(MODEMPAY_WEBHOOK_SECRET=SECRET)
class ModemPayNoopWebhookTest(APITestCase):
    def setUp(self):
        self.url = reverse('gateway-webhook', kwargs={'gateway_code': 'modempay'})
        self.campaign = make_campaign()
        self.donation = Donation.objects.create(
            campaign=self.campaign, amount=Decimal('100.00'), provider='wave', phone='+220877000000',
            payment_reference='SD-NOOP1', gateway='modempay', provider_reference='sec_x',
            status=Donation.Status.PAID,
        )

    def post_signed(self, event, payload, secret=SECRET):
        body = json.dumps({'event': event, 'payload': payload})
        sig = hmac.new(secret.encode(), body.encode(), hashlib.sha512).hexdigest()
        return self.client.post(self.url, data=body, content_type='application/json', HTTP_X_MODEM_SIGNATURE=sig)

    def test_unhandled_event_type_is_acknowledged_and_ignored(self):
        for event in ('payment_intent.created', 'customer.created', 'charge.created'):
            response = self.post_signed(event, {'id': 'pi_1', 'amount': 100, 'metadata': {}})
            self.assertEqual(response.status_code, 200, event)
        self.donation.refresh_from_db()
        self.assertEqual(self.donation.status, Donation.Status.PAID)

    def test_success_for_already_paid_donation_is_a_noop_200(self):
        ledger_before = LedgerEntry.objects.count()
        response = self.post_signed('charge.succeeded', {'id': 'ch_1', 'metadata': {'donation_reference': 'SD-NOOP1'}})
        self.assertEqual(response.status_code, 200)
        self.donation.refresh_from_db()
        self.campaign.refresh_from_db()
        self.assertEqual(self.donation.status, Donation.Status.PAID)
        self.assertEqual(self.campaign.raised, Decimal('0'))  # nothing credited a second time
        self.assertEqual(LedgerEntry.objects.count(), ledger_before)

    def test_success_for_flagged_donation_is_acknowledged(self):
        Donation.objects.filter(pk=self.donation.pk).update(status=Donation.Status.PENDING, needs_review=True)
        response = self.post_signed('charge.succeeded', {'id': 'ch_2', 'metadata': {'donation_reference': 'SD-NOOP1'}})
        self.assertEqual(response.status_code, 200)

    def test_failed_event_for_already_settled_donation_is_a_noop_200(self):
        response = self.post_signed('charge.failed', {'id': 'ch_3', 'metadata': {'donation_reference': 'SD-NOOP1'}})
        self.assertEqual(response.status_code, 200)
        self.donation.refresh_from_db()
        self.assertEqual(self.donation.status, Donation.Status.PAID)

    def test_success_for_unknown_donation_is_still_rejected(self):
        response = self.post_signed('charge.succeeded', {'id': 'ch_4', 'metadata': {'donation_reference': 'SD-NOPE'}})
        self.assertEqual(response.status_code, 400)

    def test_wrong_signature_is_rejected_even_for_an_ignorable_event(self):
        response = self.post_signed('payment_intent.created', {'id': 'pi_2', 'metadata': {}}, secret='other')
        self.assertEqual(response.status_code, 400)
