from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import ClassVar
from urllib.parse import quote
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import connections, models, router, transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Cast, Concat, StrIndex, Substr
from django.utils import timezone

from accounts.storage import DatabaseMediaStorage

from .quarantine import ContentRef, Purpose, Receipt, State, Verdict
from .release_changelog import (
    COMPARISON_FIELDS,
    COMPARISON_META_FIELDS,
    EVIDENCE_POLICY,
    GROUPS,
    comparison_kind,
    missing_comparisons,
)

MANILA_TZ = ZoneInfo("Asia/Manila")


def changelog_image_upload_to(instance, filename):
    extension = filename.rsplit(".", 1)[-1].lower()
    return f"changelogs/{uuid4().hex}.{extension}"


class ChangelogManager(models.Manager):
    def get_queryset(self):
        version = models.Case(
            models.When(
                new_version__regex=r"^[vV][0-9]+(?:\.[0-9]+){0,2}$",
                then=Substr("new_version", 2),
            ),
            models.When(
                new_version__regex=r"^[0-9]+(?:\.[0-9]+){0,2}$",
                then=models.F("new_version"),
            ),
            default=models.Value("0"),
            output_field=models.CharField(),
        )
        # Pad omitted components and the final separator before extracting numbers.
        remaining = Concat(version, models.Value(".0.0.0"))
        number = models.DecimalField(max_digits=50, decimal_places=0)
        components = []
        for _ in range(3):
            separator = StrIndex(remaining, models.Value("."))
            components.append(Cast(Substr(remaining, 1, separator - 1), number).desc())
            remaining = Substr(remaining, separator + 1)
        return super().get_queryset().order_by("-release_date", *components, "-pk")


