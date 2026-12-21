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
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import helpers, validation

log = logging.getLogger("mpesa_mcp.simulator")

# Safaricom's public sandbox Lipa na M-Pesa Online passkey for shortcode 174379.
SANDBOX_PASSKEY = "bfb279f9aa9bdbcf158e97dd71a467cd2e0c893059b10f78e6b72ada1ed2c919"
STARTING_WALLET = 10_000
STARTING_FLOAT = 1_000_000  # every shortcode starts funded, like Daraja's sandbox ones
DEFAULT_PIN = "1234"
DEFAULT_PORT = 8790
MAX_BODY_BYTES = 1_000_000
PROCESSING = "PROCESSING"
SCENARIO_HEADER = "X-Daraja-Sim-Scenario"

_OK = (0, "The service request is processed successfully.")
# name -> (STK ResultCode, ResultDesc, callbacks posted). Mirrors shared/fixtures/scenarios.json.
OUTCOMES: dict[str, tuple[int | None, str | None, int]] = {
    "success": (*_OK, 1),
    "cancelled": (1032, "Request cancelled by user", 1),
    "unreachable": (1037, "DS timeout user cannot be reached", 1),
    "wrong_pin": (2001, "The initiator information is invalid.", 1),
    "insufficient_funds": (1, "The balance is insufficient for the transaction.", 1),
    "duplicate_callback": (*_OK, 2),
    "no_callback": (*_OK, 0),
    "queue_timeout": (None, None, 0),  # async APIs only; they post the timeout body once
}
MAGIC_PHONES = {
    "254700001032": "cancelled", "254700001037": "unreachable", "254700002001": "wrong_pin",
    "254700000001": "insufficient_funds", "254700000002": "duplicate_callback",
    "254700000003": "no_callback", "254700000004": "queue_timeout",
}


class SimError(Exception):
    """A Daraja-shaped error. `Simulator` maps its code to an HTTP status (see HTTP_STATUS)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.body = {"requestId": uuid.uuid4().hex[:20], "errorCode": code, "errorMessage": message}


# Daraja error code -> HTTP status. "" is a bad consumer key (Daraja replies 400 with an empty body).
HTTP_STATUS = {"": 400, "400.002.02": 400, "404.001.03": 401, "404.001.01": 404, "500.001.1001": 500}


def _bad(message: str) -> SimError:
    return SimError("400.002.02", f"Bad Request - {message}")


def parse_scenarios(data: Any) -> list[dict[str, Any]]:
    """Validate a scenario file's contents; raises ValueError naming the bad rule."""
    if not isinstance(data, dict) or set(data) != {"rules"} or not isinstance(data["rules"], list):
        raise ValueError('scenario file must be {"rules": [...]}')
    for i, rule in enumerate(data["rules"]):
        ok = (isinstance(rule, dict) and {"phone", "outcome"} <= set(rule) <= {"phone", "outcome", "delay"}
              and isinstance(rule["phone"], str) and len(rule["phone"]) == 12 and rule["phone"].isdigit()
              and rule["phone"][:4] in ("2547", "2541") and rule["outcome"] in OUTCOMES
              and (rule.get("delay") is None or (isinstance(rule["delay"], int | float)
                                                 and not isinstance(rule["delay"], bool) and rule["delay"] >= 0)))
        if not ok:
            raise ValueError(f"rule {i} is invalid: needs phone 2547XXXXXXXX, outcome one of "
                             f"{', '.join(OUTCOMES)}, optional delay >= 0")
    return data["rules"]


def load_scenarios(path: str | Path) -> list[dict[str, Any]]:
    try:
        return parse_scenarios(json.loads(Path(path).read_text()))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read scenario file {path}: {exc}") from None


