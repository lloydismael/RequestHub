import os
from pathlib import Path
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

DEBUG = os.getenv("DJANGO_DEBUG", "False").lower() == "true"
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "").strip()
if DEBUG:
    if not SECRET_KEY:
        SECRET_KEY = "insecure-development-key"
elif not SECRET_KEY or SECRET_KEY == "insecure-development-key":
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY must be set to a non-default value when DJANGO_DEBUG is False."
    )

APP_VERSION = os.getenv("APP_VERSION", "dev")
PUBLIC_BASE_URL = os.getenv("DJANGO_PUBLIC_BASE_URL", "https://esgrequesthub.com").strip().rstrip("/")
public_url = urlsplit(PUBLIC_BASE_URL)
if (
    public_url.scheme not in (("http", "https") if DEBUG else ("https",))
    or not public_url.hostname
    or public_url.username is not None
    or public_url.password is not None
    or public_url.path
    or public_url.query
    or public_url.fragment
):
    raise ImproperlyConfigured("DJANGO_PUBLIC_BASE_URL must be an absolute HTTPS origin (HTTP is allowed in DEBUG).")
ALLOWED_HOSTS = [host.strip() for host in os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if host.strip()]

primary_domains = [
    host.strip()
    for host in os.getenv("DJANGO_PRIMARY_DOMAIN", "esgrequesthub.com").split(",")
    if host.strip()
]
for primary_domain in primary_domains:
    if primary_domain not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(primary_domain)

website_hostname = os.getenv("WEBSITE_HOSTNAME")
if website_hostname and website_hostname not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(website_hostname)

csrf_hosts = [host.strip() for host in os.getenv("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if host.strip()]
if website_hostname:
    csrf_hosts.append(f"https://{website_hostname}")
if primary_domains:
    schemes = ("https", "http") if DEBUG else ("https",)
    for primary_domain in primary_domains:
        for scheme in schemes:
            origin = f"{scheme}://{primary_domain}"
            if origin not in csrf_hosts:
                csrf_hosts.append(origin)
if csrf_hosts:
    CSRF_TRUSTED_ORIGINS = csrf_hosts

INSTALLED_APPS = [
    "accounts.apps.RequestHubAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "accounts.apps.AccountsConfig",
    "hub.apps.HubConfig",
]

telemetry_enabled = os.getenv("AZURE_TELEMETRY_ENABLED", "false").lower()
if telemetry_enabled not in ("true", "false"):
    raise ImproperlyConfigured("AZURE_TELEMETRY_ENABLED must be true or false.")
AZURE_TELEMETRY_ENABLED = telemetry_enabled == "true"
AZURE_MONITOR_AUTH_MODE = os.getenv("AZURE_MONITOR_AUTH_MODE", "managed_identity").strip().lower()
AZURE_MONITOR_ON_APP_SERVICE = bool(website_hostname or os.getenv("WEBSITE_SITE_NAME"))
AZURE_MONITOR_POSTGRES_RESOURCE_ID = os.getenv("AZURE_MONITOR_POSTGRES_RESOURCE_ID", "").strip()
AZURE_MONITOR_WEB_APP_RESOURCE_ID = os.getenv("AZURE_MONITOR_WEB_APP_RESOURCE_ID", "").strip()

PAGE_PERFORMANCE_ENABLED = (
    os.getenv("DJANGO_PAGE_PERFORMANCE_ENABLED", "false").lower() == "true"
    and (DEBUG or os.getenv("DJANGO_ENVIRONMENT", "").lower() == "staging")
)
if PAGE_PERFORMANCE_ENABLED:
    LOGGING = {
        "version": 1,
        "disable_existing_loggers": False,
        "handlers": {"performance_console": {"class": "logging.StreamHandler"}},
        "loggers": {"hub.performance": {"handlers": ["performance_console"], "level": "INFO", "propagate": False}},
    }

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "hub.middleware.PagePerformanceMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "hub.middleware.MonitoringMiddleware",
    "accounts.middleware.IdleAwareSessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "accounts.middleware.IdleTimeoutMiddleware",
    "accounts.device_location.DeviceLocationMiddleware",
    "accounts.middleware.PasswordChangeRequiredMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
if AZURE_TELEMETRY_ENABLED:
    MIDDLEWARE.insert(1, "request_hub.telemetry.TelemetryMiddleware")

ROOT_URLCONF = "request_hub.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "accounts.sign_in_observation.browser_context",
                "hub.context_processors.notification_badges",
                "hub.context_processors.assistant_widget",
            ],
        },
    },
]

WSGI_APPLICATION = "request_hub.wsgi.application"
ASGI_APPLICATION = "request_hub.asgi.application"

