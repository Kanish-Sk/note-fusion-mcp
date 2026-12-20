# Note Fusion MCP server

Lets MCP clients (Claude, Cursor, VS Code, …) use a user's Note Fusion notes. It is a thin layer
over the backend REST API: the caller's OAuth token is passed through, so the backend makes every
permission decision.

- Endpoint: `https://<site>/mcp` (Streamable HTTP). Sign-in is OAuth against the Note Fusion backend.
- Tools: get_tree, list_folders, list_notes, get_note, search_notes, get_folder_path, search_users,
  create_note, update_note, append_to_note, move_note, reorder_notes, delete_note, create_folder,
  update_folder, delete_folder, share, list_shares, resend_share, unshare.
- Resources: `notes://tree`, `notes://note/{id}`, `notes://folder/{id}`.
- Prompts: summarize_note, meeting_notes, daily_journal, organize_folder.
- Note bodies are Markdown in and out (stored as the editor's HTML; `format="html"` for exact copies).
- Delete / share / unshare ask the user to confirm (elicitation), or need `confirm=true`.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `BACKEND_URL` | `http://localhost:8000` | Backend API (inside Docker: `http://note-fusion:8000`) |
| `PUBLIC_BASE_URL` | `http://localhost:5173` | Public site origin; OAuth issuer, endpoint is `{PUBLIC_BASE_URL}/mcp` |

## Run locally

```bash
python3.13 -m venv .venv && .venv/bin/pip install -r requirements.txt
BACKEND_URL=http://localhost:8000 PUBLIC_BASE_URL=http://localhost:8001 .venv/bin/python server.py
```

## Deploy (on the server)

The Jenkins multibranch job builds the image on the server and starts it with `docker-compose.yml`
(project `note-fusion-mcp`, network `oci-vm-internal-net`, no public port). nginx routes to it:

```nginx
location /mcp {
    proxy_pass http://note-fusion-mcp:8001;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    proxy_read_timeout 3600;
}
location /.well-known/oauth-protected-resource {
    proxy_pass http://note-fusion-mcp:8001;
    proxy_set_header Host $host;
}
```
