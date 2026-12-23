import asyncio
import base64
import json
import random
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from mpesa_mcp import commands, helpers, server
from mpesa_mcp.client import Config, DarajaClient, DarajaError
from mpesa_mcp.receiver import CallbackReceiver
from mpesa_mcp.simulator import (
    MAGIC_PHONES,
    OUTCOMES,
    SANDBOX_PASSKEY,
    SCENARIO_HEADER,
    STARTING_FLOAT,
    STARTING_WALLET,
    SimError,
    Simulator,
    World,
    load_scenarios,
    parse_scenarios,
)
from mpesa_mcp.store import Store

TOKEN = "t" * 20
PHONE = "254712345678"


def basic(key="k", secret="s"):
    return "Basic " + base64.b64encode(f"{key}:{secret}".encode()).decode()


def stk_body(amount=10, password=None, callback="http://127.0.0.1:1/cb"):
    ts = helpers.timestamp()
    return {"BusinessShortCode": "174379", "Timestamp": ts,
            "Password": password or helpers.stk_password("174379", SANDBOX_PASSKEY, ts),
            "TransactionType": "CustomerPayBillOnline", "Amount": amount, "PartyA": PHONE,
            "PartyB": "174379", "PhoneNumber": PHONE, "CallBackURL": callback,
            "AccountReference": "ref", "TransactionDesc": "Payment"}


# ------------------------------------------------------------------ config


def test_config_simulator_url(monkeypatch):
    monkeypatch.delenv("DARAJA_SIMULATOR_URL", raising=False)
    assert Config(env="simulator", consumer_key="k", consumer_secret="s").base_url == "http://127.0.0.1:8790"
    monkeypatch.setenv("DARAJA_SIMULATOR_URL", "http://localhost:9000/")
    assert Config(env="simulator", consumer_key="k", consumer_secret="s").base_url == "http://localhost:9000"


def test_simulator_url_must_be_loopback(monkeypatch):
    monkeypatch.setenv("DARAJA_SIMULATOR_URL", "https://api.safaricom.co.ke")
    with pytest.raises(ValueError, match="loopback"):
        Config(env="simulator", consumer_key="k", consumer_secret="s")


@pytest.mark.parametrize("url", ["http://127.0.0.1:abc", "http://127.0.0.1:99999", "http://[::1", "127.0.0.1:8790",
                                 "ftp://127.0.0.1:8790", "http://127.0.0.1:8790/\x01", "http://bob:hunter2@127.0.0.1:8790",
                                 "http://127.0.0.1:8790?t=hunter2", "http://127.0.0.1:8790#hunter2"])
def test_bad_simulator_url_is_refused_without_echoing_it(url, monkeypatch):
    monkeypatch.setenv("DARAJA_SIMULATOR_URL", url)
    with pytest.raises(ValueError, match="DARAJA_SIMULATOR_URL must be") as err:
        Config(env="simulator", consumer_key="k", consumer_secret="s")
    assert "hunter2" not in str(err.value)


def test_http_callbacks_only_in_simulator():
    sim = Config(env="simulator", consumer_key="k", consumer_secret="s")
    assert sim.callback("http://localhost:8787/cb", "/x") == "http://localhost:8787/cb"
    sandbox = Config(env="sandbox", consumer_key="k", consumer_secret="s")
    with pytest.raises(ValueError, match="HTTPS"):
        sandbox.callback("http://localhost:8787/cb", "/x")


# ------------------------------------------------------------------ world


def test_tokens_issue_reject_and_expire():
    now = [1000.0]
    world = World(token_ttl=60, clock=lambda: now[0])
    token = world.issue_token(basic())["access_token"]
    world.check_token(f"Bearer {token}")
    with pytest.raises(SimError) as empty:
        world.issue_token(basic("", ""))
    assert empty.value.code == ""
    now[0] += 60
    with pytest.raises(SimError) as expired:
        world.check_token(f"Bearer {token}")
    assert expired.value.code == "404.001.03"


def test_receipts_are_daraja_shaped_and_unique():
    world = World(rng=random.Random(1))
    receipts = [world.new_receipt() for _ in range(500)]
    assert len(set(receipts)) == 500
    assert all(re.fullmatch(r"[A-Z][A-Z0-9]{9}", r) for r in receipts)


def test_stk_settles_and_moves_money():
    world = World()
    checkout = world.stk_push(stk_body(100))["CheckoutRequestID"]
    with pytest.raises(SimError) as early:
        world.stk_query({"CheckoutRequestID": checkout})
    assert early.value.body["errorCode"] == "500.001.1001"
    cb = world.settle_stk(checkout)["Body"]["stkCallback"]
    assert cb["ResultCode"] == 0
    assert world.customers[PHONE]["balance"] == STARTING_WALLET - 100
    assert world.shortcodes["174379"]["balance"] == STARTING_FLOAT + 100
    assert world.stk_query({"CheckoutRequestID": checkout})["ResultCode"] == "0"


