"""Note Fusion MCP server.

Lets MCP clients (Claude, Cursor, VS Code, …) read and organize a user's notes. It is a
thin layer over the REST API: the caller's OAuth access token is passed straight through,
so every permission check stays in the backend.

Run:  uvicorn server:app --host 0.0.0.0 --port 8001
"""
from __future__ import annotations

import contextlib
import logging
import os
import time
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

import backend
from backend import BackendError
from convert import html_to_markdown, to_html

log = logging.getLogger("note-fusion-mcp")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

# Public origin of the web app, e.g. https://note-fusion.forgebase.duckdns.org.
# OAuth (authorization server) lives there; the MCP endpoint is {PUBLIC_BASE_URL}/mcp.
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost:5173").rstrip("/")
MCP_URL = f"{PUBLIC_BASE_URL}/mcp"
_public_host = urlparse(PUBLIC_BASE_URL).netloc

# DNS-rebinding protection: only accept requests addressed to the public site (via nginx)
# or to localhost (health checks, local runs). Browsers may only call from the site itself.
TRANSPORT_SECURITY = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=[_public_host, "127.0.0.1:*", "localhost:*", "[::1]:*"],
    allowed_origins=[PUBLIC_BASE_URL, "http://127.0.0.1:*", "http://localhost:*"],
)


# ── Auth: accept a backend access token if the backend accepts it ─────────────

class BackendTokenVerifier:
    """Checks a bearer token by calling /api/auth/me, caching good tokens briefly."""

    TTL = 60.0

    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, AccessToken]] = {}

    async def verify_token(self, token: str) -> AccessToken | None:
        hit = self._cache.get(token)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        try:
            user = await backend.me(token=token)
        except BackendError:
            self._cache.pop(token, None)
            return None
        access = AccessToken(token=token, client_id=user["email"], scopes=["notes"])
        if len(self._cache) > 5000:
            self._cache.clear()
        self._cache[token] = (time.monotonic() + self.TTL, access)
        return access


mcp = FastMCP(
    "Note Fusion",
    instructions=(
        "Note Fusion is the user's notes app: folders (nested) containing notes. "
        "Use list_folders / list_notes / get_tree to find things and search_notes for text. "
        "Note bodies are Markdown here (headings, lists, '- [ ]' task lists, tables, code, images). "
        "IDs are UUIDs; look them up rather than guessing. Notes and folders shared with the user "
        "(is_shared=true) are read-only. Ask before deleting or sharing unless the user was explicit."
    ),
    website_url=PUBLIC_BASE_URL,
    token_verifier=BackendTokenVerifier(),
    auth=AuthSettings(
        issuer_url=PUBLIC_BASE_URL,
        resource_server_url=MCP_URL,
        required_scopes=[],
    ),
    # Stateful sessions with streamed responses, so the server can ask the user to
    # confirm (elicitation) in the middle of a tool call. Runs as a single replica.
    transport_security=TRANSPORT_SECURITY,
    stateless_http=False,
    json_response=False,
    streamable_http_path="/mcp",
)

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


def _ann(*, destructive: bool = False, idempotent: bool = False, open_world: bool = False) -> ToolAnnotations:
    return ToolAnnotations(
        readOnlyHint=False, destructiveHint=destructive, idempotentHint=idempotent, openWorldHint=open_world
    )


async def call(coro):
    try:
        return await coro
    except BackendError as e:
        raise ToolError(str(e)) from e


# ── Shaping data for Claude ───────────────────────────────────────────────────

def _note_summary(n: dict) -> dict:
    out = {
        "id": n.get("_id") or n.get("id"),
        "title": n.get("title"),
        "folder_id": n.get("folder_id"),
        "updated_at": n.get("updated_at"),
    }
    if n.get("is_shared"):
        out["shared_by"] = n.get("original_owner_email")
        out["read_only"] = True
    return out


def _folder_summary(f: dict) -> dict:
    out = {"id": f.get("_id") or f.get("id"), "name": f.get("name"), "parent_id": f.get("parent_id")}
    if f.get("is_shared"):
        out["shared_by"] = f.get("shared_by")
        out["read_only"] = True
    return out


def _note_full(n: dict, fmt: str) -> dict:
    out = _note_summary(n)
    content = n.get("content") or ""
    out["format"] = fmt
    out["content"] = content if fmt == "html" else html_to_markdown(content)
    return out


