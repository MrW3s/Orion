"""Encrypting users' AI API keys at rest (same approach as FishySchedule v5).

The encryption key is derived from Django's SECRET_KEY. If SECRET_KEY changes,
saved API keys can no longer be read and users paste them again in Settings.
"""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


def _fernet() -> Fernet:
    raw = hashlib.sha256(("orion-ai-keys:" + settings.SECRET_KEY).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(raw))


def encrypt(text: str) -> str:
    return _fernet().encrypt(text.encode()).decode() if text else ""


def decrypt(token: str) -> str:
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        return ""


def hint(key: str) -> str:
    """What the Settings page shows instead of the key: its last four characters."""
    return ("••••" + key[-4:]) if key else ""