class World:
    def __init__(self, token_ttl: int = 3599, clock: Callable[[], float] = time.time,
                 rng: random.Random | None = None, scenarios: list[dict[str, Any]] | None = None):
        self.token_ttl, self.clock, self.rng = token_ttl, clock, rng or random.SystemRandom()
        self.scenarios = scenarios or []
        self.lock = threading.Lock()
        self.customers: dict[str, dict[str, Any]] = {}
        self.shortcodes: dict[str, dict[str, Any]] = {
            "174379": {"passkey": SANDBOX_PASSKEY, "balance": STARTING_FLOAT}}
        self.tokens: dict[str, float] = {}
        self.receipts: set[str] = set()
        self.stk: dict[str, dict[str, Any]] = {}
        self.txns: dict[str, dict[str, Any]] = {}  # receipt -> settled transfer
        self.by_ocid: dict[str, str] = {}  # OriginatorConversationID -> receipt
        self.jobs: dict[str, dict[str, Any]] = {}  # ConversationID -> async request
        self.c2b_urls: dict[str, dict[str, str]] = {}
        self.invoices: set[str] = set()

    # ---------------------------------------------------------------- auth
    def issue_token(self, authorization: str | None) -> dict[str, str]:
        try:
            key, _, secret = base64.b64decode((authorization or "").removeprefix("Basic ")).decode().partition(":")
        except ValueError:
            key = secret = ""
        if not key or not secret:
            raise SimError("", "")  # Daraja answers bad keys with an empty body
        token = uuid.uuid4().hex
        with self.lock:
            now = self.clock()
            self.tokens = {t: exp for t, exp in self.tokens.items() if exp > now}  # drop expired ones
            self.tokens[token] = now + self.token_ttl
        return {"access_token": token, "expires_in": str(self.token_ttl)}

    def check_token(self, authorization: str | None) -> None:
        expiry = self.tokens.get((authorization or "").removeprefix("Bearer "))
        if expiry is None or self.clock() >= expiry:
            raise SimError("404.001.03", "Invalid Access Token")

    # ---------------------------------------------------------------- world
    def customer(self, phone: str) -> dict[str, Any]:
        return self.customers.setdefault(phone, {"balance": STARTING_WALLET, "pin": DEFAULT_PIN})

    def shortcode(self, code: str) -> dict[str, Any]:
        return self.shortcodes.setdefault(code, {"passkey": None, "balance": STARTING_FLOAT})

    def account(self, party: str) -> dict[str, Any]:
        """A phone's wallet or a shortcode's float."""
        return self.customer(party) if len(party) == 12 and party.startswith("254") else self.shortcode(party)

    def transfer(self, src: str, dst: str, amount: int, ocid: str | None = None,
                 reversal: bool = False) -> str | None:
        """Move money under the lock (caller holds it); None when the payer is short."""
        payer = self.account(src)
        if payer["balance"] < amount:
            return None
        payer["balance"] -= amount
        self.account(dst)["balance"] += amount
        receipt = self.new_receipt()
        self.txns[receipt] = {"from": src, "to": dst, "amount": amount, "time": self.clock(), "reversed": False,
                               "reversal": reversal}
        if ocid:
            self.by_ocid[ocid] = receipt
        return receipt

    def _eat_now(self, fmt: str = "%Y%m%d%H%M%S") -> str:
        return datetime.fromtimestamp(self.clock(), helpers.EAT).strftime(fmt)

    def new_receipt(self) -> str:
        chars = string.ascii_uppercase + string.digits
        while True:
            receipt = self.rng.choice(string.ascii_uppercase) + "".join(self.rng.choice(chars) for _ in range(9))
            if receipt not in self.receipts:
                self.receipts.add(receipt)
                return receipt

    def pick(self, phone: str, header: str | None = None) -> tuple[str, float | None]:
        """Outcome and callback delay: header, then scenario file rule, then magic phone, then success."""
        if header is not None:
            if header not in OUTCOMES:
                raise _bad(f"Unknown scenario {header}")
            return header, None
        for rule in self.scenarios:
            if rule["phone"] == phone:
                return rule["outcome"], rule.get("delay")
        return MAGIC_PHONES.get(phone, "success"), None

    def _pick_sync(self, phone: str, header: str | None) -> tuple[str, float | None]:
        """pick() for APIs with no QueueTimeOutURL (STK, Ratiba, B2B Express)."""
        outcome, delay = self.pick(phone, header)
        if outcome == "queue_timeout":
            raise _bad(f"Scenario {outcome} applies only to APIs with a QueueTimeOutURL")
        return outcome, delay

    # ---------------------------------------------------------------- STK
    def stk_push(self, body: dict[str, Any], scenario: str | None = None) -> dict[str, Any]:
        _check("stk", body)
        code = str(body["BusinessShortCode"])
        shortcode = self.shortcodes.get(code)
        if not shortcode or not shortcode["passkey"]:
            raise _bad(f"Invalid BusinessShortCode {code}")
        if body["Password"] != helpers.stk_password(code, shortcode["passkey"], str(body["Timestamp"])):
            raise _bad("Invalid Password")
        outcome, delay = self._pick_sync(str(body["PhoneNumber"]), scenario)
        checkout = f"ws_CO_{datetime.now(helpers.EAT):%d%m%Y%H%M%S}{self.rng.randrange(10**9):09d}"
        merchant = f"{uuid.uuid4().hex[:5]}-{uuid.uuid4().hex[:8]}-1"
        with self.lock:
            self.stk[checkout] = {"merchant": merchant, "status": PROCESSING, "amount": _whole(body["Amount"]),
                                  "phone": str(body["PhoneNumber"]), "shortcode": code,
                                  "callback_url": body["CallBackURL"], "outcome": outcome, "delay": delay}
        msg = "Success. Request accepted for processing"
        return {"MerchantRequestID": merchant, "CheckoutRequestID": checkout, "ResponseCode": "0",
                "ResponseDescription": msg, "CustomerMessage": msg}

    def settle_stk(self, checkout: str) -> dict[str, Any]:
        """Decide the outcome (moving money atomically) and return the callback payload."""
        with self.lock:
            req = self.stk[checkout]
            if "callback" in req:  # settled already: never move money twice
                return req["callback"]
            wallet = self.customer(req["phone"])
            cb: dict[str, Any] = {"MerchantRequestID": req["merchant"], "CheckoutRequestID": checkout}
            code, desc, _ = OUTCOMES[req["outcome"]]
            if code != 0:
                req.update(status=str(code), desc=desc)
            elif receipt := (wallet["balance"] >= req["amount"]
                             and self.transfer(req["phone"], req["shortcode"], req["amount"])):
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
            req["callback"] = {"Body": {"stkCallback": cb}}
            return req["callback"]

    def stk_query(self, body: dict[str, Any]) -> dict[str, Any]:
        req = self.stk.get(str(body.get("CheckoutRequestID")))
        if not req:
            raise _bad("Invalid CheckoutRequestID")
        if req["status"] == PROCESSING:
            raise SimError("500.001.1001", "The transaction is being processed")
        return {"ResponseCode": "0", "ResponseDescription": "The service request has been accepted successsfully",
                "MerchantRequestID": req["merchant"], "CheckoutRequestID": body["CheckoutRequestID"],
                "ResultCode": req["status"], "ResultDesc": req["desc"]}

    # ---------------------------------------------------------------- async Result APIs
    def async_request(self, api: str, body: dict[str, Any], scenario: str | None = None) -> dict[str, Any]:
        """B2C, B2Pochi, B2B, tax, reversal, balance, status: accept now, Result on ResultURL later."""
        _check(api, body)
        phone = str(body["PartyB"]) if api in ("b2c", "b2pochi") else ""
        outcome, delay = self.pick(phone, scenario)
        ocid = str(body.get("OriginatorConversationID") or uuid.uuid4())
        conv = f"AG_{self._eat_now('%Y%m%d')}_{uuid.uuid4().hex[:20]}"
        with self.lock:
            self.jobs[conv] = {"api": api, "body": body, "outcome": outcome, "delay": delay, "ocid": ocid}
        return {"ConversationID": conv, "OriginatorConversationID": ocid, "ResponseCode": "0",
                "ResponseDescription": "Accept the service request successfully."}

    def settle_async(self, conv: str) -> tuple[str, dict[str, Any]]:
        """Decide once (moving money atomically); returns (callback URL, payload). Repeats reuse it."""
        with self.lock:
            job = self.jobs[conv]
            if "callback" not in job:
                job["callback"] = self._settle_job(conv, job)
            return job["callback"]

    def _settle_job(self, conv: str, job: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        body, outcome = job["body"], job["outcome"]
        res: dict[str, Any] = {"ResultType": 0, "OriginatorConversationID": job["ocid"], "ConversationID": conv}
        if outcome == "queue_timeout":  # moves nothing; caller must query before any retry
            res.update(ResultType=1, ResultCode=1019, ResultDesc="Transaction expired before being processed.",
                       TransactionID="")
            return body["QueueTimeOutURL"], {"Result": res}
        code, desc, _ = OUTCOMES[outcome]
        params: list[tuple[str, Any]] = []
        receipt: str | None = None
        if code == 0:
            code, desc, receipt, params = getattr(self, "_do_" + job["api"])(body, job["ocid"])
        res.update(ResultCode=code, ResultDesc=desc, TransactionID=receipt or (self.new_receipt() if code == 0 else ""))
        if params:
            res["ResultParameters"] = {"ResultParameter": [{"Key": k, "Value": v} for k, v in params]}
        return body["ResultURL"], {"Result": res}

    _SHORT = (1, "The balance is insufficient for the transaction.")

    def _pay(self, src: str, dst: str, amount: int, ocid: str, reversal: bool = False):
        receipt = self.transfer(src, dst, amount, ocid, reversal)
        return receipt, (_OK if receipt else self._SHORT)

    def _do_b2c(self, body, ocid):
        phone, amount = str(body["PartyB"]), _whole(body["Amount"])
        receipt, (code, desc) = self._pay(str(body["PartyA"]), phone, amount, ocid)
        return code, desc, receipt, receipt and [
            ("TransactionAmount", amount), ("TransactionReceipt", receipt),
            ("ReceiverPartyPublicName", f"{phone} - Simulated Customer"),
            ("TransactionCompletedDateTime", self._eat_now("%d.%m.%Y %H:%M:%S")),
            ("B2CUtilityAccountAvailableFunds", self.shortcode(str(body["PartyA"]))["balance"])]

    _do_b2pochi = _do_b2c

    def _do_b2b(self, body, ocid):
        dst, amount = str(body["PartyB"]), _whole(body["Amount"])
        receipt, (code, desc) = self._pay(str(body["PartyA"]), dst, amount, ocid)
        return code, desc, receipt, receipt and [
            ("Amount", amount), ("TransCompletedTime", self._eat_now()),
            ("ReceiverPartyPublicName", f"{dst} - Simulated Business"),
            ("BillReferenceNumber", body.get("AccountReference", ""))]

    _do_tax = _do_b2b

    def _do_reversal(self, body, ocid):
        txn = self.txns.get(str(body["TransactionID"]))
        if not txn or txn["reversed"] or txn["reversal"]:  # Daraja never reverses a reversal
            return "R000002", "The OriginalTransactionID is invalid.", None, []
        receipt, (code, desc) = self._pay(txn["to"], txn["from"], txn["amount"], ocid, reversal=True)
        if receipt:
            txn["reversed"] = True
        return code, desc, receipt, receipt and [
            ("Amount", txn["amount"]), ("OriginalTransactionID", body["TransactionID"]),
            ("TransCompletedTime", self._eat_now()), ("CreditPartyPublicName", txn["from"]),
            ("DebitPartyPublicName", txn["to"])]

    def _do_balance(self, body, ocid):
        bal = f"{self.shortcode(str(body['PartyA']))['balance']:.2f}"
        accounts = "&".join(f"{name}|KES|{amt}|{amt}|0.00|0.00" for name, amt in
                            (("Working Account", "0.00"), ("Utility Account", bal), ("Charges Paid Account", "0.00")))
        return *_OK, None, [("AccountBalance", accounts), ("BOCompletedTime", self._eat_now())]

    def _do_status(self, body, ocid):
        receipt = str(body.get("TransactionID") or "") or self.by_ocid.get(str(body.get("OriginalConversationID")))
        txn = self.txns.get(receipt or "")
        if not txn:
            return 25, "Invalid request parameters: transaction not found.", None, []
        done = datetime.fromtimestamp(txn["time"], helpers.EAT).strftime("%Y%m%d%H%M%S")
        return *_OK, receipt, [
            ("ReceiptNo", receipt), ("Amount", txn["amount"]), ("DebitPartyName", txn["from"]),
            ("CreditPartyName", txn["to"]), ("TransactionStatus", "Reversed" if txn["reversed"] else "Completed"),
            ("FinalisedTime", int(done)), ("InitiatedTime", int(done))]

    # ---------------------------------------------------------------- C2B and pull
    def c2b_register(self, body: dict[str, Any]) -> dict[str, Any]:
        _check("c2b_register", body)
        with self.lock:
            self.c2b_urls[str(body["ShortCode"])] = {"confirmation": body["ConfirmationURL"],
                                                     "validation": body["ValidationURL"]}
        return {"OriginatorCoversationID": uuid.uuid4().hex, "ResponseCode": "0", "ResponseDescription": "Success"}

    def c2b_simulate(self, body: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, dict[str, Any]] | None]:
        """Pay the shortcode from the customer; returns the reply and the Confirmation to post, if any."""
        _check("c2b_simulate", body)
        code, phone, amount = str(body["ShortCode"]), str(body["Msisdn"]), _whole(body["Amount"])
        with self.lock:
            receipt = self.transfer(phone, code, amount)
            if not receipt:
                raise _bad("The balance is insufficient for the transaction.")
            self.txns[receipt].update(bill_ref=body.get("BillRefNumber") or "", c2b=True)
            confirm = None
            if code in self.c2b_urls:
                confirm = (self.c2b_urls[code]["confirmation"], {
                    "TransactionType": "Pay Bill" if body["CommandID"] == "CustomerPayBillOnline" else "Buy Goods",
                    "TransID": receipt, "TransTime": self._eat_now(), "TransAmount": f"{amount:.2f}",
                    "BusinessShortCode": code, "BillRefNumber": body.get("BillRefNumber") or "",
                    "InvoiceNumber": "", "OrgAccountBalance": f"{self.shortcode(code)['balance']:.2f}",
                    "ThirdPartyTransID": "", "MSISDN": phone, "FirstName": "Simulated"})
        return ({"OriginatorCoversationID": uuid.uuid4().hex, "ResponseCode": "0",
                 "ResponseDescription": "Accept the service request successfully."}, confirm)

    def pull(self, body: dict[str, Any]) -> dict[str, Any]:
        _require("pull", body)
        try:
            start, end = (datetime.strptime(str(body[k]), "%Y-%m-%d %H:%M:%S").replace(tzinfo=helpers.EAT).timestamp()
                          for k in ("StartDate", "EndDate"))
        except (KeyError, ValueError):
            raise _bad("StartDate and EndDate must be 'YYYY-MM-DD HH:MM:SS'") from None
        code = str(body.get("ShortCode"))
        with self.lock:
            txns = list(self.txns.items())
        rows = [{"transactionId": r, "trxDate": datetime.fromtimestamp(t["time"], helpers.EAT).isoformat(),
                 "msisdn": int(t["from"]), "sender": "MPESA", "transactiontype": "c2b-pay-bill-debit",
                 "billreference": t["bill_ref"], "amount": f"{t['amount']:.2f}", "organizationname": "Simulated"}
                for r, t in txns if t.get("c2b") and t["to"] == code and start <= t["time"] <= end]
        try:
            offset = int(body.get("OffSetValue") or 0)
        except (TypeError, ValueError):
            raise _bad("OffSetValue must be a whole number") from None
        return {"ResponseRefID": uuid.uuid4().hex, "ResponseCode": "1000", "ResponseMessage": "Success",
                "Response": [rows[offset:offset + 1000]]}

    # ---------------------------------------------------------------- QR, Ratiba, B2B Express, Bill Manager
    def qr(self, body: dict[str, Any]) -> dict[str, Any]:
        _check("qr", body)
        return {"ResponseCode": "00", "RequestID": uuid.uuid4().hex,
                "ResponseDescription": "The service request is processed successfully.", "QRCode": QR_PNG}

    def ratiba(self, body: dict[str, Any], scenario: str | None = None) -> tuple[dict[str, Any], Callable]:
        """Accept a standing order; returns the reply and a function building its callback."""
        _check("ratiba", body)
        outcome, delay = self._pick_sync(str(body["PartyA"]), scenario)
        ref = uuid.uuid4().hex
        code, desc, _ = OUTCOMES[outcome]

        def callback() -> dict[str, Any]:
            data = [{"name": "TransactionID", "value": self.new_receipt() if code == 0 else ""},
                    {"name": "responseRefID", "value": ref}]
            return {"responseHeader": {"responseRefID": ref, "requestRefID": uuid.uuid4().hex,
                                       "responseCode": str(code), "responseDescription": desc},
                    "responseBody": {"responseData": data}}

        reply = {"ResponseHeader": {"responseRefID": ref, "responseCode": "200",
                                    "responseDescription": "Request accepted for processing"},
                 "ResponseBody": {"responseDescription": "Request accepted for processing", "responseCode": "200"}}
        return reply, (outcome, delay, callback)

    def b2b_express(self, body: dict[str, Any], scenario: str | None = None) -> tuple[dict[str, Any], tuple]:
        _require("b2b_express", body)
        outcome, delay, amount = *self._pick_sync("", scenario), _whole(body["amount"])

        def callback() -> dict[str, Any]:
            with self.lock:
                code, desc, _ = OUTCOMES[outcome]
                receipt = None
                if code == 0:
                    receipt, (code, desc) = self._pay(str(body["primaryShortCode"]), str(body["receiverShortCode"]),
                                                      amount, str(body["RequestRefID"]))
            return {"resultCode": str(code), "resultDesc": desc, "amount": amount,
                    "requestId": body["RequestRefID"], "resultType": "0", "conversationID": uuid.uuid4().hex,
                    "transactionId": receipt or "", "status": "SUCCESS" if code == 0 else "FAILED"}

        return {"code": "0", "status": "USSD Initiated Successfully"}, (outcome, delay, callback)

    def bill_manager(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        _require(action, body)
        ok = {"rescode": "200", "resmsg": "Success"}
        if action == "optin":
            return ok | {"app_key": uuid.uuid4().hex[:16]}
        if action == "single-invoicing":
            _whole(body["amount"])
        ref = str(body["externalReference"])
        with self.lock:
            if action == "single-invoicing":
                self.invoices.add(ref)
                return ok | {"Status_Message": "Invoice sent successfully"}
            if ref not in self.invoices:
                return {"rescode": "400", "resmsg": f"Invoice {ref} not found"}
            self.invoices.discard(ref)
            return ok | {"Status_Message": "Invoice cancelled successfully"}


# A 1x1 PNG: real QR rendering is out of scope; this decodes and saves like Daraja's.
QR_PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
ASYNC_PATHS = {
    "/mpesa/b2c/v3/paymentrequest": "b2c", "/mpesa/b2pochi/v1/paymentrequest": "b2pochi",
    "/mpesa/b2b/v1/paymentrequest": "b2b", "/mpesa/b2b/v1/remittax": "tax",
    "/mpesa/reversal/v1/request": "reversal", "/mpesa/accountbalance/v1/query": "balance",
    "/mpesa/transactionstatus/v1/query": "status",
}


def _whole(value: Any) -> int:
    """An amount validation already accepted as whole ("100", 100 or "100.0")."""
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        raise _bad(f"Amount is not numeric: {value!r}") from None


# Required fields for paths shared validation does not cover (its rules are mirrored in Node).
SIM_REQUIRED = {
    "pull": ["ShortCode", "StartDate", "EndDate", "OffSetValue"],
    "b2b_express": ["primaryShortCode", "receiverShortCode", "amount", "paymentRef", "callbackUrl",
                    "partnerName", "RequestRefID"],
    "optin": ["shortcode", "email", "officialContact", "sendReminders", "callbackurl"],
    "single-invoicing": ["externalReference", "billedFullName", "billedPhoneNumber", "billedPeriod",
                         "invoiceName", "dueDate", "accountReference", "amount"],
    "cancel-single-invoice": ["externalReference"],
}


def _require(api: str, body: dict[str, Any]) -> None:
    for field in SIM_REQUIRED[api]:
        if body.get(field) in (None, ""):
            raise _bad(f"Missing required field {field}")
        if isinstance(body[field], list | dict):
            raise _bad(f"{field} must be a single value")


def _check(api: str, body: dict[str, Any]) -> None:
    """Daraja's rules, except callbacks may be plain http://localhost here."""
    try:
        found = validation.validate(api, body)
    except (TypeError, ValueError, OverflowError):  # e.g. a list as CommandID, or Amount 1e400
        raise _bad("A field has a value of the wrong type") from None
    problems = [p for p in found if not p.split(" ", 1)[0].endswith("URL")]
    if problems:
        raise _bad("; ".join(problems))


def post_callback(url: str, payload: dict[str, Any]) -> None:
    try:
        httpx.post(url, json=payload, timeout=10)
    except Exception as exc:  # noqa: BLE001 - a bad URL of any type must not kill the timer; never log the payload
        log.warning("callback failed: %s", type(exc).__name__)


class Simulator:
    def __init__(self, world: World | None = None, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
                 callback_delay: float = 2.0):
        sim = self
        self.world, self.callback_delay = world or World(), callback_delay
        self.requests: list[tuple[str, str]] = []  # (method, path), no bodies; read by `mpesa learn check`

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
                    self._reply(HTTP_STATUS.get(exc.code, 400), exc.body if exc.code else None)

            def do_GET(self):  # noqa: N802 (http.server API)
                sim.requests.append(("GET", urlsplit(self.path).path))
                if urlsplit(self.path).path == "/oauth/v1/generate":
                    self._handle(lambda: sim.world.issue_token(self.headers.get("Authorization")))
                else:
                    self._reply(404, {"errorCode": "404.001.01", "errorMessage": f"Not simulated yet: {self.path}"})

            def do_POST(self):  # noqa: N802
                sim.requests.append(("POST", urlsplit(self.path).path))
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
                if not isinstance(body, dict):
                    raise _bad("Body must be a JSON object")
                path = urlsplit(self.path).path
                if path == "/mpesa/stkpush/v1/processrequest":
                    reply = sim.world.stk_push(body, self.headers.get(SCENARIO_HEADER))
                    sim.schedule(reply["CheckoutRequestID"])
                    return reply
                if path == "/mpesa/stkpushquery/v1/query":
                    return sim.world.stk_query(body)
                return sim.route(path, body, self.headers.get(SCENARIO_HEADER))

            def log_message(self, fmt, *args):  # stdout may carry the MCP stdio stream
                log.info("simulator %s", fmt % args)

        self._httpd = ThreadingHTTPServer((host, port), Handler)
        self.port = self._httpd.server_address[1]
        self.url = f"http://{host}:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def route(self, path: str, body: dict[str, Any], scenario: str | None) -> dict[str, Any]:
        w = self.world
        if path in ASYNC_PATHS:
            reply = w.async_request(ASYNC_PATHS[path], body, scenario)
            conv = reply["ConversationID"]
            job = w.jobs[conv]
            count = 1 if job["outcome"] == "queue_timeout" else OUTCOMES[job["outcome"]][2]
            self.later(job["delay"], count, lambda: w.settle_async(conv))
            return reply
        if path == "/mpesa/c2b/v2/registerurl":
            return w.c2b_register(body)
        if path == "/mpesa/c2b/v2/simulate":
            reply, confirm = w.c2b_simulate(body)
            if confirm:
                self.later(None, 1, lambda: confirm)
            return reply
        if path == "/pulltransactions/v1/query":
            return w.pull(body)
        if path == "/mpesa/qrcode/v1/generate":
            return w.qr(body)
        if path in ("/standingorder/v1/createStandingOrderExternal", "/v1/ussdpush/get-msisdn"):
            make = w.ratiba if path.startswith("/standing") else w.b2b_express
            reply, (outcome, delay, callback) = make(body, scenario)
            url = body.get("CallBackURL") or body.get("callbackUrl")
            self.later(delay, OUTCOMES[outcome][2], lambda: (url, callback()))
            return reply
        if path.startswith("/v1/billmanager-invoice/"):
            action = path.rsplit("/", 1)[1]
            if action in ("optin", "single-invoicing", "cancel-single-invoice"):
                return w.bill_manager(action, body)
        raise SimError("404.001.01", f"Not simulated: {path}")

    def later(self, delay: float | None, count: int, settle: Callable[[], tuple[str, dict[str, Any]]]) -> None:
        """After the delay, settle and post the callback `count` times (0 still settles)."""
        def fire() -> None:
            url, payload = settle()
            for _ in range(count):
                post_callback(url, payload)

        timer = threading.Timer(self.callback_delay if delay is None else delay, fire)
        timer.daemon = True
        timer.start()

    def schedule(self, checkout: str) -> None:
        req = self.world.stk[checkout]
        self.later(req["delay"], OUTCOMES[req["outcome"]][2],
                   lambda: (req["callback_url"], self.world.settle_stk(checkout)))

    def start(self) -> Simulator:
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        self._httpd.serve_forever()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
