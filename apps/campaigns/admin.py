from django.contrib import admin
from .models import Category, Campaign, CampaignImage, CampaignUpdate


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'slug', 'icon', 'is_active', 'campaign_count')
    list_filter = ('is_active',)
    search_fields = ('name', 'slug')
    prepopulated_fields = {'slug': ('name',)}
    readonly_fields = ('id', 'created_at', 'updated_at')

    def campaign_count(self, obj):
        return obj.campaigns.count()
    campaign_count.short_description = 'Campaigns'


class CampaignImageInline(admin.TabularInline):
    model = CampaignImage
    extra = 0
    readonly_fields = ('id',)
    fields = ('image', 'order', 'is_cover')


class CampaignUpdateInline(admin.TabularInline):
    model = CampaignUpdate
    extra = 0
    readonly_fields = ('id', 'created_at')
    fields = ('title', 'content', 'posted_by', 'created_at')


@admin.register(Campaign)
class CampaignAdmin(admin.ModelAdmin):
    list_display = ('title', 'owner', 'category', 'status', 'region', 'raised', 'goal', 'progress_percent', 'donors_count', 'is_urgent', 'is_featured', 'created_at')
    list_filter = ('status', 'region', 'category', 'is_urgent', 'is_featured', 'is_anonymous')
    search_fields = ('title', 'slug', 'owner__email', 'beneficiary')
    ordering = ('-created_at',)
    # SEC-13: money and status are read-only; status moves only via the actions
    # below, which go through campaign_service (row lock + audit row).
    readonly_fields = ('id', 'slug', 'status', 'goal', 'currency', 'progress_percent', 'raised', 'donors_count', 'views_count', 'approved_at', 'completed_at', 'created_at', 'updated_at')
    inlines = [CampaignImageInline, CampaignUpdateInline]
    date_hierarchy = 'created_at'

    fieldsets = (
        (None, {'fields': ('id', 'slug', 'owner', 'category', 'status')}),
        ('Content', {'fields': ('title', 'short_description', 'story', 'cover_image')}),
        ('Beneficiary', {'fields': ('beneficiary', 'beneficiary_relationship', 'is_anonymous')}),
        ('Fundraising', {'fields': ('goal', 'raised', 'currency', 'deadline', 'donors_count', 'views_count', 'progress_percent')}),
        ('Location', {'fields': ('region',)}),
        ('Flags', {'fields': ('is_urgent', 'is_featured')}),
        ('Review', {'fields': ('rejection_reason', 'approved_at', 'completed_at')}),
        ('Timestamps', {'fields': ('created_at', 'updated_at')}),
    )

    actions = ['approve_campaigns', 'suspend_campaigns']

    def has_delete_permission(self, request, obj=None):
        # Deleting cascades to the campaign's donations and payouts (SEC-39).
        return False

    def _run_action(self, request, queryset, action, allowed_from):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError
        import services.campaign_service as campaign_service

        done = 0
        for pk in queryset.filter(status__in=allowed_from).values_list('pk', flat=True):
            try:
                campaign = campaign_service.admin_action(pk, action, '', request.user)
            except (DRFValidationError, DjangoValidationError, ValueError) as exc:
                self.message_user(request, f'Campaign {pk}: {exc}', level='error')
                continue
            campaign_service.audit_admin_action(request.user, campaign, action)
            done += 1
        return done

    def approve_campaigns(self, request, queryset):
        done = self._run_action(request, queryset, 'approve', ['pending', 'draft'])
        self.message_user(request, f'{done} campaign(s) approved.')
    approve_campaigns.short_description = 'Approve selected campaigns'

    def suspend_campaigns(self, request, queryset):
        from apps.campaigns.models import Campaign
        done = self._run_action(request, queryset, 'suspend', [s for s in Campaign.Status.values if s != 'suspended'])
        self.message_user(request, f'{done} campaign(s) suspended.')
    suspend_campaigns.short_description = 'Suspend selected campaigns'