async def _confirm(ctx: Context, message: str, confirm: bool) -> bool:
    """Ask the user via elicitation; if the client can't ask, rely on the confirm flag."""
    if confirm:
        return True

    class Confirm(BaseModel):
        confirm: bool = Field(description="Yes, go ahead")

    ask_again = f"{message} Ask the user, then call this tool again with confirm=true if they agree."
    caps = ctx.session.client_params.capabilities if ctx.session.client_params else None
    if not (caps and caps.elicitation):
        raise ToolError(ask_again)
    try:
        result = await ctx.elicit(message, Confirm)
    except Exception:
        raise ToolError(ask_again)
    return result.action == "accept" and bool(result.data and result.data.confirm)


Fmt = Annotated[Literal["markdown", "html"], Field(description="Body format. Markdown unless an exact HTML copy is needed.")]

# ── Read tools ────────────────────────────────────────────────────────────────

@mcp.tool(title="Get folder and note tree", annotations=READ)
async def get_tree() -> dict:
    """Every folder and note (titles only) the user can see, as flat lists.
    Rebuild the hierarchy with folder.parent_id and note.folder_id (null = top level)."""
    data = await call(backend.tree())
    return {
        "folders": [_folder_summary(f) for f in data.get("folders", [])],
        "notes": [_note_summary(n) for n in data.get("notes", [])],
    }


@mcp.tool(title="List folders", annotations=READ)
async def list_folders(
    parent_id: Annotated[str | None, Field(description="Folder whose subfolders to list; omit for top level")] = None,
) -> list[dict]:
    """List folders at the top level, or the subfolders of parent_id."""
    return [_folder_summary(f) for f in await call(backend.list_folders(parent_id))]


@mcp.tool(title="List notes", annotations=READ)
async def list_notes(
    folder_id: Annotated[str | None, Field(description="Folder to list; omit for notes not in any folder")] = None,
) -> list[dict]:
    """List the notes directly in a folder (or at the top level), in the user's order. Titles only."""
    notes = await call(backend.list_notes(folder_id=folder_id, root_only=folder_id is None))
    return [_note_summary(n) for n in notes]


@mcp.tool(title="Read a note", annotations=READ)
async def get_note(note_id: str, format: Fmt = "markdown") -> dict:
    """Read one note, including its body."""
    return _note_full(await call(backend.get_note(note_id)), format)


@mcp.tool(title="Search notes", annotations=READ)
async def search_notes(
    query: Annotated[str, Field(description="Words to find in titles and bodies; the last word matches as a prefix")],
    folder_id: Annotated[str | None, Field(description="Only search this folder")] = None,
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
) -> list[dict]:
    """Full-text search across the user's notes, best matches first, with a short snippet (matches in **bold**)."""
    hits = await call(backend.search_notes(query, folder_id, limit))
    return [{**_note_summary(h), "snippet": h.get("snippet")} for h in hits]


@mcp.tool(title="Get folder path", annotations=READ)
async def get_folder_path(folder_id: str) -> list[dict]:
    """The folder and its ancestors, top level first (a breadcrumb)."""
    return [_folder_summary(f) for f in await call(backend.folder_path(folder_id))]


@mcp.tool(title="Find users to share with", annotations=READ)
async def search_users(query: Annotated[str, Field(min_length=2, description="Part of a name or email")]) -> list[dict]:
    """Find other Note Fusion users by name or email, to share with."""
    users = await call(backend.search_users(query))
    return [{"email": u["email"], "name": u.get("full_name")} for u in users]


# ── Note write tools ──────────────────────────────────────────────────────────

@mcp.tool(title="Create a note", annotations=_ann())
async def create_note(
    title: Annotated[str, Field(min_length=1, max_length=200)],
    content: Annotated[str, Field(description="Body (Markdown by default)")] = "",
    folder_id: Annotated[str | None, Field(description="Folder to create it in; omit for top level")] = None,
    format: Fmt = "markdown",
) -> dict:
    """Create a note. It is added at the end of its folder."""
    return _note_summary(await call(backend.create_note(title, to_html(content, format), folder_id)))


@mcp.tool(title="Edit a note", annotations=_ann(destructive=True, idempotent=True))
async def update_note(
    note_id: str,
    title: Annotated[str | None, Field(max_length=200)] = None,
    content: Annotated[str | None, Field(description="New full body; replaces the old body")] = None,
    format: Fmt = "markdown",
) -> dict:
    """Rename a note and/or replace its whole body. To add text without rewriting, use append_to_note."""
    fields: dict[str, Any] = {}
    if title is not None:
        fields["title"] = title
    if content is not None:
        fields["content"] = to_html(content, format)
        fields["allow_empty"] = True  # an explicit edit may clear the body
    if not fields:
        raise ToolError("Nothing to change: give a title and/or content.")
    return _note_summary(await call(backend.update_note(note_id, **fields)))


