"""One send per idempotency key: the SENDING reservation, crashes, and gateway errors.

The rules come from shared/fixtures/idempotency.json; the Node library runs the same cases.
"""

import asyncio
import json
import os
import stat
import sys
import threading
from pathlib import Path

import httpx
import pytest
from test_server import B2C_ACK, daraja, fresh_state  # noqa: F401  (fixtures)

from mpesa_mcp import server
from mpesa_mcp.client import DarajaError
from mpesa_mcp.receiver import record_callback
from mpesa_mcp.store import SENDING, Store

FIXTURE = json.loads((Path(__file__).resolve().parents[2] / "shared" / "fixtures" / "idempotency.json").read_text())
B2C = "/mpesa/b2c/v3/paymentrequest"


def seed(st: Store, key: str, status: str | None) -> None:
    if status is not None:
        st.reserve(key, "b2c")
        if status != SENDING:
            st.save_request(key, "b2c", status, {}, [])


@pytest.mark.parametrize("case", FIXTURE["reserve"], ids=lambda c: c["name"])
def test_reserve_fixture(case):
    st = Store(":memory:")
    seed(st, "k", case["existing"])
    existing = st.reserve("k", "b2c")
    assert (existing is None) == case["sends"]
    assert st.get_request("k").status == case["stored"]


@pytest.mark.parametrize("case", FIXTURE["reserve"], ids=lambda c: c["name"])
async def test_send_once_fixture(case, daraja):  # noqa: F811
    route = daraja.post(B2C).respond(200, json=B2C_ACK)
    seed(server.state(), "k", case["existing"])
    out = await server.b2c_payment("254712345678", 100, "Refund", idempotency_key="k")
    assert route.called == case["sends"]
    if not case["sends"]:
        assert out.duplicate and out.status == case["reported"]
        if case["reported"] == "UNKNOWN":
            assert "Do not resend" in out.message


@pytest.mark.parametrize("case", FIXTURE["http_errors"], ids=lambda c: c["name"])
async def test_http_errors_fixture(case, daraja):  # noqa: F811
    kw = {"json": case["body"]} if isinstance(case["body"], dict) else {"text": case["body"]}
    daraja.post(B2C).respond(case["status"], **kw)
    with pytest.raises(Exception) as err:
        await server.b2c_payment("254712345678", 100, "Refund", idempotency_key="k")
    assert server.state().get_request("k").status == case["stored"]
    if case["stored"] == "UNKNOWN":
        assert "outcome UNKNOWN" in str(err.value) and "query before retrying" in str(err.value)


def test_reserve_is_atomic_across_threads(tmp_path):
    st = Store(tmp_path / "s.db")
    results, barrier = [], threading.Barrier(8)

    def claim():
        barrier.wait()
        results.append(st.reserve("k", "b2c"))

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(r is None for r in results) == 1


def test_reserve_is_atomic_across_connections(tmp_path):
    a, b = Store(tmp_path / "s.db"), Store(tmp_path / "s.db")
    assert a.reserve("k", "b2c") is None
    assert b.reserve("k", "b2c").status == SENDING


def test_attempts_count_reservations():
    st = Store(":memory:")
    st.reserve("k", "b2c")
    st.save_request("k", "b2c", "FAILED", {}, [])
    st.reserve("k", "b2c")
    st.save_request("k", "b2c", "ACCEPTED", {}, [])
    assert st.get_request("k").attempts == 2


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_new_database_file_is_owner_only(tmp_path):
    Store(tmp_path / "new.db")
    assert stat.S_IMODE(os.stat(tmp_path / "new.db").st_mode) == 0o600


async def test_concurrent_calls_send_once(daraja):  # noqa: F811
    route = daraja.post(B2C).respond(200, json=B2C_ACK)
    outs = await asyncio.gather(*[
        server.b2c_payment("254712345678", 100, "Refund", idempotency_key="race") for _ in range(2)])
    assert route.call_count == 1
    assert sorted(o.duplicate for o in outs) == [False, True]


async def test_crash_between_send_and_save_never_resends(daraja, tmp_path, monkeypatch):  # noqa: F811
    route = daraja.post(B2C).respond(200, json=B2C_ACK)
    Store(tmp_path / "s.db").reserve("crash", "b2c")  # sent, then the process died before saving
    monkeypatch.setattr(server, "_state", Store(tmp_path / "s.db"))  # restart
    out = await server.b2c_payment("254712345678", 100, "Refund", idempotency_key="crash")
    assert route.call_count == 0 and out.duplicate and out.status == "UNKNOWN"
    assert (await server.get_result("crash")).status == "UNKNOWN"


async def test_guard_treats_sending_as_already_sent(daraja, monkeypatch):  # noqa: F811
    monkeypatch.setenv("DARAJA_APPROVAL_THRESHOLD", "10")
    server.state().reserve("big", "b2c")
    out = await server.b2c_payment("254712345678", 100, "Refund", idempotency_key="big")
    assert out.duplicate and out.status == "UNKNOWN"  # no approval asked, nothing sent


def test_callback_settles_a_sending_request():
    st = Store(":memory:")
    st.reserve("k", "b2c")
    st.save_request("k", "b2c", SENDING, {}, ["AG_1"])
    record_callback(st, "/mpesa/b2c/result",
                    {"Result": {"ResultCode": 0, "ResultDesc": "ok", "ConversationID": "AG_1"}})
    assert st.get_request("k").status == "SUCCESS"


