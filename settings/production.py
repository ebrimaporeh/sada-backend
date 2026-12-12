from .base import *

# Never run production with DEBUG on: it exposes debug pages and settings, and
# (SEC-02) used to silently switch off every anti-abuse throttle. Refuse to
# boot rather than quietly serve traffic that way.
if config('DEBUG', default=False, cast=bool):
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured('DEBUG must not be enabled in production (unset the DEBUG env var).')
DEBUG = False
THROTTLE_BYPASS = False
API_DOCS_ENABLED = config('API_DOCS_ENABLED', default=False, cast=bool)  # SEC-32

# SEC-13: never serve the admin at the guessable /admin/. Set ADMIN_URL_PATH to
# an unguessable path to enable it; unset (or 'admin') leaves it switched off.
ADMIN_URL_PATH = normalize_admin_url_path(ADMIN_URL_PATH, production=True)

# ─── Private ID-document storage ─────────────────────────────────────────────

# Government ID photos must live in the private bucket (presigned, short-lived
# URLs). With this unset get_verification_storage() silently falls back to the
# default PUBLIC bucket, so refuse to boot rather than quietly put IDs back in
# permanent public URLs. (Dev/test keep the fallback -- local disk.)
if not SUPABASE_VERIFICATION_BUCKET.strip():
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured(
        'SUPABASE_VERIFICATION_BUCKET must be set in production: identity and organization '
        'verification documents would otherwise be stored in the public media bucket.'
    )

# ─── Security ─────────────────────────────────────────────────────────────────

SECURE_SSL_REDIRECT = True
# Railway terminates TLS at its edge and forwards requests over plain HTTP,
# adding X-Forwarded-Proto. Without this, SecurityMiddleware never sees a
# request as secure and redirects every request, causing a redirect loop.
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

# ─── CORS (production must be explicit) ─────────────────────────────────────

CORS_ALLOWED_ORIGINS = config('CORS_ALLOWED_ORIGINS', cast=Csv())

# Django only trusts these for cookie-authenticated POST/PUT/DELETE (session
# auth via allauth/admin) -- the SPA's own JWT-authenticated calls aren't
# cookie-based and don't need this, but without it any session-authenticated
# cross-origin request (e.g. the Django admin behind a proxy, or allauth's
# social-login callbacks) is rejected. Defaults to the same origins as CORS
# since in practice that's the one domain that legitimately calls this API.
CSRF_TRUSTED_ORIGINS = list(dict.fromkeys([
    *config('CSRF_TRUSTED_ORIGINS', default=','.join(CORS_ALLOWED_ORIGINS), cast=Csv()),
    # Always trusted: the production frontend, whose cookie-authenticated
    # requests (AUTH_COOKIES_ENABLED) must pass Django's CSRF Origin check.
    'https://dolelma.org',
]))

# Throttle counters and step-up codes live in Redis; with REDIS_URL unset the
# base default (localhost) would silently give every worker its own nothing.
if not config('REDIS_URL', default='').strip():
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured('REDIS_URL must be set in production (throttle counters and step-up codes use Redis).')

# ─── Caching ─────────────────────────────────────────────────────────────────

CACHES = {
    # Throttle counters (DRF throttles use the default cache). Redis so they
    # are shared by every web worker and survive deploys (SEC-11).
    'default': {
        'BACKEND': 'django.core.cache.backends.redis.RedisCache',
        'LOCATION': REDIS_URL,
        'KEY_PREFIX': 'sada-default',
        'OPTIONS': {'socket_timeout': 2, 'socket_connect_timeout': 2},
    },
    # Step-up codes (payout confirmation) -- shared by all web workers.
    'shared': {
        'BACKEND': 'django.core.cache.backends.redis.RedisCache',
        'LOCATION': REDIS_URL,
        'KEY_PREFIX': 'sada',
        'OPTIONS': {'socket_timeout': 2, 'socket_connect_timeout': 2},
    },
}

# ─── Client IP (SEC-11) ──────────────────────────────────────────────────────

# Cloudflare sits in front of the API. Without the shared secret the app cannot
# tell a real client IP from a forged one and would key every throttle on the
# proxy's address, so refuse to boot rather than run that way. Generate with:
#   python -c "import secrets; print(secrets.token_urlsafe(48))"
if len(CLOUDFLARE_ORIGIN_SECRET.strip()) < 32:
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured(
        'CLOUDFLARE_ORIGIN_SECRET must be set in production (at least 32 characters); it must equal the '
        'X-Origin-Verify value injected by the Cloudflare Transform Rule.'
    )

# ─── Logging ─────────────────────────────────────────────────────────────────

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'WARNING',
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': 'ERROR',
            'propagate': False,
        },
    },
}

# ─── JWT (shorter expiry in production) ─────────────────────────────────────

from datetime import timedelta
SIMPLE_JWT = {
    **SIMPLE_JWT,
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=15),
}
