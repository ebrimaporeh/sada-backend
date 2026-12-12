"""Organization CRUD, membership, roles, invitations, and ownership transfer.

Permission checks throughout resolve via OrganizationMembership.role.permissions
(a JSONField list of apps.organizations.permissions.OrganizationPermission
values) -- this is a separate, per-organization system from the platform
RBAC in permissions/roles.py (Django Group/Permission-backed, global). See
apps/organizations/models.py's docstrings for why the mechanism differs
even though the shape (DB-backed roles holding resource grants) is the same.
"""
from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError, PermissionDenied
from django.db import transaction
from django.utils import timezone

from apps.users.models import User, Organization
from apps.organizations.models import OrganizationType, OrganizationRole, OrganizationMembership, OrganizationInvitation
from apps.organizations.permissions import OrganizationPermission, ALL_ORGANIZATION_PERMISSIONS

OWNER_ROLE_NAME = 'Owner'
DEFAULT_MEMBER_ROLE_NAME = 'Member'
# A plain member can create campaigns for the org out of the box; every
# other action needs an explicit grant from someone with manage_members.
DEFAULT_MEMBER_PERMISSIONS = [OrganizationPermission.CREATE_CAMPAIGN]

INVITATION_SALT = 'organization-invitation'
INVITATION_MAX_AGE = 60 * 60 * 24 * 14  # 14 days

# Only the Owner can hand these out, through a role or an assignment: each one
# is enough, on its own, to move money or redirect the organization's recovery
# channels. Without this, a member holding just manage_members could build a
# role with everything and assign it to themselves. One constant on purpose --
# every grant path below goes through _require_can_grant.
OWNER_ONLY_PERMISSIONS = frozenset({
    OrganizationPermission.MANAGE_MEMBERS.value,
    OrganizationPermission.MANAGE_ORGANIZATION.value,
    OrganizationPermission.WITHDRAW_FUNDS.value,
})


def get_membership(user: User, organization: Organization) -> OrganizationMembership | None:
    return OrganizationMembership.objects.filter(user=user, organization=organization).select_related('role').first()


def check_campaign_access(user: User, campaign, required_permission: str = None) -> None:
    """Shared by campaign_service.get_owner_campaign and payment_service's
    payout-request/history lookups, so the "individual vs org-owned
    campaign" access rule is defined exactly once. Individual campaign
    (campaign.organization_id is None): only campaign.owner qualifies,
    required_permission is irrelevant, identical to the pre-org-model
    behavior. Org-owned: the acting user must currently be a member, and
    if required_permission is given (one of
    apps.organizations.permissions.OrganizationPermission), their role
    must grant it. Raises Http404 for "no access at all" (so a non-member
    can't even confirm the campaign exists) and PermissionDenied for
    "member but lacking the specific permission" -- callers let both
    propagate; the frontend can then tell a member "you don't have
    permission" apart from a confusing not-found. Returns None on success."""
    from django.http import Http404

    if campaign.organization_id is None:
        if campaign.owner_id != user.id:
            raise Http404('Campaign not found.')
        return
    membership = get_membership(user, campaign.organization)
    if membership is None:
        raise Http404('Campaign not found.')
    if required_permission and required_permission not in membership.role.permissions:
        raise PermissionDenied(
            f"You don't have permission to do this for {campaign.organization.organization_name}."
        )


def require_permission(user: User, organization: Organization, permission: str) -> OrganizationMembership:
    """Returns the membership on success; raises PermissionDenied otherwise
    (not ValidationError -- this is an authorization failure, and the
    custom exception handler maps PermissionDenied to 403, matching every
    other permission check in this codebase)."""
    membership = get_membership(user, organization)
    if membership is None:
        raise PermissionDenied('You are not a member of this organization.')
    if permission not in membership.role.permissions:
        raise PermissionDenied(f"You don't have permission to do this for {organization.organization_name}.")
    return membership


def require_owner(user: User, organization: Organization) -> OrganizationMembership:
    membership = get_membership(user, organization)
    if membership is None:
        raise PermissionDenied('You are not a member of this organization.')
    if membership.role.name != OWNER_ROLE_NAME:
        raise PermissionDenied('Only the Owner can do this.')
    return membership