def test_stk_insufficient_funds_moves_nothing():
    world = World()
    checkout = world.stk_push(stk_body(STARTING_WALLET + 1))["CheckoutRequestID"]
    cb = world.settle_stk(checkout)["Body"]["stkCallback"]
    assert cb["ResultCode"] == 1 and "CallbackMetadata" not in cb
    assert world.customers[PHONE]["balance"] == STARTING_WALLET
    assert world.shortcodes["174379"]["balance"] == STARTING_FLOAT


def test_stk_bad_password_rejected():
    with pytest.raises(SimError) as bad:
        World().stk_push(stk_body(password="nope"))
    assert bad.value.code == "400.002.02" and "Password" in bad.value.body["errorMessage"]


# ------------------------------------------------------------------ end to end


@pytest.fixture
def live(monkeypatch):
    sim = Simulator(port=0, callback_delay=0.05).start()
    store = Store(":memory:")
    rx = CallbackReceiver(store, TOKEN, port=0).start()
    monkeypatch.setenv("DARAJA_ENV", "simulator")
    monkeypatch.setenv("DARAJA_SIMULATOR_URL", sim.url)
    monkeypatch.setattr(server, "_state", store)
    monkeypatch.setattr(server, "STK_POLL_S", 0.01)
    monkeypatch.setattr(server, "WAIT_POLL_S", 0.01)
    cfg = Config(env="simulator", consumer_key="k", consumer_secret="s", shortcode="174379",
                 passkey=SANDBOX_PASSKEY, callback_base_url=f"http://127.0.0.1:{rx.port}", callback_token=TOKEN,
                 initiator_name="testapi", security_credential="simulator")
    monkeypatch.setattr(server, "_client", DarajaClient(cfg, httpx.AsyncClient()))
    yield sim
    rx.stop()
    sim.stop()


async def wait_for(id):
    for _ in range(200):
        out = await server.get_result(id, refresh=False)
        if out.status != "ACCEPTED":
            return out
        await asyncio.sleep(0.01)
    return out


async def test_stk_push_end_to_end(live):
    sent = await server.stk_push("0712345678", 100, "ref", idempotency_key="order-sim")
    assert sent.status == "ACCEPTED" and sent.simulated
    out = await wait_for("order-sim")
    assert out.status == "SUCCESS" and re.fullmatch(r"[A-Z][A-Z0-9]{9}", out.receipt)
    assert live.world.customers[PHONE]["balance"] == STARTING_WALLET - 100
    assert live.world.shortcodes["174379"]["balance"] == STARTING_FLOAT + 100


async def test_stk_push_insufficient_funds_end_to_end(live):
    await server.stk_push("0712345678", STARTING_WALLET + 1, "ref", idempotency_key="order-poor")
    out = await wait_for("order-poor")
    assert out.status == "FAILED" and out.result_code == "1"
    assert live.world.customers[PHONE]["balance"] == STARTING_WALLET


async def test_query_before_settlement_is_processing(live):
    live.callback_delay = 30
    sent = await server.stk_push("0712345678", 1, "ref")
    out = await server.stk_query(sent.ids["checkout_request_id"])
    assert out.status == "ACCEPTED" and "being processed" in out.message


async def test_bad_password_is_400(live):
    c = server.client()
    with pytest.raises(DarajaError) as exc:
        await c.post("/mpesa/stkpush/v1/processrequest", stk_body(password="nope"))
    assert exc.value.status == 400


async def test_push_and_wait_is_labelled_simulated(live):
    out = await server.stk_push_and_wait("0712345678", 5, "ref", timeout_s=10)
    assert out.status == "SUCCESS" and out.model_dump()["simulated"] is True


def test_mock_command_help():
    result = CliRunner().invoke(commands.app, ["mock", "--help"])
    assert result.exit_code == 0 and "simulator" in result.output.lower()


def test_simulator_needs_only_daraja_env(monkeypatch):
    for name in ("DARAJA_CONSUMER_KEY", "DARAJA_CONSUMER_SECRET", "DARAJA_SHORTCODE", "DARAJA_PASSKEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DARAJA_ENV", "simulator")
    cfg = Config.from_env()
    assert (cfg.env, cfg.shortcode, cfg.passkey) == ("simulator", "174379", SANDBOX_PASSKEY)


def test_bad_callback_url_is_logged_not_raised(caplog):
    caplog.set_level("WARNING")
    from mpesa_mcp.simulator import post_callback
    post_callback("http://[::1", {"secret": "x"})
    assert "failed" in caplog.text and "secret" not in caplog.text


