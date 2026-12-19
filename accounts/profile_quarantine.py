"""Self-service and administrator photos. Only mounted in isolated test URL configurations."""

from hashlib import sha256
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from hub.models import QuarantinedUpload
from hub.quarantine import Purpose, State
from hub.quarantine_storage import IntakeUnavailable, UploadRejected, accept_upload
from hub.quarantine_worker import Worker

from .forms import ProfileForm
from .models import ProfilePhotoRevision, StoredFile, User


def _photo_key(user):
    return sha256((user.profile_photo.name or '').encode()).hexdigest()


def _eligible(actor, target, photo_admin):
    if not actor or not actor.is_authenticated or not actor.is_active or actor.must_change_password:
        return False
    if photo_admin is None:
        return actor.pk == target.pk
    return photo_admin.can_change_photo(actor, target) is True


def _target_pk(actor_id, target_id):
    # Retain the administrative operation even when staff edit their own profile.
    if target_id == str(actor_id):
        return actor_id
    if target_id.startswith('admin:'):
        value = target_id.removeprefix('admin:')
        if value.isascii() and value.isdecimal() and not value.startswith('0') and int(value) < 2**63:
            return int(value)
    return None


def _lock_accounts(actor_id, target_id):
    # A pair of editors may be updating each other. Use the same account order for intake and publication.
    users = User.objects.select_for_update().filter(pk__in={actor_id, target_id}).order_by('pk')
    accounts = {user.pk: user for user in users}
    return accounts.get(actor_id), accounts.get(target_id)


def _current_revision(user_id):
    return ProfilePhotoRevision.objects.filter(user_id=user_id).values_list('revision', flat=True).first()


def _save_photo(user, data, *, mark_complete=False):
    old = user.profile_photo.name
    if data is None:
        user.profile_photo = None
        user.save(update_fields=['profile_photo'])
    else:
        image = ContentFile(data, name='avatar.jpg')
        image.content_type = 'image/jpeg'
        user.profile_photo.save(image.name, image, save=False)
        fields = ['profile_photo']
        if mark_complete:
            user.profile_completed = True
            fields.append('profile_completed')
        user.save(update_fields=fields)
    if old and old.startswith('profile_photos/') and not User.objects.filter(profile_photo=old).exists():
        StoredFile.objects.filter(name=old).delete()


def _supersede(actor_id, target, previous, revision, photo_admin, *, remove=False):
    # Match the worker's lock order: original, output, then accounts. Recheck after waiting.
    rows = QuarantinedUpload.objects.select_for_update()
    prior = None
    if previous:
        prior = rows.filter(purpose=Purpose.PROFILE_PHOTO, target_id__in=(str(target.pk), f'admin:{target.pk}'),
                            target_revision=previous.hex, source=None).first()
    output = rows.filter(source=prior).first() if prior else None
    actor, user = _lock_accounts(actor_id, target.pk)
    if not user or not _eligible(actor, user, photo_admin):
        raise PermissionDenied
    if _current_revision(user.pk) != previous or _photo_key(user) != _photo_key(target):
        raise IntakeUnavailable
    for row in (prior, output):
        if row and row.state in (State.PENDING, State.CLEARED_FOR_VALIDATION, State.READY):
            row.state = State.CANCELLED
            row.save(update_fields=['state'])
    if remove:
        _save_photo(user, None)
    ProfilePhotoRevision.objects.update_or_create(
        user_id=user.pk, defaults={'revision': revision, 'photo_key': _photo_key(user)},
    )


@never_cache
@require_http_methods(['PUT', 'DELETE'])
@csrf_protect
def profile_photo_request(request, *, target=None, photo_admin=None):
    owner = request.user
    if target is None:
        target = owner
    if not _eligible(owner, target, photo_admin):
        raise PermissionDenied
    target_id = str(target.pk) if photo_admin is None else f'admin:{target.pk}'
    previous = _current_revision(target.pk)
    revision = uuid4()

    def authorize(actor, purpose, destination, token):
        return (purpose == Purpose.PROFILE_PHOTO and destination == target_id and token == revision.hex
                and _eligible(actor, target, photo_admin))

    try:
        if request.method == 'DELETE':
            with transaction.atomic(durable=True):
                _supersede(owner.pk, target, previous, revision, photo_admin, remove=True)
            return HttpResponse(status=204)
        receipt = accept_upload(
            request, field_name='profile_photo', purpose=Purpose.PROFILE_PHOTO, file_only_put=True,
            target_id=target_id, target_revision=revision.hex, authorize=authorize,
            on_register=lambda accepted: _supersede(accepted.owner_id, target, previous, revision, photo_admin),
        )
    except UploadRejected:
        return JsonResponse({'error': 'Submit one JPEG, PNG or WebP photo up to 5 MiB.'}, status=400)
    except IntakeUnavailable:
        return JsonResponse({'error': 'Photo update unavailable. Refresh and try again.'}, status=503)
    return JsonResponse({'submission_id': receipt.content.submission_id, 'status': State.PENDING}, status=202)


def _normalize(data):
    try:
        return ProfileForm.normalize_photo(ContentFile(data, name='avatar'), formats=('JPEG', 'PNG', 'WEBP')).read()
    except ValidationError:
        return False


class ProfilePhotoWorker(Worker):
    """Dispatch only profile photos. Administrative work requires the issuing admin policy."""

    def __init__(self, *, scanner, clock=timezone.now, photo_admin=None):
        self.photo_admin = photo_admin
        super().__init__(scanner=scanner, authorize=self._authorize, clock=clock)

    def _lock_owner(self, receipt):
        target_pk = _target_pk(receipt.owner_id, receipt.target_id)
        if target_pk is None:
            return None
        actor, target = _lock_accounts(receipt.owner_id, target_pk)
        return actor if target is not None else None

    def _authorize(self, actor, purpose, target_id, revision):
        target_pk = _target_pk(actor.pk, target_id)
        if purpose != Purpose.PROFILE_PHOTO or target_pk is None:
            return False
        policy = None
        target = actor
        if target_id.startswith('admin:'):
            policy = self.photo_admin
            if policy is None:
                return False
            target = User.objects.filter(pk=target_pk).first()
        if not target or not _eligible(actor, target, policy):
            return False
        current = ProfilePhotoRevision.objects.filter(user_id=target_pk).first()
        return current is not None and current.revision.hex == revision and current.photo_key == _photo_key(target)

    def _lock(self, receipt, *, completion=False):
        # A worker without the issuing policy cannot decide that the submitter lost permission.
        if (receipt.purpose != Purpose.PROFILE_PHOTO
                or (receipt.target_id.startswith('admin:') and self.photo_admin is None)):
            return None
        return super()._lock(receipt, completion=completion)

    def normalize(self, receipt):
        return self.validate(receipt, _normalize)

    def publish(self, receipt):
        def apply(data):
            user = User.objects.get(pk=_target_pk(receipt.owner_id, receipt.target_id))
            _save_photo(user, data, mark_complete=not receipt.target_id.startswith('admin:'))
            ProfilePhotoRevision.objects.filter(user_id=user.pk).update(photo_key=_photo_key(user))

        return self.consume(receipt, apply)
