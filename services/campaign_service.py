import logging
import random
import uuid
from django.core.exceptions import PermissionDenied
from django.utils import timezone
from django.db import models, transaction
from django.shortcuts import get_object_or_404
from rest_framework.response import Response
from rest_framework import status
from rest_framework.exceptions import ValidationError as DRFValidationError

logger = logging.getLogger(__name__)


def success_response(data, message='Success.', status_code=status.HTTP_200_OK):
    return Response({'success': True, 'message': message, 'data': data}, status=status_code)


def error_response(message, errors=None, status_code=status.HTTP_400_BAD_REQUEST):
    return Response({'success': False, 'message': message, 'errors': errors or {}}, status=status_code)


def get_categories():
    from apps.campaigns.models import Category
    from apps.donations.models import Donation
    return Category.objects.filter(is_active=True).annotate(
        total_donated=models.Sum(
            'campaigns__donations__amount',
            filter=models.Q(campaigns__donations__status=Donation.Status.PAID),
        )
    ).order_by(models.F('total_donated').desc(nulls_last=True), 'name')


def get_public_campaigns(filters=None):
    from apps.campaigns.models import Campaign
    qs = Campaign.objects.filter(status__in=[Campaign.Status.ACTIVE, Campaign.Status.APPROVED]).select_related('owner', 'category')

    if filters:
        if filters.get('category'):
            qs = qs.filter(category__slug=filters['category'])
        if filters.get('region'):
            qs = qs.filter(region=filters['region'])
        if filters.get('search'):
            q = filters['search']
            qs = qs.filter(
                models.Q(title__icontains=q)
                | models.Q(short_description__icontains=q)
                | models.Q(beneficiary__icontains=q)
            )
        if filters.get('urgent'):
            qs = qs.filter(is_urgent=True)
        if filters.get('owner'):
            # is_anonymous=False here too - an anonymous campaign must never
            # be reachable via its owner's id, or that defeats the whole
            # point of the campaign's own anonymity setting.
            qs = qs.filter(owner_id=filters['owner'], is_anonymous=False)

    return qs.order_by('-is_featured', '-created_at')


def get_featured_campaigns():
    from apps.campaigns.models import Campaign
    visible = [Campaign.Status.ACTIVE, Campaign.Status.APPROVED]
    qs = Campaign.objects.filter(status__in=visible).select_related('owner', 'category')
    featured = list(qs.filter(is_featured=True).order_by('-approved_at')[:4])
    if len(featured) < 4:
        seen = {c.pk for c in featured}
        extra = qs.filter(is_urgent=True).exclude(pk__in=seen).order_by('-created_at')[:4 - len(featured)]
        featured += list(extra)
    if len(featured) < 4:
        seen = {c.pk for c in featured}
        extra = qs.exclude(pk__in=seen).order_by('-created_at')[:4 - len(featured)]
        featured += list(extra)
    return featured


# Priority weights for the homepage hero pick, strictly ordered per product
# spec: verified owner > urgent > disaster relief > medical/health. Powers
# of 2 are deliberate, not just "biggish numbers" -- they guarantee that
# rank ordering, e.g. a verified-only campaign (8) always outweighs a
# campaign matching every criterion below it combined (4+2+1=7), so the
# *order* holds even when campaigns satisfy different combinations of
# criteria, not just "verified counts for more on average."
HERO_WEIGHT_VERIFIED_OWNER = 8
HERO_WEIGHT_URGENT = 4
HERO_WEIGHT_DISASTER_CATEGORY = 2
HERO_WEIGHT_MEDICAL_CATEGORY = 1
HERO_WEIGHT_BASE = 1  # every eligible campaign gets a nonzero chance
HERO_CATEGORY_SLUGS = {'disaster': HERO_WEIGHT_DISASTER_CATEGORY, 'medical': HERO_WEIGHT_MEDICAL_CATEGORY}


def _hero_weight(campaign):
    weight = HERO_WEIGHT_BASE
    if campaign.owner.is_verified:
        weight += HERO_WEIGHT_VERIFIED_OWNER
    if campaign.is_urgent:
        weight += HERO_WEIGHT_URGENT
    if campaign.category_id and campaign.category.slug in HERO_CATEGORY_SLUGS:
        weight += HERO_CATEGORY_SLUGS[campaign.category.slug]
    return weight


def get_hero_campaign():
    """Weighted-random pick for the homepage hero card.

    Not the same list get_featured_campaigns() returns (that's a curated/
    fallback grid shown elsewhere on the homepage) -- this is a single
    campaign, re-rolled on every call rather than cached or deterministic,
    so reloading the homepage (as the same visitor or a different one) can
    surface a different eligible campaign each time. "Prioritize" here means
    weighted odds, not a fixed sort: a campaign matching more/higher-ranked
    criteria is more *likely* to come up, not guaranteed to, which is what
    keeps the hero varied instead of freezing on one campaign indefinitely.
    """
    from apps.campaigns.models import Campaign
    visible = [Campaign.Status.ACTIVE, Campaign.Status.APPROVED]
    campaigns = list(
        Campaign.objects.filter(status__in=visible).select_related('owner', 'category')
    )
    if not campaigns:
        return None
    weights = [_hero_weight(c) for c in campaigns]
    return random.choices(campaigns, weights=weights, k=1)[0]


