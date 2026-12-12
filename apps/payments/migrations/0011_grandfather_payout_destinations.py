"""Carry each existing User.default_payment_phone over as an already-confirmed,
immediately-usable PayoutDestination, so individual owners who set one up
before payouts were restricted to saved numbers can keep withdrawing.

Only clean rows are carried over (sized by `preview_payout_destinations`):
  - the number must pass Gambian validation (normalized to +220XXXXXXXXX),
  - the provider must be one payouts support -- a blank or unsupported
    provider is skipped, never defaulted to wave (the owner re-adds the
    number through the new flow),
  - the account must be active.
Anyone skipped just adds their number the normal way. Re-running is safe
(an existing live destination for the same number is left alone). The
reverse is a no-op: the rows are ordinary destinations the owner may have
since changed.
"""
from django.core.exceptions import ValidationError
from django.db import migrations
from django.utils import timezone

# Mirrors modempay's supported_payout_methods, frozen here so the migration
# keeps meaning the same thing if that list changes later.
PAYABLE_PROVIDERS = {'wave', 'afrimoney'}


def grandfather_default_payment_phones(apps, schema_editor):
    from utils.validators import validate_gambia_phone

    User = apps.get_model('users', 'User')
    PayoutDestination = apps.get_model('payments', 'PayoutDestination')
    now = timezone.now()

    for user in User.objects.exclude(default_payment_phone='').filter(is_active=True).iterator():
        if (user.default_payment_provider or '') not in PAYABLE_PROVIDERS:
            continue
        try:
            phone = validate_gambia_phone(user.default_payment_phone)
        except ValidationError:
            continue
        if not phone:
            continue
        if PayoutDestination.objects.filter(
            user=user, provider=user.default_payment_provider, phone=phone,
        ).exclude(status='removed').exists():
            continue
        PayoutDestination.objects.create(
            user=user, provider=user.default_payment_provider, phone=phone,
            status='active', confirmed_at=now, usable_from=now,
        )


class Migration(migrations.Migration):

    dependencies = [
        ('payments', '0010_payoutdestination'),
        ('users', '0027_alter_organization_show_in_embed'),
    ]

    operations = [
        migrations.RunPython(grandfather_default_payment_phones, migrations.RunPython.noop),
    ]
