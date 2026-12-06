"""Settings > AI model and Settings > MCP access, for the signed-in user only.

Nobody can see or change another user's model, key or tokens, admins included.
"""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass

from django.utils import timezone

from accounts.services import RoleService
from common.errors import DomainError, NotAllowed
from common.validation import check_name

from . import crypto, llm
from .models import AccessToken, AIModelConfig, Provider

TOKEN_PREFIX = "orion_"
MAX_TOKENS = 10


class InvalidAISettings(DomainError):
    pass


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class ModelView:
    """What the Settings page shows. The key itself never leaves the server."""
    provider: str
    model: str
    base_url: str
    key_hint: str

    @property
    def connected(self) -> bool:
        return bool(self.provider and self.model)


class AISettingsService:
    def __init__(self, roles: RoleService | None = None):
        self._roles = roles or RoleService()

    def require(self, user):
        if not self._roles.can(user, "connect_ai"):
            raise NotAllowed("Your role can't connect AI tools")

    # ---- AI model -------------------------------------------------------
    def view(self, user) -> ModelView:
        c = AIModelConfig.objects.filter(user=user).first()
        if not c:
            return ModelView("", "", "", "")
        return ModelView(c.provider, c.model, c.base_url, crypto.hint(crypto.decrypt(c.api_key_encrypted)))

    def save_model(self, user, provider: str, model: str, base_url: str = "",
                   api_key: str = "", remove_key: bool = False) -> ModelView:
        self.require(user)
        provider, model, base_url, api_key = (provider or "").strip(), (model or "").strip(), \
            (base_url or "").strip(), (api_key or "").strip()
        if provider and provider not in Provider.values:
            raise InvalidAISettings(f"Unknown provider {provider!r}")
        if provider and not model:
            raise InvalidAISettings("Enter the model name, e.g. claude-sonnet-4-5, gpt-4.1-mini or llama3.1")
        if model:
            check_name(model, InvalidAISettings, "Model name")
        if base_url and not base_url.startswith(("http://", "https://")):
            raise InvalidAISettings("The base URL must start with http:// or https://")
        if base_url:
            check_name(base_url, InvalidAISettings, "Base URL")
        if any(c.isspace() for c in api_key):
            raise InvalidAISettings("The API key can't contain spaces")

        c, _ = AIModelConfig.objects.get_or_create(user=user)
        c.provider, c.model, c.base_url = provider, model, base_url
        if remove_key or not provider:
            c.api_key_encrypted = ""
        elif api_key:  # blank means "keep the key I saved before"
            c.api_key_encrypted = crypto.encrypt(api_key)
        c.save()
        return self.view(user)

    def disconnect(self, user) -> None:
        self.require(user)
        AIModelConfig.objects.filter(user=user).delete()

    def test(self, user, tester=llm.test_connection) -> tuple[bool, str]:
        self.require(user)
        from .advisor import model_for
        conf = model_for(user)
        if not conf.ready:
            return False, "Save a provider, model name and API key first."
        return tester(conf)

    # ---- MCP access tokens ---------------------------------------------
    def tokens(self, user) -> list[AccessToken]:
        return list(AccessToken.objects.filter(user=user))

    def create_token(self, user, name: str) -> tuple[AccessToken, str]:
        """Returns the token row and the token itself, which is shown once and never stored."""
        self.require(user)
        name = (name or "").strip() or "MCP client"
        if len(name) > 60:
            raise InvalidAISettings("Keep the name under 60 characters")
        check_name(name, InvalidAISettings, "Token name")
        if AccessToken.objects.filter(user=user).count() >= MAX_TOKENS:
            raise InvalidAISettings(f"You can have {MAX_TOKENS} tokens. Revoke one you don't use first.")
        raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
        row = AccessToken.objects.create(user=user, name=name, token_hash=_hash(raw),
                                         prefix=raw[:len(TOKEN_PREFIX) + 4])
        return row, raw

    def revoke_token(self, user, token_id: int) -> None:
        deleted, _ = AccessToken.objects.filter(user=user, pk=token_id).delete()
        if not deleted:
            raise InvalidAISettings("That token doesn't exist")


def authenticate_token(raw: str):
    """The user a bearer token belongs to, or None. Also records when it was last used."""
    if not raw or not raw.startswith(TOKEN_PREFIX):
        return None
    row = AccessToken.objects.select_related("user").filter(token_hash=_hash(raw)).first()
    if not row or not row.user.is_active or not RoleService().can(row.user, "connect_ai"):
        return None
    now = timezone.now()
    if not row.last_used_at or (now - row.last_used_at).total_seconds() > 60:
        AccessToken.objects.filter(pk=row.pk).update(last_used_at=now)
    return row.user
