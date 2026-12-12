from decimal import Decimal
from rest_framework import serializers
from utils.validators import validate_gambia_phone
from .models import Payment, Payout, PayoutDestination, PlatformSettings


class PaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Payment
        fields = ['id', 'provider', 'amount', 'currency', 'reference', 'status', 'completed_at', 'created_at']


class PayoutCreateSerializer(serializers.ModelSerializer):
    campaign_id = serializers.UUIDField(write_only=True)
    # Individual campaigns pay out only to a saved PayoutDestination; organization
    # campaigns to one of the organization's own two numbers (`phone`).
    # request_payout enforces which applies. `provider` is only used for org payouts
    # (a saved destination carries its own).
    destination_id = serializers.UUIDField(write_only=True, required=False)
    # Emailed by POST /auth/step-up/ (purpose "payout"); one code, one payout.
    step_up_code = serializers.CharField(write_only=True, required=False, allow_blank=True, max_length=12)

    class Meta:
        model = Payout
        fields = ['campaign_id', 'amount', 'provider', 'phone', 'destination_id', 'step_up_code']
        extra_kwargs = {'provider': {'required': False}, 'phone': {'required': False}}

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError('Amount must be positive.')
        return value

    def validate_phone(self, value):
        return validate_gambia_phone(value)

    def validate_provider(self, value):
        # Payouts are modempay-only (Stripe/card donations have no payout
        # path to a Gambian mobile-money wallet) - Payout.Provider has more
        # choices for historical reasons (shared with Donation/Payment), but
        # only modempay's supported networks can actually be paid out.
        from services.gateways.registry import get_gateway
        supported = get_gateway('modempay').supported_payout_methods
        if value not in supported:
            raise serializers.ValidationError(
                f'Withdrawals are only supported via {" or ".join(sorted(supported))} at this time.'
            )
        return value


class PayoutFeePreviewSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal('0.01'))
    provider = serializers.CharField()

    def validate_provider(self, value):
        from services.gateways.registry import get_gateway
        supported = get_gateway('modempay').supported_payout_methods
        if value not in supported:
            raise serializers.ValidationError(
                f'Withdrawals are only supported via {" or ".join(sorted(supported))} at this time.'
            )
        return value


class PayoutSerializer(serializers.ModelSerializer):
    campaign_title = serializers.CharField(source='campaign.title', read_only=True)

    class Meta:
        model = Payout
        fields = [
            'id', 'campaign_title', 'amount', 'fee', 'provider_fee', 'net_amount', 'currency',
            'provider', 'phone', 'reference', 'status', 'notes',
            'processed_at', 'created_at',
        ]


class PlatformSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = PlatformSettings
        fields = [
            'platform_fee_percent', 'modempay_enabled', 'wave_enabled', 'aps_enabled', 'afrimoney_enabled',
            'modempay_min_donation_amount', 'modempay_max_donation_amount',
            'stripe_enabled', 'stripe_settlement_currency', 'gmd_to_settlement_rate',
            'stripe_min_donation_amount', 'stripe_max_donation_amount',
        ]

    def validate_platform_fee_percent(self, value):
        if value < 0 or value > 100:
            raise serializers.ValidationError('Platform fee must be between 0 and 100.')
        return value

    def validate_gmd_to_settlement_rate(self, value):
        if value <= 0:
            raise serializers.ValidationError('Exchange rate must be positive.')
        return value

    def _validate_donation_range(self, min_value, max_value, label):
        if min_value <= 0:
            raise serializers.ValidationError(f'{label} minimum donation must be greater than zero.')
        if max_value <= min_value:
            raise serializers.ValidationError(f'{label} maximum donation must be greater than its minimum.')

    def validate(self, data):
        # partial=True (the only way this serializer is ever saved -- see
        # PlatformSettingsView.patch) means a field an admin didn't touch
        # this request is simply absent from `data`, not None -- fall back
        # to the existing stored value so a same-gateway min/max pair is
        # always compared together, not a new min against a stale instance
        # max (or vice versa).
        instance = self.instance
        for code in ('modempay', 'stripe'):
            min_key, max_key = f'{code}_min_donation_amount', f'{code}_max_donation_amount'
            min_value = data.get(min_key, getattr(instance, min_key, None))
            max_value = data.get(max_key, getattr(instance, max_key, None))
            if min_value is not None and max_value is not None:
                self._validate_donation_range(min_value, max_value, code.capitalize())
        return data

    def validate_stripe_enabled(self, value):
        from django.conf import settings
        if value and not settings.PAYMENT_GATEWAYS.get('stripe', {}).get('secret_key'):
            raise serializers.ValidationError(
                'Cannot enable Stripe - STRIPE_SECRET_KEY is not configured on this server.'
            )
        return value


class PayoutDestinationSerializer(serializers.ModelSerializer):
    can_use = serializers.SerializerMethodField()

    class Meta:
        model = PayoutDestination
        fields = ['id', 'provider', 'phone', 'status', 'confirmed_at', 'usable_from', 'can_use', 'created_at']
        read_only_fields = fields

    def get_can_use(self, obj):
        return obj.is_usable()


class PayoutDestinationCreateSerializer(serializers.Serializer):
    provider = serializers.ChoiceField(choices=Payout.Provider.choices)
    phone = serializers.CharField()
    step_up_code = serializers.CharField(allow_blank=True, required=False, max_length=12)

    def validate_phone(self, value):
        phone = validate_gambia_phone(value)
        if not phone:
            raise serializers.ValidationError('Enter a phone number.')
        return phone

    def validate_provider(self, value):
        from services.gateways.registry import get_gateway
        supported = get_gateway('modempay').supported_payout_methods
        if value not in supported:
            raise serializers.ValidationError(
                f'Withdrawals are only supported via {" or ".join(sorted(supported))} at this time.'
            )
        return value


class PayoutDestinationConfirmSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=12)
