from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from apps.organizations.permissions import OrganizationPermission
from utils.validators import validate_gambia_phone
from .models import User, IdentityVerification, Organization, OrganizationVerification, OrganizationChangeRequest


class OrganizationSerializer(serializers.ModelSerializer):
    """Read-only for now - organization_name/organization_type are tied to
    what was (or will be) verified, so editing them post-registration is
    deliberately out of scope until the verification flow exists."""
    organization_type = serializers.CharField(source='organization_type.slug', read_only=True)
    logo = serializers.SerializerMethodField()

    class Meta:
        model = Organization
        fields = [
            'id', 'organization_name', 'organization_type',
            'phone', 'phone_2', 'recovery_email_1', 'recovery_email_2', 'logo', 'is_verified',
        ]

    def get_logo(self, obj):
        request = self.context.get('request')
        if obj.logo and request:
            return request.build_absolute_uri(obj.logo.url)
        return None


class UserSerializer(serializers.ModelSerializer):
    full_name = serializers.ReadOnlyField()
    is_moderator = serializers.ReadOnlyField()
    is_google_linked = serializers.ReadOnlyField()
    avatar = serializers.SerializerMethodField()
    has_usable_password = serializers.SerializerMethodField()
    organizations = serializers.SerializerMethodField()
    resources = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'first_name', 'last_name', 'full_name',
            'role', 'account_type', 'organizations', 'avatar', 'phone', 'bio', 'region',
            'default_payment_provider', 'default_payment_phone',
            'email_verified', 'is_verified', 'is_moderator', 'created_at',
            'show_total_raised',
            'notify_donations_received', 'notify_campaign_approved', 'notify_campaign_rejected',
            'notify_goal_reached', 'notify_new_comment', 'notify_new_update', 'notify_marketing',
            'has_usable_password', 'is_google_linked', 'resources',
        ]
        read_only_fields = ['id', 'email', 'role', 'account_type', 'email_verified', 'is_verified', 'created_at']

    def get_avatar(self, obj):
        request = self.context.get('request')
        if obj.avatar and request:
            return request.build_absolute_uri(obj.avatar.url)
        return None

    def get_has_usable_password(self, obj):
        return obj.has_usable_password()

    def get_resources(self, obj):
        # Every admin resource this user currently has access to -- the
        # frontend's dynamic source of truth for nav/route gating (see
        # src/utils/permissions.js), since permissions.roles.MANAGED_ROLES'
        # access is now admin-editable at runtime and can't be mirrored as
        # a hardcoded frontend map without going stale.
        from permissions.roles import get_user_resources
        return sorted(get_user_resources(obj))

    def get_organizations(self, obj):
        # Every organization this user is currently a member of -- a user
        # can belong to several now, see User.organizations. Each entry
        # also carries the member's role/permissions within that org, for
        # the frontend's profile switcher (mirrors the shape of `resources`
        # above: server-computed, not something the client derives itself).
        from apps.organizations.models import OrganizationMembership
        memberships = OrganizationMembership.objects.filter(user=obj).select_related('organization', 'role')
        return [
            {
                **OrganizationSerializer(m.organization, context=self.context).data,
                'role': m.role.name,
                'permissions': m.role.permissions,
            }
            for m in memberships
        ]


class UserUpdateSerializer(serializers.ModelSerializer):
    # Avatar uploads instantly through its own endpoint (POST /users/me/avatar/)
    # rather than riding along with text-field edits - see MyAvatarUploadView.
    class Meta:
        model = User
        fields = [
            'first_name', 'last_name', 'phone', 'bio', 'region',
            'default_payment_provider', 'default_payment_phone', 'show_total_raised',
            'notify_donations_received', 'notify_campaign_approved', 'notify_campaign_rejected',
            'notify_goal_reached', 'notify_new_comment', 'notify_new_update', 'notify_marketing',
        ]

    # DRF's own Serializer.to_internal_value catches a plain Django
    # ValidationError raised from a validate_<field> method (not just the
    # rest_framework one) and folds it into the same per-field error dict
    # -- no need to catch/re-raise it as serializers.ValidationError here.
    def validate_phone(self, value):
        return validate_gambia_phone(value)

    def validate_default_payment_phone(self, value):
        # PURA's numbering reform is complete -- see utils/validators.py's
        # own docstring. validate_gambia_phone is now the one shared rule
        # behind every phone field in the app, including the frontend's
        # matching check in SettingsPage.jsx's handlePaymentSubmit.
        return validate_gambia_phone(value)