def test_bad_content_length_gets_400():
    sim = Simulator(port=0).start()
    try:
        token = httpx.get(f"{sim.url}/oauth/v1/generate", headers={"Authorization": basic()}).json()["access_token"]
        import socket
        with socket.create_connection(("127.0.0.1", sim.port), timeout=5) as conn:
            conn.sendall(f"POST /mpesa/stkpush/v1/processrequest HTTP/1.1\r\nHost: x\r\n"
                         f"Authorization: Bearer {token}\r\nContent-Length: -5\r\n\r\n".encode())
            assert conn.recv(100).startswith(b"HTTP/1.0 400")
    finally:
        sim.stop()


# ------------------------------------------------------------------ scenarios

FIXTURES = Path(__file__).resolve().parents[2] / "shared" / "fixtures"
SCENARIOS = json.loads((FIXTURES / "scenarios.json").read_text())


def test_outcome_table_matches_fixture():
    codes = json.loads((FIXTURES / "result_codes.json").read_text())
    known = {k for v in codes.values() if isinstance(v, dict) for k in v}
    for name, case in SCENARIOS["outcomes"].items():
        code, desc, callbacks = OUTCOMES[name]
        assert (code, desc, callbacks) == (case["result_code"], case["result_desc"], case["callbacks"])
        assert code is None or str(code) in known
    assert set(OUTCOMES) == set(SCENARIOS["outcomes"]) and MAGIC_PHONES == SCENARIOS["magic_phones"]


@pytest.mark.parametrize("case", SCENARIOS["selection"], ids=lambda c: c["name"])
def test_scenario_selection(case):
    try:
        world = World(scenarios=parse_scenarios({"rules": case.get("rules", [])}))
        picked = world.pick(case["phone"], case.get("header"))
    except (ValueError, SimError) as exc:
        msg = exc.body["errorMessage"] if isinstance(exc, SimError) else str(exc)
        assert "error" in case and case["error"] in msg
        return
    assert "error" not in case and picked == (case["outcome"], case["delay"])


@pytest.mark.parametrize("name", [n for n, c in SCENARIOS["outcomes"].items() if c["result_code"] is not None])
def test_stk_outcome_and_money(name):
    expected = SCENARIOS["outcomes"][name]
    world = World()
    checkout = world.stk_push(stk_body(), name)["CheckoutRequestID"]
    cb = world.settle_stk(checkout)["Body"]["stkCallback"]
    assert (cb["ResultCode"], cb["ResultDesc"]) == (expected["result_code"], expected["result_desc"])
    assert ("CallbackMetadata" in cb) == expected["moves_money"]
    moved = STARTING_WALLET - world.customers[PHONE]["balance"]
    assert moved == (10 if expected["moves_money"] else 0)
    assert world.stk_query({"CheckoutRequestID": checkout})["ResultCode"] == str(expected["result_code"])


def test_queue_timeout_rejected_for_stk():
    with pytest.raises(SimError) as bad:
        World().stk_push(stk_body(), "queue_timeout")
    assert bad.value.code == "400.002.02" and "QueueTimeOutURL" in bad.value.body["errorMessage"]


@pytest.fixture
def sim_rx():
    hits = []
    sim = Simulator(port=0, callback_delay=0.05).start()
    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            hits.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    token = httpx.get(f"{sim.url}/oauth/v1/generate", headers={"Authorization": basic()}).json()["access_token"]
    yield sim, f"http://127.0.0.1:{srv.server_address[1]}/cb", token, hits
    srv.shutdown()
    sim.stop()


def push(sim, token, body, scenario=None):
    headers = {"Authorization": f"Bearer {token}"} | ({SCENARIO_HEADER: scenario} if scenario else {})
    return httpx.post(f"{sim.url}/mpesa/stkpush/v1/processrequest", json=body, headers=headers)


def settle(sim, checkout, hits, expected):
    for _ in range(200):
        if sim.world.stk[checkout]["status"] != "PROCESSING" and len(hits) >= expected:
            break
        time.sleep(0.01)
    time.sleep(0.1)  # let any extra callback land


@pytest.mark.parametrize(("scenario", "count", "code"), [
    ("cancelled", 1, 1032), ("duplicate_callback", 2, 0), ("no_callback", 0, 0)])
def test_header_picks_scenario_end_to_end(sim_rx, scenario, count, code):
    sim, url, token, hits = sim_rx
    reply = push(sim, token, stk_body(callback=url), scenario)
    assert reply.status_code == 200
    checkout = reply.json()["CheckoutRequestID"]
    settle(sim, checkout, hits, count)
    assert len(hits) == count and all(h["Body"]["stkCallback"]["ResultCode"] == code for h in hits)
    assert sim.world.stk[checkout]["status"] == str(code)


