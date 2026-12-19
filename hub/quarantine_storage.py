"""Opt-in private intake for individual files and comparison pairs. No global registration."""

import hashlib
import os
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.files.uploadhandler import FileUploadHandler
from django.db import DatabaseError, connection, transaction
from django.db.models import Count, Q, Sum
from django.http.multipartparser import MultiPartParserError
from django.utils import timezone

from accounts import recovery

from .models import QuarantinedUpload
from .quarantine import Purpose, Receipt, State


class UploadRejected(ValueError):
    """The submission is not eligible for this intake."""


class IntakeUnavailable(Exception):
    """Never fall back to normal media storage."""

    def __init__(self):
        super().__init__('Upload unavailable. Please try again later.')


_IMAGE_SUFFIXES = {'.jpg', '.jpeg', '.png', '.webp'}


def _file_policy(purpose):
    if purpose is Purpose.BACKUP_UPLOAD:
        return {'.json'}, recovery.max_bytes()
    if purpose is Purpose.SQR_IMPORT:
        return {'.xlsx'}, 10 * 1024 * 1024
    if purpose is Purpose.PROFILE_PHOTO or purpose is Purpose.CHANGELOG_IMAGE:
        return _IMAGE_SUFFIXES, 5 * 1024 * 1024
    raise UploadRejected


def _matches_prefix(suffix, prefix):
    # Admission hints only. Never invoke an image, archive or JSON parser here.
    if suffix == '.json':
        return prefix.removeprefix(b'\xef\xbb\xbf').lstrip(b' \t\n\r').startswith(b'{')
    if suffix == '.xlsx':
        return prefix.startswith(b'PK\x03\x04')
    if suffix == '.png':
        return prefix.startswith(b'\x89PNG\r\n\x1a\n')
    if suffix == '.webp':
        return prefix.startswith(b'RIFF') and prefix[8:12] == b'WEBP'
    return suffix in {'.jpg', '.jpeg'} and prefix.startswith(b'\xff\xd8\xff')


def _private_root(purpose):
    excluded = [Path(path).resolve() for path in (
        settings.BASE_DIR, settings.MEDIA_ROOT, settings.STATIC_ROOT, *settings.STATICFILES_DIRS,
    ) if path]
    roots = []
    for value in (settings.QUARANTINE_ROOT, settings.QUARANTINE_RECOVERY_ROOT):
        root = Path(value)
        if not root.is_absolute() or not root.is_dir() or root.resolve(strict=True) != root:
            raise IntakeUnavailable
        if os.name == 'posix' and root.stat().st_mode & 0o077:
            raise IntakeUnavailable
        if any(root.is_relative_to(path) or path.is_relative_to(root) for path in excluded + roots):
            raise IntakeUnavailable
        roots.append(root)
    return roots[1] if purpose is Purpose.BACKUP_UPLOAD else roots[0]


def _storage_id(info):
    if not info.st_ino:
        raise IntakeUnavailable
    return f'{info.st_dev:x}:{info.st_ino:x}'


def _reserve(owner_id, purpose, target_id, target_revision, limit):
    root_id = _storage_id(_private_root(purpose).stat())
    # Serialize admission, not network or file I/O. Interrupted reservations
    # continue counting against capacity until explicitly reconciled.
    with transaction.atomic(durable=True):
        if connection.vendor == 'postgresql':
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_xact_lock(%s, %s)', [5460307, 1])
        usage = QuarantinedUpload.objects.filter(removed_at__isnull=True).aggregate(
            files=Count('pk'), owned=Count('pk', filter=Q(owner_id=owner_id)), used=Sum('size_bytes', default=0),
        )
        available = settings.QUARANTINE_MAX_BYTES - usage['used']
        if (usage['files'] >= settings.QUARANTINE_MAX_FILES
                or usage['owned'] >= settings.QUARANTINE_MAX_PER_OWNER or available <= 0):
            raise IntakeUnavailable
        now = timezone.now()
        return QuarantinedUpload.objects.create(
            owner_id=owner_id, purpose=purpose, target_id=target_id, target_revision=target_revision,
            size_bytes=min(available, limit), created_at=now, storage_identity=root_id,
            expires_at=now + timedelta(hours=settings.QUARANTINE_EXPIRY_HOURS),
        )


