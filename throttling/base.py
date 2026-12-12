from django.conf import settings
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from decouple import config


class CustomAnonThrottle(AnonRateThrottle):
    rate = config('API_RATE_LIMIT_ANON', default='100/hour')


class CustomUserThrottle(UserRateThrottle):
    rate = config('API_RATE_LIMIT_USER', default='1000/hour')


class _DevBypassAnonThrottle(AnonRateThrottle):
    """Anon throttle that no-ops when DEBUG is on, so local dev/testing never gets locked out.

    Tight windows (10 requests/15min) are correct for production brute-force
    protection but trip immediately during normal interactive dev testing.
    """

    def allow_request(self, request, view):
        if settings.DEBUG:
            return True
        return super().allow_request(request, view)


class LoginThrottle(_DevBypassAnonThrottle):
    scope = 'login'
    rate = '10/15min'  # not a valid DRF rate string - parse_rate is overridden below to honor it

    def parse_rate(self, rate):
        return (10, 15 * 60)


class RegisterThrottle(_DevBypassAnonThrottle):
    scope = 'register'
    rate = '10/hour'


class _DevBypassUserThrottle(UserRateThrottle):
    """Per-user counterpart of _DevBypassAnonThrottle (no-op when DEBUG is on)."""

    def allow_request(self, request, view):
        if settings.DEBUG:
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
