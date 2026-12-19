"""Private comparison replacements for saved changelog slots. No live routes."""

import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods
from PIL import Image

from accounts.models import User

from .changelog_forms import ScreenshotField
from .mixins import user_has_role
from .models import Changelog, QuarantinedUpload, changelog_image_upload_to
from .quarantine import Purpose, State, Verdict
from .quarantine_storage import IntakeUnavailable, UploadRejected, accept_comparison_pair
from .quarantine_worker import Worker, _Work
from .release_changelog import MAX_COMPARISONS, SHA_RE, missing_comparisons

_ACTIVE = (State.PENDING, State.CLEARED_FOR_VALIDATION, State.READY)
_TARGET = re.compile(r'([1-9][0-9]{0,18}):(?:release|([0-9]{1,9}):([0-9]{1,2}))')


def _eligible(actor):
    return bool(actor and user_has_role(actor, {User.Roles.ADMIN}) and actor.is_active and not actor.must_change_password)


def _members(base):
    return f'{base}:before', f'{base}:after'


@dataclass
class _Slot:
    entry: Changelog
    item: dict | None
    pair: dict

    def fingerprint(self):
        # Changes elsewhere on the page must not invalidate a different pending pair.
        entry, item = self.entry, self.item or {}
        binding = [entry.pk, entry.created_at.isoformat(), entry.release_sha, entry.previous_version,
                   entry.new_version, entry.is_published, entry.publish_when_ready, entry.requires_all_evidence,
                   item.get('sha'), item.get('parent_sha'), item.get('title'), self.pair]
        return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()

    def matches(self, revision):
        return bool(re.fullmatch(r'[0-9a-f]{32}:[0-9a-f]{64}', revision) and revision[33:] == self.fingerprint())

    def replace(self, images):
        entry = self.entry
        fields = ['updated_at']
        if self.item is None:
            entry.before_image, entry.after_image = images
            fields.extend(['before_image', 'after_image'])
        else:
            self.pair.update(before_image=images[0], after_image=images[1],
                             capture_note='Screenshots supplied manually for the declared revisions.')
            candidate = {key: value for key, value in self.item.items() if key != 'capture_error'}
            if not missing_comparisons([candidate], require_all=entry.requires_all_evidence):
                self.item.pop('capture_error', None)
            fields.append('changes')
            if entry.publish_when_ready and entry.requires_all_evidence and not entry.missing_comparisons:
                entry.is_published = True
                fields.append('is_published')
        entry.clean()
        entry.save(update_fields=fields)


def _slot(base, *, lock=False):
    match = _TARGET.fullmatch(base)
    if not match or int(match[1]) > 2**63 - 1:
        return None
    entries = Changelog.objects.order_by()
    if lock:
        entries = entries.select_for_update()
    entry = entries.filter(pk=int(match[1])).first()
    if not entry:
        return None
    item = None
    if match[2] is None:
        pair = dict(title=entry.title, before_text=entry.before_text, after_text=entry.after_text,
                    before_image=entry.before_image.name, after_image=entry.after_image.name)
    else:
        index, position = int(match[2]), int(match[3])
        commits = entry.changes.get('commits') if isinstance(entry.changes, dict) else None
        if not isinstance(commits, list) or index >= len(commits):
            return None
        item = commits[index]
        pairs = item.get('comparisons') if isinstance(item, dict) else None
        if not isinstance(pairs, list) or position >= min(len(pairs), MAX_COMPARISONS):
            return None
        pair = pairs[position]
        if not isinstance(pair, dict):
            return None
        if entry.requires_all_evidence:
            for field, key in (('before_revision', 'parent_sha'), ('after_revision', 'sha')):
                sha = item.get(key)
                if not isinstance(sha, str) or not SHA_RE.fullmatch(sha) or pair.get(field) != sha:
                    return None
    if not all(isinstance(pair.get(k), str) and pair[k].strip() for k in ('title', 'before_text', 'after_text')):
        return None
    return _Slot(entry, item, pair)


def _register(before, after):
    base = before.target_id.rsplit(':', 1)[0]
    prior = QuarantinedUpload.objects.filter(
        purpose=Purpose.CHANGELOG_IMAGE, target_id__in=_members(base), state__in=_ACTIVE,
    ).exclude(pk__in=[before.content.submission_id, after.content.submission_id])
    # Workers also lock ledger rows in UUID order, then the editor and release.
    locked = list(prior.select_for_update().order_by('pk').values_list('pk', flat=True))
    actor = User.objects.select_for_update().filter(pk=before.owner_id).first()
    if not _eligible(actor):
        raise PermissionDenied
    slot = _slot(base, lock=True)
    if not slot or not slot.matches(before.target_revision) or prior.exclude(pk__in=locked).exists():
        raise IntakeUnavailable
    prior.filter(pk__in=locked).update(state=State.CANCELLED)


