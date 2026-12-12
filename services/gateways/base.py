"""Common interface every payment gateway adapter implements.

Nothing outside this package (and registry.py, which is the one place
allowed to import a concrete adapter by name) should ever import
ModemPayGateway/StripeGateway/etc directly - services/serializers/views all
go through registry.get_gateway(code) instead, so switching or adding a
gateway is a settings + registry change, not a call-site change.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation


@dataclass
class GatewayIntent:
    """Result of successfully creating a payment intent with a gateway -
    payment_link is a hosted checkout URL to redirect the donor to (both
    ModemPay's mobile-money checkout and Stripe's Checkout page work this
    way)."""
    payment_link: str
    provider_reference: str = ''
    raw: dict = field(default_factory=dict)


class GatewayEventType:
    # The vocabulary payment_service.handle_*_webhook() dispatches on -
    # every gateway's verify_webhook() translates its own event names
    # (ModemPay's "charge.succeeded", Stripe's "checkout.session.completed",
    # ...) into these, so the dispatch logic never has to know which
    # gateway produced the event.
    DONATION_SUCCEEDED = 'donation_succeeded'
    DONATION_FAILED = 'donation_failed'
    PAYOUT_SUCCEEDED = 'payout_succeeded'
    PAYOUT_FAILED = 'payout_failed'
    UNHANDLED = 'unhandled'


@dataclass
class GatewayEvent:
    """A webhook event, normalized to GatewayEventType.

    `event_id` is the dedup key payment_service.handle_webhook() uses to
    guard against a redelivered event (see apps.payments.models.WebhookEvent) -
    Stripe's real `evt_...` id for Stripe, a synthesized deterministic key
    for ModemPay (which sends no event id of its own at all)."""
    type: str
    donation_reference: str = ''
    payout_reference: str = ''
    provider_reference: str = ''
    event_id: str = ''
    raw: dict = field(default_factory=dict)
    # What the gateway says was actually paid, in the gateway's own units
    # (see PaymentGateway.payment_matches). None = the payload didn't say.
    paid_amount: object = None
    paid_currency: str = ''


class PaymentGateway(ABC):
    """Base class for a payment gateway adapter (ModemPay, Stripe, ...).

    Donation-side methods are required of every gateway. Payout-side methods
    (get_balance/check_transfer_fee/request_disbursement) only need real
    implementations from gateways with supports_payouts=True - the default
    implementations here raise, so a donation-only gateway (Stripe: card
    payments can't disburse to a Gambian mobile-money wallet) never has to
    fake a payout API it doesn't have.
    """
    code = ''
    supports_payouts = False
    # The HTTP header a webhook's signature arrives in - gateways don't
    # agree on a name (ModemPay: x-modem-signature, Stripe: Stripe-Signature),
    # so the generic webhook view reads this rather than hardcoding one.
    signature_header = ''
    # Whether this gateway needs a phone number to charge (ModemPay's mobile-
    # money networks do; Stripe's card checkout doesn't) - read by
    # DonationCreateSerializer so "phone required" isn't hardcoded to one
    # gateway there either.
    requires_phone = True
    # The currency this gateway actually settles in, server-side - not
    # client-controlled. GMD for ModemPay; Stripe doesn't support GMD as a
    # settlement currency at all, so a Stripe donation is charged in
    # whatever PlatformSettings.stripe_settlement_currency an admin has
    # configured (see StripeGateway.default_currency).
    default_currency = 'GMD'
    # If a gateway only ever offers one payment method (Stripe: card),
    # DonationCreateSerializer fills `provider` in with this automatically
    # instead of trusting the client to pair gateway+provider correctly.
    # None for gateways with more than one method (ModemPay: wave or aps),
    # where the donor's choice is meaningful and required.
    default_method = None

    def __init__(self, config):
        self.config = config

    @abstractmethod
    def create_payment_intent(self, donation, return_url='', cancel_url='') -> GatewayIntent | None:
        """Start a payment for `donation`. Returns None (donation should be
        marked FAILED by the caller) if the intent could not be created.
        `return_url`/`cancel_url` are where the donor lands after paying (or
        cancelling) on the gateway's own hosted checkout page."""

    @abstractmethod
    def retrieve_payment_intent(self, provider_reference) -> dict | None:
        """Fetch a payment intent's current status directly from the
        gateway - used to reconcile a donation when a webhook is missed."""

    @abstractmethod
    def intent_status(self, intent) -> str:
        """Normalize a retrieve_payment_intent() result to one of
        'successful' / 'failed' / 'pending' - each gateway has its own raw
        status vocabulary (ModemPay: successful/failed/cancelled/...;
        Stripe: a status + a separate payment_status), so callers doing
        reconciliation dispatch on this instead of a gateway-specific string."""

    @abstractmethod
    def verify_webhook(self, payload, signature) -> GatewayEvent | None:
        """Verify an incoming webhook's signature and return a normalized
        GatewayEvent, or None if the signature/payload is invalid."""

    # True when a webhook's own amount must not be trusted and the paid
    # amount has to be fetched from the gateway before crediting (ModemPay:
    # its webhook payload is not known to carry the amount at all).
    verify_paid_by_fetch = False

    def extract_paid(self, payload) -> tuple:
        """(paid_amount, paid_currency) from a gateway intent/session/webhook
        object, in the gateway's own units; (None, '') if not present."""
        return None, ''

    def payment_matches(self, donation, paid_amount, paid_currency) -> bool:
        """True only if the gateway's reported payment equals what this
        donation asked for. A payload with no amount can't be verified, so
        it does not match (fail closed)."""
        if paid_amount is None:
            return False
        try:
            paid = Decimal(str(paid_amount))
        except (InvalidOperation, ValueError):
            return False
        currency = (paid_currency or donation.currency).upper()
        return paid == Decimal(donation.amount) and currency == (donation.currency or 'GMD').upper()

    def resolve_confirmed_reference(self, donation_reference, fallback_reference='') -> str:
        """Once a donation is confirmed PAID, this is the value stored as
        donation.provider_reference -- and therefore exactly what
        refund_donation() will later be handed back. Defaults to
        `fallback_reference` (the intent/session's own id, which is correct
        for Stripe: refund_donation() resolves the real PaymentIntent from
        it at refund time anyway). Override when a gateway's payment intent
        and its actual charge/transaction record are different resources
        with different ids (see ModemPayGateway)."""
        return fallback_reference

    @abstractmethod
    def refund_donation(self, donation) -> dict | None:
        """Refund a PAID donation's original charge. Required of every
        donation gateway (unlike the payout-only methods below) - refunding
        what you charged is a base capability, not something only some
        gateways support. Returns the gateway's raw refund result on
        success, or None if the refund could not be processed - never
        raises."""

    @property
    def supported_donation_methods(self) -> set:
        """Payment methods this gateway can charge a donation through
        (ModemPay: wave/aps; Stripe: card) - read by GatewayListView so the
        frontend can build its provider picker from actual server config
        instead of a hand-maintained constant. Defaults to {default_method}
        for a single-method gateway; override for a multi-method one."""
        return {self.default_method} if self.default_method else set()

    @property
    def supported_payout_methods(self) -> set:
        return set()

    def get_balance(self) -> dict | None:
        raise NotImplementedError(f'{self.code} does not support payouts.')

    def check_transfer_fee(self, amount, method, currency='GMD'):
        raise NotImplementedError(f'{self.code} does not support payouts.')

    def request_disbursement(self, reference, net_amount, phone, method, beneficiary_name, currency='GMD'):
        raise NotImplementedError(f'{self.code} does not support payouts.')

    def retrieve_transfer(self, provider_reference) -> dict | None:
        """Fetch a payout transfer's current status directly from the
        gateway - used to reconcile a payout stuck PROCESSING when the
        success/failure webhook is missed or delayed."""
        raise NotImplementedError(f'{self.code} does not support payouts.')

    def transfer_status(self, transfer) -> str:
        """Normalize a retrieve_transfer() result to 'successful' / 'failed'
        / 'pending', same contract as intent_status() for donations."""
        raise NotImplementedError(f'{self.code} does not support payouts.')
