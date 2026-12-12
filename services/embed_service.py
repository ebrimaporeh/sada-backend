from django.shortcuts import get_object_or_404

from apps.design_studio.models import DestinationType, Embed
from apps.users.models import Organization
import services.design_studio_destination as design_studio_destination


def get_or_create_org_embed(user, organization: Organization) -> Embed:
    """The only way an Embed comes into existence -- there's no separate
    "create" verb (see EmbedCreateSerializer's removal): visiting the
    Studio, or hitting the public endpoint's owner-facing counterpart, for
    an organization that doesn't have one yet just makes one, blank, on the
    spot. Idempotent -- calling this twice for the same organization always
    returns the same row, enforced by Embed.organization's OneToOneField."""
    design_studio_destination.check_destination_manage_access(
        user, destination_type=DestinationType.ORGANIZATION, organization=organization,
    )
    embed, _ = Embed.objects.get_or_create(
        organization=organization,
        defaults={'created_by': user, 'name': f'{organization.organization_name} Embed'},
    )
    return embed


def get_owner_org_embed(user, organization_id) -> Embed:
    organization = get_object_or_404(Organization, pk=organization_id)
    return get_or_create_org_embed(user, organization)


def get_owner_embed(user, embed_id) -> Embed:
    embed = get_object_or_404(Embed.objects.select_related('organization'), pk=embed_id)
    design_studio_destination.check_destination_manage_access(
        user, destination_type=DestinationType.ORGANIZATION, organization=embed.organization,
    )
    return embed


def get_public_embed(embed_id) -> Embed:
    """Backs the public, AllowAny embed data endpoint. Inactive embeds still
    resolve here (the view decides how to render an inactive state, per the
    spec's "display an appropriate inactive state" requirement) rather than
    404ing outright -- a site that already installed the iframe should see
    a clear "no longer active" message, not a broken embed with no
    explanation."""
    return get_object_or_404(Embed.objects.select_related('organization'), pk=embed_id)


def update_embed(user, embed: Embed, **fields) -> Embed:
    """Fields typically: name, layout, configuration, return_url.
    Organization is deliberately not updatable here -- same reasoning as
    poster_service.update_poster not allowing a destination swap."""
    design_studio_destination.check_destination_manage_access(
        user, destination_type=DestinationType.ORGANIZATION, organization=embed.organization,
    )
    for field, value in fields.items():
        setattr(embed, field, value)
    embed.save()
    return embed


def set_embed_active(user, embed: Embed, is_active: bool) -> Embed:
    design_studio_destination.check_destination_manage_access(
        user, destination_type=DestinationType.ORGANIZATION, organization=embed.organization,
    )
    embed.is_active = is_active
    embed.save()
    return embed


def is_allowed_return_url(url: str) -> bool:
    """SEC-29: an embed's return_url is where donors get sent after paying, so
    it is an open redirect if left unchecked. Allow only http(s) URLs with a
    host and no embedded credentials; if RETURN_URL_ALLOWED_HOSTS is set, the
    host must also be one of those hosts or a subdomain of one."""
    from urllib.parse import urlparse
    from django.conf import settings

    try:
        parsed = urlparse(url or '')
        host = (parsed.hostname or '').lower()
    except ValueError:
        return False
    if parsed.scheme not in ('http', 'https') or not host:
        return False
    if parsed.username or parsed.password:
        return False
    allowed = [h.lower().lstrip('.') for h in getattr(settings, 'RETURN_URL_ALLOWED_HOSTS', [])]
    return not allowed or any(host == h or host.endswith('.' + h) for h in allowed)
