"""Audit trail and remaining API requirements.

Challenge: "Ridgeline needs a full record of who approved what, and when" and
"record every action (who, what, when, and the status before and after)".
"""
import json
import sqlite3
from dataclasses import replace

import pytest

import app.main as main
import app.stock as stock_module
from app import workflow
from app.config import get_settings
from app.reporting import Approver
from tests.conftest import NOW, FixtureStock, approve, as_user, down_stock_client, reject


def audit(client, draft_id, user="S01"):
    return client.get(f"/quotes/{draft_id}/audit", headers=as_user(user)).json()


def trail(entries):
    return [(e["actor_id"], e["action"], e["status_before"], e["status_after"]) for e in entries]


# --- Audit: what is recorded ---------------------------------------------------

def test_every_processed_draft_has_a_received_entry_with_its_routing(client):
    entries = client.get("/audit", headers=as_user("S01")).json()
    received = {e["draft_id"]: e for e in entries if e["action"] == "received"}
    assert len(received) == 10
    assert received["DQ-24109"]["actor_id"] == "system"
    assert received["DQ-24109"]["status_after"] == "pending_specialist"
    assert received["DQ-24109"]["details"]["routing"]["approver_id"] == "U04"
    assert received["DQ-24110"]["status_after"] == "duplicate"
    assert received["DQ-24110"]["details"]["routing"]["duplicate_of"] == "DQ-24102"


def test_full_lifecycle_is_a_consistent_chain_with_who_and_when(client):
    approve(client, "DQ-24103", "S01", "lines checked")
    approve(client, "DQ-24103", "U05", "ok for strategic account")
    entries = audit(client, "DQ-24103")
    assert trail(entries) == [
        ("system", "received", None, "pending_specialist"),
        ("S01", "approve", "pending_specialist", "pending_approver"),
        ("U05", "approve", "pending_approver", "approved"),
    ]
    for prev, cur in zip(entries, entries[1:]):
        assert cur["status_before"] == prev["status_after"]  # no gaps in the history
    assert all(e["at"] == NOW.isoformat() for e in entries)
    assert entries[1]["details"] == {"comment": "lines checked", "role": "quote_specialist"}
    assert entries[2]["details"] == {"comment": "ok for strategic account", "role": "vp_sales"}


def test_rejection_is_audited_with_comment(client):
    reject(client, "DQ-24101", "S02", "customer asked to requote")
    last = audit(client, "DQ-24101")[-1]
    assert (last["actor_id"], last["action"], last["status_before"], last["status_after"]) == (
        "S02", "reject", "pending_specialist", "rejected")
    assert last["details"]["comment"] == "customer asked to requote"


@pytest.mark.parametrize("setup, draft_id, user, expected_code", [
    ([], "DQ-24102", "U01", 403),                       # manager before specialist
    ([("DQ-24102", "S01")], "DQ-24102", "U03", 403),    # wrong regional manager
    ([], "DQ-24110", "S01", 409),                       # duplicate
    ([("DQ-24101", "S01")], "DQ-24101", "S02", 409),    # already approved
])
def test_denied_attempts_are_audited_and_do_not_change_status(client, setup, draft_id, user, expected_code):
    for d, u in setup:
        approve(client, d, u)
    before = client.get(f"/quotes/{draft_id}", headers=as_user("S01")).json()["status"]
    assert approve(client, draft_id, user).status_code == expected_code
    last = audit(client, draft_id)[-1]
    assert (last["actor_id"], last["action"]) == (user, "approve_denied")
    assert last["status_before"] == last["status_after"] == before
    assert last["details"]["reason"]


def test_unauthenticated_requests_are_rejected_before_touching_quotes(client):
    count = len(client.get("/audit", headers=as_user("S01")).json())
    assert client.post("/quotes/DQ-24101/approve").status_code == 401
    assert approve(client, "DQ-24101", "HACKER").status_code == 403
    assert len(client.get("/audit", headers=as_user("S01")).json()) == count


# --- Audit: reading it ----------------------------------------------------------

def test_audit_can_be_filtered_by_actor_to_show_who_approved_what(client):
    approve(client, "DQ-24102", "S01")
    approve(client, "DQ-24102", "U01")
    approve(client, "DQ-24107", "S01")
    approve(client, "DQ-24107", "U01")
    u01 = client.get("/audit", params={"actor_id": "U01"}, headers=as_user("U05")).json()
    assert [(e["draft_id"], e["action"], e["status_after"]) for e in u01] == [
        ("DQ-24102", "approve", "approved"),
        ("DQ-24107", "approve", "approved"),
    ]


def test_audit_endpoints_require_auth_and_known_quote(client):
    assert client.get("/audit").status_code == 401
    assert client.get("/quotes/DQ-24101/audit").status_code == 401
    assert client.get("/quotes/DQ-NOPE/audit", headers=as_user("S01")).status_code == 404


# --- Audit: tamper resistance ---------------------------------------------------