def get_campaign_by_slug(slug):
    from apps.campaigns.models import Campaign
    return get_object_or_404(
        Campaign.objects.select_related('owner', 'category').prefetch_related('images', 'updates'),
        slug=slug,
        status__in=[
            Campaign.Status.ACTIVE,
            Campaign.Status.APPROVED,
            Campaign.Status.COMPLETED,
            Campaign.Status.EXPIRED,
            Campaign.Status.PENDING,
        ],
    )


def record_view(slug):
    """Increment views_count for a publicly-visible campaign by slug, and
    return it (or None for an unknown/non-public slug) so the caller can
    fire a campaign_viewed analytics event alongside - see
    apps.events.models.Event. This is a product-engagement signal, not an
    admin-worthy action, so it deliberately never touches apps.audit.

    Called explicitly by the frontend when the public campaign detail page
    is actually viewed - kept separate from CampaignDetailView's GET so
    other pages that happen to reuse the same campaign-fetch hook (donate,
    donate-success) don't inflate the count as a side effect of fetching data.
    Silently no-ops for an unknown/non-public slug rather than raising, since
    a dropped view-tracking beacon shouldn't surface as a user-facing error.
    """
    from apps.campaigns.models import Campaign
    public_statuses = [
        Campaign.Status.ACTIVE, Campaign.Status.APPROVED,
        Campaign.Status.COMPLETED, Campaign.Status.EXPIRED, Campaign.Status.PENDING,
    ]
    updated = Campaign.objects.filter(slug=slug, status__in=public_statuses).update(
        views_count=models.F('views_count') + 1,
    )
    if not updated:
        return None
    return Campaign.objects.filter(slug=slug).first()


def get_owner_campaigns(user):
    """Every campaign this user can manage: their own individual campaigns
    (organization=None), plus every campaign belonging to an organization
    they're a member of -- not just ones they personally created. Name kept
    for compat with existing call sites; "owner" now really means "has
    access to manage," see get_owner_campaign's required_permission for how
    specific *actions* are gated beyond that."""
    from django.db.models import Q
    from apps.campaigns.models import Campaign
    from apps.organizations.models import OrganizationMembership
    org_ids = OrganizationMembership.objects.filter(user=user).values_list('organization_id', flat=True)
    return Campaign.objects.filter(
        Q(owner=user, organization__isnull=True) | Q(organization_id__in=org_ids)
    ).select_related('category').order_by('-created_at')


def get_owner_campaign(user, slug, required_permission=None):
    """Fetches a campaign this user can act on. Individual campaign
    (organization=None): only the creator (`owner`) qualifies, full stop --
    required_permission is irrelevant there, identical to the pre-org-model
    behavior. Org-owned campaign: the acting user must currently be a
    member, and if required_permission is given (one of
    apps.organizations.permissions.OrganizationPermission), their role must
    grant it -- otherwise PermissionDenied, distinct from "campaign doesn't
    exist/isn't yours" (Http404), so the frontend can tell a member "you
    don't have permission" instead of a confusing not-found.
    """
    from apps.campaigns.models import Campaign
    from services.organization_service import check_campaign_access

    campaign = get_object_or_404(Campaign, slug=slug)
    check_campaign_access(user, campaign, required_permission)
    return campaign


def create_campaign(user, validated_data, organization=None):
    from decimal import Decimal
    from apps.campaigns.models import Campaign, Category
    category_id = validated_data.pop('category_id', None)
    category = None
    if category_id:
        category = Category.objects.filter(id=category_id).first()

    # `goal` has no model-level default and isn't nullable, so it needs an
    # explicit placeholder when the "Campaign Info" step (all this is
    # called with now) doesn't send one yet -- 0 reads as "not set" to
    # launch_campaign's own completeness check just as well as None would.
    goal = validated_data.pop('goal', None)

    # Status is deliberately left unset here -- the model's own default
    # (Campaign.Status.DRAFT) applies. A campaign only becomes ACTIVE via
    # an explicit launch_campaign() call below, once it's actually
    # complete; creation itself only needs the "Campaign Info" step's
    # fields (title/category/region/beneficiary/...), not story/goal/cover
    # image, which get filled in afterward via ordinary PATCH updates.
    campaign = Campaign.objects.create(
        owner=user,
        organization=organization,
        category=category,
        goal=goal if goal is not None else Decimal('0'),
        **validated_data,
    )
    return campaign


