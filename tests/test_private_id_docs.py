"""Phase 5 (SEC-04): ID photos live in the private bucket, id_number is never
returned in full, photos are deleted 90 days after review, production refuses
to boot without the private bucket, and the one-off move command is safe."""
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.users.models import IdentityVerification, Organization, OrganizationVerification, User
from apps.users.serializers import IdentityVerificationSerializer
import services.verification_service as verification_service
from utils.helpers import mask_id_number

FULL_NUMBER = 'GM-9876-5432-1098'


def make_user(email='idowner@example.com', **kw):
    return User.objects.create_user(email=email, password='pass', **kw)


def make_verification(user=None, **kw):
    defaults = dict(
        user=user or make_user(), id_type='national_id', id_number=FULL_NUMBER,
        id_photo_front='verifications/u/front_1.jpg', id_photo_back='verifications/u/back_1.jpg',
    )
    defaults.update(kw)
    return IdentityVerification.objects.create(**defaults)


def make_org_verification():
    from apps.organizations.models import OrganizationType
    owner = make_user('orgsubmitter@example.com')
    org_type, _ = OrganizationType.objects.get_or_create(slug='community', defaults={'name': 'Community'})
    org = Organization.objects.create(
        organization_name='Moved Org', organization_type=org_type, phone_2='+220877000001', created_by=owner,
    )
    return OrganizationVerification.objects.create(
        organization=org, submitted_by=owner, registration_number='REG-1',
        registration_document='organization-verifications/o/cert_1.jpg',
        organization_photo='organization-verifications/o/photo_1.jpg',
    )


def run_py(script, **extra_env):
    env = {**os.environ, **extra_env}
    return subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, env=env, cwd=os.getcwd())


# Env that makes settings/base.py build the S3 settings, plus a private bucket.
STORAGE_ENV = {
    'DJANGO_SETTINGS_MODULE': 'settings.testing',
    'SUPABASE_STORAGE_BUCKET': 'media',
    'SUPABASE_STORAGE_ENDPOINT': 'https://example.supabase.co/storage/v1/s3',
    'SUPABASE_STORAGE_ACCESS_KEY_ID': 'AKIATEST',
    'SUPABASE_STORAGE_SECRET_ACCESS_KEY': 'secret',
    'SUPABASE_URL': 'https://example.supabase.co',
    'SUPABASE_VERIFICATION_BUCKET': 'verification-documents',
}


class MaskIdNumberTest(TestCase):
    def test_keeps_only_the_last_four(self):
        self.assertEqual(mask_id_number(FULL_NUMBER), '••••1098')
        self.assertNotIn('9876', mask_id_number(FULL_NUMBER))

    def test_short_or_empty_numbers_are_fully_masked_or_blank(self):
        self.assertEqual(mask_id_number('1234'), '••••')
        self.assertEqual(mask_id_number('12'), '••••')
        self.assertEqual(mask_id_number(''), '')
        self.assertEqual(mask_id_number(None), '')


class IdNumberIsNeverReturnedInFullTest(APITestCase):
    def setUp(self):
        self.user = make_user()
        self.verification = make_verification(self.user)

    def assertMasked(self, payload):
        self.assertNotIn(FULL_NUMBER, str(payload))
        self.assertNotIn('9876-5432', str(payload))
        self.assertIn('••••1098', str(payload))

    def test_serializer(self):
        request = RequestFactory().get('/')
        self.assertMasked(IdentityVerificationSerializer(self.verification, context={'request': request}).data)

    def test_owner_endpoint(self):
        self.client.force_authenticate(self.user)
        resp = self.client.get(reverse('verification-me'))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertMasked(resp.data)

    def test_admin_list_endpoint(self):
        admin = make_user('admin-id@example.com', role='admin')
        self.client.force_authenticate(admin)
        resp = self.client.get(reverse('admin-verification-list'))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertMasked(resp.data)

    @patch('services.image_compression.process_image', side_effect=lambda f, profile: f)
    def test_the_submit_response_does_not_echo_the_number_back(self, _):
        owner = make_user('submitter@example.com')
        self.client.force_authenticate(owner)
        import io
        from PIL import Image
        from django.core.files.uploadedfile import SimpleUploadedFile
        buffer = io.BytesIO()
        Image.new('RGB', (8, 8), 'white').save(buffer, format='PNG')
        resp = self.client.post(reverse('verification-submit'), {
            'id_type': 'passport', 'id_number': FULL_NUMBER,
            'id_photo_front': SimpleUploadedFile('f.png', buffer.getvalue(), content_type='image/png'),
        }, format='multipart')
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        self.assertMasked(resp.data)

    def test_the_full_number_is_still_stored_for_now(self):
        # D7: mask only, no encryption yet -- the column keeps the value.
        self.verification.refresh_from_db()
        self.assertEqual(self.verification.id_number, FULL_NUMBER)


