"""Dry run for the SUSPENDED -> PAUSED data migration (security plan D6).

Before PAUSED existed, an owner pausing their own campaign set it to
SUSPENDED, so today's SUSPENDED rows are a mix of real admin suspensions and
owner pauses. The migration keeps a row SUSPENDED when there is evidence an
admin did it, and turns the rest into PAUSED. This command only READS: it
prints both groups and the evidence for each row so they can be reviewed on
the real data before the migration is written and run.

Evidence that an admin suspended it (any one is enough):
  - admin_notes is not empty
  - rejection_reason is not empty (admin_action('suspend') stores the owner-facing reason there)
  - an AuditLog 'campaign.unpublished' entry on the campaign whose actor is a
    staff account (owner pauses also log 'campaign.unpublished', so the
    actor has to be checked)

Also printed, for information only (does not affect the grouping): whether
the owner was sent a "Campaign Suspended" notification, which both the
suspend action and the generic admin status-change endpoint create. A row
that has it but no evidence above would be turned into PAUSED by the rule,
so those rows are listed separately for a manual decision.
"""
from django.core.management.base import BaseCommand

from apps.audit.models import AuditLog
from apps.campaigns.models import Campaign
from apps.notifications.models import Notification


def classify_suspended_campaigns():
    """Returns (stay_suspended, become_paused): lists of dicts, one per campaign."""
    stay, paused = [], []
    campaigns = Campaign.objects.filter(status=Campaign.Status.SUSPENDED).select_related('owner', 'organization')
    for campaign in campaigns.order_by('created_at'):
        evidence = []
        if (campaign.admin_notes or '').strip():
            evidence.append('admin_notes')
        if (campaign.rejection_reason or '').strip():
            evidence.append('rejection_reason')

        admin_audit = AuditLog.objects.filter(
            action=AuditLog.Action.CAMPAIGN_UNPUBLISHED,
            target_type='Campaign', target_id=str(campaign.pk),
        ).select_related('actor')
        for entry in admin_audit:
            actor = entry.actor
            # Staff = an admin or moderator (or Django staff/superuser); the
            # campaign's own owner or an org member pausing it does not count.
            if actor is not None and actor.pk != campaign.owner_id and (
                actor.is_moderator or actor.is_staff or actor.is_superuser
            ):
                evidence.append('admin audit entry')
                break

        had_notice = Notification.objects.filter(
            user_id=campaign.owner_id, notification_type=Notification.Type.CAMPAIGN_SUSPENDED,
            message__contains=campaign.title,
        ).exists()

        row = {
            'id': str(campaign.pk), 'slug': campaign.slug, 'title': campaign.title,
            'owner': campaign.owner.email,
            'organization': campaign.organization.organization_name if campaign.organization_id and campaign.organization else '',
            'raised': campaign.raised, 'evidence': evidence, 'had_suspension_notice': had_notice,
            'updated_at': campaign.updated_at,
        }
        (stay if evidence else paused).append(row)
    return stay, paused


class Command(BaseCommand):
    help = 'Read-only: list which SUSPENDED campaigns would stay SUSPENDED and which would become PAUSED.'

    def handle(self, *args, **options):
        stay, paused = classify_suspended_campaigns()

        self.stdout.write(self.style.MIGRATE_HEADING(f'STAY SUSPENDED ({len(stay)})  -- evidence an admin did it'))
        for r in stay:
            self._print_row(r)

        self.stdout.write('')
        self.stdout.write(self.style.MIGRATE_HEADING(f'BECOME PAUSED ({len(paused)})  -- no admin evidence'))
        for r in paused:
            self._print_row(r)

        flagged = [r for r in paused if r['had_suspension_notice']]
        self.stdout.write('')
        if flagged:
            self.stdout.write(self.style.WARNING(
                f'{len(flagged)} of the PAUSED group were sent a "Campaign Suspended" notification, so an admin may '
                'have suspended them through the generic status endpoint (which records no notes or audit entry). '
                'Review these before migrating:'
            ))
            for r in flagged:
                self.stdout.write(f'  ! {r["slug"]}  ({r["owner"]})')
        self.stdout.write(
            f'Total SUSPENDED: {len(stay) + len(paused)}  |  stay SUSPENDED: {len(stay)}  |  become PAUSED: {len(paused)}'
        )
        self.stdout.write('Nothing was changed.')

    def _print_row(self, r):
        org = f' org="{r["organization"]}"' if r['organization'] else ''
        evidence = ', '.join(r['evidence']) if r['evidence'] else '-'
        notice = ' notice-sent' if r['had_suspension_notice'] else ''
        self.stdout.write(
            f'  {r["id"]}  {r["slug"]}  "{r["title"]}"  owner={r["owner"]}{org}  '
            f'raised=D{r["raised"]}  evidence=[{evidence}]{notice}  last_update={r["updated_at"]:%Y-%m-%d}'
        )
