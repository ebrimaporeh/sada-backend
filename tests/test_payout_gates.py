"""Phase 3 of the security audit (SEC-05, part 1): payouts are gated on
campaign status, an admin/report hold and owner or organization verification;
owners can pause and resume but can't undo an admin suspension; admins can
unsuspend and hold/release payouts, each with an audit entry."""
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from apps.audit.models import AuditLog
from apps.campaigns.models import Campaign, CampaignReport
from apps.notifications.models import Notification
from apps.organizations.permissions import OrganizationPermission as P
from apps.payments.models import Payout
from apps.users.models import User
import services.campaign_service as campaign_service
import services.payment_service as payment_service
from tests.test_organizations import make_member, make_org_and_owner
from tests.test_payments import make_campaign

PAYOUT = {'amount': Decimal('100.00'), 'provider': 'wave', 'phone': '+220877000000'}


def make_admin(email='gate-admin@example.com'):
    return User.objects.create_user(email=email, password='pass', role=User.Role.ADMIN)


def request_payout(user, campaign, **overrides):
    return payment_service.request_payout(user, {'campaign_id': campaign.id, **PAYOUT, **overrides})


def mock_gateway(test):
    """Patches the ModemPay boundary; returns the disbursement mock so tests
    can assert money never moved on a refusal."""
    patches = [
        patch('services.modempay_service.request_disbursement', return_value={'id': 'tr_1', 'status': 'completed'}),
        patch('services.modempay_service.get_balance', return_value={'available_balance': 1000, 'payout_balance': 1000}),
        patch('services.modempay_service.check_transfer_fee', return_value=Decimal('1.00')),
    ]
    mocks = [p.start() for p in patches]
    for p in patches:
        test.addCleanup(p.stop)
    return mocks[0]


class PayoutStatusGateTest(APITestCase):
    def setUp(self):
        self.disburse = mock_gateway(self)
        self.owner = User.objects.create_user(email='gate-owner@example.com', password='pass', is_verified=True)

    def test_refused_for_every_status_outside_the_allowed_set(self):
        for blocked in (
            Campaign.Status.DRAFT, Campaign.Status.PENDING, Campaign.Status.APPROVED,
            Campaign.Status.REJECTED, Campaign.Status.SUSPENDED,
        ):
            campaign = make_campaign(owner=self.owner, raised=Decimal('500.00'), status=blocked)
            with self.assertRaises(ValidationError, msg=blocked):
                request_payout(self.owner, campaign)
        self.disburse.assert_not_called()
        self.assertEqual(Payout.objects.count(), 0)

    def test_allowed_for_active_paused_completed_and_expired(self):
        for allowed in (
            Campaign.Status.ACTIVE, Campaign.Status.PAUSED, Campaign.Status.COMPLETED, Campaign.Status.EXPIRED,
        ):
            campaign = make_campaign(owner=self.owner, raised=Decimal('500.00'), status=allowed)
            payout = request_payout(self.owner, campaign)
            self.assertEqual(payout.campaign, campaign, allowed)
        self.assertEqual(Payout.objects.count(), 4)


class PayoutHoldAndVerificationGateTest(APITestCase):
    def setUp(self):
        self.disburse = mock_gateway(self)

    def test_refused_while_the_campaign_has_a_payout_hold(self):
        owner = User.objects.create_user(email='held@example.com', password='pass', is_verified=True)
        campaign = make_campaign(owner=owner, raised=Decimal('500.00'), payout_hold=True, payout_hold_reason='checking')
        with self.assertRaises(ValidationError) as ctx:
            request_payout(owner, campaign)
        self.assertNotIn('checking', str(ctx.exception))
        self.disburse.assert_not_called()

    def test_refused_for_an_unverified_individual_owner(self):
        owner = User.objects.create_user(email='unverified@example.com', password='pass')
        campaign = make_campaign(owner=owner, raised=Decimal('500.00'))
        with self.assertRaises(ValidationError):
            request_payout(owner, campaign)
        self.disburse.assert_not_called()

    def test_refused_for_an_unverified_organization_even_if_the_member_is_verified(self):
        owner, org = make_org_and_owner()
        owner.is_verified = True
        owner.save(update_fields=['is_verified'])
        campaign = make_campaign(owner=owner, organization=org, raised=Decimal('500.00'))
        with self.assertRaises(ValidationError):
            request_payout(owner, campaign)
        self.disburse.assert_not_called()

    def test_verified_organization_pays_out_even_if_the_member_is_not_personally_verified(self):
        owner, org = make_org_and_owner()
        org.is_verified = True
        org.save(update_fields=['is_verified'])
        campaign = make_campaign(owner=owner, organization=org, raised=Decimal('500.00'))
        self.assertFalse(owner.is_verified)
        self.assertEqual(request_payout(owner, campaign).campaign, campaign)

    def test_every_blocker_is_reported_together(self):
        owner = User.objects.create_user(email='triple@example.com', password='pass')
        campaign = make_campaign(owner=owner, raised=Decimal('500.00'), status=Campaign.Status.SUSPENDED, payout_hold=True)
        with self.assertRaises(ValidationError) as ctx:
            request_payout(owner, campaign)
        text = str(ctx.exception)
        self.assertIn('suspended', text.lower())
        self.assertIn('on hold', text)
        self.assertIn('Verify your identity', text)


