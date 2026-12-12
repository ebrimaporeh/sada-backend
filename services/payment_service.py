import logging
import uuid
import json
from datetime import timedelta
from decimal import Decimal
from django.utils import timezone
from django.db import transaction
from django.db.models import Sum
from django.shortcuts import get_object_or_404
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.response import Response
from rest_framework import status
from rest_framework.exceptions import ValidationError
from services.gateways.registry import get_gateway
from services import step_up_service
from services.gateways.base import GatewayEventType

logger = logging.getLogger(__name__)


def success_response(data, message='Success.', status_code=status.HTTP_200_OK):
    return Response({'success': True, 'message': message, 'data': data}, status=status_code)


def error_response(message, errors=None, status_code=status.HTTP_400_BAD_REQUEST):
    return Response({'success': False, 'message': message, 'errors': errors or {}}, status=status_code)


def list_enabled_gateways():
    """Which gateways are actually usable right now, and what each one
    supports - the frontend calls this instead of hand-maintaining its own
    copy of "which providers exist," so an admin flipping a gateway on/off
    in Settings is immediately reflected in the donation/payout UI with no
    frontend deploy needed."""
    from services.gateways.registry import GATEWAYS, _is_enabled, donation_amount_limits

    result = []
    for code in GATEWAYS:
        if not _is_enabled(code):
            continue
        gateway = get_gateway(code)
        min_amount, max_amount = donation_amount_limits(code)
        entry = {
            'code': gateway.code,
            'supports_payouts': gateway.supports_payouts,
            'requires_phone': gateway.requires_phone,
            'default_method': gateway.default_method,
            'donation_methods': sorted(gateway.supported_donation_methods),
            'payout_methods': sorted(gateway.supported_payout_methods),
            # Admin-configurable (PlatformSettings) -- lets the donation
            # form validate against the real, current per-gateway limit
            # instead of a hand-maintained frontend constant.
            'min_donation_amount': min_amount,
            'max_donation_amount': max_amount,
        }
        result.append(entry)
    return result


def _compute_payout_fees(amount, provider):
    """Shared by request_payout and the fee-preview endpoint, so the preview
    a campaign owner sees always matches what actually gets charged.

    Two distinct fees, deducted in order: SADA's own platform_fee_percent
    first, then ModemPay's real transfer fee (network/amount-dependent,
    queried live) on what's left. Returns (platform_fee, provider_fee,
    pre_provider_net, net) or (None, None, None, None) if the provider fee
    couldn't be determined right now (real money -- don't guess).
    """
    from apps.payments.models import PlatformSettings

    fee_rate = PlatformSettings.get_fee_rate()
    platform_fee = (amount * fee_rate).quantize(Decimal('0.01'))
    pre_provider_net = (amount - platform_fee).quantize(Decimal('0.01'))

    # Payouts are modempay-only for now - Stripe (card donations) has no
    # payout API to a Gambian mobile-money wallet, so there's nothing to
    # select here yet.
    provider_fee = get_gateway('modempay').check_transfer_fee(pre_provider_net, provider)
    if provider_fee is None:
        return None, None, None, None

    net = (pre_provider_net - provider_fee).quantize(Decimal('0.01'))
    return platform_fee, provider_fee, pre_provider_net, net


def preview_payout_fees(amount, provider):
    """For the withdrawal form's live fee preview, before the owner submits."""
    platform_fee, provider_fee, _, net = _compute_payout_fees(amount, provider)
    if platform_fee is None:
        return None
    return {
        'amount': amount,
        'platform_fee': platform_fee,
        'provider_fee': provider_fee,
        'net_amount': net,
    }


