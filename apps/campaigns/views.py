from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated, AllowAny
from drf_spectacular.utils import extend_schema, OpenApiParameter
from pagination.base import StandardResultsPagination
from permissions.base import HasResourceAccess
from permissions.roles import Resource
from throttling.base import ReportCreateThrottle
from .models import Campaign, Category, CampaignReport
from .serializers import (
    CampaignListSerializer, CampaignDetailSerializer, CampaignCreateSerializer,
    CategorySerializer, CampaignUpdateCreateSerializer, CampaignUpdateSerializer,
    AdminCampaignListSerializer, AdminCampaignSerializer, CampaignReportCreateSerializer, CampaignReportSerializer,
    AdminCampaignUpdateSerializer, CampaignReportUpdateSerializer,
)
import services.campaign_service as campaign_service
import services.audit_service as audit_service
import services.events_service as events_service
import services.consent_service as consent_service
from apps.audit.models import AuditLog
from apps.events.models import Event
from apps.organizations.permissions import OrganizationPermission


class CategoryListView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(summary='List all active categories', responses={200: CategorySerializer(many=True)})
    def get(self, request):
        categories = campaign_service.get_categories()
        serializer = CategorySerializer(categories, many=True, context={'request': request})
        return campaign_service.success_response({'categories': serializer.data})


class PublicPlatformStatsView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(summary='Public homepage trust-badge stats (real numbers, not fabricated)')
    def get(self, request):
        return campaign_service.success_response(campaign_service.get_public_platform_stats())


class AdminCategoryCreateView(APIView):
    permission_classes = [HasResourceAccess]
    required_resource = Resource.CATEGORIES_CREATE

    @extend_schema(
        summary='[Admin] Create a new category',
        request={
            'type': 'object',
            'properties': {
                'name': {'type': 'string'},
                'description': {'type': 'string'},
                'icon': {'type': 'string'},
            },
            'required': ['name'],
        },
        responses={201: CategorySerializer},
    )
    def post(self, request):
        name = (request.data.get('name') or '').strip()
        if not name:
            return campaign_service.error_response('Category name is required', status_code=status.HTTP_400_BAD_REQUEST)
        if Category.objects.filter(name__iexact=name).exists():
            return campaign_service.error_response('A category with this name already exists', status_code=status.HTTP_400_BAD_REQUEST)

        category = Category.objects.create(
            name=name,
            description=(request.data.get('description') or '').strip(),
            icon=(request.data.get('icon') or '').strip(),
        )
        serializer = CategorySerializer(category, context={'request': request})
        return campaign_service.success_response(
            {'category': serializer.data}, message='Category created successfully', status_code=status.HTTP_201_CREATED,
        )


