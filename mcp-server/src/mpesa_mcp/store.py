"""SQLite store for sent requests (idempotency) and received callbacks (results).

One database file per server instance. The callback receiver thread and the
MCP event loop both use it, so every operation takes a lock.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Request lifecycle. reserve() writes SENDING before anything leaves the process; the reply
# then moves it to ACCEPTED, FAILED or UNKNOWN. Only FAILED may be re-sent under the same
# idempotency key: ACCEPTED, UNKNOWN and SENDING (a crash between send and save) might still
# complete, SUCCESS already did. Callers never see SENDING: it reads as UNKNOWN.
ACCEPTED, SUCCESS, FAILED, UNKNOWN, SENDING = "ACCEPTED", "SUCCESS", "FAILED", "UNKNOWN", "SENDING"
OPEN_STATUSES = (ACCEPTED, UNKNOWN, SENDING)
# Money leaving the business that counts toward DARAJA_DAILY_BUDGET / DARAJA_MONTHLY_BUDGET.
# Reversals, collections (STK, C2B, Ratiba, B2B Express) and Bill Manager never count.
BUDGET_KINDS = ("b2c", "b2b", "tax")
SPENDING = (SENDING, ACCEPTED, UNKNOWN, SUCCESS)  # FAILED releases its amount
EAT = timezone(timedelta(hours=3), "EAT")
# Added after the first release; older databases gain them on open.
# Payout guard decisions in the append-only approval log. over-budget: a human approved going over a budget.
DECISIONS = ("refused", "approved", "auto-approved", "over-budget")
_LEDGER_COLUMNS = (("amount", "INTEGER"), ("recipient", "TEXT"), ("fee", "INTEGER"), ("client", "TEXT"))


class BudgetExceeded(PermissionError):
    def __init__(self, period: str, limit: int, spent: int, amount: int):
        self.period, self.limit, self.spent, self.amount = period, limit, spent, amount
        setting = "DARAJA_DAILY_BUDGET" if period == "daily" else "DARAJA_MONTHLY_BUDGET"
        when = "today's" if period == "daily" else "this month's"
        super().__init__(f"KES {amount:,} would take {when} spend to KES {spent + amount:,}, "
                         f"over {setting} (KES {limit:,}).")


def period_starts(now: float) -> dict[str, float]:
    """Start of the current EAT day and month, as Unix seconds."""
    day = datetime.fromtimestamp(now, EAT).replace(hour=0, minute=0, second=0, microsecond=0)
    return {"daily": day.timestamp(), "monthly": day.replace(day=1).timestamp()}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    key        TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    status     TEXT NOT NULL,
    amount     INTEGER,
    recipient  TEXT,
    fee        INTEGER,
    client     TEXT,
    attempts   INTEGER NOT NULL DEFAULT 1,
    response   TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS request_ids (
    id  TEXT PRIMARY KEY,
    key TEXT NOT NULL REFERENCES requests(key)
);
CREATE TABLE IF NOT EXISTS results (
    rowid       INTEGER PRIMARY KEY,
    corr_id     TEXT NOT NULL,
    status      TEXT NOT NULL,
    parsed      TEXT NOT NULL,
    received_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS results_corr ON results(corr_id);
CREATE INDEX IF NOT EXISTS requests_created ON requests(created_at);
CREATE INDEX IF NOT EXISTS request_ids_key ON request_ids(key);
CREATE TABLE IF NOT EXISTS approvals (
    id         INTEGER PRIMARY KEY,
    key        TEXT NOT NULL,
    client     TEXT,
    summary    TEXT NOT NULL,
    decision   TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS approvals_created ON approvals(created_at);
CREATE TRIGGER IF NOT EXISTS approvals_no_update BEFORE UPDATE ON approvals
BEGIN SELECT RAISE(ABORT, 'approvals are append-only'); END;
CREATE TRIGGER IF NOT EXISTS approvals_no_delete BEFORE DELETE ON approvals
BEGIN SELECT RAISE(ABORT, 'approvals are append-only'); END;
"""


@dataclass
class RequestRecord:
    key: str
    kind: str
    status: str
    attempts: int
    response: dict[str, Any]
    ids: list[str]
    amount: int | None = None