def test_unknown_header_is_400(sim_rx):
    sim, url, token, _ = sim_rx
    reply = push(sim, token, stk_body(callback=url), "explode")
    assert reply.status_code == 400 and "Unknown scenario" in reply.json()["errorMessage"]


def test_magic_phone_and_file_rule_end_to_end(sim_rx):
    sim, url, token, hits = sim_rx
    body = stk_body(callback=url) | {"PhoneNumber": "254700001037", "PartyA": "254700001037"}
    checkout = push(sim, token, body).json()["CheckoutRequestID"]
    settle(sim, checkout, hits, 1)
    assert hits[0]["Body"]["stkCallback"]["ResultCode"] == 1037
    sim.world.scenarios = parse_scenarios({"rules": [{"phone": PHONE, "outcome": "wrong_pin", "delay": 0}]})
    checkout = push(sim, token, stk_body(callback=url)).json()["CheckoutRequestID"]
    settle(sim, checkout, hits, 2)
    assert hits[1]["Body"]["stkCallback"]["ResultCode"] == 2001


def test_mock_rejects_bad_scenario_file(tmp_path):
    bad = tmp_path / "s.json"
    bad.write_text('{"rules": [{"phone": "0712345678", "outcome": "cancelled"}]}')
    result = CliRunner().invoke(commands.app, ["mock", "--port", "0", "--scenarios", str(bad)])
    assert result.exit_code != 0 and "rule 0" in result.output and "Traceback" not in result.output


def test_load_scenarios_reads_good_file(tmp_path):
    good = tmp_path / "s.json"
    good.write_text('{"rules": [{"phone": "254712345678", "outcome": "cancelled", "delay": 1.5}]}')
    assert load_scenarios(good)[0]["delay"] == 1.5
    with pytest.raises(ValueError, match="cannot read"):
        load_scenarios(tmp_path / "missing.json")


# ------------------------------------------------------------------ 17c: remaining APIs


def b2c_body(amount=100, phone=PHONE):
    return {"OriginatorConversationID": "oc-1", "InitiatorName": "testapi", "SecurityCredential": "x",
            "CommandID": "BusinessPayment", "Amount": amount, "PartyA": "600000", "PartyB": phone,
            "Remarks": "Payment", "QueueTimeOutURL": "http://127.0.0.1:1/t", "ResultURL": "http://127.0.0.1:1/r",
            "Occassion": ""}


def b2b_body(amount=100, party_b="600001", command="BusinessPayBill"):
    return {"Initiator": "testapi", "SecurityCredential": "x", "CommandID": command, "SenderIdentifierType": "4",
            "RecieverIdentifierType": "4", "Amount": amount, "PartyA": "600000", "PartyB": party_b,
            "AccountReference": "acc", "Remarks": "Payment", "QueueTimeOutURL": "http://127.0.0.1:1/t",
            "ResultURL": "http://127.0.0.1:1/r"}


def run(world, api, body, scenario=None):
    conv = world.async_request(api, body, scenario)["ConversationID"]
    url, payload = world.settle_async(conv)
    assert helpers.parse_callback(payload)  # every simulated callback parses
    return url, payload["Result"]


def test_b2c_moves_money_once():
    w = World()
    url, res = run(w, "b2c", b2c_body())
    assert url.endswith("/r") and res["ResultCode"] == 0 and res["OriginatorConversationID"] == "oc-1"
    assert w.customers[PHONE]["balance"] == STARTING_WALLET + 100
    assert w.shortcodes["600000"]["balance"] == STARTING_FLOAT - 100
    conv = next(iter(w.jobs))
    assert w.settle_async(conv)[1]["Result"] == res  # repeat settle reuses, no second payment
    assert w.customers[PHONE]["balance"] == STARTING_WALLET + 100


def test_b2c_short_float_is_code_1():
    w = World()
    _, res = run(w, "b2c", b2c_body(amount=STARTING_FLOAT + 1))
    assert res["ResultCode"] == 1 and w.shortcodes["600000"]["balance"] == STARTING_FLOAT


@pytest.mark.parametrize("name", [n for n in OUTCOMES if n != "success"])
def test_b2c_scenarios(name):
    w = World()
    url, res = run(w, "b2c", b2c_body(), name)
    code, _, _ = OUTCOMES[name]
    if name == "queue_timeout":
        assert url.endswith("/t") and res["ResultType"] == 1
    else:
        assert res["ResultCode"] == code
    moved = OUTCOMES[name][0] == 0
    assert w.customers.get(PHONE, {"balance": STARTING_WALLET})["balance"] == STARTING_WALLET + (100 if moved else 0)


