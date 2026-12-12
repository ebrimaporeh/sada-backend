import logging
from decimal import Decimal
from functools import lru_cache
from django.conf import settings
from django.core.exceptions import ValidationError
from modempay import ModemPay
from modempay.error import ModemPayError

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def get_client():
    return ModemPay(api_key=settings.MODEMPAY_SECRET_KEY)


# Networks ModemPay's Direct Charge accepts on payment intents (prefills the
# customer's network + number in checkout instead of making them re-pick/
# re-enter what SADA's own donation form already collected). 'aps' was
# excluded here until now because payment_intents.create used to 400 with
# "Network 'aps' is not allowed for this payment intent." - ModemPay has
# since added Direct Charge support for it, so APS donors now get the same
# prefilled flow as Wave/Afrimoney instead of the generic hosted checkout.
# If 'aps' ever 400s here again, that's ModemPay regressing this, not a bug
# on this side - the old fallback behavior (no network/account_number sent,
# donor picks/confirms APS on ModemPay's own checkout page) is what drops
# out automatically if 'aps' is removed from this set again.
DIRECT_CHARGE_NETWORKS = {'wave', 'afrimoney', 'aps', 'qmoney'}

# Keywords that would leak our own ModemPay account/operational state
# (float balance, credentials, auth) rather than something the requester
# can act on about the request they just sent. A ModemPay 4xx message is
# otherwise safe to forward verbatim -- it's describing the specific
# amount/network/phone this donation or payout request just supplied, not
# anything about SADA's account -- but never forward one containing these
# raw to a donor or campaign owner.
_UNSAFE_MESSAGE_KEYWORDS = (
    'balance', 'insufficient', 'credential', 'api key', 'apikey',
    'unauthorized', 'wallet', 'internal', 'secret', 'token',
)


def _safe_message(raw_message, fallback):
    """Only forward a gateway error message to the end user if it doesn't
    look like it describes our own account state. Always logs the raw
    message server-side either way -- callers log before this runs."""
    if raw_message and not any(kw in raw_message.lower() for kw in _UNSAFE_MESSAGE_KEYWORDS):
        return raw_message
    logger.warning('Suppressed a ModemPay error message from a user-facing response: %s', raw_message)
    return fallback


def create_payment_intent(donation, return_url='', cancel_url=''):
    """Create a ModemPay Payment Intent for a donation.

    Returns the SDK's parsed response dict (`{status, message, data: {...}}`)
    on success, or None for a generic/transient gateway failure (network
    error, 5xx from ModemPay) the donor can only retry blindly.

    Raises django.core.exceptions.ValidationError instead, with ModemPay's
    own message (filtered through _safe_message -- see there), when the
    rejection is a 4xx the donor can actually act on (e.g. "Amount for
    payment intent cannot exceed GMD 10,000.00") -- without this split every
    such rejection looked identical to a real gateway outage to the donor (a
    generic 502 "please try again", which they'd retry with the same amount
    and fail again identically). See donation_service._initiate_payment, the
    only caller, for how this propagates into the actual API response.
    """
    params = {
        # ModemPay's amount field is an integer (whole GMD) - fractional
        # amounts aren't representable in a single charge.
        'amount': int(donation.amount),
        'currency': donation.currency or 'GMD',
        'title': f'Donation to {donation.destination_title}',
        'customer_name': donation.donor_display,
        'customer_phone': donation.phone,
        # This is how we match the async webhook back to this donation -
        # authoritative, unlike guessing from the provider's own id fields.
        'metadata': {'donation_reference': donation.payment_reference},
    }
    if donation.provider in DIRECT_CHARGE_NETWORKS:
        params['network'] = donation.provider
        params['account_number'] = _local_phone(donation.phone)
    # ModemPay rejects non-public callback_urls outright ("Must be a valid
    # URL"), so localhost would break every donation attempt in local dev.
    # Only override it when a real public BACKEND_URL is configured; leave it
    # unset otherwise so ModemPay falls back to the dashboard-level webhook
    # URL (Developers > Webhooks).
    webhook_url = _build_webhook_url()
    if webhook_url:
        params['callback_url'] = webhook_url
    if return_url:
        params['return_url'] = return_url
    if cancel_url:
        params['cancel_url'] = cancel_url
    if donation.donor and donation.donor.email:
        params['customer_email'] = donation.donor.email

    try:
        return get_client().payment_intents.create(params=params)
    except ModemPayError as e:
        status_code = getattr(e, 'status_code', None)
        logger.error(
            'ModemPay create_payment_intent failed for donation %s: %s (status_code=%s)',
            donation.payment_reference, e, status_code,
        )
        if status_code is not None and 400 <= status_code < 500:
            raw = e.args[0] if e.args else str(e)
            raise ValidationError(_safe_message(
                raw, 'We could not process this donation with the details provided. Please check the amount and try again.',
            )) from e
        return None