def get_payout_block_reasons(campaign):
    """Why this campaign can't pay out right now, as a list of
    {'code', 'message'} (empty means it can). Shared by request_payout (which
    enforces it under the campaign row lock) and the read-only eligibility
    endpoint, so what the UI explains is exactly what the server will refuse.

    - status: only ACTIVE, PAUSED, COMPLETED and EXPIRED campaigns pay out. An
      owner pausing a campaign stops donations, not the owner's right to
      their own money; DRAFT/PENDING/APPROVED/REJECTED/SUSPENDED never do.
    - payout_hold: an admin hold, or one set automatically by a report.
      The hold's reason is staff-only and deliberately not echoed here.
    - verification: individual campaigns need the owner's approved ID,
      organization campaigns need the organization's approved verification.
      Which one is named in `target` so the UI can send people to the right form.
    """
    from apps.campaigns.models import Campaign

    allowed = {
        Campaign.Status.ACTIVE, Campaign.Status.PAUSED,
        Campaign.Status.COMPLETED, Campaign.Status.EXPIRED,
    }
    reasons = []
    if campaign.status not in allowed:
        reasons.append({
            'code': 'campaign_status',
            'message': f'Payouts are not available while a campaign is {campaign.get_status_display().lower()}.',
        })
    if campaign.payout_hold:
        reasons.append({
            'code': 'payout_hold',
            'message': 'Payouts for this campaign are on hold while it is under review. Please contact support.',
        })
    if campaign.organization_id is not None and campaign.organization is not None:
        if not campaign.organization.is_verified:
            reasons.append({
                'code': 'verification_required', 'target': 'organization',
                'message': "Your organization must be verified before it can withdraw funds.",
            })
    elif not campaign.owner.is_verified:
        reasons.append({
            'code': 'verification_required', 'target': 'user',
            'message': 'Verify your identity before withdrawing funds.',
        })
    return reasons


def _resolve_payout_target(user, campaign, validated_data):
    """Where this payout may go, as (provider, E.164 phone), enforced here
    rather than trusting the request:
      - organization campaign: only the organization's own phone or phone_2;
      - individual campaign: only one of the owner's saved PayoutDestinations
        that is confirmed and past its cooling-off period.
    """
    from utils.validators import normalize_gambia_phone
    import services.payout_destination_service as payout_destination_service

    if campaign.organization_id is not None and campaign.organization is not None:
        phone = validated_data.pop('phone', '') or ''
        validated_data.pop('destination_id', None)
        allowed = {
            normalize_gambia_phone(n)
            for n in (campaign.organization.phone, campaign.organization.phone_2) if n
        }
        if not phone or normalize_gambia_phone(phone) not in allowed:
            raise ValidationError(
                "Payouts for an organization can only go to the organization's registered phone numbers."
            )
        return validated_data.pop('provider', None) or 'wave', phone

    validated_data.pop('phone', None)
    validated_data.pop('provider', None)
    destination = payout_destination_service.resolve_for_payout(user, validated_data.pop('destination_id', None))
    return destination.provider, destination.phone


def get_payout_notice_recipients(campaign):
    """Everyone who should hear about a payout request (SEC-26): the Owner and
    every member whose role holds withdraw_funds for an organization campaign,
    the owner for an individual one. The requester is included on purpose --
    for an account taken over, this is the alert the real holder needs."""
    from apps.organizations.models import OrganizationMembership
    from apps.organizations.permissions import OrganizationPermission

    if campaign.organization_id is None:
        return [campaign.owner]
    memberships = OrganizationMembership.objects.filter(organization_id=campaign.organization_id).select_related('user', 'role')
    people = {}
    for m in memberships:
        if m.role.name == 'Owner' or OrganizationPermission.WITHDRAW_FUNDS in m.role.permissions:
            people[m.user_id] = m.user
    return list(people.values())


def get_payout_update_recipients(payout):
    """Who hears about a payout's status change (SEC-22): the requester, unless
    this is an organization campaign and they have since left -- then the
    current Owner/withdraw_funds holders instead."""
    from apps.organizations.models import OrganizationMembership
    campaign = payout.campaign
    requester = payout.requested_by or campaign.owner
    if campaign.organization_id is None:
        return [requester]
    if OrganizationMembership.objects.filter(organization_id=campaign.organization_id, user_id=requester.id).exists():
        return [requester]
    return get_payout_notice_recipients(campaign)


