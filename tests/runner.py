"""Test runner that makes `manage.py test` hermetic under any settings module.

settings.testing already sets locmem email and eager Celery, but
settings.development inherits Resend email and queued Celery tasks from
base, so tests that read `mail.outbox` or expect a task to have run failed
under it. Rather than weaken settings.development, the runner applies the
same overrides to whichever settings module is active for the test run.
"""
from django.test import override_settings
from django.test.runner import DiscoverRunner

TEST_OVERRIDES = {
    'EMAIL_BACKEND': 'django.core.mail.backends.locmem.EmailBackend',
    'CELERY_TASK_ALWAYS_EAGER': True,
    'CELERY_TASK_EAGER_PROPAGATES': True,
}


class HermeticTestRunner(DiscoverRunner):
    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        self._overrides = override_settings(**TEST_OVERRIDES)
        self._overrides.enable()
        # Celery reads Django settings once, when the app first loads its
        # config, so override_settings alone can come too late for it.
        from config.celery import app
        self._celery_before = (app.conf.task_always_eager, app.conf.task_eager_propagates)
        app.conf.task_always_eager = True
        app.conf.task_eager_propagates = True

    def teardown_test_environment(self, **kwargs):
        from config.celery import app
        app.conf.task_always_eager, app.conf.task_eager_propagates = self._celery_before
        self._overrides.disable()
        super().teardown_test_environment(**kwargs)