def _require_can_grant(actor_membership: OrganizationMembership, permissions) -> None:
    """The actor may only hand out permissions they hold themselves, and never
    the OWNER_ONLY_PERMISSIONS unless they are the Owner."""
    if actor_membership.role.name == OWNER_ROLE_NAME:
        return
    requested = set(permissions)
    reserved = requested & OWNER_ONLY_PERMISSIONS
    if reserved:
        labels = ', '.join(sorted(OrganizationPermission(p).label for p in reserved))
        raise PermissionDenied(f'Only the Owner can grant: {labels}.')
    beyond = requested - set(actor_membership.role.permissions)
    if beyond:
        labels = ', '.join(sorted(OrganizationPermission(p).label for p in beyond))
        raise PermissionDenied(f"You can't grant permissions you don't have: {labels}.")


def _cancel_pending_invitations_by(organization: Organization, user: User) -> None:
    OrganizationInvitation.objects.filter(
        organization=organization, invited_by=user, status=OrganizationInvitation.Status.PENDING,
    ).delete()


# ─── Organizations ──────────────────────────────────────────────────────────

def get_user_organizations(user: User) -> 'QuerySet[Organization]':
    return user.organizations


def get_organization(organization_id: str, user: User) -> Organization:
    """Any current member can view the organization's own detail -- this
    is not permission-gated beyond membership itself."""
    from django.shortcuts import get_object_or_404
    organization = get_object_or_404(Organization, pk=organization_id)
    if get_membership(user, organization) is None:
        raise PermissionDenied('You are not a member of this organization.')
    return organization


def get_all_organizations(search: str = None) -> 'QuerySet[Organization]':
    """Every organization -- the admin Fundraisers page's Organizations
    tab. Deliberately not membership-gated (unlike get_organization): the
    caller here is staff with the users_view resource grant, not a member,
    same relationship AdminUserListView/get_regular_users has to individual
    users."""
    qs = Organization.objects.select_related('organization_type').order_by('-created_at')
    if search:
        qs = qs.filter(organization_name__icontains=search)
    return qs


def get_organization_admin(organization_id: str) -> Organization:
    """Admin detail lookup -- no membership check, see get_all_organizations."""
    from django.shortcuts import get_object_or_404
    return get_object_or_404(Organization, pk=organization_id)


def get_organization_by_slug(slug: str) -> Organization:
    """Public lookup for the organization's own donation page (/give/<slug>)
    -- deliberately not membership-gated, same reasoning as a public
    campaign detail page: anyone (including a logged-out visitor) needs to
    be able to view this and donate. Every organization is eligible to
    receive direct donations by simply existing -- there's no separate
    "fundraising-enabled" flag on Organization today, matching how an
    org-owned campaign requires no additional verification/eligibility gate
    either (see project.md's campaign-status-machine note)."""
    from django.shortcuts import get_object_or_404
    return get_object_or_404(Organization, slug=slug)


def update_organization(
    user: User, organization: Organization, description: str = None, show_in_embed: bool = None,
) -> Organization:
    """Direct edit for organization_description/show_in_embed -- unlike
    phone/recovery email, neither is account-recovery-critical (see
    OrganizationChangeRequest's docstring for that distinction), so both are
    a plain permission-gated PATCH, not a change-request workflow."""
    require_permission(user, organization, OrganizationPermission.MANAGE_ORGANIZATION)
    update_fields = []
    if description is not None:
        organization.description = description
        update_fields.append('description')
    if show_in_embed is not None:
        organization.show_in_embed = show_in_embed
        update_fields.append('show_in_embed')
    if update_fields:
        organization.save(update_fields=update_fields)
    return organization


def upload_cover_image(user: User, organization: Organization, image_file) -> Organization:
    """Donation-page banner upload -- same permission gate as
    update_organization, same image-compression pattern as
    campaign_service.upload_cover."""
    require_permission(user, organization, OrganizationPermission.MANAGE_ORGANIZATION)
    if not image_file:
        raise ValidationError('No image provided.')
    from services.image_compression import process_image
    organization.cover_image = process_image(image_file, profile='organization_cover')
    organization.save(update_fields=['cover_image'])
    return organization


def upload_logo_image(user: User, organization: Organization, image_file) -> Organization:
    """Branding mark shown wherever the org appears across the platform
    (OrganizationOverview, fundraiser cards, etc.) -- distinct from
    cover_image (donation-page banner only). Same permission gate and
    compression pattern as upload_cover_image. Note this can also get set
    indirectly by verification_service on approval (copied from the
    verification photo) -- a manual upload here simply overwrites that."""
    require_permission(user, organization, OrganizationPermission.MANAGE_ORGANIZATION)
    if not image_file:
        raise ValidationError('No image provided.')
    from services.image_compression import process_image
    organization.logo = process_image(image_file, profile='logo')
    organization.save(update_fields=['logo'])
    return organization


