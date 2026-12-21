"""Checked exercises (`mpesa learn check <lesson>`): post Daraja-shaped callbacks to the learner's
receiver on http://localhost and read back what it recorded.

Receiver contract (base URL B): POST B/stk, POST B/c2b/validation, POST B/b2c/timeout, and
GET B/records/<id> -> {"status": "SUCCESS|FAILED|UNKNOWN|PENDING", "count": n} (404 = no record).
Results come only from the receiver's replies and the in-process simulator's request log.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import httpx

from . import helpers
from .simulator import MAX_BODY_BYTES, Simulator

LESSONS = ("C1", "K3", "P2", "C3")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
TIMEOUT = 5.0

HINT_PAID = "Only ResultCode 0 means paid; anything else is not SUCCESS."
HINT_DUP = "Make the receipt / CheckoutRequestID unique so a duplicate changes nothing."
HINT_UNKNOWN = "A timeout is an unknown outcome, not a failure: record UNKNOWN."
HINT_RESEND = "Never resend an unknown payout; query Transaction Status first."
HINT_REJECT = "Reject an unknown account reference with C2B00012."


class Result(NamedTuple):
    name: str
    passed: bool
    hint: str


class Unreachable(Exception):
    """The receiver could not be reached at all."""


def check_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname not in LOCAL_HOSTS:
        raise ValueError("The receiver must run on http://localhost (or 127.0.0.1).")
    return url.rstrip("/")


def _id() -> str:
    return "ws_CO_" + uuid.uuid4().hex[:20]


def stk_callback(checkout: str, code: int, receipt: str = "") -> dict[str, Any]:
    cb: dict[str, Any] = {"MerchantRequestID": uuid.uuid4().hex[:20], "CheckoutRequestID": checkout,
                          "ResultCode": code, "ResultDesc": "Request cancelled by user" if code else
                          "The service request is processed successfully."}
    if code == 0:
        cb["CallbackMetadata"] = {"Item": [
            {"Name": "Amount", "Value": 10}, {"Name": "MpesaReceiptNumber", "Value": receipt},
            {"Name": "TransactionDate", "Value": int(helpers.timestamp(datetime.now(helpers.EAT)))},
            {"Name": "PhoneNumber", "Value": 254712345678}]}
    return {"Body": {"stkCallback": cb}}


def _receipt() -> str:
    return "S" + uuid.uuid4().hex[:9].upper()


class _Client:
    def __init__(self, base: str):
        self.base, self.http = base, httpx.Client(timeout=TIMEOUT)

    def post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        try:
            r = self.http.post(self.base + path, json=body)
        except httpx.HTTPError:
            raise Unreachable(self.base) from None
        return r.status_code, _json(r)

    def record(self, rid: str) -> dict[str, Any] | None:
        """The receiver's record, None when 404; a malformed one raises ValueError."""
        try:
            r = self.http.get(f"{self.base}/records/{rid}")
        except httpx.HTTPError:
            raise Unreachable(self.base) from None
        if r.status_code == 404:
            return None
        rec = _json(r)
        if r.status_code != 200 or not rec or not isinstance(rec.get("status"), str) \
                or not isinstance(rec.get("count"), int):
            raise ValueError("records endpoint must return {status, count}")
        return rec


def _json(r: httpx.Response) -> dict[str, Any] | None:
    if len(r.content) > MAX_BODY_BYTES:
        return None
    try:
        data = r.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _expect(c: _Client, name: str, path: str, body: dict[str, Any], rid: str, ok, hint: str) -> Result:
    status, _ = c.post(path, body)
    if not 200 <= status < 300:
        return Result(name, False, f"receiver returned {status}")
    try:
        rec = c.record(rid)
    except ValueError as exc:
        return Result(name, False, str(exc))
    return Result(name, bool(rec) and ok(rec), hint)


def _c1(c: _Client, wait: float) -> list[Result]:
    paid, cancelled = _id(), _id()
    return [
        _expect(c, "ResultCode 0 is recorded SUCCESS", "/stk", stk_callback(paid, 0, _receipt()), paid,
                lambda r: r["status"] == "SUCCESS", HINT_PAID),
        _expect(c, "ResultCode 1032 is not SUCCESS", "/stk", stk_callback(cancelled, 1032), cancelled,
                lambda r: r["status"] != "SUCCESS", HINT_PAID),
    ]


def _k3(c: _Client, wait: float) -> list[Result]:
    checkout = _id()
    body = stk_callback(checkout, 0, _receipt())
    status, _ = c.post("/stk", body)
    if not 200 <= status < 300:
        return [Result("Two copies make one record", False, f"receiver returned {status}")]
    return [_expect(c, "Two copies make one record", "/stk", body, checkout,
                    lambda r: r["count"] == 1 and r["status"] == "SUCCESS", HINT_DUP)]


def _p2(c: _Client, wait: float, sim: Simulator | None = None) -> list[Result]:
    ocid = uuid.uuid4().hex
    body = {"Result": {"ResultType": 1, "ResultCode": 1019, "OriginatorConversationID": ocid,
                       "ConversationID": "AG_" + uuid.uuid4().hex[:16], "TransactionID": "",
                       "ResultDesc": "Transaction expired before being processed."}}
    own = sim is None
    sim = sim or Simulator(port=0).start()
    try:
        before = len(sim.requests)
        first = _expect(c, "A queue timeout is recorded UNKNOWN", "/b2c/timeout", body, ocid,
                        lambda r: r["status"] == "UNKNOWN", HINT_UNKNOWN)
        time.sleep(wait)
        resent = any(m == "POST" and p.startswith(("/mpesa/b2c/", "/mpesa/b2pochi/"))
                     for m, p in sim.requests[before:])
        return [first, Result("The payout is not resent", not resent, HINT_RESEND)]
    finally:
        if own:
            sim.stop()


def _c3(c: _Client, wait: float) -> list[Result]:
    body = {"TransactionType": "Pay Bill", "TransID": _receipt(), "TransTime": helpers.timestamp(),
            "TransAmount": "10.00", "BusinessShortCode": "600000",
            "BillRefNumber": "NOSUCH-" + uuid.uuid4().hex[:6].upper(), "InvoiceNumber": "",
            "OrgAccountBalance": "", "ThirdPartyTransID": "", "MSISDN": "254712345678", "FirstName": "Learner"}
    status, reply = c.post("/c2b/validation", body)
    if not 200 <= status < 300:
        return [Result("An unknown account is rejected", False, f"receiver returned {status}")]
    return [Result("An unknown account is rejected", bool(reply) and reply.get("ResultCode") == "C2B00012",
                   HINT_REJECT)]


CHECKS = {"C1": _c1, "K3": _k3, "P2": _p2, "C3": _c3}


def run_check(lesson: str, url: str, wait: float = 3.0, **kw: Any) -> list[Result]:
    """Run one lesson's checks. Raises ValueError (bad lesson or URL) or Unreachable."""
    lesson = lesson.upper()
    if lesson not in CHECKS:
        raise ValueError(f"Unknown lesson {lesson}; choose one of {', '.join(LESSONS)}.")
    c = _Client(check_url(url))
    try:
        return CHECKS[lesson](c, wait, **kw)
    finally:
        c.http.close()