@never_cache
@require_http_methods(['PUT'])
@csrf_protect
def comparison_request(request, pk, commit_index=None, pair_index=None):
    if not _eligible(request.user):
        raise PermissionDenied
    base = f'{pk}:release' if commit_index is None else f'{pk}:{commit_index}:{pair_index}'
    try:
        slot = _slot(base)
        if not slot:
            raise UploadRejected
        revision = f'{uuid4().hex}:{slot.fingerprint()}'
        before, after = accept_comparison_pair(
            request, target_id=base, target_revision=revision,
            authorize=lambda actor, purpose, target, token: _eligible(actor) and purpose == Purpose.CHANGELOG_IMAGE
            and target == base and token == revision, on_register=_register,
        )
    except UploadRejected:
        return JsonResponse({'error': 'Save both descriptions and submit two valid screenshots.'}, status=400)
    except (DatabaseError, IntakeUnavailable):
        return JsonResponse({'error': 'Comparison unavailable. Refresh and try again.'}, status=503)
    return JsonResponse({'before_id': before.content.submission_id, 'after_id': after.content.submission_id,
                         'status': State.PENDING}, status=202)


def _image(data):
    if data.startswith(b'\x89PNG'):
        return SimpleUploadedFile('screenshot.png', data, 'image/png')
    if data.startswith(b'RIFF'):
        return SimpleUploadedFile('screenshot.webp', data, 'image/webp')
    return SimpleUploadedFile('screenshot.jpg', data, 'image/jpeg')


def _valid_screenshot(data):
    try:
        upload = _image(data)
        ScreenshotField().clean(upload)
        # ImageField verifies headers but does not necessarily decode the pixels.
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > 16_000_000 or getattr(image, 'is_animated', False):
                return False
            image.load()
        return True
    except (ValidationError, OSError, ValueError, Image.DecompressionBombError):
        return False


def _finish_active(rows, state):
    for row in rows:
        if row.state in _ACTIVE:
            row.state = state
            row.save(update_fields=['state'])


class ComparisonWorker(Worker):
    def __init__(self, *, scanner, clock=timezone.now):
        super().__init__(scanner=scanner, authorize=self._authorize, clock=clock)

    @staticmethod
    def _authorize(actor, purpose, target, revision):
        base, _, side = target.rpartition(':')
        if purpose != Purpose.CHANGELOG_IMAGE or side not in ('before', 'after') or not _eligible(actor):
            return False
        slot = _slot(base)
        if not slot:
            return False
        # The swap itself changed the slot fingerprint. Only status can use the completed receipt.
        return slot.matches(revision) or QuarantinedUpload.objects.filter(
            owner_id=actor.pk, purpose=purpose, target_id=target, target_revision=revision, state=State.CONSUMED,
        ).exists()

    def _pair(self, receipt):
        if receipt.purpose != Purpose.CHANGELOG_IMAGE:
            return None
        base = receipt.target_id.rpartition(':')[0]
        targets = _members(base)
        rows = list(QuarantinedUpload.objects.select_for_update().filter(
            purpose=receipt.purpose, target_revision=receipt.target_revision, source=None,
        ).order_by('pk'))
        by_target = {row.target_id: row for row in rows}
        current = by_target.get(receipt.target_id)
        if (len(rows) != 2 or set(by_target) != set(targets) or not current
                or any(row.owner_id != receipt.owner_id or row.state == row.RECEIVING or row.cleanup_started_at
                       or row.cleanup_failed or row.removed_at for row in rows)
                or current.receipt() != receipt or QuarantinedUpload.objects.filter(source__in=rows).exists()):
            return None
        actor = self._lock_owner(receipt)
        slot = _slot(base, lock=True)
        if self.clock() >= min(row.expires_at for row in rows):
            _finish_active(rows, State.EXPIRED)
            return None
        if not _eligible(actor) or not slot or not slot.matches(receipt.target_revision):
            _finish_active(rows, State.CANCELLED)
            return None
        return slot, [by_target[target] for target in targets], current

    @contextmanager
    def _locked(self, receipt, *, completion=False):
        # Both members are unmodified originals. Cancel the partner in the same transaction as a rejection.
        with transaction.atomic(durable=True):
            pair = self._pair(receipt)
            if not pair:
                yield None
                return
            _, rows, current = pair
            if not all(row.state in _ACTIVE for row in rows) and not (completion and current.state == State.REJECTED):
                yield None
                return
            yield _Work(current, None, current)
            if current.state not in _ACTIVE:
                _finish_active(rows, State.CANCELLED)

    def validate(self, receipt):
        return super().validate(receipt, _valid_screenshot)

    def publish(self, receipt):
        with transaction.atomic(durable=True):
            pair = self._pair(receipt)
            if not pair:
                return False
            slot, rows, _ = pair
            if not all(row.state == State.READY and row.verdict == Verdict.COMPLETE_CLEAN for row in rows):
                return False
            data = [_Work(row, None, row).read() for row in rows]
            if None in data:
                _finish_active(rows, State.CANCELLED)
                return False
            if (not all(self._decision(row).consume(row.receipt(), authorized=True) for row in rows)
                    or self.clock() >= min(row.expires_at for row in rows)):
                _finish_active(rows, State.EXPIRED)
                return False
            storage = Changelog._meta.get_field('before_image').storage
            images = [_image(content) for content in data]
            names = [storage.save(changelog_image_upload_to(slot.entry, image.name), image) for image in images]
            slot.replace(names)
            _finish_active(rows, State.CONSUMED)
            return True
