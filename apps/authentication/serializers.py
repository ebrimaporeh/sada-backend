from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ObjectDoesNotExist
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import TokenRefreshSerializer as JWTTokenRefreshSerializer
from apps.users.models import User
from utils.validators import validate_gambia_phone


class RegisterSerializer(serializers.Serializer):
    """Deliberately minimal - just enough to create the account. Name
    (individual) and organization profile details (organization) are no
    longer collected here; they're filled in during onboarding after
    signup, via the existing profile/organization update endpoints.
    `phone` is the one exception -- optional at signup (same
    validate_gambia_phone rule as every other phone field in the app),
    since it costs nothing to collect it up front and it's useful even
    before someone sets a payment phone or joins an organization."""
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, validators=[validate_password])
    password_confirm = serializers.CharField(write_only=True)
    phone = serializers.CharField(required=False, allow_blank=True, default='')
    # write_only + popped in validate() -- register_user()/create_user()
    # don't take this as a User field, RegisterView records it separately
    # via consent_service once the account actually exists.
    terms_accepted = serializers.BooleanField(write_only=True)

    def validate_phone(self, value):
        return validate_gambia_phone(value)

    def validate_terms_accepted(self, value):
        if not value:
            raise serializers.ValidationError('You must accept the Terms of Service to create an account.')
        return value

    def validate(self, data):
        if data['password'] != data.pop('password_confirm'):
            raise serializers.ValidationError({'password_confirm': 'Passwords do not match.'})
        data.pop('terms_accepted')
        return data

    def validate_email(self, value):
        if User.objects.filter(email=value.lower()).exists():
            raise serializers.ValidationError('A user with this email already exists.')
        return value.lower()


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)


class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True, validators=[validate_password])
    new_password_confirm = serializers.CharField(write_only=True)

    def validate(self, data):
        if data['new_password'] != data.pop('new_password_confirm'):
            raise serializers.ValidationError({'new_password_confirm': 'Passwords do not match.'})
        return data


class SetPasswordSerializer(serializers.Serializer):
    new_password = serializers.CharField(write_only=True, validators=[validate_password])
    new_password_confirm = serializers.CharField(write_only=True)

    def validate(self, data):
        if data['new_password'] != data.pop('new_password_confirm'):
            raise serializers.ValidationError({'new_password_confirm': 'Passwords do not match.'})
        return data


class RequestPasswordResetSerializer(serializers.Serializer):
    email = serializers.EmailField()


class StepUpRequestSerializer(serializers.Serializer):
    purpose = serializers.ChoiceField(choices=['payout', 'payout_destination'])


class TokenResponseSerializer(serializers.Serializer):
    access = serializers.CharField()
    refresh = serializers.CharField()


class TokenRefreshSerializer(serializers.Serializer):
    refresh = serializers.CharField()


class GoogleOAuthSerializer(serializers.Serializer):
    id_token = serializers.CharField()

    def validate_id_token(self, value):
        if not value:
            raise serializers.ValidationError('ID token is required.')
        return value


class SafeTokenRefreshSerializer(JWTTokenRefreshSerializer):
    """SimpleJWT 5.5.1 looks the user up with a bare objects.get(), so a
    refresh token whose user was since deleted raises DoesNotExist (a 500).
    Treat it like a deactivated account: 401 no_active_account."""

    def validate(self, attrs):
        try:
            return super().validate(attrs)
        except ObjectDoesNotExist:
            raise AuthenticationFailed(self.error_messages['no_active_account'], 'no_active_account')