class PrivateStorageWiringTest(TestCase):
    """The field's storage is resolved once at process boot, so these run in a
    subprocess booted with the bucket env var already set (same approach as
    tests/test_verification.py)."""

    SCRIPT = (
        "import django; django.setup()\n"
        "from apps.users.models import IdentityVerification, OrganizationVerification\n"
        "from utils.storage import VerificationDocumentStorage\n"
        "fields = [(IdentityVerification, n) for n in ('id_photo_front', 'id_photo_back')]\n"
        "fields += [(OrganizationVerification, n) for n in ('registration_document', 'organization_photo')]\n"
        "for model, name in fields:\n"
        "    storage = model._meta.get_field(name).storage\n"
        "    assert isinstance(storage, VerificationDocumentStorage), (name, storage)\n"
        "    assert storage.bucket_name == 'verification-documents'\n"
        "    url = storage.url('verifications/u/front_1.jpg')\n"
        "    import re\n"
        "    assert 'X-Amz-Algorithm=AWS4-HMAC-SHA256' in url, url\n"
        "    assert 'X-Amz-Signature=' in url and 'X-Amz-Credential=' in url, url\n"
        "    assert 'X-Amz-Expires=300' in url, url\n"
        "    assert 'AWSAccessKeyId' not in url, url  # SigV2 -- Supabase answers 403\n"
        "    assert '/object/public/' not in url, url\n"
        "print('OK')\n"
    )

    def test_every_verification_file_field_uses_the_private_bucket_with_sigv4_presigned_urls(self):
        result = run_py(self.SCRIPT, **STORAGE_ENV)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('OK', result.stdout)

    def test_without_the_env_var_fields_fall_back_to_default_storage_in_dev_and_test(self):
        field = IdentityVerification._meta.get_field('id_photo_front')
        from utils.storage import VerificationDocumentStorage
        self.assertNotIsInstance(field.storage, VerificationDocumentStorage)


class ProductionRequiresPrivateBucketTest(TestCase):
    ENV = {
        'DJANGO_SETTINGS_MODULE': 'settings.production',
        'SECRET_KEY': 'x' * 50, 'ALLOWED_HOSTS': 'example.com',
        'CORS_ALLOWED_ORIGINS': 'https://example.com',
        'DATABASE_URL': 'sqlite:///tmp-prod-check.sqlite3',
        'REDIS_URL': 'redis://localhost:6379/0',  # production refuses to boot without it
        'CLOUDFLARE_ORIGIN_SECRET': 'p' * 40,  # production refuses to boot without it
        'DEBUG': 'False',
    }

    def load(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith('SUPABASE_')}
        env.update(self.ENV)
        env.update(extra)
        return subprocess.run(
            [sys.executable, '-c', 'import importlib; importlib.import_module("settings.production"); print("LOADED")'],
            capture_output=True, text=True, env=env, cwd=os.getcwd(),
        )

    def test_refuses_to_load_without_the_private_bucket(self):
        result = self.load()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SUPABASE_VERIFICATION_BUCKET', result.stderr)
        self.assertNotIn('LOADED', result.stdout)

    def test_a_blank_value_is_refused_too(self):
        result = self.load(SUPABASE_VERIFICATION_BUCKET='   ')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SUPABASE_VERIFICATION_BUCKET', result.stderr)

    def test_loads_when_the_bucket_is_set(self):
        result = self.load(SUPABASE_VERIFICATION_BUCKET='verification-documents')
        self.assertEqual(result.returncode, 0, result.stderr[-600:])
        self.assertIn('LOADED', result.stdout)