@transaction.atomic
def create_organization(
    creator: User, organization_name: str, organization_type_slug: str,
    phone: str = '', phone_2: str = '',
    recovery_email_1: str = '', recovery_email_2: str = '',
) -> Organization:
    try:
        organization_type = OrganizationType.objects.get(slug=organization_type_slug, is_visible=True)
    except OrganizationType.DoesNotExist:
        raise ValidationError('That organization type is not currently available.')

    # Recovery emails aren't written here: an address nobody has proven
    # control of is just a name typed into a form. They go through the same
    # confirmation-link flow as a later change (below, once the Owner exists).
    organization = Organization.objects.create(
        organization_name=organization_name, organization_type=organization_type,
        created_by=creator, phone=phone, phone_2=phone_2,
    )
    owner_role = OrganizationRole.objects.create(
        organization=organization, name=OWNER_ROLE_NAME, permissions=list(ALL_ORGANIZATION_PERMISSIONS),
    )
    OrganizationRole.objects.create(
        organization=organization, name=DEFAULT_MEMBER_ROLE_NAME, permissions=list(DEFAULT_MEMBER_PERMISSIONS),
    )
    # The creator is the org's first contact person -- there's always a real
    # person to reach the moment the org exists, not just once someone
    # bothers to fill in a "contact person" field.
    OrganizationMembership.objects.create(user=creator, organization=organization, role=owner_role, is_contact_person=True)

    from services import organization_change_service
    proposed = []
    for field_name, address in (('recovery_email_1', recovery_email_1), ('recovery_email_2', recovery_email_2)):
        address = (address or '').strip()
        if address and address.lower() not in [a.lower() for _, a in proposed]:
            proposed.append((field_name, address))
    for field_name, address in proposed:
        organization_change_service.submit_change_request(organization, creator, field_name, address)
    return organization


def set_contact_person(organization: Organization, actor: User, target_user: User, is_contact_person: bool) -> OrganizationMembership:
    """Flags/unflags a member as one of the org's points of contact --
    replaces the old free-text Organization.contact_person_name. Not
    exclusive: any number of members can hold this flag (a "2nd contact
    person" is just another membership row with it set, not a hardcoded
    second slot), and there's no invariant requiring at least one -- same
    "basic, not over-engineered" posture as the rest of this launch-phase
    permission system."""
    require_permission(actor, organization, OrganizationPermission.MANAGE_MEMBERS)
    membership = get_membership(target_user, organization)
    if membership is None:
        raise ValidationError('That user is not a member of this organization.')
    membership.is_contact_person = is_contact_person
    membership.save(update_fields=['is_contact_person'])
    return membership


def get_contact_persons(organization: Organization) -> 'QuerySet[OrganizationMembership]':
    return organization.memberships.filter(is_contact_person=True).select_related('user')


# ─── Roles ───────────────────────────────────────────────────────────────────

def get_roles(organization: Organization) -> 'QuerySet[OrganizationRole]':
    return organization.roles.all()


def create_role(organization: Organization, actor: User, name: str, permissions: list) -> OrganizationRole:
    actor_membership = require_permission(actor, organization, OrganizationPermission.MANAGE_MEMBERS)
    if name in (OWNER_ROLE_NAME, DEFAULT_MEMBER_ROLE_NAME):
        raise ValidationError(f'"{name}" is a reserved role name.')
    invalid = set(permissions) - set(ALL_ORGANIZATION_PERMISSIONS)
    if invalid:
        raise ValidationError(f'Unknown permission(s): {", ".join(sorted(invalid))}')
    _require_can_grant(actor_membership, permissions)
    role = OrganizationRole(organization=organization, name=name, permissions=list(permissions))
    role.full_clean()
    role.save()
    return role