def update_campaign(campaign, validated_data):
    from apps.campaigns.models import Category
    category_id = validated_data.pop('category_id', None)
    if category_id is not None:
        campaign.category = Category.objects.filter(id=category_id).first()

    for attr, value in validated_data.items():
        setattr(campaign, attr, value)
    campaign.save()
    return campaign


def toggle_pause_campaign(user, slug):
    from apps.campaigns.models import Campaign
    from apps.organizations.permissions import OrganizationPermission
    campaign = get_owner_campaign(user, slug, required_permission=OrganizationPermission.PAUSE_RESUME_CAMPAIGN)
    # Owners flip only ACTIVE <-> PAUSED. SUSPENDED is an admin decision and
    # only admin_action('unsuspend') lifts it -- before PAUSED existed an
    # owner pause *was* SUSPENDED, so an owner could undo a real suspension.
    if campaign.status == Campaign.Status.ACTIVE:
        campaign.status = Campaign.Status.PAUSED
    elif campaign.status == Campaign.Status.PAUSED:
        campaign.status = Campaign.Status.ACTIVE
    elif campaign.status == Campaign.Status.SUSPENDED:
        raise PermissionDenied('This campaign was suspended by an administrator and can only be reinstated by them.')
    else:
        raise DRFValidationError('Only active or paused campaigns can be toggled.')
    campaign.save(update_fields=['status'])
    return campaign


def launch_campaign(user, slug):
    """The one manual, explicit "go live" action -- a campaign created via
    create_campaign() starts DRAFT and stays DRAFT (however long the owner
    takes filling in the setup stepper's remaining steps: story, images,
    goal/deadline) until this is called. Re-validates completeness
    server-side rather than trusting the frontend stepper's own client-side
    checks -- the length thresholds below intentionally match
    CampaignForm.jsx's existing validation (short_description >=30, story
    >=100) so the two never disagree. Deadline is deliberately NOT
    required -- open-ended campaigns are a real, already-supported feature.
    """
    from rest_framework.exceptions import ValidationError
    from apps.campaigns.models import Campaign
    from apps.organizations.permissions import OrganizationPermission

    campaign = get_owner_campaign(user, slug, required_permission=OrganizationPermission.EDIT_CAMPAIGN)
    if campaign.status != Campaign.Status.DRAFT:
        raise ValidationError('Only draft campaigns can be launched.')

    errors = {}
    if not campaign.short_description or len(campaign.short_description) < 30:
        errors['short_description'] = 'Add a short description (at least 30 characters) before launching.'
    if not campaign.story or len(campaign.story) < 100:
        errors['story'] = 'Your story needs at least 100 characters before launching.'
    if not campaign.goal or campaign.goal <= 0:
        errors['goal'] = 'Set a fundraising goal before launching.'
    # Cover photo is deliberately NOT required -- CampaignCard.jsx/
    # CampaignDetailView.jsx already render a gradient placeholder
    # (campaign.gradient) when cover_image_url is null, so a campaign
    # without one still displays fine; there's no reason to block launch
    # over it.
    if errors:
        raise ValidationError(errors)

    campaign.status = Campaign.Status.ACTIVE
    campaign.approved_at = timezone.now()
    campaign.save(update_fields=['status', 'approved_at'])
    return campaign


def delete_campaign(campaign):
    if campaign.status not in (campaign.Status.DRAFT, campaign.Status.REJECTED):
        raise ValueError('Only draft or rejected campaigns can be deleted.')
    # SEC-39: never delete a campaign that has money history. `campaign.delete()`
    # would cascade away its donations and payouts (and, via them, the audit
    # trail the ledger points at).
    if campaign.donations.exists() or campaign.payouts.exists():
        raise DRFValidationError('This campaign has donations or payouts and cannot be deleted.')
    campaign.delete()


def upload_cover(campaign, image_file):
    if not image_file:
        raise ValueError('No image provided.')
    from services.image_compression import process_image
    campaign.cover_image = process_image(image_file, profile='campaign_cover')
    campaign.save(update_fields=['cover_image'])
    return campaign


def update_campaign_media(campaign, cover_file=None, gallery_files=None):
    from apps.campaigns.models import Campaign, CampaignImage
    from django.db.models import Max
    from services.image_compression import process_image

    from services.image_compression import check_file_count
    check_file_count(gallery_files)

    if cover_file:
        compressed_cover = process_image(cover_file, profile='campaign_cover')
        campaign.cover_image = compressed_cover
        campaign.save(update_fields=['cover_image'])
        campaign.images.filter(is_cover=True).delete()
        CampaignImage.objects.create(
            campaign=campaign,
            image=compressed_cover,
            order=0,
            is_cover=True,
        )

    if gallery_files:
        max_order = campaign.images.filter(is_cover=False).aggregate(
            m=Max('order')
        )['m'] or 0
        for i, f in enumerate(gallery_files, start=1):
            CampaignImage.objects.create(
                campaign=campaign,
                image=process_image(f, profile='campaign_gallery'),
                order=max_order + i,
                is_cover=False,
            )

    return get_object_or_404(
        Campaign.objects.prefetch_related('images', 'updates').select_related('category'),
        pk=campaign.pk,
    )


