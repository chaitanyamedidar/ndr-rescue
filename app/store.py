"""SQLite storage. Every method is one short transaction; none is held across a network call.

The conversation, its messages, proposals and events are our source of truth for what the customer
agreed to. The shipment itself (status, next attempt) lives in the TMS.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from app import obs

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY, ndr_id TEXT, awb TEXT NOT NULL, brand TEXT, reason_code TEXT,
    courier_remark TEXT, item TEXT, language TEXT, lang_locked INTEGER DEFAULT 0,
    status TEXT NOT NULL, revision INTEGER DEFAULT 0, retries INTEGER DEFAULT 0,
    changes INTEGER DEFAULT 0, draft TEXT DEFAULT '{}', last_question TEXT, expecting TEXT,
    attention_reason TEXT, source TEXT, phone_hash TEXT, tms_key TEXT, customer_name TEXT,
    address TEXT DEFAULT '{}', reminder_due_at REAL, reminder_stage INTEGER DEFAULT 0,
    taken_over_at TEXT, created_at TEXT, updated_at TEXT, resolved_at TEXT, replied_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_conv_ndr ON conversations(ndr_id);
CREATE INDEX IF NOT EXISTS ix_conv_status ON conversations(status, updated_at);
CREATE INDEX IF NOT EXISTS ix_conv_reminder ON conversations(reminder_due_at);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL, sender TEXT NOT NULL,
    text TEXT NOT NULL, template_id TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_msg_conv ON messages(conversation_id, id);
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL, revision INTEGER,
    action TEXT, payload TEXT, status TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS write_intents (
    id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT, awb TEXT, action TEXT,
    payload TEXT, revision INTEGER, idem_key TEXT UNIQUE, status TEXT, attempts INTEGER DEFAULT 0,
    last_error TEXT, note TEXT, created_at TEXT, done_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_wi_status ON write_intents(status);
CREATE INDEX IF NOT EXISTS ix_wi_conv ON write_intents(conversation_id, id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, awb TEXT, conversation_id TEXT, type TEXT,
    summary TEXT, detail TEXT, write_status TEXT, revision INTEGER, request_id TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_ev_awb ON events(awb, id);
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT, tokens_in INTEGER, tokens_out INTEGER,
    cost_usd REAL, ms INTEGER, created_at TEXT
);
CREATE TABLE IF NOT EXISTS optouts (
    phone_hash TEXT NOT NULL, awb TEXT NOT NULL, created_at TEXT, PRIMARY KEY (phone_hash, awb)
);
"""

