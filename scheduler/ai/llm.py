"""Bring-your-own AI model (ported from FishySchedule v5's llm.py).

The model never decides anything on its own. Orion works out the facts first
(insights.py: pace, workload, scope, which dependencies are even possible) and
the model only ranks and explains the candidates it is given. Its answer is
asked for through a forced tool call / JSON schema and then checked against
the real data in advisor.py, so it can't assign someone who isn't on the
project or add a dependency that loops.

Providers (Settings > AI model):
  openai     api.openai.com, or any OpenAI-compatible server via Base URL
             (OpenRouter, Groq, Together, LM Studio, Ollama's /v1, vLLM ...)
  anthropic  api.anthropic.com
  gemini     Google AI Studio key
  ollama     a local Ollama server's native API (no key) - good for the home lab
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

import requests

TIMEOUT = 60

DEFAULT_BASE = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "ollama": "http://localhost:11434",
}
NEEDS_KEY = {"openai": True, "anthropic": True, "gemini": True, "ollama": False}


class LLMError(Exception):
    pass


@dataclass(frozen=True)
class ModelConfig:
    provider: str = ""
    model: str = ""
    base_url: str = ""
    key: str = ""
    source: str = "user"  # "user" (their own Settings) or "server" (ORION_AI_* defaults)

    @property
    def ready(self) -> bool:
        p = self.provider
        if p not in DEFAULT_BASE or not self.model:
            return False
        # An OpenAI-compatible server on your own network may not need a key.
        return bool(self.key) or not NEEDS_KEY[p] or (p == "openai" and bool(self.base_url))

    @property
    def label(self) -> str:
        return f"{self.provider} / {self.model}" if self.ready else "none"


def extract_json(text):
    """Pull the first JSON object out of a plain-text answer."""
    if not text:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        pass
    m = re.search(r"\{.*\}", text, flags=re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except ValueError:
            return None
    return None


def _post(url, headers, body):
    try:
        r = requests.post(url, headers=headers, json=body, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise LLMError(f"couldn't reach {url.split('/')[2]} ({e.__class__.__name__})") from None
    if r.status_code in (401, 403):
        raise LLMError("the API key was rejected - check it in Settings")
    if r.status_code == 404:
        raise LLMError("model or URL not found - check the model name and Base URL in Settings")
    if r.status_code == 429:
        raise LLMError("the provider says you're over your rate limit or out of credit")
    if r.status_code >= 400:
        try:
            msg = r.json().get("error", {})
            msg = msg.get("message") if isinstance(msg, dict) else msg
        except ValueError:
            msg = r.text[:200]
        raise LLMError(f"provider error {r.status_code}: {msg}")
    try:
        return r.json()
    except ValueError:
        raise LLMError("the provider sent back something that isn't JSON") from None


def _openai(conf, system, prompt, schema, tool):
    base = (conf.base_url or DEFAULT_BASE["openai"]).rstrip("/")
    headers = {"Content-Type": "application/json"}
    if conf.key:
        headers["Authorization"] = f"Bearer {conf.key}"
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    body = {"model": conf.model, "messages": msgs,
            "tools": [{"type": "function", "function": {"name": tool, "parameters": schema,
                                                        "description": "Record your answer."}}],
            "tool_choice": {"type": "function", "function": {"name": tool}}}
    try:
        data = _post(base + "/chat/completions", headers, body)
        msg = data["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        if calls:
            return json.loads(calls[0]["function"]["arguments"])
        return extract_json(msg.get("content"))
    except LLMError as e:
        if "provider error 400" not in str(e):
            raise
    # Some OpenAI-compatible servers don't do tools: ask for plain JSON instead.
    body = {"model": conf.model, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system + "\nReply with only the JSON object."},
                         {"role": "user", "content": prompt}]}
    data = _post(base + "/chat/completions", headers, body)
    return extract_json(data["choices"][0]["message"].get("content"))


def _anthropic(conf, system, prompt, schema, tool):
    base = (conf.base_url or DEFAULT_BASE["anthropic"]).rstrip("/")
    headers = {"x-api-key": conf.key, "anthropic-version": "2023-06-01",
               "Content-Type": "application/json"}
    body = {"model": conf.model, "max_tokens": 2048, "system": system,
            "messages": [{"role": "user", "content": prompt}],
            "tools": [{"name": tool, "description": "Record your answer.", "input_schema": schema}],
            "tool_choice": {"type": "tool", "name": tool}}
    data = _post(base + "/v1/messages", headers, body)
    for block in data.get("content", []):
        if block.get("type") == "tool_use":
            return block.get("input")
    return extract_json("".join(b.get("text", "") for b in data.get("content", [])))


def _gemini(conf, system, prompt, schema, tool):
    base = (conf.base_url or DEFAULT_BASE["gemini"]).rstrip("/")
    headers = {"Content-Type": "application/json", "x-goog-api-key": conf.key}
    body = {"systemInstruction": {"parts": [{"text": system + "\nReply with only the JSON object, "
                                                     "matching this schema: " + json.dumps(schema)}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
    data = _post(f"{base}/models/{conf.model}:generateContent", headers, body)
    try:
        parts = data["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError):
        raise LLMError("Gemini returned no answer (it may have been blocked)") from None
    return extract_json("".join(p.get("text", "") for p in parts))


def _ollama(conf, system, prompt, schema, tool):
    base = (conf.base_url or DEFAULT_BASE["ollama"]).rstrip("/")
    body = {"model": conf.model, "format": schema, "stream": False,
            "options": {"temperature": 0},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
    data = _post(base + "/api/chat", {"Content-Type": "application/json"}, body)
    return extract_json(data.get("message", {}).get("content"))


_CALL = {"openai": _openai, "anthropic": _anthropic, "gemini": _gemini, "ollama": _ollama}


def ask(conf: ModelConfig, system: str, prompt: str, schema: dict, tool: str) -> dict:
    """One structured answer from the user's model, as a dict matching `schema`."""
    if not conf.ready:
        raise LLMError("no AI model is connected - add one in Settings > AI model")
    raw = _CALL[conf.provider](conf, system, prompt, schema, tool)
    if not isinstance(raw, dict):
        raise LLMError("the model's reply wasn't valid JSON - try again, or pick a stronger model")
    return raw


PING_SCHEMA = {"type": "object", "properties": {"answer": {"type": "integer"}},
               "required": ["answer"]}


def test_connection(conf: ModelConfig) -> tuple[bool, str]:
    """Settings > Test connection: a tiny question with a known answer."""
    try:
        out = ask(conf, "You are a calculator.", "What is 17 + 25? Put the number in 'answer'.",
                  PING_SCHEMA, "record_answer")
    except LLMError as e:
        return False, f"Couldn't connect: {e}."
    try:
        ok = int(out.get("answer")) == 42
    except (TypeError, ValueError):
        ok = False
    if ok:
        return True, f"Connected to {conf.label}. It answered a test question correctly."
    return False, "Connected, but the model gave a wrong structured answer. Try a stronger model."
