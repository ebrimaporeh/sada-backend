"""One-time codes that re-confirm "this is really the account holder" for
high-risk actions (payouts, adding a payout number) -- a stolen session or an
XSS in an open tab can drive the API, but can't read the account's inbox.

A code is a random 6-digit number, kept only as an HMAC in the *shared* cache
(Redis in production -- see settings CACHES['shared']; the default cache is
per-process and would lose a code issued by another worker). It expires after
10 minutes, allows 5 wrong guesses, and works once. The same primitives back
the SMS code that confirms a new payout number.

The code travels in the request body of the action it authorises (not a
header or cookie), so it keeps working unchanged if auth moves to cookies.

Fails closed: if the cache is unreachable the action is refused with a 503,
never waved through.
"""
import hashlib
import hmac
import logging
import secrets

from django.conf import settings
from django.core.cache import caches
from django.core.exceptions import ValidationError
from rest_framework.exceptions import APIException

logger = logging.getLogger(__name__)

CODE_TTL_SECONDS = 10 * 60
MAX_ATTEMPTS = 5
RESEND_COOLDOWN_SECONDS = 60

PURPOSE_PAYOUT = 'payout'
PURPOSE_PAYOUT_DESTINATION = 'payout_destination'
PURPOSES = {
    PURPOSE_PAYOUT: 'withdraw funds',
    PURPOSE_PAYOUT_DESTINATION: 'add a payout number',
}

INVALID_MESSAGE = 'That code is incorrect or has expired. Request a new one and try again.'
LOCKED_MESSAGE = 'Too many incorrect attempts. Request a new code and try again.'
MISSING_MESSAGE = 'Enter the 6-digit verification code we emailed you.'


class StepUpUnavailable(APIException):
    status_code = 503
    default_detail = 'Verification is temporarily unavailable. Please try again shortly.'
    default_code = 'step_up_unavailable'


def _cache():
    return caches['shared']


def _key(scope: str) -> str:
    return f'stepup:{scope}'


def _digest(scope: str, code: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), f'{scope}:{code}'.encode(), hashlib.sha256).hexdigest()


def user_scope(user, purpose: str) -> str:
    return f'{purpose}:{user.pk}'


def issue_code(scope: str) -> str:
    """Stores a fresh code for `scope` (replacing any earlier one, which stops
    working) and returns it in the clear -- for the caller to deliver."""
    code = f'{secrets.randbelow(10 ** 6):06d}'
    try:
        cache = _cache()
        cache.set(_key(scope), _digest(scope, code), CODE_TTL_SECONDS)
        cache.set(f'{_key(scope)}:attempts', 0, CODE_TTL_SECONDS)
    except Exception:
        logger.exception('step-up cache unavailable while issuing a code')
        raise StepUpUnavailable()
    return code


def claim_resend_slot(scope: str) -> None:
    """At most one new code a minute per scope; raises ValidationError otherwise."""
    try:
        allowed = _cache().add(f'stepup:cooldown:{scope}', 1, RESEND_COOLDOWN_SECONDS)
    except Exception:
        logger.exception('step-up cache unavailable while checking cooldown')
        raise StepUpUnavailable()
    if not allowed:
        raise ValidationError('Please wait a minute before requesting another code.')


def check_code(scope: str, code) -> None:
    """Raises ValidationError unless `code` is the live code for `scope`;
    consumes it on success so it can never be used twice."""
    code = str(code or '').strip()
    if not code:
        raise ValidationError(MISSING_MESSAGE)
    key = _key(scope)
    attempts_key = f'{key}:attempts'
    try:
        cache = _cache()
        stored = cache.get(key)
        if stored is None:
            raise ValidationError(INVALID_MESSAGE)
        if (cache.get(attempts_key) or 0) >= MAX_ATTEMPTS:
            cache.delete(key)
            raise ValidationError(LOCKED_MESSAGE)

        if not hmac.compare_digest(stored, _digest(scope, code)):
            try:
                attempts = cache.incr(attempts_key)
            except ValueError:  # counter expired between the two reads
                cache.set(attempts_key, 1, CODE_TTL_SECONDS)
                attempts = 1
            if attempts >= MAX_ATTEMPTS:
                cache.delete(key)
                raise ValidationError(LOCKED_MESSAGE)
            raise ValidationError(INVALID_MESSAGE)

        # delete() reports whether *this* call removed it, so two requests
        # racing with the same correct code can't both succeed.
        if not cache.delete(key):
            raise ValidationError(INVALID_MESSAGE)
        cache.delete(attempts_key)
    except ValidationError:
        raise
    except Exception:
        logger.exception('step-up cache unavailable while checking a code')
        raise StepUpUnavailable()


def request_user_code(user, purpose: str) -> int:
    """Emails the account's own address a code for `purpose`. Returns the
    lifetime in seconds."""
    if purpose not in PURPOSES:
        raise ValidationError('Unknown verification purpose.')
    scope = user_scope(user, purpose)
    claim_resend_slot(scope)
    code = issue_code(scope)

    from emails.tasks import send_step_up_code_email_task
    send_step_up_code_email_task.delay(str(user.pk), code, purpose)
    return CODE_TTL_SECONDS


def verify_user_code(user, purpose: str, code) -> None:
    check_code(user_scope(user, purpose), code)
