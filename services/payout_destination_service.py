"""Saved payout numbers for individual campaign owners (see PayoutDestination
for why they exist and the rules on adding one)."""
import logging
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from services import step_up_service

logger = logging.getLogger(__name__)

COOLING_OFF = timedelta(hours=48)
MAX_LIVE_DESTINATIONS = 5


def list_destinations(user):
    from apps.payments.models import PayoutDestination
    return PayoutDestination.objects.filter(user=user).exclude(status=PayoutDestination.Status.REMOVED)


def _get_own(user, destination_id):
    from apps.payments.models import PayoutDestination
    destination = PayoutDestination.objects.filter(
        pk=destination_id, user=user,
    ).exclude(status=PayoutDestination.Status.REMOVED).first()
    if destination is None:
        raise Http404('Payout number not found.')
    return destination


def _sms_scope(destination) -> str:
    return f'destination-sms:{destination.pk}'


def add_destination(user, provider: str, phone: str, step_up_code):
    """Registers a number (already validated/normalized to E.164 by the
    serializer). Consumes a `payout_destination` step-up code, texts a
    confirmation code to the number itself, and warns the account holder."""
    from apps.payments.models import PayoutDestination
    from emails.tasks import send_payout_destination_added_email_task
    from sms.tasks import send_payout_destination_added_sms_task, send_payout_destination_code_sms_task

    step_up_service.verify_user_code(user, step_up_service.PURPOSE_PAYOUT_DESTINATION, step_up_code)

    with transaction.atomic():
        live = PayoutDestination.objects.select_for_update().filter(user=user).exclude(
            status=PayoutDestination.Status.REMOVED,
        )
        if live.count() >= MAX_LIVE_DESTINATIONS:
            raise ValidationError(f'You can save up to {MAX_LIVE_DESTINATIONS} payout numbers. Remove one first.')
        if live.filter(provider=provider, phone=phone).exists():
            raise ValidationError('That number is already saved.')
        destination = PayoutDestination.objects.create(
            user=user, provider=provider, phone=phone,
            status=PayoutDestination.Status.PENDING,
            usable_from=timezone.now() + COOLING_OFF,
        )

    sms_code = step_up_service.issue_code(_sms_scope(destination))
    send_payout_destination_code_sms_task.delay(str(destination.pk), sms_code)
    send_payout_destination_added_email_task.delay(str(destination.pk))
    send_payout_destination_added_sms_task.delay(str(destination.pk))
    return destination


def resend_confirmation_code(user, destination_id):
    from apps.payments.models import PayoutDestination
    from sms.tasks import send_payout_destination_code_sms_task

    destination = _get_own(user, destination_id)
    if destination.status != PayoutDestination.Status.PENDING:
        raise ValidationError('This number is already confirmed.')
    step_up_service.claim_resend_slot(_sms_scope(destination))
    code = step_up_service.issue_code(_sms_scope(destination))
    send_payout_destination_code_sms_task.delay(str(destination.pk), code)
    return destination


def confirm_destination(user, destination_id, code):
    """The SMS code proves the person adding the number can read texts sent
    to it. The cooling-off period (usable_from) runs from when it was added,
    not from here, so confirming quickly doesn't shorten it."""
    from apps.payments.models import PayoutDestination

    destination = _get_own(user, destination_id)
    if destination.status != PayoutDestination.Status.PENDING:
        raise ValidationError('This number is already confirmed.')
    step_up_service.check_code(_sms_scope(destination), code)
    destination.status = PayoutDestination.Status.ACTIVE
    destination.confirmed_at = timezone.now()
    destination.save(update_fields=['status', 'confirmed_at', 'updated_at'])
    return destination


def remove_destination(user, destination_id):
    from apps.payments.models import PayoutDestination

    destination = _get_own(user, destination_id)
    destination.status = PayoutDestination.Status.REMOVED
    destination.removed_at = timezone.now()
    destination.save(update_fields=['status', 'removed_at', 'updated_at'])
    return destination


def resolve_for_payout(user, destination_id):
    """The destination a payout may use, or a ValidationError saying why not."""
    from apps.payments.models import PayoutDestination

    if not destination_id:
        raise ValidationError('Choose one of your saved payout numbers.')
    destination = PayoutDestination.objects.filter(pk=destination_id, user=user).first()
    if destination is None or destination.status == PayoutDestination.Status.REMOVED:
        raise ValidationError('Choose one of your saved payout numbers.')
    if destination.status == PayoutDestination.Status.PENDING:
        raise ValidationError('Confirm this payout number with the code we texted to it before using it.')
    if not destination.is_usable():
        raise ValidationError(
            f'This payout number can be used from {destination.usable_from:%d %b %Y %H:%M} UTC. '
            'New numbers have a 48-hour waiting period.'
        )
    return destination
