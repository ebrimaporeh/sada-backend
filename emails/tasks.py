import logging
from celery import shared_task

logger = logging.getLogger(__name__)

RETRY_KWARGS = {'bind': True, 'max_retries': 3, 'default_retry_delay': 60}


def _retry_on_failure(task, sent: bool, description: str):
    """EmailService swallows send errors (returns False, logs, never raises) -
    turn a failed send back into an exception so Celery's retry actually fires."""
    if not sent:
        raise task.retry(exc=Exception(f'Email send failed: {description}'))


@shared_task(**RETRY_KWARGS)
def send_welcome_email_task(self, user_id):
    from apps.users.models import User
    from emails.service import email_service
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        logger.warning('send_welcome_email_task: user %s not found', user_id)
        return
    _retry_on_failure(self, email_service.send_welcome_email(user), f'welcome email to user {user_id}')


@shared_task(**RETRY_KWARGS)
def send_password_reset_email_task(self, user_id, reset_url, to_email=None):
    # to_email is ignored: tasks queued before recovery emails stopped being
    # reset destinations may still carry it, and a reset link only ever goes
    # to the account's own address.
    from apps.users.models import User
    from emails.service import email_service
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        logger.warning('send_password_reset_email_task: user %s not found', user_id)
        return
    _retry_on_failure(
        self, email_service.send_password_reset_email(user, reset_url),
        f'password reset email to user {user_id}',
    )


@shared_task(**RETRY_KWARGS)
def send_password_changed_email_task(self, user_id):
    from apps.users.models import User
    from emails.service import email_service
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        logger.warning('send_password_changed_email_task: user %s not found', user_id)
        return
    _retry_on_failure(self, email_service.send_password_changed_email(user), f'password changed email to user {user_id}')


@shared_task(**RETRY_KWARGS)
def send_verification_email_task(self, user_id, verification_url):
    from apps.users.models import User
    from emails.service import email_service
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        logger.warning('send_verification_email_task: user %s not found', user_id)
        return
    _retry_on_failure(self, email_service.send_verification_email(user, verification_url), f'verification email to user {user_id}')


@shared_task(**RETRY_KWARGS)
def send_campaign_status_update_email_task(self, user_id, campaign_id, new_status, reason=''):
    from apps.users.models import User
    from apps.campaigns.models import Campaign
    from emails.service import email_service
    try:
        user = User.objects.get(pk=user_id)
        campaign = Campaign.objects.get(pk=campaign_id)
    except (User.DoesNotExist, Campaign.DoesNotExist):
        logger.warning('send_campaign_status_update_email_task: user %s or campaign %s not found', user_id, campaign_id)
        return
    _retry_on_failure(
        self, email_service.send_campaign_status_update_email(user, campaign, new_status, reason),
        f'campaign status update email to user {user_id}',
    )


@shared_task(**RETRY_KWARGS)
def send_campaign_suspended_email_task(self, user_id, campaign_id, reason='', notes=''):
    from apps.users.models import User
    from apps.campaigns.models import Campaign
    from emails.service import email_service
    try:
        user = User.objects.get(pk=user_id)
        campaign = Campaign.objects.get(pk=campaign_id)
    except (User.DoesNotExist, Campaign.DoesNotExist):
        logger.warning('send_campaign_suspended_email_task: user %s or campaign %s not found', user_id, campaign_id)
        return
    _retry_on_failure(
        self, email_service.send_campaign_suspended_email(user, campaign, reason, notes),
        f'campaign suspended email to user {user_id}',
    )


@shared_task(**RETRY_KWARGS)
def send_donation_received_email_task(self, donation_id):
    from apps.donations.models import Donation
    from emails.service import email_service
    from services.donation_service import _donation_recipients
    try:
        donation = Donation.objects.select_related(
            'campaign', 'campaign__owner', 'organization',
        ).get(pk=donation_id)
    except Donation.DoesNotExist:
        logger.warning('send_donation_received_email_task: donation %s not found', donation_id)
        return
    recipients = [r for r in _donation_recipients(donation) if r and r.notify_donations_received]
    if not recipients:
        return
    if len(recipients) == 1:
        # Campaign donation (the common case) -- preserve the exact prior
        # single-recipient retry behavior.
        _retry_on_failure(
            self, email_service.send_donation_received_email(recipients[0], donation),
            f'donation received email for donation {donation_id}',
        )
        return
    # Direct organization donation: multiple recipients (every member
    # holding manage_organization). Deliberately don't route a failed send
    # through _retry_on_failure here -- that would retry the whole task and
    # re-send to every recipient who already succeeded. Failures are logged
    # instead; this is a notification convenience, not money-moving.
    for recipient in recipients:
        if not email_service.send_donation_received_email(recipient, donation):
            logger.warning(
                'send_donation_received_email_task: failed to email %s for donation %s',
                recipient.email, donation_id,
            )