class AdminCategoryDetailView(APIView):
    permission_classes = [HasResourceAccess]
    resource_by_method = {
        'GET': Resource.CATEGORIES_VIEW,
        'PATCH': Resource.CATEGORIES_EDIT,
        'DELETE': Resource.CATEGORIES_DELETE,
    }

    @extend_schema(summary='[Admin] Get category detail', responses={200: CategorySerializer})
    def get(self, request, pk):
        category = get_object_or_404(Category, pk=pk)
        serializer = CategorySerializer(category, context={'request': request})
        return campaign_service.success_response({'category': serializer.data})

    @extend_schema(
        summary='[Admin] Update category details',
        request={
            'type': 'object',
            'properties': {
                'name': {'type': 'string'},
                'description': {'type': 'string'},
            },
        }
    )
    def patch(self, request, pk):
        category = get_object_or_404(Category, pk=pk)

        if 'name' in request.data:
            category.name = request.data['name']
        if 'description' in request.data:
            category.description = request.data['description']

        category.save()
        serializer = CategorySerializer(category, context={'request': request})
        return campaign_service.success_response({'category': serializer.data})

    @extend_schema(summary='[Admin] Delete a category')
    def delete(self, request, pk):
        category = get_object_or_404(Category, pk=pk)
        if category.campaigns.exists():
            return campaign_service.error_response(
                'Cannot delete a category that has campaigns. Reassign or remove those campaigns first.',
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        category.delete()
        return campaign_service.success_response({}, message='Category deleted successfully')


class AdminCategoryImageUploadView(APIView):
    permission_classes = [HasResourceAccess]
    required_resource = Resource.CATEGORIES_EDIT

    @extend_schema(summary='[Admin] Upload category image')
    def post(self, request, pk):
        category = get_object_or_404(Category, pk=pk)

        if 'image' not in request.FILES:
            return campaign_service.error_response('Image file is required', status_code=status.HTTP_400_BAD_REQUEST)

        from services.image_compression import process_image
        category.image = process_image(request.FILES['image'], profile='category')
        category.save()

        serializer = CategorySerializer(category, context={'request': request})
        return campaign_service.success_response({'category': serializer.data}, message='Image uploaded successfully')


class CampaignListView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(
        summary='List public campaigns',
        parameters=[
            OpenApiParameter('category', str, description='Filter by category slug'),
            OpenApiParameter('region', str, description='Filter by region'),
            OpenApiParameter('search', str, description='Search term'),
            OpenApiParameter('urgent', bool, description='Filter urgent only'),
            OpenApiParameter('owner', str, description='Filter by owner id (a fundraiser\'s public profile)'),
        ],
        responses={200: CampaignListSerializer(many=True)},
    )
    def get(self, request):
        filters = {
            'category': request.query_params.get('category'),
            'region': request.query_params.get('region'),
            'search': request.query_params.get('search'),
            'urgent': request.query_params.get('urgent') == 'true',
            'owner': request.query_params.get('owner'),
        }
        campaigns = campaign_service.get_public_campaigns(filters)
        paginator = StandardResultsPagination()
        page = paginator.paginate_queryset(campaigns, request)
        serializer = CampaignListSerializer(page, many=True, context={'request': request})
        return paginator.get_paginated_response(serializer.data)


class FeaturedCampaignsView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(summary='Get up to 4 featured campaigns', responses={200: CampaignListSerializer(many=True)})
    def get(self, request):
        campaigns = campaign_service.get_featured_campaigns()
        serializer = CampaignListSerializer(campaigns, many=True, context={'request': request})
        return campaign_service.success_response({'campaigns': serializer.data})


class HeroCampaignView(APIView):
    """Weighted-random single campaign for the homepage hero -- see
    campaign_service.get_hero_campaign() for the priority weighting.
    Deliberately never cached server-side (see StandardResultsPagination/
    other views for comparison) so every request re-rolls."""
    permission_classes = [AllowAny]

    @extend_schema(summary='Get a weighted-random campaign for the homepage hero', responses={200: CampaignListSerializer})
    def get(self, request):
        campaign = campaign_service.get_hero_campaign()
        if campaign is None:
            return campaign_service.success_response({'campaign': None})
        serializer = CampaignListSerializer(campaign, context={'request': request})
        return campaign_service.success_response({'campaign': serializer.data})


class CampaignDetailView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(summary='Get campaign detail by slug', responses={200: CampaignDetailSerializer})
    def get(self, request, slug):
        campaign = campaign_service.get_campaign_by_slug(slug)
        serializer = CampaignDetailSerializer(campaign, context={'request': request})
        return campaign_service.success_response({'campaign': serializer.data})


class CampaignRecordViewView(APIView):
    """Explicit view-tracking beacon - fired by the frontend only when the
    public campaign detail page is actually shown, not by every fetch of
    campaign data (donate/donate-success pages reuse the same GET above
    without inflating the count)."""
    permission_classes = [AllowAny]

    @extend_schema(summary='Record a view of a campaign', responses={200: None})
    def post(self, request, slug):
        campaign = campaign_service.record_view(slug)
        if campaign:
            events_service.track(
                Event.Type.CAMPAIGN_VIEWED,
                user=request.user if request.user.is_authenticated else None,
                campaign=campaign,
                ip_address=consent_service.get_client_ip(request) or None,
            )
        return campaign_service.success_response(None, message='View recorded.')


class CampaignCreateView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary='Create a new campaign', request=CampaignCreateSerializer, responses={201: CampaignDetailSerializer})
    def post(self, request):
        serializer = CampaignCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        organization_id = data.pop('organization_id', None)
        organization = None
        if organization_id:
            from django.shortcuts import get_object_or_404
            from apps.users.models import Organization
            from apps.organizations.permissions import OrganizationPermission
            import services.organization_service as organization_service
            organization = get_object_or_404(Organization, pk=organization_id)
            organization_service.require_permission(request.user, organization, OrganizationPermission.CREATE_CAMPAIGN)

        campaign = campaign_service.create_campaign(request.user, data, organization=organization)
        audit_service.log(
            request.user, AuditLog.Action.CAMPAIGN_CREATED, campaign,
            f'{request.user.full_name} created campaign "{campaign.title}"'
            + (f' for "{organization.organization_name}"' if organization else ''),
        )
        out = CampaignDetailSerializer(campaign, context={'request': request})
        return campaign_service.success_response({'campaign': out.data}, status_code=status.HTTP_201_CREATED)


