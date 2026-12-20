import json

import pytest
from starlette.testclient import TestClient

from mpesa_mcp import remote

TOKEN = "x" * 40
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("DARAJA_MCP_TOKEN", TOKEN)
    for key in remote.HOSTED_DEFAULTS:
        monkeypatch.setenv(key, "")  # recorded, so values build_app sets are undone after the test
    return monkeypatch


def test_refuses_to_start_without_a_strong_token(monkeypatch):
    monkeypatch.delenv("DARAJA_MCP_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="DARAJA_MCP_TOKEN"):
        remote.build_app()
    monkeypatch.setenv("DARAJA_MCP_TOKEN", "short")
    with pytest.raises(RuntimeError, match="32"):
        remote.build_app()


def test_requests_need_the_bearer_token(env):
    with TestClient(remote.build_app(), base_url="http://127.0.0.1:8000") as http:
        assert http.get("/healthz").json() == {"ok": True}
        assert http.post("/mcp", json=INIT, headers=HEADERS).status_code == 401
        wrong = {**HEADERS, "authorization": "Bearer " + "y" * 40}
        assert http.post("/mcp", json=INIT, headers=wrong).status_code == 401
        ok = http.post("/mcp", json=INIT, headers={**HEADERS, "authorization": f"Bearer {TOKEN}"})
        assert ok.status_code == 200 and "mpesa-daraja" in ok.text


def test_hosted_mode_starts_cautious_unless_told_otherwise(env):
    import os

    remote.build_app()
    assert os.environ["DARAJA_READ_ONLY"] == "true" and os.environ["DARAJA_APPROVAL_THRESHOLD"] == "0"
    env.setenv("DARAJA_READ_ONLY", "false")
    env.setenv("DARAJA_APPROVAL_THRESHOLD", "2000")
    remote.build_app()
    assert os.environ["DARAJA_READ_ONLY"] == "false" and os.environ["DARAJA_APPROVAL_THRESHOLD"] == "2000"


def test_callbacks_share_the_port_and_skip_the_bearer_token(env):
    from mpesa_mcp import server
    from mpesa_mcp.store import Store

    env.setattr(server, "_state", Store(":memory:"))
    env.setenv("DARAJA_CALLBACK_TOKEN", "c" * 20)
    cb = {"Body": {"stkCallback": {"MerchantRequestID": "m1", "CheckoutRequestID": "ws_CO_9",
                                   "ResultCode": 1032, "ResultDesc": "Cancelled"}}}
    with TestClient(remote.build_app(), base_url="http://127.0.0.1:8000") as http:
        ok = http.post("/cb/" + "c" * 20 + "/mpesa/stk/callback", json=cb)
        assert ok.status_code == 200 and ok.json()["ResultCode"] == 0
        assert http.post("/cb/" + "d" * 20 + "/mpesa/stk/callback", json=cb).status_code == 404
    status, parsed = server.state().latest_result(["ws_CO_9"])
    assert status == "FAILED" and parsed["result_code"] == 1032


# --------------------------------------------------------------------------- per-client tokens

READ_TOK, PAY_TOK = "r" * 40, "p" * 40


def _clients(env, value):
    env.delenv("DARAJA_MCP_TOKEN", raising=False)
    env.setenv("DARAJA_MCP_TOKENS", value)
    return remote.load_clients()


def test_tokens_parse_into_named_scoped_clients(env):
    clients = _clients(env, f" n8n:pay:{PAY_TOK} , alice:read:{READ_TOK}")
    assert clients == {f"Bearer {PAY_TOK}".encode(): remote.Client("n8n", "pay"),
                       f"Bearer {READ_TOK}".encode(): remote.Client("alice", "read")}


@pytest.mark.parametrize("value, match", [
    (f"a:read:{'s' * 10}", "32"),
    (f"a:write:{READ_TOK}", "read or pay"),
    (f"a:read:{READ_TOK},a:pay:{PAY_TOK}", "used twice"),
    (f"a:read:{READ_TOK},b:pay:{READ_TOK}", "already used"),
    (f"a:read:{READ_TOK},,b:pay:{PAY_TOK}", "entry 2"),
    (f"bad name:read:{READ_TOK}", "entry 1"),
])
def test_bad_token_entries_stop_startup_without_showing_a_token(env, value, match):
    with pytest.raises(RuntimeError, match=match) as err:
        _clients(env, value)
    assert READ_TOK not in str(err.value) and PAY_TOK not in str(err.value)


def test_both_token_variables_or_neither_stop_startup(env):
    env.setenv("DARAJA_MCP_TOKENS", f"a:read:{READ_TOK}")
    with pytest.raises(RuntimeError, match="not both"):
        remote.load_clients()
    env.delenv("DARAJA_MCP_TOKEN")
    env.delenv("DARAJA_MCP_TOKENS")
    with pytest.raises(RuntimeError, match="DARAJA_MCP_TOKENS"):
        remote.load_clients()


def test_legacy_token_is_default_read_unless_read_only_is_off(env):
    assert remote.load_clients() == {f"Bearer {TOKEN}".encode(): remote.Client("default", "read")}  # unset
    env.setenv("DARAJA_READ_ONLY", "true")
    assert remote.load_clients() == {f"Bearer {TOKEN}".encode(): remote.Client("default", "read")}
    env.setenv("DARAJA_READ_ONLY", "false")
    assert remote.load_clients() == {f"Bearer {TOKEN}".encode(): remote.Client("default", "pay")}


def _rpc(http, token, method, params=None, session=None, id=2):
    headers = {**HEADERS, "authorization": f"Bearer {token}", **({"mcp-session-id": session} if session else {})}
    r = http.post("/mcp", json={"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}},
                  headers=headers)
    assert r.status_code == 200, r.text
    data = [line[5:] for line in r.text.splitlines() if line.startswith("data:")]
    return json.loads(data[-1] if data else r.text), r.headers.get("mcp-session-id")


def _session(http, token):
    _, session = _rpc(http, token, "initialize", INIT["params"], id=1)
    http.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
              headers={**HEADERS, "authorization": f"Bearer {token}", "mcp-session-id": session})
    return session


@pytest.fixture
def paying(env):
    """Two clients, writes allowed, Daraja replaced by a fake that accepts every STK Push."""
    import httpx

    from mpesa_mcp import server
    from mpesa_mcp.client import Config, DarajaClient
    from mpesa_mcp.store import Store

    env.delenv("DARAJA_MCP_TOKEN")
    env.setenv("DARAJA_MCP_TOKENS", f"n8n:pay:{PAY_TOK},alice:read:{READ_TOK},bob:pay:{'b' * 40}")
    env.setenv("DARAJA_READ_ONLY", "false")
    env.setenv("DARAJA_ENV", "simulator")
    env.setattr(server, "_state", Store(":memory:"))
    cfg = Config(env="simulator", consumer_key="k", consumer_secret="s", shortcode="174379", passkey="pk",
                 callback_base_url="http://127.0.0.1:1", callback_token="t" * 20)
    env.setattr(server, "_client", DarajaClient(cfg, httpx.AsyncClient()))
    n = iter(range(100))

    async def fake_post(c, path, body):
        i = next(n)
        return {"ResponseCode": "0", "MerchantRequestID": f"m{i}", "CheckoutRequestID": f"ws_CO_{i}"}

    env.setattr(server, "_post", fake_post)
    return server


def test_read_token_cannot_list_or_call_money_tools(paying):
    push = {"name": "mpesa_stk_push", "arguments": {"phone": "254712345678", "amount": 10,
                                                    "account_reference": "r", "idempotency_key": "k1"}}
    with TestClient(remote.build_app(), base_url="http://127.0.0.1:8000") as http:
        s = _session(http, READ_TOK)
        names = {t["name"] for t in _rpc(http, READ_TOK, "tools/list", session=s)[0]["result"]["tools"]}
        assert "mpesa_list_requests" in names and "mpesa_stk_push" not in names
        called = _rpc(http, READ_TOK, "tools/call", push, session=s)[0]
        assert called.get("error") or called["result"].get("isError")
        assert paying.state().get_request("k1") is None

        s = _session(http, PAY_TOK)
        names = {t["name"] for t in _rpc(http, PAY_TOK, "tools/list", session=s)[0]["result"]["tools"]}
        assert "mpesa_stk_push" in names
        called = _rpc(http, PAY_TOK, "tools/call", push, session=s)[0]
        assert not called["result"].get("isError"), called


def test_each_request_records_its_own_client(paying, caplog):
    def push(key):
        return {"name": "mpesa_stk_push", "arguments": {"phone": "254712345678", "amount": 10,
                                                        "account_reference": "r", "idempotency_key": key}}

    caplog.set_level("INFO", logger="mpesa_mcp")
    bob = "b" * 40
    with TestClient(remote.build_app(), base_url="http://127.0.0.1:8000") as http:
        s = _session(http, PAY_TOK)
        _rpc(http, PAY_TOK, "tools/call", push("from-n8n"), session=s)
        _rpc(http, bob, "tools/call", push("from-bob"), session=s)  # bob reusing n8n's session
    rows = {r["key"]: r["client"] for r in paying.state().list_requests()}
    assert rows == {"from-n8n": "n8n", "from-bob": "bob"}
    assert "client=n8n" in caplog.text and "client=bob" in caplog.text
    assert PAY_TOK not in caplog.text and bob not in caplog.text


def test_pay_tokens_on_a_read_only_server_log_a_warning(env, caplog):
    env.delenv("DARAJA_MCP_TOKEN")
    env.setenv("DARAJA_MCP_TOKENS", f"n8n:pay:{PAY_TOK}")
    remote.build_app()
    assert "DARAJA_READ_ONLY=false" in caplog.text


def test_callback_ip_allowlist(env):
    from mpesa_mcp import server
    from mpesa_mcp.store import Store

    env.setattr(server, "_state", Store(":memory:"))
    env.setenv("DARAJA_CALLBACK_TOKEN", "c" * 20)
    env.setenv("DARAJA_CALLBACK_IPS", "196.201.214.0/24")
    cb = {"Body": {"stkCallback": {"MerchantRequestID": "m1", "CheckoutRequestID": "ws_CO_ip",
                                   "ResultCode": 1032, "ResultDesc": "Cancelled"}}}
    url = "/cb/" + "c" * 20 + "/mpesa/stk/callback"
    with TestClient(remote.build_app(), base_url="http://127.0.0.1:8000") as http:  # peer is "testclient"
        assert http.post(url, json=cb, headers={"x-forwarded-for": "196.201.214.9"}).status_code == 403
        assert server.state().latest_result(["ws_CO_ip"]) is None
    gw = remote.build_app()
    allowed = TestClient(gw, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 5000))
    with allowed as http:
        assert http.post(url, json=cb, headers={"x-forwarded-for": "8.8.8.8, 196.201.214.9"}).status_code == 200
        assert http.post(url, json=cb, headers={"x-forwarded-for": "8.8.8.8"}).status_code == 403
    assert server.state().latest_result(["ws_CO_ip"])[0] == "FAILED"


