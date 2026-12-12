from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from apps.payments.models import Payout
from apps.users.models import User
from tests.test_payments import make_campaign


def run(*args):
    out = StringIO()
    call_command('preview_payout_destinations', *args, stdout=out)
    return out.getvalue()


class PreviewPayoutDestinationsTest(TestCase):
    def user(self, email, phone='', provider='wave', **kw):
        return User.objects.create_user(
            email=email, password='x', default_payment_phone=phone, default_payment_provider=provider, **kw,
        )

    def test_counts_clean_bad_and_shared_numbers(self):
        self.user('ok@example.com', '+220877000001')
        self.user('bad@example.com', '12345')
        self.user('noprov@example.com', '+220877000002', provider='')
        self.user('a@example.com', '+220877000003')
        self.user('b@example.com', '+220877000003')
        self.user('none@example.com', '')
        out = run()
        self.assertIn('total ............................ 5', out)
        self.assertIn('would grandfather cleanly ........ 3', out)
        self.assertIn('number fails Gambian validation .. 1', out)
        self.assertIn('provider blank/unsupported ....... 1', out)
        self.assertIn('numbers shared by 2+ users ....... 1', out)

    def test_campaign_balances_exclude_money_already_requested(self):
        owner = self.user('owner@example.com', '+220877000001')
        campaign = make_campaign(owner=owner, raised=Decimal('500.00'))
        Payout.objects.create(
            campaign=campaign, requested_by=owner, amount=Decimal('200.00'), net_amount=Decimal('195.00'),
            status=Payout.Status.COMPLETED, reference='PO-TEST1', provider='wave', phone='+220877000001',
        )
        make_campaign(owner=owner, raised=Decimal('0'))
        out = run()
        self.assertIn('total ............................ 1   (D300.00)', out)

    def test_flags_owners_who_would_not_be_grandfathered_and_never_writes(self):
        owner = self.user('stuck@example.com', '')
        campaign = make_campaign(owner=owner, raised=Decimal('100.00'))
        before = (User.objects.count(), Payout.objects.count())
        out = run('--list')
        self.assertIn(campaign.slug, out)
        self.assertIn('Nothing was changed.', out)
        self.assertEqual(before, (User.objects.count(), Payout.objects.count()))