class MyCampaignListView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary='List my campaigns', responses={200: CampaignListSerializer(many=True)})
    def get(self, request):
        campaigns = campaign_service.get_owner_campaigns(request.user)
        serializer = CampaignListSerializer(campaigns, many=True, context={'request': request})
        return campaign_service.success_response({'campaigns': serializer.data})


class MyCampaignDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary='Get my campaign detail', responses={200: CampaignDetailSerializer})
    def get(self, request, slug):
        campaign = campaign_service.get_owner_campaign(request.user, slug)
        serializer = CampaignDetailSerializer(campaign, context={'request': request})
        return campaign_service.success_response({'campaign': serializer.data})

    @extend_schema(summary='Update my campaign', request=CampaignCreateSerializer)
    def patch(self, request, slug):
        campaign = campaign_service.get_owner_campaign(request.user, slug, required_permission=OrganizationPermission.EDIT_CAMPAIGN)
        serializer = CampaignCreateSerializer(campaign, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        # Which organization a campaign belongs to is set once, at creation
        # (see CampaignCreateView) -- never reassignable through a plain
        # edit, which would bypass the create_campaign permission check.
        data.pop('organization_id', None)
        updated = campaign_service.update_campaign(campaign, data)
        audit_service.log(
            request.user, AuditLog.Action.CAMPAIGN_UPDATED, updated,
            f'{request.user.full_name} updated campaign "{updated.title}"',
            metadata={'fields': list(data.keys())},
        )
        out = CampaignDetailSerializer(updated, context={'request': request})
        return campaign_service.success_response({'campaign': out.data})

    @extend_schema(summary='Delete my campaign')
    def delete(self, request, slug):
        campaign = campaign_service.get_owner_campaign(request.user, slug, required_permission=OrganizationPermission.DELETE_CAMPAIGN)
        # Captured before delete() runs -- Django clears campaign.pk once the
        # row is actually gone, and the audit entry needs the real id/title.
        title, campaign_id = campaign.title, campaign.pk
        campaign_service.delete_campaign(campaign)
        audit_service.log(
            request.user, AuditLog.Action.CAMPAIGN_DELETED, None,
            f'{request.user.full_name} deleted campaign "{title}"', metadata={'campaign_id': str(campaign_id)},
        )
        return campaign_service.success_response({}, message='Campaign deleted.')


class MyCampaignTogglePauseView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary='Pause or resume my campaign')
    def post(self, request, slug):
        campaign = campaign_service.toggle_pause_campaign(request.user, slug)
        action = AuditLog.Action.CAMPAIGN_PUBLISHED if campaign.status == Campaign.Status.ACTIVE else AuditLog.Action.CAMPAIGN_UNPUBLISHED
        verb = 'resumed' if campaign.status == Campaign.Status.ACTIVE else 'paused'
        audit_service.log(request.user, action, campaign, f'{request.user.full_name} {verb} campaign "{campaign.title}"')
        serializer = CampaignDetailSerializer(campaign, context={'request': request})
        return campaign_service.success_response({'campaign': serializer.data})


