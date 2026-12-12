import hashlib

from utils.client_ip import get_client_ip  # noqa: F401 -- re-exported; trusted-hop logic lives there


def _current_terms_version() -> str:
    from apps.common.models import LegalContent
    terms_content = LegalContent.get_solo().terms_content
    return hashlib.sha256(terms_content.encode()).hexdigest()[:16]


def record_terms_acceptance(user, ip_address: str = '') -> 'TermsAcceptance':
    from apps.users.models import TermsAcceptance
    return TermsAcceptance.objects.create(
        user=user,
        terms_version=_current_terms_version(),
        ip_address=ip_address or None,
    )
