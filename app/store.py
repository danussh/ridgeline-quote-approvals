"""SQLite store for quotes, their workflow state and the audit log.

Production would use Postgres (same schema); the audit table is append-only.
"""
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from app import clock
from app import workflow
from app.reporting import Approver

SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (
    draft_id       TEXT PRIMARY KEY,
    rfq_id         TEXT NOT NULL,
    customer_id    TEXT NOT NULL,
    routing_status TEXT NOT NULL,   -- specialist_only | approver_required | duplicate
    status         TEXT NOT NULL,   -- workflow state, see app/workflow.py
    approver_id    TEXT,
    specialist_id  TEXT,
    duplicate_of   TEXT,
    result_json    TEXT NOT NULL,   -- routing_results.json object
    version        INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id      TEXT NOT NULL,
    actor_id      TEXT NOT NULL,
    action        TEXT NOT NULL,
    status_before TEXT,
    status_after  TEXT,
    details_json  TEXT,
    at            TEXT NOT NULL
);
-- The audit log is append-only: the database itself refuses edits and deletes.
CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_log_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""


class NotFound(Exception):
    pass


class Store:
    def __init__(self, path: Path):
        path_str = str(path)
        if path_str != ":memory:":
            Path(path_str).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path_str, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA)

    def save_result(self, result: Any, actor_id: str) -> bool:
        """Store a processed draft. Idempotent: an existing draft is never overwritten,
        so re-running the pipeline can't wipe an approval in progress. Returns True if new."""
        out = result.to_output()
        status = workflow.DUPLICATE if out["status"] == "duplicate" else workflow.PENDING_SPECIALIST
        now = clock.now().isoformat()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO quotes (draft_id, rfq_id, customer_id, routing_status, status, approver_id,"
                " specialist_id, duplicate_of, result_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    out["draft_id"], result.draft.rfq_id, result.draft.customer_id, out["status"], status,
                    out["approver_id"], result.routing.specialist_id if result.routing else None,
                    out["duplicate_of"], json.dumps(out), now, now,
                ),
            )
            if cur.rowcount == 0:
                return False
            self._audit(out["draft_id"], actor_id, "received", None, status, {"routing": out}, now)
        return True

    def get(self, draft_id: str) -> Dict[str, Any]:
        row = self._conn.execute("SELECT * FROM quotes WHERE draft_id = ?", (draft_id,)).fetchone()
        if row is None:
            raise NotFound(draft_id)
        return _quote(row)

    def list(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        if status:
            rows = self._conn.execute("SELECT * FROM quotes WHERE status = ? ORDER BY draft_id", (status,))
        else:
            rows = self._conn.execute("SELECT * FROM quotes ORDER BY draft_id")
        return [_quote(r) for r in rows]

    def audit(self, draft_id: Optional[str] = None, actor_id: Optional[str] = None) -> List[Dict[str, Any]]:
        where, params = [], []
        if draft_id:
            where.append("draft_id = ?")
            params.append(draft_id)
        if actor_id:
            where.append("actor_id = ?")
            params.append(actor_id)
        sql = "SELECT * FROM audit_log" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id"
        rows = self._conn.execute(sql, params)
        return [_audit_entry(r) for r in rows]

    def act(self, draft_id: str, user: Approver, action: str, comment: Optional[str] = None) -> Dict[str, Any]:
        """Approve or reject. Role checks live in workflow.next_status; denied attempts are audited too."""
        now = clock.now().isoformat()
        with self._lock:
            q = self.get(draft_id)
            try:
                new_status = workflow.next_status(
                    status=q["status"], action=action, user=user,
                    approver_id=q["approver_id"], needs_approver=q["routing_status"] == "approver_required",
                )
            except workflow.WorkflowError as e:
                # Own transaction so the denied attempt is kept, not rolled back with the error.
                with self._conn:
                    self._audit(draft_id, user.approver_id, f"{action}_denied", q["status"], q["status"], {"reason": str(e)}, now)
                raise
            with self._conn:
                # Compare-and-set on version: two approvers clicking at once can't both win.
                cur = self._conn.execute(
                    "UPDATE quotes SET status = ?, version = version + 1, updated_at = ? WHERE draft_id = ? AND version = ?",
                    (new_status, now, draft_id, q["version"]),
                )
                if cur.rowcount != 1:
                    raise workflow.Conflict("quote changed while you were acting; reload and retry")
                self._audit(draft_id, user.approver_id, action, q["status"], new_status, {"comment": comment, "role": user.role}, now)
        return self.get(draft_id)

    def _audit(self, draft_id, actor_id, action, before, after, details, at) -> None:
        self._conn.execute(
            "INSERT INTO audit_log (draft_id, actor_id, action, status_before, status_after, details_json, at)"
            " VALUES (?,?,?,?,?,?,?)",
            (draft_id, actor_id, action, before, after, json.dumps(details), at),
        )


def _audit_entry(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    d["details"] = json.loads(d.pop("details_json") or "null")
    return d


def _quote(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    d["result"] = json.loads(d.pop("result_json"))
    return d