@mcp.tool(title="Add to a note", annotations=_ann())
async def append_to_note(
    note_id: str,
    text: Annotated[str, Field(min_length=1, description="Markdown to add at the end")],
    format: Fmt = "markdown",
) -> dict:
    """Add content to the end of a note, keeping what is there."""
    note = await call(backend.get_note(note_id))
    body = (note.get("content") or "") + to_html(text, format)
    return _note_summary(await call(backend.update_note(note_id, content=body)))


@mcp.tool(title="Move a note", annotations=_ann(idempotent=True))
async def move_note(
    note_id: str,
    folder_id: Annotated[str | None, Field(description="Destination folder; null for top level")],
) -> dict:
    """Move a note to another folder (or to the top level). It goes to the end of that folder."""
    return _note_summary(await call(backend.update_note(note_id, folder_id=folder_id)))


@mcp.tool(title="Reorder notes", annotations=_ann(idempotent=True))
async def reorder_notes(
    note_ids: Annotated[list[str], Field(min_length=1, description="Note IDs in the new order")],
    folder_id: Annotated[str | None, Field(description="The folder they are in; null for top level")] = None,
) -> str:
    """Set the order of notes in one folder, as shown in the sidebar. List the notes you want first;
    any notes you leave out keep their relative order after them. Only your own notes can be ordered."""
    await call(backend.reorder_notes(folder_id, note_ids))
    return f"Reordered {len(note_ids)} notes."


@mcp.tool(title="Delete a note", annotations=_ann(destructive=True, idempotent=True))
async def delete_note(
    ctx: Context,
    note_id: str,
    confirm: Annotated[bool, Field(description="Set true only after the user agreed to delete")] = False,
) -> str:
    """Delete a note permanently. Asks the user to confirm first."""
    note = await call(backend.get_note(note_id))
    if not await _confirm(ctx, f"Delete the note \"{note.get('title')}\"? This cannot be undone.", confirm):
        return "Cancelled; nothing was deleted."
    await call(backend.delete_note(note_id))
    return f"Deleted \"{note.get('title')}\"."


# ── Folder tools ──────────────────────────────────────────────────────────────

@mcp.tool(title="Create a folder", annotations=_ann())
async def create_folder(
    name: Annotated[str, Field(min_length=1, max_length=50)],
    parent_id: Annotated[str | None, Field(description="Parent folder for a subfolder; omit for top level")] = None,
) -> dict:
    """Create a folder or subfolder."""
    return _folder_summary(await call(backend.create_folder(name, parent_id)))


@mcp.tool(title="Rename or move a folder", annotations=_ann(idempotent=True))
async def update_folder(
    folder_id: str,
    name: Annotated[str | None, Field(max_length=50)] = None,
    parent_id: Annotated[str | None, Field(description="New parent folder; use move_to_top_level to move to the top")] = None,
    move_to_top_level: bool = False,
) -> dict:
    """Rename a folder and/or move it under another folder (or to the top level)."""
    fields: dict[str, Any] = {}
    if name is not None:
        fields["name"] = name
    if move_to_top_level:
        fields["parent_id"] = None
    elif parent_id is not None:
        fields["parent_id"] = parent_id
    if not fields:
        raise ToolError("Nothing to change: give a name, a parent_id or move_to_top_level.")
    return _folder_summary(await call(backend.update_folder(folder_id, **fields)))


@mcp.tool(title="Delete a folder", annotations=_ann(destructive=True))
async def delete_folder(
    ctx: Context,
    folder_id: str,
    keep_contents: Annotated[bool, Field(description="Move its notes and subfolders up instead of deleting them")] = True,
    destination_folder_id: Annotated[str | None, Field(description="Where to move the contents (default: the parent)")] = None,
    confirm: Annotated[bool, Field(description="Set true only after the user agreed")] = False,
) -> str:
    """Delete a folder. By default its notes and subfolders are kept and moved up a level;
    with keep_contents=false they are deleted too. Asks the user to confirm first."""
    path = await call(backend.folder_path(folder_id))
    name = path[-1]["name"] if path else folder_id
    what = "its notes and subfolders will be moved up" if keep_contents else "ALL its notes and subfolders will be deleted"
    if not await _confirm(ctx, f"Delete the folder \"{name}\"? {what}.", confirm):
        return "Cancelled; nothing was deleted."
    await call(backend.delete_folder(folder_id, keep_contents, destination_folder_id))
    return f"Deleted folder \"{name}\"."


