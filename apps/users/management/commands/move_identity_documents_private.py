"""Moves existing verification files from the public media bucket to the private
verification bucket (SEC-04): identity-verification ID photos (front/back) AND
organization-verification documents (registration document, organization photo).

New uploads already go to the private bucket (these fields use
get_verification_storage()). Files uploaded while SUPABASE_VERIFICATION_BUCKET was
unset still sit in the public bucket under permanent URLs. This copies each one to
the private bucket under the same key and VERIFIES the copy (size + SHA-256) before
anything else happens.

  --dry-run        only count: how many objects, where they are, nothing written.
  (default)        copy + verify; public copies are left untouched.
  --delete-public  after a copy verifies, delete its public original. Irreversible,
                   so run the plain copy first and check the report.

Re-running is safe: an object already present and identical in the private bucket
is counted as already moved, not copied again.
"""
import hashlib

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError

from apps.users.models import IdentityVerification, OrganizationVerification
from utils.storage import VerificationDocumentStorage, get_verification_storage


# (model, file fields) whose objects belong in the private bucket.
VERIFICATION_FILE_FIELDS = (
    (IdentityVerification, ('id_photo_front', 'id_photo_back')),
    (OrganizationVerification, ('registration_document', 'organization_photo')),
)


def get_source_storage():
    """The public media bucket (Django's default storage)."""
    return default_storage


def get_private_storage():
    """The private bucket, or None when it isn't configured (the callable
    falls back to default storage, which is not a valid move target)."""
    storage = get_verification_storage()
    return storage if isinstance(storage, VerificationDocumentStorage) else None


def _read(storage, name):
    with storage.open(name, 'rb') as handle:
        return handle.read()


def _digest(data):
    return hashlib.sha256(data).hexdigest()


class Command(BaseCommand):
    help = 'Copy identity- and organization-verification files from the public bucket to the private one (verify; optionally delete the public copies).'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Count objects only; write nothing.')
        parser.add_argument('--delete-public', action='store_true', help='Delete each public original once its private copy is verified.')

    def handle(self, *args, **options):
        dry_run, delete_public = options['dry_run'], options['delete_public']
        if dry_run and delete_public:
            raise CommandError('--dry-run and --delete-public cannot be combined.')

        source, private = get_source_storage(), get_private_storage()
        if private is None:
            raise CommandError('SUPABASE_VERIFICATION_BUCKET is not set -- there is no private bucket to move into.')
        if type(source) is type(private):
            raise CommandError('The default storage is already the private storage; nothing to move.')

        names = []
        for model, fields in VERIFICATION_FILE_FIELDS:
            for obj in model.objects.all().iterator():
                for field in fields:
                    name = getattr(obj, field).name
                    if name:
                        names.append(name)

        stats = dict(total=len(names), in_public=0, already_private=0, copied=0, verified_deleted=0, missing=0, failed=0)
        for name in names:
            in_public = source.exists(name)
            in_private = private.exists(name)
            stats['in_public'] += in_public
            if not in_public and not in_private:
                stats['missing'] += 1
                self.stderr.write(f'MISSING everywhere: {name}')
                continue
            if dry_run:
                stats['already_private'] += (not in_public and in_private)
                continue

            if in_public:
                original = _read(source, name)
                if not (in_private and _digest(_read(private, name)) == _digest(original)):
                    private.save(name, ContentFile(original))
                    stats['copied'] += 1
                else:
                    stats['already_private'] += 1
                try:
                    copy = _read(private, name)
                except Exception:
                    copy = None
                if copy is None or len(copy) != len(original) or _digest(copy) != _digest(original):
                    stats['failed'] += 1
                    self.stderr.write(f'VERIFY FAILED (public copy kept): {name}')
                    continue
                if delete_public:
                    source.delete(name)
                    stats['verified_deleted'] += 1
            else:
                stats['already_private'] += 1

        self.stdout.write(self.style.MIGRATE_HEADING('DRY RUN' if dry_run else 'RESULT'))
        self.stdout.write(f"  photo objects referenced ......... {stats['total']}")
        self.stdout.write(f"  still in the public bucket ....... {stats['in_public']}")
        self.stdout.write(f"  already only in private .......... {stats['already_private']}")
        if not dry_run:
            self.stdout.write(f"  copied this run .................. {stats['copied']}")
            self.stdout.write(f"  public copies deleted ............ {stats['verified_deleted']}")
        self.stdout.write(f"  missing everywhere ............... {stats['missing']}")
        if not dry_run:
            self.stdout.write(f"  verification failures ............ {stats['failed']}")
        if dry_run:
            self.stdout.write('Nothing was written.')
        elif not delete_public and stats['in_public']:
            self.stdout.write('Public copies were kept. Re-run with --delete-public once this looks right.')
        if stats['failed']:
            raise CommandError(f"{stats['failed']} object(s) failed verification; their public copies were not deleted.")