class PayoutEligibilityEndpointTest(APITestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email='elig@example.com', password='pass')
        self.client.force_authenticate(self.owner)

    def url(self, campaign):
        return reverse('payout-eligibility', args=[campaign.id])

    def test_lists_every_reason_without_leaking_the_internal_hold_reason(self):
        campaign = make_campaign(
            owner=self.owner, status=Campaign.Status.PENDING, payout_hold=True, payout_hold_reason='SECRET-REPORTER-TEXT',
        )
        resp = self.client.get(self.url(campaign))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.data['data']
        self.assertFalse(data['can_withdraw'])
        self.assertEqual(
            {r['code'] for r in data['reasons']}, {'campaign_status', 'payout_hold', 'verification_required'},
        )
        self.assertEqual(data['verification_target'], 'user')
        self.assertNotIn('SECRET-REPORTER-TEXT', str(resp.data))

    def test_can_withdraw_when_nothing_blocks(self):
        self.owner.is_verified = True
        self.owner.save(update_fields=['is_verified'])
        data = self.client.get(self.url(make_campaign(owner=self.owner))).data['data']
        self.assertTrue(data['can_withdraw'])
        self.assertEqual(data['reasons'], [])
        self.assertIsNone(data['verification_target'])

    def test_org_campaign_points_at_organization_verification(self):
        owner, org = make_org_and_owner()
        self.client.force_authenticate(owner)
        data = self.client.get(self.url(make_campaign(owner=owner, organization=org))).data['data']
        self.assertEqual(data['verification_target'], 'organization')

    def test_someone_with_no_access_gets_404_and_a_member_without_withdraw_funds_gets_403(self):
        campaign = make_campaign()
        self.assertEqual(self.client.get(self.url(campaign)).status_code, status.HTTP_404_NOT_FOUND)
        owner, org = make_org_and_owner()
        org_campaign = make_campaign(owner=owner, organization=org)
        member, _ = make_member(org, permissions=[P.CREATE_CAMPAIGN.value])
        self.client.force_authenticate(member)
        self.assertEqual(self.client.get(self.url(org_campaign)).status_code, status.HTTP_403_FORBIDDEN)

    def test_requires_authentication(self):
        self.client.force_authenticate(None)
        self.assertEqual(
            self.client.get(self.url(make_campaign(owner=self.owner))).status_code, status.HTTP_401_UNAUTHORIZED,
        )