def delete_campaign_image(user, slug, image_id):
    from apps.campaigns.models import Campaign, CampaignImage
    from apps.organizations.permissions import OrganizationPermission
    campaign = get_owner_campaign(user, slug, required_permission=OrganizationPermission.EDIT_CAMPAIGN)
    image = get_object_or_404(CampaignImage, pk=image_id, campaign=campaign)
    image.delete()
    return get_object_or_404(
        Campaign.objects.prefetch_related('images', 'updates').select_related('category'),
        pk=campaign.pk,
    )


def add_campaign_update(campaign, user, title, content, images=None):
    from apps.campaigns.models import CampaignUpdate, CampaignUpdateImage
    from services.image_compression import process_image
    from services.image_compression import check_file_count
    check_file_count(images)
    update = CampaignUpdate.objects.create(
        campaign=campaign,
        posted_by=user,
        title=title,
        content=content,
    )

    if images:
        for idx, image in enumerate(images):
            CampaignUpdateImage.objects.create(
                update=update,
                image=process_image(image, profile='campaign_update'),
                order=idx,
            )

    _notify_donors_of_update(campaign, update)
    return update


def update_campaign_update(campaign, update_id, user, title=None, content=None, images=None, images_to_remove=None):
    from apps.campaigns.models import CampaignUpdate, CampaignUpdateImage
    from django.shortcuts import get_object_or_404
    from services.image_compression import check_file_count, process_image
    check_file_count(images)
    update = get_object_or_404(CampaignUpdate, id=update_id, campaign=campaign)
    if update.posted_by != user:
        raise PermissionError('You can only edit your own updates.')

    if title is not None:
        update.title = title
    if content is not None:
        update.content = content
    update.save()

    if images_to_remove:
        CampaignUpdateImage.objects.filter(id__in=images_to_remove, update=update).delete()

    if images:
        current_max_order = update.images.aggregate(max_order=models.Max('order'))['max_order'] or -1
        for idx, image in enumerate(images):
            CampaignUpdateImage.objects.create(
                update=update,
                image=process_image(image, profile='campaign_update'),
                order=current_max_order + idx + 1,
            )

    return update


def delete_campaign_update(campaign, update_id, user):
    from apps.campaigns.models import CampaignUpdate
    from django.shortcuts import get_object_or_404
    update = get_object_or_404(CampaignUpdate, id=update_id, campaign=campaign)
    if update.posted_by != user:
        raise PermissionError('You can only delete your own updates.')
    update.delete()


def _notify_donors_of_update(campaign, update):
    from apps.donations.models import Donation
    from apps.notifications.models import Notification
    # Donation's default ordering (-created_at) leaks into a
    # .values_list().distinct() query -- Django adds created_at to the
    # SELECT DISTINCT list to satisfy the implied ORDER BY, so this was
    # deduping on (donor_id, created_at) instead of donor_id alone, and a
    # donor with more than one paid donation got notified once per donation.
    # set() in Python is always correct regardless of DB backend/ordering.
    donor_users = set(
        Donation.objects.filter(campaign=campaign, status=Donation.Status.PAID, donor__isnull=False)
        .values_list('donor', flat=True)
    )
    notifications = [
        Notification(
            user_id=uid,
            notification_type=Notification.Type.CAMPAIGN_UPDATE,
            title=f'Update: {campaign.title}',
            message=update.title,
            link=f'/campaigns/{campaign.slug}',
        )
        for uid in donor_users
    ]
    if notifications:
        Notification.objects.bulk_create(notifications)


def create_campaign_report(campaign, user, reason, description, reporter_name='', reporter_phone=''):
    from apps.campaigns.models import CampaignReport

    if user:
        report, created = CampaignReport.objects.update_or_create(
            campaign=campaign,
            reported_by=user,
            defaults={
                'reason': reason,
                'description': description,
                'status': CampaignReport.Status.PENDING,
            },
        )
    else:
        report = CampaignReport.objects.create(
            campaign=campaign,
            reason=reason,
            description=description,
            reporter_name=reporter_name,
            reporter_phone=reporter_phone,
            status=CampaignReport.Status.PENDING,
        )
        created = True

    # Only a signed-in reporter freezes payouts. An anonymous report still
    # lands in the admin queue, but anyone could file those in bulk to lock a
    # campaign's money, so it can't trigger the hold on its own.
    if user:
        _hold_payouts_for_report(campaign, report, user)

    if created:
        from emails.tasks import send_new_report_notification_task
        send_new_report_notification_task.delay(str(report.id))

    return report