def update_role(role: OrganizationRole, actor: User, name: str = None, permissions: list = None) -> OrganizationRole:
    actor_membership = require_permission(actor, role.organization, OrganizationPermission.MANAGE_MEMBERS)
    if role.name == OWNER_ROLE_NAME:
        raise ValidationError('The Owner role cannot be edited.')
    if actor_membership.role_id == role.id:
        raise PermissionDenied("You can't edit the role you currently hold.")
    update_fields = []
    if name is not None and name != role.name:
        if name in (OWNER_ROLE_NAME, DEFAULT_MEMBER_ROLE_NAME):
            raise ValidationError(f'"{name}" is a reserved role name.')
        role.name = name
        update_fields.append('name')
    if permissions is not None:
        invalid = set(permissions) - set(ALL_ORGANIZATION_PERMISSIONS)
        if invalid:
            raise ValidationError(f'Unknown permission(s): {", ".join(sorted(invalid))}')
        # Only what this edit *adds* is a grant -- removing a permission, or
        # re-sending an unchanged list alongside a rename, never needs it.
        _require_can_grant(actor_membership, set(permissions) - set(role.permissions))
        role.permissions = list(permissions)
        update_fields.append('permissions')
    if update_fields:
        role.save(update_fields=update_fields)
    return role


def delete_role(role: OrganizationRole, actor: User) -> None:
    require_permission(actor, role.organization, OrganizationPermission.MANAGE_MEMBERS)
    if role.name in (OWNER_ROLE_NAME, DEFAULT_MEMBER_ROLE_NAME):
        raise ValidationError(f'"{role.name}" is a default role and cannot be deleted.')
    if role.memberships.exists():
        raise ValidationError('This role is still assigned to at least one member.')
    if role.invitations.filter(status=OrganizationInvitation.Status.PENDING).exists():
        raise ValidationError('This role has a pending invitation using it.')
    role.delete()


# ─── Membership ──────────────────────────────────────────────────────────────

def get_members(organization: Organization) -> 'QuerySet[OrganizationMembership]':
    return organization.memberships.select_related('user', 'role').all()


def _blocks_sole_owner_departure(membership: OrganizationMembership) -> bool:
    """True if removing this membership would leave `organization` with no
    Owner-role member while other members remain -- the one invariant this
    whole role/transfer system exists to protect. Shared by remove_member
    and user_service._anonymize_account (self/admin account deletion)."""
    if membership.role.name != OWNER_ROLE_NAME:
        return False
    return membership.organization.memberships.exclude(pk=membership.pk).exists()


def remove_member(organization: Organization, actor: User, target_user: User) -> None:
    """A member can always remove themselves (leaving an org needs no
    special permission); removing someone *else* needs manage_members."""
    target_membership = get_membership(target_user, organization)
    if target_membership is None:
        raise ValidationError('That user is not a member of this organization.')
    removed_by_someone_else = actor.id != target_user.id
    if removed_by_someone_else:
        require_permission(actor, organization, OrganizationPermission.MANAGE_MEMBERS)
    if _blocks_sole_owner_departure(target_membership):
        raise ValidationError(
            f'Transfer ownership of {organization.organization_name} to another member before removing this member.'
        )
    target_membership.delete()
    # A removed member's pending invitations must not outlive their authority
    # to have sent them.
    _cancel_pending_invitations_by(organization, target_user)

    # Only when someone else removed them -- a member who just left
    # (removed themselves) doesn't need an email telling them what they
    # just did.
    if removed_by_someone_else:
        from emails.tasks import send_organization_member_removed_email_task
        send_organization_member_removed_email_task.delay(str(target_user.id), str(organization.id))


def change_member_role(organization: Organization, actor: User, target_user: User, new_role: OrganizationRole) -> OrganizationMembership:
    actor_membership = require_permission(actor, organization, OrganizationPermission.MANAGE_MEMBERS)
    if new_role.organization_id != organization.id:
        raise ValidationError('That role does not belong to this organization.')
    target_membership = get_membership(target_user, organization)
    if target_membership is None:
        raise ValidationError('That user is not a member of this organization.')
    if target_membership.role.name == OWNER_ROLE_NAME or new_role.name == OWNER_ROLE_NAME:
        raise ValidationError('Use transfer_ownership to change who holds the Owner role.')
    if target_user.id == actor.id:
        raise PermissionDenied("You can't change your own role.")
    _require_can_grant(actor_membership, new_role.permissions)
    target_membership.role = new_role
    target_membership.save(update_fields=['role'])
    if OrganizationPermission.MANAGE_MEMBERS not in new_role.permissions:
        _cancel_pending_invitations_by(organization, target_user)
    return target_membership