JSON_COLS = {"draft", "address", "payload", "detail"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _row(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    out = dict(row)
    for col in JSON_COLS & out.keys():
        out[col] = json.loads(out[col]) if out[col] else {}
    return out


class Store:
    def __init__(self, path: str = ":memory:"):
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, args)

    def _all(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [_row(r) for r in self._db.execute(sql, args).fetchall()]  # type: ignore[misc]

    def _one(self, sql: str, args: tuple = ()) -> Optional[dict[str, Any]]:
        with self._lock:
            return _row(self._db.execute(sql, args).fetchone())

    # ---- conversations --------------------------------------------------------------------

    def create_conversation(self, **fields: Any) -> dict[str, Any]:
        cid = "c_" + uuid.uuid4().hex[:10]
        now = now_iso()
        data = {"id": cid, "created_at": now, "updated_at": now, **fields}
        for col in ("draft", "address"):
            data[col] = json.dumps(data.get(col) or {}, ensure_ascii=False)
        cols = ", ".join(data)
        marks = ", ".join("?" for _ in data)
        self._exec(f"INSERT INTO conversations ({cols}) VALUES ({marks})", tuple(data.values()))
        return self.get_conversation(cid)  # type: ignore[return-value]

    def get_conversation(self, cid: str) -> Optional[dict[str, Any]]:
        return self._one("SELECT * FROM conversations WHERE id = ?", (cid,))

    def find_by_ndr(self, ndr_id: str) -> Optional[dict[str, Any]]:
        return self._one("SELECT * FROM conversations WHERE ndr_id = ? ORDER BY created_at LIMIT 1", (ndr_id,))

    def update_conversation(self, cid: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = now_iso()
        for col in ("draft", "address"):
            if col in fields:
                fields[col] = json.dumps(fields[col] or {}, ensure_ascii=False)
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._exec(f"UPDATE conversations SET {sets} WHERE id = ?", (*fields.values(), cid))

    def list_conversations(self, status: str = "", reason: str = "", language: str = "",
                           awb: str = "", limit: int = 200) -> list[dict[str, Any]]:
        where, args = [], []
        for col, val in (("status", status), ("reason_code", reason), ("language", language)):
            if val:
                where.append(f"{col} = ?")
                args.append(val)
        if awb:
            where.append("awb LIKE ?")
            args.append(f"%{awb}%")
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        return self._all(
            f"SELECT * FROM conversations {clause} "
            "ORDER BY (status = 'needs_ops') DESC, updated_at DESC LIMIT ?",
            (*args, limit),
        )

    def count_needs_ops(self) -> int:
        return self._one("SELECT COUNT(*) AS n FROM conversations WHERE status = 'needs_ops'")["n"]  # type: ignore[index]

    def due_reminders(self, now_epoch: float) -> list[dict[str, Any]]:
        return self._all(
            "SELECT * FROM conversations WHERE reminder_due_at IS NOT NULL AND reminder_due_at <= ? "
            "AND status IN ('awaiting_reply', 'awaiting_confirm')",
            (now_epoch,),
        )

    # ---- messages -------------------------------------------------------------------------

    def add_message(self, cid: str, sender: str, text: str, template_id: Optional[str] = None) -> dict[str, Any]:
        cur = self._exec(
            "INSERT INTO messages (conversation_id, sender, text, template_id, created_at) VALUES (?,?,?,?,?)",
            (cid, sender, text, template_id, now_iso()),
        )
        return self._one("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,))  # type: ignore[return-value]

    def messages(self, cid: str, after: int = 0) -> list[dict[str, Any]]:
        return self._all(
            "SELECT id, sender, text, created_at FROM messages WHERE conversation_id = ? AND id > ? ORDER BY id",
            (cid, after),
        )

    def last_message(self, cid: str) -> Optional[dict[str, Any]]:
        return self._one(
            "SELECT sender, text, created_at FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 1",
            (cid,),
        )

    # ---- proposals ------------------------------------------------------------------------

    def add_proposal(self, cid: str, revision: int, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._exec("UPDATE proposals SET status = 'replaced' WHERE conversation_id = ? AND status = 'open'", (cid,))
        cur = self._exec(
            "INSERT INTO proposals (conversation_id, revision, action, payload, status, created_at) VALUES (?,?,?,?,?,?)",
            (cid, revision, action, json.dumps(payload, ensure_ascii=False, sort_keys=True), "open", now_iso()),
        )
        return self._one("SELECT * FROM proposals WHERE id = ?", (cur.lastrowid,))  # type: ignore[return-value]

    def open_proposal(self, cid: str) -> Optional[dict[str, Any]]:
        return self._one(
            "SELECT * FROM proposals WHERE conversation_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1", (cid,)
        )

    def set_proposal_status(self, pid: int, status: str) -> None:
        self._exec("UPDATE proposals SET status = ? WHERE id = ?", (status, pid))

    def close_open_proposals(self, cid: str, status: str = "replaced") -> None:
        self._exec("UPDATE proposals SET status = ? WHERE conversation_id = ? AND status = 'open'", (status, cid))

    # ---- write intents --------------------------------------------------------------------

    def get_intent(self, idem_key: str) -> Optional[dict[str, Any]]:
        return self._one("SELECT * FROM write_intents WHERE idem_key = ?", (idem_key,))

    def insert_intent(self, *, conversation_id: str, awb: str, action: str, payload: dict[str, Any],
                      revision: int, idem_key: str, status: str = "pending", note: str = "") -> dict[str, Any]:
        """Committed before any HTTP call. The UNIQUE key makes a duplicate turn reuse the same row."""
        done_at = now_iso() if status == "done" else None
        self._exec(
            "INSERT OR IGNORE INTO write_intents (conversation_id, awb, action, payload, revision, idem_key, "
            "status, note, created_at, done_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (conversation_id, awb, action, json.dumps(payload, ensure_ascii=False, sort_keys=True), revision,
             idem_key, status, note, now_iso(), done_at),
        )
        return self.get_intent(idem_key)  # type: ignore[return-value]

    def update_intent(self, idem_key: str, *, status: str, last_error: str = "", note: str = "",
                      bump_attempts: bool = False) -> None:
        done_at = now_iso() if status == "done" else None
        self._exec(
            "UPDATE write_intents SET status = ?, last_error = ?, note = CASE WHEN ? != '' THEN ? ELSE note END, "
            "attempts = attempts + ?, done_at = COALESCE(?, done_at) WHERE idem_key = ?",
            (status, last_error, note, note, 1 if bump_attempts else 0, done_at, idem_key),
        )

    def intents_by_status(self, *statuses: str) -> list[dict[str, Any]]:
        marks = ", ".join("?" for _ in statuses)
        return self._all(f"SELECT * FROM write_intents WHERE status IN ({marks}) ORDER BY id", tuple(statuses))

    def last_intent(self, cid: str) -> Optional[dict[str, Any]]:
        return self._one("SELECT * FROM write_intents WHERE conversation_id = ? ORDER BY id DESC LIMIT 1", (cid,))

    def count_intents(self, status: str) -> int:
        return self._one("SELECT COUNT(*) AS n FROM write_intents WHERE status = ?", (status,))["n"]  # type: ignore[index]

    # ---- events (append-only timeline) ----------------------------------------------------

    def add_event(self, awb: str, cid: str, type_: str, summary: str, *, detail: Optional[dict[str, Any]] = None,
                  write_status: Optional[str] = None, revision: Optional[int] = None) -> None:
        self._exec(
            "INSERT INTO events (awb, conversation_id, type, summary, detail, write_status, revision, request_id, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (awb, cid, type_, summary, json.dumps(detail or {}, ensure_ascii=False), write_status, revision,
             obs.request_id.get(), now_iso()),
        )

    def events(self, awb: str) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM events WHERE awb = ? ORDER BY id", (awb,))

    # ---- opt-outs -------------------------------------------------------------------------

    def add_optout(self, phone_hash: str, awb: str) -> None:
        self._exec("INSERT OR IGNORE INTO optouts (phone_hash, awb, created_at) VALUES (?,?,?)",
                   (phone_hash, awb, now_iso()))

    def is_opted_out(self, phone_hash: str, awb: str) -> bool:
        return self._one("SELECT 1 AS x FROM optouts WHERE phone_hash = ? AND awb = ?", (phone_hash, awb)) is not None

    # ---- LLM usage ------------------------------------------------------------------------

    def add_llm_call(self, conversation_id: str, tokens_in: int, tokens_out: int, cost_usd: float, ms: int) -> None:
        self._exec("INSERT INTO llm_calls (conversation_id, tokens_in, tokens_out, cost_usd, ms, created_at) "
                   "VALUES (?,?,?,?,?,?)", (conversation_id, tokens_in, tokens_out, cost_usd, ms, now_iso()))

    def llm_totals(self) -> dict[str, Any]:
        return self._one("SELECT COUNT(*) AS calls, COALESCE(SUM(tokens_in), 0) AS tokens_in, "
                         "COALESCE(SUM(tokens_out), 0) AS tokens_out, COALESCE(SUM(cost_usd), 0.0) AS cost_usd "
                         "FROM llm_calls")  # type: ignore[return-value]

    # ---- metrics --------------------------------------------------------------------------

    def metrics(self, include_eval: bool = False) -> dict[str, Any]:
        src = "" if include_eval else "AND source != 'eval'"
        # "contacted" means we sent at least one message; a chat skipped because of an earlier
        # opt-out is not counted.
        base = ("FROM conversations WHERE EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = "
                f"conversations.id AND m.sender = 'agent') {src}")
        one = lambda sql: self._one(sql)["n"]  # noqa: E731
        contacted = one(f"SELECT COUNT(*) AS n {base}")
        replied = one(f"SELECT COUNT(*) AS n {base} AND replied_at IS NOT NULL")
        resolved = one(f"SELECT COUNT(*) AS n {base} AND resolved_at IS NOT NULL")
        rescued = one(
            "SELECT COUNT(DISTINCT c.id) AS n FROM conversations c JOIN write_intents w ON w.conversation_id = c.id "
            f"WHERE w.status = 'done' AND w.action IN ('reattempt', 'address', 'payment_mode') "
            f"{src.replace('source', 'c.source')} "
            "AND NOT EXISTS (SELECT 1 FROM write_intents r WHERE r.conversation_id = c.id AND r.action = 'rto' "
            "AND r.status = 'done' AND r.id > w.id)"
        )
        durations = [
            r["s"] for r in self._all(
                "SELECT (julianday(resolved_at) - julianday(created_at)) * 86400.0 AS s "
                f"{base} AND resolved_at IS NOT NULL ORDER BY s"
            )
        ]
        median = None
        if durations:
            mid = len(durations) // 2
            median = durations[mid] if len(durations) % 2 else (durations[mid - 1] + durations[mid]) / 2
        since = self._one(f"SELECT MIN(created_at) AS n {base}")["n"]  # type: ignore[index]
        return {
            "since": since, "n": contacted, "contacted": contacted, "replied": replied,
            "resolved": resolved, "rescued": rescued,
            "rescued_pct": round(100.0 * rescued / contacted, 1) if contacted else 0.0,
            "median_resolve_seconds": round(median) if median is not None else None,
            "needs_ops_open": self.count_needs_ops(),
            "pending_writes": self.count_intents("pending") + self.count_intents("unknown"),
        }
