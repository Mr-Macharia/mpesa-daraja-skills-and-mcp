"""Local M-Pesa simulator behind Daraja's real paths and payloads (`mpesa mock`).

`World` holds the simulated state (customers, shortcodes, tokens, STK requests) and knows
nothing about HTTP, so other servers can import it. `Simulator` serves it over HTTP and posts
callbacks to any URL, plain `http://localhost` included. Nothing here touches real M-Pesa.
"""

from __future__ import annotations

import base64
import json
import logging
import random
import string
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import helpers, validation

log = logging.getLogger("mpesa_mcp.simulator")

# Safaricom's public sandbox Lipa na M-Pesa Online passkey for shortcode 174379.
SANDBOX_PASSKEY = "bfb279f9aa9bdbcf158e97dd71a467cd2e0c893059b10f78e6b72ada1ed2c919"
STARTING_WALLET = 10_000
DEFAULT_PIN = "1234"
DEFAULT_PORT = 8790
MAX_BODY_BYTES = 1_000_000
PROCESSING = "PROCESSING"


class SimError(Exception):
    """A Daraja-shaped error reply."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.body = status, {"requestId": uuid.uuid4().hex[:20], "errorCode": code,
                                          "errorMessage": message}


def _bad(message: str) -> SimError:
    return SimError(400, "400.002.02", f"Bad Request - {message}")


class World:
    def __init__(self, token_ttl: int = 3599, clock: Callable[[], float] = time.time,
                 rng: random.Random | None = None):
        self.token_ttl, self.clock, self.rng = token_ttl, clock, rng or random.SystemRandom()
        self.lock = threading.Lock()
        self.customers: dict[str, dict[str, Any]] = {}
        self.shortcodes: dict[str, dict[str, Any]] = {"174379": {"passkey": SANDBOX_PASSKEY, "balance": 0}}
        self.tokens: dict[str, float] = {}
        self.receipts: set[str] = set()
        self.stk: dict[str, dict[str, Any]] = {}

    # ---------------------------------------------------------------- auth
    def issue_token(self, authorization: str | None) -> dict[str, str]:
        try:
            key, _, secret = base64.b64decode((authorization or "").removeprefix("Basic ")).decode().partition(":")
        except ValueError:
            key = secret = ""
        if not key or not secret:
            raise SimError(400, "", "")  # Daraja answers bad keys with an empty body
        token = uuid.uuid4().hex
        with self.lock:
            self.tokens[token] = self.clock() + self.token_ttl
        return {"access_token": token, "expires_in": str(self.token_ttl)}

    def check_token(self, authorization: str | None) -> None:
        expiry = self.tokens.get((authorization or "").removeprefix("Bearer "))
        if expiry is None or self.clock() >= expiry:
            raise SimError(401, "404.001.03", "Invalid Access Token")

    # ---------------------------------------------------------------- world
    def customer(self, phone: str) -> dict[str, Any]:
        return self.customers.setdefault(phone, {"balance": STARTING_WALLET, "pin": DEFAULT_PIN})

    def new_receipt(self) -> str:
        chars = string.ascii_uppercase + string.digits
        while True:
            receipt = self.rng.choice(string.ascii_uppercase) + "".join(self.rng.choice(chars) for _ in range(9))
            if receipt not in self.receipts:
                self.receipts.add(receipt)
                return receipt

    # ---------------------------------------------------------------- STK
    def stk_push(self, body: dict[str, Any]) -> dict[str, Any]:
        # Same rules as Daraja, except callbacks may be plain http://localhost here.
        problems = [p for p in validation.validate("stk", body) if not p.split(" ", 1)[0].endswith("URL")]
        if problems:
            raise _bad("; ".join(problems))
        code = str(body["BusinessShortCode"])
        shortcode = self.shortcodes.get(code)
        if not shortcode:
            raise _bad(f"Invalid BusinessShortCode {code}")
        if body["Password"] != helpers.stk_password(code, shortcode["passkey"], str(body["Timestamp"])):
            raise _bad("Invalid Password")
        checkout = f"ws_CO_{datetime.now(helpers.EAT):%d%m%Y%H%M%S}{self.rng.randrange(10**9):09d}"
        merchant = f"{uuid.uuid4().hex[:5]}-{uuid.uuid4().hex[:8]}-1"
        with self.lock:
            self.stk[checkout] = {"merchant": merchant, "status": PROCESSING, "amount": int(body["Amount"]),
                                  "phone": str(body["PhoneNumber"]), "shortcode": code,
                                  "callback_url": body["CallBackURL"]}
        msg = "Success. Request accepted for processing"
        return {"MerchantRequestID": merchant, "CheckoutRequestID": checkout, "ResponseCode": "0",
                "ResponseDescription": msg, "CustomerMessage": msg}

    def settle_stk(self, checkout: str) -> dict[str, Any]:
        """Decide the outcome (moving money atomically) and return the callback payload."""
        with self.lock:
            req = self.stk[checkout]
            wallet = self.customer(req["phone"])
            cb: dict[str, Any] = {"MerchantRequestID": req["merchant"], "CheckoutRequestID": checkout}
            if wallet["balance"] >= req["amount"]:
                wallet["balance"] -= req["amount"]
                self.shortcodes[req["shortcode"]]["balance"] += req["amount"]
                receipt = self.new_receipt()
                req.update(status="0", desc="The service request is processed successfully.", receipt=receipt)
                cb["CallbackMetadata"] = {"Item": [
                    {"Name": "Amount", "Value": req["amount"]},
                    {"Name": "MpesaReceiptNumber", "Value": receipt},
                    {"Name": "TransactionDate", "Value": int(helpers.timestamp(
                        datetime.fromtimestamp(self.clock(), helpers.EAT)))},
                    {"Name": "PhoneNumber", "Value": int(req["phone"])},
                ]}
            else:
                req.update(status="1", desc="The balance is insufficient for the transaction.")
            cb.update(ResultCode=int(req["status"]), ResultDesc=req["desc"])
            return {"Body": {"stkCallback": cb}}

    def stk_query(self, body: dict[str, Any]) -> dict[str, Any]:
        req = self.stk.get(str(body.get("CheckoutRequestID")))
        if not req:
            raise _bad("Invalid CheckoutRequestID")
        if req["status"] == PROCESSING:
            raise SimError(500, "500.001.1001", "The transaction is being processed")
        return {"ResponseCode": "0", "ResponseDescription": "The service request has been accepted successsfully",
                "MerchantRequestID": req["merchant"], "CheckoutRequestID": body["CheckoutRequestID"],
                "ResultCode": req["status"], "ResultDesc": req["desc"]}


def post_callback(url: str, payload: dict[str, Any]) -> None:
    try:
        httpx.post(url, json=payload, timeout=10)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:  # never crash; never log the payload
        log.warning("callback failed: %s", type(exc).__name__)


class Simulator:
    def __init__(self, world: World | None = None, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
                 callback_delay: float = 2.0):
        sim = self
        self.world, self.callback_delay = world or World(), callback_delay

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, status: int, body: dict[str, Any] | None) -> None:
                data = json.dumps(body).encode() if body else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle(self, run: Callable[[], dict[str, Any]]) -> None:
                try:
                    self._reply(200, run())
                except SimError as exc:
                    self._reply(exc.status, exc.body if exc.body["errorCode"] else None)

            def do_GET(self):  # noqa: N802 (http.server API)
                if urlsplit(self.path).path == "/oauth/v1/generate":
                    self._handle(lambda: sim.world.issue_token(self.headers.get("Authorization")))
                else:
                    self._reply(404, {"errorCode": "404.001.01", "errorMessage": f"Not simulated yet: {self.path}"})

            def do_POST(self):  # noqa: N802
                self._handle(self._post)

            def _post(self) -> dict[str, Any]:
                sim.world.check_token(self.headers.get("Authorization"))
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    raise _bad("Invalid Content-Length") from None
                if not 0 <= length <= MAX_BODY_BYTES:
                    raise _bad("Body too large")
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    raise _bad("Invalid JSON") from None
                path = urlsplit(self.path).path
                if path == "/mpesa/stkpush/v1/processrequest":
                    reply = sim.world.stk_push(body)
                    sim.schedule(reply["CheckoutRequestID"])
                    return reply
                if path == "/mpesa/stkpushquery/v1/query":
                    return sim.world.stk_query(body)
                raise SimError(404, "404.001.01", f"Not simulated yet: {path}")

            def log_message(self, fmt, *args):  # stdout may carry the MCP stdio stream
                log.info("simulator %s", fmt % args)

        self._httpd = ThreadingHTTPServer((host, port), Handler)
        self.port = self._httpd.server_address[1]
        self.url = f"http://{host}:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def schedule(self, checkout: str) -> None:
        def fire() -> None:
            payload = self.world.settle_stk(checkout)
            post_callback(self.world.stk[checkout]["callback_url"], payload)

        timer = threading.Timer(self.callback_delay, fire)
        timer.daemon = True
        timer.start()

    def start(self) -> Simulator:
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        self._httpd.serve_forever()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
