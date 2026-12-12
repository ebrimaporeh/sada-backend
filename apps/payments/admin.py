from django.contrib import admin
from .models import Payment, Payout


class MoneyReadOnlyAdmin(admin.ModelAdmin):
    """SEC-13: amounts, balances and statuses are never edited here. Admin
    saves bypass the services (locks, ledger, audit), so payments and payouts
    change only through those services; admin is a place to look."""

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Payment)
class PaymentAdmin(MoneyReadOnlyAdmin):
    list_display = ('reference', 'donation', 'provider', 'amount', 'status', 'completed_at', 'created_at')
    list_filter = ('status', 'provider')
    search_fields = ('reference', 'provider_reference', 'donation__campaign__title')
    ordering = ('-created_at',)

    fieldsets = (
        (None, {'fields': ('id', 'reference', 'provider_reference')}),
        ('Linked Donation', {'fields': ('donation',)}),
        ('Payment Details', {'fields': ('provider', 'amount', 'currency', 'status')}),
        ('Raw Response', {'fields': ('raw_response',), 'classes': ('collapse',)}),
        ('Timestamps', {'fields': ('completed_at', 'created_at', 'updated_at')}),
    )


@admin.register(Payout)
class PayoutAdmin(MoneyReadOnlyAdmin):
    list_display = ('reference', 'campaign', 'requested_by', 'amount', 'fee', 'net_amount', 'provider', 'phone', 'status', 'processed_at', 'created_at')
    list_filter = ('status', 'provider')
    search_fields = ('reference', 'campaign__title', 'requested_by__email', 'phone')
    ordering = ('-created_at',)

    fieldsets = (
        (None, {'fields': ('id', 'reference', 'provider_reference')}),
        ('Parties', {'fields': ('campaign', 'requested_by')}),
        ('Amount', {'fields': ('amount', 'fee', 'net_amount', 'currency')}),
        ('Payment', {'fields': ('provider', 'phone', 'status')}),
        ('Notes', {'fields': ('notes',)}),
        ('Timestamps', {'fields': ('processed_at', 'created_at', 'updated_at')}),
    )
    # The old "mark completed / failed" bulk actions used queryset.update() and
    # skipped the state machine, ledger and audit (and could free the balance of
    # a COMPLETED payout). Payout outcomes come from the gateway webhook and
    # payment_service.reconcile_payout_by_reference, never from here.