# ── Sharing tools ─────────────────────────────────────────────────────────────

Kind = Annotated[Literal["note", "folder"], Field(description="Share a note or a whole folder")]


def _path(kind: str) -> str:
    return "notes" if kind == "note" else "folders"


@mcp.tool(title="Share", annotations=_ann(open_world=True))
async def share(
    ctx: Context,
    kind: Kind,
    item_id: str,
    email: Annotated[str, Field(description="Email of the person to share with")],
    confirm: Annotated[bool, Field(description="Set true only after the user agreed")] = False,
) -> Any:
    """Share a note or folder with someone (read-only for them). They get an email. Asks to confirm first."""
    if not await _confirm(ctx, f"Share this {kind} with {email}? They will be emailed.", confirm):
        return "Cancelled; nothing was shared."
    return await call(backend.share(_path(kind), item_id, email))


@mcp.tool(title="List who it's shared with", annotations=READ)
async def list_shares(kind: Kind, item_id: str) -> Any:
    """Who a note or folder is shared with."""
    return await call(backend.list_shares(_path(kind), item_id))


@mcp.tool(title="Resend share invite", annotations=_ann(open_world=True))
async def resend_share(kind: Kind, item_id: str, email: str) -> Any:
    """Email the share invitation again."""
    return await call(backend.resend_share(_path(kind), item_id, email))


@mcp.tool(title="Stop sharing", annotations=_ann(destructive=True, idempotent=True))
async def unshare(
    ctx: Context,
    kind: Kind,
    item_id: str,
    email: str,
    confirm: Annotated[bool, Field(description="Set true only after the user agreed")] = False,
) -> Any:
    """Remove someone's access to a note or folder. Asks to confirm first."""
    if not await _confirm(ctx, f"Stop sharing this {kind} with {email}?", confirm):
        return "Cancelled; access was not changed."
    return await call(backend.unshare(_path(kind), item_id, email))


# ── Resources (attach with @ in Claude) ───────────────────────────────────────

@mcp.resource("notes://tree", name="All folders and notes", mime_type="application/json")
async def tree_resource() -> dict:
    return await get_tree()


@mcp.resource("notes://note/{note_id}", name="Note", mime_type="text/markdown")
async def note_resource(note_id: str) -> str:
    n = await call(backend.get_note(note_id))
    return f"# {n.get('title')}\n\n{html_to_markdown(n.get('content') or '')}"


@mcp.resource("notes://folder/{folder_id}", name="Folder contents", mime_type="application/json")
async def folder_resource(folder_id: str) -> dict:
    return {"subfolders": await list_folders(folder_id), "notes": await list_notes(folder_id)}


# ── Prompts (pick with / in Claude) ───────────────────────────────────────────

@mcp.prompt(title="Summarize a note")
def summarize_note(note_id: str) -> str:
    return f"Read note {note_id} with get_note and summarize it in 5 bullet points, then list any action items."


@mcp.prompt(title="Turn raw text into meeting notes")
def meeting_notes(raw_text: str, folder: str = "") -> str:
    where = f' in the folder "{folder}" (find it with list_folders; create it if missing)' if folder else ""
    return (
        "Turn the text below into meeting notes with sections: Attendees, Summary, Decisions, "
        f"Action items (as '- [ ]' tasks with owners). Save it with create_note{where}, "
        "titled 'Meeting – <topic> – <date>'.\n\n" + raw_text
    )


@mcp.prompt(title="Daily journal")
def daily_journal(date: str = "") -> str:
    day = date or "today"
    return (
        f"Create or open my journal note for {day}: search_notes for 'Journal {day}'. If it exists, "
        "ask me what to add and use append_to_note; otherwise create it with headings "
        "'Highlights', 'Tasks' (task list) and 'Notes'."
    )


@mcp.prompt(title="Organize a folder")
def organize_folder(folder_id: str) -> str:
    return (
        f"Look at folder {folder_id} (list_notes, list_folders). Propose a better order and any subfolders "
        "or moves, as a short list. Wait for my OK, then apply it with reorder_notes, create_folder and move_note."
    )


# ── HTTP app ──────────────────────────────────────────────────────────────────

async def health(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


@contextlib.asynccontextmanager
async def lifespan(_: Starlette):
    async with mcp.session_manager.run():
        yield
    await backend.client().aclose()


_mcp_app = mcp.streamable_http_app()
app = Starlette(
    routes=[Route("/health", health), Mount("/", app=_mcp_app)],
    lifespan=lifespan,
)

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8001")))