class Changelog(models.Model):
    title = models.CharField(max_length=200)
    previous_version = models.CharField(max_length=50)
    new_version = models.CharField(max_length=50)
    release_date = models.DateField(default=timezone.localdate)
    summary = models.TextField()
    before_text = models.TextField(blank=True)
    after_text = models.TextField(blank=True)
    before_image = models.FileField(
        upload_to=changelog_image_upload_to, storage=DatabaseMediaStorage(), blank=True,
    )
    after_image = models.FileField(
        upload_to=changelog_image_upload_to, storage=DatabaseMediaStorage(), blank=True,
    )
    is_published = models.BooleanField(default=False)
    release_sha = models.CharField(max_length=40, unique=True, null=True, editable=False)
    changes = models.JSONField(default=dict, db_default={}, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ChangelogManager()

    class Meta:
        ordering: ClassVar[list[str]] = ["-release_date", "-pk"]

    def __str__(self):
        return self.title

    @property
    def is_automatic(self):
        return bool(self.release_sha)

    @property
    def requires_all_evidence(self):
        return self.is_automatic and isinstance(self.changes, dict) and self.changes.get("evidence_policy") == EVIDENCE_POLICY

    @property
    def publish_when_ready(self):
        return self.is_automatic and isinstance(self.changes, dict) and self.changes.get("publish_when_ready") is True

    @publish_when_ready.setter
    def publish_when_ready(self, value):
        if not isinstance(value, bool):
            raise ValidationError("Automatic publication must be true or false.")
        if not isinstance(self.changes, dict):
            raise ValidationError("Changelog changes must be an object.")
        self.changes = {**self.changes, "publish_when_ready": value}

    def clean(self):
        super().clean()
        commits = self.changes.get("commits") if isinstance(self.changes, dict) else None
        valid_changes = isinstance(commits, list) and bool(commits) and all(isinstance(item, dict) for item in commits)
        if self.is_published and self.requires_all_evidence and (not valid_changes or self.missing_comparisons):
            raise ValidationError({
                "is_published": "Every change requires before and after screenshots with matching revisions and descriptions.",
            })

    @property
    def has_comparison(self):
        return any((self.before_text, self.after_text, self.before_image, self.after_image))

    @property
    def change_groups(self):
        commits = self.changes.get("commits") if isinstance(self.changes, dict) else None
        if not isinstance(commits, list):
            return []
        titles = {key: [] for key, _ in GROUPS}
        items = {key: [] for key, _ in GROUPS}
        for item in commits:
            if not isinstance(item, dict) or not isinstance(item.get("type"), str) or item.get("type") not in titles:
                continue
            if isinstance(item.get("title"), str):
                titles[item["type"]].append(item["title"])
                items[item["type"]].append(item)
        return [
            {"key": key, "label": label, "titles": titles[key], "items": items[key]}
            for key, label in GROUPS if titles[key]
        ]

    @property
    def change_comparisons(self):
        commits = self.changes.get("commits", []) if isinstance(self.changes, dict) else []
        comparisons = []
        if not isinstance(commits, list):
            return comparisons
        for item in commits:
            pairs = item.get("comparisons", []) if isinstance(item, dict) else []
            if not isinstance(pairs, list):
                continue
            for pair in pairs:
                if not isinstance(pair, dict) or not isinstance(pair.get("title"), str):
                    continue
                comparison = {field: pair.get(field, "") if isinstance(pair.get(field), str) else "" for field in (*COMPARISON_FIELDS, *COMPARISON_META_FIELDS)}
                for field in ("before_image", "after_image"):
                    name = comparison[field]
                    image_field = self._meta.get_field(field)
                    comparison[field] = image_field.attr_class(self, image_field, name if name.startswith("changelogs/") else "")
                comparison["is_visual"] = comparison_kind(comparison) == "ui"
                comparisons.append(comparison)
        return comparisons

    @property
    def comparison_groups(self):
        groups = {"visual": [], "technical": []}
        for comparison in self.change_comparisons:
            groups["visual" if comparison["is_visual"] else "technical"].append(comparison)
        return groups

    @property
    def missing_comparisons(self):
        commits = self.changes.get("commits", []) if isinstance(self.changes, dict) else []
        return missing_comparisons(commits, require_all=self.requires_all_evidence) if isinstance(commits, list) else []


class Account(models.Model):
    name = models.CharField(max_length=255, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering: ClassVar[list[str]] = ["name"]

    def __str__(self) -> str:
        return self.name

    @classmethod
    def used_queryset(cls):
        """Accounts linked to any request row, including soft-deleted requests."""
        request_exists = Exists(Request.all_objects.filter(account_id=OuterRef("pk")))
        return cls.objects.filter(request_exists).order_by("name")


class ServiceName(models.Model):
    """Legacy catalog retained for backup compatibility, not used for REQ lookup."""

    name = models.CharField(max_length=255)
    normalized_name = models.CharField(max_length=765, unique=True, editable=False)


class Request(models.Model):

    class Priority(models.TextChoices):
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"

    class Engagement(models.TextChoices):
        OPPORTUNITY = "opportunity", "Opportunity"
        TRAINING = "training", "Training"
        SUPPORT = "support", "Support"
        INQUIRY = "inquiry", "Inquiry"
        DEPLOYMENT = "deployment", "Deployment"
        PROJECT_MANAGEMENT = "project_management", "Project Management"
        CERTIFICATION = "certification", "Certification"

    class Status(models.TextChoices):
        ONGOING = "ongoing", "Ongoing"
        COMPLETED = "completed", "Completed"

    class LifecycleStage(models.TextChoices):
        CREATED = "created", "Created"
        ASSIGNED = "assigned", "Assigned"
        ACKNOWLEDGED = "acknowledged", "Acknowledged"
        ONGOING = "ongoing", "Ongoing"
        COMPLETED = "completed", "Completed"

    SLA_DAYS: ClassVar[dict[str, int]] = {
        Priority.MEDIUM: 5,
        Priority.HIGH: 3,
    }

    reference_code = models.CharField(max_length=20, unique=True, editable=False, blank=True)
    requestor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requests_made",
        limit_choices_to={"role__in": ["requestor", "requestor_ess", "pm_ess", "pm_esg", "admin"]},
    )
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="requests")
    reference_service_name = models.CharField(max_length=255, blank=True)
    account_manager = models.CharField(max_length=255)
    product_category = models.CharField(
        max_length=50,
        choices=[
            ("Azure", "Azure"),
            ("M365", "M365"),
            ("Microsoft", "Microsoft"),
            ("VMware", "VMware"),
            ("Omnissa", "Omnissa"),
            ("Hybrid", "Hybrid"),
            ("Dell", "Dell"),
            ("HP", "HP"),
            ("Network", "Network"),
            ("Veeam", "Veeam"),
            ("Others", "Others"),
        ],
    )
    priority = models.CharField(max_length=10, choices=Priority.choices, default=Priority.MEDIUM)
    engagement_type = models.CharField(max_length=20, choices=Engagement.choices)
    start_date = models.DateField(auto_now_add=True)
    due_date = models.DateField(blank=True, null=True)
    end_date = models.DateField(blank=True, null=True)
    engineer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requests_assigned",
        blank=True,
        null=True,
        limit_choices_to={"role__in": ["engineer", "on_hold", "pm_esg"]},
    )
    backup_engineer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="backup_requests_assigned",
        blank=True,
        null=True,
        limit_choices_to={"role__in": ["engineer", "on_hold"]},
    )
    teams_chat_topic = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ONGOING)
    lifecycle_stage = models.CharField(
        max_length=20,
        choices=LifecycleStage.choices,
        default=LifecycleStage.CREATED,
        db_index=True,
    )
    assignment_revision = models.PositiveIntegerField(default=0)
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class _ActiveManager(models.Manager):
        def get_queryset(self):
            return super().get_queryset().filter(is_deleted=False)

    objects = _ActiveManager()
    all_objects = models.Manager()

    class Meta:
        ordering: ClassVar[list[str]] = ["-created_at"]
        indexes = (
            models.Index(
                "status", models.F("created_at").desc(nulls_last=True), models.F("id").desc(),
                condition=Q(is_deleted=False), name="req_active_status_new_idx",
            ),
            models.Index(
                fields=["due_date", "priority", "reference_code"],
                condition=Q(is_deleted=False, status="ongoing", due_date__isnull=False),
                name="req_ongoing_sla_idx",
            ),
        )

    def get_absolute_url(self):
        from django.urls import reverse

        return reverse("hub:request-manage-collab", args=[self.pk])

    def clean(self):
        super().clean()
        bypass_capacity = getattr(self, "_allow_capacity_override", False)
        engineer_is_changing = True
        if self.pk:
            previous_engineer_id = (
                type(self).all_objects.filter(pk=self.pk).values_list("engineer_id", flat=True).first()
            )
            engineer_is_changing = previous_engineer_id != self.engineer_id

        if (
            self.engineer
            and self.status == self.Status.ONGOING
            and not bypass_capacity
            and engineer_is_changing
        ):
            assigned = Request.objects.filter(
                engineer=self.engineer,
                status=self.Status.ONGOING,
            )
            if self.pk:
                assigned = assigned.exclude(pk=self.pk)

            # Capacity: default 5 ongoing; when an engineer already has an ongoing deployment/certification, cap at 3.
            # This still allows assigning the first deployment even if they already carry up to 4 non-deployment requests.
            has_ongoing_deployment = assigned.filter(engagement_type__in=[
                self.Engagement.DEPLOYMENT, self.Engagement.CERTIFICATION
            ]).exists()
            max_allowed = 3 if has_ongoing_deployment else 5

            current_load = assigned.count()
            if current_load >= max_allowed:
                if max_allowed == 3:
                    raise ValidationError(
                        {
                            "engineer": (
                                "Selected engineer is at the deployment capacity (max 3 ongoing while a deployment is active). "
                                "Choose another engineer or wait until a deployment is completed."
                            )
                        }
                    )
                raise ValidationError({"engineer": "Selected engineer already has 5 ongoing requests."})
        if self.end_date and self.status != self.Status.COMPLETED:
            raise ValidationError({"end_date": "Mark the request as completed before setting an end date."})
        if self.status == self.Status.COMPLETED and not self.end_date:
            self.end_date = timezone.now().date()

    def save(self, *args, **kwargs):
        creating = self.pk is None
        if self.assignment_revision is None:
            self.assignment_revision = 0
        if not self.lifecycle_stage:
            self.lifecycle_stage = self.LifecycleStage.CREATED
        if creating and not self.start_date:
            self.start_date = timezone.now().date()
        if self.due_date is None:
            computed_due = self.compute_due_date()
            if computed_due:
                self.due_date = computed_due
        if not self.teams_chat_topic:
            self.teams_chat_topic = self._build_teams_chat_topic(reference_code=self.reference_code)
        self.full_clean(exclude=["requestor"])
        super().save(*args, **kwargs)
        if creating and not self.reference_code:
            self.reference_code = f"REQ-{self.pk:05d}"
            update_payload = {"reference_code": self.reference_code}
            topic = self._build_teams_chat_topic(reference_code=self.reference_code)
            if topic != self.teams_chat_topic:
                self.teams_chat_topic = topic
                update_payload["teams_chat_topic"] = topic
            Request.objects.filter(pk=self.pk).update(**update_payload)
        elif creating:
            updated_topic = self._build_teams_chat_topic(reference_code=self.reference_code)
            if updated_topic != self.teams_chat_topic:
                self.teams_chat_topic = updated_topic
                Request.objects.filter(pk=self.pk).update(teams_chat_topic=updated_topic)
        else:
            updated_topic = self._build_teams_chat_topic(reference_code=self.reference_code)
            if updated_topic and updated_topic != self.teams_chat_topic:
                self.teams_chat_topic = updated_topic
                Request.objects.filter(pk=self.pk).update(teams_chat_topic=updated_topic)

    @property
    def is_overdue(self) -> bool:
        if self.status == self.Status.COMPLETED or not self.due_date:
            return False
        return timezone.now().date() > self.due_date

    def compute_due_date(self):
        sla_days = self.SLA_DAYS.get(self.priority)
        if sla_days is None:
            return None
        base_date = self.start_date or timezone.now().date()
        days_remaining = sla_days
        candidate = base_date
        while days_remaining > 0:
            candidate += timedelta(days=1)
            if candidate.weekday() < 5:  # Monday-Friday are working days
                days_remaining -= 1
        return candidate

    @property
    def days_since_creation(self) -> int:
        """Return working days since the requested start date (Request Date), not creation time."""
        start_date = self.start_date or timezone.localtime(self.created_at, MANILA_TZ).date()
        start_dt = datetime.combine(start_date, time(0, 0, tzinfo=MANILA_TZ))
        if self.end_date:
            end_dt = datetime.combine(self.end_date, time(23, 59, 59, tzinfo=MANILA_TZ))
        else:
            end_dt = timezone.now().astimezone(MANILA_TZ)

        if end_dt <= start_dt:
            return 0

        total_seconds = (end_dt - start_dt).total_seconds()
        full_days = int(total_seconds // 86400)
        if full_days <= 0:
            return 0

        working_days = 0
        for offset in range(1, full_days + 1):
            current_day = (start_dt + timedelta(days=offset)).date()
            if current_day.weekday() < 5:  # Monday=0, Sunday=6
                working_days += 1
        return working_days

    @property
    def sla_threshold_days(self) -> int | None:
        return self.SLA_DAYS.get(self.priority)

    @property
    def sla_overrun(self) -> bool:
        threshold = self.sla_threshold_days
        if threshold is None:
            return False
        if self.status == self.Status.COMPLETED:
            return self.missed_sla
        if self.status != self.Status.ONGOING:
            return False
        return self.days_since_creation > threshold

    @property
    def missed_sla(self) -> bool:
        """Return True when the completion date exceeds the computed SLA target."""
        if not self.end_date or not self.due_date:
            return False
        return self.end_date > self.due_date

    @property
    def admin_days_rag(self) -> str:
        """Return the RAG (red/amber/green) state for the admin days badge."""
        days = self.days_since_creation
        priority = self.priority

        if priority == self.Priority.HIGH:
            if days > 3:
                return "red"
            if days >= 2:
                return "amber"
            return "green"

        if priority == self.Priority.MEDIUM:
            if days > 5:
                return "red"
            if days >= 4:
                return "amber"
            return "green"

        return "neutral"

    @property
    def admin_days_badge_classes(self) -> str:
        """Return Bootstrap classes for the admin days badge based on the RAG state."""
        mapping = {
            "green": "bg-success-subtle text-success border border-success-subtle",
            "amber": "bg-warning-subtle text-warning border border-warning-subtle",
            "red": "bg-danger text-white",
        }
        return mapping.get(self.admin_days_rag, "bg-light text-dark border")

    @property
    def admin_days_overdue(self) -> bool:
        if self.status != self.Status.ONGOING:
            return False
        days = self.days_since_creation
        if self.priority == self.Priority.HIGH:
            return days > 3
        return days > 5

    @property
    def teams_chat_url(self) -> str:
        engineer_email = (
            self.engineer.email if self.engineer and self.engineer.email else None
        )
        manager_email = (
            self.requestor.email if self.requestor and self.requestor.email else None
        )
        backup_email = (
            self.backup_engineer.email
            if self.backup_engineer and self.backup_engineer.email
            else None
        )
        if not engineer_email or not manager_email:
            return ""
        participant_set = {engineer_email, manager_email}
        if backup_email:
            participant_set.add(backup_email)
        participants = ",".join(sorted(email for email in participant_set if email))
        topic = self.teams_chat_topic or self._build_teams_chat_topic(reference_code=self.reference_code)
        engineer_display = (
            self.engineer.get_full_name()
            if self.engineer and self.engineer.get_full_name()
            else (self.engineer.username if self.engineer and self.engineer.username else "our support engineering team")
        )
        message = (
            f"I'm {engineer_display}, and I've been assigned as the engineer to handle your request. "
            "I'll be working closely with you to ensure everything is addressed promptly and accurately.\n\n"
            "If you have any additional details or questions regarding your request, please feel free to share it with me. "
            "I'll keep you updated on the progress and next steps.\n\n"
            "Looking forward to assisting you!"
        )
        return (
            "https://teams.microsoft.com/l/chat/0/0?users="
            f"{quote(participants)}&topicName={quote(topic)}&message={quote(message)}"
        )

    def __str__(self) -> str:
        return f"{self.reference_code or 'Request'} - {self.account.name}"

    def _build_teams_chat_topic(self, reference_code: str | None = None) -> str:
        reference = reference_code or self.reference_code or "Request"
        account_name = self.account.name if self.account else ""
        if account_name:
            return f"{reference} · {account_name}"
        return reference


class RequestServiceSource(models.Model):
    request = models.ForeignKey(Request, on_delete=models.CASCADE, related_name="service_sources")
    sqr = models.ForeignKey("SqrSubmission", on_delete=models.CASCADE, related_name="service_references")
    is_primary = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("request", "sqr"), name="unique_req_service_source"),
            models.UniqueConstraint(
                fields=("request",),
                condition=Q(is_primary=True),
                name="unique_primary_req_service_source",
            ),
        ]