@shared_task(**RETRY_KWARGS)
def send_payout_update_email_task(self, payout_id):
    from apps.payments.models import Payout
    from emails.service import email_service
    try:
        payout = Payout.objects.select_related('campaign', 'campaign__owner', 'requested_by').get(pk=payout_id)
    except Payout.DoesNotExist:
        logger.warning('send_payout_update_email_task: payout %s not found', payout_id)
        return
    from services.payment_service import get_payout_update_recipients
    recipients = get_payout_update_recipients(payout)
    if len(recipients) == 1:
        _retry_on_failure(self, email_service.send_payout_update_email(recipients[0], payout), f'payout update email for payout {payout_id}')
        return
    # Several recipients: don't retry the whole task (it would re-send to those who already got it).
    for recipient in recipients:
        if not email_service.send_payout_update_email(recipient, payout):
            logger.warning('send_payout_update_email_task: failed to email %s for payout %s', recipient.email, payout_id)


@shared_task(**RETRY_KWARGS)
def send_donation_refunded_email_task(self, donation_id):
    from apps.donations.models import Donation
    from emails.service import email_service
    try:
        donation = Donation.objects.select_related('campaign', 'organization', 'donor').get(pk=donation_id)
    except Donation.DoesNotExist:
        logger.warning('send_donation_refunded_email_task: donation %s not found', donation_id)
        return
    if not donation.donor:
        return
    _retry_on_failure(
        self, email_service.send_donation_refunded_email(donation.donor, donation),
        f'donation refunded email for donation {donation_id}',
    )


@shared_task(**RETRY_KWARGS)
def send_verification_reviewed_email_task(self, verification_id):
    from apps.users.models import IdentityVerification
    from emails.service import email_service
    try:
        verification = IdentityVerification.objects.select_related('user').get(pk=verification_id)
    except IdentityVerification.DoesNotExist:
        logger.warning('send_verification_reviewed_email_task: verification %s not found', verification_id)
        return
    _retry_on_failure(
        self, email_service.send_verification_reviewed_email(verification.user, verification),
        f'verification reviewed email for verification {verification_id}',
    )


def _get_moderation_staff():
    """Moderators and admins - everyone with report/verification review
    access (see permissions/roles.py). Broadcast recipients, not a single
    user, so these tasks don't use the retry-the-whole-task pattern above:
    one bad address shouldn't cause every other moderator to get a duplicate
    email on retry.
    """
    from apps.users.models import User
    return User.objects.filter(role__in=[User.Role.MODERATOR, User.Role.ADMIN], is_active=True)


@shared_task(bind=True)
def send_new_report_notification_task(self, report_id):
    from apps.campaigns.models import CampaignReport
    from emails.service import email_service
    try:
        report = CampaignReport.objects.select_related('campaign', 'reported_by').get(pk=report_id)
    except CampaignReport.DoesNotExist:
        logger.warning('send_new_report_notification_task: report %s not found', report_id)
        return
    for moderator in _get_moderation_staff():
        if not email_service.send_new_report_notification_email(moderator, report):
            logger.error('Failed to notify %s about report %s', moderator.email, report_id)


@shared_task(bind=True)
def send_new_verification_notification_task(self, verification_id):
    from apps.users.models import IdentityVerification
    from emails.service import email_service
    try:
        verification = IdentityVerification.objects.select_related('user').get(pk=verification_id)
    except IdentityVerification.DoesNotExist:
        logger.warning('send_new_verification_notification_task: verification %s not found', verification_id)
        return
    for moderator in _get_moderation_staff():
        if not email_service.send_new_verification_notification_email(moderator, verification):
            logger.error('Failed to notify %s about verification %s', moderator.email, verification_id)