def _enable_wal(db: sqlite3.Connection, timeout: float = 10) -> None:
    """Switch to WAL, retrying while another process creates the same database.

    SQLite can answer "database is locked" here at once, without waiting for connect()'s timeout.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            db.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
        time.sleep(0.02)


class Store:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            # Create a new file owner-only before SQLite opens it; an existing file keeps its mode.
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        # isolation_level=None: transactions are explicit, so reserve() can use BEGIN IMMEDIATE.
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=10, isolation_level=None)
        _enable_wal(self._db)
        self._db.executescript(_SCHEMA)
        self._lock = threading.Lock()
        if self._missing_columns():  # a database created before the ledger
            with self._tx():  # check again under the write lock: another process may have added them
                for name, sql_type in self._missing_columns():
                    self._db.execute(f"ALTER TABLE requests ADD COLUMN {name} {sql_type}")

    def _missing_columns(self) -> list[tuple[str, str]]:
        have = {row[1] for row in self._db.execute("PRAGMA table_info(requests)")}
        return [column for column in _LEDGER_COLUMNS if column[0] not in have]

    @contextmanager
    def _tx(self) -> Iterator[None]:
        """One write transaction, taking SQLite's write lock up front. Call with self._lock held."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    # ------------------------------------------------------------------ #
    # Requests
    # ------------------------------------------------------------------ #

    def get_request(self, key_or_id: str) -> RequestRecord | None:
        with self._lock:
            row = self._db.execute(
                "SELECT key, kind, status, attempts, response, amount FROM requests WHERE key = ? "
                "UNION SELECT r.key, r.kind, r.status, r.attempts, r.response, r.amount FROM requests r "
                "JOIN request_ids i ON i.key = r.key WHERE i.id = ?",
                (key_or_id, key_or_id),
            ).fetchone()
            if not row:
                return None
            ids = [r[0] for r in self._db.execute("SELECT id FROM request_ids WHERE key = ?", (row[0],))]
        return RequestRecord(row[0], row[1], row[2], row[3], json.loads(row[4] or "{}"), ids, row[5])

    def _spent(self, now: float) -> dict[str, int]:
        out = {}
        for period, start in period_starts(now).items():
            out[period] = self._db.execute(
                f"SELECT COALESCE(SUM(amount), 0) FROM requests WHERE created_at >= ? "
                f"AND kind IN ({','.join('?' * len(BUDGET_KINDS))}) AND status IN ({','.join('?' * len(SPENDING))})",
                (start, *BUDGET_KINDS, *SPENDING)).fetchone()[0]
        return out

    def spent(self, now: float | None = None) -> dict[str, int]:
        """Budgeted spend in the current EAT day and month: {"daily": n, "monthly": n}."""
        with self._lock:
            return self._spent(time.time() if now is None else now)

    def reserve(self, key: str, kind: str, amount: int | None = None, recipient: str | None = None,
                budgets: dict[str, int] | None = None, over_budget_ok: bool | set[str] | frozenset[str] = False,
                client: str | None = None) -> RequestRecord | None:
        """Claim key for one send. None means the caller may send; otherwise the existing record.

        Atomic across threads (the lock) and processes sharing the file (BEGIN IMMEDIATE).
        A new key is inserted as SENDING; a FAILED key is re-armed to SENDING and its earlier
        attempt's IDs and response are cleared, so that attempt's results and late callbacks never
        settle or leak into the new one.

        With budgets ({"daily"/"monthly": KES}) and a budgeted kind, a send that would take the
        current EAT day's or month's spend over a limit raises BudgetExceeded in the same
        transaction, unless that period is covered by over_budget_ok (True or a set of approved
        periods). Duplicates are never checked.
        client (the remote server's client name) is stored on a new or re-armed key, never a duplicate.
        """
        now = time.time()
        with self._lock, self._tx():
            row = self._db.execute("SELECT status FROM requests WHERE key = ?", (key,)).fetchone()
            if (row is None or row[0] == FAILED) and budgets and amount is not None and kind in BUDGET_KINDS:
                approved = set(budgets) if over_budget_ok is True else set(over_budget_ok or ())
                spent = self._spent(now)
                for period, limit in budgets.items():
                    if period not in approved and spent[period] + amount > limit:
                        raise BudgetExceeded(period, limit, spent[period], amount)
            if row is None:
                self._db.execute(
                    "INSERT INTO requests(key, kind, status, amount, recipient, client, attempts, created_at, "
                    "updated_at) "
                    "VALUES (?,?,?,?,?,?,1,?,?)", (key, kind, SENDING, amount, recipient, client, now, now))
            elif row[0] == FAILED:
                self._db.execute(
                    # created_at moves to now: the new attempt spends today's and this month's budget.
                    "UPDATE requests SET status = ?, kind = ?, amount = ?, recipient = ?, client = ?, "
                    "response = '{}', attempts = attempts + 1, created_at = ?, updated_at = ? WHERE key = ?",
                    (SENDING, kind, amount, recipient, client, now, now, key))
                self._db.execute("DELETE FROM request_ids WHERE key = ?", (key,))
        if row is None or row[0] == FAILED:
            return None
        return self.get_request(key)

    def save_request(self, key: str, kind: str, status: str, response: Any, ids: list[str]) -> None:
        now = time.time()
        with self._lock, self._tx():
            self._db.execute(
                "INSERT INTO requests(key, kind, status, response, created_at, updated_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET response=excluded.response, "
                # Only a request still waiting (SENDING, ACCEPTED) takes the new status: a callback
                # that arrived before the reply was saved keeps its final result.
                f"status=CASE WHEN requests.status IN ('{SENDING}', '{ACCEPTED}') "
                "THEN excluded.status ELSE requests.status END, "
                "updated_at=excluded.updated_at",
                (key, kind, status, json.dumps(response, default=str), now, now),
            )
            for corr in filter(None, ids):
                self._db.execute("INSERT OR REPLACE INTO request_ids(id, key) VALUES (?, ?)", (str(corr), key))
            # A callback that arrived before this reply was saved could not find the request then.
            linked = [str(c) for c in ids if c]
            early = linked and self._db.execute(
                f"SELECT status FROM results WHERE corr_id IN ({','.join('?' * len(linked))}) "
                "ORDER BY rowid DESC LIMIT 1", linked).fetchone()
            if early:
                self._db.execute(
                    f"UPDATE requests SET status = ? WHERE key = ? "
                    f"AND status IN ({','.join('?' * len(OPEN_STATUSES))})",
                    (early[0], key, *OPEN_STATUSES))

    def list_requests(self, status: str | None = None, kind: str | None = None, since: float | None = None,
                      until: float | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Requests newest first. since is inclusive, until exclusive (Unix seconds).

        SENDING is reported as UNKNOWN, and status UNKNOWN matches both.
        """
        if status is not None:
            status = status.upper()
            if status not in (ACCEPTED, SUCCESS, FAILED, UNKNOWN):
                raise ValueError(f"Unknown status {status!r}; use ACCEPTED, SUCCESS, FAILED or UNKNOWN")
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        where, args = [], []
        if status:
            statuses = (UNKNOWN, SENDING) if status == UNKNOWN else (status,)
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            args += statuses
        for clause, value in (("kind = ?", kind), ("created_at >= ?", since), ("created_at < ?", until)):
            if value is not None:
                where.append(clause)
                args.append(value)
        sql = "SELECT key, kind, status, attempts, created_at, updated_at, client FROM requests"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._lock:
            rows = self._db.execute(sql + " ORDER BY created_at DESC, rowid DESC LIMIT ?", (*args, limit)).fetchall()
            out = []
            for key, k, st, attempts, created, updated, client in rows:
                ids = [r[0] for r in self._db.execute("SELECT id FROM request_ids WHERE key = ?", (key,))]
                out.append({"key": key, "kind": k, "status": UNKNOWN if st == SENDING else st,
                            "attempts": attempts, "created_at": created, "updated_at": updated, "ids": ids,
                            "client": client})
        return out

    # ------------------------------------------------------------------ #
    # Approval log (append-only: no update or delete, and triggers refuse raw SQL ones)
    # ------------------------------------------------------------------ #

    def add_approval(self, key: str, decision: str, summary: str, client: str | None = None) -> None:
        if decision not in DECISIONS:
            raise ValueError(f"Unknown decision {decision!r}; use one of {', '.join(DECISIONS)}")
        with self._lock, self._tx():
            self._db.execute("INSERT INTO approvals(key, client, summary, decision, created_at) VALUES (?,?,?,?,?)",
                             (key, client, summary, decision, time.time()))

    def list_approvals(self, since: float | None = None, until: float | None = None, key: str | None = None,
                       limit: int = 100) -> list[dict[str, Any]]:
        """Approval-log entries newest first. since is inclusive, until exclusive (Unix seconds)."""
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        where, args = [], []
        for clause, value in (("key = ?", key), ("created_at >= ?", since), ("created_at < ?", until)):
            if value is not None:
                where.append(clause)
                args.append(value)
        sql = "SELECT id, key, client, summary, decision, created_at FROM approvals"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._lock:
            rows = self._db.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
        return [dict(zip(("id", "key", "client", "summary", "decision", "created_at"), r, strict=True)) for r in rows]

    def ledger(self, since: float | None = None, until: float | None = None,
               kind: str | None = None) -> list[tuple[str, int, int | None, float]]:
        """Budgeted payouts that count as spent: (kind, amount, fee, created_at), oldest first."""
        where = [f"kind IN ({','.join('?' * len(BUDGET_KINDS))})", f"status IN ({','.join('?' * len(SPENDING))})",
                 "amount IS NOT NULL"]
        args: list[Any] = [*BUDGET_KINDS, *SPENDING]
        for clause, value in (("kind = ?", kind), ("created_at >= ?", since), ("created_at < ?", until)):
            if value is not None:
                where.append(clause)
                args.append(value)
        with self._lock:
            return self._db.execute("SELECT kind, amount, fee, created_at FROM requests WHERE "
                                    + " AND ".join(where) + " ORDER BY created_at", args).fetchall()

    # ------------------------------------------------------------------ #
    # Results
    # ------------------------------------------------------------------ #

    def add_result(self, corr_ids: list[str], status: str, parsed: dict[str, Any]) -> None:
        """Record a callback and move any matching open request to its final status."""
        now = time.time()
        blob = json.dumps(parsed, default=str)
        with self._lock, self._tx():
            for corr in {str(c) for c in corr_ids if c}:
                self._db.execute(
                    "INSERT INTO results(corr_id, status, parsed, received_at) VALUES (?,?,?,?)",
                    (corr, status, blob, now),
                )
                self._db.execute(
                    "UPDATE requests SET status = ?, updated_at = ? "
                    f"WHERE status IN ({','.join('?' * len(OPEN_STATUSES))}) "
                    "AND key IN (SELECT key FROM request_ids WHERE id = ?)",
                    (status, now, *OPEN_STATUSES, corr),
                )

    def receipts(self, since: float | None = None, until: float | None = None) -> list[dict[str, Any]]:
        """Latest stored C2B or STK result per receipt received in [since, until): {receipt, status, amount}."""
        where, args = ["1"], []
        for clause, value in (("received_at >= ?", since), ("received_at < ?", until)):
            if value is not None:
                where.append(clause)
                args.append(value)
        with self._lock:
            rows = self._db.execute("SELECT status, parsed FROM results WHERE " + " AND ".join(where)
                                    + " ORDER BY rowid", args).fetchall()
        latest: dict[str, dict[str, Any]] = {}
        for status, blob in rows:
            parsed = json.loads(blob)
            receipt = parsed.get("transaction_id") if parsed.get("kind") == "c2b" else (
                parsed.get("receipt") if parsed.get("kind") == "stk" else None)
            if receipt:
                latest.pop(receipt, None)  # keep insertion order = latest
                latest[receipt] = {"receipt": receipt, "status": status, "amount": parsed.get("amount")}
        return list(latest.values())

    def latest_result(self, ids: list[str]) -> tuple[str, dict[str, Any]] | None:
        ids = [str(i) for i in ids if i]
        if not ids:
            return None
        with self._lock:
            row = self._db.execute(
                f"SELECT status, parsed FROM results WHERE corr_id IN ({','.join('?' * len(ids))}) "
                "ORDER BY rowid DESC LIMIT 1",
                ids,
            ).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def results_after(self, rowid: int = 0, limit: int = 50) -> list[tuple[int, str, str, dict[str, Any]]]:
        """Callbacks received after rowid, oldest first: (rowid, corr_id, status, parsed). For live logs."""
        with self._lock:
            rows = self._db.execute(
                "SELECT rowid, corr_id, status, parsed FROM results WHERE rowid > ? ORDER BY rowid LIMIT ?",
                (rowid, limit),
            ).fetchall()
        return [(r[0], r[1], r[2], json.loads(r[3])) for r in rows]