def get_payout_eligibility(user, campaign_id):
    from django.http import Http404
    from apps.campaigns.models import Campaign
    from apps.organizations.permissions import OrganizationPermission
    from services.organization_service import check_campaign_access

    campaign = Campaign.objects.select_related('owner', 'organization').filter(pk=campaign_id).first()
    if campaign is None:
        raise Http404('Campaign not found.')
    check_campaign_access(user, campaign, OrganizationPermission.WITHDRAW_FUNDS)
    reasons = get_payout_block_reasons(campaign)
    verification = next((r for r in reasons if r['code'] == 'verification_required'), None)
    from utils.helpers import to_e164_gambia
    if campaign.organization_id is not None and campaign.organization is not None:
        numbers = [campaign.organization.phone, campaign.organization.phone_2]
        payout_target = {'type': 'organization', 'phones': [to_e164_gambia(n) for n in numbers if n]}
    else:
        payout_target = {'type': 'individual', 'phones': []}
    return {
        'can_withdraw': not reasons,
        'reasons': [{'code': r['code'], 'message': r['message']} for r in reasons],
        'verification_target': verification['target'] if verification else None,
        # Where this campaign's money may be sent (see _resolve_payout_target):
        # an organization's own numbers, or -- individuals -- saved payout destinations.
        'payout_target': payout_target,
    }


