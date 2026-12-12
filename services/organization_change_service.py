from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.users.models import User, Organization, OrganizationChangeRequest

# Recovery emails skip admin review entirely -- the proposed address proving
# it controls its own inbox (by clicking the confirmation link sent there)
# is the approval, not a staff member eyeballing a text field. Phone numbers
# still go through the original admin-approval path below; only these two
# fields use the token-based self-service one.
#
# Because nothing else reviews them, only the Owner may propose one, and the
# Owner plus the addresses currently on file are told when one is proposed.
# They are contact addresses (withdrawal and security notices): they can no
# longer be used to sign in or to reset a password.
EMAIL_FIELDS = {OrganizationChangeRequest.Field.RECOVERY_EMAIL_1, OrganizationChangeRequest.Field.RECOVERY_EMAIL_2}

RECOVERY_EMAIL_CONFIRM_SALT = 'organization-recovery-email-confirm'
RECOVERY_EMAIL_CONFIRM_MAX_AGE = 60 * 60 * 24 * 7  # 7 days -- longer than the 24h email-verification link since this inbox may not be checked as often.


def generate_recovery_email_confirm_url(change_request: OrganizationChangeRequest) -> str:
    token = signing.dumps(str(change_request.id), salt=RECOVERY_EMAIL_CONFIRM_SALT)
    return f'{settings.FRONTEND_URL}/confirm-recovery-email?token={token}'


def submit_change_request(organization: Organization, submitted_by: User, field_name: str, proposed_value: str) -> OrganizationChangeRequest:
    """`submitted_by` must be a current member of `organization` -- which
    org this targets is no longer inferable from the user alone (a user can
    belong to several), so both are required. Which *permission* a member
    needs to submit one is enforced at the API layer
    (OrganizationChangeRequestSubmitView, requires MANAGE_ORGANIZATION) --
    this only enforces the base "must actually be a member" invariant as a
    defense-in-depth backstop, not the real authorization check."""
    if not organization.memberships.filter(user=submitted_by).exists():
        raise ValidationError('You must be a member of this organization to request this change.')
    if field_name in EMAIL_FIELDS:
        from services import organization_service
        organization_service.require_owner(submitted_by, organization)

    current = getattr(organization, field_name, '') or ''
    if proposed_value == current:
        raise ValidationError('That is already the current value.')
    if field_name in EMAIL_FIELDS:
        _require_recovery_email_unclaimed(organization, proposed_value)

    if organization.change_requests.filter(
        field_name=field_name, status=OrganizationChangeRequest.Status.PENDING,
    ).exists():
        raise ValidationError('There is already a pending change request for this field.')

    request = OrganizationChangeRequest.objects.create(
        organization=organization,
        submitted_by=submitted_by,
        field_name=field_name,
        current_value=current,
        proposed_value=proposed_value,
    )

    if field_name in EMAIL_FIELDS:
        from emails.tasks import send_recovery_email_confirmation_email_task, send_recovery_email_change_notice_email_task
        send_recovery_email_confirmation_email_task.delay(str(request.id), generate_recovery_email_confirm_url(request))
        # Nothing to warn anyone about when there is no recovery address on
        # file yet (a new organization's first one).
        if organization.recovery_email_1 or organization.recovery_email_2:
            send_recovery_email_change_notice_email_task.delay(str(request.id))
    else:
        from emails.tasks import send_new_organization_change_request_notification_task
        send_new_organization_change_request_notification_task.delay(str(request.id))

    return request


def _require_recovery_email_unclaimed(organization: Organization, address: str) -> None:
    """One address, one organization: otherwise anyone could list a victim's
    inbox as their own recovery contact and have it copied on their
    withdrawal notices."""
    taken = Organization.objects.exclude(pk=organization.pk).filter(
        Q(recovery_email_1__iexact=address) | Q(recovery_email_2__iexact=address),
    ).exists()
    if taken:
        raise ValidationError('That address is already registered as a recovery email for another organization.')


def cancel_change_request(request_id: str, actor: User) -> OrganizationChangeRequest:
    """The Owner withdrawing a pending request (their own, or one a member
    raised before recovery emails became Owner-only). Reuses REJECTED rather
    than adding a status, with the reason recording who stopped it."""
    from services import organization_service

    request = _get_pending(request_id)
    organization_service.require_owner(actor, request.organization)
    request.status = OrganizationChangeRequest.Status.REJECTED
    request.rejection_reason = 'Cancelled by the organization Owner.'
    request.reviewed_by = actor
    request.reviewed_at = timezone.now()
    request.save(update_fields=['status', 'rejection_reason', 'reviewed_by', 'reviewed_at'])
    return request