def transfer_ownership(organization: Organization, current_owner: User, new_owner: User, password: str = '') -> None:
    """Atomic swap: new_owner -> Owner role, current_owner -> the org's
    default Member role. Immediate, no accept step on the receiving end --
    the initiator is already the trusted current Owner, unlike an
    invitation from a stranger. Because it hands over everything at once,
    it re-asks for the Owner's password (skipped, like account deletion, for
    a Google-only account that has none) so a stolen session alone can't give
    the organization away, and both people are emailed."""
    if current_owner.id == new_owner.id:
        raise ValidationError('You already own this organization.')
    require_owner(current_owner, organization)
    if current_owner.has_usable_password() and not current_owner.check_password(password or ''):
        raise ValidationError('Incorrect password.')

    with transaction.atomic():
        # Both rows locked up front, so two concurrent transfers can't each
        # read "I'm the Owner" and leave two Owners behind.
        locked = {
            m.user_id: m for m in OrganizationMembership.objects.select_for_update().filter(
                organization=organization, user_id__in=[current_owner.id, new_owner.id],
            )
        }
        current_membership = locked.get(current_owner.id)
        new_membership = locked.get(new_owner.id)
        if current_membership is None or current_membership.role.name != OWNER_ROLE_NAME:
            raise PermissionDenied('Only the current owner can transfer ownership.')
        if new_membership is None:
            raise ValidationError('The new owner must already be a member of this organization.')

        owner_role = current_membership.role
        fallback_role = organization.roles.filter(name=DEFAULT_MEMBER_ROLE_NAME).first()
        if fallback_role is None:
            raise ValidationError(f'{organization.organization_name} has no "{DEFAULT_MEMBER_ROLE_NAME}" role to fall back to.')

        current_membership.role = fallback_role
        current_membership.save(update_fields=['role'])
        new_membership.role = owner_role
        new_membership.save(update_fields=['role'])

    from emails.tasks import send_organization_ownership_transferred_email_task
    send_organization_ownership_transferred_email_task.delay(
        str(organization.id), str(current_owner.id), str(new_owner.id),
    )


# ─── Invitations ─────────────────────────────────────────────────────────────

def generate_invitation_token(invitation: OrganizationInvitation) -> str:
    """Not stored -- re-derived on demand (the email link and the
    authenticated "my invitations" list both call this independently, see
    OrganizationInvitationSerializer.get_token). signing.dumps() embeds a
    fresh timestamp each call, so two tokens for the same invitation are
    different strings, but both stay valid until INVITATION_MAX_AGE from
    when *they* were generated -- there's no single canonical token to leak
    by generating more than one."""
    return signing.dumps(str(invitation.id), salt=INVITATION_SALT)


def generate_invitation_url(invitation: OrganizationInvitation) -> str:
    return f'{settings.FRONTEND_URL}/invitations?token={generate_invitation_token(invitation)}'


def invite_member(organization: Organization, actor: User, email: str, role: OrganizationRole) -> OrganizationInvitation:
    actor_membership = require_permission(actor, organization, OrganizationPermission.MANAGE_MEMBERS)
    if role.organization_id != organization.id:
        raise ValidationError('That role does not belong to this organization.')
    if role.name == OWNER_ROLE_NAME:
        raise ValidationError('Ownership is granted by transfer, not invitation.')
    _require_can_grant(actor_membership, role.permissions)

    email = email.strip().lower()
    if OrganizationMembership.objects.filter(organization=organization, user__email__iexact=email).exists():
        raise ValidationError('That person is already a member of this organization.')
    if OrganizationInvitation.objects.filter(
        organization=organization, email__iexact=email, status=OrganizationInvitation.Status.PENDING,
    ).exists():
        raise ValidationError('There is already a pending invitation for that email.')

    invitation = OrganizationInvitation.objects.create(
        organization=organization, email=email, invited_by=actor, role=role,
    )
    from emails.tasks import send_organization_invitation_email_task
    send_organization_invitation_email_task.delay(str(invitation.id), generate_invitation_url(invitation))
    return invitation


def get_pending_invitations(organization: Organization) -> 'QuerySet[OrganizationInvitation]':
    return organization.invitations.filter(status=OrganizationInvitation.Status.PENDING).select_related('role', 'invited_by')


def _invitation_cutoff():
    return timezone.now() - timedelta(seconds=INVITATION_MAX_AGE)


