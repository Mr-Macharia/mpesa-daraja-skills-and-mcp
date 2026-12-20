"""Streamable-HTTP mode, for agents that reach the server over the network (n8n, cloud agents, teammates).

Every request needs `Authorization: Bearer <token>`. Tokens come from DARAJA_MCP_TOKENS
("name:scope:token,...", scope read or pay) or the single DARAJA_MCP_TOKEN; the server refuses
to start without one. A read token reaches a read-only copy of the tools; a pay token reaches the
tools the server settings allow. The client's name is stored on each request it sends.

Daraja callbacks are served on the same port under /cb/<DARAJA_CALLBACK_TOKEN>/..., so one
public HTTPS URL covers both (Safaricom sends no auth; the path token is the secret).

A reachable server starts cautious: unless set otherwise, DARAJA_READ_ONLY=true and every payout
needs approval (DARAJA_APPROVAL_THRESHOLD=0). Put HTTPS in front of it (Caddy, Railway, Fly).
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass

# Defaults for a server other people can reach. Explicit settings always win.
HOSTED_DEFAULTS = {"DARAJA_READ_ONLY": "true", "DARAJA_APPROVAL_THRESHOLD": "0"}
MIN_TOKEN_LENGTH = 32
HEALTH_PATH = "/healthz"


log = logging.getLogger("mpesa_mcp")
SCOPES = ("read", "pay")
_NAME = re.compile(r"[A-Za-z0-9_-]{1,32}")
_HOW = ("e.g. `python -c \"import secrets; print(secrets.token_urlsafe(32))\"`. Clients send it as "
        "`Authorization: Bearer <token>`.")


@dataclass(frozen=True)
class Client:
    name: str
    scope: str


def load_clients() -> dict[bytes, Client]:
    """Configured clients, keyed by the exact Authorization header they send. Errors never show a token."""
    many = os.environ.get("DARAJA_MCP_TOKENS", "").strip()
    one = os.environ.get("DARAJA_MCP_TOKEN", "").strip()
    if many and one:
        raise RuntimeError("Set DARAJA_MCP_TOKENS or DARAJA_MCP_TOKEN, not both.")
    if one:
        if len(one) < MIN_TOKEN_LENGTH:
            raise RuntimeError(f"HTTP mode needs DARAJA_MCP_TOKEN ({MIN_TOKEN_LENGTH}+ random characters), {_HOW}")
        from .server import read_only_from_env

        # Checked before HOSTED_DEFAULTS apply: unset DARAJA_READ_ONLY will become true.
        read_only = read_only_from_env() if os.environ.get("DARAJA_READ_ONLY", "").strip() else True
        return {f"Bearer {one}".encode(): Client("default", "read" if read_only else "pay")}
    if not many:
        raise RuntimeError(f"HTTP mode needs DARAJA_MCP_TOKENS (name:scope:token,...) or DARAJA_MCP_TOKEN "
                           f"({MIN_TOKEN_LENGTH}+ random characters), {_HOW}")
    clients: dict[bytes, Client] = {}
    for n, entry in enumerate(many.split(","), 1):
        parts = entry.strip().split(":")
        if len(parts) != 3:
            raise RuntimeError(f"DARAJA_MCP_TOKENS entry {n} must be name:scope:token")
        name, scope, token = parts
        if not _NAME.fullmatch(name):
            raise RuntimeError(f"DARAJA_MCP_TOKENS entry {n}: name must be 1-32 letters, digits, _ or -")
        if scope not in SCOPES:
            raise RuntimeError(f"DARAJA_MCP_TOKENS client {name}: scope must be read or pay")
        if len(token) < MIN_TOKEN_LENGTH:
            raise RuntimeError(f"DARAJA_MCP_TOKENS client {name}: token needs {MIN_TOKEN_LENGTH}+ characters")
        if any(c.name == name for c in clients.values()):
            raise RuntimeError(f"DARAJA_MCP_TOKENS: client name {name} is used twice")
        header = f"Bearer {token}".encode()
        if header in clients:
            raise RuntimeError(f"DARAJA_MCP_TOKENS client {name}: token is already used by another client")
        clients[header] = Client(name, scope)
    return clients


class Gateway:
    """ASGI front door: health check, Daraja callbacks, then the MCP app for the caller's token scope."""

    def __init__(self, apps: dict, clients: dict[bytes, Client], callback_token: str | None = None, store=None,
                 callback_ips: list | None = None, verify_above: int | None = None):
        self.callback_ips = callback_ips or []
        self.verify_above = verify_above
        self.apps, self.clients = apps, clients
        self.callback_prefix = f"/cb/{callback_token}/" if callback_token else None
        self.store = store

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self._lifespan(receive, send)
        if scope["type"] != "http":
            return await send({"type": "websocket.close"})
        if scope["path"] == HEALTH_PATH:
            return await _reply(send, 200, {"ok": True})
        if scope["path"].startswith("/cb/"):
            return await self._callback(scope, receive, send)
        given = dict(scope.get("headers") or []).get(b"authorization", b"")
        client = None
        for header, candidate in self.clients.items():  # check every entry: timing says nothing
            if hmac.compare_digest(given, header):
                client = candidate
        if client is None:
            return await _reply(send, 401, {"error": "missing or wrong bearer token"},
                                [(b"www-authenticate", b"Bearer")])
        log.info("mcp request client=%s", client.name)
        scope.setdefault("state", {})["mpesa_client"] = client.name
        return await self.apps[client.scope](scope, receive, send)

    async def _lifespan(self, receive, send):
        """Start and stop every scope's MCP app (each runs its own session manager)."""
        await receive()  # lifespan.startup
        async with AsyncExitStack() as stack:
            try:
                for app in self.apps.values():
                    await stack.enter_async_context(app.router.lifespan_context(app))
            except Exception as exc:
                await send({"type": "lifespan.startup.failed", "message": str(exc)})
                return
            await send({"type": "lifespan.startup.complete"})
            await receive()  # lifespan.shutdown
        await send({"type": "lifespan.shutdown.complete"})

    async def _callback(self, scope, receive, send):
        from .receiver import MAX_BODY_BYTES, _ack_for, callback_source, callback_source_allowed, record_callback

        path = scope["path"]
        prefix = self.callback_prefix
        if prefix is None or not hmac.compare_digest(path[:len(prefix)].encode(), prefix.encode()):
            return await _reply(send, 404, {"error": "not found"})
        if scope["method"] != "POST":
            return await _reply(send, 405, {"error": "POST only"})
        peer = (scope.get("client") or (None,))[0]
        fwd = ", ".join(v.decode("latin-1") for k, v in scope.get("headers", []) if k == b"x-forwarded-for") or None
        if not callback_source_allowed(self.callback_ips, peer, fwd):
            log.warning("callback refused from %s: %s", callback_source(peer, fwd),
                        path.replace(prefix, "/cb/<token>/"))
            return await _reply(send, 403, {"error": "forbidden"})
        data = b""
        while True:
            message = await receive()
            data += message.get("body", b"")
            if len(data) > MAX_BODY_BYTES:
                return await _reply(send, 413, {"error": "too large"})
            if not message.get("more_body"):
                break
        try:
            payload = json.loads(data or b"{}")
        except json.JSONDecodeError:
            return await _reply(send, 400, {"error": "not JSON"})
        record_callback(self.store, path[len(prefix) - 1:], payload, self.verify_above)
        return await _reply(send, 200, _ack_for(path, payload))


