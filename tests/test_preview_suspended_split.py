"""Dry run for the SUSPENDED -> PAUSED data migration (security plan D6):
`preview_suspended_split` only reads, and doesn't depend on the PAUSED
status or the payout_hold fields, so it can run before they exist."""
from io import StringIO

from django.core.management import call_command
from rest_framework.test import APITestCase

from apps.audit.models import AuditLog
from apps.campaigns.management.commands.preview_suspended_split import classify_suspended_campaigns
from apps.campaigns.models import Campaign
from apps.notifications.models import Notification
from apps.users.models import User
from tests.test_payments import make_campaign


def make_admin(email='split-admin@example.com'):
    return User.objects.create_user(email=email, password='pass', role=User.Role.ADMIN)


class PreviewSuspendedSplitTest(APITestCase):
    """The dry-run for the SUSPENDED -> PAUSED data migration (decision D6)."""

    def setUp(self):
        self.owner = User.objects.create_user(email='split-owner@example.com', password='pass')
        self.admin = make_admin()

    def suspended(self, title, **kwargs):
        return make_campaign(owner=self.owner, title=title, status=Campaign.Status.SUSPENDED, **kwargs)

    def audit_unpublish(self, campaign, actor):
        AuditLog.objects.create(
            actor=actor, actor_name=actor.full_name, actor_email=actor.email,
            action=AuditLog.Action.CAMPAIGN_UNPUBLISHED, target_type='Campaign',
            target_id=str(campaign.id), description='x',
        )

    def test_grouping_follows_the_three_signals(self):
        with_notes = self.suspended('Notes one', admin_notes='fraud ring')
        with_reason = self.suspended('Reason one', rejection_reason='misleading')
        with_audit = self.suspended('Audit one')
        self.audit_unpublish(with_audit, self.admin)
        owner_audit_only = self.suspended('Owner paused')
        self.audit_unpublish(owner_audit_only, self.owner)
        nothing = self.suspended('Nothing')
        make_campaign(owner=self.owner, title='Active one')

        stay, paused = classify_suspended_campaigns()
        self.assertEqual({r['title'] for r in stay}, {'Notes one', 'Reason one', 'Audit one'})
        self.assertEqual({r['title'] for r in paused}, {'Owner paused', 'Nothing'})
        by_title = {r['title']: r for r in stay}
        self.assertEqual(by_title['Notes one']['evidence'], ['admin_notes'])
        self.assertEqual(by_title['Reason one']['evidence'], ['rejection_reason'])
        self.assertEqual(by_title['Audit one']['evidence'], ['admin audit entry'])

    def test_whitespace_only_notes_are_not_evidence(self):
        self.suspended('Blank notes', admin_notes='   ', rejection_reason='\n')
        stay, paused = classify_suspended_campaigns()
        self.assertEqual((len(stay), len(paused)), (0, 1))

    def test_the_command_prints_both_groups_and_changes_nothing(self):
        kept = self.suspended('Kept', admin_notes='fraud')
        flipped = self.suspended('Flipped')
        Notification.objects.create(
            user=self.owner, notification_type=Notification.Type.CAMPAIGN_SUSPENDED,
            title='Campaign Suspended', message='Your campaign "Flipped" has been suspended.',
        )
        out = StringIO()
        call_command('preview_suspended_split', stdout=out)
        text = out.getvalue()
        self.assertIn('STAY SUSPENDED (1)', text)
        self.assertIn('BECOME PAUSED (1)', text)
        self.assertIn(kept.slug, text)
        self.assertIn(flipped.slug, text)
        self.assertIn('Review these before migrating', text)
        self.assertIn('Nothing was changed.', text)
        for c in (kept, flipped):
            c.refresh_from_db()
            self.assertEqual(c.status, Campaign.Status.SUSPENDED)
        self.assertEqual(Campaign.objects.filter(status='paused').count(), 0)

    def test_the_command_runs_with_no_suspended_campaigns(self):
        out = StringIO()
        call_command('preview_suspended_split', stdout=out)
        self.assertIn('Total SUSPENDED: 0', out.getvalue())
