from django.contrib.auth import authenticate
from django.core import signing
from django.core.exceptions import ValidationError, PermissionDenied
from django.conf import settings
from rest_framework_simplejwt.tokens import RefreshToken

from apps.users.models import User
from . import user_service

EMAIL_VERIFICATION_SALT = 'email-verification'
EMAIL_VERIFICATION_MAX_AGE = 60 * 60 * 24  # 24 hours, matches the email copy


def _get_tokens_for_user(user: User) -> dict:
    refresh = RefreshToken.for_user(user)
    return {
        'access': str(refresh.access_token),
        'refresh': str(refresh),
    }


def generate_email_verification_url(user: User) -> str:
    token = signing.dumps(str(user.id), salt=EMAIL_VERIFICATION_SALT)
    return f'{settings.FRONTEND_URL}/verify-email?token={token}'


def register_user(email: str, password: str, **kwargs) -> User:
    # No tokens are issued here - the account can't be used to log in until
    # the verification email below is confirmed (see login_user's
    # email_verified check), so there's nothing valid to authenticate yet.
    from emails.tasks import send_welcome_email_task, send_verification_email_task

    user = user_service.create_user(email=email, password=password, **kwargs)
    send_welcome_email_task.delay(str(user.id))
    send_verification_email_task.delay(str(user.id), generate_email_verification_url(user))
    return user


def login_user(email: str, password: str) -> tuple[User, dict]:
    user = authenticate(email=email, password=password)
    if user is None:
        raise ValidationError('Invalid email or password.')
    if not user.is_active:
        raise ValidationError('Your account has been deactivated.')
    if not user.email_verified:
        raise ValidationError('Please verify your email before logging in. Check your inbox for the verification link.')
    tokens = _get_tokens_for_user(user)
    return user, tokens


def revoke_all_refresh_tokens(user: User) -> int:
    """Blacklists every refresh token the user still holds (SEC-10), so a
    password change or reset ends every other session instead of leaving a
    stolen refresh token good for the rest of its lifetime. Access tokens
    already issued stay valid until they expire (JWT_ACCESS_TOKEN_LIFETIME_MINUTES).
    Returns how many tokens were newly blacklisted."""
    from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

    live = OutstandingToken.objects.filter(user=user, blacklistedtoken__isnull=True)
    created = BlacklistedToken.objects.bulk_create(
        [BlacklistedToken(token=token) for token in live], ignore_conflicts=True,
    )
    return len(created)


def change_password(user: User, old_password: str, new_password: str) -> dict:
    from emails.tasks import send_password_changed_email_task
    from sms.tasks import send_password_changed_sms_task

    if not user.check_password(old_password):
        raise ValidationError('Old password is incorrect.')
    user.set_password(new_password)
    user.save(update_fields=['password'])
    revoke_all_refresh_tokens(user)
    send_password_changed_email_task.delay(str(user.id))
    send_password_changed_sms_task.delay(str(user.id))
    return _get_tokens_for_user(user)


def set_password(user: User, new_password: str) -> dict:
    """For accounts with no usable password yet (Google-only signups) -
    unlike change_password, doesn't require an old password to check."""
    from emails.tasks import send_password_changed_email_task
    from sms.tasks import send_password_changed_sms_task

    if user.has_usable_password():
        raise ValidationError('Your account already has a password. Use change password instead.')
    user.set_password(new_password)
    user.save(update_fields=['password'])
    revoke_all_refresh_tokens(user)
    send_password_changed_email_task.delay(str(user.id))
    send_password_changed_sms_task.delay(str(user.id))
    return _get_tokens_for_user(user)


def verify_email(token: str) -> User:
    try:
        user_id = signing.loads(token, salt=EMAIL_VERIFICATION_SALT, max_age=EMAIL_VERIFICATION_MAX_AGE)
    except signing.SignatureExpired:
        raise ValidationError('This verification link has expired. Please request a new one.')
    except signing.BadSignature:
        raise ValidationError('Invalid verification token.')

    try:
        user = User.objects.get(id=user_id)
    except User.DoesNotExist:
        raise ValidationError('Invalid verification token.')

    if not user.email_verified:
        user.email_verified = True
        user.save(update_fields=['email_verified'])
    return user


def resend_verification_email(email: str) -> None:
    from emails.tasks import send_verification_email_task

    try:
        user = User.objects.get(email=email.lower())
    except User.DoesNotExist:
        return  # don't leak whether an email is registered
    if user.email_verified:
        return
    send_verification_email_task.delay(str(user.id), generate_email_verification_url(user))


def request_password_reset(email: str) -> None:
    """Drop-in replacement for django-rest-passwordreset's own
    ResetPasswordRequestToken view (see apps/authentication/urls.py for how
    this shadows it at the same URL).

    The link only ever goes to the account's own address, and only an
    account's own login email can request one: an organization's recovery
    emails are contact addresses, not a way back in. Anything that isn't an
    eligible account is silently ignored, so the response is identical
    whether or not the address has an account (no enumeration), and
    returns None either way.
    """
    from django_rest_passwordreset.models import ResetPasswordToken
    from emails.tasks import send_password_reset_email_task

    user = User.objects.filter(email__iexact=email.strip()).first()
    if user is None or not user.eligible_for_reset():
        return

    token = user.password_reset_tokens.first() or ResetPasswordToken.objects.create(user=user)
    reset_url = f'{settings.FRONTEND_URL.rstrip("/")}/reset-password?token={token.key}'
    send_password_reset_email_task.delay(str(user.id), reset_url)