class IdPhotoRetentionTest(TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.storage = FileSystemStorage(location=self.tmp)
        for field in ('id_photo_front', 'id_photo_back'):
            patcher = patch.object(IdentityVerification._meta.get_field(field), 'storage', self.storage)
            patcher.start()
            self.addCleanup(patcher.stop)

    def reviewed(self, days_ago, status_value='approved', email=None):
        user = make_user(email or f'ret{User.objects.count()}@example.com')
        verification = make_verification(user, id_photo_front='', id_photo_back='')
        verification.id_photo_front.save('front.jpg', ContentFile(b'front'), save=False)
        verification.id_photo_back.save('back.jpg', ContentFile(b'back'), save=False)
        verification.status = status_value
        verification.reviewed_at = timezone.now() - timedelta(days=days_ago) if days_ago is not None else None
        verification.save()
        return verification

    def files_exist(self, verification):
        return self.storage.exists(verification.id_photo_front.name) if verification.id_photo_front else False

    def test_photos_are_deleted_ninety_days_after_review(self):
        old = self.reviewed(91)
        front, back = old.id_photo_front.name, old.id_photo_back.name
        counts = verification_service.purge_reviewed_id_photos()
        self.assertEqual(counts, {'purged': 1, 'failed': 0})
        old.refresh_from_db()
        self.assertFalse(old.id_photo_front)
        self.assertFalse(old.id_photo_back)
        self.assertFalse(self.storage.exists(front))
        self.assertFalse(self.storage.exists(back))

    def test_rejected_requests_are_purged_the_same_way(self):
        rejected = self.reviewed(100, status_value='rejected')
        verification_service.purge_reviewed_id_photos()
        rejected.refresh_from_db()
        self.assertFalse(rejected.id_photo_front)

    def test_the_row_status_and_masked_number_survive(self):
        old = self.reviewed(120)
        verification_service.purge_reviewed_id_photos()
        old.refresh_from_db()
        self.assertEqual(old.status, 'approved')
        self.assertEqual(old.id_number, FULL_NUMBER)
        self.assertTrue(old.user.verification_requests.exists())

    def test_recently_reviewed_requests_keep_their_photos(self):
        recent = self.reviewed(89)
        verification_service.purge_reviewed_id_photos()
        recent.refresh_from_db()
        self.assertTrue(self.files_exist(recent))

    def test_pending_requests_are_never_purged_however_old(self):
        pending = self.reviewed(None, status_value='pending')
        IdentityVerification.objects.filter(pk=pending.pk).update(created_at=timezone.now() - timedelta(days=400))
        verification_service.purge_reviewed_id_photos()
        pending.refresh_from_db()
        self.assertTrue(self.files_exist(pending))

    def test_running_twice_is_harmless(self):
        self.reviewed(91)
        verification_service.purge_reviewed_id_photos()
        self.assertEqual(verification_service.purge_reviewed_id_photos(), {'purged': 0, 'failed': 0})

    def test_a_failed_delete_keeps_the_row_for_the_next_run(self):
        old = self.reviewed(91)
        with patch.object(FileSystemStorage, 'delete', side_effect=OSError('boom')):
            counts = verification_service.purge_reviewed_id_photos()
        self.assertEqual(counts, {'purged': 0, 'failed': 1})
        old.refresh_from_db()
        self.assertTrue(old.id_photo_front)
        self.assertEqual(verification_service.purge_reviewed_id_photos()['purged'], 1)

    @override_settings(ID_PHOTO_RETENTION_DAYS=30)
    def test_the_period_is_configurable(self):
        thirty_one = self.reviewed(31)
        verification_service.purge_reviewed_id_photos()
        thirty_one.refresh_from_db()
        self.assertFalse(thirty_one.id_photo_front)

    def test_the_default_period_is_ninety_days(self):
        from django.conf import settings
        self.assertEqual(settings.ID_PHOTO_RETENTION_DAYS, 90)

    def test_the_celery_task_runs_the_purge_and_is_scheduled_daily(self):
        self.reviewed(91)
        from apps.users.tasks import purge_reviewed_id_photos_task
        self.assertEqual(purge_reviewed_id_photos_task.apply().get()['purged'], 1)
        from config.celery import app
        entry = app.conf.beat_schedule['purge-reviewed-id-photos']
        self.assertEqual(entry['task'], 'apps.users.tasks.purge_reviewed_id_photos_task')
        self.assertEqual(entry['schedule'].hour, {3})


class MoveIdentityDocumentsPrivateTest(TestCase):
    def setUp(self):
        self.public_dir, self.private_dir = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.public_dir, ignore_errors=True)
        self.addCleanup(shutil.rmtree, self.private_dir, ignore_errors=True)

        class PublicStorage(FileSystemStorage):
            pass

        class PrivateStorage(FileSystemStorage):
            pass

        self.public = PublicStorage(location=self.public_dir)
        self.private = PrivateStorage(location=self.private_dir)
        for target, value in (('get_source_storage', self.public), ('get_private_storage', self.private)):
            patcher = patch(f'apps.users.management.commands.move_identity_documents_private.{target}', return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.public.save('verifications/u/front_1.jpg', ContentFile(b'FRONT-BYTES'))
        self.public.save('verifications/u/back_1.jpg', ContentFile(b'BACK-BYTES'))
        make_verification()
        self.public.save('organization-verifications/o/cert_1.jpg', ContentFile(b'CERT-BYTES'))
        self.public.save('organization-verifications/o/photo_1.jpg', ContentFile(b'ORGPHOTO-BYTES'))
        make_org_verification()

    def run_cmd(self, *args):
        out, err = StringIO(), StringIO()
        call_command('move_identity_documents_private', *args, stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def test_dry_run_counts_and_writes_nothing(self):
        out, _ = self.run_cmd('--dry-run')
        self.assertIn('photo objects referenced ......... 4', out)
        self.assertIn('still in the public bucket ....... 4', out)
        self.assertIn('Nothing was written.', out)
        self.assertFalse(self.private.exists('verifications/u/front_1.jpg'))
        self.assertTrue(self.public.exists('verifications/u/front_1.jpg'))

    def test_default_run_copies_and_verifies_but_keeps_the_public_copies(self):
        out, _ = self.run_cmd()
        self.assertIn('copied this run .................. 4', out)
        self.assertIn('public copies deleted ............ 0', out)
        for name, data in (('verifications/u/front_1.jpg', b'FRONT-BYTES'), ('verifications/u/back_1.jpg', b'BACK-BYTES')):
            with self.private.open(name, 'rb') as f:
                self.assertEqual(f.read(), data)
            self.assertTrue(self.public.exists(name))

    def test_delete_public_removes_originals_only_after_a_verified_copy(self):
        out, _ = self.run_cmd('--delete-public')
        self.assertIn('public copies deleted ............ 4', out)
        self.assertFalse(self.public.exists('verifications/u/front_1.jpg'))
        self.assertTrue(self.private.exists('verifications/u/front_1.jpg'))

    def test_organization_verification_files_move_too(self):
        out, _ = self.run_cmd('--delete-public')
        for name, data in (
            ('organization-verifications/o/cert_1.jpg', b'CERT-BYTES'),
            ('organization-verifications/o/photo_1.jpg', b'ORGPHOTO-BYTES'),
        ):
            with self.private.open(name, 'rb') as f:
                self.assertEqual(f.read(), data)
            self.assertFalse(self.public.exists(name))

    def test_organization_files_are_copied_but_kept_without_delete_public(self):
        self.run_cmd()
        self.assertTrue(self.private.exists('organization-verifications/o/cert_1.jpg'))
        self.assertTrue(self.public.exists('organization-verifications/o/cert_1.jpg'))

    def test_dry_run_counts_organization_files_and_writes_nothing(self):
        out, _ = self.run_cmd('--dry-run')
        self.assertIn('photo objects referenced ......... 4', out)
        self.assertFalse(self.private.exists('organization-verifications/o/cert_1.jpg'))

    def test_a_corrupt_organization_copy_keeps_its_public_original(self):
        real_open = self.private.open

        def corrupt(name, mode='rb'):
            handle = real_open(name, mode)
            if name.startswith('organization-verifications/'):
                handle.read = lambda *a, **k: b'CORRUPTED'
            return handle

        with patch.object(type(self.private), 'open', side_effect=lambda name, mode='rb': corrupt(name, mode)):
            with self.assertRaises(CommandError):
                self.run_cmd('--delete-public')
        self.assertTrue(self.public.exists('organization-verifications/o/cert_1.jpg'))

    def test_a_failed_verification_keeps_the_public_copy_and_fails_the_command(self):
        real_open = self.private.open

        def corrupt(name, mode='rb'):
            handle = real_open(name, mode)
            handle.read = lambda *a, **k: b'CORRUPTED'
            return handle

        with patch.object(type(self.private), 'open', side_effect=lambda name, mode='rb': corrupt(name, mode)):
            with self.assertRaises(CommandError):
                self.run_cmd('--delete-public')
        self.assertTrue(self.public.exists('verifications/u/front_1.jpg'))

    def test_a_second_run_is_idempotent(self):
        self.run_cmd()
        out, _ = self.run_cmd()
        self.assertIn('copied this run .................. 0', out)
        self.assertIn('already only in private .......... 4', out)
        self.assertTrue(self.private.exists('verifications/u/front_1.jpg'))

    def test_delete_public_after_a_plain_copy_run_finishes_the_job(self):
        self.run_cmd()
        out, _ = self.run_cmd('--delete-public')
        self.assertIn('public copies deleted ............ 4', out)
        self.assertFalse(self.public.exists('verifications/u/back_1.jpg'))

    def test_dry_run_and_delete_public_cannot_be_combined(self):
        with self.assertRaises(CommandError):
            self.run_cmd('--dry-run', '--delete-public')
        self.assertTrue(self.public.exists('verifications/u/front_1.jpg'))

    def test_missing_objects_are_reported_not_fatal(self):
        self.public.delete('verifications/u/back_1.jpg')
        out, err = self.run_cmd()
        self.assertIn('missing everywhere ............... 1', out)
        self.assertIn('back_1.jpg', err)

    def test_it_refuses_without_a_private_bucket(self):
        with patch('apps.users.management.commands.move_identity_documents_private.get_private_storage', return_value=None):
            with self.assertRaises(CommandError):
                self.run_cmd()
