"""Single source of truth for "which IP made this request".

Production traffic is  client -> Cloudflare -> Railway edge -> app , and
X-Forwarded-For hop counting does not work through that chain (the entries do
not contain the client). Cloudflare puts the real client address in
CF-Connecting-IP, but anyone who reaches the origin directly could forge that
header, so it is trusted only when the request also carries
X-Origin-Verify equal to settings.CLOUDFLARE_ORIGIN_SECRET -- a value a
Cloudflare Transform Rule injects, so only requests that came through our
Cloudflare zone have it. Anything else falls back to REMOTE_ADDR (the proxy's
own address, never client-controlled) and logs a warning.
"""
import hmac
import ipaddress
import logging

from django.conf import settings

logger = logging.getLogger(__name__)


def _origin_verified(request) -> bool:
    secret = getattr(settings, 'CLOUDFLARE_ORIGIN_SECRET', '') or ''
    supplied = request.META.get('HTTP_X_ORIGIN_VERIFY', '') or ''
    if not secret or not supplied:
        return False
    return hmac.compare_digest(supplied.encode('utf-8'), secret.encode('utf-8'))


def get_client_ip(request) -> str:
    meta = request.META
    remote_addr = meta.get('REMOTE_ADDR', '')
    if _origin_verified(request):
        candidate = (meta.get('HTTP_CF_CONNECTING_IP') or '').strip()
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            logger.warning('Verified Cloudflare request without a valid CF-Connecting-IP; using REMOTE_ADDR')
            return remote_addr
    if getattr(settings, 'CLOUDFLARE_ORIGIN_SECRET', ''):
        # Only noisy where the secret is configured (production): a request
        # that skipped Cloudflare or a missing/wrong Transform Rule.
        logger.warning('Request without a valid X-Origin-Verify header; client IP falls back to REMOTE_ADDR %s',
                       remote_addr)
    return remote_addr