class _PrivateHandler(FileUploadHandler):
    def __init__(self, request, field_name, row, root, suffixes, limit):
        super().__init__(request)
        self.field_name = field_name
        self.row = row
        self.path = root / f'{row.pk.hex}-{row.version.hex}'
        self.suffixes = suffixes
        self.limit = limit
        self.stream = None
        self.identity = None
        self.prefix = bytearray()
        self.digest = hashlib.sha256()
        self.size = 0
        self.complete = False

    def new_file(self, field_name, file_name, content_type, content_length, charset=None, content_type_extra=None):
        self.suffix = Path(file_name).suffix.lower()
        if self.stream is not None or field_name != self.field_name or self.suffix not in self.suffixes:
            raise UploadRejected
        # Serialize creation with expiry. Record ownership before streaming any bytes.
        with transaction.atomic(durable=True):
            row = QuarantinedUpload.objects.select_for_update().get(pk=self.row.pk)
            if (row.state != row.RECEIVING or row.version != self.row.version or row.expires_at <= timezone.now()
                    or row.storage_identity != _storage_id(self.path.parent.stat())):
                raise IntakeUnavailable
            self.stream = open(self.path, 'xb', opener=lambda path, flags: os.open(path, flags, 0o600))
            self.identity = os.fstat(self.stream.fileno())
            row.storage_identity += '/' + _storage_id(self.identity)
            row.save(update_fields=['storage_identity'])

    def receive_data_chunk(self, raw_data, start):
        if start != self.size or self.size + len(raw_data) > self.limit:
            raise UploadRejected
        if self.size + len(raw_data) > self.row.size_bytes:
            raise IntakeUnavailable
        self.prefix.extend(raw_data[:512 - len(self.prefix)])
        self.stream.write(raw_data)
        self.digest.update(raw_data)
        self.size += len(raw_data)
        return None

    def file_complete(self, file_size):
        if self.size != file_size or not _matches_prefix(self.suffix, self.prefix):
            raise UploadRejected
        self.stream.flush()
        os.fsync(self.stream.fileno())
        self.stream.close()
        if os.name == 'posix':
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        self.complete = True
        return None  # Keep request.FILES empty, even after successful admission.

    def upload_interrupted(self):
        raise UploadRejected

    def _check_file(self):
        if self.path.parent.resolve(strict=True) != self.path.parent:
            raise IntakeUnavailable
        current = self.path.lstat()
        if not os.path.samestat(self.identity, current):
            raise IntakeUnavailable
        return current

    def register(self, on_register=None):
        with transaction.atomic(durable=True):
            receipt = self.register_locked()
            if on_register is not None:
                on_register(receipt)
            return receipt

    def register_locked(self, *, source=None):
        if not self.complete:
            raise UploadRejected
        row = QuarantinedUpload.objects.select_for_update().get(pk=self.row.pk)
        if row.state != row.RECEIVING or row.version != self.row.version or row.expires_at <= timezone.now():
            raise IntakeUnavailable
        if self._check_file().st_size != self.size:
            raise IntakeUnavailable
        if source is not None:
            row.source = source
            row.expires_at = source.expires_at
        row.size_bytes = self.size
        row.sha256 = self.digest.hexdigest()
        row.state = State.PENDING
        row.save(update_fields=['source', 'expires_at', 'size_bytes', 'sha256', 'state'])
        return row.receipt()

    def discard(self):
        if self.stream is not None:
            self.stream.close()
        # A commit error can have an unknown outcome. Never delete registered
        # content, or release its reservation if ownership cannot be established.
        with transaction.atomic(durable=True):
            row = QuarantinedUpload.objects.select_for_update().filter(
                pk=self.row.pk, version=self.row.version, state=QuarantinedUpload.RECEIVING,
            ).first()
            if row is not None:
                if self.identity is not None:
                    self._check_file()
                    self.path.unlink()
                row.delete()


_PAIR_FIELDS = (('before_image', 'before'), ('after_image', 'after'))


class _PairHandler(FileUploadHandler):
    """Route a two-file multipart PUT to one private handler per comparison side."""

    def __init__(self, request, writers):
        super().__init__(request)
        self.writers = writers
        self.current = None

    def new_file(self, field_name, file_name, content_type, content_length, charset=None, content_type_extra=None):
        writer = self.writers.get(field_name)
        if writer is None or self.current is not None or writer.stream is not None:
            raise UploadRejected
        writer.new_file(field_name, file_name, content_type, content_length, charset, content_type_extra)
        self.current = writer

    def receive_data_chunk(self, raw_data, start):
        if self.current is None:
            raise UploadRejected
        return self.current.receive_data_chunk(raw_data, start)

    def file_complete(self, file_size):
        writer, self.current = self.current, None
        if writer is None:
            raise UploadRejected
        return writer.file_complete(file_size)

    def upload_interrupted(self):
        raise UploadRejected


@contextmanager
def _stage_image(receipt: Receipt, data: bytes):
    """Reserve and sync a private output before locking and linking its original."""
    if receipt.purpose not in (Purpose.PROFILE_PHOTO, Purpose.CHANGELOG_IMAGE):
        raise UploadRejected
    suffixes, limit = _file_policy(receipt.purpose)
    suffix = next((s for s in suffixes if _matches_prefix(s, data[:512])), None)
    if not suffix or len(data) > limit:
        raise UploadRejected
    root = _private_root(receipt.purpose)
    row = _reserve(receipt.owner_id, receipt.purpose, receipt.target_id, receipt.target_revision, len(data))
    writer = _PrivateHandler(None, 'output', row, root, suffixes, limit)
    try:
        writer.new_file('output', 'output' + suffix, None, len(data))
        writer.receive_data_chunk(data, 0)
        writer.file_complete(len(data))
        yield writer
    finally:
        # Also handles a lost race. A committed registration is never discarded.
        writer.discard()