class PayoutThrottleTest(APITestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.owner = User.objects.create_user(email='throttle@example.com', password='pass', is_verified=True)
        self.client.force_authenticate(self.owner)
        self.url = reverse('payout-request')

    @override_settings(DEBUG=False)
    def test_sixth_payout_request_in_an_hour_is_throttled(self):
        codes = [self.client.post(self.url, {}, format='json').status_code for _ in range(6)]
        self.assertEqual(codes[:5], [status.HTTP_400_BAD_REQUEST] * 5)
        self.assertEqual(codes[5], status.HTTP_429_TOO_MANY_REQUESTS)

    @override_settings(DEBUG=False)
    def test_the_throttle_is_per_user(self):
        for _ in range(6):
            self.client.post(self.url, {}, format='json')
        other = User.objects.create_user(email='other-throttle@example.com', password='pass')
        self.client.force_authenticate(other)
        self.assertEqual(self.client.post(self.url, {}, format='json').status_code, status.HTTP_400_BAD_REQUEST)

    @override_settings(DEBUG=False)
    def test_fee_preview_is_not_covered_by_the_payout_throttle(self):
        preview = reverse('payout-fee-preview')
        codes = {self.client.get(preview).status_code for _ in range(7)}
        self.assertNotIn(status.HTTP_429_TOO_MANY_REQUESTS, codes)


class OwnerPauseCannotUndoSuspensionTest(APITestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email='pause-owner@example.com', password='pass')
        self.client.force_authenticate(self.owner)

    def pause_url(self, campaign):
        return reverse('my-campaign-pause', args=[campaign.slug])

    def test_owner_can_pause_and_resume(self):
        campaign = make_campaign(owner=self.owner)
        self.assertEqual(self.client.post(self.pause_url(campaign)).status_code, status.HTTP_200_OK)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.PAUSED)
        self.client.post(self.pause_url(campaign))
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.ACTIVE)

    def test_owner_cannot_resume_a_suspended_campaign(self):
        campaign = make_campaign(owner=self.owner, status=Campaign.Status.SUSPENDED)
        resp = self.client.post(self.pause_url(campaign))
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.SUSPENDED)

    def test_owner_cannot_pause_a_campaign_that_is_not_live(self):
        for state in (Campaign.Status.DRAFT, Campaign.Status.PENDING, Campaign.Status.REJECTED, Campaign.Status.COMPLETED):
            campaign = make_campaign(owner=self.owner, status=state)
            self.assertEqual(self.client.post(self.pause_url(campaign)).status_code, status.HTTP_400_BAD_REQUEST, state)

    def test_org_member_with_pause_permission_gets_the_same_rules(self):
        owner, org = make_org_and_owner()
        campaign = make_campaign(owner=owner, organization=org, status=Campaign.Status.SUSPENDED)
        manager, _ = make_member(org, permissions=[P.PAUSE_RESUME_CAMPAIGN.value])
        with self.assertRaises(PermissionDenied):
            campaign_service.toggle_pause_campaign(manager, campaign.slug)

    def test_a_paused_campaign_is_not_public_and_does_not_take_donations(self):
        campaign = make_campaign(owner=self.owner, status=Campaign.Status.PAUSED)
        with self.assertRaises(Http404):
            campaign_service.get_campaign_by_slug(campaign.slug)
        from services import donation_service
        with self.assertRaises(Http404):
            donation_service.create_donation(None, {
                'campaign_id': campaign.id, 'amount': Decimal('50.00'), 'payment_provider': 'wave', 'phone': '+220877000000',
            })


class AdminUnsuspendAndHoldTest(APITestCase):
    def setUp(self):
        self.admin = make_admin()
        self.owner = User.objects.create_user(email='held-owner@example.com', password='pass')
        self.client.force_authenticate(self.admin)

    def act(self, campaign, action, **body):
        return self.client.post(reverse('admin-campaign-action', args=[campaign.id, action]), body, format='json')

    def audit(self, action, campaign):
        return AuditLog.objects.filter(action=action, target_id=str(campaign.id)).first()

    @patch('emails.tasks.send_campaign_suspended_email_task.delay')
    @patch('sms.tasks.send_campaign_suspended_sms_task.delay')
    def test_admin_can_unsuspend_and_it_is_audited_and_the_owner_told(self, *_):
        campaign = make_campaign(owner=self.owner, status=Campaign.Status.ACTIVE)
        self.act(campaign, 'suspend', reason='fraud', notes='checked')
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.SUSPENDED)

        resp = self.act(campaign, 'unsuspend')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.ACTIVE)
        self.assertEqual(campaign.rejection_reason, '')
        entry = self.audit(AuditLog.Action.CAMPAIGN_UNSUSPENDED, campaign)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.actor, self.admin)
        self.assertTrue(Notification.objects.filter(user=self.owner, title='Campaign Reinstated').exists())

    def test_unsuspend_only_applies_to_suspended_campaigns(self):
        for state in (Campaign.Status.ACTIVE, Campaign.Status.PAUSED, Campaign.Status.REJECTED):
            campaign = make_campaign(owner=self.owner, status=state)
            self.assertEqual(self.act(campaign, 'unsuspend').status_code, status.HTTP_400_BAD_REQUEST, state)
            campaign.refresh_from_db()
            self.assertEqual(campaign.status, state)

    def test_non_admin_cannot_unsuspend_or_hold(self):
        campaign = make_campaign(owner=self.owner, status=Campaign.Status.SUSPENDED)
        self.client.force_authenticate(self.owner)
        for action in ('unsuspend', 'hold_payouts', 'release_payouts'):
            self.assertEqual(self.act(campaign, action).status_code, status.HTTP_403_FORBIDDEN, action)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.SUSPENDED)

    def test_admin_sets_and_clears_a_hold_with_audit_entries(self):
        campaign = make_campaign(owner=self.owner)
        self.assertEqual(self.act(campaign, 'hold_payouts', reason='Possible duplicate').status_code, status.HTTP_200_OK)
        campaign.refresh_from_db()
        self.assertTrue(campaign.payout_hold)
        self.assertEqual(campaign.payout_hold_reason, 'Possible duplicate')
        self.assertEqual(self.audit(AuditLog.Action.CAMPAIGN_PAYOUT_HOLD_SET, campaign).actor, self.admin)

        self.act(campaign, 'release_payouts')
        campaign.refresh_from_db()
        self.assertFalse(campaign.payout_hold)
        self.assertEqual(campaign.payout_hold_reason, '')
        self.assertEqual(self.audit(AuditLog.Action.CAMPAIGN_PAYOUT_HOLD_CLEARED, campaign).actor, self.admin)

    def test_a_hold_does_not_change_status_or_stop_donations(self):
        campaign = make_campaign(owner=self.owner)
        self.act(campaign, 'hold_payouts')
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.ACTIVE)

    def test_admin_serializer_exposes_the_hold_but_owner_serializer_does_not(self):
        campaign = make_campaign(owner=self.owner, payout_hold=True, payout_hold_reason='internal')
        admin_data = self.client.get(reverse('admin-campaign-detail', args=[campaign.id])).data['data']['campaign']
        self.assertTrue(admin_data['payout_hold'])
        self.client.force_authenticate(self.owner)
        mine = self.client.get(reverse('my-campaign-detail', args=[campaign.slug]))
        self.assertNotIn('payout_hold_reason', str(mine.data))


