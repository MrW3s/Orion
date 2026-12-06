"""What each user saves for AI assistance (Settings page).

    AIModelConfig  the AI model this user's suggestions are explained by: provider,
                   model name, base URL and their API key (encrypted at rest, never
                   sent back to the browser).
    AccessToken    personal access tokens for Orion's MCP server (/mcp). An MCP
                   client (Claude Desktop, Claude Code, any other) sends one as
                   "Authorization: Bearer <token>" and then acts as that user, with
                   exactly that user's permissions. Only a hash is stored.
"""
from django.conf import settings
from django.db import models


class Provider(models.TextChoices):
    OPENAI = "openai", "OpenAI or OpenAI-compatible"
    ANTHROPIC = "anthropic", "Anthropic (Claude)"
    GEMINI = "gemini", "Google Gemini"
    OLLAMA = "ollama", "Ollama (local model)"


class AIModelConfig(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                                related_name="ai_model")
    provider = models.CharField(max_length=20, choices=Provider.choices, blank=True, default="")
    model = models.CharField(max_length=120, blank=True, default="")
    base_url = models.CharField(max_length=300, blank=True, default="")
    api_key_encrypted = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"{self.user}: {self.provider or 'none'} {self.model}".strip()


class AccessToken(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="ai_tokens")
    name = models.CharField(max_length=60)
    token_hash = models.CharField(max_length=64, unique=True)  # sha256 hex
    prefix = models.CharField(max_length=16)                    # shown in the list: "orion_ab12…"
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"{self.name} ({self.prefix}…)"
