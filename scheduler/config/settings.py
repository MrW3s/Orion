import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Secrets and debug come from the environment (Semgrep/ZAP findings, Sprint 4).
# The fallback key is only for local development; set ORION_SECRET_KEY elsewhere.
SECRET_KEY = os.environ.get("ORION_SECRET_KEY", "dev-only-change-me")
# Debug is off unless ORION_DEBUG=1, so error pages never list the URL patterns.
DEBUG = os.environ.get("ORION_DEBUG") == "1"
ALLOWED_HOSTS = os.environ.get("ORION_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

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
        "NAME": BASE_DIR / "db.sqlite3",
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
