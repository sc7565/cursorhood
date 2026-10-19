"""Curated models for Claude, Gemini, and the onboard Qwen provider."""

from __future__ import annotations

from typing import Any

CLAUDE_MODELS = (
    {"id": "claude-haiku-4-5", "label": "Claude Haiku"},
    {"id": "claude-sonnet-4-5", "label": "Claude Sonnet"},
    {"id": "claude-opus-4-1", "label": "Claude Opus"},
)
GEMINI_MODELS = (
    {"id": "gemini-2.5-flash", "label": "Gemini Flash"},
    {"id": "gemini-2.5-pro", "label": "Gemini Pro"},
)
QWEN_MODEL_ID = "qwen2.5-1.5b"
QWEN_MODELS = ({"id": QWEN_MODEL_ID, "label": "Qwen 2.5 1.5B"},)

# Lightweight instruct class only. A later app release can point this at a
# newer 1–2B Qwen generation. Update must not jump to a large model.
QWEN_REPO = "Qwen/Qwen2.5-1.5B-Instruct-GGUF"
QWEN_FILENAME = "qwen2.5-1.5b-instruct-q4_k_m.gguf"

PROVIDER_MODELS = {
    "anthropic": CLAUDE_MODELS,
    "gemini": GEMINI_MODELS,
    "local": QWEN_MODELS,
}
PROVIDER_DEFAULTS = {
    "anthropic": "claude-haiku-4-5",
    "gemini": "gemini-2.5-flash",
    "local": QWEN_MODEL_ID,
}


def models_for(provider: str) -> list[dict[str, str]]:
    return [dict(item) for item in PROVIDER_MODELS.get(provider, ())]


def default_model(provider: str) -> str:
    return PROVIDER_DEFAULTS.get(provider, "")


def known_model(provider: str, model_id: str) -> bool:
    wanted = (model_id or "").strip()
    return any(item["id"] == wanted for item in PROVIDER_MODELS.get(provider, ()))


def provider_ready() -> dict[str, bool]:
    from src.settings.service import SettingsService

    settings = SettingsService()
    from runner.providers.qwen_model import model_ready

    return {
        "cursor": bool(settings.get_cursor_api_key()),
        "anthropic": bool(settings.get_anthropic_api_key()),
        "gemini": bool(settings.get_gemini_api_key()),
        "local": model_ready(),
    }


def catalog_payload() -> dict[str, Any]:
    ready = provider_ready()
    return {
        "ready": ready,
        "providers": {
            "cursor": {"ready": ready["cursor"]},
            "anthropic": {
                "ready": ready["anthropic"],
                "default": default_model("anthropic"),
                "models": models_for("anthropic"),
                "key_url": "https://platform.claude.com/settings/keys",
            },
            "gemini": {
                "ready": ready["gemini"],
                "default": default_model("gemini"),
                "models": models_for("gemini"),
                "key_url": "https://aistudio.google.com/apikey",
            },
            "local": {
                "ready": ready["local"],
                "default": default_model("local"),
                "models": models_for("local"),
            },
        },
    }