class DeleteAccountSerializer(serializers.Serializer):
    # Optional at this layer -- delete_own_account() is what actually
    # decides whether a password is required (skipped for a Google-only
    # account with no usable password), since that's account state, not
    # request-shape validation.
    password = serializers.CharField(required=False, allow_blank=True, write_only=True)


class AdminUserSerializer(serializers.ModelSerializer):
    full_name = serializers.ReadOnlyField()
    avatar = serializers.SerializerMethodField()
    organizations = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'first_name', 'last_name', 'full_name',
            'role', 'account_type', 'organizations', 'avatar', 'phone', 'bio', 'region',
            'default_payment_provider', 'default_payment_phone',
            'is_active', 'email_verified', 'is_verified',
            'notify_donations_received', 'notify_campaign_approved', 'notify_campaign_rejected',
            'notify_goal_reached', 'notify_new_comment', 'notify_new_update', 'notify_marketing',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'account_type', 'created_at', 'updated_at']

    def get_avatar(self, obj):
        request = self.context.get('request')
        if obj.avatar and request:
            return request.build_absolute_uri(obj.avatar.url)
        return None

    def get_organizations(self, obj):
        from apps.organizations.models import OrganizationMembership
        memberships = OrganizationMembership.objects.filter(user=obj).select_related('organization', 'role')
        return [
            {
                **OrganizationSerializer(m.organization, context=self.context).data,
                'role': m.role.name,
                'permissions': m.role.permissions,
            }
            for m in memberships
        ]


class AdminUserListSerializer(serializers.ModelSerializer):
    """Lean projection for the admin Fundraisers table (UserListView) --
    that table only ever renders name/email/status/verification/joined, not
    the full profile AdminUserSerializer carries (bio, payment defaults,
    every notification preference, ...). Same reasoning as
    AdminCampaignListSerializer for the campaigns table. UserDetailView (the
    full profile page) still uses AdminUserSerializer -- this is list-only.

    No organization_type here -- a user can belong to zero, one, or several
    organizations now (see apps.organizations), so "this user's org type"
    isn't a coherent per-user field any more. The admin Organizations tab is
    its own Organization-backed list (AdminOrganizationListView), not a
    filter on this one -- see apps.organizations.views."""
    full_name = serializers.ReadOnlyField()

    class Meta:
        model = User
        fields = ['id', 'full_name', 'email', 'is_active', 'is_verified', 'created_at']


class AdminUserCreateSerializer(serializers.ModelSerializer):
    # Not a static ChoiceField - the set of assignable roles is the live
    # Role table (an admin can create new ones at runtime), so validity has
    # to be checked against the database, not a hardcoded pair.
    role = serializers.CharField()

    class Meta:
        model = User
        fields = ['email', 'first_name', 'last_name', 'phone', 'role']

    def validate_email(self, value):
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError('A user with this email already exists.')
        return value

    def validate_phone(self, value):
        return validate_gambia_phone(value)

    def validate_role(self, value):
        from permissions.roles import get_managed_role_slugs
        if value not in get_managed_role_slugs():
            raise serializers.ValidationError('Role must be one of the runtime-editable staff roles.')
        return value