class RequestLifecycleEvent(models.Model):
    """Immutable audit entry for a request lifecycle transition."""

    class EventType(models.TextChoices):
        CREATED = "created", "Created"
        ASSIGNED = "assigned", "Assigned"
        UNASSIGNED = "unassigned", "Unassigned"
        ACKNOWLEDGED = "acknowledged", "Acknowledged"
        STARTED = "started", "Work started"
        COMPLETED = "completed", "Completed"
        REOPENED = "reopened", "Reopened"

    request = models.ForeignKey(
        Request,
        on_delete=models.CASCADE,
        related_name="lifecycle_events",
    )
    sequence = models.PositiveIntegerField()
    stage = models.CharField(max_length=20, choices=Request.LifecycleStage.choices)
    event_type = models.CharField(max_length=20, choices=EventType.choices)
    previous_stage = models.CharField(
        max_length=20,
        choices=Request.LifecycleStage.choices,
        blank=True,
        default="",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="request_lifecycle_actions",
        blank=True,
        null=True,
    )
    primary_owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="request_lifecycle_primary_snapshots",
        blank=True,
        null=True,
    )
    backup_owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="request_lifecycle_backup_snapshots",
        blank=True,
        null=True,
    )
    actor_label = models.CharField(max_length=255, blank=True, default="")
    primary_owner_label = models.CharField(max_length=255, blank=True, default="")
    backup_owner_label = models.CharField(max_length=255, blank=True, default="")
    assignment_revision = models.PositiveIntegerField(default=0)
    occurred_at = models.DateTimeField(default=timezone.now)
    recorded_at = models.DateTimeField(auto_now_add=True)
    source = models.CharField(max_length=120, blank=True, default="")
    is_synthetic = models.BooleanField(default=False)
    metadata = models.JSONField(default=dict, blank=True)
    idempotency_key = models.CharField(max_length=160)

    class Meta:
        ordering: ClassVar[list[str]] = ["sequence"]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=["request", "sequence"],
                name="uniq_req_lifecycle_sequence",
            ),
            models.UniqueConstraint(
                fields=["request", "idempotency_key"],
                name="uniq_req_lifecycle_key",
            ),
            models.CheckConstraint(
                condition=Q(sequence__gte=1),
                name="req_lifecycle_sequence_gte_1",
            ),
        ]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=["request", "occurred_at"], name="req_life_req_time_idx"),
            models.Index(fields=["primary_owner", "stage"], name="req_life_owner_stage_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.request.reference_code} · {self.get_event_type_display()}"


class RequestCommunication(models.Model):
    class Channel(models.TextChoices):
        OUTLOOK = "outlook", "Outlook"
        TEAMS = "teams", "Teams"

    request = models.ForeignKey(
        "Request",
        on_delete=models.CASCADE,
        related_name="communications",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="request_communications",
    )
    channel = models.CharField(max_length=20, choices=Channel.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering: ClassVar[list[str]] = ["-created_at"]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=["request", "user", "channel"]),
        ]

    def __str__(self) -> str:
        return f"{self.get_channel_display()} · {self.request.reference_code or 'Request'}"


