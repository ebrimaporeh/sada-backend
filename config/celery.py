import os
from celery import Celery
from celery.schedules import crontab

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'settings.production')

app = Celery('sada')
app.config_from_object('django.conf:settings', namespace='CELERY')
# autodiscover_tasks() with no args only scans INSTALLED_APPS for tasks.py -
# `emails` and `sms` hold tasks.py but aren't (and don't need to be)
# registered Django apps, so they have to be named explicitly here too.
app.autodiscover_tasks()
app.autodiscover_tasks(packages=['emails', 'sms'])

# Reconciliation safety net for donations/payouts stuck PENDING/PROCESSING
# because a gateway webhook was missed or delayed - requires a
# `celery -A config beat` process running alongside the worker.
app.conf.beat_schedule = {
    'sweep-pending-donations': {
        'task': 'apps.donations.tasks.sweep_pending_donations_task',
        'schedule': crontab(minute='*/5'),
    },
    'sweep-processing-payouts': {
        'task': 'apps.payments.tasks.sweep_processing_payouts_task',
        'schedule': crontab(minute='*/5'),
    },
    'sweep-stuck-webhook-events': {
        'task': 'apps.payments.tasks.sweep_stuck_webhook_events_task',
        'schedule': crontab(minute='*/5'),
    },
    # Campaign lifecycle: closes out fully-funded campaigns and expires ones
    # past their deadline (see apps/campaigns/tasks.py) - hourly rather than
    # every 5 minutes since deadline is day-granularity, not gateway-webhook
    # latency, and goal-reached campaigns already notify their owner in real
    # time from the donation that funded them.
    # Retention: deletes ID photos ID_PHOTO_RETENTION_DAYS after review.
    'purge-reviewed-id-photos': {
        'task': 'apps.users.tasks.purge_reviewed_id_photos_task',
        'schedule': crontab(hour=3, minute=15),
    },
    'sweep-campaign-lifecycle': {
        'task': 'apps.campaigns.tasks.sweep_campaign_lifecycle_task',
        'schedule': crontab(minute=0),
    },
}
