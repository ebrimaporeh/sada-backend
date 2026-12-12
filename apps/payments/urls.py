from django.urls import path
from . import views

urlpatterns = [
    path('gateways/', views.GatewayListView.as_view(), name='gateway-list'),
    path('payouts/', views.PayoutRequestView.as_view(), name='payout-request'),
    path('payout-destinations/', views.PayoutDestinationListCreateView.as_view(), name='payout-destination-list'),
    path('payout-destinations/<uuid:pk>/', views.PayoutDestinationDetailView.as_view(), name='payout-destination-detail'),
    path('payout-destinations/<uuid:pk>/confirm/', views.PayoutDestinationConfirmView.as_view(), name='payout-destination-confirm'),
    path('payout-destinations/<uuid:pk>/resend/', views.PayoutDestinationResendView.as_view(), name='payout-destination-resend'),
    path('campaigns/<uuid:campaign_id>/payout-eligibility/', views.PayoutEligibilityView.as_view(), name='payout-eligibility'),
    # Must come before the <slug:slug>/ catch-all below, or it'd swallow this.
    path('payouts/fee-preview/', views.PayoutFeePreviewView.as_view(), name='payout-fee-preview'),
    path('payouts/<slug:slug>/', views.MyCampaignPayoutListView.as_view(), name='campaign-payouts'),
    path('admin/campaign/<uuid:campaign_id>/payouts/', views.AdminCampaignPayoutListView.as_view(), name='admin-campaign-payouts'),
    path('admin/fundraiser/<uuid:owner_id>/payouts/', views.AdminOwnerPayoutListView.as_view(), name='admin-owner-payouts'),
    path('settings/', views.PlatformSettingsView.as_view(), name='platform-settings'),
    # Matches the existing /payments/webhook/modempay/ path unchanged (no
    # dashboard config to update) and resolves any future gateway's webhook
    # (e.g. /payments/webhook/stripe/) at the same route with no URL change.
    path('webhook/<str:gateway_code>/', views.GatewayWebhookView.as_view(), name='gateway-webhook'),
]