class EngineerActivityLog(models.Model):
    class Location(models.TextChoices):
        WFA = "wfa", "WFA"
        OFFICE = "office", "Office"
        ONSITE = "onsite", "Onsite"

    class ActivityType(models.TextChoices):
        LEARNING = "learning", "Learning"
        INTERNAL_SUPPORT = "internal_support", "Internal Support"
        ON_CALL_SUPPORT = "on_call_support", "On-Call Support"
        PRE_SALES = "pre_sales", "Pre-Sales"
        PROJECT_MANAGEMENT = "project_management", "Project Management"
        TRAINING = "training", "Training"
        DEPLOYMENT = "deployment", "Deployment"

    class Status(models.TextChoices):
        PLANNED = "planned", "Planned"
        IN_PROGRESS = "in_progress", "In Progress"
        COMPLETED = "completed", "Completed"

    engineer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="activity_logs",
        limit_choices_to={"role": "engineer"},
    )
    account = models.ForeignKey(
        Account,
        on_delete=models.PROTECT,
        related_name="activity_logs",
    )
    request = models.ForeignKey(
        "Request",
        on_delete=models.SET_NULL,
        related_name="activity_logs",
        blank=True,
        null=True,
    )
    request_date = models.DateField()
    activity_type = models.CharField(
        max_length=40,
        choices=ActivityType.choices,
        default=ActivityType.INTERNAL_SUPPORT,
    )
    actual_hours = models.DecimalField(max_digits=5, decimal_places=2, validators=[MinValueValidator(0)])
    details = models.TextField()
    location = models.CharField(max_length=20, choices=Location.choices)
    is_billable = models.BooleanField(default=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.IN_PROGRESS)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering: ClassVar[list[str]] = ["-request_date", "-created_at"]
        indexes = (
            models.Index(fields=["engineer", "-request_date", "-created_at"], name="activity_eng_date_new_idx"),
        )

    def __str__(self) -> str:
        engineer_name = self.engineer.get_full_name() or self.engineer.username or "Engineer"
        return f"{engineer_name} · {self.activity_type} · {self.request_date:%Y-%m-%d}"


