from datetime import date, datetime, time, timedelta
from typing import ClassVar
from uuid import uuid4

from django.contrib.auth.models import AbstractUser
from django.core.validators import MaxValueValidator, RegexValidator
from django.db import models
from django.utils import timezone

from .storage import DatabaseMediaStorage
from .themes import custom_theme_style, custom_theme_vars


def user_profile_photo_upload_to(instance, filename):
    suffix = ""
    if filename and "." in filename:
        suffix = f".{filename.rsplit('.', 1)[-1]}"
    return f"profile_photos/{uuid4().hex}{suffix}"


class ProfilePhotoRevision(models.Model):
    """Current replacement intent and fingerprint of the expected profile photo key."""

    user = models.OneToOneField('User', primary_key=True, on_delete=models.CASCADE, related_name='+')
    revision = models.UUIDField(default=uuid4, editable=False)
    photo_key = models.CharField(max_length=64, editable=False)

    class Meta:
        default_permissions = ()


class StoredFile(models.Model):
    name = models.CharField(max_length=255, unique=True)
    original_name = models.CharField(max_length=255, blank=True)
    content_type = models.CharField(max_length=100, blank=True)
    size = models.PositiveIntegerField(default=0)
    data = models.BinaryField(editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering: ClassVar[list[str]] = ["-updated_at"]

    def __str__(self):
        return self.name


class BackupSnapshot(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey("User", null=True, on_delete=models.SET_NULL, related_name="backup_snapshots")
    reason = models.CharField(max_length=255, default="Manual backup")
    payload = models.JSONField()
    size = models.PositiveBigIntegerField()
    checksum = models.CharField(max_length=64)
    counts = models.JSONField(default=dict)
    status = models.CharField(max_length=20, default="ready")

    class Meta:
        ordering: ClassVar[list[str]] = ["-created_at", "-pk"]


class RecoveryEvent(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    actor = models.ForeignKey("User", null=True, on_delete=models.SET_NULL, related_name="recovery_events")
    snapshot = models.ForeignKey(BackupSnapshot, null=True, blank=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=20)
    outcome = models.CharField(max_length=20)
    details = models.JSONField(default=dict)

    class Meta:
        ordering: ClassVar[list[str]] = ["-created_at", "-pk"]


class RecoveryPreview(models.Model):
    token = models.UUIDField(default=uuid4, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    created_by = models.ForeignKey("User", on_delete=models.CASCADE)
    snapshot = models.ForeignKey(BackupSnapshot, null=True, blank=True, on_delete=models.SET_NULL)
    payload = models.JSONField()
    consumed_at = models.DateTimeField(null=True, blank=True)


class LoginThrottleBucket(models.Model):
    key = models.CharField(primary_key=True, max_length=64)
    expires_at = models.DateTimeField(db_index=True)
    source_attempts = models.PositiveSmallIntegerField(default=0)
    reservations = models.JSONField(default=list)
    failed_tokens = models.JSONField(default=list)


class SessionIdleDeadline(models.Model):
    session = models.OneToOneField(
        "sessions.Session", on_delete=models.DB_CASCADE, primary_key=True, related_name="idle_timeout",
    )
    deadline = models.DateTimeField()


class SignInLog(models.Model):
    """One row per sign-in session or failed sign-in attempt."""

    class Outcome(models.TextChoices):
        SIGNED_IN = "signed_in", "Signed in"
        FAILED = "failed", "Failed"

    class EndReason(models.TextChoices):
        SIGNED_OUT = "signed_out", "Signed out"
        IDLE_TIMEOUT = "idle_timeout", "Idle timeout"

    class IPSource(models.TextChoices):
        PEER = "peer", "Connection address"
        IGNORED = "ignored", "Forwarding ignored"
        FORWARDED = "forwarded", "Trusted proxy"
        PROXY = "proxy", "Proxy only"
        UNKNOWN = "unknown", "Unavailable"

    user = models.ForeignKey("User", null=True, blank=True, on_delete=models.SET_NULL, related_name="sign_in_logs")
    username = models.CharField(max_length=150, blank=True)
    role = models.CharField(max_length=20, blank=True)
    outcome = models.CharField(max_length=20, choices=Outcome.choices, default=Outcome.SIGNED_IN)
    failure_reason = models.CharField(max_length=120, blank=True)
    session_key = models.CharField(max_length=40, blank=True, db_index=True)
    started_at = models.DateTimeField(default=timezone.now, db_index=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    signed_out_at = models.DateTimeField(null=True, blank=True)
    end_reason = models.CharField(max_length=20, choices=EndReason.choices, blank=True)
    ip_address = models.CharField(max_length=45, blank=True)
    ip_source = models.CharField(max_length=12, choices=IPSource.choices, blank=True, default="", db_default="")
    ip_location = models.CharField(max_length=255, blank=True, default="", db_default="")
    browser_public_ip = models.CharField(max_length=45, blank=True, default="", db_default="")
    browser_ip_location = models.CharField(max_length=255, blank=True, default="", db_default="")
    browser_observed_at = models.DateTimeField(null=True, blank=True)
    user_agent = models.CharField(max_length=500, blank=True)
    browser = models.CharField(max_length=40, blank=True)
    operating_system = models.CharField(max_length=40, blank=True)
    device_type = models.CharField(max_length=20, blank=True)

    class Meta:
        ordering: ClassVar[list[str]] = ["-started_at", "-pk"]
        verbose_name = "sign-in log"
        verbose_name_plural = "sign-in logs"


class SignInDeviceLocation(models.Model):
    """One voluntary device reading, or its outcome, for a single successful sign-in."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        OFFERED = "offered", "Offered"
        CAPTURED = "captured", "Captured"
        DECLINED = "declined", "Not shared"
        DENIED = "denied", "Permission denied"
        UNSUPPORTED = "unsupported", "Browser unsupported"
        INSECURE = "insecure", "Secure connection required"
        TIMEOUT = "timeout", "Timed out"
        UNAVAILABLE = "unavailable", "Position unavailable"

    OPEN_STATUSES = (Status.PENDING, Status.OFFERED)
    FAILURE_STATUSES = (
        Status.DECLINED,
        Status.DENIED,
        Status.UNSUPPORTED,
        Status.INSECURE,
        Status.TIMEOUT,
        Status.UNAVAILABLE,
    )

    log = models.OneToOneField(
        SignInLog, on_delete=models.CASCADE, related_name="device_location",
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    expires_at = models.DateTimeField()
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    accuracy = models.FloatField(null=True, blank=True)
    captured_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "sign-in device location"
        verbose_name_plural = "sign-in device locations"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=models.Q(status__in=[
                    "pending", "offered", "captured", "declined", "denied",
                    "unsupported", "insecure", "timeout", "unavailable",
                ]),
                name="accounts_device_location_status_valid",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status="captured",
                        latitude__isnull=False,
                        longitude__isnull=False,
                        accuracy__isnull=False,
                        captured_at__isnull=False,
                        received_at__isnull=False,
                    )
                    | (
                        ~models.Q(status="captured")
                        & models.Q(
                            latitude__isnull=True,
                            longitude__isnull=True,
                            accuracy__isnull=True,
                            captured_at__isnull=True,
                            received_at__isnull=True,
                        )
                    )
                ),
                name="accounts_device_location_reading_matches_status",
            ),
            models.CheckConstraint(
                condition=models.Q(latitude__isnull=True) | models.Q(latitude__gte=-90, latitude__lte=90),
                name="accounts_device_location_latitude_range",
            ),
            models.CheckConstraint(
                condition=models.Q(longitude__isnull=True) | models.Q(longitude__gte=-180, longitude__lte=180),
                name="accounts_device_location_longitude_range",
            ),
            models.CheckConstraint(
                condition=models.Q(accuracy__isnull=True) | models.Q(accuracy__gt=0),
                name="accounts_device_location_accuracy_positive",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.log_id}: {self.status}"


class User(AbstractUser):
    class Roles(models.TextChoices):
        REQUESTOR = "requestor", "Requestor"
        REQUESTOR_ESS = "requestor_ess", "Requestor-ESS"
        PM_ESS = "pm_ess", "PM-ESS"
        PM_ESG = "pm_esg", "PM-ESG"
        ENGINEER = "engineer", "Engineer"
        ON_HOLD = "on_hold", "On Hold"
        ADMIN = "admin", "Admin"

    phone_number = models.CharField(
        max_length=20,
        blank=True,
        validators=[RegexValidator(r"^[0-9+\-() ]*$", "Phone number contains invalid characters.")],
    )
    DEFAULT_THEME = "default"
    CUSTOM_THEME = "custom"
    CHRISTMAS_DEFAULT_START = date(2026, 11, 6)
    CHRISTMAS_DEFAULT_END = date(2026, 12, 31)
    THEME_CHOICES: ClassVar[list[tuple[str, str]]] = [
        (DEFAULT_THEME, "Default"),
        ("blue", "Blue"),
        ("teal", "Teal"),
        ("violet", "Violet"),
        ("amber", "Amber"),
        ("oled", "Black OLED"),
        ("christmas", "Christmas"),
    ]
    # Retired themes remain valid for saved accounts and older clients.
    BANNER_GRADIENT_CHOICES: ClassVar[list[tuple[str, str]]] = [
        *THEME_CHOICES,
        ("sunset", "Sunset"),
        ("forest", "Forest"),
        ("crimson", "Crimson"),
        ("slate", "Slate"),
        ("aurora", "Aurora"),
        ("rose", "Rose"),
        ("ocean", "Ocean"),
        (CUSTOM_THEME, "Custom"),
    ]
    HEX_COLOR_VALIDATOR = RegexValidator(r"^#[0-9a-fA-F]{6}$", "Enter a colour as #RRGGBB.")

    profile_photo = models.FileField(
        upload_to=user_profile_photo_upload_to,
        storage=DatabaseMediaStorage(),
        blank=True,
        null=True,
    )
    banner_gradient = models.CharField(
        max_length=20,
        choices=BANNER_GRADIENT_CHOICES,
        default=DEFAULT_THEME,
        blank=True,
    )
    christmas_default_overridden = models.BooleanField(default=False, db_default=False, editable=False)
    custom_theme_primary = models.CharField(max_length=7, blank=True, default="", validators=[HEX_COLOR_VALIDATOR])
    custom_theme_secondary = models.CharField(max_length=7, blank=True, default="", validators=[HEX_COLOR_VALIDATOR])
    custom_theme_tertiary = models.CharField(max_length=7, blank=True, default="", validators=[HEX_COLOR_VALIDATOR])
    role =  models.CharField(max_length=20, choices=Roles.choices, default=Roles.REQUESTOR)
    department = models.CharField(max_length=100, blank=True, default="")
    REQUESTOR_ROLES = (Roles.REQUESTOR, Roles.REQUESTOR_ESS)
    REQUEST_CREATOR_ROLES = (Roles.REQUESTOR, Roles.REQUESTOR_ESS, Roles.PM_ESS, Roles.PM_ESG, Roles.ADMIN)
    ENGINEER_ACCESS_ROLES = (Roles.ENGINEER, Roles.ON_HOLD)
    ASSIGNABLE_ENGINEER_ROLES = (Roles.ENGINEER,)
    profile_completed = models.BooleanField(default=False)
    must_change_password = models.BooleanField(default=False)
    show_chatbot = models.BooleanField(default=False, verbose_name="Show AI Chatbot")
    idle_timeout_enabled = models.BooleanField(default=True, verbose_name="5-Minute Idle Timeout")
    show_login_banner = models.BooleanField(default=True, verbose_name="Welcome Banner on Login")

    # ── Appearance / Performance / Accessibility preferences ─────────────
    # All default to current behaviour so existing users see no change.
    pref_compact_tables = models.BooleanField(
        default=False, verbose_name="Compact Tables",
        help_text="Denser rows and tighter spacing on data tables.",
    )
    pref_large_text = models.BooleanField(
        default=False, verbose_name="Large Text",
        help_text="Increase the base font size across the app.",
    )
    pref_reduce_effects = models.BooleanField(
        default=False, verbose_name="Reduce Visual Effects",
        help_text="Disable glass blur and animated background effects for better performance.",
    )
    pref_reduce_motion = models.BooleanField(
        default=False, verbose_name="Reduce Motion",
        help_text="Disable entrance animations and smooth scrolling.",
    )

    CHRISTMAS_EFFECT_FIELDS = (
        "pref_christmas_enabled", "pref_christmas_border", "pref_christmas_snow",
        "pref_christmas_lights", "pref_christmas_cursor", "pref_christmas_clicks",
        "pref_christmas_santa",
    )
    pref_christmas_enabled = models.BooleanField(
        default=True, verbose_name="Festive effects",
        help_text="Turn all effects off without changing your individual selections.",
    )
    pref_christmas_border = models.BooleanField(
        default=True, verbose_name="Border decoration",
        help_text="Frame your workspace with festive pine and berries.",
    )
    pref_christmas_snow = models.BooleanField(
        default=True, verbose_name="Falling snow",
        help_text="Soft snowfall behind your workspace.",
    )
    pref_christmas_lights = models.BooleanField(
        default=True, verbose_name="Navbar lights",
        help_text="Multicolour lights around the navigation bar.",
    )
    CHRISTMAS_LIGHT_FLOW_MAX = 20
    pref_christmas_light_flow = models.PositiveSmallIntegerField(
        default=CHRISTMAS_LIGHT_FLOW_MAX, db_default=CHRISTMAS_LIGHT_FLOW_MAX,
        validators=[MaxValueValidator(CHRISTMAS_LIGHT_FLOW_MAX)],
    )
    pref_christmas_cursor = models.BooleanField(
        default=True, verbose_name="Snowflake cursor",
        help_text="Use a snowflake pointer on clickable controls.",
    )
    pref_christmas_clicks = models.BooleanField(
        default=True, verbose_name="Click snowflakes",
        help_text="Scatter snowflakes with each mouse click.",
    )
    pref_christmas_santa = models.BooleanField(
        default=True, verbose_name="Santa flyover",
        help_text="Santa flies past when you switch light/dark mode.",
    )

    @property
    def christmas_effects_preferences(self) -> dict[str, bool | int]:
        return {
            **{name[len("pref_christmas_"):]: getattr(self, name) for name in self.CHRISTMAS_EFFECT_FIELDS},
            "light_flow": self.pref_christmas_light_flow,
        }

    @property
    def custom_theme_colors(self):
        return (self.custom_theme_primary, self.custom_theme_secondary, self.custom_theme_tertiary)

    @classmethod
    def christmas_default_active(cls):
        today = timezone.localdate(timezone=timezone.get_default_timezone())
        return cls.CHRISTMAS_DEFAULT_START <= today <= cls.CHRISTMAS_DEFAULT_END

    @property
    def uses_christmas_default(self):
        return not self.christmas_default_overridden and self.christmas_default_active()

    @property
    def christmas_default_expires_at(self):
        return datetime.combine(
            self.CHRISTMAS_DEFAULT_END + timedelta(days=1), time.min,
            tzinfo=timezone.get_default_timezone(),
        )

    @property
    def account_theme(self):
        """Seasonal default or validated saved theme; invalid palettes use the original default."""
        if self.uses_christmas_default:
            return "christmas"
        theme = self.banner_gradient
        if theme not in dict(self.BANNER_GRADIENT_CHOICES):
            return self.DEFAULT_THEME
        if theme == self.CUSTOM_THEME and not custom_theme_vars(*self.custom_theme_colors):
            return self.DEFAULT_THEME
        return theme

    @property
    def account_theme_style(self):
        if self.account_theme != self.CUSTOM_THEME:
            return ""
        return custom_theme_style(*self.custom_theme_colors)

    @property
    def account_theme_label(self):
        return dict(self.BANNER_GRADIENT_CHOICES)[self.account_theme]

    def must_complete_profile(self) -> bool:
        required_fields = [self.email, self.phone_number, self.profile_photo]
        return not self.profile_completed or any(not value for value in required_fields)

    def mark_profile_complete(self):
        self.profile_completed = True
        self.save(update_fields=["profile_completed"])

    @property
    def profile_photo_url(self):
        if not self.profile_photo:
            return ""
        try:
            url = self.profile_photo.url
        except ValueError:
            return ""
        return url

    @property
    def is_engineer_access_role(self) -> bool:
        return self.role in self.ENGINEER_ACCESS_ROLES
