import hashlib
import logging

from django.conf import settings
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from decouple import config

from utils.client_ip import get_client_ip

logger = logging.getLogger(__name__)


class FailOpenMixin:
    """If the throttle cache raises (e.g. Redis is down), allow the request and
    log an error instead of turning every throttled endpoint, login included,
    into a 500. Step-up codes are different: they live in the separate
    'shared' cache and deliberately fail closed (services/step_up_service.py).

    Also hosts the THROTTLE_IP_LIMITS switch: with it False, throttles that
    key on the client IP are skipped, leaving only account-keyed limits (the
    per-email login throttle and per-user throttles for authenticated
    requests). Use it if the IP seen by the app turns out to be a shared
    proxy address, where IP limits would lock out everyone at once."""

    def get_ident(self, request):
        # DRF's own get_ident parses X-Forwarded-For, which is wrong behind
        # Cloudflare + Railway; use the verified client IP instead.
        return get_client_ip(request)

    # False on throttles keyed on something other than the client IP.
    ip_keyed = True

    def _skip_ip_limit(self, request):
        if not self.ip_keyed or getattr(settings, 'THROTTLE_IP_LIMITS', True):
            return False
        user = getattr(request, 'user', None)
        # Authenticated requests are keyed on the user, not the IP.
        return not (user is not None and user.is_authenticated)

    def allow_request(self, request, view):
        if self._skip_ip_limit(request):
            return True
        try:
            return super().allow_request(request, view)
        except Exception:
            logger.error('Throttle cache unavailable; allowing request (scope=%s)',
                         getattr(self, 'scope', None), exc_info=True)
            return True


class CustomAnonThrottle(FailOpenMixin, AnonRateThrottle):
    rate = config('API_RATE_LIMIT_ANON', default='100/hour')


class CustomUserThrottle(FailOpenMixin, UserRateThrottle):
    rate = config('API_RATE_LIMIT_USER', default='1000/hour')


def _bypassed() -> bool:
    # settings.THROTTLE_BYPASS is True only in the development and testing
    # settings modules. Never derive this from DEBUG (SEC-02).
    return bool(getattr(settings, 'THROTTLE_BYPASS', False))


class _DevBypassAnonThrottle(FailOpenMixin, AnonRateThrottle):
    """Anon throttle that no-ops when THROTTLE_BYPASS is on, so local dev/testing never gets locked out.

    Tight windows (10 requests/15min) are correct for production brute-force
    protection but trip immediately during normal interactive dev testing.
    """

    def allow_request(self, request, view):
        if _bypassed():
            return True
        return super().allow_request(request, view)


class LoginThrottle(_DevBypassAnonThrottle):
    scope = 'login'
    rate = '10/15min'  # not a valid DRF rate string - parse_rate is overridden below to honor it

    def parse_rate(self, rate):
        return (10, 15 * 60)


class LoginEmailThrottle(_DevBypassAnonThrottle):
    """Per-account login limit, alongside the per-IP LoginThrottle.

    Keyed on the submitted email so rotating IPs does not buy unlimited
    guesses at one account. The trade-off: someone can burn an account's
    budget to temporarily block its owner from logging in.
    """
    scope = 'login_email'
    ip_keyed = False  # keyed on the submitted email, stays on when IP limits are off
    rate = '10/15min'

    def parse_rate(self, rate):
        return (10, 15 * 60)

    def get_cache_key(self, request, view):
        try:
            email = request.data.get('email')
        except Exception:  # malformed body: the view's own validation will reject it
            return None
        if not isinstance(email, str) or not email.strip():
            return None
        digest = hashlib.sha256(email.strip().lower().encode()).hexdigest()
        return self.cache_format % {'scope': self.scope, 'ident': digest}


class RegisterThrottle(_DevBypassAnonThrottle):
    scope = 'register'
    rate = '10/hour'


class _DevBypassUserThrottle(FailOpenMixin, UserRateThrottle):
    """Per-user counterpart of _DevBypassAnonThrottle (no-op when THROTTLE_BYPASS is on)."""

    def allow_request(self, request, view):
        if _bypassed():
            return True
        return super().allow_request(request, view)


class PayoutThrottle(_DevBypassUserThrottle):
    # Payout requests are rare and move real money; a handful an hour per
    # account is generous for legitimate use and caps what a stolen session
    # can drain per hour while the other payout gates are being checked.
    scope = 'payout'
    rate = '5/hour'


class StepUpRequestThrottle(_DevBypassUserThrottle):
    # Each request sends an email; the per-code 60s cooldown covers bursts,
    # this caps what a hijacked session can send in an hour.
    scope = 'step_up_request'
    rate = '10/hour'


class DonationCreateThrottle(_DevBypassAnonThrottle):
    scope = 'donation_create'
    rate = '20/hour'


class DonationVerifyThrottle(_DevBypassAnonThrottle):
    # Each call can trigger a gateway reconcile. The success page calls it
    # once per visit, and mobile carriers put many donors behind one IP, so
    # this stays well above normal use.
    scope = 'donation_verify'
    rate = '60/hour'


class ReportCreateThrottle(_DevBypassAnonThrottle):
    scope = 'report_create'
    rate = '10/hour'


class ResendVerificationThrottle(_DevBypassAnonThrottle):
    scope = 'resend_verification'
    rate = '5/hour'


class PasswordResetRequestThrottle(_DevBypassAnonThrottle):
    scope = 'password_reset_request'
    rate = '5/hour'