def _hold_payouts_for_report(campaign, report, reporter):
    """An open report freezes payouts until an admin looks at it. Only an
    admin releases the hold (admin_action 'release_payouts') -- resolving or
    dismissing the report does not, since a report can be dismissed in bulk
    and the hold may also have been placed for a different reason. Conditional
    UPDATE so it can't race request_payout's select_for_update() and never
    overwrites an admin's own hold reason."""
    from apps.campaigns.models import Campaign
    import services.audit_service as audit_service
    from apps.audit.models import AuditLog

    reason = f'Automatic: campaign reported ({report.get_reason_display()}); awaiting admin review.'
    changed = Campaign.objects.filter(pk=campaign.pk, payout_hold=False).update(
        payout_hold=True, payout_hold_reason=reason,
    )
    if changed:
        campaign.payout_hold, campaign.payout_hold_reason = True, reason
        audit_service.log(
            None, AuditLog.Action.CAMPAIGN_PAYOUT_HOLD_SET, campaign,
            f'Payouts held on campaign "{campaign.title}" after a report was filed',
            actor_name='System (report filed)',
            metadata={'report_id': str(report.id), 'reason': report.reason},
        )


def get_all_campaigns(params=None):
    from apps.campaigns.models import Campaign
    # AdminCampaignListSerializer only needs category (for category_name) --
    # owner was only ever needed by the old, heavier serializer this feeds.
    qs = Campaign.objects.select_related('category').order_by('-created_at')
    if params:
        s = params.get('status')
        if s:
            qs = qs.filter(status=s)
        owner_id = params.get('owner')
        if owner_id:
            qs = qs.filter(owner_id=owner_id)
        organization_id = params.get('organization')
        if organization_id:
            qs = qs.filter(organization_id=organization_id)
        q = params.get('search')
        if q:
            qs = qs.filter(
                models.Q(title__icontains=q)
                | models.Q(owner__email__icontains=q)
                | models.Q(beneficiary__icontains=q)
                | models.Q(region__icontains=q)
            )
    return qs


def get_public_platform_stats():
    """Real trust-badge stats for the public homepage - no fabricated numbers."""
    from django.utils import timezone
    from datetime import timedelta
    from apps.campaigns.models import Campaign
    from apps.donations.models import Donation

    ever_public = [
        Campaign.Status.ACTIVE, Campaign.Status.APPROVED,
        Campaign.Status.COMPLETED, Campaign.Status.EXPIRED, Campaign.Status.SUSPENDED,
        Campaign.Status.PAUSED,
    ]
    campaigns = Campaign.objects.filter(status__in=ever_public)

    agg = campaigns.aggregate(
        total_raised=models.Sum('raised'),
        total=models.Count('id'),
        funded=models.Count('id', filter=models.Q(raised__gte=models.F('goal'))),
        fundraisers=models.Count('owner', distinct=True),
    )

    paid_donations = Donation.objects.filter(status=Donation.Status.PAID, campaign__status__in=ever_public)
    # Count(..., distinct=True) rather than .values('donor').distinct().count()
    # -- the latter silently inflates this count, since Donation's default
    # ordering (-created_at) gets pulled into the SELECT DISTINCT list to
    # satisfy the implied ORDER BY, so it was really deduping on
    # (donor_id, created_at) instead of donor_id alone (same bug fixed in
    # _notify_donors_of_update above).
    known_donors = paid_donations.filter(donor__isnull=False).aggregate(
        c=models.Count('donor', distinct=True),
    )['c'] or 0
    guest_donations = paid_donations.filter(donor__isnull=True).count()

    week_ago = timezone.now() - timedelta(days=7)
    total_raised_this_week = paid_donations.filter(created_at__gte=week_ago).aggregate(
        total=models.Sum('amount'),
    )['total'] or 0

    total = agg['total'] or 0
    success_rate = round((agg['funded'] or 0) / total * 100) if total else 0

    return {
        'total_raised': agg['total_raised'] or 0,
        'total_raised_this_week': total_raised_this_week,
        'active_campaigns': campaigns.filter(status=Campaign.Status.ACTIVE).count(),
        'fundraisers_count': agg['fundraisers'] or 0,
        'donors_count': known_donors + guest_donations,
        'success_rate': success_rate,
    }


def get_campaign_stats():
    from apps.campaigns.models import Campaign
    counts = {row['status']: row['count'] for row in Campaign.objects.values('status').annotate(count=models.Count('id'))}
    return {
        'total_campaigns': sum(counts.values()),
        'active_campaigns': counts.get(Campaign.Status.ACTIVE, 0),
        'pending_campaigns': counts.get(Campaign.Status.PENDING, 0),
        'completed_campaigns': counts.get(Campaign.Status.COMPLETED, 0),
        'expired_campaigns': counts.get(Campaign.Status.EXPIRED, 0),
    }