async def _reply(send, status: int, body: dict, headers: list | None = None) -> None:
    data = json.dumps(body).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), *(headers or [])]})
    await send({"type": "http.response.body", "body": data})


def build_app(host: str = "127.0.0.1"):
    from . import helpers
    from .receiver import callback_ips_from_env

    clients = load_clients()  # before touching the environment, so a refused start changes nothing
    callback_ips = callback_ips_from_env()
    verify_above = helpers.parse_verify_above(os.environ.get("DARAJA_VERIFY_ABOVE"))
    for key, value in HOSTED_DEFAULTS.items():
        if not os.environ.get(key, "").strip():
            os.environ[key] = value
    from . import forward, server

    forward.from_env()  # refuse to start with broken forwarding settings
    read_only = server.read_only_from_env()
    if read_only and any(c.scope == "pay" for c in clients.values()):
        log.warning("pay tokens are limited to read-only tools until DARAJA_READ_ONLY=false")
    toolsets = server.toolsets_from_env()
    apps = {scope: server.create_server(toolsets, read_only=read_only or scope == "read")
            .streamable_http_app(host=host)
            for scope in {c.scope for c in clients.values()}}
    callback_token = os.environ.get("DARAJA_CALLBACK_TOKEN", "").strip() or None
    if callback_token and len(callback_token) < 16:
        raise RuntimeError("DARAJA_CALLBACK_TOKEN needs 16+ random characters")
    return Gateway(apps, clients, callback_token, server.state(), callback_ips, verify_above)


def run(host: str = "127.0.0.1", port: int = 8000) -> None:
    import uvicorn

    from .server import start_receiver_from_env

    app = build_app(host)
    start_receiver_from_env()  # only if DARAJA_CALLBACK_LISTEN asks for a separate port as well
    uvicorn.run(app, host=host, port=port, log_level="info")
