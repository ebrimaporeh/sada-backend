from django.conf import settings
from django.middleware.csrf import CsrfViewMiddleware
from rest_framework import exceptions
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken


class _CSRFCheck(CsrfViewMiddleware):
    def _reject(self, request, reason):
        # Return the reason instead of an HttpResponse, as DRF's
        # SessionAuthentication does.
        return reason


def enforce_csrf(request):
    """Django CSRF check (token + Origin/Referer) for a cookie-authenticated
    unsafe request. Raises PermissionDenied (403) on failure."""
    check = _CSRFCheck(lambda req: None)
    check.process_request(request)
    reason = check.process_view(request, None, (), {})
    if reason:
        raise exceptions.PermissionDenied(f'CSRF Failed: {reason}')


class CookieOrHeaderJWTAuthentication(JWTAuthentication):
    """`Authorization: Bearer` first, exactly as before, with no CSRF (it is
    not an ambient credential). Otherwise, when AUTH_COOKIES_ENABLED, the
    access cookie, with Django CSRF enforced on unsafe methods. With the flag
    off this is plain JWTAuthentication."""

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is not None or not settings.AUTH_COOKIES_ENABLED:
            return result

        raw_token = request.COOKIES.get(settings.AUTH_ACCESS_COOKIE_NAME)
        if not raw_token:
            return None
        try:
            validated = self.get_validated_token(raw_token)
            user = self.get_user(validated)
        except (InvalidToken, exceptions.AuthenticationFailed):
            # A stale cookie must not break public (AllowAny) endpoints; on a
            # protected one the request is simply unauthenticated -> 401.
            return None

        if request.method not in ('GET', 'HEAD', 'OPTIONS', 'TRACE'):
            enforce_csrf(request)
        return user, validated


try:
    from drf_spectacular.contrib.rest_framework_simplejwt import SimpleJWTScheme

    class CookieOrHeaderJWTScheme(SimpleJWTScheme):
        """Documents the subclass as the same bearer scheme (drf-spectacular
        matches authenticators by exact class)."""
        target_class = 'apps.authentication.authentication.CookieOrHeaderJWTAuthentication'
except ImportError:  # pragma: no cover
    pass
