"""Phase 2 of the security audit (SEC-07, SEC-08, SEC-12, SEC-20, SEC-23):
a member with a delegated permission must not be able to widen their own
access, redirect the organization's recovery channels, or keep a way in
after losing their authority."""
from datetime import timedelta
from unittest.mock import patch

from django.core import mail, signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.organizations.models import OrganizationInvitation, OrganizationMembership, OrganizationRole
from apps.organizations.permissions import ALL_ORGANIZATION_PERMISSIONS, OrganizationPermission as P
from apps.users.models import OrganizationChangeRequest, User
import services.organization_change_service as change_service
import services.organization_service as organization_service
from tests.test_organizations import make_member, make_org_and_owner

RESERVED = [P.MANAGE_MEMBERS.value, P.MANAGE_ORGANIZATION.value, P.WITHDRAW_FUNDS.value]


def make_invitation(org, inviter, role, email='invitee@example.com'):
    return OrganizationInvitation.objects.create(
        organization=org, email=email, role=role, invited_by=inviter,
    )


def token_for(invitation):
    return organization_service.generate_invitation_token(invitation)


class RoleEscalationTest(APITestCase):
    """SEC-07: the audited chain was manage_members -> create an all-permission
    role -> assign it to yourself."""

    def setUp(self):
        self.owner, self.org = make_org_and_owner()
        self.manager, self.manager_role = make_member(
            self.org, permissions=[P.MANAGE_MEMBERS.value, P.CREATE_CAMPAIGN.value],
        )

    def test_manager_cannot_mint_an_all_permission_role(self):
        with self.assertRaises(PermissionDenied):
            organization_service.create_role(self.org, self.manager, 'Super', list(ALL_ORGANIZATION_PERMISSIONS))
        self.assertFalse(OrganizationRole.objects.filter(organization=self.org, name='Super').exists())

    def test_manager_cannot_grant_each_reserved_permission(self):
        for perm in RESERVED:
            with self.assertRaises(PermissionDenied, msg=perm):
                organization_service.create_role(self.org, self.manager, f'R-{perm}', [perm])

    def test_manager_cannot_grant_a_permission_they_do_not_hold(self):
        with self.assertRaises(PermissionDenied):
            organization_service.create_role(self.org, self.manager, 'Editors', [P.EDIT_CAMPAIGN.value])

    def test_manager_can_grant_permissions_they_hold(self):
        role = organization_service.create_role(self.org, self.manager, 'Creators', [P.CREATE_CAMPAIGN.value])
        self.assertEqual(role.permissions, [P.CREATE_CAMPAIGN.value])

    def test_manager_cannot_add_a_reserved_permission_to_an_existing_role(self):
        other, other_role = make_member(self.org, permissions=[P.CREATE_CAMPAIGN.value])
        with self.assertRaises(PermissionDenied):
            organization_service.update_role(other_role, self.manager, permissions=[P.CREATE_CAMPAIGN.value, P.WITHDRAW_FUNDS.value])
        other_role.refresh_from_db()
        self.assertEqual(other_role.permissions, [P.CREATE_CAMPAIGN.value])

    def test_manager_cannot_edit_the_role_they_currently_hold(self):
        with self.assertRaises(PermissionDenied):
            organization_service.update_role(self.manager_role, self.manager, permissions=list(ALL_ORGANIZATION_PERMISSIONS))

    def test_manager_can_remove_a_permission_and_rename_without_grant_rights(self):
        _, other_role = make_member(self.org, permissions=[P.CREATE_CAMPAIGN.value, P.WITHDRAW_FUNDS.value])
        updated = organization_service.update_role(other_role, self.manager, name='Trimmed', permissions=[P.CREATE_CAMPAIGN.value])
        self.assertEqual(updated.permissions, [P.CREATE_CAMPAIGN.value])

    def test_manager_cannot_change_their_own_role(self):
        member_role = OrganizationRole.objects.get(organization=self.org, name='Member')
        with self.assertRaises(PermissionDenied):
            organization_service.change_member_role(self.org, self.manager, self.manager, member_role)

    def test_manager_cannot_assign_a_role_carrying_reserved_permissions_to_someone_else(self):
        privileged = OrganizationRole.objects.create(
            organization=self.org, name='Treasurer', permissions=[P.WITHDRAW_FUNDS.value],
        )
        target, _ = make_member(self.org)
        with self.assertRaises(PermissionDenied):
            organization_service.change_member_role(self.org, self.manager, target, privileged)

    def test_manager_cannot_invite_into_a_privileged_role(self):
        privileged = OrganizationRole.objects.create(
            organization=self.org, name='Treasurer', permissions=[P.WITHDRAW_FUNDS.value],
        )
        with patch('emails.tasks.send_organization_invitation_email_task.delay'):
            with self.assertRaises(PermissionDenied):
                organization_service.invite_member(self.org, self.manager, 'x@example.com', privileged)

    def test_owner_can_still_do_all_of_it(self):
        role = organization_service.create_role(self.org, self.owner, 'Super', list(ALL_ORGANIZATION_PERMISSIONS))
        target, _ = make_member(self.org)
        membership = organization_service.change_member_role(self.org, self.owner, target, role)
        self.assertEqual(membership.role, role)
        updated = organization_service.update_role(role, self.owner, permissions=RESERVED)
        self.assertEqual(updated.permissions, RESERVED)
        with patch('emails.tasks.send_organization_invitation_email_task.delay'):
            inv = organization_service.invite_member(self.org, self.owner, 'x@example.com', role)
        self.assertEqual(inv.role, role)

    def test_full_audited_chain_fails_over_http(self):
        self.client.force_authenticate(self.manager)
        resp = self.client.post(
            reverse('organization-role-list', args=[self.org.id]),
            {'name': 'Super', 'permissions': list(ALL_ORGANIZATION_PERMISSIONS)}, format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        resp = self.client.patch(
            reverse('organization-member-detail', args=[self.org.id, self.manager.id]),
            {'role_id': str(OrganizationRole.objects.get(organization=self.org, name='Owner').id)}, format='json',
        )
        self.assertIn(resp.status_code, (status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN))
        self.assertEqual(organization_service.get_membership(self.manager, self.org).role, self.manager_role)


class InvitationAuthorityTest(APITestCase):
    """SEC-20: an invitation is only as good as its inviter's authority at
    acceptance time, and it expires."""

    def setUp(self):
        self.owner, self.org = make_org_and_owner()
        self.manager, _ = make_member(self.org, permissions=[P.MANAGE_MEMBERS.value, P.CREATE_CAMPAIGN.value])
        self.member_role = OrganizationRole.objects.get(organization=self.org, name='Member')
        self.invitee = User.objects.create_user(email='invitee@example.com', password='pass')

    def test_invitation_from_a_member_who_has_since_been_removed_cannot_be_accepted(self):
        inv = make_invitation(self.org, self.manager, self.member_role)
        OrganizationMembership.objects.filter(user=self.manager, organization=self.org).delete()
        with self.assertRaises(ValidationError):
            organization_service.accept_invitation(token_for(inv), self.invitee)
        self.assertIsNone(organization_service.get_membership(self.invitee, self.org))

    def test_removing_a_member_cancels_their_pending_invitations(self):
        inv = make_invitation(self.org, self.manager, self.member_role)
        organization_service.remove_member(self.org, self.owner, self.manager)
        self.assertFalse(OrganizationInvitation.objects.filter(pk=inv.pk).exists())

    def test_invitation_from_a_member_demoted_below_manage_members_cannot_be_accepted(self):
        inv = make_invitation(self.org, self.manager, self.member_role)
        organization_service.change_member_role(self.org, self.owner, self.manager, self.member_role)
        self.assertFalse(OrganizationInvitation.objects.filter(pk=inv.pk).exists())

    def test_invitation_whose_role_was_later_privileged_cannot_be_accepted_via_a_non_owner_inviter(self):
        role = OrganizationRole.objects.create(organization=self.org, name='Later', permissions=[P.CREATE_CAMPAIGN.value])
        inv = make_invitation(self.org, self.manager, role)
        role.permissions = [P.WITHDRAW_FUNDS.value]
        role.save()
        with self.assertRaises(ValidationError):
            organization_service.accept_invitation(token_for(inv), self.invitee)

    def test_expired_invitation_cannot_be_accepted_or_listed(self):
        inv = make_invitation(self.org, self.owner, self.member_role)
        OrganizationInvitation.objects.filter(pk=inv.pk).update(created_at=timezone.now() - timedelta(days=15))
        inv.refresh_from_db()
        with self.assertRaises(ValidationError):
            organization_service.accept_invitation(token_for(inv), self.invitee)
        self.assertEqual(organization_service.get_my_invitations(self.invitee).count(), 0)

    def test_resending_an_expired_invitation_renews_it(self):
        inv = make_invitation(self.org, self.owner, self.member_role)
        OrganizationInvitation.objects.filter(pk=inv.pk).update(created_at=timezone.now() - timedelta(days=15))
        inv.refresh_from_db()
        with patch('emails.tasks.send_organization_invitation_email_task.delay'):
            organization_service.resend_invitation(inv, self.owner)
        inv.refresh_from_db()
        membership = organization_service.accept_invitation(token_for(inv), self.invitee)
        self.assertEqual(membership.role, self.member_role)

    def test_a_valid_invitation_from_the_owner_still_works(self):
        inv = make_invitation(self.org, self.owner, self.member_role)
        membership = organization_service.accept_invitation(token_for(inv), self.invitee)
        self.assertEqual(membership.role, self.member_role)


class TransferOwnershipHardeningTest(APITestCase):
    """SEC-23."""

    def setUp(self):
        self.owner, self.org = make_org_and_owner()
        self.new_owner, _ = make_member(self.org)

    def test_requires_the_owners_password(self):
        for bad in (None, '', 'wrong'):
            with self.assertRaises(ValidationError):
                organization_service.transfer_ownership(self.org, self.owner, self.new_owner, bad)
        self.assertEqual(organization_service.get_membership(self.owner, self.org).role.name, 'Owner')

    @patch('emails.tasks.send_organization_ownership_transferred_email_task.delay')
    def test_correct_password_transfers_and_notifies_both(self, mock_notify):
        organization_service.transfer_ownership(self.org, self.owner, self.new_owner, 'pass')
        self.assertEqual(organization_service.get_membership(self.new_owner, self.org).role.name, 'Owner')
        mock_notify.assert_called_once_with(str(self.org.id), str(self.owner.id), str(self.new_owner.id))

    def test_account_without_a_usable_password_is_not_asked_for_one(self):
        self.owner.set_unusable_password()
        self.owner.save()
        organization_service.transfer_ownership(self.org, self.owner, self.new_owner, '')
        self.assertEqual(organization_service.get_membership(self.new_owner, self.org).role.name, 'Owner')

    def test_non_owner_cannot_transfer_even_with_their_own_password(self):
        bystander, _ = make_member(self.org)
        with self.assertRaises(PermissionDenied):
            organization_service.transfer_ownership(self.org, bystander, self.new_owner, 'pass')

    def test_malformed_user_id_is_a_400_not_a_500(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.post(
            reverse('organization-transfer-ownership', args=[self.org.id]),
            {'user_id': 'not-a-uuid', 'password': 'pass'}, format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_view_passes_the_password_through(self):
        self.client.force_authenticate(self.owner)
        url = reverse('organization-transfer-ownership', args=[self.org.id])
        bad = self.client.post(url, {'user_id': str(self.new_owner.id), 'password': 'nope'}, format='json')
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)
        with patch('emails.tasks.send_organization_ownership_transferred_email_task.delay'):
            ok = self.client.post(url, {'user_id': str(self.new_owner.id), 'password': 'pass'}, format='json')
        self.assertEqual(ok.status_code, status.HTTP_200_OK)


@patch('emails.tasks.send_recovery_email_change_notice_email_task.delay')
@patch('emails.tasks.send_recovery_email_confirmation_email_task.delay')
class RecoveryEmailOwnerOnlyTest(APITestCase):
    """SEC-08 (decision D4)."""

    def setUp(self):
        self.owner, self.org = make_org_and_owner()
        self.org.recovery_email_1 = 'ops@example.com'
        self.org.save()
        self.admin_member, _ = make_member(
            self.org, permissions=[P.MANAGE_ORGANIZATION.value, P.MANAGE_MEMBERS.value],
        )

    def test_non_owner_with_manage_organization_cannot_change_a_recovery_email(self, mock_confirm, mock_notice):
        for field in ('recovery_email_1', 'recovery_email_2'):
            with self.assertRaises(PermissionDenied):
                change_service.submit_change_request(self.org, self.admin_member, field, 'attacker@example.com')
        self.assertFalse(OrganizationChangeRequest.objects.exists())
        mock_confirm.assert_not_called()

    def test_non_owner_with_manage_organization_can_still_change_phones(self, mock_confirm, mock_notice):
        with patch('emails.tasks.send_new_organization_change_request_notification_task.delay'):
            req = change_service.submit_change_request(self.org, self.admin_member, 'phone', '7001234')
        self.assertEqual(req.status, OrganizationChangeRequest.Status.PENDING)

    def test_owner_can_change_and_current_addresses_are_notified(self, mock_confirm, mock_notice):
        req = change_service.submit_change_request(self.org, self.owner, 'recovery_email_2', 'backup@example.com')
        mock_confirm.assert_called_once()
        mock_notice.assert_called_once_with(str(req.id))

    def test_no_notice_for_a_first_recovery_email(self, mock_confirm, mock_notice):
        self.org.recovery_email_1 = ''
        self.org.save()
        change_service.submit_change_request(self.org, self.owner, 'recovery_email_1', 'first@example.com')
        mock_confirm.assert_called_once()
        mock_notice.assert_not_called()

    def test_notice_email_reaches_owner_and_current_recovery_addresses_but_not_the_proposed_one(self, mock_confirm, mock_notice):
        req = change_service.submit_change_request(self.org, self.owner, 'recovery_email_1', 'new@example.com')
        mail.outbox = []
        from emails.service import email_service
        self.assertTrue(email_service.send_recovery_email_change_notice_email(req))
        recipients = {addr for m in mail.outbox for addr in m.to}
        self.assertEqual(recipients, {self.owner.email, 'ops@example.com'})
        self.assertNotIn('new@example.com', recipients)

    def test_address_registered_to_another_org_is_rejected(self, mock_confirm, mock_notice):
        _, other = make_org_and_owner()
        other.recovery_email_1 = 'Taken@Example.com'
        other.save()
        with self.assertRaises(ValidationError):
            change_service.submit_change_request(self.org, self.owner, 'recovery_email_2', 'taken@example.com')

    def test_confirmation_is_refused_if_the_address_was_claimed_in_the_meantime(self, mock_confirm, mock_notice):
        req = change_service.submit_change_request(self.org, self.owner, 'recovery_email_2', 'race@example.com')
        _, other = make_org_and_owner()
        other.recovery_email_1 = 'race@example.com'
        other.save()
        token = signing.dumps(str(req.id), salt=change_service.RECOVERY_EMAIL_CONFIRM_SALT)
        with self.assertRaises(ValidationError):
            change_service.confirm_recovery_email_change(token)

    def test_owner_can_cancel_a_pending_request(self, mock_confirm, mock_notice):
        req = change_service.submit_change_request(self.org, self.owner, 'recovery_email_2', 'new@example.com')
        self.client.force_authenticate(self.owner)
        resp = self.client.post(reverse('organization-change-request-cancel', args=[req.id]))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        req.refresh_from_db()
        self.assertEqual(req.status, OrganizationChangeRequest.Status.REJECTED)
        self.assertEqual(req.reviewed_by, self.owner)

    def test_non_owner_cannot_cancel(self, mock_confirm, mock_notice):
        req = change_service.submit_change_request(self.org, self.owner, 'recovery_email_2', 'new@example.com')
        self.client.force_authenticate(self.admin_member)
        resp = self.client.post(reverse('organization-change-request-cancel', args=[req.id]))
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        req.refresh_from_db()
        self.assertEqual(req.status, OrganizationChangeRequest.Status.PENDING)

    def test_creating_an_org_sends_confirmations_instead_of_trusting_the_addresses(self, mock_confirm, mock_notice):
        user = User.objects.create_user(email='founder@example.com', password='pass')
        from tests.test_organizations import make_org_type
        org = organization_service.create_organization(
            user, organization_name='Fresh Org', organization_type_slug=make_org_type().slug,
            recovery_email_1='one@example.com', recovery_email_2='two@example.com',
        )
        org.refresh_from_db()
        self.assertEqual(org.recovery_email_1, '')
        self.assertEqual(org.recovery_email_2, '')
        self.assertEqual(mock_confirm.call_count, 2)
        self.assertEqual(
            set(OrganizationChangeRequest.objects.filter(organization=org).values_list('proposed_value', flat=True)),
            {'one@example.com', 'two@example.com'},
        )


class PasswordResetNoRecoveryEmailTest(APITestCase):
    """SEC-08 / SEC-12."""

    def setUp(self):
        self.url = reverse('auth-password-reset-request')
        self.owner, self.org = make_org_and_owner()
        self.org.recovery_email_1 = 'recover@example.com'
        self.org.save()

    def test_a_recovery_email_does_not_trigger_a_reset(self):
        mail.outbox = []
        resp = self.client.post(self.url, {'email': 'recover@example.com'})
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 0)

    def test_reset_for_the_owner_goes_only_to_their_own_address(self):
        mail.outbox = []
        resp = self.client.post(self.url, {'email': self.owner.email})
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.owner.email])
        self.assertNotIn('recover@example.com', mail.outbox[0].to + mail.outbox[0].cc)

    def test_stale_queued_task_with_to_email_still_goes_to_the_account_address(self):
        from emails.tasks import send_password_reset_email_task
        mail.outbox = []
        send_password_reset_email_task.apply(args=[str(self.owner.id), 'https://x/reset?token=t', 'recover@example.com'])
        self.assertEqual(mail.outbox[0].to, [self.owner.email])

    def test_response_is_identical_for_unknown_known_and_inactive_accounts(self):
        inactive = User.objects.create_user(email='gone@example.com', password='pass', is_active=False)
        bodies = [
            self.client.post(self.url, {'email': e}) for e in (self.owner.email, 'nobody@example.com', inactive.email)
        ]
        self.assertEqual({r.status_code for r in bodies}, {status.HTTP_200_OK})
        self.assertEqual(len({str(r.data) for r in bodies}), 1)
