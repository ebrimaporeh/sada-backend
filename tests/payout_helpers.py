"""Payouts now need a one-time step-up code and a trusted destination (saved
PayoutDestination for individuals, the organization's own number for orgs);
these build both, so a test that is about something else can still ask for a
payout without repeating that setup."""
from datetime import timedelta
from decimal import Decimal

from django.core.cache import caches
from django.utils import timezone

from apps.payments.models import PayoutDestination
from services import step_up_service

ORG_PAYOUT_PHONE = '+220877000000'


def clear_shared_cache():
    caches['shared'].clear()


def issue_step_up_code(user, purpose=step_up_service.PURPOSE_PAYOUT):
    """A live code for `user`, as if they'd requested one and read the email."""
    return step_up_service.issue_code(step_up_service.user_scope(user, purpose))


def make_destination(user, provider='wave', phone='+220877000000', status=PayoutDestination.Status.ACTIVE,
                     usable_in=timedelta(minutes=-1)):
    """An active, already-usable destination by default; pass `status` /
    `usable_in` for pending or cooling-off ones."""
    now = timezone.now()
    return PayoutDestination.objects.create(
        user=user, provider=provider, phone=phone, status=status,
        confirmed_at=now if status == PayoutDestination.Status.ACTIVE else None,
        usable_from=now + usable_in,
    )


def payout_data(user, campaign, amount='100.00', **overrides):
    """Everything request_payout / POST /payments/payouts/ needs for `campaign`
    to succeed on the target and step-up side."""
    data = {'campaign_id': campaign.id, 'amount': Decimal(amount)}
    if 'step_up_code' not in overrides:
        data['step_up_code'] = issue_step_up_code(user)
    if campaign.organization_id is not None:
        organization = campaign.organization
        if not (organization.phone or organization.phone_2):
            organization.phone = ORG_PAYOUT_PHONE[4:]
            organization.save(update_fields=['phone'])
        data.update(provider='wave', phone=ORG_PAYOUT_PHONE)
    else:
        destination = user.payout_destinations.filter(status=PayoutDestination.Status.ACTIVE).first() or make_destination(user)
        data['destination_id'] = destination.id
    data.update(overrides)
    return data
