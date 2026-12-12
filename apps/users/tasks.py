import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task
def purge_reviewed_id_photos_task():
    """Daily (see config/celery.py): enforce the ID-photo retention period."""
    from services import verification_service
    counts = verification_service.purge_reviewed_id_photos()
    if counts['purged'] or counts['failed']:
        logger.info('ID photo retention: %s', counts)
    return counts