def get_my_change_requests(user: User) -> 'QuerySet[OrganizationChangeRequest]':
    # SEC-22: a removed member must stop seeing the organization's change
    # requests (recovery emails, etc.), so only requests for organizations they
    # still belong to.
    return OrganizationChangeRequest.objects.filter(
        submitted_by=user,
        organization__memberships__user=user,
    ).distinct()


def get_all_change_requests(status: str = None, organization_id: str = None) -> 'QuerySet[OrganizationChangeRequest]':
    qs = OrganizationChangeRequest.objects.select_related('organization', 'submitted_by', 'reviewed_by')
    if status:
        qs = qs.filter(status=status)
    if organization_id:
        qs = qs.filter(organization_id=organization_id)
    return qs


def _get_pending(request_id: str) -> OrganizationChangeRequest:
    try:
        request = OrganizationChangeRequest.objects.select_related('organization', 'submitted_by').get(id=request_id)
    except OrganizationChangeRequest.DoesNotExist:
        raise ValidationError('Change request not found.')
    if request.status != OrganizationChangeRequest.Status.PENDING:
        raise ValidationError('This request has already been reviewed.')
    return request


def _write_proposed_value(request: OrganizationChangeRequest) -> None:
    setattr(request.organization, request.field_name, request.proposed_value)
    request.organization.save(update_fields=[request.field_name])


def _mark_approved(request: OrganizationChangeRequest, reviewed_by: User = None) -> None:
    with transaction.atomic():
        request.status = OrganizationChangeRequest.Status.APPROVED
        request.reviewed_by = reviewed_by
        request.reviewed_at = timezone.now()
        request.save(update_fields=['status', 'reviewed_by', 'reviewed_at'])
        _write_proposed_value(request)


def approve_change_request(request_id: str, admin_user: User) -> OrganizationChangeRequest:
    from emails.tasks import send_organization_change_request_reviewed_email_task

    request = _get_pending(request_id)
    if request.field_name in EMAIL_FIELDS:
        raise ValidationError(
            'Recovery email changes are confirmed by the new address itself, not by an admin -- '
            'nothing to approve here. You can still reject it if it looks suspicious.'
        )
    _mark_approved(request, reviewed_by=admin_user)

    send_organization_change_request_reviewed_email_task.delay(str(request.id))
    return request


def confirm_recovery_email_change(token: str) -> OrganizationChangeRequest:
    """Self-service approval for a pending recovery-email change -- reached
    by clicking the link sent to the *proposed* address (see
    generate_recovery_email_confirm_url), not by an admin. Proving control
    of that inbox is the entire trust check; there is no separate review
    step for these two fields (see EMAIL_FIELDS)."""
    from emails.tasks import send_organization_change_request_reviewed_email_task

    try:
        request_id = signing.loads(token, salt=RECOVERY_EMAIL_CONFIRM_SALT, max_age=RECOVERY_EMAIL_CONFIRM_MAX_AGE)
    except signing.SignatureExpired:
        raise ValidationError('This confirmation link has expired. Please request the change again.')
    except signing.BadSignature:
        raise ValidationError('Invalid confirmation link.')

    request = _get_pending(request_id)
    if request.field_name not in EMAIL_FIELDS:
        raise ValidationError('This confirmation link is not valid for that type of change.')
    _require_recovery_email_unclaimed(request.organization, request.proposed_value)

    _mark_approved(request, reviewed_by=None)

    send_organization_change_request_reviewed_email_task.delay(str(request.id))
    return request


def reject_change_request(request_id: str, admin_user: User, reason: str = '') -> OrganizationChangeRequest:
    from emails.tasks import send_organization_change_request_reviewed_email_task

    request = _get_pending(request_id)
    request.status = OrganizationChangeRequest.Status.REJECTED
    request.rejection_reason = reason
    request.reviewed_by = admin_user
    request.reviewed_at = timezone.now()
    request.save(update_fields=['status', 'rejection_reason', 'reviewed_by', 'reviewed_at'])

    send_organization_change_request_reviewed_email_task.delay(str(request.id))
    return request
