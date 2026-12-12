from rest_framework import serializers
from utils.validators import validate_gambia_phone
from .models import Donation


class DonationSerializer(serializers.ModelSerializer):
    donor_name = serializers.SerializerMethodField()
    campaign_title = serializers.SerializerMethodField()
    campaign_slug = serializers.SerializerMethodField()
    is_organization_donation = serializers.ReadOnlyField()
    organization_id = serializers.CharField(source='organization.id', read_only=True, default=None)
    organization_name = serializers.CharField(source='organization.organization_name', read_only=True, default=None)
    net_amount = serializers.ReadOnlyField()

    class Meta:
        model = Donation
        fields = [
            'id', 'amount', 'currency', 'gateway', 'provider', 'phone', 'status',
            'is_anonymous', 'message', 'fee', 'net_amount',
            'donor_name', 'campaign_title', 'campaign_slug',
            'is_organization_donation', 'organization_id', 'organization_name',
            'payment_reference', 'source_url', 'paid_at', 'created_at',
        ]

    def get_donor_name(self, obj):
        return obj.donor_display

    def get_campaign_title(self, obj):
        return obj.campaign.title if obj.campaign_id else None

    def get_campaign_slug(self, obj):
        return obj.campaign.slug if obj.campaign_id else None


# DonationSerializer is the donor's own view of their own donation, so it
# carries their own phone. Every other audience gets a narrower projection:
# a donor's mobile-money number must never reach another person, including
# the campaign owner, and especially not for an anonymous donation.
OWNER_HIDDEN_DONATION_FIELDS = {'phone', 'payment_reference'}


class OwnerDonationSerializer(DonationSerializer):
    """Campaign owner / organization member view of a donation made to them."""

    class Meta(DonationSerializer.Meta):
        fields = [f for f in DonationSerializer.Meta.fields if f not in OWNER_HIDDEN_DONATION_FIELDS]


class PublicDonationSerializer(serializers.ModelSerializer):
    """Unauthenticated donor list on a public campaign page."""
    donor_name = serializers.SerializerMethodField()

    class Meta:
        model = Donation
        # is_anonymous is kept because the frontend uses it to pick the
        # avatar; donor_name is already 'Anonymous' for those rows.
        fields = ['id', 'donor_name', 'is_anonymous', 'amount', 'message', 'paid_at']

    def get_donor_name(self, obj):
        return obj.donor_display


class DonationStatusSerializer(serializers.ModelSerializer):
    """Unauthenticated post-payment status lookup by payment reference."""
    campaign_title = serializers.SerializerMethodField()
    campaign_slug = serializers.SerializerMethodField()

    class Meta:
        model = Donation
        fields = ['status', 'amount', 'currency', 'campaign_title', 'campaign_slug', 'source_url']

    def get_campaign_title(self, obj):
        return obj.campaign.title if obj.campaign_id else None

    def get_campaign_slug(self, obj):
        return obj.campaign.slug if obj.campaign_id else None