def test_bad_callback_ips_refuse_to_start(env):
    env.setenv("DARAJA_CALLBACK_IPS", "1.2.3")
    with pytest.raises(RuntimeError, match="DARAJA_CALLBACK_IPS"):
        remote.build_app()


def test_bad_verify_above_refuses_to_start(env):
    env.setenv("DARAJA_VERIFY_ABOVE", "1.5")
    with pytest.raises(RuntimeError, match="DARAJA_VERIFY_ABOVE"):
        remote.build_app()


def test_verify_above_holds_large_stk_callback(env):
    from mpesa_mcp import server
    from mpesa_mcp.store import Store

    env.setattr(server, "_state", Store(":memory:"))
    env.setenv("DARAJA_CALLBACK_TOKEN", "c" * 20)
    env.setenv("DARAJA_VERIFY_ABOVE", "100")
    cb = {"Body": {"stkCallback": {"MerchantRequestID": "m1", "CheckoutRequestID": "ws_CO_v", "ResultCode": 0,
                                   "ResultDesc": "ok", "CallbackMetadata": {"Item": [{"Name": "Amount", "Value": 500}]}}}}
    with TestClient(remote.build_app(), base_url="http://127.0.0.1:8000") as http:
        reply = http.post("/cb/" + "c" * 20 + "/mpesa/stk/callback", json=cb)
    assert reply.status_code == 200 and reply.json()["ResultCode"] == 0
    assert server.state().latest_result(["ws_CO_v"])[0] == "UNKNOWN"  # no request with a stored amount


def test_verify_above_holds_large_c2b_callback(env):
    from mpesa_mcp import server
    from mpesa_mcp.store import Store

    env.setattr(server, "_state", Store(":memory:"))
    env.setenv("DARAJA_CALLBACK_TOKEN", "c" * 20)
    env.setenv("DARAJA_VERIFY_ABOVE", "100")
    with TestClient(remote.build_app(), base_url="http://127.0.0.1:8000") as http:
        reply = http.post("/cb/" + "c" * 20 + "/mpesa/c2b/confirmation", json={"TransID": "RCPR", "TransAmount": "500.00"})
    assert reply.status_code == 200 and reply.json()["ResultCode"] == "0"
    assert server.state().latest_result(["c2b:RCPR"])[0] == "ACCEPTED"
