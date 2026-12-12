from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils.html import strip_tags
from django.conf import settings
import logging

logger = logging.getLogger(__name__)


class EmailService:
    def _site_name(self) -> str:
        from apps.common.models import SiteSettings
        return SiteSettings.get_solo().site_name

    def _send(self, to: str, subject: str, template: str, context: dict, cc: list = None, attachments: list = None) -> bool:
        try:
            context = {'site_name': self._site_name(), 'frontend_url': settings.FRONTEND_URL, **context}
            html_content = render_to_string(template, context)
            reply_to = settings.EMAIL_REPLY_TO
            msg = EmailMultiAlternatives(
                subject=subject,
                body=strip_tags(html_content),
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[to],
                cc=cc or None,
                reply_to=[reply_to] if reply_to else None,
            )
            msg.attach_alternative(html_content, 'text/html')
            for attachment in attachments or []:
                # (filename, content, mimetype) tuples - Django's own attach() signature.
                msg.attach(*attachment)
            msg.send()
            return True
        except Exception as e:
            logger.error(f'Failed to send email to {to}: {e}')
            return False

    def send_welcome_email(self, user) -> bool:
        return self._send(
            to=user.email,
            subject=f'Welcome to {self._site_name()}!',
            template='emails/welcome.html',
            context={'user': user},
        )

    def send_password_reset_email(self, user, reset_url: str) -> bool:
        # Always the account's own address: a reset link is a credential, and
        # nothing a user (or an organization they belong to) can edit may
        # redirect it somewhere else.
        return self._send(
            to=user.email,
            subject=f'Reset your {self._site_name()} password',
            template='emails/password_reset.html',
            context={'user': user, 'reset_url': reset_url},
        )

    def send_password_changed_email(self, user) -> bool:
        return self._send(
            to=user.email,
            subject=f'Your {self._site_name()} password was changed',
            template='emails/password_changed.html',
            context={'user': user},
        )

    def send_step_up_code_email(self, user, code: str, purpose: str) -> bool:
        from services.step_up_service import PURPOSES, CODE_TTL_SECONDS
        return self._send(
            to=user.email,
            subject=f'Your {self._site_name()} verification code: {code}',
            template='emails/step_up_code.html',
            context={
                'user': user, 'code': code, 'action': PURPOSES.get(purpose, 'confirm an action'),
                'minutes': CODE_TTL_SECONDS // 60,
            },
        )

    def send_payout_destination_added_email(self, destination) -> bool:
        from utils.helpers import mask_phone
        return self._send(
            to=destination.user.email,
            subject=f'A payout number was added to your {self._site_name()} account',
            template='emails/payout_destination_added.html',
            context={
                'user': destination.user, 'masked_phone': mask_phone(destination.phone),
                'provider': destination.get_provider_display(), 'usable_from': destination.usable_from,
            },
        )

    def send_payout_requested_notice_email(self, recipient, payout) -> bool:
        from utils.helpers import mask_phone
        campaign = payout.campaign
        return self._send(
            to=recipient.email,
            subject=f'Withdrawal of D{payout.amount} requested from "{campaign.title}"',
            template='emails/payout_requested_notice.html',
            context={
                'recipient': recipient, 'campaign_title': campaign.title, 'amount': payout.amount,
                'masked_phone': mask_phone(payout.phone), 'provider': payout.get_provider_display(),
                'requested_by': (payout.requested_by.full_name or payout.requested_by.email) if payout.requested_by else 'Someone',
                'is_requester': bool(payout.requested_by_id and payout.requested_by_id == recipient.pk),
                'organization_name': campaign.organization.organization_name if campaign.organization_id and campaign.organization else '',
            },
        )

    def send_verification_email(self, user, verification_url: str) -> bool:
        return self._send(
            to=user.email,
            subject=f'Verify your {self._site_name()} email',
            template='emails/verification.html',
            context={'user': user, 'verification_url': verification_url},
        )

    def send_plain_email(self, to: str, subject: str, message: str) -> bool:
        try:
            reply_to = settings.EMAIL_REPLY_TO
            EmailMessage(
                subject=subject,
                body=message,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[to],
                reply_to=[reply_to] if reply_to else None,
            ).send()
            return True
        except Exception as e:
            logger.error(f'Failed to send email to {to}: {e}')
            return False

    def send_campaign_status_update_email(self, user, campaign, new_status: str, reason: str = '') -> bool:
        return self._send(
            to=user.email,
            subject=f'Campaign Status Update: {campaign.title}',
            template='emails/campaign_status_update.html',
            context={
                'campaign_owner_name': user.full_name or user.email,
                'campaign_title': campaign.title,
                'campaign_slug': campaign.slug,
                'new_status': new_status,
                'reason': reason,
            },
        )

    def send_campaign_suspended_email(self, user, campaign, reason: str = '', notes: str = '') -> bool:
        return self._send(
            to=user.email,
            subject=f'Your Campaign Has Been Suspended: {campaign.title}',
            template='emails/campaign_suspended.html',
            context={
                'campaign_owner_name': user.full_name or user.email,
                'campaign_title': campaign.title,
                'campaign_slug': campaign.slug,
                'reason': reason,
                'notes': notes,
            },
        )

    def send_donation_received_email(self, owner, donation) -> bool:
        is_org = donation.is_organization_donation
        return self._send(
            to=owner.email,
            subject=f'New donation to "{donation.destination_title}"!',
            template='emails/donation_received.html',
            context={
                'owner_name': owner.full_name or owner.email,
                'donor_name': donation.donor_display,
                'amount': donation.amount,
                'message': donation.message,
                'is_organization_donation': is_org,
                'destination_title': donation.destination_title,
                # Campaign donations link to the campaign's own manage page;
                # organization donations link to the org's Donations dashboard
                # (no campaign progress to show there, see the template).
                'destination_url': (
                    f'/organizations/{donation.organization_id}/donations' if is_org
                    else f'/my-campaigns/{donation.campaign.slug}'
                ),
                'campaign_raised': None if is_org else donation.campaign.raised,
                'campaign_goal': None if is_org else donation.campaign.goal,
                'campaign_progress_percent': None if is_org else donation.campaign.progress_percent,
            },
        )

    def send_donation_refunded_email(self, donor, donation) -> bool:
        is_org = donation.is_organization_donation
        return self._send(
            to=donor.email,
            subject=f'Your donation to "{donation.destination_title}" was refunded',
            template='emails/donation_refunded.html',
            context={
                'donor_name': donor.full_name or donor.email,
                'amount': donation.amount,
                'campaign_title': donation.destination_title,
                'destination_url': (
                    f'/give/{donation.organization.slug}' if is_org
                    else f'/campaigns/{donation.campaign.slug}'
                ),
                'payment_reference': donation.payment_reference,
                'reason': donation.refund_reason,
            },
        )

    def send_verification_reviewed_email(self, user, verification) -> bool:
        approved = verification.status == 'approved'
        return self._send(
            to=user.email,
            subject=f'Your {self._site_name()} identity verification was {"approved" if approved else "rejected"}',
            template='emails/verification_reviewed.html',
            context={
                'user': user,
                'approved': approved,
                'rejection_reason': verification.rejection_reason,
            },
        )

    def send_new_report_notification_email(self, moderator, report) -> bool:
        return self._send(
            to=moderator.email,
            subject=f'New report: "{report.campaign.title}"',
            template='emails/new_report_notification.html',
            context={
                'moderator_name': moderator.full_name or moderator.email,
                'campaign_title': report.campaign.title,
                'reason_label': report.get_reason_display(),
                'reporter_name': report.reported_by.full_name if report.reported_by else (report.reporter_name or 'Anonymous'),
                'description': report.description,
            },
        )

    def send_new_verification_notification_email(self, moderator, verification) -> bool:
        return self._send(
            to=moderator.email,
            subject=f'New identity verification from {verification.user.full_name or verification.user.email}',
            template='emails/new_verification_notification.html',
            context={
                'moderator_name': moderator.full_name or moderator.email,
                'submitter_name': verification.user.full_name or verification.user.email,
                'submitter_email': verification.user.email,
                'id_type_label': verification.get_id_type_display(),
            },
        )

    def send_organization_verification_reviewed_email(self, user, verification) -> bool:
        approved = verification.status == 'approved'
        return self._send(
            to=user.email,
            subject=f'Your {self._site_name()} organization verification was {"approved" if approved else "rejected"}',
            template='emails/organization_verification_reviewed.html',
            context={
                'user': user,
                'approved': approved,
                'rejection_reason': verification.rejection_reason,
            },
        )

    def send_new_organization_verification_notification_email(self, moderator, verification) -> bool:
        return self._send(
            to=moderator.email,
            subject=f'New organization verification from {verification.submitted_by.full_name or verification.submitted_by.email}',
            template='emails/new_organization_verification_notification.html',
            context={
                'moderator_name': moderator.full_name or moderator.email,
                'organization_name': verification.organization.organization_name,
                'submitter_name': verification.submitted_by.full_name or verification.submitted_by.email,
                'submitter_email': verification.submitted_by.email,
                'org_type_label': verification.organization.organization_type.name,
            },
        )

    def send_new_organization_change_request_notification_email(self, moderator, change_request) -> bool:
        return self._send(
            to=moderator.email,
            subject=f'New change request from {change_request.submitted_by.full_name or change_request.submitted_by.email}',
            template='emails/new_organization_change_request_notification.html',
            context={
                'moderator_name': moderator.full_name or moderator.email,
                'organization_name': change_request.organization.organization_name,
                'submitter_name': change_request.submitted_by.full_name or change_request.submitted_by.email,
                'submitter_email': change_request.submitted_by.email,
                'field_label': change_request.get_field_name_display(),
                'current_value': change_request.current_value,
                'proposed_value': change_request.proposed_value,
            },
        )

    def send_organization_invitation_email(self, invitation, invitation_url: str) -> bool:
        inviter_name = invitation.invited_by.full_name if invitation.invited_by else 'Someone'
        return self._send(
            to=invitation.email,
            subject=f'{inviter_name} invited you to join {invitation.organization.organization_name} on {self._site_name()}',
            template='emails/organization_invitation.html',
            context={
                'organization_name': invitation.organization.organization_name,
                'inviter_name': inviter_name,
                'role_name': invitation.role.name,
                'invitation_url': invitation_url,
            },
        )

    def send_organization_member_removed_email(self, user, organization) -> bool:
        return self._send(
            to=user.email,
            subject=f"You've been removed from {organization.organization_name}",
            template='emails/organization_member_removed.html',
            context={
                'user_name': user.full_name or user.email,
                'organization_name': organization.organization_name,
            },
        )

    def send_recovery_email_confirmation_email(self, change_request, confirm_url: str) -> bool:
        """Sent to the *proposed* address itself (not the submitter's own
        login email) -- clicking the link is what proves that address is
        real and under this organization's control, which is the entire
        approval for a recovery-email change. See
        organization_change_service.EMAIL_FIELDS."""
        return self._send(
            to=change_request.proposed_value,
            subject=f'Confirm you\'re the {change_request.get_field_name_display()} for {change_request.organization.organization_name}',
            template='emails/recovery_email_confirmation.html',
            context={
                'organization_name': change_request.organization.organization_name,
                'field_label': change_request.get_field_name_display(),
                'confirm_url': confirm_url,
            },
        )

    def send_recovery_email_change_notice_email(self, change_request) -> bool:
        """Heads-up that a recovery email is about to change, sent to the Owner
        and to each address currently on file -- the people who'd want to
        object. The proposed address gets its own confirmation email instead."""
        organization = change_request.organization
        owner_emails = [
            m.user.email for m in organization.memberships.filter(role__name='Owner').select_related('user')
        ]
        recipients, seen = [], set()
        for address in [*owner_emails, change_request.submitted_by.email,
                        organization.recovery_email_1, organization.recovery_email_2]:
            if address and address.lower() not in seen:
                seen.add(address.lower())
                recipients.append(address)

        settings_url = f'{settings.FRONTEND_URL.rstrip("/")}/organizations/{organization.id}/settings'
        sent_all = True
        for to in recipients:
            sent_all = self._send(
                to=to,
                subject=f'A recovery email for {organization.organization_name} is being changed',
                template='emails/recovery_email_change_notice.html',
                context={
                    'organization_name': organization.organization_name,
                    'field_label': change_request.get_field_name_display(),
                    'current_value': change_request.current_value,
                    'proposed_value': change_request.proposed_value,
                    'requested_by': change_request.submitted_by.full_name or change_request.submitted_by.email,
                    'settings_url': settings_url,
                },
            ) and sent_all
        return sent_all

    def send_organization_ownership_transferred_email(self, user, organization, other_user, became_owner: bool) -> bool:
        return self._send(
            to=user.email,
            subject=(
                f'You are now the Owner of {organization.organization_name}' if became_owner
                else f'Ownership of {organization.organization_name} was transferred'
            ),
            template='emails/organization_ownership_transferred.html',
            context={
                'user_name': user.full_name or user.email,
                'organization_name': organization.organization_name,
                'other_name': other_user.full_name or other_user.email,
                'became_owner': became_owner,
            },
        )

    def send_organization_change_request_reviewed_email(self, user, change_request) -> bool:
        approved = change_request.status == 'approved'
        return self._send(
            to=user.email,
            subject=f'Your {self._site_name()} {change_request.get_field_name_display()} change request was {"approved" if approved else "rejected"}',
            template='emails/organization_change_request_reviewed.html',
            context={
                'user': user,
                'approved': approved,
                'field_label': change_request.get_field_name_display(),
                'proposed_value': change_request.proposed_value,
                'rejection_reason': change_request.rejection_reason,
            },
        )

    def send_payout_update_email(self, owner, payout) -> bool:
        subject_by_status = {
            'completed': f'Your withdrawal of D{payout.net_amount} has arrived',
            'processing': f'Your withdrawal of D{payout.net_amount} is on its way',
            'pending': f'Your withdrawal of D{payout.net_amount} is on hold',
            'failed': f'Your withdrawal of D{payout.net_amount} could not be completed',
        }
        # Organizations' recovery emails are CC'd on withdrawal updates too -
        # this is real money moving, so every registered contact should see
        # it. The org (if any) belongs to the campaign, not the requesting
        # member -- owner.organization stopped existing once Organization
        # became a real multi-member entity (see apps.organizations); this
        # silently CC'd nobody from the moment that landed until now.
        org = payout.campaign.organization
        cc = [e for e in [getattr(org, 'recovery_email_1', ''), getattr(org, 'recovery_email_2', '')] if e] if org else []
        return self._send(
            to=owner.email,
            cc=cc,
            subject=subject_by_status.get(payout.status, f'Withdrawal update: {payout.campaign.title}'),
            template='emails/payout_update.html',
            context={
                'owner_name': owner.full_name or owner.email,
                'campaign_title': payout.campaign.title,
                'campaign_slug': payout.campaign.slug,
                'amount': payout.amount,
                'fee': payout.fee,
                'net_amount': payout.net_amount,
                'provider': payout.provider,
                'phone': payout.phone,
                'status': payout.status,
                'reference': payout.reference,
            },
        )


email_service = EmailService()