@shared_task(**RETRY_KWARGS)
def send_organization_verification_reviewed_email_task(self, verification_id):
    from apps.users.models import OrganizationVerification
    from emails.service import email_service
    try:
        verification = OrganizationVerification.objects.select_related('submitted_by').get(pk=verification_id)
    except OrganizationVerification.DoesNotExist:
        logger.warning('send_organization_verification_reviewed_email_task: verification %s not found', verification_id)
        return
    _retry_on_failure(
        self, email_service.send_organization_verification_reviewed_email(verification.submitted_by, verification),
        f'organization verification reviewed email for verification {verification_id}',
    )


@shared_task(bind=True)
def send_new_organization_verification_notification_task(self, verification_id):
    from apps.users.models import OrganizationVerification
    from emails.service import email_service
    try:
        verification = OrganizationVerification.objects.select_related('submitted_by', 'organization', 'organization__organization_type').get(pk=verification_id)
    except OrganizationVerification.DoesNotExist:
        logger.warning('send_new_organization_verification_notification_task: verification %s not found', verification_id)
        return
    for moderator in _get_moderation_staff():
        if not email_service.send_new_organization_verification_notification_email(moderator, verification):
            logger.error('Failed to notify %s about organization verification %s', moderator.email, verification_id)


@shared_task(**RETRY_KWARGS)
def send_organization_change_request_reviewed_email_task(self, request_id):
    from apps.users.models import OrganizationChangeRequest
    from emails.service import email_service
    try:
        change_request = OrganizationChangeRequest.objects.select_related('submitted_by').get(pk=request_id)
    except OrganizationChangeRequest.DoesNotExist:
        logger.warning('send_organization_change_request_reviewed_email_task: request %s not found', request_id)
        return
    _retry_on_failure(
        self, email_service.send_organization_change_request_reviewed_email(change_request.submitted_by, change_request),
        f'organization change request reviewed email for request {request_id}',
    )


@shared_task(bind=True)
def send_new_organization_change_request_notification_task(self, request_id):
    from apps.users.models import OrganizationChangeRequest
    from emails.service import email_service
    try:
        change_request = OrganizationChangeRequest.objects.select_related('submitted_by', 'organization').get(pk=request_id)
    except OrganizationChangeRequest.DoesNotExist:
        logger.warning('send_new_organization_change_request_notification_task: request %s not found', request_id)
        return
    for moderator in _get_moderation_staff():
        if not email_service.send_new_organization_change_request_notification_email(moderator, change_request):
            logger.error('Failed to notify %s about organization change request %s', moderator.email, request_id)


@shared_task(**RETRY_KWARGS)
def send_organization_invitation_email_task(self, invitation_id, invitation_url):
    from apps.organizations.models import OrganizationInvitation
    from emails.service import email_service
    try:
        invitation = OrganizationInvitation.objects.select_related('organization', 'role', 'invited_by').get(pk=invitation_id)
    except OrganizationInvitation.DoesNotExist:
        logger.warning('send_organization_invitation_email_task: invitation %s not found', invitation_id)
        return
    _retry_on_failure(
        self, email_service.send_organization_invitation_email(invitation, invitation_url),
        f'organization invitation email for invitation {invitation_id}',
    )


@shared_task(**RETRY_KWARGS)
def send_organization_member_removed_email_task(self, user_id, organization_id):
    # Takes plain ids, not the OrganizationMembership itself -- by the time
    # this runs, remove_member() has already deleted that row; the User and
    # Organization rows are what's left to look up.
    from apps.users.models import User, Organization
    from emails.service import email_service
    try:
        user = User.objects.get(pk=user_id)
        organization = Organization.objects.get(pk=organization_id)
    except (User.DoesNotExist, Organization.DoesNotExist):
        logger.warning('send_organization_member_removed_email_task: user %s or organization %s not found', user_id, organization_id)
        return
    _retry_on_failure(
        self, email_service.send_organization_member_removed_email(user, organization),
        f'organization member removed email for user {user_id}',
    )