class SqrSubmission(models.Model):
    class Status(models.TextChoices):
        FOR_PROCESSING = "submitted", "For Processing"
        FOR_REVISION = "for_revision", "For Revision"
        APPROVED = "reviewed", "Approved"
        ON_HOLD = "on_hold", "On Hold"

    class ProposalStatus(models.TextChoices):
        SUBMITTED_PENDING = "submitted_pending", "Submitted"
        NEGOTIATION_REVIEW = "negotiation_review", "On Review"
        CLOSED_WON = "closed_won", "Closed-Won"
        CLOSED_LOST = "closed_lost", "Closed-Lost"
        CLOSED_CANCELED = "closed_canceled", "Closed-Canceled"

    class DeliveryHealth(models.TextChoices):
        ON_TRACK = "on_track", "On Track"
        OFF_TRACK = "off_track", "Off Track"
        AT_RISK = "at_risk", "At Risk"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    class SchedulePerformance(models.TextChoices):
        ON_TRACK = "on_track", "On Track"
        AT_RISK = "at_risk", "At Risk"
        DELAYED = "delayed", "Delayed"

    class BudgetEffortPerformance(models.TextChoices):
        WITHIN_BUDGET = "within_budget", "Within Budget"
        AT_RISK = "at_risk", "At Risk"
        OVER_BUDGET = "over_budget", "Over Budget"

    class QualityPerformance(models.TextChoices):
        MET = "met", "Met"
        AT_RISK = "at_risk", "At Risk"
        UNMET = "unmet", "Unmet"

    class OverallStatus(models.TextChoices):
        ON_HOLD = "on_hold", "On Hold"
        PLANNING = "planning", "Planning"
        IN_PROGRESS = "in_progress", "In Progress"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    class RevenueStatus(models.TextChoices):
        BILLED = "billed", "Billed"
        NOT_YET_BILLED = "not_yet_billed", "Not Yet Billed"

    class RevenueDeclaration(models.TextChoices):
        DECLARED = "declared", "Declared"
        NOT_YET = "not_yet", "Not Yet"

    @classmethod
    def protected_from_deletion(cls):
        history = SqrSubmissionHistory.objects.filter(submission_id=OuterRef("pk"))
        historical_protection = Q()
        for snapshot in ("old_values", "new_values"):
            historical_protection |= Q(**{
                f"{snapshot}__status": cls.Status.APPROVED,
            }) | Q(**{
                f"{snapshot}__proposal_status__in": (
                    cls.ProposalStatus.CLOSED_WON, cls.ProposalStatus.CLOSED_LOST, cls.ProposalStatus.CLOSED_CANCELED,
                ),
            }) | Q(**{
                f"{snapshot}__revenue_status": cls.RevenueStatus.BILLED,
            })
            for field in ("reviewed_at", "validity_due_date", "revenue_date"):
                key = f"{snapshot}__{field}"
                historical_protection |= (
                    Q(**{f"{key}__isnull": False}) & ~Q(**{key: None}) & ~Q(**{key: ""})
                )
        return (
            Q(status=cls.Status.APPROVED)
            | Q(reviewed_at__isnull=False)
            | Q(validity_due_date__isnull=False)
            | Q(proposal_status__in=(cls.ProposalStatus.CLOSED_WON, cls.ProposalStatus.CLOSED_LOST,
                                     cls.ProposalStatus.CLOSED_CANCELED))
            | Q(revenue_status=cls.RevenueStatus.BILLED)
            | Q(revenue_date__isnull=False)
            | Q(Exists(history.filter(historical_protection)))
        )

    reference_code = models.CharField(max_length=24, unique=True, editable=False, blank=True, null=True)
    year = models.PositiveIntegerField(editable=False, db_index=True)
    sequence_number = models.PositiveIntegerField(editable=False, db_index=True, blank=True, null=True)
    linked_request = models.ForeignKey(
        "Request",
        on_delete=models.SET_NULL,
        related_name="sqr_links",
        blank=True,
        null=True,
        verbose_name="RQ ID",
    )
    engineer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="sqr_submissions",
        limit_choices_to={"role": "engineer"},
    )
    pm_esg_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="sqr_reviews_assigned",
        limit_choices_to={"role": "pm_esg"},
    )
    customer_name = models.CharField(max_length=255)
    customer_company = models.CharField(max_length=255, blank=True)
    customer_contact = models.CharField(max_length=255, blank=True)
    project_title = models.CharField(max_length=255)
    project_details = models.TextField()
    sse_manhrs = models.DecimalField(max_digits=8, decimal_places=2, validators=[MinValueValidator(0)], blank=True, null=True)
    documentation_links = models.TextField(help_text="One link per line.")
    sqr_folder_link = models.URLField(blank=True)
    remarks = models.TextField(blank=True)
    hold_reason = models.TextField(blank=True)
    quotation_total_price = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        blank=True,
        null=True,
    )
    discount_rate = models.PositiveSmallIntegerField(
        choices=[
            (0, "No Discount"),
            (5, "5%"),
            (10, "10%"),
            (15, "15%"),
        ],
        default=0,
    )
    pm_manhrs = models.DecimalField(
        max_digits=8, decimal_places=2, validators=[MinValueValidator(0)], blank=True, null=True
    )
    hourly_rate = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(0)], blank=True, null=True,
        help_text="Rate per manhour (PHP).",
    )
    # Proposal Stage – cost breakdown columns (M, O, P in Excel)
    sse_amount = models.DecimalField(
        max_digits=14, decimal_places=2, validators=[MinValueValidator(0)], blank=True, null=True,
        help_text="SSE labour cost (PHP).",
    )
    pm_amount = models.DecimalField(
        max_digits=14, decimal_places=2, validators=[MinValueValidator(0)], blank=True, null=True,
        help_text="PM labour cost (PHP).",
    )
    managed_support_amount = models.DecimalField(
        max_digits=14, decimal_places=2, validators=[MinValueValidator(0)], blank=True, null=True,
        help_text="Managed Support Service amount (PHP).",
    )
    validity_due_date = models.DateField(blank=True, null=True)
    po_attachment_link = models.URLField(blank=True)
    po_attached_at = models.DateTimeField(blank=True, null=True)
    revenue_overview = models.TextField(blank=True, verbose_name="Billing Remarks")
    # Proposal Stage – deal tracking (set by PM after internal approval)
    proposal_status = models.CharField(
        max_length=25, choices=ProposalStatus.choices, blank=True, default=""
    )
    # Service Delivery Stage – visible when proposal_status == CLOSED_WON
    delivery_health = models.CharField(
        max_length=20, choices=DeliveryHealth.choices, blank=True, default=""
    )
    schedule_performance = models.CharField(
        max_length=20, choices=SchedulePerformance.choices, blank=True, default=""
    )
    budget_effort_performance = models.CharField(
        max_length=20, choices=BudgetEffortPerformance.choices, blank=True, default=""
    )
    quality_performance = models.CharField(
        max_length=20, choices=QualityPerformance.choices, blank=True, default=""
    )
    delivery_transition_metadata = models.JSONField(blank=True, default=dict, editable=False)
    legacy_delivery_completed = models.BooleanField(default=False, editable=False)
    delivery_progress = models.PositiveSmallIntegerField(blank=True, null=True)
    delivery_start_date = models.DateField(blank=True, null=True)
    delivery_target_finish_date = models.DateField(blank=True, null=True)
    delivery_actual_finish_date = models.DateField(blank=True, null=True)
    delivery_completion_signed_date = models.DateField(blank=True, null=True)
    # Service Delivery Stage – extra columns (X–AK in Excel)
    po_pnl_date = models.DateField(blank=True, null=True, verbose_name="PO/PNL Date")
    assigned_pm = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="sqr_assigned_pm",
        blank=True,
        null=True,
        verbose_name="Assigned PM",
    )
    assigned_sse = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="sqr_assigned_sse",
        blank=True,
        null=True,
        verbose_name="Assigned SSE",
    )
    overall_status = models.CharField(
        max_length=20, choices=OverallStatus.choices, blank=True, default=""
    )
    key_updates_risks = models.TextField(blank=True)
    warranty_end_date = models.DateField(blank=True, null=True, verbose_name="Completion Warranty End Date")
    managed_support_start_date = models.DateField(blank=True, null=True, verbose_name="Maintenance Start Date")
    managed_support_end_date = models.DateField(blank=True, null=True, verbose_name="Maintenance End Date")
    # Billing Stage – columns (AL–AQ in Excel)
    revenue_date = models.DateField(blank=True, null=True, verbose_name="Billed Date")
    revenue_source = models.CharField(
        max_length=100,
        blank=True,
        choices=[
            ("internal", "Internal"),
            ("invoiced", "Invoiced"),
            ("unbilled", "Unbilled"),
        ],
        verbose_name="Billing Type",
    )
    revenue_reference_no = models.CharField(max_length=100, blank=True, verbose_name="Billing Reference")
    revenue_status = models.CharField(
        max_length=20, choices=RevenueStatus.choices, blank=True, default="", verbose_name="Billing Status"
    )
    revenue_remarks = models.TextField(blank=True, verbose_name="PO Remarks")
    revenue_declaration = models.CharField(
        max_length=20, choices=RevenueDeclaration.choices, blank=True, default=""
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.FOR_PROCESSING)
    review_notes = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="sqr_reviews_completed",
        blank=True,
        null=True,
    )
    reviewed_at = models.DateTimeField(blank=True, null=True)
    revenue_unlocked = models.BooleanField(
        default=False,
        help_text="Set to True when PM clicks 'To Revenue' in Step 3 to enable Step 4.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering: ClassVar[list[str]] = ["-created_at"]
        indexes = (
            models.Index(fields=["-created_at", "-id"], name="sqr_new_idx"),
            models.Index(fields=["engineer", "-created_at", "-id"], name="sqr_engineer_new_idx"),
            models.Index(fields=["pm_esg_reviewer", "-created_at", "-id"], name="sqr_reviewer_new_idx"),
        )

    def __str__(self) -> str:
        return self.reference_code or f"SQR draft #{self.pk}"

    @property
    def documentation_link_list(self) -> list[str]:
        links = []
        for raw in (self.documentation_links or "").splitlines():
            cleaned = raw.strip()
            if cleaned:
                links.append(cleaned)
        return links

    @property
    def discounted_price(self):
        if self.quotation_total_price is None:
            return None
        discount = Decimal(self.discount_rate or 0) / Decimal(100)
        discounted = self.quotation_total_price * (Decimal(1) - discount)
        return discounted.quantize(Decimal("0.01"))

    @property
    def base_cost(self):
        """Computed cost = (sse_manhrs + pm_manhrs) × hourly_rate."""
        if not self.hourly_rate:
            return None
        total_hrs = (self.sse_manhrs or Decimal(0)) + (self.pm_manhrs or Decimal(0))
        if not total_hrs:
            return None
        return (total_hrs * self.hourly_rate).quantize(Decimal("0.01"))

    @property
    def base_cost_discounted(self):
        """Computed cost after applying discount_rate."""
        base = self.base_cost
        if base is None:
            return None
        discount = Decimal(self.discount_rate or 0) / Decimal(100)
        return (base * (Decimal(1) - discount)).quantize(Decimal("0.01"))

    @property
    def computed_gross_total(self):
        """SSE Amount + PM Amount + Managed Support Amount."""
        sse = self.sse_amount or Decimal(0)
        pm = self.pm_amount or Decimal(0)
        mgmt = self.managed_support_amount or Decimal(0)
        gross = sse + pm + mgmt
        return gross.quantize(Decimal("0.01")) if gross else None

    @property
    def computed_discount_amount(self):
        """Gross total × discount_rate / 100."""
        gross = self.computed_gross_total
        if gross is None:
            return None
        return (gross * Decimal(self.discount_rate or 0) / Decimal(100)).quantize(Decimal("0.01"))

    @property
    def computed_total_price(self):
        """Gross total after applying discount."""
        gross = self.computed_gross_total
        if gross is None:
            return None
        discount = Decimal(self.discount_rate or 0) / Decimal(100)
        return (gross * (Decimal(1) - discount)).quantize(Decimal("0.01"))

    _IMPL_SCOPES = frozenset([
        "Deployment Only",
        "Deployment and Project Management",
        # Legacy values kept for existing rows until remapped.
        "Implementation",
        "Implementation and Project Management",
    ])
    _WARRANTY_SCOPES = frozenset([
        "Deployment Only",
        "Deployment and Project Management",
        "Maintenance",
        "On-Call Services",
        # Legacy values kept for existing rows until remapped.
        "Implementation",
        "Implementation and Project Management",
        "Managed Support and Maintenance Service",
        "Support",
    ])
    _PM_MANHOUR_BUCKETS = frozenset([
        Decimal(8),
        Decimal(16),
        Decimal(24),
        Decimal(32),
        Decimal(48),
    ])

    @property
    def computed_post_svc_warranty_end_date(self):
        if self.project_details in self._IMPL_SCOPES and self.delivery_actual_finish_date:
            return self.delivery_actual_finish_date + timedelta(days=30)
        return None

    @property
    def computed_warranty_end_date(self):
        if self.project_details in self._WARRANTY_SCOPES and self.delivery_actual_finish_date:
            return self.delivery_actual_finish_date + timedelta(days=30)
        return None

    @property
    def is_managed_support_start_eligible(self):
        """AJ is eligible only for supported scopes with a managed support amount."""
        return self.project_details in self._WARRANTY_SCOPES and self.managed_support_amount is not None

    @property
    def maintenance_notice(self):
        from .services.sqr_maintenance import validate_manual_maintenance_dates

        start, end = self.managed_support_start_date, self.managed_support_end_date
        if start is None and end is None:
            return ""
        notices = []
        if not self.is_managed_support_start_eligible:
            notices.append("Stored Maintenance dates are inactive: an eligible scope and Maintenance budget amount are required.")
        try:
            validate_manual_maintenance_dates(start, end)
        except ValidationError as error:
            notices.append("Maintenance dates need review: " + " ".join(error.messages))
        return " ".join(notices)

    @property
    def computed_support_start_date(self):
        if not self.is_managed_support_start_eligible:
            return None
        return self.managed_support_start_date

    @property
    def computed_managed_support_end_date(self):
        if not self.is_managed_support_start_eligible:
            return None
        return self.managed_support_end_date

    @property
    def revenue_stage_key(self) -> str:
        if self.status == self.Status.APPROVED and self.po_attachment_link:
            return "revenue"
        if self.status == self.Status.APPROVED:
            return "order"
        return "quotation"

    @staticmethod
    def recommended_pm_manhrs_for_sse(sse_manhrs):
        """Return the default PM man-hours bucket based on SSE man-hours."""
        if sse_manhrs is None:
            return None
        hrs = Decimal(str(sse_manhrs))
        if hrs <= Decimal(20):
            return Decimal(8)
        if hrs <= Decimal(40):
            return Decimal(16)
        if hrs <= Decimal(60):
            return Decimal(24)
        if hrs <= Decimal(80):
            return Decimal(32)
        return Decimal(48)

    @property
    def effective_pm_manhrs(self):
        """Return the saved PM man-hours, defaulting only when blank."""
        if self.pm_manhrs is not None:
            return self.pm_manhrs
        return self.recommended_pm_manhrs_for_sse(self.sse_manhrs)

    @property
    def effective_pm_amount(self):
        pm_manhrs = self.effective_pm_manhrs
        if pm_manhrs is None:
            return None
        return (Decimal(str(pm_manhrs)) * Decimal(3000)).quantize(Decimal("0.01"))

    def save(self, *args, **kwargs):
        creating = self.pk is None
        if creating and not self.year:
            self.year = timezone.now().astimezone(MANILA_TZ).year

        # Default PM man-hours from SSE only while the PM value is blank.
        # Do not overwrite manually chosen bucket values such as 8/16/24/32/48.
        if self.sse_manhrs is not None and self.pm_manhrs is None:
            self.pm_manhrs = self.recommended_pm_manhrs_for_sse(self.sse_manhrs)

        # Auto-compute SSE Amount (col M = col L × 2000) and PM Amount (col O = col N × 3000)
        if self.sse_manhrs is not None:
            self.sse_amount = (Decimal(str(self.sse_manhrs)) * Decimal(2000)).quantize(Decimal("0.01"))
        else:
            self.sse_amount = None
        if self.pm_manhrs is not None:
            self.pm_amount = (Decimal(str(self.pm_manhrs)) * Decimal(3000)).quantize(Decimal("0.01"))
        else:
            self.pm_amount = None

        if not creating:
            return super().save(*args, **kwargs)

        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            if connections[using].vendor == "postgresql":
                # Serialize yearly numbering across every request and creation path.
                with connections[using].cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [5460306, self.year])
            super().save(*args, **kwargs)
            if not self.reference_code:
                last_in_year = (
                    SqrSubmission.objects.using(using).filter(year=self.year)
                    .exclude(pk=self.pk)
                    .order_by("-sequence_number")
                    .first()
                )
                next_number = (last_in_year.sequence_number if last_in_year and last_in_year.sequence_number else 0) + 1
                reference_code = f"SQR-{self.year}-{next_number:04d}"
                SqrSubmission.objects.using(using).filter(pk=self.pk).update(
                    sequence_number=next_number,
                    reference_code=reference_code,
                )
                self.sequence_number = next_number
                self.reference_code = reference_code