def get_my_invitations(user: User) -> 'QuerySet[OrganizationInvitation]':
    # The serializer mints a fresh signed token on every listing, so the
    # token's own max_age never expires an old invitation by itself -- the
    # invitation's age has to, here and again at accept time.
    return OrganizationInvitation.objects.filter(
        email__iexact=user.email, status=OrganizationInvitation.Status.PENDING,
        created_at__gte=_invitation_cutoff(),
    ).select_related('organization', 'role', 'invited_by')


def _decode_invitation_token(token: str) -> OrganizationInvitation:
    from django.shortcuts import get_object_or_404
    try:
        invitation_id = signing.loads(token, salt=INVITATION_SALT, max_age=INVITATION_MAX_AGE)
    except signing.SignatureExpired:
        raise ValidationError('This invitation link has expired. Ask the organization to resend it.')
    except signing.BadSignature:
        raise ValidationError('Invalid invitation link.')
    invitation = get_object_or_404(OrganizationInvitation, pk=invitation_id)
    return invitation


def preview_invitation(token: str) -> OrganizationInvitation:
    """Public -- lets the frontend show "Org X invited you as Role Y"
    before the person has logged in/registered, since they may not have an
    account yet."""
    return _decode_invitation_token(token)


def _require_invitation_still_valid(invitation: OrganizationInvitation) -> None:
    """An invitation is the inviter's grant of a role, so it is only as good as
    the inviter's authority *now*, not when it was sent: someone removed or
    demoted since can't leave behind a way into the organization."""
    expired_message = 'This invitation has expired. Ask the organization to send a new one.'
    if invitation.created_at < _invitation_cutoff():
        raise ValidationError(expired_message)
    inviter_membership = (
        get_membership(invitation.invited_by, invitation.organization) if invitation.invited_by_id else None
    )
    if inviter_membership is None or OrganizationPermission.MANAGE_MEMBERS not in inviter_membership.role.permissions:
        raise ValidationError(expired_message)
    try:
        _require_can_grant(inviter_membership, invitation.role.permissions)
    except PermissionDenied:
        raise ValidationError(expired_message)


def accept_invitation(token: str, user: User) -> OrganizationMembership:
    invitation = _decode_invitation_token(token)
    if invitation.status != OrganizationInvitation.Status.PENDING:
        raise ValidationError('This invitation has already been responded to.')
    if invitation.email.lower() != user.email.lower():
        raise ValidationError('This invitation was sent to a different email address than your account.')
    _require_invitation_still_valid(invitation)

    with transaction.atomic():
        invitation.status = OrganizationInvitation.Status.ACCEPTED
        invitation.responded_at = timezone.now()
        invitation.save(update_fields=['status', 'responded_at'])
        membership, _ = OrganizationMembership.objects.get_or_create(
            user=user, organization=invitation.organization, defaults={'role': invitation.role},
        )
    return membership


def reject_invitation(token: str, user: User) -> OrganizationInvitation:
    invitation = _decode_invitation_token(token)
    if invitation.status != OrganizationInvitation.Status.PENDING:
        raise ValidationError('This invitation has already been responded to.')
    if invitation.email.lower() != user.email.lower():
        raise ValidationError('This invitation was sent to a different email address than your account.')

    invitation.status = OrganizationInvitation.Status.REJECTED
    invitation.responded_at = timezone.now()
    invitation.save(update_fields=['status', 'responded_at'])
    return invitation


def cancel_invitation(invitation: OrganizationInvitation, actor: User) -> None:
    require_permission(actor, invitation.organization, OrganizationPermission.MANAGE_MEMBERS)
    if invitation.status != OrganizationInvitation.Status.PENDING:
        raise ValidationError('This invitation has already been responded to.')
    invitation.delete()


def resend_invitation(invitation: OrganizationInvitation, actor: User) -> OrganizationInvitation:
    require_permission(actor, invitation.organization, OrganizationPermission.MANAGE_MEMBERS)
    if invitation.status != OrganizationInvitation.Status.PENDING:
        raise ValidationError('This invitation has already been responded to.')
    if invitation.created_at < _invitation_cutoff():
        # Resending an expired invitation is how an admin renews it; the
        # age check runs off created_at, so renewing means restarting it.
        invitation.created_at = timezone.now()
        invitation.save(update_fields=['created_at'])
    from emails.tasks import send_organization_invitation_email_task
    send_organization_invitation_email_task.delay(str(invitation.id), generate_invitation_url(invitation))
    return invitation
