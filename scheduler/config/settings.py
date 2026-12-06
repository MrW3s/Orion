import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Where the database and the generated secret key live. On the home lab this is
# a mounted volume (/data in Docker) so they survive upgrades and rebuilds.
DATA_DIR = Path(os.environ.get("ORION_DATA_DIR", BASE_DIR))
DATA_DIR.mkdir(parents=True, exist_ok=True)


def _secret_key() -> str:
    """ORION_SECRET_KEY if set; otherwise a random key made once and kept in DATA_DIR.
    It signs logins and encrypts users' AI API keys, so it must not change between restarts."""
    if os.environ.get("ORION_SECRET_KEY"):
        return os.environ["ORION_SECRET_KEY"]
    path = DATA_DIR / "secret.key"
    if not path.exists():
        import secrets
        path.write_text(secrets.token_urlsafe(50))
        try:
            path.chmod(0o600)
        except OSError:
            pass
    return path.read_text().strip()


# Secrets and debug come from the environment (Semgrep/ZAP findings, Sprint 4).
SECRET_KEY = _secret_key()
# Debug is off unless ORION_DEBUG=1, so error pages never list the URL patterns.
DEBUG = os.environ.get("ORION_DEBUG") == "1"
ALLOWED_HOSTS = [h.strip() for h in
                 os.environ.get("ORION_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()]

# Health checks inside the container/server always come from here.
ALLOWED_HOSTS += [h for h in ("localhost", "127.0.0.1") if h not in ALLOWED_HOSTS]

# The address people use, e.g. https://homelab.tail1234.ts.net (shown in Settings > MCP
# access, and trusted for form posts). Its host is allowed automatically.
ORION_PUBLIC_URL = os.environ.get("ORION_PUBLIC_URL", "").rstrip("/")
CSRF_TRUSTED_ORIGINS = [o.strip() for o in os.environ.get("ORION_CSRF_TRUSTED_ORIGINS", "").split(",")
                        if o.strip()]
if ORION_PUBLIC_URL:
    from urllib.parse import urlparse
    CSRF_TRUSTED_ORIGINS.append(ORION_PUBLIC_URL)
    _public_host = urlparse(ORION_PUBLIC_URL).hostname
    if _public_host and _public_host not in ALLOWED_HOSTS and "*" not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_public_host)

# Behind a reverse proxy that terminates HTTPS (Caddy, nginx, Tailscale serve/funnel),
# trust its X-Forwarded-Proto so Django knows the request was HTTPS.
if os.environ.get("ORION_BEHIND_PROXY") == "1":
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = True

INSTALLED_APPS = [
    "daphne",  # ASGI server so `runserver` also serves WebSockets (optional)
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "channels",
    # our modules
    "accounts",
    "projects",
    "tasks",
    "notifications",
    "clients",
    "ai",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Serves CSS/JS even with DEBUG off, in runserver and in Docker (story L3).
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    # Sends X-Frame-Options so other sites can't load Orion in a frame (ZAP: clickjacking).
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
        "accounts.context_processors.roles",
    ]},
}]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": Path(os.environ.get("ORION_DB_PATH", DATA_DIR / "db.sqlite3")),
        # Wait for a busy database instead of failing at once (several daphne threads).
        "OPTIONS": {"timeout": 20},
    }
}

# In-memory is fine for development with one server process.
# For production, switch to channels_redis.core.RedisChannelLayer.
CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
    ],
    "EXCEPTION_HANDLER": "common.api.domain_exception_handler",
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
TIME_ZONE = "America/New_York"
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
# Find app static files directly, so `runserver` works without collectstatic.
WHITENOISE_USE_FINDERS = True

# Django's standard password rules, used when admins create users and when
# users change their password.
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "login"

# --- Security hardening (Sprint 4, OWASP ZAP findings) ---
X_FRAME_OPTIONS = "DENY"
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True          # no script reads the CSRF cookie
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
# Only mark cookies Secure when the site is served over HTTPS.
_HTTPS = os.environ.get("ORION_HTTPS") == "1"
SESSION_COOKIE_SECURE = _HTTPS
CSRF_COOKIE_SECURE = _HTTPS

# STATIC_ROOT only exists after collectstatic (the Docker image runs it);
# in development WhiteNoise uses the finders instead, so skip its warning.
import warnings  # noqa: E402
warnings.filterwarnings("ignore", message="No directory at")

# Logs go to stdout so `docker logs orion` / `journalctl -u orion` show them.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": os.environ.get("ORION_LOG_LEVEL", "WARNING")},
}