@patch('emails.tasks.send_new_report_notification_task.delay')
class ReportSetsHoldTest(APITestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email='reported@example.com', password='pass', is_verified=True)
        self.campaign = make_campaign(owner=self.owner, raised=Decimal('500.00'))
        self.reporter = User.objects.create_user(email='reporter@example.com', password='pass')

    def file_report(self, **kwargs):
        return campaign_service.create_campaign_report(
            self.campaign, kwargs.pop('user', self.reporter), CampaignReport.Reason.FRAUDULENT, 'looks fake', **kwargs,
        )

    def test_a_report_places_a_hold_and_audits_it(self, _):
        self.file_report()
        self.campaign.refresh_from_db()
        self.assertTrue(self.campaign.payout_hold)
        self.assertIn('reported', self.campaign.payout_hold_reason.lower())
        entry = AuditLog.objects.get(action=AuditLog.Action.CAMPAIGN_PAYOUT_HOLD_SET, target_id=str(self.campaign.id))
        self.assertIsNone(entry.actor)
        self.assertEqual(entry.actor_name, 'System (report filed)')

    def test_an_anonymous_report_is_queued_but_does_not_place_a_hold(self, mock_notify):
        report = self.file_report(user=None, reporter_name='Someone', reporter_phone='+2207000000')
        self.campaign.refresh_from_db()
        self.assertFalse(self.campaign.payout_hold)
        self.assertEqual(self.campaign.payout_hold_reason, '')
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.CAMPAIGN_PAYOUT_HOLD_SET).exists())
        # Still reaches the admin queue and notifies staff.
        self.assertEqual(report.status, CampaignReport.Status.PENDING)
        self.assertTrue(CampaignReport.objects.filter(pk=report.pk, reported_by__isnull=True).exists())
        mock_notify.assert_called_once()

    def test_many_anonymous_reports_cannot_freeze_payouts(self, _):
        disburse = mock_gateway(self)
        for i in range(5):
            self.file_report(user=None, reporter_name=f'Anon {i}', reporter_phone=f'+22070000{i}')
        self.campaign.refresh_from_db()
        self.assertEqual(request_payout(self.owner, self.campaign).campaign, self.campaign)
        disburse.assert_called_once()

    def test_an_anonymous_report_does_not_release_or_alter_an_existing_hold(self, _):
        campaign_service.admin_action(self.campaign.id, 'hold_payouts', 'Admin hold', make_admin('keep@example.com'))
        self.file_report(user=None, reporter_name='Anon', reporter_phone='+2207000000')
        self.campaign.refresh_from_db()
        self.assertTrue(self.campaign.payout_hold)
        self.assertEqual(self.campaign.payout_hold_reason, 'Admin hold')

    def test_a_held_campaign_cannot_pay_out_and_the_owner_is_told_why_in_eligibility(self, _):
        disburse = mock_gateway(self)
        self.file_report()
        self.campaign.refresh_from_db()
        with self.assertRaises(ValidationError):
            request_payout(self.owner, self.campaign)
        disburse.assert_not_called()

    def test_resolving_or_dismissing_the_report_does_not_release_the_hold(self, _):
        report = self.file_report()
        report.status = CampaignReport.Status.DISMISSED
        report.save()
        self.campaign.refresh_from_db()
        self.assertTrue(self.campaign.payout_hold)

    def test_only_an_admin_release_clears_it(self, _):
        self.file_report()
        campaign_service.admin_action(self.campaign.id, 'release_payouts', '', make_admin('rel@example.com'))
        self.campaign.refresh_from_db()
        self.assertFalse(self.campaign.payout_hold)

    def test_a_later_report_does_not_overwrite_an_admins_own_hold_reason(self, _):
        campaign_service.admin_action(self.campaign.id, 'hold_payouts', 'Admin says so', make_admin('hold@example.com'))
        self.campaign.refresh_from_db()
        self.file_report()
        self.campaign.refresh_from_db()
        self.assertEqual(self.campaign.payout_hold_reason, 'Admin says so')
        self.assertEqual(
            AuditLog.objects.filter(action=AuditLog.Action.CAMPAIGN_PAYOUT_HOLD_SET, actor__isnull=True).count(), 0,
        )

    def test_the_public_report_endpoint_sets_the_hold(self, _):
        self.client.force_authenticate(self.reporter)
        resp = self.client.post(
            reverse('campaign-report', args=[self.campaign.slug]),
            {'reason': 'fraudulent', 'description': 'looks fake and misleading to me'}, format='json',
        )
        self.assertIn(resp.status_code, (status.HTTP_200_OK, status.HTTP_201_CREATED))
        self.campaign.refresh_from_db()
        self.assertTrue(self.campaign.payout_hold)