class SqrTrackerSettings(models.Model):
    id = models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True)
    show_classic_sqr_tracker = models.BooleanField(default=True)

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(condition=models.Q(pk=1), name="sqr_tracker_settings_singleton"),
        ]


class SqrSubmissionChange(models.Model):
    """Server-backed undo snapshot for inline SQR tracker edits."""

    submission = models.ForeignKey(
        SqrSubmission,
        on_delete=models.CASCADE,
        related_name="field_changes",
    )
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="sqr_field_changes",
    )
    field = models.CharField(max_length=100)
    old_values = models.JSONField()
    new_values = models.JSONField()
    changed_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    undone_at = models.DateTimeField(blank=True, null=True)
    undone_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="sqr_field_changes_undone",
        blank=True,
        null=True,
    )

    class Meta:
        ordering: ClassVar[list[str]] = ["-changed_at"]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=["submission", "field", "changed_at"]),
            models.Index(fields=["undone_at"]),
        ]

    def __str__(self) -> str:
        return f"Undo snapshot for {self.submission} · {self.field}"

    @property
    def is_expired(self) -> bool:
        return timezone.now() > self.expires_at

    @property
    def is_undone(self) -> bool:
        return self.undone_at is not None


class SqrProjectPerformance(models.Model):
    """1-to-1 Project Performance Tracking record linked to an SQR submission.

    Lookup / auto-filled from SQR: SQR ID (reference_code), Description (project_title).
    Finish Date means the Actual Finish date (delivery_actual_finish_date seed).
    """

    class ProjectStatus(models.TextChoices):
        PENDING_START = "pending_start", "Pending Start"
        ONGOING = "ongoing", "Ongoing"
        AT_RISK = "at_risk", "At Risk"
        CLOSED = "closed", "Closed"

    class Health(models.TextChoices):
        OK = "ok", "OK"
        AT_RISK = "at_risk", "At Risk"
        OVER = "over", "Overdue"

    class OverallHealth(models.TextChoices):
        GREEN = "green", "Green"
        YELLOW = "yellow", "Yellow"
        RED = "red", "Red"

    submission = models.OneToOneField(
        SqrSubmission,
        on_delete=models.CASCADE,
        related_name="performance",
    )
    project_manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="sqr_performance_managed",
        blank=True,
        null=True,
    )
    start_date = models.DateField(blank=True, null=True)
    finish_date = models.DateField(blank=True, null=True, verbose_name="Finish Date (Actual)")
    status = models.CharField(
        max_length=20, choices=ProjectStatus.choices, default=ProjectStatus.PENDING_START
    )
    percent_complete = models.PositiveSmallIntegerField(blank=True, null=True)
    next_action_remarks = models.TextField(blank=True)
    folder_link = models.URLField(blank=True)
    schedule_health = models.CharField(
        max_length=20, choices=Health.choices, default=Health.OK
    )
    scope_health = models.CharField(
        max_length=20, choices=Health.choices, default=Health.OK
    )
    budget_health = models.CharField(
        max_length=20, choices=Health.choices, default=Health.OK
    )
    recovery_action_remarks = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering: ClassVar[list[str]] = ["-updated_at", "-pk"]

    def __str__(self) -> str:
        return f"Performance for {self.submission}"

    @property
    def overall_health(self) -> str:
        """Auto-calculated: any Overdue -> Red; elif any At Risk -> Yellow; else Green."""
        healths = {self.schedule_health, self.scope_health, self.budget_health}
        if self.Health.OVER in healths:
            return self.OverallHealth.RED
        if self.Health.AT_RISK in healths:
            return self.OverallHealth.YELLOW
        return self.OverallHealth.GREEN


