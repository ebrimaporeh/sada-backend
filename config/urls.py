from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularSwaggerView,
    SpectacularRedocView,
)

from apps.design_studio.poster_views import ShareLinkRedirectView

urlpatterns = [
    # API v1
    path('api/v1/auth/', include('apps.authentication.urls')),
    path('api/v1/users/', include('apps.users.urls')),
    path('api/v1/campaigns/', include('apps.campaigns.urls')),
    path('api/v1/donations/', include('apps.donations.urls')),
    path('api/v1/payments/', include('apps.payments.urls')),
    path('api/v1/settings/', include('apps.common.urls')),
    path('api/v1/zakat/', include('apps.zakat.urls')),
    path('api/v1/notifications/', include('apps.notifications.urls')),
    path('api/v1/analytics/', include('apps.analytics.urls')),
    path('api/v1/vision/', include('apps.vision.urls')),
    path('api/v1/audit/', include('apps.audit.urls')),
    path('api/v1/events/', include('apps.events.urls')),
    path('api/v1/permissions/', include('apps.rbac.urls')),
    path('api/v1/organizations/', include('apps.organizations.urls')),
    path('api/v1/design-studio/', include('apps.design_studio.urls')),

    # Password reset
    path('api/v1/auth/password-reset/', include('django_rest_passwordreset.urls', namespace='password_reset')),

    # SEO: sitemap.xml, robots.txt (this domain only -- see apps/seo/views.py),
    # and the bot-preview pages the frontend's Share button links to.
    path('', include('apps.seo.urls')),

    # Poster QR/share redirect -- short and root-mounted since it's meant to
    # be scanned/typed by a person, not called by the SPA. See
    # apps/design_studio/poster_views.py::ShareLinkRedirectView.
    path('q/<str:code>/', ShareLinkRedirectView.as_view(), name='design-studio-share-link'),
]

# SEC-13: the admin lives at an env-chosen path, not the guessable /admin/.
# Left unset in production there is no admin route at all.
if settings.ADMIN_URL_PATH:
    urlpatterns.append(path(settings.ADMIN_URL_PATH, admin.site.urls))

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)

# SEC-32: the API docs list every endpoint, so they are not served in
# production unless API_DOCS_ENABLED is explicitly turned on.
if settings.API_DOCS_ENABLED:
    urlpatterns += [
        path('api/schema/', SpectacularAPIView.as_view(), name='schema'),
        path('api/docs/', SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
        path('api/redoc/', SpectacularRedocView.as_view(url_name='schema'), name='redoc'),
    ]
