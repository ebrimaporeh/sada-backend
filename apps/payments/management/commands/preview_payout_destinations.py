"""Dry run for the payout-destination data migration (security plan D5).

Individuals will only be paid to a saved PayoutDestination. The migration
grandfathers each existing `User.default_payment_phone` as an already-confirmed,
immediately-usable destination. This command only READS -- it reports how many
users that touches, which numbers it can't carry over cleanly, and which
campaigns hold money whose owners would be affected, so the migration can be
written and judged against real data first.

It does not use the PayoutDestination table, so it can run before that
migration exists.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand
from django.db.models import Sum

from apps.campaigns.models import Campaign
from apps.payments.models import Payout
from apps.users.models import User
from utils.validators import validate_gambia_phone

# Mirrors services.gateways modempay supported_payout_methods; a provider
# outside this can't be paid out to, so the migration needs a rule for it.
PAYABLE_PROVIDERS = {'wave', 'afrimoney'}
NON_TERMINAL = [Payout.Status.PENDING, Payout.Status.PROCESSING, Payout.Status.COMPLETED]


def _valid_phone(raw):
    try:
        return validate_gambia_phone(raw) or ''
    except ValidationError:
        return ''


def campaigns_with_balance():
    """Campaigns whose raised amount exceeds what's already been requested out."""
    rows = []
    for campaign in Campaign.objects.filter(raised__gt=0).select_related('owner', 'organization'):
        requested = campaign.payouts.filter(status__in=NON_TERMINAL).aggregate(t=Sum('amount'))['t'] or Decimal('0')
        balance = campaign.raised - requested
        if balance > 0:
            rows.append((campaign, balance))
    return rows


class Command(BaseCommand):
    help = 'Read-only: size the payout-destination grandfathering migration and the campaigns it affects.'

    def add_arguments(self, parser):
        parser.add_argument('--list', action='store_true', help='Also print every affected user and campaign.')

    def handle(self, *args, **options):
        verbose = options['list']
        users = User.objects.exclude(default_payment_phone='').order_by('created_at')
        total = users.count()

        clean, bad_phone, bad_provider, inactive = [], [], [], []
        by_phone = {}
        for user in users:
            phone = _valid_phone(user.default_payment_phone)
            by_phone.setdefault(phone or user.default_payment_phone, []).append(user)
            if not phone:
                bad_phone.append(user)
            elif (user.default_payment_provider or '') not in PAYABLE_PROVIDERS:
                bad_provider.append(user)
            elif not user.is_active:
                inactive.append(user)
            else:
                clean.append(user)
        shared = {p: us for p, us in by_phone.items() if len(us) > 1}

        self.stdout.write(self.style.MIGRATE_HEADING('USERS WITH A default_payment_phone'))
        self.stdout.write(f'  total ............................ {total}')
        self.stdout.write(f'  would grandfather cleanly ........ {len(clean)}')
        self.stdout.write(f'  number fails Gambian validation .. {len(bad_phone)}')
        self.stdout.write(f'  provider blank/unsupported ....... {len(bad_provider)}  (migration needs a rule: skip, or default to wave)')
        self.stdout.write(f'  inactive/deleted accounts ........ {len(inactive)}')
        self.stdout.write(f'  numbers shared by 2+ users ....... {len(shared)}')
        if verbose:
            for label, group in (('bad number', bad_phone), ('bad provider', bad_provider), ('inactive', inactive)):
                for u in group:
                    self.stdout.write(f'    [{label}] {u.id}  {u.email}  provider={u.default_payment_provider!r}  phone={u.default_payment_phone!r}')
            for phone, us in shared.items():
                self.stdout.write(f'    [shared] {phone}: ' + ', '.join(u.email for u in us))

        rows = campaigns_with_balance()
        individual = [(c, b) for c, b in rows if c.organization_id is None]
        org = [(c, b) for c, b in rows if c.organization_id is not None]
        total_balance = sum((b for _, b in rows), Decimal('0'))
        clean_ids = {u.id for u in clean}
        stuck = [(c, b) for c, b in individual if c.owner_id not in clean_ids]
        org_missing_phone = [(c, b) for c, b in org if not (c.organization and (c.organization.phone or c.organization.phone_2))]

        self.stdout.write('')
        self.stdout.write(self.style.MIGRATE_HEADING('CAMPAIGNS WITH A WITHDRAWABLE BALANCE'))
        self.stdout.write(f'  total ............................ {len(rows)}   (D{total_balance})')
        self.stdout.write(f'  individual ....................... {len(individual)}   (D{sum((b for _, b in individual), Decimal("0"))})')
        self.stdout.write(f'  organization ..................... {len(org)}   (D{sum((b for _, b in org), Decimal("0"))})')
        self.stdout.write(
            f'  individual, owner NOT grandfathered {len(stuck)}   '
            f'(D{sum((b for _, b in stuck), Decimal("0"))}) -- these owners must add a number and wait 48h'
        )
        self.stdout.write(f'  organization with no phone/phone_2 {len(org_missing_phone)}   -- could not withdraw at all until one is set')
        if verbose:
            for c, b in stuck:
                self.stdout.write(f'    [stuck] {c.slug}  owner={c.owner.email}  balance=D{b}')
            for c, b in org_missing_phone:
                self.stdout.write(f'    [org no phone] {c.slug}  org={c.organization.organization_name}  balance=D{b}')

        self.stdout.write('')
        self.stdout.write('Nothing was changed.')
