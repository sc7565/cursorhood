"""Gemini generateContent tool loop. Uses the caller's AI Studio key, not Cursor."""

from __future__ import annotations

from typing import Any

import httpx

from runner.providers.tools import execute_tool, gemini_tools

MAX_STEPS = 8


def _url(model: str) -> str:
    return f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


async def run_gemini(
    *,
    api_key: str,
    model: str,
    prompt: str,
    asset_class: str,
    run_id: int,
    token: str | None,
) -> tuple[str, dict[str, int]]:
    contents: list[dict[str, Any]] = [{"role": "user", "parts": [{"text": prompt}]}]
    tools = gemini_tools(asset_class)
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    final_text = ""
    async with httpx.AsyncClient(timeout=120.0) as client:
        for _ in range(MAX_STEPS):
            response = await client.post(
                _url(model),
                params={"key": api_key},
                json={
                    "systemInstruction": {
                        "parts": [
                            {
                                "text": (
                                    "You trade only through the provided tools. "
                                    "Review an order before placing it. Call log_event once."
                                )
                            }
                        ]
                    },
                    "contents": contents,
                    "tools": tools,
                },
            )
            if response.status_code >= 400:
                raise RuntimeError(f"Gemini request failed ({response.status_code}): {response.text[:500]}")
            data = response.json()
            meta = data.get("usageMetadata") or {}
            usage["prompt_tokens"] += int(meta.get("promptTokenCount") or 0)
            usage["completion_tokens"] += int(meta.get("candidatesTokenCount") or 0)
            candidates = data.get("candidates") or []
            parts = ((candidates[0].get("content") or {}).get("parts") if candidates else None) or []
            texts = [part.get("text") or "" for part in parts if part.get("text")]
            if texts:
                final_text = "\n".join(part for part in texts if part).strip()
            calls = [part for part in parts if part.get("functionCall")]
            if not calls:
                break
            contents.append({"role": "model", "parts": parts})
            responses = []
            logged = False
            for part in calls:
                call = part["functionCall"]
                name = str(call.get("name") or "")
                raw_args = call.get("args") if isinstance(call.get("args"), dict) else {}
                output = await execute_tool(name, raw_args, run_id=run_id, token=token)
                if name == "log_event":
                    logged = True
                responses.append(
                    {
                        "functionResponse": {
                            "name": name,
                            "response": {"result": output},
                        }
                    }
                )
            contents.append({"role": "user", "parts": responses})
            if logged:
                break
    return final_text, usage


async def test_key(api_key: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            _url("gemini-2.5-flash"),
            params={"key": api_key},
            json={"contents": [{"role": "user", "parts": [{"text": "Reply with ok."}]}]},
        )
    if response.status_code >= 400:
        return {"ok": False, "error": response.text[:400]}
    return {"ok": True}
