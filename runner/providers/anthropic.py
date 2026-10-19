"""Claude Messages API tool loop. Uses the caller's Anthropic key, not Cursor."""

from __future__ import annotations

from typing import Any

import httpx

from runner.providers.tools import anthropic_tools, execute_tool

API_URL = "https://api.anthropic.com/v1/messages"
MAX_STEPS = 8


async def run_claude(
    *,
    api_key: str,
    model: str,
    prompt: str,
    asset_class: str,
    run_id: int,
    token: str | None,
) -> tuple[str, dict[str, int]]:
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    tools = anthropic_tools(asset_class)
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    final_text = ""
    async with httpx.AsyncClient(timeout=120.0) as client:
        for _ in range(MAX_STEPS):
            response = await client.post(
                API_URL,
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": model,
                    "max_tokens": 1024,
                    "system": (
                        "You trade only through the provided tools. "
                        "Review an order before placing it. Call log_event once."
                    ),
                    "messages": messages,
                    "tools": tools,
                },
            )
            if response.status_code >= 400:
                raise RuntimeError(f"Claude request failed ({response.status_code}): {response.text[:500]}")
            data = response.json()
            block_usage = data.get("usage") or {}
            usage["prompt_tokens"] += int(block_usage.get("input_tokens") or 0)
            usage["completion_tokens"] += int(block_usage.get("output_tokens") or 0)
            content = data.get("content") or []
            texts = [block.get("text") or "" for block in content if block.get("type") == "text"]
            if texts:
                final_text = "\n".join(part for part in texts if part).strip()
            tool_uses = [block for block in content if block.get("type") == "tool_use"]
            if not tool_uses:
                break
            messages.append({"role": "assistant", "content": content})
            results = []
            logged = False
            for use in tool_uses:
                name = str(use.get("name") or "")
                output = await execute_tool(
                    name,
                    use.get("input") if isinstance(use.get("input"), dict) else {},
                    run_id=run_id,
                    token=token,
                )
                if name == "log_event":
                    logged = True
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": use.get("id"),
                        "content": output,
                    }
                )
            messages.append({"role": "user", "content": results})
            if logged:
                break
    return final_text, usage


async def test_key(api_key: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            API_URL,
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-haiku-4-5",
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "Reply with ok."}],
            },
        )
    if response.status_code >= 400:
        return {"ok": False, "error": response.text[:400]}
    return {"ok": True}