async def test_unexpected_error_after_reserve_is_unknown(daraja, monkeypatch):  # noqa: F811
    async def boom(*a, **k):
        raise ValueError("bug")
    monkeypatch.setattr(server, "_post", boom)
    with pytest.raises(ValueError):
        await server.b2c_payment("254712345678", 100, "Refund", idempotency_key="bug")
    assert server.state().get_request("bug").status == "UNKNOWN"


@pytest.mark.parametrize("case", FIXTURE["before_send"], ids=lambda c: c["name"])
async def test_failure_before_send_releases_the_key(case, daraja, monkeypatch):  # noqa: F811
    route = daraja.post(B2C).respond(200, json=B2C_ACK)
    kw = {}
    if case["setup"] == "invalid_command":
        kw["command"] = "NotACommand"
    elif case["setup"] == "connect_refused":
        route.mock(side_effect=httpx.ConnectError("refused"))
    else:
        async def no_token(force=False):
            if case["setup"] == "token_503":
                raise DarajaError(503, {})
            raise httpx.ConnectError("down")
        monkeypatch.setattr(server.client(), "token", no_token)
    with pytest.raises((ValueError, DarajaError, httpx.HTTPError)):
        await server.b2c_payment("254712345678", 100, "Refund", idempotency_key="k", **kw)
    assert route.call_count == (case["setup"] == "connect_refused")  # one refused attempt, never a second
    assert server.state().get_request("k").status == case["stored"]
    assert server.state().reserve("k", "b2c") is None  # the key can be sent again


@pytest.mark.parametrize("case", FIXTURE["callback_first"], ids=lambda c: c["name"])
def test_callback_before_reply_keeps_its_result(case):
    st = Store(":memory:")
    st.reserve("k", "b2c")
    if case["callback"]:
        st.add_result(["AG_1"], case["callback"], {"kind": "b2c"})
    st.save_request("k", "b2c", case["reply"], {}, ["AG_1"])
    assert st.get_request("k").status == case["stored"]
    st.save_request("k", "b2c", case["reply"], {}, ["AG_1"])  # a second save never undoes it
    assert st.get_request("k").status == case["stored"]


async def test_token_failure_after_401_is_failed_and_sent_once(daraja, monkeypatch):  # noqa: F811
    route = daraja.post(B2C).respond(401, json={})
    calls = []

    async def token(force=False):
        calls.append(force)
        if force:
            raise DarajaError(503, {})
        return "t"
    monkeypatch.setattr(server.client(), "token", token)
    with pytest.raises(DarajaError):
        await server.b2c_payment("254712345678", 100, "Refund", idempotency_key="k401")
    assert route.call_count == 1 and calls == [False, True]
    assert server.state().get_request("k401").status == "FAILED"


@pytest.mark.parametrize("error", [httpx.UnsupportedProtocol("no"), httpx.InvalidURL("bad")])
async def test_url_refused_before_connect_is_failed(error, daraja):  # noqa: F811
    async def send():
        raise error
    with pytest.raises(type(error)):
        await server._send_once("b2c", "kurl", send)
    assert server.state().get_request("kurl").status == "FAILED"
    assert server.state().reserve("kurl", "b2c") is None


def _failed_then_resent(st: Store) -> None:
    """Attempt 1 (OCID A) FAILED by callback; attempt 2 (OCID B) re-armed and ACCEPTED."""
    assert st.reserve("k", "b2c") is None
    st.save_request("k", "b2c", "ACCEPTED", {"_ids": {"originator_conversation_id": "A"}}, ["A"])
    st.add_result(["A"], "FAILED", {"success": False, "result_code": "2001"})
    assert st.reserve("k", "b2c") is None
    st.save_request("k", "b2c", "ACCEPTED", {"_ids": {"originator_conversation_id": "B"}}, ["B"])


def test_resend_unlinks_the_earlier_attempt():
    st = Store(":memory:")
    _failed_then_resent(st)
    rec = st.get_request("k")
    assert rec.status == "ACCEPTED" and rec.ids == ["B"] and st.get_request("A") is None
    st.add_result(["A"], "FAILED", {"success": False, "result_code": "2001"})  # late duplicate for attempt 1
    assert st.get_request("k").status == "ACCEPTED" and st.reserve("k", "b2c") is not None


async def test_wait_timeout_on_resent_key_stays_unknown(monkeypatch):
    st = Store(":memory:")
    monkeypatch.setattr(server, "state", lambda: st)
    monkeypatch.setattr(server, "STK_WAIT_MAX_S", 0.05)
    monkeypatch.setattr(server, "WAIT_POLL_S", 0.01)
    assert st.reserve("k", "b2c") is None
    st.save_request("k", "b2c", "ACCEPTED", {"_ids": {"originator_conversation_id": "A"}}, ["A"])
    st.add_result(["A"], "FAILED", {"success": False, "result_code": "2001"})

    async def send():
        return {"ResponseCode": "0", "OriginatorConversationID": "B", "ConversationID": "CB"}
    sent = await server._send_once("b2c", "k", send, {"originator_conversation_id": "B"})
    dup = server._record_outcome(st.get_request("k"), duplicate=True)
    assert sent.status == dup.status == "ACCEPTED" and dup.result_code is None  # F-28: no stale 2001
    out = await server._wait_for(sent, timeout_s=10, query_status=False)
    assert out.status == "UNKNOWN" and st.get_request("k").status == "UNKNOWN"
    assert st.reserve("k", "b2c") is not None  # no third send
