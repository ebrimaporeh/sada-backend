"""ModemPay adapter - a thin wrapper around services/modempay_service.py.

Deliberately delegates every call straight through to the existing
module rather than reimplementing anything: this adapter is a pure
refactor of *how callers reach* modempay_service, not a rewrite of what
it does. ModemPay's own behavior (DEMO_MODE short-circuits, GMD
whole-integer amounts, the +220 phone stripping, ...) is unchanged.
"""
import hmac
import hashlib
import json
import logging

from django.conf import settings

from services import modempay_service
from .base import PaymentGateway, GatewayIntent, GatewayEvent, GatewayEventType
logger = logging.getLogger(__name__)


def log_webhook_signature_diagnostic(raw_body, signature, content_type=''):
    """TEMPORARY (remove once the ModemPay webhook signature mismatch is
    understood). For MODEMPAY_WEBHOOK_SECRET only, logs True/False for
    whether the received signature equals HMAC-SHA512 over the raw body and
    over several re-serializations of the parsed body, plus content-type and
    a few facts about the body. Never logs the secret, any digest, or any
    body content."""
    try:
        raw = raw_body if isinstance(raw_body, bytes) else str(raw_body).encode('utf-8')
        received = signature or ''
        secret = settings.MODEMPAY_WEBHOOK_SECRET

        def matches(data):
            if not secret:
                return 'secret-unset'
            digest = hmac.new(secret.encode('utf-8'), data, hashlib.sha512).hexdigest()
            return hmac.compare_digest(digest, received)

        variants = {'raw_body': matches(raw)}
        try:
            parsed = json.loads(raw.decode('utf-8'))
        except Exception:
            variants['parsed'] = False
        else:
            compact = {'separators': (',', ':')}
            variants['compact_ensure_ascii_false'] = matches(json.dumps(parsed, ensure_ascii=False, **compact).encode('utf-8'))
            variants['compact_ensure_ascii_true'] = matches(json.dumps(parsed, ensure_ascii=True, **compact).encode('utf-8'))
            variants['compact_sorted_ensure_ascii_true'] = matches(
                json.dumps(parsed, ensure_ascii=True, sort_keys=True, **compact).encode('utf-8'))
            variants['compact_sorted_ensure_ascii_false'] = matches(
                json.dumps(parsed, ensure_ascii=False, sort_keys=True, **compact).encode('utf-8'))
        logger.warning(
            'TEMPORARY modempay webhook diagnostic: content_type=%r signature_len=%d body_len=%d '
            'non_ascii=%s escaped_slash=%s unicode_escape=%s variants=%s',
            content_type, len(received), len(raw), any(b > 127 for b in raw),
            b'\\/' in raw, b'\\u' in raw, variants,
        )
    except Exception:  # a diagnostic must never break webhook handling
        logger.exception('TEMPORARY modempay webhook diagnostic failed')


