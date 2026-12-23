"""Async Daraja HTTP client with token caching and a 401 refresh-and-retry."""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import helpers, settings

BASE_URLS = {
    "sandbox": "https://sandbox.safaricom.co.ke",
    "production": "https://api.safaricom.co.ke",
    "simulator": "http://127.0.0.1:8790",  # `mpesa mock`; DARAJA_SIMULATOR_URL overrides
}

# Refresh a minute before expiry so in-flight requests never carry a dead token.
TOKEN_SAFETY_MARGIN_S = 60
# Daraja usually answers in well under 10s; 30s tolerates slow sandbox days.
REQUEST_TIMEOUT_S = 30


class DarajaError(Exception):
    def __init__(self, status: int, body: Any):
        self.status = status
        self.body = body
        code = body.get("errorCode") if isinstance(body, dict) else None
        msg = body.get("errorMessage") if isinstance(body, dict) else str(body)
        hint = helpers.explain_code(code) if code else ""
        super().__init__(f"Daraja HTTP {status}: {code or ''} {msg or ''} {hint}".strip())


def _is_simulator_url(url: str) -> bool:
    try:
        httpx.URL(url)  # refuses some URLs urlsplit accepts
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError when it is not a valid port
    except (ValueError, httpx.InvalidURL):
        return False
    return (parts.scheme in ("http", "https") and "@" not in parts.netloc and "?" not in url and "#" not in url
            and parts.hostname in ("127.0.0.1", "localhost", "::1"))


@dataclass
class Config:
    env: str
    consumer_key: str
    consumer_secret: str = field(repr=False)
    shortcode: str | None = None
    passkey: str | None = field(default=None, repr=False)
    initiator_name: str | None = None
    security_credential: str | None = field(default=None, repr=False)
    callback_base_url: str | None = None
    callback_token: str | None = field(default=None, repr=False)
    allow_live_money_movement: bool = False
    base_url: str = field(init=False)

    def __post_init__(self) -> None:
        if self.env not in BASE_URLS:
            raise ValueError(f"DARAJA_ENV must be 'sandbox', 'production' or 'simulator', got {self.env!r}")
        self.base_url = BASE_URLS[self.env]
        if self.env == "simulator":
            self.base_url = (os.environ.get("DARAJA_SIMULATOR_URL", "").strip() or self.base_url).rstrip("/")
            # Loopback only: a remote URL could be live Daraja, skipping the production guard
            # while every result says SIMULATED.
            if not _is_simulator_url(self.base_url):  # never echo it: it may hold a password
                raise ValueError("DARAJA_SIMULATOR_URL must be a loopback address (127.0.0.1, localhost) like "
                                 "http://127.0.0.1:8790, with no username, password, query or fragment.")

    @classmethod
    def from_env(cls) -> Config:
        def get(name: str) -> str | None:
            value = os.environ.get(name, "").strip()
            return value or None

        env = (get("DARAJA_ENV") or "sandbox").lower()
        if env == "simulator":  # `mpesa mock` accepts any keys; default to its own shortcode and passkey
            from .simulator import SANDBOX_PASSKEY
            sim_defaults = {"DARAJA_CONSUMER_KEY": "simulator", "DARAJA_CONSUMER_SECRET": "simulator",
                            "DARAJA_SHORTCODE": "174379", "DARAJA_PASSKEY": SANDBOX_PASSKEY,
                            # the simulator checks these are present, never their value
                            "DARAJA_INITIATOR_NAME": "testapi", "DARAJA_SECURITY_CREDENTIAL": "simulator"}
            plain = get
            get = lambda name: plain(name) or sim_defaults.get(name)  # noqa: E731
        missing = [n for n in ("DARAJA_CONSUMER_KEY", "DARAJA_CONSUMER_SECRET") if not get(n)]
        if missing:
            raise RuntimeError(settings.missing_message(missing))

        credential = get("DARAJA_SECURITY_CREDENTIAL")
        password, cert_path = get("DARAJA_INITIATOR_PASSWORD"), get("DARAJA_CERT_PATH")
        if not credential and password and cert_path:
            with open(cert_path, "rb") as fh:
                credential = helpers.security_credential(password, fh.read())

        return cls(
            env=env,
            consumer_key=get("DARAJA_CONSUMER_KEY") or "",
            consumer_secret=get("DARAJA_CONSUMER_SECRET") or "",
            shortcode=get("DARAJA_SHORTCODE"),
            passkey=get("DARAJA_PASSKEY"),
            initiator_name=get("DARAJA_INITIATOR_NAME"),
            security_credential=credential,
            callback_base_url=(get("DARAJA_CALLBACK_BASE_URL") or "").rstrip("/") or None,
            callback_token=get("DARAJA_CALLBACK_TOKEN"),
            allow_live_money_movement=get("DARAJA_ALLOW_LIVE_MONEY_MOVEMENT") == "true",
        )

    def require(self, *names: str) -> None:
        missing = [n for n in names if not getattr(self, n)]
        if missing:
            env_names = ", ".join("DARAJA_" + n.upper() for n in missing)
            raise RuntimeError(settings.missing_message(env_names.split(", ")))

    def callback(self, explicit: str | None, path: str) -> str:
        if explicit:
            url = explicit
        elif self.callback_base_url:
            # With the built-in receiver, every generated URL carries its secret path token.
            prefix = f"/cb/{self.callback_token}" if self.callback_token else ""
            url = f"{self.callback_base_url}{prefix}{path}"
        else:
            raise RuntimeError("Pass a callback URL or set DARAJA_CALLBACK_BASE_URL")
        # Only the local simulator may call back over plain HTTP (e.g. http://localhost, no tunnel).
        if not url.startswith("https://") and not (self.env == "simulator" and url.startswith("http://")):
            raise ValueError(f"Daraja callback URLs must be public HTTPS, got {url!r}")
        return url