class SqrSubmissionHistory(models.Model):
    """Permanent user-visible history entry for SQR field and workflow changes."""

    class Action(models.TextChoices):
        UPDATED = "updated", "Updated"
        RESTORED = "restored", "Restored"

    submission = models.ForeignKey(
        SqrSubmission,
        on_delete=models.CASCADE,
        related_name="history_entries",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="sqr_history_entries",
    )
    action = models.CharField(max_length=40, choices=Action.choices, default=Action.UPDATED)
    field = models.CharField(max_length=100, blank=True)
    old_values = models.JSONField(default=dict, blank=True)
    new_values = models.JSONField(default=dict, blank=True)
    summary = models.TextField(blank=True)
    source = models.CharField(max_length=120, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    restored_at = models.DateTimeField(blank=True, null=True)
    restored_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="sqr_history_restores",
        blank=True,
        null=True,
    )

    class Meta:
        ordering: ClassVar[list[str]] = ["-created_at", "-pk"]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=["submission", "-created_at"]),
            models.Index(fields=["actor", "-created_at"]),
            models.Index(fields=["action", "-created_at"]),
        ]

    def __str__(self) -> str:
        action = self.get_action_display() if self.action else "History"
        field = f" · {self.field}" if self.field else ""
        return f"{action} for {self.submission}{field}"

    @property
    def is_restored(self) -> bool:
        return self.restored_at is not None


class Notification(models.Model):
    class EventType(models.TextChoices):
        SYSTEM = "system", "System"
        NEW_REQUEST = "new_request", "New Request"
        ASSIGNMENT = "assignment", "Assignment"
        MENTION = "mention", "Mention"

    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notifications")
    message = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    is_read = models.BooleanField(default=False)
    related_request = models.ForeignKey(Request, on_delete=models.CASCADE, related_name="notifications", null=True, blank=True)
    actor = models.CharField(max_length=255, blank=True)
    source = models.CharField(max_length=255, blank=True)
    event_type = models.CharField(max_length=32, choices=EventType.choices, default=EventType.SYSTEM, db_index=True)
    event_key = models.CharField(max_length=160, blank=True, default="")
    event_revision = models.PositiveIntegerField(default=0)

    class Meta:
        ordering: ClassVar[list[str]] = ["-created_at"]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=["recipient", "event_key"],
                condition=~models.Q(event_key=""),
                name="uniq_notif_recipient_event_key",
            ),
        ]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(fields=["recipient", "event_type", "id"], name="notif_rec_evt_id"),
            models.Index(fields=["recipient", "is_read", "-created_at"], name="notif_rec_read_new_idx"),
        ]

    def __str__(self) -> str:
        return self.message

    def mark_read(self):
        if not self.is_read:
            self.is_read = True
            self.save(update_fields=["is_read"])

    @staticmethod
    def new_request_message(request_obj: Request, actor: str) -> str:
        due = request_obj.due_date.strftime("%b %d, %Y") if request_obj.due_date else "No due date"
        return (
            f"New {request_obj.get_priority_display()} ticket {request_obj.reference_code} for "
            f"{request_obj.account.name} ({request_obj.get_product_category_display()}) "
            f"submitted by {actor}. Due {due}."
        )

    @property
    def matches_new_request(self) -> bool:
        """Only show current request details when they still describe the original event."""
        return (
            self.event_type == self.EventType.NEW_REQUEST
            and self.related_request is not None
            and self.message == self.new_request_message(self.related_request, self.actor)
        )

    @property
    def category_key(self) -> str:
        if self.event_type != self.EventType.SYSTEM:
            return self.event_type
        message_lower = (self.message or "").lower()
        source_lower = (self.source or "").lower()
        if "nudge" in source_lower or "reminder" in message_lower:
            return "reminder"
        if "new request" in source_lower or "new request" in message_lower:
            return "new_request"
        if "assigned to request" in message_lower or "assignment" in source_lower:
            return "assignment"
        if "status update" in source_lower or "posted an update" in message_lower or " updated " in message_lower:
            return "update"
        if "completed" in message_lower or "closed" in message_lower or "close" in source_lower:
            return "completion"
        return "system"

    @property
    def category_label(self) -> str:
        labels = {
            "new_request": "New Request",
            "assignment": "Assignment",
            "update": "Status Update",
            "completion": "Completion",
            "reminder": "Reminder",
            "mention": "Mention",
            "system": "System",
        }
        return labels.get(self.category_key, "System")

    @property
    def action_label(self) -> str:
        if not self.related_request:
            return "View"
        if self.category_key in {"update", "completion", "mention"}:
            return "Review Update"
        if self.category_key in {"new_request", "assignment", "reminder"}:
            return "Open Request"
        return "Manage"

    @property
    def icon_class(self) -> str:
        icons = {
            "new_request": "bi-plus-circle-fill",
            "assignment": "bi-person-workspace",
            "update": "bi-chat-left-text-fill",
            "completion": "bi-check2-circle",
            "reminder": "bi-alarm",
            "mention": "bi-at",
            "system": "bi-bell",
        }
        return icons.get(self.category_key, "bi-bell")


class StatusLog(models.Model):
    request = models.ForeignKey(Request, on_delete=models.CASCADE, related_name="status_logs")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="status_logs")
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering: ClassVar[list[str]] = ["created_at"]

    def __str__(self) -> str:
        return f"{self.request.reference_code or 'Request'}: {self.author.get_full_name() or self.author.username}"


