"""Single source of truth for "which IP made this request".

Mirrors DRF's BaseThrottle.get_ident (so throttles and stored IPs agree) but
returns one clean address. The trusted hop count is REST_FRAMEWORK
['NUM_PROXIES']: 0 means no trusted proxy (use REMOTE_ADDR); N means the last
N X-Forwarded-For entries were appended by our own infrastructure, so the
client is the Nth from the right. Anything further left is client-supplied
and spoofable, so it is never used.
"""
from rest_framework.settings import api_settings


def get_client_ip(request) -> str:
    meta = request.META
    remote_addr = meta.get('REMOTE_ADDR', '')
    forwarded_for = meta.get('HTTP_X_FORWARDED_FOR')
    num_proxies = api_settings.NUM_PROXIES or 0
    if num_proxies <= 0 or not forwarded_for:
        return remote_addr
    addrs = [a.strip() for a in forwarded_for.split(',') if a.strip()]
    if not addrs:
        return remote_addr
    return addrs[-min(num_proxies, len(addrs))]
