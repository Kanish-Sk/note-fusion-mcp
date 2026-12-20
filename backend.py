"""HTTP client for the Note Fusion REST API.

The MCP server holds no data and makes no permission decisions: every call is made
with the caller's own bearer token, so the backend applies the same rules as the UI.
"""
from __future__ import annotations

import os
from typing import Any
from urllib.parse import quote

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token

BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8000").rstrip("/")

_client: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(base_url=f"{BACKEND_URL}/api", timeout=30)
    return _client


class BackendError(Exception):
    """An API error turned into a sentence Claude can relay to the user."""


def _message(resp: httpx.Response) -> str:
    try:
        detail = resp.json().get("detail")
    except Exception:
        detail = None
    if isinstance(detail, list):  # FastAPI validation errors
        detail = "; ".join(str(d.get("msg", d)) for d in detail)
    detail = detail or resp.text[:200] or resp.reason_phrase
    hints = {
        401: "Your Note Fusion sign-in has expired. Reconnect the connector.",
        403: f"Not allowed: {detail}. Notes and folders shared with you are read-only.",
        404: f"Not found: {detail}.",
    }
    return hints.get(resp.status_code, f"Note Fusion error {resp.status_code}: {detail}")


async def request(method: str, path: str, *, token: str | None = None, **kwargs: Any) -> Any:
    if token is None:
        access = get_access_token()
        token = access.token if access else None
    if not token:
        raise BackendError("Not signed in to Note Fusion.")
    try:
        resp = await client().request(method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs)
    except httpx.HTTPError as e:
        raise BackendError(f"Could not reach Note Fusion ({e.__class__.__name__}).") from e
    if resp.status_code >= 400:
        raise BackendError(_message(resp))
    if resp.status_code == 204 or not resp.content:
        return None
    return resp.json()


def seg(value: str) -> str:
    """Quote a value for use as one URL path segment."""
    return quote(str(value), safe="")


# ── Thin wrappers, one per backend endpoint ──────────────────────────────────

async def me(token: str | None = None) -> dict:
    return await request("GET", "/auth/me", token=token)


async def tree() -> dict:
    return await request("GET", "/tree")


async def list_notes(folder_id: str | None = None, root_only: bool = False) -> list[dict]:
    params: dict[str, Any] = {}
    if folder_id:
        params["folder_id"] = folder_id
    if root_only:
        params["root_only"] = "true"
    return await request("GET", "/notes", params=params)


async def get_note(note_id: str) -> dict:
    return await request("GET", f"/notes/{seg(note_id)}")


async def search_notes(q: str, folder_id: str | None = None, limit: int = 20) -> list[dict]:
    params: dict[str, Any] = {"q": q, "limit": limit}
    if folder_id:
        params["folder_id"] = folder_id
    return await request("GET", "/notes/search", params=params)


async def create_note(title: str, content: str, folder_id: str | None) -> dict:
    return await request("POST", "/notes", json={"title": title, "content": content, "folder_id": folder_id})


async def update_note(note_id: str, **fields: Any) -> dict:
    return await request("PUT", f"/notes/{seg(note_id)}", json=fields)


async def delete_note(note_id: str) -> Any:
    return await request("DELETE", f"/notes/{seg(note_id)}")


async def reorder_notes(folder_id: str | None, note_ids: list[str]) -> Any:
    return await request("PUT", "/notes/reorder", json={"folder_id": folder_id, "note_ids": note_ids})


async def list_folders(parent_id: str | None = None) -> list[dict]:
    params = {"parent_id": parent_id} if parent_id else {"root_only": "true"}
    return await request("GET", "/folders", params=params)


async def folder_path(folder_id: str) -> list[dict]:
    return await request("GET", f"/folders/ancestors/{seg(folder_id)}")


async def create_folder(name: str, parent_id: str | None) -> dict:
    return await request("POST", "/folders", json={"name": name, "parent_id": parent_id})


async def update_folder(folder_id: str, **fields: Any) -> dict:
    return await request("PUT", f"/folders/{seg(folder_id)}", json=fields)


async def delete_folder(folder_id: str, move_to_root: bool, destination_folder_id: str | None) -> Any:
    params: dict[str, Any] = {"move_to_root": str(move_to_root).lower()}
    if destination_folder_id:
        params["destination_folder_id"] = destination_folder_id
    return await request("DELETE", f"/folders/{seg(folder_id)}", params=params)


async def share(kind: str, item_id: str, email: str) -> Any:
    return await request("POST", f"/{kind}/{seg(item_id)}/share", json={"email": email})


async def list_shares(kind: str, item_id: str) -> Any:
    return await request("GET", f"/{kind}/{seg(item_id)}/shares")


async def resend_share(kind: str, item_id: str, email: str) -> Any:
    return await request("POST", f"/{kind}/{seg(item_id)}/shares/{seg(email)}/resend")


async def unshare(kind: str, item_id: str, email: str) -> Any:
    return await request("DELETE", f"/{kind}/{seg(item_id)}/shares/{seg(email)}")


async def search_users(query: str) -> list[dict]:
    return await request("GET", "/users/search", params={"query": query})