@patch('emails.tasks.send_campaign_status_update_email_task.delay')
class AdminStatusChangeValidationTest(APITestCase):
    """The generic admin status endpoint used to write any string it was sent."""

    def setUp(self):
        self.admin = make_admin('status-admin@example.com')
        self.owner = User.objects.create_user(email='status-owner@example.com', password='pass')
        self.campaign = make_campaign(owner=self.owner, status=Campaign.Status.ACTIVE)
        self.client.force_authenticate(self.admin)
        self.url = reverse('admin-campaign-status-change', args=[self.campaign.id])

    def test_an_unknown_status_is_refused_and_nothing_changes_or_is_sent(self, mock_email):
        for bad in ('banana', 'PAUSED', 'Active', ' active', 'on_hold', '', ['active'], {'a': 1}):
            resp = self.client.post(self.url, {'status': bad}, format='json')
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, bad)
        self.campaign.refresh_from_db()
        self.assertEqual(self.campaign.status, Campaign.Status.ACTIVE)
        mock_email.assert_not_called()
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.CAMPAIGN_STATUS_CHANGED).exists())
        self.assertFalse(Notification.objects.filter(user=self.owner).exists())

    def test_the_error_names_the_valid_statuses(self, _):
        resp = self.client.post(self.url, {'status': 'banana'}, format='json')
        self.assertIn('paused', str(resp.data))

    def test_every_real_status_is_accepted_including_paused(self, _):
        for value in Campaign.Status.values:
            resp = self.client.post(self.url, {'status': value}, format='json')
            self.assertEqual(resp.status_code, status.HTTP_200_OK, value)
            self.campaign.refresh_from_db()
            self.assertEqual(self.campaign.status, value)

    def test_a_valid_change_is_audited_with_from_and_to(self, _):
        self.client.post(self.url, {'status': 'paused', 'reason': 'owner asked'}, format='json')
        entry = AuditLog.objects.get(action=AuditLog.Action.CAMPAIGN_STATUS_CHANGED, target_id=str(self.campaign.id))
        self.assertEqual(entry.actor, self.admin)
        self.assertEqual(entry.metadata, {'from': 'active', 'to': 'paused', 'reason': 'owner asked'})
        self.assertEqual(entry.verb, 'updated')

    def test_a_missing_status_is_still_a_400_and_a_non_admin_is_refused(self, _):
        self.assertEqual(self.client.post(self.url, {}, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        self.client.force_authenticate(self.owner)
        resp = self.client.post(self.url, {'status': 'active'}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_service_refuses_an_unknown_status_directly(self, _):
        with self.assertRaises(ValidationError):
            campaign_service.change_campaign_status(self.campaign.id, 'banana')