class FormDefinition(models.Model):
    key = models.CharField(max_length=100, unique=True)
    draft = models.JSONField(default=dict)
    revision = models.PositiveBigIntegerField(default=0)
    published_version = models.ForeignKey("FormVersion", null=True, blank=True, on_delete=models.PROTECT, related_name="published_definitions")
    updated_at = models.DateTimeField(auto_now=True)

    def clean(self):
        if self.published_version_id and self.published_version.definition_id != self.pk:
            raise ValidationError("Published version belongs to another form.")


class ImmutableFormQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("Published versions and audit events are immutable.")

    def delete(self):
        raise ValidationError("Published versions and audit events are immutable.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Published versions and audit events are immutable.")

    def bulk_create(self, objs, *args, **kwargs):
        if kwargs.get("update_conflicts"):
            raise ValidationError("Published versions and audit events are immutable.")
        return super().bulk_create(objs, *args, **kwargs)


class ImmutableFormRecord(models.Model):
    objects = ImmutableFormQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding or (self.pk is not None and type(self).objects.filter(pk=self.pk).exists()):
            raise ValidationError("Published versions and audit events are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Published versions and audit events are immutable.")


class FormVersion(ImmutableFormRecord):
    definition = models.ForeignKey(FormDefinition, on_delete=models.PROTECT, related_name="versions")
    number = models.PositiveIntegerField()
    schema = models.JSONField(default=dict)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="form_versions")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering: ClassVar[list[str]] = ["-number"]
        constraints: ClassVar[list[models.BaseConstraint]] = [models.UniqueConstraint(fields=["definition", "number"], name="unique_form_version_number")]


class FormAnswerSet(models.Model):
    definition = models.ForeignKey(FormDefinition, on_delete=models.PROTECT, related_name="answer_sets")
    content_type = models.ForeignKey(ContentType, on_delete=models.PROTECT)
    object_id = models.PositiveBigIntegerField()
    schema_version = models.ForeignKey(FormVersion, null=True, blank=True, on_delete=models.PROTECT, related_name="answer_sets")
    answers = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [models.UniqueConstraint(fields=["definition", "content_type", "object_id"], name="unique_form_record_answers")]

    def clean(self):
        from .form_editor import get_form_class
        model = getattr(getattr(get_form_class(self.definition.key), "_meta", None), "model", None)
        if model is None or self.content_type.model_class() is not model:
            raise ValidationError("Record type is not allowed for this form.")
        if self.schema_version_id and self.schema_version.definition_id != self.definition_id:
            raise ValidationError("Answer version belongs to another form.")


class FormEditorAuditEvent(ImmutableFormRecord):
    definition = models.ForeignKey(FormDefinition, on_delete=models.PROTECT, related_name="audit_events")
    action = models.CharField(max_length=20)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="form_editor_events")
    revision = models.PositiveBigIntegerField()
    version = models.ForeignKey(FormVersion, null=True, blank=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    details = models.JSONField(default=dict)

    class Meta:
        ordering: ClassVar[list[str]] = ["-created_at", "-pk"]

class OutlookConnection(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    session_hash = models.CharField(max_length=64)
    tenant_id = models.CharField(max_length=64)
    mailbox_oid = models.CharField(max_length=64)
    encrypted_cache = models.TextField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [models.UniqueConstraint(fields=["user", "session_hash"], name="outlook_user_session_unique")]


class OutlookOAuthAttempt(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    session_hash = models.CharField(max_length=64)
    state_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    consumed = models.BooleanField(default=False)


class OutlookSqrDraft(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    submission = models.ForeignKey(SqrSubmission, on_delete=models.CASCADE)
    tenant_id = models.CharField(max_length=64)
    mailbox_oid = models.CharField(max_length=64)
    correlation_id = models.UUIDField(unique=True)
    # Pending is durable before Graph POST: an uncertain result only permits reconciliation.
    state = models.CharField(max_length=16, default="new")
    message_id = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints: ClassVar[list[models.BaseConstraint]] = [models.UniqueConstraint(fields=["user", "tenant_id", "mailbox_oid", "submission"], name="outlook_user_mailbox_sqr_unique")]


class QuarantinedUpload(models.Model):
    """Private work ledger. Receiving rows reserve space but are never scan jobs."""

    RECEIVING = "receiving"
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    version = models.UUIDField(default=uuid4, editable=False)
    source = models.OneToOneField(
        'self', null=True, editable=False, on_delete=models.PROTECT, related_name='derived_output',
    )
    verdict = models.CharField(max_length=24, blank=True, editable=False, choices=[
        (v.value, v.name) for v in (Verdict.COMPLETE_CLEAN, Verdict.DETECTED)
    ])
    attempts = models.PositiveSmallIntegerField(default=0, editable=False)
    next_attempt_at = models.DateTimeField(null=True, editable=False)
    storage_identity = models.CharField(max_length=160, blank=True, editable=False)
    removed_at = models.DateTimeField(null=True, editable=False)
    cleanup_started_at = models.DateTimeField(null=True, editable=False)
    cleanup_failed = models.BooleanField(default=False, editable=False)
    # Keep the cleanup record even if the actor or target is deleted.
    owner_id = models.PositiveBigIntegerField(db_index=True)
    purpose = models.CharField(max_length=32, choices=[(p.value, p.name) for p in Purpose])
    target_id = models.CharField(max_length=128)
    target_revision = models.CharField(max_length=128)
    state = models.CharField(
        max_length=32, default=RECEIVING,
        choices=[(RECEIVING, "Receiving"), *((s.value, s.name) for s in State)],
    )
    size_bytes = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()

    class Meta:
        default_permissions = ()
        indexes = [models.Index(fields=["state", "created_at"], name="quarantine_work_idx")]
        constraints = [
            models.CheckConstraint(
                condition=Q(size_bytes__gt=0) & Q(expires_at__gt=models.F("created_at"))
                & (Q(state="receiving", sha256="") | (~Q(state="receiving") & ~Q(sha256=""))),
                name="quarantine_registration_valid",
            ),
        ]

    def receipt(self) -> Receipt:
        return Receipt(
            content=ContentRef(self.pk, self.version.hex, self.sha256),
            owner_id=self.owner_id, purpose=Purpose(self.purpose), target_id=self.target_id,
            target_revision=self.target_revision, expires_at=self.expires_at,
        )


class QuarantineScanEvent(models.Model):
    """Minimal scan evidence retained separately from short-lived work and bytes."""

    correlation_id = models.UUIDField(primary_key=True, editable=False)
    submission_id = models.UUIDField()
    version = models.UUIDField()
    provider = models.CharField(max_length=48)
    policy = models.CharField(max_length=48)
    outcome = models.CharField(max_length=24, choices=[(v.value, v.name) for v in Verdict])
    recorded_at = models.DateTimeField(db_index=True)

    class Meta:
        default_permissions = ()


class AssistantUsageLimit(models.Model):
    scope_key = models.CharField(max_length=96, unique=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="+",
    )
    window_started_at = models.DateTimeField(null=True, blank=True)
    request_count = models.PositiveSmallIntegerField(default=0)
    lease_owner = models.UUIDField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    session_generation = models.PositiveIntegerField(default=0)
    session_expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes: ClassVar[list[models.Index]] = [
            models.Index(
                fields=["lease_expires_at"],
                name="assistant_lease_expiry_idx",
            ),
        ]
