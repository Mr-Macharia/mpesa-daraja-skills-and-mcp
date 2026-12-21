"""Optional built-in callback receiver.

Daraja posts results to public HTTPS URLs. Run this receiver behind a tunnel
or reverse proxy (e.g. `ngrok http 8787`) and set DARAJA_CALLBACK_BASE_URL to
the public URL: the tools then generate callback URLs under
/cb/<DARAJA_CALLBACK_TOKEN>/..., and every callback lands in the store where
mpesa_get_result and mpesa_stk_push_and_wait can see it.

C2B validation requests are always accepted; use your own receiver if you
need to reject payments.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import forward, helpers
from .store import ACCEPTED, FAILED, SUCCESS, UNKNOWN, Store

log = logging.getLogger("mpesa_mcp.receiver")

# Daraja expects a fast 200; anything bigger than this is not a Daraja callback.
MAX_BODY_BYTES = 1_000_000


Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_callback_ips(text: str | None) -> list[Network]:
    """DARAJA_CALLBACK_IPS: comma-separated IPs or CIDR ranges. Empty means no check."""
    nets = []
    for entry in (text or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            net = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            raise RuntimeError(f"DARAJA_CALLBACK_IPS: not an IP or CIDR range: {entry!r}") from None
        mapped = net.network_address.ipv4_mapped if net.version == 6 else None
        if mapped is not None and net.prefixlen >= 96:  # ::ffff:a.b.c.d matches IPv4 peers, as in Node
            net = ipaddress.ip_network(f"{mapped}/{net.prefixlen - 96}")
        nets.append(net)
    return nets


def callback_ips_from_env() -> list[Network]:
    """The allowlist, or [] when unset or in the simulator (which posts from localhost)."""
    if (os.environ.get("DARAJA_ENV") or "").strip().lower() == "simulator":
        return []
    return parse_callback_ips(os.environ.get("DARAJA_CALLBACK_IPS"))


# Peers trusted to set X-Forwarded-For (our own proxy). The same list as Node's callbackips.ts.
_PROXY_NETS = [ipaddress.ip_network(n) for n in
               ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "fc00::/7", "::1/128")]


def _ip(text: str | None):
    try:
        ip = ipaddress.ip_address((text or "").strip())
    except ValueError:
        return None
    return ip.ipv4_mapped or ip if isinstance(ip, ipaddress.IPv6Address) else ip


def callback_source(peer: str | None, forwarded_for: str | None) -> str | None:
    """The caller's address. X-Forwarded-For counts only from a loopback or private peer (our own
    proxy), and only its last entry, the one that proxy added; anyone else could forge it."""
    ip = _ip(peer)
    if ip is not None and any(ip in net for net in _PROXY_NETS) and forwarded_for:
        fwd = _ip(forwarded_for.rsplit(",", 1)[-1])
        return str(fwd) if fwd is not None else None
    return str(ip) if ip is not None else None


def callback_source_allowed(allow: list[Network], peer: str | None, forwarded_for: str | None) -> bool:
    if not allow:
        return True
    ip = _ip(callback_source(peer, forwarded_for))
    return ip is not None and any(ip in net for net in allow)


def _ack_for(path: str, payload: dict) -> dict:
    if "paidAmount" in payload:  # Bill Manager payment push
        return {"rescode": "200", "resmsg": "Success"}
    if "TransID" in payload:  # C2B validation / confirmation
        return {"ResultCode": "0", "ResultDesc": "Accepted"}
    return {"ResultCode": 0, "ResultDesc": "Accepted"}


def verification(verdict: dict, threshold: int, stored_amount, callback_amount) -> dict:
    """The `verification` block stored on an STK result checked under DARAJA_VERIFY_ABOVE."""
    status = {SUCCESS: "confirmed", ACCEPTED: "pending"}.get(verdict["status"], "mismatch")
    return {"status": status, "reason": verdict["reason"], "threshold": threshold,
            "stored_amount": stored_amount, "callback_amount": callback_amount}


def pending_verification(found: tuple[str, dict] | None) -> bool:
    """True when a stored result is an STK success still waiting for its STK Query check."""
    return bool(found) and found[0] == ACCEPTED and (found[1].get("verification") or {}).get("status") == "pending"


def _verify_stk(store: Store, parsed: dict, threshold: int) -> str:
    """Status for a successful STK callback under DARAJA_VERIFY_ABOVE, without any network call."""
    rec = store.get_request(str(parsed.get("checkout_request_id") or ""))
    stored = rec.amount if rec else None
    verdict = helpers.stk_verdict(threshold, parsed.get("amount"), stored)
    if verdict["reason"] == "not_required":
        return SUCCESS
    parsed["verification"] = verification(verdict, threshold, stored, parsed.get("amount"))
    if verdict["status"] == UNKNOWN:
        log.warning("STK callback %s flagged (%s): callback amount %s, sent %s, phone %s",
                    parsed.get("checkout_request_id"), verdict["reason"], parsed.get("amount"), stored,
                    helpers.mask_phone(parsed.get("phone")))
        parsed["note"] = ("Not trusted: the callback did not match the request we sent. Do not resend or "
                          "deliver; check the receipt in the M-Pesa portal or with Transaction Status.")
    return verdict["status"]


def c2b_alias(receipt) -> str:
    """Extra correlation ID for C2B rows held under DARAJA_VERIFY_ABOVE. Status Results are indexed under
    the receipt too (Result.TransactionID), never under this, so it only ever holds C2B rows and verdicts."""
    return f"c2b:{receipt}"


def c2b_verification(verdict: dict, threshold: int, parsed: dict, query_ids: list | None = None,
                     answer: dict | None = None) -> dict:
    """The `verification` block stored on a C2B result checked under DARAJA_VERIFY_ABOVE."""
    status = {SUCCESS: "confirmed", ACCEPTED: "pending"}.get(verdict["status"], "mismatch")
    answer = answer or {}
    return {"status": status, "reason": verdict["reason"], "threshold": threshold,
            "callback_amount": helpers._whole(parsed.get("amount")), "receipt": parsed.get("transaction_id"),
            "query_ids": list(query_ids or []), "query_receipt": answer.get("receipt"),
            "query_amount": helpers._whole(answer.get("amount"))}


def record_callback(store: Store, path: str, payload: dict, verify_above: int | None = None) -> dict:
    """Parse a callback and store it. Returns the parsed form.

    With verify_above (DARAJA_VERIFY_ABOVE), an STK success at or above it is stored ACCEPTED
    until STK Query confirms it, or UNKNOWN when its amount differs from the request's. A C2B success
    at or above it is stored ACCEPTED (also under c2b_alias) until Transaction Status confirms it.
    """
    try:
        parsed = helpers.parse_callback(payload)
    except ValueError:
        parsed = {"kind": "unknown", "success": False, "raw": payload}
    if "timeout" in path.lower():
        status = UNKNOWN  # QueueTimeOutURL: outcome not known, query before retrying
        parsed["note"] = "Queue timeout: outcome unknown - run transaction_status before any retry."
    else:
        status = SUCCESS if parsed.get("success") else FAILED
        if status == SUCCESS and parsed.get("kind") == "stk" and verify_above is not None:
            # A replayed STK callback must not overwrite a confirmed or flagged verification row.
            cid = parsed.get("checkout_request_id")
            existing = store.latest_result([str(cid)]) if cid else None
            ver_status = (existing[1].get("verification") or {}).get("status") if existing else None
            if ver_status in ("confirmed", "mismatch"):
                return existing[1]
            status = _verify_stk(store, parsed, verify_above)
        elif status == SUCCESS and parsed.get("kind") == "c2b" and verify_above is not None:
            # A replayed C2B callback must not reopen a held, confirmed, or flagged verification row.
            txn_id = parsed.get("transaction_id")
            existing = store.latest_result([c2b_alias(txn_id)]) if txn_id else None
            if existing is not None:
                return existing[1]
            # The raw TransAmount: the parser turns a missing amount into 0, which would skip the check.
            verdict = helpers.c2b_verdict(verify_above, payload.get("TransAmount"), parsed.get("transaction_id"))
            if verdict["reason"] != "not_required":
                status = verdict["status"]
                parsed["verification"] = c2b_verification(verdict, verify_above, parsed)
    parsed["callback_path"] = path
    ids = helpers.correlation_ids(parsed)
    if parsed.get("kind") == "c2b" and parsed.get("verification") and parsed.get("transaction_id"):
        ids.append(c2b_alias(parsed["transaction_id"]))
    store.add_result(ids, status, parsed)
    try:
        forwarder = forward.from_env()
        if forwarder:
            forwarder.submit({"path": path, "status": status, "parsed": parsed, "raw": payload})
    except RuntimeError as exc:  # misconfigured forwarding must not cost Safaricom its acknowledgement
        log.error("not forwarding: %s", exc)
    return parsed


class CallbackReceiver:
    def __init__(self, store: Store, token: str, host: str = "127.0.0.1", port: int = 8787):
        receiver = self
        self.store, self.token = store, token
        allow = callback_ips_from_env()
        verify_above = helpers.parse_verify_above(os.environ.get("DARAJA_VERIFY_ABOVE"))
        prefix = f"/cb/{token}/"

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 (http.server API)
                if not self.path.startswith(prefix):
                    self.send_error(404)
                    return
                fwd = ", ".join(self.headers.get_all("X-Forwarded-For") or []) or None  # all lines
                if not callback_source_allowed(allow, self.client_address[0], fwd):
                    log.warning("callback refused from %s: %s",
                                callback_source(self.client_address[0], fwd),
                                self.path.replace(receiver.token, "<token>"))
                    body = b'{"error": "forbidden"}'
                    self.send_response(403)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_BODY_BYTES:
                    self.send_error(413)
                    return
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    self.send_error(400)
                    return
                record_callback(receiver.store, self.path[len(prefix) - 1:], payload, verify_above)
                body = json.dumps(_ack_for(self.path, payload)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):  # keep stdout clean: it carries the MCP stdio stream
                log.info("callback %s", (fmt % args).replace(receiver.token, "<token>"))

        self._httpd = ThreadingHTTPServer((host, port), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> CallbackReceiver:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