def retrieve_payment_intent(intent_secret):
    """Fetch a payment intent's current status directly from ModemPay.

    Used to reconcile a donation when the webhook hasn't arrived - e.g. local
    dev where ModemPay can't reach localhost at all, or as a safety net if a
    webhook is ever missed/delayed in production. Returns the raw PaymentIntent
    dict (has a top-level 'status': initialized/processing/requires_payment_method/
    successful/failed/cancelled), or None on failure.
    """
    if not intent_secret:
        return None
    try:
        return get_client().payment_intents.retrieve(intent_secret)
    except ModemPayError as e:
        logger.error('ModemPay retrieve_payment_intent failed: %s (status_code=%s)', e, getattr(e, 'status_code', None))
        return None


def get_balance():
    """Fetch current ModemPay balances. `payout_balance` is what actually
    funds real disbursements - Campaign.raised in our own DB can show funds
    as available before ModemPay has settled them into this pooled wallet.

    Returns {'available_balance': ..., 'payout_balance': ...} - an
    effectively-infinite payout_balance in DEMO_MODE since there's no real
    wallet to check - or None if the check itself failed.
    """
    if getattr(settings, 'DEMO_MODE', False):
        return {'available_balance': float('inf'), 'payout_balance': float('inf')}
    try:
        return get_client().balances.retrieve()
    except ModemPayError as e:
        logger.error('ModemPay get_balance failed: %s (status_code=%s)', e, getattr(e, 'status_code', None))
        return None


def verify_and_parse_webhook(payload, signature, secret=None):
    """Validate an incoming webhook signature and return {'event', 'payload'}, or None if invalid."""
    key = secret or settings.MODEMPAY_WEBHOOK_SECRET
    if not signature or not key:
        return None
    try:
        return get_client().webhooks.compose_event_details(payload, signature, key)
    except (ValueError, KeyError, TypeError) as e:
        logger.warning('ModemPay webhook signature/payload rejected: %s', e)
        return None


# ModemPay's own payout docs (confirmed 2026-08) list wave/afrimoney as
# valid transfer networks - aps isn't among them and isn't confirmed to work
# for payouts (only verified as a donation/charge method so far). Revisit
# this once aps-for-payouts is confirmed with ModemPay.
SUPPORTED_PAYOUT_NETWORKS = {'wave', 'afrimoney'}


def check_transfer_fee(amount, network, currency='GMD'):
    """Query ModemPay's real transfer fee for this amount/network via
    /v1/transfers/fees, so the campaign owner is charged the network's
    actual cost instead of us guessing a flat percentage.

    Returns the fee as a Decimal, or None if it couldn't be determined -
    callers should treat that as a hard stop (real money moving) rather
    than falling back to a guessed value.
    """
    if getattr(settings, 'DEMO_MODE', False):
        # No real ModemPay account to query in demo mode.
        return (Decimal(str(amount)) * Decimal('0.01')).quantize(Decimal('0.01'))
    try:
        result = get_client().transfers.fee(params={
            'amount': int(amount), 'currency': currency, 'network': network,
        })
        return Decimal(str(result.get('fee', 0)))
    except ModemPayError as e:
        logger.error('ModemPay check_transfer_fee failed: %s (status_code=%s)', e, getattr(e, 'status_code', None))
        return None