DB_NAME = os.getenv("DB_NAME", "postgres")
DB_USER = os.getenv("DB_USER", "postgres" if DEBUG else "")
DB_PASSWORD = os.getenv("DB_PASSWORD", "postgres" if DEBUG else "")
DB_HOST = os.getenv("DB_HOST", "localhost" if DEBUG else "")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_SSLMODE = os.getenv("DB_SSLMODE", "" if DEBUG else "require")
DB_SSLROOTCERT = os.getenv("DB_SSLROOTCERT")
DB_CONN_MAX_AGE = int(os.getenv("DB_CONN_MAX_AGE", "60"))

if not DEBUG and (not DB_HOST or not DB_USER or not DB_PASSWORD):
    raise ImproperlyConfigured("DB_HOST, DB_USER, and DB_PASSWORD are required when DJANGO_DEBUG is False.")

db_options = {
    "connect_timeout": 5,
    "keepalives_idle": 15,
    "keepalives_interval": 5,
    "keepalives_count": 3,
    "tcp_user_timeout": 15000,
}
if DB_SSLMODE:
    db_options["sslmode"] = DB_SSLMODE
if DB_SSLROOTCERT:
    db_options["sslrootcert"] = DB_SSLROOTCERT

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": DB_NAME,
        "USER": DB_USER,
        "PASSWORD": DB_PASSWORD,
        "HOST": DB_HOST,
        "PORT": DB_PORT,
        "CONN_MAX_AGE": DB_CONN_MAX_AGE,
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": db_options,
    }
}

lookup_redis_url = os.getenv("REDIS_LOOKUP_URL", "").strip()
if lookup_redis_url:
    lookup_redis = urlsplit(lookup_redis_url)
    if (
        lookup_redis.scheme not in (("redis", "rediss") if DEBUG else ("rediss",))
        or not lookup_redis.hostname
        or lookup_redis.query
        or lookup_redis.fragment
    ):
        raise ImproperlyConfigured("REDIS_LOOKUP_URL must be a Redis URL without a query or fragment (TLS is required outside DEBUG).")
    CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
        "shared_lookups": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": [lookup_redis_url],
            "KEY_PREFIX": "requesthub:lookups",
            "OPTIONS": {
                "serializer": "hub.services.lookup_cache.LookupSerializer",
                "socket_connect_timeout": 0.2,
                "socket_timeout": 0.2,
            },
        },
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Manila"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

media_url_setting = os.getenv("DJANGO_MEDIA_URL", "media/").strip()
if not media_url_setting.startswith("/"):
    media_url_setting = f"/{media_url_setting}"
if not media_url_setting.endswith("/"):
    media_url_setting = f"{media_url_setting}/"
MEDIA_URL = media_url_setting

media_root_setting = os.getenv("DJANGO_MEDIA_ROOT")
if media_root_setting:
    MEDIA_ROOT = Path(media_root_setting).expanduser()
else:
    MEDIA_ROOT = BASE_DIR / "media"

try:
    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
except OSError:
    # Some deployment targets provide a read-only mount during build; skip creation errors.
    pass

# Opt-in intake only. Never fall back to MEDIA_ROOT or global upload handlers.
QUARANTINE_ROOT = os.getenv("DJANGO_QUARANTINE_ROOT", "").strip()
QUARANTINE_RECOVERY_ROOT = os.getenv("DJANGO_QUARANTINE_RECOVERY_ROOT", "").strip()
QUARANTINE_MAX_PER_OWNER = 5
QUARANTINE_MAX_FILES = 100
QUARANTINE_MAX_BYTES = 250 * 1024 * 1024
QUARANTINE_EXPIRY_HOURS = 24
QUARANTINE_ALERT_MINUTES = 15
QUARANTINE_RETRY_MINUTES = (1, 2, 4, 8, 16, 32, 60)
QUARANTINE_MAX_ATTEMPTS = 28
QUARANTINE_EVENT_RETENTION_DAYS = 30

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
AUTH_USER_MODEL = "accounts.User"

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "hub:dashboard"
LOGOUT_REDIRECT_URL = "login"
TRUSTED_PROXY_CIDRS = [
    value.strip()
    for value in os.getenv("TRUSTED_PROXY_CIDRS", "").split(",")
    if value.strip()
]
SIGN_IN_CITY_DB = os.getenv("SIGN_IN_CITY_DB", "").strip()
SIGN_IN_DEVICE_LOCATION_ENABLED = os.getenv("SIGN_IN_DEVICE_LOCATION_ENABLED", "").lower() == "true"
SIGN_IN_PLACE_DB = os.getenv("SIGN_IN_PLACE_DB", "").strip()
SIGN_IN_MAP_MBTILES = os.getenv("SIGN_IN_MAP_MBTILES", "").strip()
SIGN_IN_OBSERVER_PRIVATE_KEY = os.getenv("SIGN_IN_OBSERVER_PRIVATE_KEY", "").strip()
SIGN_IN_OBSERVER_ORIGINS = tuple(
    origin.strip() for origin in os.getenv("SIGN_IN_OBSERVER_ORIGINS", "").split(",") if origin.strip()
)
SIGN_IN_F5_ENABLED = DEBUG and os.getenv("SIGN_IN_F5_ENABLED", "").lower() == "true"
SIGN_IN_F5_ORIGIN = os.getenv("SIGN_IN_F5_ORIGIN", "").strip()
SIGN_IN_F5_OBSERVER_URL = os.getenv("SIGN_IN_F5_OBSERVER_URL", "").strip()
SIGN_IN_F5_PUBLIC_KEY = os.getenv("SIGN_IN_F5_PUBLIC_KEY", "").strip()