def test_b2c_magic_phone():
    _, res = run(World(), "b2c", b2c_body(phone="254700002001"))
    assert res["ResultCode"] == 2001


def test_tax_lands_on_kra():
    w = World()
    body = b2b_body(party_b="572572", command="PayTaxToKRA") | {"AccountReference": "PRN123"}
    _, res = run(w, "tax", body)
    assert res["ResultCode"] == 0 and w.shortcodes["572572"]["balance"] == STARTING_FLOAT + 100


def test_reversal_once_then_invalid():
    w = World()
    _, paid = run(w, "b2b", b2b_body())
    rev = {"Initiator": "testapi", "SecurityCredential": "x", "CommandID": "TransactionReversal",
           "TransactionID": paid["TransactionID"], "Amount": 100, "ReceiverParty": "600001",
           "RecieverIdentifierType": "11", "ResultURL": "http://127.0.0.1:1/r",
           "QueueTimeOutURL": "http://127.0.0.1:1/t", "Remarks": "mistake"}
    _, res = run(w, "reversal", rev)
    assert res["ResultCode"] == 0
    assert w.shortcodes["600000"]["balance"] == w.shortcodes["600001"]["balance"] == STARTING_FLOAT
    _, again = run(w, "reversal", rev)
    assert again["ResultCode"] == "R000002" and w.shortcodes["600000"]["balance"] == STARTING_FLOAT


def status_body(**ids):
    return {"Initiator": "testapi", "SecurityCredential": "x", "CommandID": "TransactionStatusQuery",
            "PartyA": "600000", "IdentifierType": "4", "ResultURL": "http://127.0.0.1:1/r",
            "QueueTimeOutURL": "http://127.0.0.1:1/t", "Remarks": "check", "Occasion": "",
            "TransactionID": "", "OriginalConversationID": ""} | ids


def test_status_and_balance():
    w = World()
    _, paid = run(w, "b2c", b2c_body())
    _, by_receipt = run(w, "status", status_body(TransactionID=paid["TransactionID"]))
    _, by_ocid = run(w, "status", status_body(OriginalConversationID="oc-1"))
    for res in (by_receipt, by_ocid):
        params = helpers.parse_callback({"Result": res})["parameters"]
        assert res["ResultCode"] == 0 and params["ReceiptNo"] == paid["TransactionID"] and params["Amount"] == 100
    _, missing = run(w, "status", status_body(TransactionID="NOPE000000"))
    assert missing["ResultCode"] != 0
    bal_body = {k: v for k, v in status_body().items() if k not in ("TransactionID", "OriginalConversationID")}
    _, bal = run(w, "balance", bal_body | {"CommandID": "AccountBalance"})
    parsed = helpers.parse_callback({"Result": bal})
    assert {"account": "Utility Account", "available": STARTING_FLOAT - 100} .items() <= \
        next(b for b in parsed["balances"] if b["account"] == "Utility Account").items()


def test_c2b_simulate_and_pull():
    w = World()
    w.c2b_register({"ShortCode": "600000", "ResponseType": "Completed",
                    "ConfirmationURL": "http://127.0.0.1:1/c", "ValidationURL": "http://127.0.0.1:1/v"})
    reply, (url, confirm) = w.c2b_simulate({"ShortCode": "600000", "CommandID": "CustomerPayBillOnline",
                                            "Amount": 50, "Msisdn": PHONE, "BillRefNumber": "inv1"})
    assert reply["ResponseCode"] == "0" and url.endswith("/c")
    assert helpers.parse_callback(confirm)["amount"] == 50 and w.customers[PHONE]["balance"] == STARTING_WALLET - 50
    rows = w.pull({"ShortCode": "600000", "StartDate": "2000-01-01 00:00:00", "EndDate": "2100-01-01 00:00:00", "OffSetValue": "0"})
    assert [r["transactionId"] for r in rows["Response"][0]] == [confirm["TransID"]]


OPTIN = {"shortcode": "174379", "email": "a@b.co", "officialContact": "0712345678", "sendReminders": "1",
         "callbackurl": "http://127.0.0.1:1/b"}
INVOICE = {"externalReference": "i1", "billedFullName": "A B", "billedPhoneNumber": "0712345678",
           "billedPeriod": "May 2027", "invoiceName": "Rent", "dueDate": "2027-05-31", "accountReference": "acc",
           "amount": "100"}