@shared_task(**RETRY_KWARGS)
def send_step_up_code_email_task(self, user_id, code, purpose):
    from apps.users.models import User
    from emails.service import email_service
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        logger.warning('send_step_up_code_email_task: user %s not found', user_id)
        return
    _retry_on_failure(self, email_service.send_step_up_code_email(user, code, purpose), f'step-up code to user {user_id}')


@shared_task(**RETRY_KWARGS)
def send_payout_destination_added_email_task(self, destination_id):
    from apps.payments.models import PayoutDestination
    from emails.service import email_service
    try:
        destination = PayoutDestination.objects.select_related('user').get(pk=destination_id)
    except PayoutDestination.DoesNotExist:
        logger.warning('send_payout_destination_added_email_task: %s not found', destination_id)
        return
    _retry_on_failure(
        self, email_service.send_payout_destination_added_email(destination),
        f'payout destination notice for {destination_id}',
    )


@shared_task(**RETRY_KWARGS)
def send_payout_requested_notice_task(self, payout_id):
    """SEC-26: tell the Owner and every withdraw_funds holder (by email and, if
    SMS is on, text) that a payout was requested. Each recipient is attempted
    independently so one bad address can't suppress the rest."""
    from apps.payments.models import Payout
    from emails.service import email_service
    from services.payment_service import get_payout_notice_recipients
    from sms.service import sms_service
    try:
        payout = Payout.objects.select_related(
            'campaign', 'campaign__owner', 'campaign__organization', 'requested_by',
        ).get(pk=payout_id)
    except Payout.DoesNotExist:
        logger.warning('send_payout_requested_notice_task: payout %s not found', payout_id)
        return
    results = []
    for recipient in get_payout_notice_recipients(payout.campaign):
        results.append(email_service.send_payout_requested_notice_email(recipient, payout))
        sms_service.send_payout_requested_notice_sms(recipient, payout)
    _retry_on_failure(self, all(results), f'payout request notice for payout {payout_id}')


@shared_task(**RETRY_KWARGS)
def send_recovery_email_change_notice_email_task(self, request_id):
    from apps.users.models import OrganizationChangeRequest
    from emails.service import email_service
    try:
        change_request = OrganizationChangeRequest.objects.select_related('submitted_by', 'organization').get(pk=request_id)
    except OrganizationChangeRequest.DoesNotExist:
        logger.warning('send_recovery_email_change_notice_email_task: request %s not found', request_id)
        return
    _retry_on_failure(
        self, email_service.send_recovery_email_change_notice_email(change_request),
        f'recovery email change notice for request {request_id}',
    )


@shared_task(**RETRY_KWARGS)
def send_organization_ownership_transferred_email_task(self, organization_id, old_owner_id, new_owner_id):
    from apps.users.models import Organization, User
    from emails.service import email_service
    try:
        organization = Organization.objects.get(pk=organization_id)
        old_owner = User.objects.get(pk=old_owner_id)
        new_owner = User.objects.get(pk=new_owner_id)
    except (Organization.DoesNotExist, User.DoesNotExist):
        logger.warning('send_organization_ownership_transferred_email_task: %s / %s / %s not found', organization_id, old_owner_id, new_owner_id)
        return
    # Both always attempted -- one failing mustn't suppress the other.
    results = [
        email_service.send_organization_ownership_transferred_email(old_owner, organization, new_owner, became_owner=False),
        email_service.send_organization_ownership_transferred_email(new_owner, organization, old_owner, became_owner=True),
    ]
    _retry_on_failure(self, all(results), f'ownership transfer notice for organization {organization_id}')


@shared_task(**RETRY_KWARGS)
def send_recovery_email_confirmation_email_task(self, request_id, confirm_url):
    from apps.users.models import OrganizationChangeRequest
    from emails.service import email_service
    try:
        change_request = OrganizationChangeRequest.objects.select_related('submitted_by', 'organization').get(pk=request_id)
    except OrganizationChangeRequest.DoesNotExist:
        logger.warning('send_recovery_email_confirmation_email_task: request %s not found', request_id)
        return
    _retry_on_failure(
        self, email_service.send_recovery_email_confirmation_email(change_request, confirm_url),
        f'recovery email confirmation for request {request_id}',
    )