def accept_upload(request, *, field_name, purpose, target_id, target_revision, authorize,
                  file_only_put=False, on_register=None) -> Receipt:
    """Use before multipart parsing, with a trusted operation-specific permission check.

    The caller supplies server-derived target identifiers, never a client verdict.
    A file-only PUT uses header CSRF validation before reading the multipart body.
    on_register may bind the receipt to a target in the same database transaction.
    """
    if not transaction.get_autocommit():
        raise IntakeUnavailable
    method = 'PUT' if file_only_put else 'POST'
    if (request.method != method or request.content_type != 'multipart/form-data'
            or request._read_started or hasattr(request, '_files')):
        raise UploadRejected
    if not all(isinstance(s, str) and s.strip() and len(s) <= 128 for s in (target_id, target_revision)):
        raise UploadRejected
    suffixes, limit = _file_policy(purpose)
    owner = request.user

    def check_permission():
        if (not owner.is_authenticated or not owner.is_active or not owner.pk
                or authorize(owner, purpose, target_id, target_revision) is not True):
            raise PermissionDenied

    try:
        check_permission()
        root = _private_root(purpose)
        length = request.META.get('CONTENT_LENGTH', '')
        if (not isinstance(length, str) or len(length) > 20 or not length.isdecimal()
                or not 0 < int(length) <= limit + 64 * 1024):
            raise UploadRejected
        row = _reserve(owner.pk, purpose, target_id, target_revision, limit)
        handler = _PrivateHandler(request, field_name, row, root, suffixes, limit)
        try:
            request.upload_handlers = [handler]
            if file_only_put:
                fields, files = request.parse_file_upload(request.META, request)
                if fields or files:
                    raise UploadRejected
            elif request.FILES:
                raise UploadRejected
            if not handler.complete:
                raise UploadRejected
            check_permission()
            return handler.register(on_register)
        except BaseException:
            handler.discard()
            raise
        finally:
            handler.prefix.clear()
    except MultiPartParserError:
        raise UploadRejected from None
    except (DatabaseError, OSError, QuarantinedUpload.DoesNotExist):
        raise IntakeUnavailable from None


def accept_comparison_pair(request, *, target_id, target_revision, authorize, on_register):
    """Stage both changelog comparison images, then register or release them together.

    Reservations use '<target_id>:before' and '<target_id>:after' so each side keeps
    its own receipt and private path. The caller supplies the base target identifier
    and a trusted permission check; no image is decoded or written to normal storage.
    """
    if not transaction.get_autocommit():
        raise IntakeUnavailable
    if (request.method != 'PUT' or request.content_type != 'multipart/form-data'
            or request._read_started or hasattr(request, '_files')):
        raise UploadRejected
    if not all(isinstance(s, str) and s.strip() for s in (target_id, target_revision)):
        raise UploadRejected
    scoped = {field: f'{target_id}:{suffix}' for field, suffix in _PAIR_FIELDS}
    if not all(len(s) <= 128 for s in (*scoped.values(), target_revision)):
        raise UploadRejected
    suffixes, limit = _file_policy(Purpose.CHANGELOG_IMAGE)
    owner = request.user

    def check_permission():
        if (not owner.is_authenticated or not owner.is_active or not owner.pk
                or authorize(owner, Purpose.CHANGELOG_IMAGE, target_id, target_revision) is not True):
            raise PermissionDenied

    writers = {}
    try:
        check_permission()
        root = _private_root(Purpose.CHANGELOG_IMAGE)
        length = request.META.get('CONTENT_LENGTH', '')
        if (not isinstance(length, str) or len(length) > 20 or not length.isdecimal()
                or not 0 < int(length) <= 2 * limit + 64 * 1024):
            raise UploadRejected
        with ExitStack() as rollback:
            for field_name, target in scoped.items():
                row = _reserve(owner.pk, Purpose.CHANGELOG_IMAGE, target, target_revision, limit)
                writers[field_name] = _PrivateHandler(request, field_name, row, root, suffixes, limit)
                rollback.callback(writers[field_name].discard)
            request.upload_handlers = [_PairHandler(request, writers)]
            fields, files = request.parse_file_upload(request.META, request)
            overhead = int(length) - sum(writer.size for writer in writers.values())
            if fields or files or not 0 < overhead <= 64 * 1024:
                raise UploadRejected
            check_permission()
            with transaction.atomic(durable=True):
                before = writers['before_image'].register_locked()
                after = writers['after_image'].register_locked()
                on_register(before, after)
            rollback.pop_all()
            return before, after
    except MultiPartParserError:
        raise UploadRejected from None
    except (DatabaseError, OSError, QuarantinedUpload.DoesNotExist):
        raise IntakeUnavailable from None
    finally:
        for writer in writers.values():
            writer.prefix.clear()