class MyCampaignLaunchView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary='Launch (publish) my draft campaign')
    def post(self, request, slug):
        campaign = campaign_service.launch_campaign(request.user, slug)
        audit_service.log(
            request.user, AuditLog.Action.CAMPAIGN_PUBLISHED, campaign,
            f'{request.user.full_name} launched campaign "{campaign.title}"',
        )
        serializer = CampaignDetailSerializer(campaign, context={'request': request})
        return campaign_service.success_response({'campaign': serializer.data})


class MyCampaignUploadCoverView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary='Upload campaign cover image')
    def post(self, request, slug):
        campaign = campaign_service.get_owner_campaign(request.user, slug, required_permission=OrganizationPermission.EDIT_CAMPAIGN)
        campaign = campaign_service.upload_cover(campaign, request.FILES.get('cover_image'))
        serializer = CampaignDetailSerializer(campaign, context={'request': request})
        return campaign_service.success_response({'campaign': serializer.data})


class CampaignMediaView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary='Upload cover and/or gallery images for my campaign')
    def post(self, request, slug):
        campaign = campaign_service.get_owner_campaign(request.user, slug, required_permission=OrganizationPermission.EDIT_CAMPAIGN)
        cover = request.FILES.get('cover')
        gallery = request.FILES.getlist('gallery')
        campaign = campaign_service.update_campaign_media(
            campaign,
            cover_file=cover or None,
            gallery_files=gallery or None,
        )
        serializer = CampaignDetailSerializer(campaign, context={'request': request})
        return campaign_service.success_response({'campaign': serializer.data})


class CampaignGalleryImageDeleteView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary='Delete a gallery image from my campaign')
    def delete(self, request, slug, image_id):
        campaign = campaign_service.delete_campaign_image(request.user, slug, image_id)
        serializer = CampaignDetailSerializer(campaign, context={'request': request})
        return campaign_service.success_response({'campaign': serializer.data})


class CampaignUpdateListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary='Add a campaign update', request=CampaignUpdateCreateSerializer)
    def post(self, request, slug):
        campaign = campaign_service.get_owner_campaign(request.user, slug, required_permission=OrganizationPermission.EDIT_CAMPAIGN)
        serializer = CampaignUpdateCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        images = request.FILES.getlist('images')
        update = campaign_service.add_campaign_update(
            campaign, request.user,
            title=serializer.validated_data['title'],
            content=serializer.validated_data['content'],
            images=images,
        )
        out = CampaignUpdateSerializer(update, context={'request': request})
        return campaign_service.success_response({'update': out.data}, status_code=status.HTTP_201_CREATED)


class CampaignUpdateDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(summary='Update a campaign update')
    def patch(self, request, slug, update_id):
        campaign = campaign_service.get_owner_campaign(request.user, slug, required_permission=OrganizationPermission.EDIT_CAMPAIGN)
        update = campaign_service.update_campaign_update(
            campaign, update_id, request.user,
            title=request.data.get('title'),
            content=request.data.get('content'),
            images=request.FILES.getlist('images'),
            images_to_remove=request.data.getlist('images_to_remove'),
        )
        out = CampaignUpdateSerializer(update, context={'request': request})
        return campaign_service.success_response({'update': out.data})

    @extend_schema(summary='Delete a campaign update')
    def delete(self, request, slug, update_id):
        campaign = campaign_service.get_owner_campaign(request.user, slug, required_permission=OrganizationPermission.EDIT_CAMPAIGN)
        campaign_service.delete_campaign_update(campaign, update_id, request.user)
        return campaign_service.success_response({}, message='Update deleted.')


class AdminCampaignListView(APIView):
    permission_classes = [HasResourceAccess]
    required_resource = Resource.CAMPAIGNS_VIEW

    @extend_schema(summary='[Admin] List all campaigns', responses={200: AdminCampaignListSerializer(many=True)})
    def get(self, request):
        campaigns = campaign_service.get_all_campaigns(request.query_params)
        paginator = StandardResultsPagination()
        page = paginator.paginate_queryset(campaigns, request)
        serializer = AdminCampaignListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class AdminCampaignStatsView(APIView):
    permission_classes = [HasResourceAccess]
    required_resource = Resource.CAMPAIGNS_VIEW

    @extend_schema(summary='[Admin] Campaign stats')
    def get(self, request):
        return campaign_service.success_response(campaign_service.get_campaign_stats())