class DarajaClient:
    def __init__(self, config: Config, http: httpx.AsyncClient | None = None):
        self.config = config
        self._http = http or httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S)
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def token(self, force: bool = False) -> str:
        if not force and self._token and time.time() < self._expires_at - TOKEN_SAFETY_MARGIN_S:
            return self._token
        async with self._lock:  # single-flight refresh
            if not force and self._token and time.time() < self._expires_at - TOKEN_SAFETY_MARGIN_S:
                return self._token
            resp = await self._http.get(
                f"{self.config.base_url}/oauth/v1/generate",
                params={"grant_type": "client_credentials"},
                headers={"Authorization": helpers.basic_auth_header(
                    self.config.consumer_key, self.config.consumer_secret)},
            )
            body = _json(resp)
            if resp.status_code != 200 or "access_token" not in body:
                if resp.status_code in (400, 401) and not (isinstance(body, dict) and body.get("errorCode")):
                    # Daraja answers bad keys with an empty body; say what that almost always means.
                    body = {"errorMessage": (
                        f"Daraja rejected the Consumer Key/Secret for the {self.config.env} environment. "
                        "Check both values (no spaces) and that they come from an app in the same environment.")}
                raise DarajaError(resp.status_code, body)
            self._token = body["access_token"]
            self._expires_at = time.time() + int(body.get("expires_in", 3599))
            return self._token

    def token_expires_in(self) -> int:
        return max(0, int(self._expires_at - time.time()))

    async def post(self, path: str, payload: Any, extra_headers: dict[str, str] | None = None) -> Any:
        for attempt in (0, 1):
            try:
                token = await self.token(force=attempt == 1)
            except Exception as exc:
                # No token: the payment request was not sent (or Daraja answered it 401, unprocessed).
                exc.not_sent = True  # type: ignore[attr-defined]
                raise
            headers = {"Authorization": f"Bearer {token}"}
            headers.update(extra_headers or {})
            try:
                resp = await self._http.post(f"{self.config.base_url}{path}", json=payload, headers=headers)
            except httpx.ConnectError as exc:  # the connection never opened, so no request bytes left
                exc.not_sent = True  # type: ignore[attr-defined]
                raise
            if resp.status_code == 401 and attempt == 0:
                continue
            body = _json(resp)
            if resp.status_code >= 400:
                raise DarajaError(resp.status_code, body)
            return body
        raise AssertionError("unreachable")

    async def aclose(self) -> None:
        await self._http.aclose()


def _json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return {"errorMessage": resp.text[:500]}