def get_campaign_report_stats():
    from apps.campaigns.models import CampaignReport
    counts = {row['status']: row['count'] for row in CampaignReport.objects.values('status').annotate(count=models.Count('id'))}
    return {
        'total_reports': sum(counts.values()),
        'pending_reports': counts.get(CampaignReport.Status.PENDING, 0),
        'investigating_reports': counts.get(CampaignReport.Status.INVESTIGATING, 0),
        'resolved_reports': counts.get(CampaignReport.Status.RESOLVED, 0),
    }


def audit_admin_action(admin_user, campaign, action, reason='', notes=''):
    """The AuditLog row for a moderator action. Shared by the API view and the
    Django admin actions so both leave the same trail."""
    import services.audit_service as audit_service
    from apps.audit.models import AuditLog

    audit_action = {
        'approve': AuditLog.Action.CAMPAIGN_PUBLISHED,
        'reject': AuditLog.Action.CAMPAIGN_REJECTED,
        'suspend': AuditLog.Action.CAMPAIGN_UNPUBLISHED,
        'unsuspend': AuditLog.Action.CAMPAIGN_UNSUSPENDED,
        'hold_payouts': AuditLog.Action.CAMPAIGN_PAYOUT_HOLD_SET,
        'release_payouts': AuditLog.Action.CAMPAIGN_PAYOUT_HOLD_CLEARED,
    }.get(action)
    if not audit_action:
        return
    metadata = {k: v for k, v in {'reason': reason, 'notes': notes}.items() if v}
    audit_service.log(
        admin_user, audit_action, campaign,
        f'{admin_user.full_name} {AuditLog.VERBS[audit_action]} campaign "{campaign.title}"',
        metadata=metadata or None,
    )


@transaction.atomic
def admin_action(campaign_id, action, reason, admin_user, notes=''):
    from apps.campaigns.models import Campaign
    from apps.notifications.models import Notification
    from permissions.roles import Resource, user_has_resource

    # Defence in depth: callers are expected to have checked already, but this
    # function moves campaigns between states and must not rely on that.
    if not user_has_resource(admin_user, Resource.CAMPAIGNS_MODERATE):
        raise PermissionDenied('You do not have permission to moderate campaigns.')

    # Row lock: two moderators (or the API and Django admin) acting on the same
    # campaign serialize here and the loser re-reads the committed status.
    campaign = get_object_or_404(Campaign.objects.select_for_update(), pk=campaign_id)

    if action == 'approve':
        from sms.tasks import send_campaign_approved_sms_task
        campaign.status = Campaign.Status.ACTIVE
        campaign.approved_at = timezone.now()
        campaign.rejection_reason = ''
        campaign.save()
        Notification.objects.create(
            user=campaign.owner,
            notification_type=Notification.Type.CAMPAIGN_APPROVED,
            title='Campaign Approved!',
            message=f'Your campaign "{campaign.title}" has been approved and is now live.',
            link=f'/campaigns/{campaign.slug}',
        )
        transaction.on_commit(lambda: send_campaign_approved_sms_task.delay(str(campaign.id)))
    elif action == 'reject':
        from sms.tasks import send_campaign_rejected_sms_task
        campaign.status = Campaign.Status.REJECTED
        campaign.rejection_reason = reason
        campaign.save()
        Notification.objects.create(
            user=campaign.owner,
            notification_type=Notification.Type.CAMPAIGN_REJECTED,
            title='Campaign Rejected',
            message=f'Your campaign "{campaign.title}" was not approved. Reason: {reason}',
            link=f'/my-campaigns/{campaign.slug}',
        )
        transaction.on_commit(lambda: send_campaign_rejected_sms_task.delay(str(campaign.id), reason))
    elif action == 'suspend':
        from emails.tasks import send_campaign_suspended_email_task
        from sms.tasks import send_campaign_suspended_sms_task
        campaign.status = Campaign.Status.SUSPENDED
        campaign.rejection_reason = reason
        campaign.admin_notes = notes
        campaign.save()
        Notification.objects.create(
            user=campaign.owner,
            notification_type=Notification.Type.CAMPAIGN_SUSPENDED,
            title='Campaign Suspended',
            message=f'Your campaign "{campaign.title}" has been suspended.' + (f' Reason: {reason}' if reason else ''),
            link=f'/my-campaigns/{campaign.slug}',
        )
        transaction.on_commit(lambda: send_campaign_suspended_email_task.delay(str(campaign.owner_id), str(campaign.id), reason, notes))
        transaction.on_commit(lambda: send_campaign_suspended_sms_task.delay(str(campaign.id), reason))
    elif action == 'unsuspend':
        if campaign.status != Campaign.Status.SUSPENDED:
            raise DRFValidationError('Only suspended campaigns can be unsuspended.')
        campaign.status = Campaign.Status.ACTIVE
        campaign.rejection_reason = ''
        campaign.save(update_fields=['status', 'rejection_reason', 'updated_at'])
        Notification.objects.create(
            user=campaign.owner,
            notification_type=Notification.Type.CAMPAIGN_APPROVED,
            title='Campaign Reinstated',
            message=f'Your campaign "{campaign.title}" has been reinstated and is live again.',
            link=f'/campaigns/{campaign.slug}',
        )
    elif action == 'hold_payouts':
        # Independent of status: a held campaign keeps taking donations, it
        # just can't pay out until an admin releases it.
        campaign.payout_hold = True
        campaign.payout_hold_reason = (reason or '').strip() or 'Placed on hold by an administrator.'
        campaign.save(update_fields=['payout_hold', 'payout_hold_reason', 'updated_at'])
    elif action == 'release_payouts':
        campaign.payout_hold = False
        campaign.payout_hold_reason = ''
        campaign.save(update_fields=['payout_hold', 'payout_hold_reason', 'updated_at'])
    elif action == 'submit':
        campaign.status = Campaign.Status.PENDING
        campaign.save()
    else:
        raise ValueError(f'Unknown action: {action}')

    return campaign