def test_qr_ratiba_express_billmanager():
    w = World()
    qr = w.qr({"MerchantName": "M", "RefNo": "r", "Amount": 1, "TrxCode": "BG", "CPI": "174379", "Size": "300"})
    assert base64.b64decode(qr["QRCode"]).startswith(b"\x89PNG")
    with pytest.raises(SimError):
        w.qr({})
    reply, (outcome, _, cb) = w.b2b_express({
        "primaryShortCode": "600000", "receiverShortCode": "600001", "amount": "10", "paymentRef": "p",
        "callbackUrl": "http://127.0.0.1:1/x", "partnerName": "P", "RequestRefID": "rr"})
    assert reply["code"] == "0" and helpers.parse_callback(cb())["success"]
    assert w.shortcodes["600001"]["balance"] == STARTING_FLOAT + 10
    assert w.bill_manager("optin", OPTIN)["rescode"] == "200"
    assert w.bill_manager("single-invoicing", INVOICE)["rescode"] == "200"
    assert w.bill_manager("cancel-single-invoice", {"externalReference": "i1"})["rescode"] == "200"
    assert w.bill_manager("cancel-single-invoice", {"externalReference": "i1"})["rescode"] == "400"


async def wait_status(id, want="SUCCESS"):
    for _ in range(300):
        out = await server.get_result(id, refresh=False)
        if out.status == want:
            return out
        await asyncio.sleep(0.01)
    return out


async def _receipt():
    await server.b2b_payment("600001", 100, "acc", idempotency_key="b2b-r")
    return (await wait_status("b2b-r")).receipt


async def _c2b():
    base = server.client().config.callback_base_url
    assert (await server.c2b_register_urls(f"{base}/c2b/confirm", f"{base}/c2b/validate"))["ResponseCode"] == "0"
    assert (await server.c2b_simulate(50))["ResponseCode"] == "0"


async def _qr():
    qr = await server.generate_dynamic_qr("Shop", "r1", 10, "174379")
    assert qr["saved"] and Path(qr["path"]).exists()


async def _bill_manager():
    assert (await server.bill_manager_optin("a@b.co", "0712345678"))["rescode"] == "200"
    assert (await server.bill_manager_send_invoice("inv-1", "A B", "0712345678", "May 2027", "Rent",
                                                   "2027-05-31", "acc", 100))["rescode"] == "200"
    assert (await server.bill_manager_cancel_invoice("inv-1"))["rescode"] == "200"


async def _settles(sent):
    assert sent.simulated and sent.status == "ACCEPTED"
    assert (await wait_status(sent.idempotency_key)).status == "SUCCESS"


TOOLS = {
    "b2c": lambda: _settles_call(server.b2c_payment("0712345678", 100, "refund", idempotency_key="b2c-1")),
    "b2b": lambda: _settles_call(server.b2b_payment("600001", 100, "acc", idempotency_key="b2b-1")),
    "tax": lambda: _settles_call(server.b2b_payment("572572", 100, "PRN1", command="PayTaxToKRA")),
    "reversal": lambda: _reversal(),
    "status": lambda: _status(),
    "balance": lambda: _settles_call(server.account_balance()),
    "c2b": _c2b,
    "pull": lambda: _pull(),
    "qr": _qr,
    "ratiba": lambda: _settles_call(server.ratiba_create_standing_order(
        "rent", "0712345678", 100, "20270101", "20271231", "4", "acc")),
    "b2b_express": lambda: _settles_call(server.b2b_express_checkout(
        "600002", "174379", 10, "p", "Partner", idempotency_key="exp-1")),
    "bill_manager": _bill_manager,
}


async def _settles_call(call):
    await _settles(await call)


async def _reversal():
    await _settles(await server.reverse_transaction(await _receipt(), 100, "mistake", receiver_shortcode="600001"))


async def _status():
    await _settles(await server.transaction_status(transaction_id=await _receipt()))


async def _pull():
    await _c2b()
    assert (await server.pull_transactions("2000-01-01 00:00:00", "2100-01-01 00:00:00"))["ResponseCode"] == "1000"


@pytest.mark.parametrize("tool", TOOLS)
async def test_every_tool_end_to_end(tool, live, tmp_path, monkeypatch):
    monkeypatch.setenv("DARAJA_OUTPUT_DIR", str(tmp_path))
    await TOOLS[tool]()


def test_cli_commands_against_simulator(live):
    r = CliRunner()

    def cli(*args):
        out = r.invoke(commands.app, [*args, "--json"])
        assert out.exit_code == 0, out.output
        return json.loads(out.output)

    paid = cli("pay", "b2c", "0712345678", "100", "--key", "cli-b2c", "--wait", "--timeout", "10")
    assert paid["status"] == "SUCCESS" and paid["simulated"] is True
    assert cli("pay", "b2b", "600001", "100", "--account", "acc", "--key", "cli-b2b", "--wait",
               "--timeout", "10")["status"] == "SUCCESS"
    assert cli("pay", "reverse", paid["receipt"], "100", "--reason", "mistake", "--wait",
               "--timeout", "10")["status"] == "SUCCESS"
    assert cli("check", "cli-b2c", "--wait", "--timeout", "10")["status"] == "SUCCESS"
    assert cli("balance", "--wait", "--timeout", "10")["status"] == "SUCCESS"
    assert cli("result", "cli-b2c")["status"] == "SUCCESS"
    out = r.invoke(commands.app, ["history"])
    assert out.exit_code == 0 and "cli-b2c" in out.output