class AdminCampaignActionView(APIView):
    permission_classes = [HasResourceAccess]
    required_resource = Resource.CAMPAIGNS_MODERATE

    @extend_schema(summary='[Admin] Approve, reject, suspend, unsuspend, or hold/release payouts for a campaign')
    def post(self, request, pk, action):
        reason = request.data.get('reason', '')
        notes = request.data.get('notes', '')
        campaign = campaign_service.admin_action(pk, action, reason, request.user, notes=notes)
        audit_action = {
            'approve': AuditLog.Action.CAMPAIGN_PUBLISHED,
            'reject': AuditLog.Action.CAMPAIGN_REJECTED,
            'suspend': AuditLog.Action.CAMPAIGN_UNPUBLISHED,
            'unsuspend': AuditLog.Action.CAMPAIGN_UNSUSPENDED,
            'hold_payouts': AuditLog.Action.CAMPAIGN_PAYOUT_HOLD_SET,
            'release_payouts': AuditLog.Action.CAMPAIGN_PAYOUT_HOLD_CLEARED,
        }.get(action)
        if audit_action:
            verb = AuditLog.VERBS[audit_action]
            metadata = {k: v for k, v in {'reason': reason, 'notes': notes}.items() if v}
            audit_service.log(
                request.user, audit_action, campaign,
                f'{request.user.full_name} {verb} campaign "{campaign.title}"',
                metadata=metadata or None,
            )
        serializer = AdminCampaignSerializer(campaign, context={'request': request})
        return campaign_service.success_response({'campaign': serializer.data})


class AdminCampaignUpdateView(APIView):
    permission_classes = [HasResourceAccess]
    required_resource = Resource.CAMPAIGNS_MODERATE

    @extend_schema(summary='[Admin] Update campaign details', request=AdminCampaignUpdateSerializer)
    def patch(self, request, pk):
        campaign = get_object_or_404(Campaign, pk=pk)
        serializer = AdminCampaignUpdateSerializer(campaign, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        audit_service.log(
            request.user, AuditLog.Action.CAMPAIGN_UPDATED, campaign,
            f'{request.user.full_name} updated campaign "{campaign.title}"',
            metadata={'fields': list(serializer.validated_data.keys())},
        )
        out = AdminCampaignSerializer(campaign, context={'request': request})
        return campaign_service.success_response({'campaign': out.data})


class AdminCampaignDetailView(APIView):
    permission_classes = [HasResourceAccess]
    required_resource = Resource.CAMPAIGNS_VIEW

    @extend_schema(summary='[Admin] Get campaign detail by ID', responses={200: AdminCampaignSerializer})
    def get(self, request, pk):
        campaign = get_object_or_404(Campaign, pk=pk)
        serializer = AdminCampaignSerializer(campaign, context={'request': request})
        return campaign_service.success_response({'campaign': serializer.data})


class AdminCampaignStatusChangeView(APIView):
    permission_classes = [HasResourceAccess]
    required_resource = Resource.CAMPAIGNS_MODERATE

    @extend_schema(
        summary='[Admin] Change campaign status and send email notification',
        request={
            'type': 'object',
            'properties': {
                'status': {'type': 'string', 'description': 'New campaign status'},
                'reason': {'type': 'string', 'description': 'Reason for status change (optional)'},
            },
            'required': ['status'],
        }
    )
    def post(self, request, pk):
        new_status = request.data.get('status')
        reason = request.data.get('reason', '')

        if not new_status:
            return campaign_service.error_response('Status is required')

        old_status = Campaign.objects.filter(pk=pk).values_list('status', flat=True).first()
        campaign = campaign_service.change_campaign_status(pk, new_status, reason)
        audit_service.log(
            request.user, AuditLog.Action.CAMPAIGN_STATUS_CHANGED, campaign,
            f'{request.user.full_name} changed campaign "{campaign.title}" from {old_status} to {campaign.status}',
            metadata={k: v for k, v in {'from': old_status, 'to': campaign.status, 'reason': reason}.items() if v},
        )
        out = AdminCampaignSerializer(campaign, context={'request': request})
        return campaign_service.success_response(
            {'campaign': out.data},
            message=f'Campaign status updated to {new_status}',
            status_code=status.HTTP_200_OK
        )


class AdminCampaignMediaView(APIView):
    permission_classes = [HasResourceAccess]
    required_resource = Resource.CAMPAIGNS_MODERATE

    @extend_schema(summary='[Admin] Upload cover and gallery images for any campaign')
    def post(self, request, pk):
        campaign = get_object_or_404(Campaign, pk=pk)
        cover_file = request.FILES.get('cover')
        gallery_files = request.FILES.getlist('gallery')
        updated = campaign_service.update_campaign_media(campaign, cover_file, gallery_files)
        serializer = CampaignDetailSerializer(updated, context={'request': request})
        return campaign_service.success_response({'campaign': serializer.data})


class CampaignReportView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ReportCreateThrottle]

    @extend_schema(summary='Report a campaign', request=CampaignReportCreateSerializer)
    def post(self, request, slug):
        campaign = campaign_service.get_campaign_by_slug(slug)
        serializer = CampaignReportCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        report = campaign_service.create_campaign_report(
            campaign=campaign,
            user=request.user if request.user.is_authenticated else None,
            reason=serializer.validated_data['reason'],
            description=serializer.validated_data['description'],
            reporter_name=serializer.validated_data.get('reporter_name', ''),
            reporter_phone=serializer.validated_data.get('reporter_phone', ''),
        )
        out = CampaignReportSerializer(report)
        return campaign_service.success_response(
            {'report': out.data},
            message='Thank you for reporting. Our team will review this.',
            status_code=status.HTTP_201_CREATED,
        )