class ModemPayGateway(PaymentGateway):
    code = 'modempay'
    supports_payouts = True
    signature_header = 'x-modem-signature'
    verify_paid_by_fetch = True

    def extract_paid(self, payload):
        data = payload or {}
        return data.get('amount'), data.get('currency') or ''

    def create_payment_intent(self, donation, return_url='', cancel_url=''):
        result = modempay_service.create_payment_intent(donation, return_url=return_url, cancel_url=cancel_url)
        if not result or not result.get('status'):
            return None
        data = result.get('data', {})
        payment_link = data.get('payment_link')
        if not payment_link:
            return None
        return GatewayIntent(
            payment_link=payment_link,
            provider_reference=data.get('intent_secret', ''),
            raw=result,
        )

    def retrieve_payment_intent(self, provider_reference):
        return modempay_service.retrieve_payment_intent(provider_reference)

    def intent_status(self, intent):
        # Raw values: initialized/processing/requires_payment_method/
        # successful/failed/cancelled.
        raw = (intent or {}).get('status')
        if raw == 'successful':
            return 'successful'
        if raw in ('failed', 'cancelled'):
            return 'failed'
        return 'pending'

    def resolve_confirmed_reference(self, donation_reference, fallback_reference=''):
        # The PaymentIntent id (fallback_reference here) is a different
        # resource than the Transaction reverse_transaction() needs -- look
        # up the real transaction by the donation_reference metadata stamped
        # on it at intent-creation time. Falls back to the intent id if no
        # transaction is found yet, so confirmation still proceeds; a refund
        # attempted against that stale id will simply fail loudly later.
        transaction = modempay_service.find_transaction_by_donation_reference(donation_reference)
        if transaction and transaction.get('id'):
            return transaction['id']
        return fallback_reference

    def refund_donation(self, donation):
        return modempay_service.reverse_transaction(donation.provider_reference)

    def verify_webhook(self, payload, signature):
        # payload is the raw request body (bytes) - pass it through as a
        # string rather than a re-serialized dict, so the HMAC modempay
        # computes matches the exact bytes it originally signed.
        if isinstance(payload, bytes):
            payload = payload.decode('utf-8')
        event = modempay_service.verify_and_parse_webhook(payload, signature)
        if event is None:
            return None
        return _normalize_event(event)

    @property
    def supported_donation_methods(self):
        # wave/aps/afrimoney are the Donation.Provider choices ModemPay's
        # checkout actually offers - card isn't in this set (that's Stripe's).
        # Each is individually admin-toggleable (PlatformSettings.wave_enabled/
        # aps_enabled/afrimoney_enabled) - e.g. flip APS off on its own if it
        # starts failing, without taking Wave or Afrimoney down too.
        from apps.payments.models import PlatformSettings
        platform = PlatformSettings.get_solo()
        methods = set()
        if platform.wave_enabled:
            methods.add('wave')
        if platform.aps_enabled:
            methods.add('aps')
        if platform.afrimoney_enabled:
            methods.add('afrimoney')
        return methods

    @property
    def supported_payout_methods(self):
        # Payouts are wave/afrimoney (SUPPORTED_PAYOUT_NETWORKS) -- aps was
        # never a payout network, so aps_enabled has no effect here.
        from apps.payments.models import PlatformSettings
        platform = PlatformSettings.get_solo()
        methods = set(modempay_service.SUPPORTED_PAYOUT_NETWORKS)
        if not platform.wave_enabled:
            methods.discard('wave')
        if not platform.afrimoney_enabled:
            methods.discard('afrimoney')
        return methods

    def get_balance(self):
        return modempay_service.get_balance()

    def check_transfer_fee(self, amount, method, currency='GMD'):
        return modempay_service.check_transfer_fee(amount, method, currency=currency)

    def request_disbursement(self, reference, net_amount, phone, method, beneficiary_name, currency='GMD'):
        return modempay_service.request_disbursement(
            reference=reference,
            net_amount=net_amount,
            phone=phone,
            provider=method,
            beneficiary_name=beneficiary_name,
            currency=currency,
        )

    def retrieve_transfer(self, provider_reference):
        return modempay_service.retrieve_transfer(provider_reference)

    def transfer_status(self, transfer):
        # Transfer.status is Literal['pending', 'completed', 'failed', 'cancelled'].
        raw = (transfer or {}).get('status')
        if raw == 'completed':
            return 'successful'
        if raw in ('failed', 'cancelled'):
            return 'failed'
        return 'pending'


def _normalize_event(event) -> GatewayEvent:
    event_type = event.get('event')
    data = event.get('payload') or {}
    metadata = data.get('metadata') or {}
    provider_ref = data.get('id', '')
    # ModemPay's webhook payload carries no event id at all (confirmed
    # against the installed SDK -- WebhooksResource.compose_event_details()
    # returns only {'event': type, 'payload': {...}}) -- synthesize a
    # deterministic one from the event type + the charge/transfer id a
    # genuine redelivery of the same real-world event reproduces this
    # exactly; two distinct events about the same object (e.g.
    # charge.succeeded then a later, unrelated charge.failed) differ by
    # event_type so don't collide.
    event_id = f'{event_type}:{provider_ref}' if provider_ref else ''

    if event_type == 'charge.succeeded':
        return GatewayEvent(
            type=GatewayEventType.DONATION_SUCCEEDED,
            donation_reference=metadata.get('donation_reference', ''),
            provider_reference=provider_ref,
            event_id=event_id,
            raw=event,
        )
    if event_type in ('charge.failed', 'charge.cancelled'):
        return GatewayEvent(
            type=GatewayEventType.DONATION_FAILED,
            donation_reference=metadata.get('donation_reference', ''),
            provider_reference=provider_ref,
            event_id=event_id,
            raw=event,
        )
    if event_type == 'transfer.succeeded':
        return GatewayEvent(
            type=GatewayEventType.PAYOUT_SUCCEEDED,
            payout_reference=metadata.get('payout_reference', ''),
            provider_reference=provider_ref,
            event_id=event_id,
            raw=event,
        )
    if event_type in ('transfer.failed', 'transfer.reversed'):
        return GatewayEvent(
            type=GatewayEventType.PAYOUT_FAILED,
            payout_reference=metadata.get('payout_reference', ''),
            provider_reference=provider_ref,
            event_id=event_id,
            raw=event,
        )
    # Unhandled event types (customer.*, payment_intent.*, charge.created, ...)
    # - acknowledge receipt, nothing for us to do.
    return GatewayEvent(type=GatewayEventType.UNHANDLED, event_id=event_id, raw=event)