def test_stk_repeat_settle_moves_money_once():
    w = World()
    checkout = w.stk_push(stk_body(100))["CheckoutRequestID"]
    first = w.settle_stk(checkout)
    assert w.settle_stk(checkout) == first
    assert w.customers[PHONE]["balance"] == STARTING_WALLET - 100


# ------------------------------------------------------------------ review repairs


def test_expired_tokens_are_dropped():
    now = [1000.0]
    w = World(token_ttl=60, clock=lambda: now[0])
    w.issue_token(basic())
    now[0] += 61
    w.issue_token(basic())
    assert len(w.tokens) == 1


def test_http_token_errors_and_unknown_path():
    sim = Simulator(port=0).start()
    try:
        empty = httpx.get(f"{sim.url}/oauth/v1/generate", headers={"Authorization": basic("", "")})
        assert empty.status_code == 400 and empty.content == b""
        bad = httpx.post(f"{sim.url}/mpesa/b2c/v3/paymentrequest", json={}, headers={"Authorization": "Bearer nope"})
        assert bad.status_code == 401 and bad.json()["errorCode"] == "404.001.03"
        token = httpx.get(f"{sim.url}/oauth/v1/generate", headers={"Authorization": basic()}).json()["access_token"]
        auth = {"Authorization": f"Bearer {token}"}
        missing = httpx.post(f"{sim.url}/mpesa/nothing/here", json={}, headers=auth)
        assert missing.status_code == 404 and missing.json()["errorCode"] == "404.001.01"
        for body in ("[]", "5"):
            reply = httpx.post(f"{sim.url}/mpesa/stkpush/v1/processrequest", content=body, headers=auth)
            assert reply.status_code == 400 and "JSON object" in reply.json()["errorMessage"]
    finally:
        sim.stop()


def test_http_token_expires_after_ttl():
    now = [1000.0]
    sim = Simulator(World(token_ttl=60, clock=lambda: now[0]), port=0).start()
    try:
        token = httpx.get(f"{sim.url}/oauth/v1/generate", headers={"Authorization": basic()}).json()["access_token"]
        now[0] += 60
        reply = httpx.post(f"{sim.url}/mpesa/stkpushquery/v1/query", json={},
                           headers={"Authorization": f"Bearer {token}"})
        assert reply.status_code == 401
    finally:
        sim.stop()


def test_non_string_callback_url_is_logged_not_raised(caplog):
    caplog.set_level("WARNING")
    from mpesa_mcp.simulator import post_callback
    post_callback(123, {"secret": "x"})  # type: ignore[arg-type]
    assert "callback failed: TypeError" in caplog.text and "secret" not in caplog.text


def test_parallel_pushes_never_overdraw():
    w = World()
    w.customer(PHONE)["balance"] = 250  # covers 2 of 10 pushes of 100
    checkouts = [w.stk_push(stk_body(100))["CheckoutRequestID"] for _ in range(10)]
    threads = [threading.Thread(target=w.settle_stk, args=(c,)) for c in checkouts]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert w.customers[PHONE]["balance"] == 50
    assert sorted(w.stk[c]["status"] for c in checkouts) == ["0"] * 2 + ["1"] * 8


def test_pull_runs_alongside_transfers():
    w = World()
    errors, stop = [], threading.Event()
    body = {"ShortCode": "600000", "CommandID": "CustomerPayBillOnline", "Amount": 1, "Msisdn": PHONE}

    def pay():
        try:
            for _ in range(500):
                w.c2b_simulate(body)
        finally:
            stop.set()

    def pull():
        while not stop.wait(0.0001):  # without a pause, pay() can starve for minutes
            try:
                w.pull({"ShortCode": "600000", "StartDate": "2000-01-01 00:00:00", "EndDate": "2100-01-01 00:00:00", "OffSetValue": "0"})
            except RuntimeError as exc:
                errors.append(exc)

    threads = [threading.Thread(target=pay), threading.Thread(target=pull)]
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)  # at the default 5 ms, the two rarely overlap
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(interval)
    rows = w.pull({"ShortCode": "600000", "StartDate": "2000-01-01 00:00:00", "EndDate": "2100-01-01 00:00:00", "OffSetValue": "0"})
    assert not errors and len(rows["Response"][0]) == 500


