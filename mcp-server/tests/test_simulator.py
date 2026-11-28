import asyncio
import base64
import random
import re

import httpx
import pytest
from typer.testing import CliRunner

from mpesa_mcp import commands, helpers, server
from mpesa_mcp.client import Config, DarajaClient, DarajaError
from mpesa_mcp.receiver import CallbackReceiver
from mpesa_mcp.simulator import SANDBOX_PASSKEY, STARTING_WALLET, SimError, Simulator, World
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
    assert empty.value.status == 400
    now[0] += 60
    with pytest.raises(SimError) as expired:
        world.check_token(f"Bearer {token}")
    assert expired.value.status == 401 and expired.value.body["errorCode"] == "404.001.03"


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
    assert world.shortcodes["174379"]["balance"] == 100
    assert world.stk_query({"CheckoutRequestID": checkout})["ResultCode"] == "0"


def test_stk_insufficient_funds_moves_nothing():
    world = World()
    checkout = world.stk_push(stk_body(STARTING_WALLET + 1))["CheckoutRequestID"]
    cb = world.settle_stk(checkout)["Body"]["stkCallback"]
    assert cb["ResultCode"] == 1 and "CallbackMetadata" not in cb
    assert world.customers[PHONE]["balance"] == STARTING_WALLET
    assert world.shortcodes["174379"]["balance"] == 0


def test_stk_bad_password_rejected():
    with pytest.raises(SimError) as bad:
        World().stk_push(stk_body(password="nope"))
    assert bad.value.status == 400 and "Password" in bad.value.body["errorMessage"]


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
    cfg = Config(env="simulator", consumer_key="k", consumer_secret="s", shortcode="174379",
                 passkey=SANDBOX_PASSKEY, callback_base_url=f"http://127.0.0.1:{rx.port}", callback_token=TOKEN)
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
    assert live.world.shortcodes["174379"]["balance"] == 100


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
