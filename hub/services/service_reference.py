"""Resolve the REQ Reference Service Name from its primary linked SQR."""

from dataclasses import dataclass
from types import SimpleNamespace

from django.db.models import BooleanField, Exists, OuterRef, Subquery, Value
from django.urls import reverse

from hub.models import RequestServiceSource, SqrSubmission


@dataclass(frozen=True)
class ServiceReference:
    """Display state for one request's Reference Service Name."""

    name: str
    saved_name: str
    primary: object | None
    primary_source_id: int | None
    primary_code: str
    primary_url: str
    state: str
    secondary: tuple[dict, ...]

    @property
    def is_live(self) -> bool:
        return self.state == "live"

    @property
    def is_unavailable(self) -> bool:
        return self.state == "unavailable"

    @property
    def is_empty(self) -> bool:
        return self.state == "empty"

    @property
    def has_primary(self) -> bool:
        return self.primary_source_id is not None


def _normalize_title(value: str | None) -> str:
    return " ".join((value or "").split())


def _sqr_url(pk: int, code: str) -> str:
    return f"{reverse('hub:sqr')}?focus={pk}&q={code}"


def annotate_service_reference(queryset, visible_sqrs=None):
    """Annotate a Request queryset with its primary source without extra queries."""
    primary = RequestServiceSource.objects.filter(request=OuterRef("pk")).order_by("-is_primary", "pk")
    sqr = SqrSubmission.objects.filter(pk=OuterRef("service_primary_source_id"))
    queryset = queryset.annotate(
        service_primary_source_id=Subquery(primary.values("sqr_id")[:1]),
        service_primary_title=Subquery(sqr.values("project_title")[:1]),
        service_primary_code=Subquery(sqr.values("reference_code")[:1]),
        service_has_secondary=Exists(
            RequestServiceSource.objects.filter(request=OuterRef("pk")).exclude(
                sqr_id=OuterRef("service_primary_source_id"),
            )
        ),
    )
    if visible_sqrs is None:
        return queryset.annotate(service_primary_visible=Value(False, output_field=BooleanField()))
    return queryset.annotate(
        service_primary_visible=Exists(visible_sqrs.filter(pk=OuterRef("service_primary_source_id")))
    )


def _secondary_rows(request_obj, primary_source_id, visible_sqrs):
    rows = (
        RequestServiceSource.objects.filter(request=request_obj)
        .exclude(sqr_id=primary_source_id)
        .select_related("sqr")
        .order_by("pk")
    )
    if visible_sqrs is not None:
        rows = rows.filter(sqr_id__in=visible_sqrs.values("pk"))
    return tuple(
        {
            "pk": row.sqr_id,
            "reference_code": row.sqr.reference_code,
            "name": _normalize_title(row.sqr.project_title),
            "url": _sqr_url(row.sqr_id, row.sqr.reference_code),
        }
        for row in rows
    )


def _resolve_from_annotations(request_obj, visible_sqrs):
    saved_name = _normalize_title(request_obj.reference_service_name)
    primary_source_id = request_obj.service_primary_source_id
    if primary_source_id is None:
        return ServiceReference(
            name=saved_name,
            saved_name=saved_name,
            primary=None,
            primary_source_id=None,
            primary_code="",
            primary_url="",
            state="saved" if saved_name else "none",
            secondary=(),
        )
    if visible_sqrs is None:
        return ServiceReference(
            name=saved_name,
            saved_name=saved_name,
            primary=None,
            primary_source_id=None,
            primary_code="",
            primary_url="",
            state="saved" if saved_name else "none",
            secondary=(),
        )
    if not request_obj.service_primary_visible:
        return ServiceReference(
            name=saved_name,
            saved_name=saved_name,
            primary=None,
            primary_source_id=primary_source_id,
            primary_code="",
            primary_url="",
            state="unavailable",
            secondary=(),
        )
    code = request_obj.service_primary_code or ""
    title = _normalize_title(request_obj.service_primary_title)
    secondary = (
        _secondary_rows(request_obj, primary_source_id, visible_sqrs)
        if request_obj.service_has_secondary
        else ()
    )
    if not title:
        return ServiceReference(
            name="",
            saved_name=saved_name,
            primary=SimpleNamespace(pk=primary_source_id, reference_code=code, project_title=""),
            primary_source_id=primary_source_id,
            primary_code=code,
            primary_url=_sqr_url(primary_source_id, code),
            state="empty",
            secondary=secondary,
        )
    return ServiceReference(
        name=title,
        saved_name=saved_name,
        primary=SimpleNamespace(pk=primary_source_id, reference_code=code, project_title=title),
        primary_source_id=primary_source_id,
        primary_code=code,
        primary_url=_sqr_url(primary_source_id, code),
        state="live",
        secondary=secondary,
    )


def _resolve_from_rows(request_obj, visible_sqrs):
    saved_name = _normalize_title(request_obj.reference_service_name)
    rows = list(
        RequestServiceSource.objects.filter(request=request_obj)
        .select_related("sqr")
        .order_by("-is_primary", "pk")
    )
    if not rows:
        return ServiceReference(
            name=saved_name,
            saved_name=saved_name,
            primary=None,
            primary_source_id=None,
            primary_code="",
            primary_url="",
            state="saved" if saved_name else "none",
            secondary=(),
        )
    primary_row = next((row for row in rows if row.is_primary), rows[0])
    if visible_sqrs is None:
        return ServiceReference(
            name=saved_name,
            saved_name=saved_name,
            primary=None,
            primary_source_id=None,
            primary_code="",
            primary_url="",
            state="saved" if saved_name else "none",
            secondary=(),
        )
    visible_ids = set(visible_sqrs.values_list("pk", flat=True))
    if primary_row.sqr_id not in visible_ids:
        return ServiceReference(
            name=saved_name,
            saved_name=saved_name,
            primary=None,
            primary_source_id=primary_row.sqr_id,
            primary_code="",
            primary_url="",
            state="unavailable",
            secondary=(),
        )
    primary = primary_row.sqr
    secondary = tuple(
        {
            "pk": row.sqr_id,
            "reference_code": row.sqr.reference_code,
            "name": _normalize_title(row.sqr.project_title),
            "url": _sqr_url(row.sqr_id, row.sqr.reference_code),
        }
        for row in rows
        if row is not primary_row and row.sqr_id in visible_ids
    )
    title = _normalize_title(primary.project_title)
    if not title:
        return ServiceReference(
            name="",
            saved_name=saved_name,
            primary=primary,
            primary_source_id=primary.pk,
            primary_code=primary.reference_code,
            primary_url=_sqr_url(primary.pk, primary.reference_code),
            state="empty",
            secondary=secondary,
        )
    return ServiceReference(
        name=title,
        saved_name=saved_name,
        primary=primary,
        primary_source_id=primary.pk,
        primary_code=primary.reference_code,
        primary_url=_sqr_url(primary.pk, primary.reference_code),
        state="live",
        secondary=secondary,
    )


def resolve_service_reference(request_obj, visible_sqrs=None) -> ServiceReference:
    """Resolve the live name, fallback, and source visibility for a request."""
    if hasattr(request_obj, "service_primary_source_id"):
        return _resolve_from_annotations(request_obj, visible_sqrs)
    return _resolve_from_rows(request_obj, visible_sqrs)