class AdminCampaignReportsView(APIView):
    permission_classes = [HasResourceAccess]
    required_resource = Resource.REPORTS_VIEW

    @extend_schema(summary='[Admin] List all campaign reports', responses={200: CampaignReportSerializer(many=True)})
    def get(self, request):
        reports = campaign_service.get_all_campaign_reports(request.query_params)
        paginator = StandardResultsPagination()
        page = paginator.paginate_queryset(reports, request)
        serializer = CampaignReportSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


class AdminCampaignReportStatsView(APIView):
    permission_classes = [HasResourceAccess]
    required_resource = Resource.REPORTS_VIEW

    @extend_schema(summary='[Admin] Campaign report stats')
    def get(self, request):
        return campaign_service.success_response(campaign_service.get_campaign_report_stats())


class AdminReportedCampaignsListView(APIView):
    """Backs the admin Reports table's "Campaign" filter dropdown -- only
    campaigns that actually have a report, not every campaign."""
    permission_classes = [HasResourceAccess]
    required_resource = Resource.REPORTS_VIEW

    @extend_schema(summary='[Admin] List campaigns that have at least one report')
    def get(self, request):
        campaigns = campaign_service.get_reported_campaigns()
        data = [{'id': str(c.id), 'title': c.title} for c in campaigns]
        return campaign_service.success_response({'campaigns': data})


class AdminCampaignReportUpdateView(APIView):
    permission_classes = [HasResourceAccess]
    required_resource = Resource.REPORTS_EDIT

    @extend_schema(summary='[Admin] Update campaign report', request=CampaignReportUpdateSerializer)
    def patch(self, request, pk):
        from django.shortcuts import get_object_or_404
        report = get_object_or_404(CampaignReport, pk=pk)
        serializer = CampaignReportUpdateSerializer(report, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        audit_service.log(
            request.user, AuditLog.Action.REPORT_STATUS_CHANGED, report,
            f'{request.user.full_name} updated report on "{report.campaign.title}"',
            metadata={'fields': list(serializer.validated_data.keys())},
        )
        out = CampaignReportSerializer(report)
        return campaign_service.success_response({'report': out.data})