class DonationCreateSerializer(serializers.ModelSerializer):
    # Exactly one of these two must be given -- see validate() below.
    # Both write-only/optional at the field level; the exactly-one rule is
    # a cross-field check, so it belongs in validate(), not validate_<field>
    # (see serializers.md).
    campaign_id = serializers.UUIDField(write_only=True, required=False)
    organization_id = serializers.UUIDField(write_only=True, required=False)
    # Not model-reflected on purpose: no choices= here, since gateways are
    # registered in services/gateways/registry.py, not a fixed enum.
    gateway = serializers.CharField(required=False, default='modempay')
    # A *reference*, never a URL -- the client (the embed widget) only ever
    # sends which embed a donation came through; donation_service.create_donation
    # resolves the actual return_url server-side from that embed's own
    # owner-configured value. Never trust a client-supplied URL directly
    # here (open-redirect risk on the success page later).
    embed_id = serializers.UUIDField(write_only=True, required=False, allow_null=True)

    class Meta:
        model = Donation
        fields = [
            'campaign_id', 'organization_id', 'amount', 'gateway', 'provider',
            'phone', 'is_anonymous', 'message', 'donor_name', 'embed_id',
        ]

    def validate_amount(self, value):
        # The real min/max are per-gateway and admin-configurable
        # (PlatformSettings.<code>_min/max_donation_amount) -- enforced in
        # validate() below, once the gateway is resolved. This is just a
        # basic sanity floor independent of which gateway ends up selected.
        if value <= 0:
            raise serializers.ValidationError('Donation amount must be greater than zero.')
        return value

    def validate_gateway(self, value):
        from services.gateways.registry import get_gateway
        get_gateway(value)  # raises ValidationError if unknown/disabled
        return value

    def validate_phone(self, value):
        return validate_gambia_phone(value)

    def validate(self, data):
        from services.gateways.registry import get_gateway, donation_amount_limits

        has_campaign = bool(data.get('campaign_id'))
        has_organization = bool(data.get('organization_id'))
        if has_campaign == has_organization:
            raise serializers.ValidationError(
                'Provide exactly one of campaign_id or organization_id.'
            )

        gateway_code = data.get('gateway') or 'modempay'
        gateway = get_gateway(gateway_code)

        amount = data.get('amount')
        if amount is not None and gateway_code == 'modempay' and amount != amount.to_integral_value():
            # ModemPay charges int(amount); a fractional donation would be
            # credited in full but collected short (SEC-15).
            raise serializers.ValidationError({'amount': 'Please enter a whole number of dalasi.'})
        if amount is not None:
            min_amount, max_amount = donation_amount_limits(gateway_code)
            if amount < min_amount:
                raise serializers.ValidationError({'amount': f'Minimum donation is D{min_amount:,.0f}.'})
            if amount > max_amount:
                raise serializers.ValidationError({
                    'amount': f'Maximum donation amount is D{max_amount:,.0f} per transaction. '
                              f'For larger amounts, please split into multiple donations.',
                })

        if gateway.default_method:
            data['provider'] = gateway.default_method
        else:
            provider = data.get('provider') or Donation.Provider.WAVE
            if provider not in gateway.supported_donation_methods:
                raise serializers.ValidationError({'provider': f'"{provider}" is not currently available.'})
            data['provider'] = provider
        if gateway.requires_phone and not data.get('phone'):
            raise serializers.ValidationError({'phone': 'Phone number is required for this payment method.'})
        return data


class AdminDonationSerializer(serializers.ModelSerializer):
    donor_name = serializers.SerializerMethodField()
    donor_email = serializers.SerializerMethodField()
    campaign_title = serializers.SerializerMethodField()
    is_organization_donation = serializers.ReadOnlyField()
    organization_id = serializers.CharField(source='organization.id', read_only=True, default=None)
    organization_name = serializers.CharField(source='organization.organization_name', read_only=True, default=None)
    net_amount = serializers.ReadOnlyField()

    class Meta:
        model = Donation
        fields = [
            'id', 'amount', 'currency', 'gateway', 'provider', 'phone', 'status',
            'is_anonymous', 'message', 'fee', 'net_amount',
            'donor_name', 'donor_email', 'campaign_title',
            'is_organization_donation', 'organization_id', 'organization_name',
            'payment_reference', 'provider_reference', 'paid_at', 'refunded_at', 'refund_reason', 'created_at',
        ]

    def get_donor_name(self, obj):
        return obj.donor_display

    def get_donor_email(self, obj):
        if obj.donor:
            return obj.donor.email
        return 'Anonymous'

    def get_campaign_title(self, obj):
        return obj.campaign.title if obj.campaign_id else None


class AdminDonationUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Donation
        fields = [
            'amount', 'status', 'phone', 'provider',
            'is_anonymous', 'message', 'fee',
        ]

    # SEC-17: nothing here may add withdrawable balance. Marking a donation
    # paid or changing what was paid (amount, and the fee that nets against it)
    # needs the gateway, so it only happens through confirm/reconcile; an
    # unwind goes through the refund endpoint.
    def validate_amount(self, value):
        if self.instance is not None and value != self.instance.amount:
            raise serializers.ValidationError('The amount of a donation cannot be changed.')
        return value

    def validate_fee(self, value):
        if self.instance is not None and value != self.instance.fee:
            raise serializers.ValidationError('The fee of a donation cannot be changed.')
        return value

    def validate_status(self, value):
        if self.instance is not None and value == Donation.Status.PAID and self.instance.status != Donation.Status.PAID:
            raise serializers.ValidationError('A donation cannot be set to paid manually; it is confirmed by the payment gateway.')
        return value

    def validate_phone(self, value):
        return validate_gambia_phone(value)


class AdminDonationRefundSerializer(serializers.Serializer):
    reason = serializers.CharField(required=False, allow_blank=True, default='')
