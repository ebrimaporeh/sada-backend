"""SEC-17: the admin donation edit endpoint can't mint balance, and what it
still allows is row-locked and audited."""
from decimal import Decimal
from unittest.mock import patch

from django.db.models import QuerySet

from django.urls import reverse
from rest_framework.test import APITestCase

from apps.audit.models import AuditLog
from apps.donations.models import Donation
from apps.users.models import User
from services import donation_service
from tests.test_donation_integrity import make_donation
from tests.test_payments import make_campaign


class AdminDonationEditTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email='don-admin@example.com', password='pass', role=User.Role.ADMIN)
        self.client.force_authenticate(self.admin)
        self.campaign = make_campaign(raised=Decimal('0'))

    def patch(self, donation, data):
        return self.client.patch(reverse('admin-donation-update', args=[donation.pk]), data, format='json')

    def test_cannot_mark_pending_or_failed_donation_paid(self):
        for status in (Donation.Status.PENDING, Donation.Status.FAILED):
            d = make_donation(self.campaign, reference=f'SD-P-{status}', status=status)
            res = self.patch(d, {'status': 'paid'})
            self.assertEqual(res.status_code, 400, res.content)
            d.refresh_from_db()
            self.assertEqual(d.status, status)
        self.campaign.refresh_from_db()
        self.assertEqual(self.campaign.raised, 0)

    def test_cannot_change_amount_or_fee(self):
        d = make_donation(self.campaign, status=Donation.Status.PENDING)
        for payload in ({'amount': '99999.00'}, {'fee': '5.00'}):
            self.assertEqual(self.patch(d, payload).status_code, 400)
        d.refresh_from_db()
        self.assertEqual(d.amount, Decimal('200.00'))

    def test_unchanged_amount_and_already_paid_status_are_accepted(self):
        d = make_donation(self.campaign, status=Donation.Status.PAID)
        res = self.patch(d, {'amount': '200.00', 'status': 'paid', 'message': 'thanks'})
        self.assertEqual(res.status_code, 200, res.content)

    def test_allowed_edit_writes_audit_row_with_changes(self):
        d = make_donation(self.campaign, status=Donation.Status.PENDING)
        res = self.patch(d, {'message': 'edited', 'is_anonymous': True})
        self.assertEqual(res.status_code, 200, res.content)
        log = AuditLog.objects.get(action=AuditLog.Action.DONATION_STATUS_CHANGED, target_id=str(d.pk))
        self.assertEqual(log.actor, self.admin)
        self.assertEqual(set(log.metadata['changed']), {'message', 'is_anonymous'})

    def test_unwinding_a_paid_donation_still_adjusts_raised_and_is_audited(self):
        self.campaign.raised, self.campaign.donors_count = Decimal('200.00'), 1
        self.campaign.save(update_fields=['raised', 'donors_count'])
        d = make_donation(self.campaign, status=Donation.Status.PAID)
        self.campaign.refresh_from_db()
        self.assertEqual(self.campaign.raised, Decimal('200.00'))
        res = self.patch(d, {'status': 'failed'})
        self.assertEqual(res.status_code, 200, res.content)
        self.campaign.refresh_from_db()
        self.assertEqual(self.campaign.raised, 0)
        self.assertTrue(AuditLog.objects.filter(
            action=AuditLog.Action.DONATION_STATUS_CHANGED, metadata__changed__status__isnull=False).exists())

    def test_service_locks_the_donation_row(self):
        d = make_donation(self.campaign, status=Donation.Status.PENDING)
        real = QuerySet.select_for_update
        locked_models = []

        def spy(qs, *a, **kw):
            locked_models.append(qs.model)
            return real(qs, *a, **kw)

        with patch.object(QuerySet, 'select_for_update', spy):
            donation_service.admin_update_donation(d, {'message': 'x'}, admin_user=self.admin)
        self.assertIn(Donation, locked_models)