def request_disbursement(reference, net_amount, phone, provider, beneficiary_name, currency='GMD'):
    """Trigger a payout transfer of `net_amount` to a mobile money number.

    `net_amount` is the amount the beneficiary actually receives - the
    caller has already deducted both the platform fee and ModemPay's own
    transfer fee (via check_transfer_fee) from the requested amount, so
    this function doesn't recompute either.

    Returns None only when no transfer was created (an unsupported network -
    caller should really validate this before creating the Payout row, but
    we guard here too since this is where real money would move), or a dict
    with a real ModemPay `status` (pending/completed/...) when the transfer
    was accepted. A timeout, connection error or 5xx is an UNKNOWN outcome -
    the transfer may exist at ModemPay - and returns `{'id': '', 'status':
    'unknown'}`; the payout stays PROCESSING with the balance reserved, and an
    admin resolves it from the ModemPay dashboard (a transfer webhook also
    resolves it; see payment_service.reconcile_payout_by_reference). Caller decides COMPLETED vs PROCESSING
    from `result['status']` - transfers are asynchronous and confirmed for
    real via the `transfer.succeeded` webhook, this call only starts them.

    Raises django.core.exceptions.ValidationError instead, with ModemPay's
    own message (filtered through _safe_message -- see there), when the
    rejection is a 4xx the campaign owner can act on (e.g. an amount over
    ModemPay's transfer limit) - same split as create_payment_intent, and
    for the same reason: without it, every such rejection looked identical
    to a real gateway outage. See payment_service.request_payout, the only
    caller.
    """
    if getattr(settings, 'DEMO_MODE', False):
        return {'id': f'DEMO-{reference}', 'status': 'completed'}

    if provider not in SUPPORTED_PAYOUT_NETWORKS:
        logger.error(
            'ModemPay request_disbursement rejected for payout %s: unsupported network %r (must be one of %s)',
            reference, provider, SUPPORTED_PAYOUT_NETWORKS,
        )
        return None

    params = {
        'amount': int(net_amount),
        'currency': currency,
        'network': provider,
        # ModemPay wants the bare local number ("Must be 7 digits"), not our
        # stored +220-prefixed format.
        'account_number': _local_phone(phone),
        'beneficiary_name': beneficiary_name,
        'narration': f'SADA payout {reference}',
        'metadata': {'payout_reference': reference},
    }
    try:
        return get_client().transfers.initiate(params=params, idempotency_key=reference)
    except ModemPayError as e:
        status_code = getattr(e, 'status_code', None)
        logger.error(
            'ModemPay request_disbursement failed for payout %s: %s (status_code=%s)',
            reference, e, status_code,
        )
        if status_code is not None and 400 <= status_code < 500:
            raw = e.args[0] if e.args else str(e)
            raise ValidationError(_safe_message(
                raw, 'We could not process this withdrawal with the details provided. Please try again or contact support.',
            )) from e
        return {'id': '', 'status': 'unknown'}


def retrieve_transfer(transfer_id):
    """Fetch a transfer's current status directly from ModemPay - used to
    reconcile a payout stuck PROCESSING when the transfer.succeeded/failed
    webhook is missed or delayed. Returns the raw Transfer dict (status:
    pending/completed/failed/cancelled), or None on failure."""
    if not transfer_id:
        return None
    try:
        return get_client().transfers.retrieve(transfer_id)
    except ModemPayError as e:
        logger.error('ModemPay retrieve_transfer failed: %s (status_code=%s)', e, getattr(e, 'status_code', None))
        return None


def find_transaction_by_donation_reference(payment_reference):
    """Resolve a donation's real ModemPay Transaction record by the
    donation_reference stamped in its metadata at intent-creation time.

    ModemPay's PaymentIntent and Transaction are separate resources with
    separate id spaces -- the intent id retrieve_payment_intent()/webhooks
    hand back is NOT what transactions.reverse()/retrieve() accept (confirmed
    against the real API: passing an intent id to either 404s with
    "Transaction not found"). This is the only reliable way to go from "the
    donation we know about" to "the transaction ModemPay can actually act
    on" -- transactions.list()'s search doesn't match on payment_intent_id,
    only on fields like reference/customer, so this filters the results by
    metadata match rather than trusting the search itself. Returns the raw
    Transaction dict, or None if no match is found (e.g. called too soon
    after a charge, before ModemPay has recorded the transaction).
    """
    if not payment_reference:
        return None
    try:
        result = get_client().transactions.list(options={'search': payment_reference, 'limit': 5})
    except ModemPayError as e:
        logger.error(
            'ModemPay find_transaction_by_donation_reference failed: %s (status_code=%s)',
            e, getattr(e, 'status_code', None),
        )
        return None
    for txn in (result or {}).get('data', []):
        if (txn.get('metadata') or {}).get('donation_reference') == payment_reference:
            return txn
    return None


def reverse_transaction(reference):
    """Refund a ModemPay donation via /v1/transactions/refund. `reference`
    is the transaction's own id - the same id ModemPay sends in the
    charge.succeeded webhook payload and that confirm_donation_by_reference
    stores as donation.provider_reference. Returns the SDK's parsed
    Transaction dict on success, or None on failure."""
    if not reference:
        return None
    if getattr(settings, 'DEMO_MODE', False):
        return {'id': reference, 'status': 'reversed'}
    try:
        return get_client().transactions.reverse(reference)
    except ModemPayError as e:
        logger.error('ModemPay reverse_transaction failed: %s (status_code=%s)', e, getattr(e, 'status_code', None))
        return None


def _local_phone(phone):
    """Strip the +220 country code (and any non-digits) down to the bare
    7-digit local number ModemPay's payout account_number field expects."""
    digits = ''.join(c for c in phone if c.isdigit())
    if digits.startswith('220') and len(digits) > 7:
        digits = digits[3:]
    return digits[-7:]


def _build_webhook_url():
    """Returns the webhook callback URL, or '' if none is configured for a
    public backend (BACKEND_URL unset - the common case in local dev)."""
    backend_url = getattr(settings, 'BACKEND_URL', '')
    if not backend_url:
        return ''
    return f'{backend_url.rstrip("/")}/api/v1/payments/webhook/modempay/'