def test_audit_log_is_append_only_in_the_database(store):
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store._conn.execute("UPDATE audit_log SET actor_id = 'U05'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        store._conn.execute("DELETE FROM audit_log")
    assert len(store.audit()) == 10


def test_api_offers_no_way_to_change_the_audit_log(client):
    assert client.delete("/audit", headers=as_user("U05")).status_code == 405
    assert client.put("/quotes/DQ-24101/audit", headers=as_user("U05")).status_code == 405


# --- POST /process -------------------------------------------------------------

@pytest.fixture
def process_env(monkeypatch, tmp_path):
    """Point /process at an offline stock source and a temp output file (never the real outputs/)."""
    out = tmp_path / "routing_results.json"
    monkeypatch.setattr(main, "get_settings", lambda: replace(get_settings(), output_path=out))
    holder = {"stock": FixtureStock()}
    monkeypatch.setattr(stock_module.StockClient, "from_settings", classmethod(lambda cls, s: holder["stock"]))
    return out, holder


@pytest.fixture
def empty_client(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import app, get_store
    from app.store import Store

    s = Store(tmp_path / "empty.db")
    app.dependency_overrides[get_store] = lambda: s
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def test_process_endpoint_routes_stores_audits_and_writes_output(empty_client, process_env):
    out, _ = process_env
    r = empty_client.post("/process", headers=as_user("S01"))
    assert r.status_code == 200
    body = r.json()
    assert len(body) == 10
    assert json.loads(out.read_text()) == body
    assert {o["draft_id"]: o["approver_id"] for o in body}["DQ-24106"] == "U04"
    quotes = empty_client.get("/quotes", headers=as_user("S01")).json()
    assert len(quotes) == 10
    received = [e for e in empty_client.get("/audit", headers=as_user("S01")).json() if e["action"] == "received"]
    assert len(received) == 10 and {e["actor_id"] for e in received} == {"S01"}


def test_process_twice_does_not_reset_approvals_or_duplicate_audit(empty_client, process_env):
    empty_client.post("/process", headers=as_user("S01"))
    approve(empty_client, "DQ-24101", "S01")
    empty_client.post("/process", headers=as_user("S01"))
    assert empty_client.get("/quotes/DQ-24101", headers=as_user("S01")).json()["status"] == "approved"
    received = [e for e in audit(empty_client, "DQ-24101") if e["action"] == "received"]
    assert len(received) == 1


def test_process_with_stock_api_down_flags_quotes_but_does_not_block_them(empty_client, process_env):
    _, holder = process_env
    holder["stock"] = down_stock_client([])
    body = empty_client.post("/process", headers=as_user("S01")).json()
    for o in body:
        if o["status"] != "duplicate":
            assert {"line": None, "reason": "stock unavailable after retries"} in o["specialist_review_flags"]
    pending = empty_client.get("/quotes", params={"status": "pending_specialist"}, headers=as_user("S01")).json()
    assert len(pending) == 9


def test_process_requires_auth(empty_client, process_env):
    assert empty_client.post("/process").status_code == 401


# --- Other workflow cases --------------------------------------------------------

def test_quote_detail_includes_specialist_flags(client):
    q = client.get("/quotes/DQ-24105", headers=as_user("S01")).json()
    assert {"line": 3, "reason": "extraction confidence 0.62"} in q["result"]["specialist_review_flags"]


def test_approve_without_body(client):
    r = client.post("/quotes/DQ-24101/approve", headers=as_user("S01"))
    assert r.status_code == 200 and r.json()["status"] == "approved"


def test_specialist_can_reject_and_rejected_quote_is_final(client):
    assert reject(client, "DQ-24102", "S01").json()["status"] == "rejected"
    assert approve(client, "DQ-24102", "U01").status_code == 409


def test_concurrent_approval_loses_compare_and_set(store, monkeypatch):
    # Simulate two approvers reading the same version: the second write must fail.
    stale = store.get("DQ-24101")
    store.act("DQ-24101", Approver("S01", "", "quote_specialist", "ALL", None, None, None), "approve")
    monkeypatch.setattr(store, "get", lambda draft_id: stale)
    with pytest.raises(workflow.Conflict, match="changed while you were acting"):
        store.act("DQ-24101", Approver("S02", "", "quote_specialist", "ALL", None, None, None), "approve")


SPEC = Approver("S01", "", "quote_specialist", "ALL", None, None, None)
RM = Approver("U01", "", "regional_manager", "West", None, None, None)


@pytest.mark.parametrize("status, action, user, approver_id, needs, expected", [
    ("pending_specialist", "approve", SPEC, None, False, "approved"),
    ("pending_specialist", "approve", SPEC, "U01", True, "pending_approver"),
    ("pending_specialist", "reject", SPEC, "U01", True, "rejected"),
    ("pending_approver", "approve", RM, "U01", True, "approved"),
    ("pending_approver", "reject", RM, "U01", True, "rejected"),
    ("pending_specialist", "approve", RM, "U01", True, workflow.Forbidden),
    ("pending_approver", "approve", SPEC, "U01", True, workflow.Forbidden),
    ("pending_approver", "approve", RM, None, True, workflow.Conflict),  # nobody routed: must be reassigned
    ("approved", "approve", SPEC, None, False, workflow.Conflict),
    ("rejected", "approve", SPEC, None, False, workflow.Conflict),
    ("duplicate", "approve", SPEC, None, False, workflow.Conflict),
    ("pending_specialist", "delete", SPEC, None, False, workflow.WorkflowError),
])
def test_workflow_transitions(status, action, user, approver_id, needs, expected):
    kwargs = dict(status=status, action=action, user=user, approver_id=approver_id, needs_approver=needs)
    if isinstance(expected, type):
        with pytest.raises(expected):
            workflow.next_status(**kwargs)
    else:
        assert workflow.next_status(**kwargs) == expected
