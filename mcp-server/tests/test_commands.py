import json
import logging
from pathlib import Path

import httpx
import pytest
import respx
from test_server import SANDBOX, STK_ACK, make_client, stk_callback
from typer.testing import CliRunner

from mpesa_mcp import commands, server
from mpesa_mcp.store import Store

runner = CliRunner()


def run(*args):
    return runner.invoke(commands.app, list(args))


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("DARAJA_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(server, "_state", Store(":memory:"))
    monkeypatch.setattr(server, "_client", make_client())
    monkeypatch.setattr(server, "STK_POLL_S", 0.01)
    monkeypatch.setattr(server, "STK_QUERY_AFTER_S", 0.05)
    with respx.mock(base_url=SANDBOX, assert_all_called=False) as mock:
        mock.get("/oauth/v1/generate").respond(200, json={"access_token": "T1", "expires_in": "3599"})
        yield mock


def test_help_groups_commands():
    out = run("--help").output
    for word in ("Setup", "Run", "Payments", "Look up", "init", "dev", "pay", "explain"):
        assert word in out


def test_explain_json():
    res = run("explain", "1032", "--json")
    assert res.exit_code == 0 and json.loads(res.output)["meaning"].startswith("Request cancelled")


def test_pay_stk_no_wait_says_accepted_not_paid(isolated):
    isolated.post("/mpesa/stkpush/v1/processrequest").respond(200, json=STK_ACK)
    res = run("pay", "stk", "0712345678", "10", "--ref", "order-1", "--no-wait")
    assert res.exit_code == 0 and "ACCEPTED" in res.output and "NOT paid yet" in res.output
    isolated.post("/mpesa/stkpushquery/v1/query").respond(
        500, json={"errorCode": "500.001.1001", "errorMessage": "The transaction is being processed"})
    res = run("result", "ws_CO_1", "--json")
    assert res.exit_code == 0, (res.output, res.exception)
    data = json.loads(res.output)
    assert data["status"] == "ACCEPTED"


def test_pay_stk_waits_for_the_callback(isolated):
    isolated.post("/mpesa/stkpush/v1/processrequest").respond(200, json=STK_ACK)
    from mpesa_mcp.receiver import record_callback

    server.state()  # the callback below lands as soon as the push is sent
    original = server._stk_push

    async def push_then_callback(*a, **kw):
        out = await original(*a, **kw)
        record_callback(server.state(), "/mpesa/stk/callback", stk_callback(0))
        return out

    server._stk_push = push_then_callback
    try:
        res = run("pay", "stk", "0712345678", "10", "--json")
    finally:
        server._stk_push = original
    data = json.loads(res.output)
    assert data["status"] == "SUCCESS" and data["receipt"] == "NLJ7RT61SV"


def test_failed_stk_shows_how_to_retry_with_the_same_key(isolated):
    isolated.post("/mpesa/stkpush/v1/processrequest").respond(200, json=STK_ACK)
    isolated.post("/mpesa/stkpushquery/v1/query").respond(
        200, json={"ResponseCode": "0", "ResultCode": "1032", "ResultDesc": "Request cancelled by user",
                   "CheckoutRequestID": "ws_CO_1", "MerchantRequestID": "29115-34620561-1"})
    res = run("pay", "stk", "0712345678", "10", "--key", "order-9")
    assert res.exit_code == 0, (res.output, res.exception)
    assert "FAILED" in res.output and "--key order-9" in res.output


@pytest.mark.parametrize("flag, level", [((), logging.WARNING), (("--verbose",), logging.NOTSET)])
def test_http_request_logs_hidden_unless_verbose(monkeypatch, flag, level):
    monkeypatch.setattr(logging.getLogger("httpx"), "level", logging.NOTSET)
    run(*flag, "explain", "0")
    assert logging.getLogger("httpx").level == level


def test_payout_over_threshold_is_refused_without_a_terminal(isolated, monkeypatch):
    monkeypatch.setenv("DARAJA_APPROVAL_THRESHOLD", "100")
    route = isolated.post("/mpesa/b2c/v3/paymentrequest").respond(200, json={"ResponseCode": "0"})
    res = run("pay", "b2c", "0712345678", "500", "--key", "k1", "--json")
    assert res.exit_code == 1 and "approval" in json.loads(res.output)["error"] and not route.called


def test_payout_over_threshold_asks_in_the_terminal(isolated, monkeypatch):
    monkeypatch.setenv("DARAJA_APPROVAL_THRESHOLD", "100")
    monkeypatch.setattr(commands, "_interactive", lambda: True)
    route = isolated.post("/mpesa/b2c/v3/paymentrequest").respond(200, json={"ResponseCode": "0"})
    res = runner.invoke(commands.app, ["pay", "b2c", "0712345678", "500", "--key", "k1"], input="n\n")
    assert res.exit_code == 1 and "not approved" in res.output and not route.called


def test_skills_install_from_a_local_folder(tmp_path):
    src = tmp_path / "skills"
    (src / "daraja-x" / "scripts").mkdir(parents=True)
    (src / "daraja-x" / "SKILL.md").write_text("---\nname: daraja-x\n---\n")
    (src / "not-a-skill").mkdir()
    target = tmp_path / "home-claude"
    commands.SKILL_DIRS["test"] = (target, target)
    try:
        res = run("skills", "install", "-a", "test", "--source", str(src), "--json")
    finally:
        del commands.SKILL_DIRS["test"]
    assert json.loads(res.output)["skills"] == ["daraja-x"]
    assert (target / "daraja-x" / "SKILL.md").exists() and not (target / "not-a-skill").exists()


SKILLS_SRC = Path(__file__).resolve().parents[2] / "skills"


def test_skills_export_tutor_zip(tmp_path):
    import zipfile

    res = run("skills", "export", "daraja-tutor", "--zip", "--out", str(tmp_path), "--source", str(SKILLS_SRC), "--json")
    assert res.exit_code == 0, res.output
    names = zipfile.ZipFile(json.loads(res.output)["path"]).namelist()
    assert {"daraja-tutor/SKILL.md", "daraja-tutor/lessons.md", "daraja-tutor/responses.md"} <= set(names)
    assert all(n.startswith("daraja-tutor") for n in names)


def test_skills_export_unknown_skill(tmp_path):
    res = run("skills", "export", "nope", "--out", str(tmp_path), "--source", str(SKILLS_SRC))
    assert res.exit_code != 0 and "daraja-tutor" in res.output


def test_skills_install_antigravity(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "skills"
    (src / "daraja-x").mkdir(parents=True)
    (src / "daraja-x" / "SKILL.md").write_text("---\nname: daraja-x\n---\n")
    res = run("skills", "install", "-a", "antigravity", "--project", "--source", str(src))
    assert res.exit_code == 0, res.output
    assert (tmp_path / ".agents" / "skills" / "daraja-x" / "SKILL.md").exists()
    assert commands.SKILL_DIRS["antigravity"][0] == Path.home() / ".gemini" / "config" / "skills"


def test_up_writes_private_env_and_compose(tmp_path):
    res = run("up", "--dir", str(tmp_path / "srv"), "--domain", "pay.example.com", "--no-start")
    assert res.exit_code == 0, res.output
    env = (tmp_path / "srv" / ".env").read_text()
    compose = (tmp_path / "srv" / "docker-compose.yml").read_text()
    assert "DARAJA_MCP_TOKEN=" in env and 'DARAJA_CALLBACK_BASE_URL="https://pay.example.com"' in env
    assert "mpesa serve --http" in compose and "pay.example.com" in compose
    assert (tmp_path / "srv" / ".env").stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("prefix,first", [
    ("/home/u/.local/share/uv/tools/mpesa-daraja", ["uv", "tool", "upgrade"]),
    ("/home/u/.local/share/pipx/venvs/mpesa-daraja", ["pipx", "upgrade"]),
])
def test_upgrade_matches_the_install_method(prefix, first):
    assert commands.upgrade_command(Path(prefix))[:len(first)] == first


def test_legacy_entry_point_maps_setup_to_init(monkeypatch):
    from mpesa_mcp import cli

    called = []
    monkeypatch.setattr(cli, "setup", lambda register=True: called.append(register) or 0)
    with pytest.raises(SystemExit) as exit_:
        cli.main(["setup", "--no-register"])
    assert exit_.value.code == 0 and called == [False]


def test_no_command_without_a_terminal_prints_help():
    res = runner.invoke(commands.app, [])
    assert res.exit_code == 0
    assert "Usage" in res.output and "init" in res.output


def test_launcher_puts_setup_first_until_keys_are_saved():
    from mpesa_mcp import launcher

    assert launcher.menu(configured=False)[0][0] == "init"
    assert launcher.menu(configured=True)[0][0] == "status"


def test_launcher_status_line_never_shows_secrets(monkeypatch):
    from mpesa_mcp import launcher

    monkeypatch.setenv("DARAJA_CONSUMER_KEY", "supersecretkey123")
    monkeypatch.setenv("DARAJA_CONSUMER_SECRET", "supersecretvalue456")
    monkeypatch.setenv("DARAJA_APPROVAL_THRESHOLD", "1000")
    line = launcher.status_line().plain
    assert "keys ✓" in line and "approval" in line
    assert "supersecret" not in line


def test_stk_screen_marks_accepted_as_not_paid_and_shows_the_receipt():
    from types import SimpleNamespace

    from rich.console import Console

    def show(*args, **kw):
        c = Console(width=100, record=True)
        c.print(commands._stk_screen(*args, phone="254708374149", amount=10, **kw))
        return c.export_text()

    waiting = show(2, 12)
    assert "accepted is not paid" in waiting and "12s of up to" in waiting
    paid = SimpleNamespace(status="SUCCESS", receipt="NLJ7RT61SV", explanation=None)
    assert "NLJ7RT61SV" in show(3, 30, paid) and "Paid / completed" in show(3, 30, paid)
    rejected = SimpleNamespace(status="FAILED", receipt=None, explanation="Invalid phone")
    text = show(1, 1, rejected)
    assert "Invalid phone" in text and "accepted is not paid" not in text


def test_dev_screen_waits_then_counts_callbacks():
    from rich.console import Console

    def show(events):
        c = Console(width=120, record=True)
        c.print(commands._dev_screen(("https://x.trycloudflare.com", 8787, True), events))
        return c.export_text()

    empty = show([])
    assert "Waiting for callbacks" in empty and "restart your agent" in empty
    paid = {"kind": "stk", "amount": 10, "receipt": "NLJ7RT61SV"}
    text = show([("10:00:00", "SUCCESS", "ws_CO_1", paid), ("10:00:05", "FAILED", "ws_CO_2", {"kind": "stk"})])
    assert "1 success" in text and "1 failed" in text and "NLJ7RT61SV" in text and "Latest · ws_CO_2" in text


def test_dev_screen_shows_the_url_a_log_and_the_latest_callback():
    from rich.console import Console

    c = Console(width=120, record=True)
    c.print(commands._dev_screen(("https://x.trycloudflare.com", 8787, True), []))
    empty = c.export_text()
    assert "x.trycloudflare.com" in empty and "Waiting for callbacks" in empty and "restart your agent" in empty
    events = [("10:00:00", "SUCCESS", "ws_CO_1", {"kind": "stk", "receipt": "NLJ7RT61SV"}),
              ("10:00:05", "FAILED", "ws_CO_2", {"kind": "stk", "explanation": "Cancelled by user"})]
    c.print(commands._dev_screen(("https://x.trycloudflare.com", 8787, False), events))
    text = c.export_text()
    assert "1 success" in text and "1 failed" in text and "Latest · ws_CO_2" in text


def test_setup_rail_marks_done_current_and_next():
    from rich.console import Console

    c = Console(width=120, record=True)
    c.print(commands.setup_rail(2))
    assert c.export_text().strip() == "● Keys ── ● Check ── ● Save ── ○ Agents ── ○ Done"


def test_stk_screen_does_not_tick_the_pin_step_when_the_outcome_is_unknown():
    from types import SimpleNamespace

    from rich.console import Console

    c = Console(width=100, record=True)
    unknown = SimpleNamespace(status="UNKNOWN", receipt=None, explanation=None)
    c.print(commands._stk_screen(3, 90, unknown, phone="254708374149", amount=1))
    pin_line = next(line for line in c.export_text().splitlines() if "Customer enters PIN" in line)
    assert "✓" not in pin_line and "no answer in time" in pin_line


def test_history_table_json_csv_and_masking():
    from test_server import seed_paid_stk

    seed_paid_stk()
    server.state().save_request("=cmd", "b2c", "FAILED", {}, [])
    table = run("history")
    assert table.exit_code == 0 and "k1" in table.output and "2547****4149" in table.output
    data = json.loads(run("history", "--json", "--status", "success").output)
    assert [r["key"] for r in data] == ["k1"] and data[0]["created_at"].endswith("+03:00")
    lines = run("history", "--csv").output.splitlines()
    assert lines[0] == "key,kind,status,created_at,updated_at,phone,amount,receipt,result_code,client"
    assert lines[1].startswith("'=cmd,b2c,FAILED") and "2547****4149,5,QK1,0" in lines[2]
    assert "254708374149" in run("history", "--csv", "--full").output


def test_history_empty_and_errors():
    assert "No requests yet" in run("history").output
    assert run("history", "--csv").output.strip() == ",".join(commands.HISTORY_CSV)
    assert run("history", "--since", "someday").exit_code == 1
    assert run("history", "--json", "--csv").exit_code == 1


def test_help_lists_check():
    assert "check" in run("--help").output


def test_check_routes_receipt_ocid_and_key(isolated):
    assert commands.check_target("NLJ7RT61SV") == {"transaction_id": "NLJ7RT61SV"}
    assert commands.check_target("AG_20240101_abc") == {"original_conversation_id": "AG_20240101_abc"}
    server.state().save_request("refund-9", "b2c", "ACCEPTED", {"_ids": {"originator_conversation_id": "oc-9"}},
                                ["oc-9"])
    assert commands.check_target("refund-9") == {"original_conversation_id": "oc-9"}


def test_check_wait_json(isolated, monkeypatch):
    monkeypatch.setattr(server, "WAIT_POLL_S", 0.01)
    monkeypatch.setattr(server, "STK_WAIT_MAX_S", 0.15)
    route = isolated.post("/mpesa/transactionstatus/v1/query").respond(
        200, json={"ConversationID": "AG_S", "OriginatorConversationID": "oc-s", "ResponseCode": "0"})
    res = run("check", "NLJ7RT61SV", "--wait", "--json")
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["status"] == "UNKNOWN"
    assert json.loads(route.calls.last.request.content)["TransactionID"] == "NLJ7RT61SV"


def test_balance_wait_without_receiver_fails(isolated, monkeypatch):
    c = make_client()
    c.config.callback_base_url = None
    monkeypatch.setattr(server, "_client", c)
    route = isolated.post("/mpesa/accountbalance/v1/query").respond(200, json={"ResponseCode": "0"})
    res = run("balance", "--wait")
    assert res.exit_code != 0 and "DARAJA_CALLBACK_BASE_URL" in res.output and not route.called


def test_history_survives_rich_markup_and_guards_csv():
    server.state().save_request("order [/b]", "b2c", "FAILED", {}, [])
    server.state().save_request("\tcmd", "b2c", "FAILED", {}, [])
    table = run("history")
    assert table.exit_code == 0 and "order [/b]" in table.output
    assert run("history", "--since", "[/x]").exit_code == 1
    assert "'\tcmd" in run("history", "--csv").output


def test_check_failed_key_resolves_its_ocid(isolated):
    isolated.post("/mpesa/b2c/v3/paymentrequest").respond(400, json={"errorCode": "400.002.02", "errorMessage": "bad"})
    import asyncio

    from mpesa_mcp.client import DarajaError
    with pytest.raises(DarajaError):
        asyncio.run(server.b2c_payment("254712345678", 100, "x", idempotency_key="refund-42"))
    rec = server.state().get_request("refund-42")
    assert rec.status == "FAILED"
    ocid = rec.response["_ids"]["originator_conversation_id"]
    assert commands.check_target("refund-42") == {"original_conversation_id": ocid}


@pytest.mark.parametrize(("host", "url", "warns"), [("127.0.0.1", "http://127.0.0.1:", False),
                                                     ("0.0.0.0", "http://127.0.0.1:", True)])
def test_mock_hint_is_usable_and_warns_off_loopback(host, url, warns, monkeypatch):
    from mpesa_mcp import simulator
    monkeypatch.setattr(simulator.Simulator, "serve_forever", lambda self: self._httpd.server_close())
    res = run("mock", "--host", host, "--port", "0")
    assert res.exit_code == 0 and f"DARAJA_SIMULATOR_URL={url}" in res.output.replace("\n", "")
    assert ("Warning" in res.output) == warns


def test_spend_table_json_csv(monkeypatch):
    from mpesa_mcp import server

    monkeypatch.setenv("DARAJA_DAILY_BUDGET", "1000")
    assert "No payouts yet" in run("spend").output
    server.state().reserve("a", "b2c", 300)
    server.state().reserve("b", "b2b", 200)
    res = run("spend")
    assert res.exit_code == 0 and "500" in res.output and "KES 500 of 1,000 spent, KES 500 left" in res.output
    assert json.loads(run("spend", "--json").output)["budgets"]["daily"]["remaining"] == 500
    lines = run("spend", "--csv").output.splitlines()
    assert lines[0] == "date,amount,fee,count,unknown_fee_count" and lines[1].endswith(",500,0,2,2")
    assert run("spend", "--since", "nope").exit_code != 0


def test_history_approvals():
    assert "No approval decisions" in run("history", "--approvals").output
    server.state().add_approval("k [/b]", "over-budget", "Payout: KES 5,000 to 254712345678", "n8n")
    server.state().add_approval("=cmd", "refused", "=SUM(A1)")
    table = run("history", "--approvals")
    assert table.exit_code == 0 and "k [/b]" in table.output and "2547****5678" in table.output
    rows = json.loads(run("history", "--approvals", "--json", "--full").output)
    assert [r["decision"] for r in rows] == ["refused", "over-budget"] and "254712345678" in rows[1]["summary"]
    csv_out = run("history", "--approvals", "--csv").output
    assert csv_out.startswith("id,created_at,key,client,decision,summary") and "'=SUM(A1)" in csv_out
    assert run("history", "--approvals", "--status", "FAILED").exit_code == 1


def test_reconcile_table_json_csv(isolated):
    route = isolated.post("/pulltransactions/v1/query")
    route.mock(side_effect=lambda req: httpx.Response(200, json={"ResponseCode": "1000", "Response": [[]]}))
    res = run("reconcile", "--since", "today")
    assert res.exit_code == 0 and "No mismatches." in res.output and "Nothing was changed" in res.output
    page = [[{"transactionId": "RKA1", "amount": "100.00", "msisdn": 254708374149}]]
    server.state().add_result(["x"], "SUCCESS", {"kind": "c2b", "transaction_id": "RKA9", "amount": 7})

    def pages(req):
        first = json.loads(req.content)["OffSetValue"] == "0"
        return httpx.Response(200, json={"ResponseCode": "1000", "Response": page if first else [[]]})
    route.mock(side_effect=pages)
    res = run("reconcile", "--since", "today")
    assert res.exit_code == 0 and "RKA1" in res.output and "RKA9" in res.output and "unconfirmed" in res.output
    out = json.loads(run("reconcile", "--since", "today", "--json").output)
    assert out["missing"][0]["phone"] == "2547****4149"
    assert json.loads(run("reconcile", "--since", "today", "--json", "--full").output)["missing"][0]["phone"] == 254708374149
    lines = run("reconcile", "--since", "today", "--csv").output.splitlines()
    assert lines[0] == "list,receipt,pull_amount,recorded_amount,time,check"
    assert lines[1].startswith("missing,RKA1,100") and lines[2] == "unconfirmed,RKA9,,7,,mpesa check RKA9"
    assert run("reconcile", "--since", "today", "--json", "--csv").exit_code != 0
    assert run("reconcile").exit_code != 0
    assert run("reconcile", "--since", "nope").exit_code != 0


def test_unreachable_daraja_is_an_error_message_not_a_traceback(isolated):
    isolated.get("/oauth/v1/generate").mock(side_effect=httpx.ConnectError("All connection attempts failed"))
    push = isolated.post("/mpesa/stkpush/v1/processrequest").respond(200, json=STK_ACK)
    res = run("pay", "stk", "0712345678", "10", "--key", "order-1", "--json")
    assert res.exit_code == 1 and isinstance(res.exception, SystemExit)
    message = json.loads(res.output)["error"]
    assert "Could not reach" in message and "was not sent" in message
    assert push.call_count == 0 and server.state().get_request("order-1").status == "FAILED"


def test_unreachable_simulator_suggests_mpesa_mock(isolated, monkeypatch):
    isolated.get("/oauth/v1/generate").mock(side_effect=httpx.ConnectError("down"))
    monkeypatch.setattr(server.client().config, "env", "simulator")
    res = run("pay", "stk", "0712345678", "10", "--json")
    assert res.exit_code == 1 and "mpesa mock" in json.loads(res.output)["error"]


def test_refused_payment_connection_is_reported_as_not_sent(isolated):
    push = isolated.post("/mpesa/stkpush/v1/processrequest").mock(side_effect=httpx.ConnectError("refused"))
    res = run("pay", "stk", "0712345678", "10", "--key", "order-2", "--json")
    assert res.exit_code == 1 and "was not sent" in json.loads(res.output)["error"]
    assert push.call_count == 1 and server.state().get_request("order-2").status == "FAILED"


def test_lost_payment_connection_names_the_url_and_stays_unknown(isolated):
    isolated.post("/mpesa/stkpush/v1/processrequest").mock(side_effect=httpx.ReadTimeout(""))
    res = run("pay", "stk", "0712345678", "10", "--key", "order-3", "--json")
    message = json.loads(res.output)["error"]
    assert res.exit_code == 1 and "https://sandbox.safaricom.co.ke" in message and "ReadTimeout" in message
    assert "outcome UNKNOWN" in message and "query before retrying" in message and "not sent" not in message
    assert server.state().get_request("order-3").status == "UNKNOWN"


@pytest.mark.parametrize("status", [429, 500, 503])
def test_busy_daraja_while_waiting_keeps_waiting(isolated, monkeypatch, status):
    monkeypatch.setattr(server, "STK_QUERY_EVERY_S", 0.02)
    push = isolated.post("/mpesa/stkpush/v1/processrequest").respond(200, json=STK_ACK)
    paid = httpx.Response(200, json={"ResponseCode": "0", "ResultCode": "0", "ResultDesc": "ok"})
    busy = httpx.Response(status, json={"errorCode": "500.003.02", "errorMessage": "System is busy"})
    query = isolated.post("/mpesa/stkpushquery/v1/query").mock(side_effect=[busy, paid])
    res = run("pay", "stk", "0712345678", "10", "--json")
    assert res.exit_code == 0, (res.output, res.exception)
    assert json.loads(res.output)["status"] == "SUCCESS" and push.call_count == 1 and query.call_count == 2


def test_rejected_query_still_ends_the_wait(isolated):
    isolated.post("/mpesa/stkpush/v1/processrequest").respond(200, json=STK_ACK)
    query = isolated.post("/mpesa/stkpushquery/v1/query").respond(400, json={"errorCode": "400.002.02"})
    res = run("pay", "stk", "0712345678", "10", "--json")
    assert res.exit_code == 1 and "400.002.02" in json.loads(res.output)["error"] and query.call_count == 1


@pytest.mark.parametrize("failing", ["query", "token"])
def test_network_error_while_waiting_keeps_waiting(isolated, monkeypatch, failing):
    monkeypatch.setattr(server, "STK_QUERY_EVERY_S", 0.02)
    down, token = httpx.ConnectError("down"), httpx.Response(200, json={"access_token": "T1", "expires_in": "0"})
    push = isolated.post("/mpesa/stkpush/v1/processrequest").respond(200, json=STK_ACK)
    paid = httpx.Response(200, json={"ResponseCode": "0", "ResultCode": "0", "ResultDesc": "ok"})
    query = isolated.post("/mpesa/stkpushquery/v1/query")
    if failing == "query":
        query.mock(side_effect=[down, paid])
    else:
        isolated.get("/oauth/v1/generate").mock(side_effect=[token, down, token])
        query.mock(return_value=paid)
    res = run("pay", "stk", "0712345678", "10", "--json")
    assert res.exit_code == 0, (res.output, res.exception)
    assert json.loads(res.output)["status"] == "SUCCESS" and push.call_count == 1


def test_key_check_does_not_blame_the_keys_when_offline(isolated):
    from mpesa_mcp import cli

    isolated.get("/oauth/v1/generate").mock(side_effect=httpx.ConnectError("down"))
    ok, message = cli.check_keys("sandbox", "k", "s")
    assert not ok and "Could not reach https://sandbox.safaricom.co.ke" in message and "rejected" not in message


def test_key_check_simulator_errors_are_specific(isolated, monkeypatch):
    from mpesa_mcp import cli

    monkeypatch.setenv("DARAJA_SIMULATOR_URL", "http://127.0.0.1:1")
    isolated.route(host="127.0.0.1").mock(side_effect=httpx.ConnectError("down"))
    ok, message = cli.check_keys("simulator", "k", "s")
    assert not ok and "http://127.0.0.1:1" in message and "mpesa mock" in message
    monkeypatch.setenv("DARAJA_SIMULATOR_URL", "http://127.0.0.1:abc")
    ok, message = cli.check_keys("simulator", "k", "s")
    assert not ok and "DARAJA_SIMULATOR_URL must be" in message and "rejected" not in message