def change_campaign_status(campaign_id, new_status, reason=''):
    from apps.campaigns.models import Campaign
    from apps.notifications.models import Notification
    from emails.tasks import send_campaign_status_update_email_task

    # The admin endpoint hands this whatever string the client sent -- refuse
    # anything that isn't a real status so a typo (or a status this code
    # doesn't know) can never be written to the row.
    if new_status not in Campaign.Status.values:
        raise DRFValidationError(
            {'status': f'"{new_status}" is not a valid campaign status. Valid statuses: {", ".join(Campaign.Status.values)}.'}
        )

    campaign = get_object_or_404(Campaign, pk=campaign_id)
    old_status = campaign.status

    campaign.status = new_status
    if new_status == Campaign.Status.REJECTED:
        campaign.rejection_reason = reason
    elif new_status == Campaign.Status.ACTIVE:
        campaign.approved_at = timezone.now()
    campaign.save()

    send_campaign_status_update_email_task.delay(str(campaign.owner_id), str(campaign.id), new_status, reason)

    # Match the in-app notification type to what actually happened -- this
    # used to hardcode CAMPAIGN_APPROVED regardless of new_status, so a
    # rejection or suspension made through this (generic, admin-only) status
    # endpoint showed up in the bell with the wrong icon/category even though
    # the title/message text below were already status-specific.
    notification_type_by_status = {
        Campaign.Status.APPROVED: Notification.Type.CAMPAIGN_APPROVED,
        Campaign.Status.ACTIVE: Notification.Type.CAMPAIGN_APPROVED,
        Campaign.Status.REJECTED: Notification.Type.CAMPAIGN_REJECTED,
        Campaign.Status.SUSPENDED: Notification.Type.CAMPAIGN_SUSPENDED,
        Campaign.Status.EXPIRED: Notification.Type.CAMPAIGN_EXPIRED,
    }
    notification_type = notification_type_by_status.get(new_status, Notification.Type.CAMPAIGN_UPDATE)

    Notification.objects.create(
        user=campaign.owner,
        notification_type=notification_type,
        title=f'Campaign Status Updated to {new_status.title()}',
        message=f'Your campaign "{campaign.title}" status has been changed to {new_status}.',
        link=f'/campaigns/{campaign.slug}',
    )

    return campaign


def close_funded_campaigns(limit=500):
    """Transition ACTIVE campaigns that have reached their goal to COMPLETED.
    Runs on a periodic schedule (see apps/campaigns/tasks.py) as the source
    of truth for "is this campaign done" -- nothing else in the codebase
    ever sets this transition, so get_public_campaigns/get_featured_campaigns
    (which only show ACTIVE/APPROVED) would otherwise keep surfacing a
    fully-funded campaign forever.

    Deliberately doesn't send a Notification.Type.GOAL_REACHED here --
    donation_service._confirm_donation already notifies the owner in real
    time on the donation that pushes campaign.is_funded True. This only
    records the status change + audit trail; re-notifying would duplicate
    that ping. Overfunding (raised keeps climbing past goal before
    deadline) is intentional -- COMPLETED doesn't block further donations.

    `filter(raised__gte=F('goal'))` up front is a cheap DB-side prefilter;
    the real check happens again under select_for_update() so a donation
    landing between the filter and the lock can't be missed or double-processed.
    Safe to call repeatedly: a no-op once a campaign is no longer ACTIVE.
    """
    from apps.campaigns.models import Campaign
    import services.audit_service as audit_service
    from apps.audit.models import AuditLog

    campaign_ids = list(
        Campaign.objects.filter(
            status=Campaign.Status.ACTIVE,
            raised__gte=models.F('goal'),
        ).order_by('created_at').values_list('pk', flat=True)[:limit]
    )

    completed = 0
    for campaign_id in campaign_ids:
        with transaction.atomic():
            campaign = Campaign.objects.select_for_update().get(pk=campaign_id)
            if campaign.status != Campaign.Status.ACTIVE or campaign.raised < campaign.goal:
                continue
            campaign.status = Campaign.Status.COMPLETED
            campaign.completed_at = timezone.now()
            campaign.save(update_fields=['status', 'completed_at'])
            audit_service.log(
                None, AuditLog.Action.CAMPAIGN_COMPLETED, campaign,
                f'Campaign "{campaign.title}" reached its goal and was marked completed',
                metadata={'raised': str(campaign.raised), 'goal': str(campaign.goal)},
            )
            completed += 1

    if campaign_ids:
        logger.info('close_funded_campaigns: checked %d, completed %d', len(campaign_ids), completed)
    return {'checked': len(campaign_ids), 'completed': completed}