@transaction.atomic
def request_payout(user, validated_data):
    from apps.campaigns.models import Campaign
    from apps.payments.models import Payout
    from apps.notifications.models import Notification

    from apps.organizations.permissions import OrganizationPermission
    from services.organization_service import check_campaign_access

    campaign_id = validated_data.pop('campaign_id')
    step_up_code = validated_data.pop('step_up_code', '')

    # Lock the campaign row to prevent concurrent over-withdrawals
    campaign = Campaign.objects.select_for_update().filter(pk=campaign_id).first()
    if campaign is None:
        from django.http import Http404
        raise Http404('Campaign not found.')
    check_campaign_access(user, campaign, OrganizationPermission.WITHDRAW_FUNDS)

    # Checked on the locked row, so a hold placed (or a status change made)
    # a moment ago can't be raced past by a request already in flight.
    block_reasons = get_payout_block_reasons(campaign)
    if block_reasons:
        raise ValidationError(' '.join(r['message'] for r in block_reasons))

    payout_provider, payout_phone = _resolve_payout_target(user, campaign, validated_data)

    # Sum all active (non-failed, non-cancelled) payouts against this campaign
    active_statuses = [Payout.Status.PENDING, Payout.Status.PROCESSING, Payout.Status.COMPLETED]
    already_requested = campaign.payouts.filter(
        status__in=active_statuses
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0')

    available = (campaign.raised - already_requested).quantize(Decimal('0.01'))
    amount = Decimal(str(validated_data.pop('amount')))

    if available <= 0:
        raise ValidationError('No funds are available for withdrawal.')
    if amount > available:
        raise ValidationError(
            f'Requested amount D{amount} exceeds available balance D{available}.'
        )

    provider = payout_provider
    fee, provider_fee, pre_provider_net, net = _compute_payout_fees(amount, provider)
    if fee is None:
        raise ValidationError('Could not verify the payout network fee right now. Please try again shortly.')
    if net <= 0:
        raise ValidationError('Withdrawal amount is too small to cover fees.')

    # Our own ledger (campaign.raised) can show funds as available before
    # ModemPay has actually settled them into the pooled payout_balance
    # wallet real disbursements draw from - check that directly so a
    # shortfall fails cleanly here instead of after creating a Payout row.
    # ModemPay charges its transfer fee ON TOP of the transfer amount, out
    # of this same pooled balance (confirmed against real transfer
    # responses: balance_before - balance_after == amount + fee, the
    # beneficiary receives the full transfer amount) - so what actually
    # leaves payout_balance is net + provider_fee, i.e. pre_provider_net.
    balance = get_gateway('modempay').get_balance()
    if balance is None:
        raise ValidationError('Could not verify payout balance right now. Please try again shortly.')
    payout_balance = Decimal(str(balance.get('payout_balance', 0)))
    if pre_provider_net > payout_balance:
        raise ValidationError(
            'Withdrawal is on hold - funds are still settling with our payment provider. '
            'Please try again shortly or contact support if this persists.'
        )

    # Last check before money moves, so an earlier validation failure doesn't
    # burn the code -- but still ahead of Payout creation and the disbursement.
    # The code is single-use: a retry needs a fresh one.
    step_up_service.verify_user_code(user, step_up_service.PURPOSE_PAYOUT, step_up_code)

    reference = f'PO-{uuid.uuid4().hex[:12].upper()}'

    payout = Payout.objects.create(
        campaign=campaign,
        requested_by=user,
        amount=amount,
        fee=fee,
        provider_fee=provider_fee,
        net_amount=net,
        reference=reference,
        status=Payout.Status.PROCESSING,
        provider=payout_provider,
        phone=payout_phone,
        **validated_data,
    )

    # Trigger disbursement - this is async in practice; a "completed" result
    # here (or from DEMO_MODE) is a real terminal state, otherwise ModemPay
    # confirms for real later via the transfer.succeeded/failed webhook.
    try:
        result = get_gateway('modempay').request_disbursement(
            reference=reference,
            net_amount=net,
            phone=payout_phone,
            method=payout_provider,
            beneficiary_name=user.full_name,
        )
    except DjangoValidationError as e:
        # A 4xx ModemPay rejected the request for a reason the campaign
        # owner can act on (e.g. amount over its transfer limit) -- store
        # it on the payout itself (PayoutSerializer already exposes
        # `notes`) instead of the response just saying "Failed" with no
        # way to tell that apart from a random gateway outage. This
        # mirrors donation_service.create_donation's 400-vs-502 split, but
        # payout requests always return 201 with the Payout row as the
        # source of truth (see PayoutRequestView), so the distinction
        # lives in `notes`, not the HTTP status.
        payout.status = Payout.Status.FAILED
        payout.notes = e.messages[0] if e.messages else str(e)
        payout.save()
        Notification.objects.create(
            user=user,
            notification_type=Notification.Type.PAYOUT_PROCESSED,
            title='Payout Failed',
            message=f'Your payout of D{net} from "{campaign.title}" failed: {payout.notes}',
            link=f'/my-campaigns/{campaign.slug}',
        )
        return payout

    if result is None:
        # request_disbursement() returns None only when no transfer was
        # ever created at ModemPay (an unsupported network) -
        # there's no transfer to wait on, so this is a real terminal failure,
        # not something a webhook will ever resolve. No specific message is
        # available here (a 4xx with one goes through the ValidationError
        # branch above instead), so notes stays generic.
        payout.status = Payout.Status.FAILED
        payout.notes = payout.notes or 'The payment provider could not process this withdrawal.'
    elif result.get('status') == 'completed':
        # Synchronous completion: ledger + audit happen here too, otherwise
        # the later webhook would see COMPLETED and the ledger would never
        # learn about this payout (SEC-14).
        _apply_payout_completed(payout, result.get('id', ''))
    elif result.get('status') == 'unknown':
        # Timeout / connection error / 5xx: the transfer may exist at
        # ModemPay. Don't mark it FAILED (that would free the balance for a
        # second payout while the first might still land); keep it
        # PROCESSING; an admin resolves it (see reconcile_payout_by_reference).
        payout.status = Payout.Status.PROCESSING
        payout.notes = payout.notes or 'Awaiting confirmation from the payment provider.'
        logger.error('Payout %s: gateway outcome unknown; left PROCESSING for the sweep.', reference)
    elif result.get('status') in ('failed', 'cancelled'):
        payout.provider_reference = result.get('id', '')
        payout.status = Payout.Status.FAILED
        payout.notes = payout.notes or 'The payment provider could not process this withdrawal.'
    else:
        # ModemPay accepted the transfer but it's still processing -
        # transfer.succeeded/transfer.failed webhook resolves it for real.
        payout.provider_reference = result.get('id', '')
        payout.status = Payout.Status.PROCESSING

    payout.save()

    # Match the notification to what actually happened -- this used to
    # unconditionally say "is being processed" even when the branches above
    # had already set FAILED, which is exactly the "audit says success but
    # nothing happened" confusion this whole fix is for.
    if payout.status == Payout.Status.FAILED:
        Notification.objects.create(
            user=user,
            notification_type=Notification.Type.PAYOUT_PROCESSED,
            title='Payout Failed',
            message=f'Your payout of D{net} from "{campaign.title}" failed: {payout.notes}',
            link=f'/my-campaigns/{campaign.slug}',
        )
    else:
        Notification.objects.create(
            user=user,
            notification_type=Notification.Type.PAYOUT_PROCESSED,
            title='Payout Requested',
            message=f'Your payout of D{net} from "{campaign.title}" is being processed.',
            link=f'/my-campaigns/{campaign.slug}',
        )

    from emails.tasks import send_payout_update_email_task, send_payout_requested_notice_task
    from sms.tasks import send_payout_update_sms_task
    transaction.on_commit(lambda: send_payout_requested_notice_task.delay(str(payout.id)))
    transaction.on_commit(lambda: send_payout_update_email_task.delay(str(payout.id)))
    transaction.on_commit(lambda: send_payout_update_sms_task.delay(str(payout.id)))

    return payout


def get_campaign_payouts(user, slug):
    from apps.campaigns.models import Campaign
    from apps.payments.models import Payout
    from services.organization_service import check_campaign_access

    campaign = get_object_or_404(Campaign, slug=slug)
    check_campaign_access(user, campaign)
    return Payout.objects.filter(campaign=campaign).order_by('-created_at')


def get_admin_campaign_payouts(campaign_id):
    """Admin view of one campaign's payout history -- unlike
    get_campaign_payouts(), not restricted to the campaign's own owner."""
    from apps.payments.models import Payout
    return Payout.objects.filter(campaign_id=campaign_id).order_by('-created_at')


def get_admin_owner_payouts(owner_id):
    """Admin view of every payout a fundraiser has requested, across all of
    their campaigns -- backs the fundraiser detail page's Payouts tab."""
    from apps.payments.models import Payout
    return Payout.objects.filter(requested_by_id=owner_id).select_related('campaign').order_by('-created_at')


# Allowed payout status moves (SEC-14). COMPLETED, FAILED and CANCELLED are
# terminal: a late "failed" for a completed payout, or a late "success" for a
# failed one, is an anomaly for a human to look at (money and balance
# disagree), never an automatic flip that frees the balance or double-spends.
def _payout_transitions():
    from apps.payments.models import Payout
    S = Payout.Status
    return {
        S.PENDING: {S.PROCESSING, S.COMPLETED, S.FAILED, S.CANCELLED},
        S.PROCESSING: {S.COMPLETED, S.FAILED},
        S.COMPLETED: set(),
        S.FAILED: set(),
        S.CANCELLED: set(),
    }


def _payout_can_move_to(payout, new_status):
    return new_status in _payout_transitions().get(payout.status, set())


def _apply_payout_completed(payout, provider_reference=''):
    """Set COMPLETED and post the ledger + audit rows. Caller holds the
    payout row lock (or just created it) inside an atomic block. The ledger
    post is keyed on the payout id, so every completion path (synchronous
    result, webhook, sweep) can call this and it lands exactly once."""
    import services.ledger_service as ledger_service
    import services.audit_service as audit_service
    from apps.audit.models import AuditLog

    payout.status = payout.Status.COMPLETED
    if provider_reference:
        payout.provider_reference = provider_reference
    payout.processed_at = timezone.now()
    payout.save()
    ledger_service.record_payout_completed(payout)
    # actor=None -- a gateway outcome, never a logged-in admin request.
    audit_service.log(
        None, AuditLog.Action.PAYOUT_STATUS_CHANGED, payout,
        f'Payout of D{payout.amount} to "{payout.campaign.title}" completed',
        metadata={'status': 'completed'},
    )


def _mark_payout_completed(payout, provider_reference=''):
    """Shared by the transfer.succeeded webhook and reconcile_payout_by_reference
    so both paths resolve a payout out of PROCESSING identically. Only emails
    on the transition - the initial request already sent one if ModemPay
    resolved it synchronously; this covers a payout left PROCESSING that only
    resolves later.

    Re-fetches `payout` with select_for_update() inside its own atomic block
    (mirrors donation_service.confirm_donation_by_reference) so a redelivered
    webhook racing the reconciliation sweep for the same payout can't both
    pass the was_already_completed check and double-post the ledger
    transaction - the loser re-checks status under the lock and finds it
    already COMPLETED."""
    from apps.payments.models import Payout
    from emails.tasks import send_payout_update_email_task
    from sms.tasks import send_payout_update_sms_task
    import services.ledger_service as ledger_service

    with transaction.atomic():
        payout = Payout.objects.select_for_update().get(pk=payout.pk)
        if payout.status == payout.Status.COMPLETED:
            # Already resolved (synchronously, or a redelivered event): no
            # second email, but make sure the ledger has it. Idempotent, and
            # it heals a payout completed before ledger posting existed.
            ledger_service.record_payout_completed(payout)
            return payout
        if not _payout_can_move_to(payout, payout.Status.COMPLETED):
            logger.error(
                'Payout %s: gateway reports success but it is %s; not changing it. Needs a manual check.',
                payout.reference, payout.status,
            )
            return payout
        _apply_payout_completed(payout, provider_reference)
        transaction.on_commit(lambda: send_payout_update_email_task.delay(str(payout.id)))
        transaction.on_commit(lambda: send_payout_update_sms_task.delay(str(payout.id)))
    return payout


def _mark_payout_failed(payout):
    from apps.payments.models import Payout
    from emails.tasks import send_payout_update_email_task
    from sms.tasks import send_payout_update_sms_task

    with transaction.atomic():
        payout = Payout.objects.select_for_update().get(pk=payout.pk)
        if payout.status == payout.Status.FAILED:
            return payout
        if not _payout_can_move_to(payout, payout.Status.FAILED):
            # e.g. COMPLETED: money already left, so flipping to FAILED would
            # free the balance for a second payout. Leave it for a human.
            logger.error(
                'Payout %s: gateway reports failure but it is %s; not changing it. Needs a manual check.',
                payout.reference, payout.status,
            )
            return payout
        payout.status = payout.Status.FAILED
        payout.save(update_fields=['status'])
        import services.audit_service as audit_service
        from apps.audit.models import AuditLog
        audit_service.log(
            None, AuditLog.Action.PAYOUT_STATUS_CHANGED, payout,
            f'Payout of D{payout.amount} to "{payout.campaign.title}" failed',
            metadata={'status': 'failed'},
        )
        transaction.on_commit(lambda: send_payout_update_email_task.delay(str(payout.id)))
        transaction.on_commit(lambda: send_payout_update_sms_task.delay(str(payout.id)))
    return payout


def reconcile_payout_by_reference(reference):
    """Check a payout's own gateway directly for its real transfer status and
    complete/fail it if needed.

    Mirrors donation_service.reconcile_donation_by_reference() - the
    transfer.succeeded/failed webhook is the primary resolution path, but this
    is the fallback for a payout stuck PROCESSING because a webhook was missed
    or delayed. Payouts are modempay-only, so this always reconciles against
    ModemPay regardless of which gateway created the campaign's donations.
    Safe to call repeatedly: a no-op once the payout is no longer PROCESSING.
    Returns the (possibly updated) payout, or None if the reference doesn't exist.
    """
    from apps.payments.models import Payout

    try:
        payout = Payout.objects.get(reference=reference)
    except Payout.DoesNotExist:
        return None

    if payout.status != Payout.Status.PROCESSING:
        return payout

    if not payout.provider_reference:
        # Outcome unknown (timeout/5xx when the transfer was requested): the
        # transfer may or may not exist at ModemPay, and there is no lookup by
        # reference, so don't guess and don't re-send. The balance stays
        # reserved; an admin checks the ModemPay dashboard. A transfer webhook
        # still resolves it on its own (it carries the transfer id).
        logger.error(
            'Payout %s is PROCESSING with an unknown gateway outcome (no transfer id). '
            'Check the ModemPay dashboard and resolve it manually.', payout.reference,
        )
        return payout

    gateway = get_gateway('modempay')
    transfer = gateway.retrieve_transfer(payout.provider_reference)
    if not transfer:
        return payout

    resolved = gateway.transfer_status(transfer)
    if resolved == 'successful':
        return _mark_payout_completed(payout)
    if resolved == 'failed':
        return _mark_payout_failed(payout)

    return payout


def sweep_processing_payouts(older_than_minutes=30, limit=50):
    """Reconcile PROCESSING payouts old enough that their transfer webhook
    should have already arrived. Runs on a periodic schedule (see
    apps/payments/tasks.py) as the safety net for missed/delayed webhooks.

    Payouts get a longer staleness window than donations
    (donation_service.sweep_pending_donations) - a mobile-money transfer
    settling can legitimately take longer than a donor completing checkout.
    `limit` caps how many payouts one sweep run touches, so a large backlog
    is worked off over several runs instead of one run making `limit`
    synchronous gateway calls back-to-back.
    """
    from apps.payments.models import Payout

    cutoff = timezone.now() - timedelta(minutes=older_than_minutes)
    references = list(
        Payout.objects.filter(
            status=Payout.Status.PROCESSING,
            created_at__lt=cutoff,
        ).order_by('created_at').values_list('reference', flat=True)[:limit]
    )

    resolved = 0
    for reference in references:
        payout = reconcile_payout_by_reference(reference)
        if payout and payout.status != Payout.Status.PROCESSING:
            resolved += 1

    if references:
        logger.info(
            'sweep_processing_payouts: checked %d, resolved %d, still processing %d',
            len(references), resolved, len(references) - resolved,
        )
    return {'checked': len(references), 'resolved': resolved}


def sweep_stuck_webhook_events(older_than_minutes=10):
    """SEC-34: handle_webhook() inserts a WebhookEvent as RECEIVED before it
    dispatches, and treats any existing non-FAILED row as "already handled".
    If the worker dies between those two steps the row stays RECEIVED, and
    the gateway's retry is acknowledged without ever being processed. Flip
    rows stuck that long to FAILED so the next redelivery is reprocessed
    (the donation/payout sweeps cover the money side meanwhile)."""
    from apps.payments.models import WebhookEvent

    cutoff = timezone.now() - timedelta(minutes=older_than_minutes)
    recovered = WebhookEvent.objects.filter(
        status=WebhookEvent.Status.RECEIVED, updated_at__lt=cutoff,
    ).update(status=WebhookEvent.Status.FAILED)
    if recovered:
        logger.warning('sweep_stuck_webhook_events: reset %d stuck RECEIVED event(s) to FAILED', recovered)
    return {'recovered': recovered}


def handle_webhook(gateway_code, payload, headers):
    """Verify and process an incoming webhook from any gateway: confirm/fail
    a donation or payout. Gateway-agnostic - dispatches on the normalized
    GatewayEvent each gateway's own verify_webhook() produces, never on that
    gateway's raw event-name vocabulary, so adding a gateway here means
    adding a class in services/gateways/, not a new branch in this function.

    `payload` is the raw request body (bytes) - not request.data - since
    signature verification is computed over the exact bytes a gateway sent;
    `headers` is the request's header mapping, used to read whichever header
    the resolved gateway's signature actually arrives in. Returns True if the
    signature was valid and the event was handled or safely ignored (unknown
    event types are acknowledged, not treated as errors) - False for an
    unknown/disabled gateway code, an invalid signature, or a referenced
    donation/payout we can't find.

    Deduplicated via apps.payments.models.WebhookEvent, keyed on
    (gateway_code, event.event_id) - a redelivered event (network retry, or
    a gateway that just sends the same event twice) is acknowledged without
    being dispatched again. An event with no id (shouldn't happen - every
    gateway's _normalize_event sets one) skips dedup rather than blocking
    processing, matching this function's existing behavior before
    WebhookEvent existed.
    """
    from apps.payments.models import WebhookEvent
    from django.db import IntegrityError

    try:
        gateway = get_gateway(gateway_code)
    except ValidationError:
        return False

    signature = headers.get(gateway.signature_header, '') if gateway.signature_header else ''
    event = gateway.verify_webhook(payload, signature)
    if event is None:
        return False

    if not event.event_id:
        return _dispatch_webhook_event(gateway, event)

    try:
        # Own atomic block (a savepoint, if we're already inside one) -
        # an IntegrityError from the unique constraint below must only
        # roll back this insert attempt, not poison whatever transaction
        # the caller (or Django's test client) is running in.
        with transaction.atomic():
            webhook_event = WebhookEvent.objects.create(
                gateway=gateway_code, event_id=event.event_id,
                payload=event.raw, status=WebhookEvent.Status.RECEIVED,
            )
    except IntegrityError:
        existing = WebhookEvent.objects.filter(gateway=gateway_code, event_id=event.event_id).first()
        if existing is None or existing.status != WebhookEvent.Status.FAILED:
            # Already processed (or another request is processing it right
            # now) -- ack without reprocessing.
            return True
        webhook_event = existing

    try:
        result = _dispatch_webhook_event(gateway, event)
    except Exception:
        WebhookEvent.objects.filter(pk=webhook_event.pk).update(status=WebhookEvent.Status.FAILED)
        raise

    WebhookEvent.objects.filter(pk=webhook_event.pk).update(
        status=WebhookEvent.Status.PROCESSED if result else WebhookEvent.Status.FAILED,
    )
    return result


def _donation_exists(reference):
    from apps.donations.models import Donation
    return bool(reference) and Donation.objects.filter(payment_reference=reference).exists()


def _dispatch_webhook_event(gateway, event):
    """The actual per-event-type handling handle_webhook() wraps with
    delivery dedup - split out so a WebhookEvent row always gets a final
    status without the dedup bookkeeping above being duplicated per branch."""
    if event.type == GatewayEventType.DONATION_SUCCEEDED:
        from services.donation_service import confirm_donation_by_reference
        if not event.donation_reference:
            return False
        real_reference = gateway.resolve_confirmed_reference(event.donation_reference, event.provider_reference)
        donation = confirm_donation_by_reference(
            event.donation_reference, real_reference,
            paid_amount=event.paid_amount, paid_currency=event.paid_currency,
        )
        if donation is not None:
            return True
        # Nothing to do for a donation that exists but is already settled
        # (PAID via the success page or sweep, REFUNDED, or held for review):
        # acknowledge so the gateway doesn't keep retrying. Only a reference
        # we don't know is a rejected webhook.
        return _donation_exists(event.donation_reference)

    if event.type == GatewayEventType.DONATION_FAILED:
        from services.donation_service import fail_donation_by_reference
        if not event.donation_reference:
            return False
        return fail_donation_by_reference(event.donation_reference) or _donation_exists(event.donation_reference)

    if event.type == GatewayEventType.PAYOUT_SUCCEEDED:
        from apps.payments.models import Payout
        try:
            payout = Payout.objects.get(reference=event.payout_reference)
        except Payout.DoesNotExist:
            return False
        _mark_payout_completed(payout, event.provider_reference)
        return True

    if event.type == GatewayEventType.PAYOUT_FAILED:
        from apps.payments.models import Payout
        try:
            payout = Payout.objects.get(reference=event.payout_reference)
        except Payout.DoesNotExist:
            return False
        _mark_payout_failed(payout)
        return True

    # GatewayEventType.UNHANDLED (customer.*, payment_intent.*, charge.created,
    # ...) - acknowledge receipt, nothing for us to do.
    return True
