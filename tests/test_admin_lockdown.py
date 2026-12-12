"""SEC-13 / SEC-17: the Django admin path is configurable (and off by default
in production), money models are read-only there, and the campaign actions
that remain go through the service layer with a row lock and an audit row."""
import importlib
from decimal import Decimal
from unittest.mock import patch

from django.contrib import admin
from django.contrib.admin.sites import site
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory, TestCase, override_settings
from django.urls import clear_url_caches, reverse
import config.urls

from apps.audit.models import AuditLog
from apps.campaigns.models import Campaign
from apps.donations.models import Donation
from apps.ledger.models import Account, LedgerEntry, Transaction
from apps.payments.models import Payment, Payout
from apps.users.models import User
from tests.test_payments import make_campaign


# Admin pages render static tags; the manifest storage needs collectstatic.
PLAIN_STATIC = override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})


def reload_urls():
    clear_url_caches()
    importlib.reload(config.urls)
    return config.urls


@PLAIN_STATIC
class AdminPathTests(TestCase):
    def tearDown(self):
        reload_urls()  # back to the real settings for later tests

    def _paths(self):
        return [str(p.pattern) for p in reload_urls().urlpatterns]

    def test_admin_mounted_at_configured_path(self):
        with override_settings(ADMIN_URL_PATH='ops-secret/'):
            paths = self._paths()
        self.assertIn('ops-secret/', paths)
        self.assertNotIn('admin/', paths)

    def test_empty_path_disables_admin(self):
        with override_settings(ADMIN_URL_PATH=''):
            paths = self._paths()
        self.assertFalse([p for p in paths if p.startswith(('admin', 'ops'))])

    def test_old_admin_url_404s_when_moved(self):
        with override_settings(ADMIN_URL_PATH='ops-secret/'):
            reload_urls()
            self.assertEqual(self.client.get('/admin/login/').status_code, 404)
            self.assertEqual(self.client.get('/ops-secret/login/').status_code, 200)

    def test_production_settings_switch_admin_off_unless_path_changed(self):
        import os, subprocess, sys
        code = 'from django.conf import settings; print(repr(settings.ADMIN_URL_PATH))'
        base_env = {**os.environ, 'DJANGO_SETTINGS_MODULE': 'settings.production', 'DEBUG': 'False',
                    'SUPABASE_VERIFICATION_BUCKET': 'x', 'CLOUDFLARE_ORIGIN_SECRET': 'c' * 40, 'SECRET_KEY': 'k' * 50}

        def run(**extra):
            env = {**base_env, **extra}
            env.pop('ADMIN_URL_PATH', None) if 'ADMIN_URL_PATH' not in extra else None
            return subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, cwd=os.getcwd())

        unset = run()
        self.assertIn("''", unset.stdout, unset.stderr)
        default = run(ADMIN_URL_PATH='admin')
        self.assertIn("''", default.stdout, default.stderr)
        custom = run(ADMIN_URL_PATH='/ops-9f3k/')
        self.assertIn("'ops-9f3k/'", custom.stdout, custom.stderr)


@PLAIN_STATIC
class MoneyReadOnlyTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser(email='root@example.com', password='pass')
        self.request = RequestFactory().get('/')
        self.request.user = self.superuser

    def test_money_models_are_read_only_and_not_addable_or_deletable(self):
        for model in (Donation, Payout, Payment):
            ma = site._registry[model]
            ro = set(ma.get_readonly_fields(self.request))
            editable = {f.name for f in model._meta.fields} - ro
            self.assertEqual(editable, set(), f'{model.__name__} has editable fields')
            self.assertFalse(ma.has_add_permission(self.request))
            self.assertFalse(ma.has_delete_permission(self.request))

    def test_payout_admin_has_no_bulk_status_actions(self):
        self.assertEqual(site._registry[Payout].get_actions(self.request).keys() - {'delete_selected'}, set())

    def test_campaign_money_and_status_read_only(self):
        ma = site._registry[Campaign]
        ro = set(ma.get_readonly_fields(self.request))
        self.assertTrue({'status', 'raised', 'donors_count', 'goal', 'currency'} <= ro)
        self.assertFalse(ma.has_delete_permission(self.request))

    def test_ledger_models_stay_read_only(self):
        for model in (Account, Transaction, LedgerEntry):
            ma = site._registry[model]
            self.assertFalse(ma.has_add_permission(self.request))
            self.assertFalse(ma.has_change_permission(self.request))
            self.assertFalse(ma.has_delete_permission(self.request))

    def test_posting_a_donation_edit_changes_nothing(self):
        campaign = make_campaign(raised=Decimal('0'))
        donation = Donation.objects.create(
            campaign=campaign, amount=Decimal('50.00'), fee=Decimal('1.00'),
            status=Donation.Status.PENDING, payment_reference='DON-RO1', provider='wave', phone='+2207000000',
        )
        self.client.force_login(self.superuser)
        url = reverse('admin:donations_donation_change', args=[donation.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.post(url, {'status': 'paid', 'amount': '99999.00', 'fee': '0'})
        donation.refresh_from_db()
        campaign.refresh_from_db()
        self.assertEqual(donation.status, Donation.Status.PENDING)
        self.assertEqual(donation.amount, Decimal('50.00'))
        self.assertEqual(campaign.raised, Decimal('0'))


class CampaignAdminActionTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser(email='root@example.com', password='pass', first_name='Root', last_name='Admin')
        self.ma = site._registry[Campaign]
        self.request = RequestFactory().post('/')
        self.request.user = self.superuser
        self.request.session = {}
        self.request._messages = FallbackStorage(self.request)

    def test_approve_goes_through_service_and_writes_audit_row(self):
        pending = make_campaign(status=Campaign.Status.PENDING)
        active = make_campaign(status=Campaign.Status.ACTIVE, title='Already live')
        self.ma.approve_campaigns(self.request, Campaign.objects.filter(pk__in=[pending.pk, active.pk]))
        pending.refresh_from_db()
        self.assertEqual(pending.status, Campaign.Status.ACTIVE)
        self.assertIsNotNone(pending.approved_at)
        logs = AuditLog.objects.filter(action=AuditLog.Action.CAMPAIGN_PUBLISHED)
        self.assertEqual(logs.count(), 1)  # the already-active one is skipped, not re-approved
        self.assertEqual(logs.first().target_id, str(pending.pk))
        self.assertEqual(logs.first().actor, self.superuser)

    def test_suspend_writes_audit_row_and_skips_already_suspended(self):
        live = make_campaign()
        gone = make_campaign(status=Campaign.Status.SUSPENDED, title='Already suspended')
        self.ma.suspend_campaigns(self.request, Campaign.objects.filter(pk__in=[live.pk, gone.pk]))
        live.refresh_from_db()
        self.assertEqual(live.status, Campaign.Status.SUSPENDED)
        logs = AuditLog.objects.filter(action=AuditLog.Action.CAMPAIGN_UNPUBLISHED)
        self.assertEqual(logs.count(), 1)
        self.assertEqual(logs.first().actor, self.superuser)

    def test_actions_take_the_row_lock(self):
        campaign = make_campaign(status=Campaign.Status.PENDING)
        real = Campaign.objects.select_for_update
        with patch.object(type(Campaign.objects), 'select_for_update', autospec=True, side_effect=real) as locked:
            self.ma.approve_campaigns(self.request, Campaign.objects.filter(pk=campaign.pk))
        self.assertTrue(locked.called)

    def test_admin_action_requires_a_transaction_wrapper(self):
        from services import campaign_service
        self.assertTrue(hasattr(campaign_service.admin_action, '__wrapped__'))  # @transaction.atomic