class PublicFundraiserSerializer(serializers.ModelSerializer):
    """A campaign owner's public profile - deliberately minimal. Never add
    email, phone, role, payment fields, or anything from IdentityVerification/
    OrganizationVerification here; is_verified is the only verification-
    related field ever exposed publicly (just the badge, never the
    underlying ID/registration-document submission)."""
    full_name = serializers.ReadOnlyField()
    account_type = serializers.ReadOnlyField()
    organization_type = serializers.SerializerMethodField()
    avatar = serializers.SerializerMethodField()
    campaign_count = serializers.IntegerField(read_only=True)
    total_raised = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'full_name', 'account_type', 'organization_type', 'avatar', 'bio', 'region',
            'is_verified', 'campaign_count', 'total_raised', 'created_at',
        ]

    def get_organization_type(self, obj):
        org = getattr(obj, 'organization', None)
        return org.organization_type if org else None

    def get_avatar(self, obj):
        request = self.context.get('request')
        # Organizations upload a logo (via Organization.logo, set on
        # verification approval) rather than the generic User.avatar -
        # fall back to it so a fundraiser card isn't just blank/initials.
        image = obj.avatar or getattr(getattr(obj, 'organization', None), 'logo', None)
        if image and request:
            return request.build_absolute_uri(image.url)
        return None

    def get_total_raised(self, obj):
        if not obj.show_total_raised:
            return None
        return obj.total_raised or 0


class IdentityVerificationCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = IdentityVerification
        fields = ['id_type', 'id_number', 'id_photo_front', 'id_photo_back']

    def validate(self, data):
        if data.get('id_type') != IdentityVerification.IdType.PASSPORT and not data.get('id_photo_back'):
            raise serializers.ValidationError({'id_photo_back': 'Back photo is required for this ID type.'})
        return data


class IdentityVerificationSerializer(serializers.ModelSerializer):
    user_id = serializers.CharField(source='user.id', read_only=True)
    user_name = serializers.CharField(source='user.full_name', read_only=True)
    user_email = serializers.CharField(source='user.email', read_only=True)
    reviewed_by_name = serializers.SerializerMethodField()
    # Masked (last 4) for the owner and for admins alike -- the full number is
    # never returned by any endpoint. Reviewers compare it against the photo.
    id_number = serializers.SerializerMethodField()
    id_photo_front = serializers.SerializerMethodField()
    id_photo_back = serializers.SerializerMethodField()

    class Meta:
        model = IdentityVerification
        fields = [
            'id', 'user_id', 'user_name', 'user_email',
            'id_type', 'id_number', 'id_photo_front', 'id_photo_back',
            'status', 'rejection_reason', 'reviewed_by_name', 'reviewed_at', 'created_at',
        ]

    def get_reviewed_by_name(self, obj):
        return obj.reviewed_by.full_name if obj.reviewed_by else None

    def get_id_number(self, obj):
        from utils.helpers import mask_id_number
        return mask_id_number(obj.id_number)

    def get_id_photo_front(self, obj):
        # Presigned, 5-minute URL from the private bucket -- fresh on every
        # request, so never cached or stored by the client beyond that.
        request = self.context.get('request')
        if obj.id_photo_front and request:
            return request.build_absolute_uri(obj.id_photo_front.url)
        return None

    def get_id_photo_back(self, obj):
        request = self.context.get('request')
        if obj.id_photo_back and request:
            return request.build_absolute_uri(obj.id_photo_back.url)
        return None


class OrganizationVerificationCreateSerializer(serializers.ModelSerializer):
    # Not model-reflected: a submitter can belong to several orgs, so which
    # one this targets has to be explicit (see OrganizationVerificationSubmitView).
    organization_id = serializers.UUIDField()

    class Meta:
        model = OrganizationVerification
        fields = ['organization_id', 'registration_number', 'registration_document', 'organization_photo']