def test_decimal_string_amounts_and_bad_offset():
    w = World()
    _, res = run(w, "b2c", b2c_body(amount="100.0"))
    assert res["ResultCode"] == 0 and w.customers[PHONE]["balance"] == STARTING_WALLET + 100
    w.c2b_simulate({"ShortCode": "600000", "CommandID": "CustomerPayBillOnline", "Amount": "50.0", "Msisdn": PHONE})
    with pytest.raises(SimError, match="OffSetValue"):
        w.pull({"ShortCode": "600000", "StartDate": "2000-01-01 00:00:00", "EndDate": "2100-01-01 00:00:00",
                "OffSetValue": "abc"})


def test_reversal_receipt_cannot_be_reversed():
    w = World()
    _, paid = run(w, "b2b", b2b_body())
    rev = {"Initiator": "testapi", "SecurityCredential": "x", "CommandID": "TransactionReversal",
           "TransactionID": paid["TransactionID"], "Amount": 100, "ReceiverParty": "600001",
           "RecieverIdentifierType": "11", "ResultURL": "http://127.0.0.1:1/r",
           "QueueTimeOutURL": "http://127.0.0.1:1/t", "Remarks": "mistake"}
    _, reversed_ = run(w, "reversal", rev)
    _, again = run(w, "reversal", rev | {"TransactionID": reversed_["TransactionID"]})
    assert again["ResultCode"] == "R000002"
    assert w.shortcodes["600000"]["balance"] == w.shortcodes["600001"]["balance"] == STARTING_FLOAT


def test_queue_timeout_rejected_without_queue_url():
    w = World()
    with pytest.raises(SimError, match="QueueTimeOutURL"):
        w.ratiba({"StandingOrderName": "rent", "StartDate": "20270101", "EndDate": "20271231",
                  "BusinessShortCode": "174379", "TransactionType": "Standing Order Customer Pay Bill",
                  "ReceiverPartyIdentifierType": "4", "Amount": "100", "PartyA": PHONE,
                  "CallBackURL": "http://127.0.0.1:1/x", "AccountReference": "acc", "TransactionDesc": "rent",
                  "Frequency": "4"}, "queue_timeout")
    with pytest.raises(SimError, match="QueueTimeOutURL"):
        w.b2b_express({"primaryShortCode": "600000", "receiverShortCode": "600001", "amount": "10",
                       "paymentRef": "p", "callbackUrl": "http://127.0.0.1:1/x", "partnerName": "P",
                       "RequestRefID": "rr"}, "queue_timeout")


@pytest.mark.parametrize(("scenario", "count", "url"), [
    ("duplicate_callback", 2, "/r"), ("no_callback", 0, "/r"), ("queue_timeout", 1, "/t")])
def test_async_callback_counts_over_http(sim_rx, scenario, count, url):
    sim, cb, token, hits = sim_rx
    base = cb.removesuffix("/cb")
    body = b2c_body() | {"ResultURL": base + "/r", "QueueTimeOutURL": base + "/t"}
    reply = httpx.post(f"{sim.url}/mpesa/b2c/v3/paymentrequest", json=body,
                       headers={"Authorization": f"Bearer {token}", SCENARIO_HEADER: scenario})
    assert reply.status_code == 200
    conv = reply.json()["ConversationID"]
    for _ in range(200):
        if "callback" in sim.world.jobs[conv] and len(hits) >= count:
            break
        time.sleep(0.01)
    time.sleep(0.1)
    assert len(hits) == count


def test_wrong_type_field_values_get_400():
    sim = Simulator(port=0).start()
    try:
        token = httpx.get(f"{sim.url}/oauth/v1/generate", headers={"Authorization": basic()}).json()["access_token"]
        auth = {"Authorization": f"Bearer {token}"}
        for bad in ('"CommandID": []', '"Amount": 1e400'):  # raw JSON: 1e400 parses to infinity
            raw = json.dumps(b2c_body())[:-1] + ", " + bad + "}"
            reply = httpx.post(f"{sim.url}/mpesa/b2c/v3/paymentrequest", content=raw, headers=auth)
            assert reply.status_code == 400, bad
    finally:
        sim.stop()


@pytest.mark.parametrize(("call", "missing"), [
    (lambda w: w.pull({"ShortCode": "600000"}), "StartDate"),
    (lambda w: w.bill_manager("optin", {}), "shortcode"),
    (lambda w: w.bill_manager("single-invoicing", {"externalReference": "i1"}), "billedFullName"),
    (lambda w: w.bill_manager("cancel-single-invoice", {}), "externalReference"),
    (lambda w: w.b2b_express({"primaryShortCode": "600000"}), "receiverShortCode"),
])
def test_other_paths_check_required_fields(call, missing):
    with pytest.raises(SimError, match=f"Missing required field {missing}"):
        call(World())
