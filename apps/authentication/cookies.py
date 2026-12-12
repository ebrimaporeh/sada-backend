"""Set/clear the HttpOnly auth cookies (cookie-auth migration).

All helpers read settings at call time and are only called when
settings.AUTH_COOKIES_ENABLED is on. Cookies are host-only: no Domain.
"""
from django.conf import settings


def cookies_enabled() -> bool:
    return bool(settings.AUTH_COOKIES_ENABLED)


def body_tokens(tokens: dict) -> dict:
    """The `{'tokens': ...}` fragment for a response body: empty in cookie
    mode (the cookies carry the session), so scripts can't read tokens."""
    return {} if cookies_enabled() else {'tokens': tokens}


def _attrs(path: str) -> dict:
    return {
        'path': path,
        'secure': settings.AUTH_COOKIE_SECURE,
        'httponly': True,
        'samesite': settings.AUTH_COOKIE_SAMESITE,
        'domain': None,
    }


def set_auth_cookies(response, access: str | None = None, refresh: str | None = None):
    """Attach whichever of the two tokens is given. Max-Age follows the JWT
    lifetimes so the cookie and the token expire together."""
    if access:
        lifetime = settings.SIMPLE_JWT['ACCESS_TOKEN_LIFETIME']
        response.set_cookie(
            settings.AUTH_ACCESS_COOKIE_NAME, access,
            max_age=int(lifetime.total_seconds()), **_attrs(settings.AUTH_ACCESS_COOKIE_PATH),
        )
    if refresh:
        lifetime = settings.SIMPLE_JWT['REFRESH_TOKEN_LIFETIME']
        response.set_cookie(
            settings.AUTH_REFRESH_COOKIE_NAME, refresh,
            max_age=int(lifetime.total_seconds()), **_attrs(settings.AUTH_REFRESH_COOKIE_PATH),
        )
    return response


def clear_auth_cookies(response):
    """Expire both cookies with the same Path/SameSite they were set with."""
    for name, path in (
        (settings.AUTH_ACCESS_COOKIE_NAME, settings.AUTH_ACCESS_COOKIE_PATH),
        (settings.AUTH_REFRESH_COOKIE_NAME, settings.AUTH_REFRESH_COOKIE_PATH),
    ):
        response.delete_cookie(name, path=path, domain=None, samesite=settings.AUTH_COOKIE_SAMESITE)
    return response
