"""`mpesa learn check`: each exercise has a passing and a failing reference receiver."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from typer.testing import CliRunner

from mpesa_mcp import commands, exercises
from mpesa_mcp.simulator import Simulator


def make_receiver(broken: str = "", sim_url: str = ""):
    """A learner's receiver. `broken` names the rule it breaks: paid, dup, unknown, resend, reject."""
    records: dict[str, dict] = {}

    class H(BaseHTTPRequestHandler):
        def _send(self, code, body=None):
            data = json.dumps(body).encode() if body is not None else b""
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            rec = records.get(self.path.rsplit("/", 1)[1])
            self._send(200, rec) if rec else self._send(404)

        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/stk":
                cb = body["Body"]["stkCallback"]
                rid = cb["CheckoutRequestID"]
                status = "SUCCESS" if cb["ResultCode"] == 0 or broken == "paid" else "FAILED"
                rec = records.setdefault(rid, {"status": status, "count": 0})
                if broken == "dup" or rec["count"] == 0:
                    rec["count"] += 1
            elif self.path == "/b2c/timeout":
                rid = body["Result"]["OriginatorConversationID"]
                records[rid] = {"status": "FAILED" if broken == "unknown" else "UNKNOWN", "count": 1}
                if broken == "resend":
                    httpx.post(sim_url + "/mpesa/b2c/v3/paymentrequest", json={})
            elif self.path == "/c2b/validation":
                known = body["BillRefNumber"] == "INV-1"
                code = "0" if known or broken == "reject" else "C2B00012"
                return self._send(200, {"ResultCode": code, "ResultDesc": "ok"})
            self._send(200, {"ResultCode": 0, "ResultDesc": "Accepted"})

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


@pytest.fixture
def sim():
    s = Simulator(port=0).start()
    yield s
    s.stop()


@pytest.mark.parametrize(("lesson", "broken", "hint"), [
    ("C1", "paid", exercises.HINT_PAID),
    ("K3", "dup", exercises.HINT_DUP),
    ("P2", "unknown", exercises.HINT_UNKNOWN),
    ("P2", "resend", exercises.HINT_RESEND),
    ("C3", "reject", exercises.HINT_REJECT),
])
def test_pass_and_fail(sim, lesson, broken, hint):
    good, good_url = make_receiver()
    bad, bad_url = make_receiver(broken, sim.url)
    try:
        ok = exercises.run_check(lesson, good_url, wait=0.3, **({"sim": sim} if lesson == "P2" else {}))
        assert ok and all(r.passed for r in ok)
        res = exercises.run_check(lesson.lower(), bad_url, wait=0.3, **({"sim": sim} if lesson == "P2" else {}))
        failed = [r for r in res if not r.passed]
        assert [r.hint for r in failed] == [hint]
    finally:
        good.shutdown()
        bad.shutdown()


def test_malformed_records_endpoint():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"state": "paid"}')

        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        res = exercises.run_check("C1", f"http://127.0.0.1:{srv.server_address[1]}")
        assert res[0].hint == "records endpoint must return {status, count}" and not res[0].passed
    finally:
        srv.shutdown()


@pytest.mark.parametrize("url", ["https://localhost:3000", "http://example.com", "http://10.0.0.5:3000"])
def test_only_localhost(url):
    with pytest.raises(ValueError):
        exercises.run_check("C1", url)


runner = CliRunner()


def test_cli_pass_and_fail():
    good, good_url = make_receiver()
    bad, bad_url = make_receiver("paid")
    try:
        r = runner.invoke(commands.app, ["learn", "check", "c1", "--url", good_url])
        assert r.exit_code == 0 and "✓" in r.output
        r = runner.invoke(commands.app, ["learn", "check", "C1", "--url", bad_url])
        assert r.exit_code == 1 and exercises.HINT_PAID in r.output
    finally:
        good.shutdown()
        bad.shutdown()


@pytest.mark.parametrize("args", [
    ["X9", "--url", "http://localhost:1"],
    ["C1", "--url", "http://example.com"],
    ["C1", "--url", "http://127.0.0.1:1"],  # nothing listening
])
def test_cli_errors(args):
    assert runner.invoke(commands.app, ["learn", "check", *args]).exit_code == 2