def expire_overdue_campaigns(limit=500):
    """Transition ACTIVE campaigns past their deadline (and still short of
    goal -- a same-day goal hit is resolved by close_funded_campaigns
    first, see apps/campaigns/tasks.py's ordering) to EXPIRED.

    Keep-what-you-raise: EXPIRED only stops the campaign from accepting new
    donations and from public browse lists (get_public_campaigns/
    get_featured_campaigns filter to ACTIVE/APPROVED) -- the owner can still
    withdraw whatever was raised via the normal payout flow, and the detail
    page stays reachable (get_campaign_by_slug allows EXPIRED) for transparency.

    `deadline` is a plain DateField and TIME_ZONE is UTC (Gambia is UTC+0
    year-round, no DST), so comparing against timezone.localdate() needs no
    extra conversion. Safe to call repeatedly: a no-op once a campaign is
    no longer ACTIVE.
    """
    from apps.campaigns.models import Campaign
    from apps.notifications.models import Notification
    import services.audit_service as audit_service
    from apps.audit.models import AuditLog

    today = timezone.localdate()
    campaign_ids = list(
        Campaign.objects.filter(
            status=Campaign.Status.ACTIVE,
            # Explicit, not just relying on SQL's NULL-excludes-from-`<`
            # semantics -- an open-ended campaign (deadline=None) must never
            # be picked up by this sweep, see project.md/architecture notes
            # on campaigns without a deadline.
            deadline__isnull=False,
            deadline__lt=today,
        ).order_by('deadline').values_list('pk', flat=True)[:limit]
    )

    expired = 0
    for campaign_id in campaign_ids:
        with transaction.atomic():
            campaign = Campaign.objects.select_for_update().get(pk=campaign_id)
            if campaign.status != Campaign.Status.ACTIVE:
                continue
            campaign.status = Campaign.Status.EXPIRED
            campaign.save(update_fields=['status'])
            Notification.objects.create(
                user=campaign.owner,
                notification_type=Notification.Type.CAMPAIGN_EXPIRED,
                title='Campaign Ended',
                message=f'Your campaign "{campaign.title}" has reached its deadline. You can still withdraw the D{campaign.raised} raised.',
                link=f'/my-campaigns/{campaign.slug}',
            )
            audit_service.log(
                None, AuditLog.Action.CAMPAIGN_EXPIRED, campaign,
                f'Campaign "{campaign.title}" passed its deadline and was marked expired',
                metadata={'raised': str(campaign.raised), 'goal': str(campaign.goal)},
            )
            expired += 1

    if campaign_ids:
        logger.info('expire_overdue_campaigns: checked %d, expired %d', len(campaign_ids), expired)
    return {'checked': len(campaign_ids), 'expired': expired}


def get_all_campaign_reports(params=None):
    from apps.campaigns.models import CampaignReport
    qs = CampaignReport.objects.select_related('campaign', 'reported_by').order_by('-created_at')

    if params:
        status = params.get('status')
        if status and status != 'all':
            qs = qs.filter(status=status)

        campaign_id = params.get('campaign')
        if campaign_id:
            qs = qs.filter(campaign_id=campaign_id)

        search = params.get('search')
        if search:
            from django.db.models import Q
            qs = qs.filter(
                Q(campaign__title__icontains=search) |
                Q(reporter_name__icontains=search) |
                Q(reported_by__first_name__icontains=search) |
                Q(reported_by__last_name__icontains=search) |
                Q(reported_by__email__icontains=search)
            )

    return qs


def get_reported_campaigns():
    """Distinct campaigns that have at least one report -- backs the admin
    Reports table's "Campaign" filter with a short, relevant list instead of
    every campaign on the platform."""
    from apps.campaigns.models import Campaign, CampaignReport
    campaign_ids = CampaignReport.objects.values_list('campaign_id', flat=True).distinct()
    return Campaign.objects.filter(id__in=campaign_ids).order_by('title')
