"""Onboard Qwen weights: download, update, and local readiness."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import httpx

from src.paths import DATA_DIR

_LOCK = threading.Lock()
_JOB: dict[str, Any] = {"state": "idle", "message": "", "received": 0, "total": 0}


def models_dir() -> Path:
    path = DATA_DIR / "models"
    path.mkdir(parents=True, exist_ok=True)
    return path


def manifest_path() -> Path:
    return models_dir() / "qwen.json"


def weight_path() -> Path:
    from src.model_catalog import QWEN_FILENAME

    return models_dir() / QWEN_FILENAME


def read_manifest() -> dict[str, Any]:
    path = manifest_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def write_manifest(data: dict[str, Any]) -> None:
    manifest_path().write_text(json.dumps(data, indent=2), encoding="utf-8")


def local_snapshot() -> dict[str, Any]:
    """Local weight identity for Statistics. Does not call the network."""
    local = read_manifest()
    return {
        "ready": model_ready(),
        "filename": str(local.get("filename") or ""),
        "revision": str(local.get("revision") or "")[:12],
    }


def model_ready() -> bool:
    path = weight_path()
    return path.is_file() and path.stat().st_size > 1_000_000


def _recommended() -> dict[str, str]:
    from src.model_catalog import QWEN_FILENAME, QWEN_REPO

    return {"repo": QWEN_REPO, "filename": QWEN_FILENAME}


def remote_info() -> dict[str, Any]:
    spec = _recommended()
    url = f"https://huggingface.co/api/models/{spec['repo']}"
    from src.http_client import ssl_verify_enabled

    response = httpx.get(url, timeout=30.0, follow_redirects=True, verify=ssl_verify_enabled())
    response.raise_for_status()
    payload = response.json()
    siblings = payload.get("siblings") or []
    size = None
    for item in siblings:
        if item.get("rfilename") == spec["filename"]:
            size = item.get("size")
            break
    return {
        "repo": spec["repo"],
        "filename": spec["filename"],
        "revision": str(payload.get("sha") or ""),
        "size": size,
    }


def update_available() -> bool:
    if not model_ready():
        return False
    try:
        remote = remote_info()
    except Exception:
        return False
    local = read_manifest()
    if local.get("repo") != remote["repo"] or local.get("filename") != remote["filename"]:
        return True
    remote_rev = remote.get("revision") or ""
    return bool(remote_rev) and local.get("revision") != remote_rev


def status() -> dict[str, Any]:
    local = read_manifest()
    with _LOCK:
        job = dict(_JOB)
    ready = model_ready()
    state = job["state"]
    if state == "idle":
        state = "ready" if ready else "missing"
    return {
        "state": state,
        "message": job.get("message") or "",
        "received": job.get("received") or 0,
        "total": job.get("total") or local.get("bytes") or 0,
        "ready": ready,
        "update_available": update_available() if ready and state != "downloading" else False,
        "repo": local.get("repo") or "",
        "filename": local.get("filename") or "",
        "revision": str(local.get("revision") or "")[:12],
    }


def _set_job(**kwargs: Any) -> None:
    with _LOCK:
        _JOB.update(kwargs)


def _download_file(remote: dict[str, Any]) -> None:
    dest = weight_path()
    partial = dest.with_suffix(dest.suffix + ".partial")
    url = f"https://huggingface.co/{remote['repo']}/resolve/main/{remote['filename']}"
    _set_job(state="downloading", message="Downloading Qwen", received=0, total=remote.get("size") or 0)
    try:
        from src.http_client import ssl_verify_enabled

        with httpx.stream("GET", url, timeout=None, follow_redirects=True, verify=ssl_verify_enabled()) as response:
            response.raise_for_status()
            total = int(response.headers.get("content-length") or remote.get("size") or 0)
            _set_job(total=total)
            received = 0
            with partial.open("wb") as handle:
                for chunk in response.iter_bytes(1024 * 256):
                    if not chunk:
                        continue
                    handle.write(chunk)
                    received += len(chunk)
                    _set_job(received=received, total=total or received)
        partial.replace(dest)
        write_manifest(
            {
                "repo": remote["repo"],
                "filename": remote["filename"],
                "revision": remote.get("revision") or "",
                "bytes": dest.stat().st_size,
            }
        )
        _set_job(state="idle", message="Ready", received=dest.stat().st_size)
    except Exception as exc:
        partial.unlink(missing_ok=True)
        _set_job(state="error", message=str(exc))
        raise


def _run_job(force: bool) -> None:
    try:
        remote = remote_info()
        local = read_manifest()
        same = (
            model_ready()
            and local.get("repo") == remote["repo"]
            and local.get("filename") == remote["filename"]
            and local.get("revision") == remote.get("revision")
            and remote.get("revision")
        )
        if same and not force:
            _set_job(state="idle", message="Already current")
            return
        _download_file(remote)
    except Exception as exc:
        if _JOB.get("state") == "downloading":
            _set_job(state="error", message=str(exc))
        return


def start_download(*, force: bool = False) -> dict[str, Any]:
    with _LOCK:
        if _JOB.get("state") == "downloading":
            return status()
        _JOB.update(state="downloading", message="Starting", received=0, total=0)
    threading.Thread(target=_run_job, args=(force,), daemon=True).start()
    return status()
