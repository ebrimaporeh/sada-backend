from django.apps import AppConfig


class AuthenticationConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.authentication'
    label = 'authentication'

    def ready(self):
        import apps.authentication.signals  # noqa: F401
        import apps.authentication.authentication  # noqa: F401  (registers the OpenAPI scheme)
