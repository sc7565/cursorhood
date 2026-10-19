"""Run one cycle on Claude, Gemini, or onboard Qwen."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from src.model_catalog import default_model, known_model


async def run_direct_provider(
    *,
    provider: str,
    model: str,
    prompt: str,
    asset_class: str,
    run_id: int,
    token: str | None,
) -> Any:
    from src.settings.service import SettingsService

    settings = SettingsService()
    chosen = model if known_model(provider, model) else default_model(provider)

    async def skip(reason: str) -> Any:
        from runner.providers.tools import execute_tool

        await execute_tool(
            "log_event",
            {"action": "none", "symbols": [], "reason": reason, "portfolio_value": 0},
            run_id=run_id,
            token=token,
        )
        return SimpleNamespace(status="finished", result=reason, usage={})

    if provider == "anthropic":
        key = settings.get_anthropic_api_key()
        if not key:
            return await skip("Anthropic API key is not configured.")
        from runner.providers.anthropic import run_claude

        text, usage = await run_claude(
            api_key=key,
            model=chosen,
            prompt=prompt,
            asset_class=asset_class,
            run_id=run_id,
            token=token,
        )
    elif provider == "gemini":
        key = settings.get_gemini_api_key()
        if not key:
            return await skip("Gemini API key is not configured.")
        from runner.providers.gemini import run_gemini

        text, usage = await run_gemini(
            api_key=key,
            model=chosen,
            prompt=prompt,
            asset_class=asset_class,
            run_id=run_id,
            token=token,
        )
    elif provider == "local":
        from runner.providers.local import run_qwen

        text, usage = await run_qwen(
            prompt=prompt,
            asset_class=asset_class,
            run_id=run_id,
            token=token,
        )
    else:
        raise RuntimeError(f"Unknown model provider {provider}")
    return SimpleNamespace(status="finished", result=text, usage=usage)
