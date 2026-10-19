from __future__ import annotations



from typing import Any



from fastapi import APIRouter, HTTPException

from pydantic import BaseModel



from src.cursor_models import fetch_account_models
from src.settings.service import SettingsService

from src.setup.oauth import OAuthFlow

from src.setup.state import SetupState



router = APIRouter(prefix="/api/settings", tags=["settings"])

settings = SettingsService()

oauth = OAuthFlow()

setup = SetupState()





class ConnectionsBody(BaseModel):

    cursor_api_key: str


class MassiveKeyBody(BaseModel):

    massive_api_key: str


class ProviderKeyBody(BaseModel):

    api_key: str





@router.get("")

async def get_settings() -> dict[str, Any]:

    return settings.to_connections_dict()





@router.get("/cursor/models")
async def list_cursor_models() -> dict[str, Any]:
    return await fetch_account_models(settings.get_cursor_api_key())


@router.put("/connections")

async def update_connections(body: ConnectionsBody) -> dict[str, Any]:

    settings.save_cursor_api_key(body.cursor_api_key.strip())

    validation = await setup.validate_cursor_key(body.cursor_api_key)

    return {"saved": True, **validation}





@router.post("/robinhood/connect")

async def connect_robinhood() -> dict[str, Any]:

    result = await oauth.start()

    return {"status": result.status, "message": result.message, "auth_url": result.auth_url}





@router.post("/robinhood/test")

async def test_robinhood() -> dict[str, Any]:

    result = await setup.test_mcp()

    if not result.get("ok"):

        raise HTTPException(status_code=400, detail=result)

    return result


@router.put("/massive")

async def update_massive_key(body: MassiveKeyBody) -> dict[str, Any]:

    api_key = body.massive_api_key.strip()

    if not api_key:

        raise HTTPException(status_code=400, detail={"error": "Massive API key is required"})

    settings.save_massive_api_key(api_key)

    validation = await setup.test_massive(api_key)

    return {"saved": True, **validation}


@router.post("/massive/test")

async def test_massive() -> dict[str, Any]:

    result = await setup.test_massive()

    if not result.get("ok"):

        raise HTTPException(status_code=400, detail=result)

    return result


@router.get("/providers")
async def list_providers() -> dict[str, Any]:
    from src.model_catalog import catalog_payload

    return catalog_payload()


@router.put("/anthropic")
async def update_anthropic_key(body: ProviderKeyBody) -> dict[str, Any]:
    api_key = body.api_key.strip()
    if not api_key:
        raise HTTPException(status_code=400, detail={"error": "Anthropic API key is required"})
    settings.save_anthropic_api_key(api_key)
    from runner.providers.anthropic import test_key

    validation = await test_key(api_key)
    return {"saved": True, **validation, **settings.to_connections_dict()}


@router.post("/anthropic/test")
async def test_anthropic() -> dict[str, Any]:
    key = settings.get_anthropic_api_key()
    if not key:
        raise HTTPException(status_code=400, detail={"ok": False, "error": "Anthropic API key is not set"})
    from runner.providers.anthropic import test_key

    result = await test_key(key)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result)
    return result


@router.put("/gemini")
async def update_gemini_key(body: ProviderKeyBody) -> dict[str, Any]:
    api_key = body.api_key.strip()
    if not api_key:
        raise HTTPException(status_code=400, detail={"error": "Gemini API key is required"})
    settings.save_gemini_api_key(api_key)
    from runner.providers.gemini import test_key

    validation = await test_key(api_key)
    return {"saved": True, **validation, **settings.to_connections_dict()}


@router.post("/gemini/test")
async def test_gemini() -> dict[str, Any]:
    key = settings.get_gemini_api_key()
    if not key:
        raise HTTPException(status_code=400, detail={"ok": False, "error": "Gemini API key is not set"})
    from runner.providers.gemini import test_key

    result = await test_key(key)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result)
    return result


@router.get("/qwen")
async def qwen_status() -> dict[str, Any]:
    from runner.providers.qwen_model import status

    return status()


@router.post("/qwen/download")
async def qwen_download() -> dict[str, Any]:
    from runner.providers.qwen_model import start_download

    return start_download(force=False)


@router.post("/qwen/update")
async def qwen_update() -> dict[str, Any]:
    from runner.providers.qwen_model import start_download

    return start_download(force=True)


@router.post("/qwen/test")
async def qwen_test() -> dict[str, Any]:
    from runner.providers.local import test_model

    result = await test_model()
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result)
    return result





@router.delete("/robinhood")

async def disconnect_robinhood() -> dict[str, bool]:

    oauth.disconnect()

    from src.setup.mcp_client import set_cursor_mcp_mode



    set_cursor_mcp_mode(False)

    return {"disconnected": True}





@router.post("/robinhood/use-cursor-mcp")

async def use_cursor_mcp_settings() -> dict[str, Any]:

    setup.enable_cursor_mcp_mode()

    return setup.status()