# Session security: expire the session cookie when the browser is closed so
# users must log in again after closing the tab/window. SERVER-SIDE age is
# capped at 8 hours (28 800 s) as a fallback for browsers that restore tabs.
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
SESSION_COOKIE_AGE = 28800  # 8 hours in seconds
IDLE_TIMEOUT_SECONDS = 6 * 60
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

if not DEBUG:
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

AUTHENTICATION_BACKENDS = [
    "accounts.backends.CaseInsensitiveUsernameBackend",
]

EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
DEFAULT_FROM_EMAIL = os.getenv("DJANGO_DEFAULT_FROM_EMAIL", "ESG Request Hub <no-reply@esgrequesthub.com>")

# Azure Communication Services Email
ACS_EMAIL_CONNECTION_STRING = os.getenv("ACS_EMAIL_CONNECTION_STRING", "").strip()
ACS_EMAIL_SENDER = os.getenv(
    "ACS_EMAIL_SENDER",
    "DoNotReply@esgrequesthub.com",
).strip()

# Microsoft Graph (MSAL) integration scoped to the phildata tenant.
PHILDATA_TENANT_ID = os.getenv("PHILDATA_TENANT_ID", "").strip()
PHILDATA_CLIENT_ID = os.getenv("PHILDATA_CLIENT_ID", "").strip()
PHILDATA_CLIENT_SECRET = os.getenv("PHILDATA_CLIENT_SECRET", "").strip()
PHILDATA_DOMAIN = os.getenv("PHILDATA_DOMAIN", "phildata.com").strip().lower()
PHILDATA_GRAPH_SCOPE = [
    scope.strip()
    for scope in os.getenv("PHILDATA_GRAPH_SCOPE", "https://graph.microsoft.com/.default").split(",")
    if scope.strip()
]

PROFILE_COMPLETION_EXEMPT_URLS = [
    "accounts:update",
    "logout",
    "healthz",
]

if os.getenv("DJANGO_DEFAULT_USER_PASSWORD"):
    raise ImproperlyConfigured(
        "DJANGO_DEFAULT_USER_PASSWORD has been removed. Delete it from .env and platform settings. "
        "Admin password resets now issue a one-time temporary password."
    )

# Separate delegated Microsoft 365 SQR integration (never application permissions).
SQR_OUTLOOK_TENANT_ID = os.getenv("SQR_OUTLOOK_TENANT_ID", "").strip()
SQR_OUTLOOK_CLIENT_ID = os.getenv("SQR_OUTLOOK_CLIENT_ID", "").strip()
SQR_OUTLOOK_CLIENT_SECRET = os.getenv("SQR_OUTLOOK_CLIENT_SECRET", "").strip()
SQR_OUTLOOK_REDIRECT_URI = os.getenv("SQR_OUTLOOK_REDIRECT_URI", "").strip()
SQR_OUTLOOK_TOKEN_KEY = os.getenv("SQR_OUTLOOK_TOKEN_KEY", "").strip()
# PFX certificate takes precedence over SQR_OUTLOOK_CLIENT_SECRET when the file exists.
SQR_OUTLOOK_CERT_PATH = os.getenv("SQR_OUTLOOK_CERT_PATH", "").strip()
SQR_OUTLOOK_CERT_PASSWORD = os.getenv("SQR_OUTLOOK_CERT_PASSWORD", "")

AI_ASSISTANT_NATIVE_ENABLED = (
    os.getenv("AI_ASSISTANT_NATIVE_ENABLED", "false").strip().lower() == "true"
)
# Site-wide switch for the seasonal Christmas login default and remembered post-season choices.
CHRISTMAS_LOGIN_THEME_ENABLED = (
    os.getenv("CHRISTMAS_LOGIN_THEME_ENABLED", "true").strip().lower() == "true"
)
AZURE_AI_BASE_URL = os.getenv("AZURE_AI_BASE_URL", "")
AZURE_AI_DEPLOYMENT = os.getenv("AZURE_AI_DEPLOYMENT", "").strip()
AZURE_AI_AUTH_MODE = os.getenv("AZURE_AI_AUTH_MODE", "managed_identity").strip()
AZURE_AI_TOKEN_SCOPE = os.getenv("AZURE_AI_TOKEN_SCOPE", "").strip()
AZURE_AI_API_KEY = os.getenv("AZURE_AI_API_KEY", "")
CSRF_FAILURE_VIEW = "hub.assistant_views.assistant_csrf_failure"