class OrganizationVerificationSerializer(serializers.ModelSerializer):
    organization_id = serializers.CharField(source='organization.id', read_only=True)
    organization_name = serializers.CharField(source='organization.organization_name', read_only=True)
    organization_type = serializers.CharField(source='organization.organization_type.slug', read_only=True)
    submitted_by_name = serializers.CharField(source='submitted_by.full_name', read_only=True)
    submitted_by_email = serializers.CharField(source='submitted_by.email', read_only=True)
    reviewed_by_name = serializers.SerializerMethodField()
    registration_document = serializers.SerializerMethodField()
    organization_photo = serializers.SerializerMethodField()

    class Meta:
        model = OrganizationVerification
        fields = [
            'id', 'organization_id', 'organization_name', 'organization_type', 'submitted_by_name', 'submitted_by_email',
            'registration_number', 'registration_document', 'organization_photo',
            'status', 'rejection_reason', 'reviewed_by_name', 'reviewed_at', 'created_at',
        ]

    def get_reviewed_by_name(self, obj):
        return obj.reviewed_by.full_name if obj.reviewed_by else None

    def _can_view_documents(self, obj) -> bool:
        """Registration certificate / org photo live in the private
        verification bucket (see apps/users/models.py) -- unlike the rest
        of this serializer's fields (status, registration number, reviewer
        name), which any org member can already see via
        MyOrganizationVerificationView. Viewing the actual documents needs
        manage_organization specifically, or platform staff reviewing it
        through the admin endpoints (HasResourceAccess already gates those
        views themselves, but this serializer is reused by both, so the
        check lives here once rather than twice)."""
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated:
            return False
        if user.is_staff or user.role == User.Role.ADMIN:
            return True
        from services.organization_service import get_membership
        membership = get_membership(user, obj.organization)
        return bool(membership and OrganizationPermission.MANAGE_ORGANIZATION in membership.role.permissions)

    def _absolute_url(self, field):
        request = self.context.get('request')
        if field and request:
            return request.build_absolute_uri(field.url)
        return None

    def get_registration_document(self, obj):
        if not self._can_view_documents(obj):
            return None
        return self._absolute_url(obj.registration_document)

    def get_organization_photo(self, obj):
        if not self._can_view_documents(obj):
            return None
        return self._absolute_url(obj.organization_photo)


class OrganizationChangeRequestCreateSerializer(serializers.ModelSerializer):
    # Not model-reflected on purpose: a User can belong to several orgs now,
    # so which one this targets has to be explicit -- see
    # OrganizationChangeRequestSubmitView, which resolves the actual
    # Organization instance from this id.
    organization_id = serializers.UUIDField()

    class Meta:
        model = OrganizationChangeRequest
        fields = ['organization_id', 'field_name', 'proposed_value']

    def validate(self, data):
        value = data.get('proposed_value', '').strip()
        if not value:
            raise serializers.ValidationError({'proposed_value': 'This field is required.'})

        field_name = data.get('field_name')
        if field_name in (OrganizationChangeRequest.Field.PHONE, OrganizationChangeRequest.Field.PHONE_2):
            try:
                value = validate_gambia_phone(value)
            except DjangoValidationError as exc:
                raise serializers.ValidationError({'proposed_value': exc.message}) from exc
        else:
            try:
                serializers.EmailField().run_validation(value)
            except serializers.ValidationError:
                raise serializers.ValidationError({'proposed_value': 'Invalid email address.'})

        data['proposed_value'] = value
        return data


class OrganizationChangeRequestSerializer(serializers.ModelSerializer):
    organization_id = serializers.CharField(source='organization.id', read_only=True)
    organization_name = serializers.CharField(source='organization.organization_name', read_only=True)
    submitted_by_name = serializers.CharField(source='submitted_by.full_name', read_only=True)
    submitted_by_email = serializers.CharField(source='submitted_by.email', read_only=True)
    field_label = serializers.CharField(source='get_field_name_display', read_only=True)
    reviewed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = OrganizationChangeRequest
        fields = [
            'id', 'organization_id', 'organization_name', 'submitted_by_name', 'submitted_by_email',
            'field_name', 'field_label', 'current_value', 'proposed_value',
            'status', 'rejection_reason', 'reviewed_by_name', 'reviewed_at', 'created_at',
        ]

    def get_reviewed_by_name(self, obj):
        return obj.reviewed_by.full_name if obj.reviewed_by else None
