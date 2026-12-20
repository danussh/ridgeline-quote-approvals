"""Review API: role checks (specialist vs routed approver), workflow and audit."""
from tests.conftest import NOW, approve, as_user


# --- Authentication stub ------------------------------------------------------

def test_missing_user_header_is_401(client):
    assert client.get("/quotes").status_code == 401
    assert client.post("/quotes/DQ-24101/approve").status_code == 401


def test_unknown_user_is_403(client):
    assert approve(client, "DQ-24101", "HACKER").status_code == 403


def test_list_and_filter_quotes(client):
    all_quotes = client.get("/quotes", headers=as_user("S01")).json()
    assert len(all_quotes) == 10
    pending = client.get("/quotes", params={"status": "pending_specialist"}, headers=as_user("S01")).json()
    assert len(pending) == 9 and all(q["status"] == "pending_specialist" for q in pending)


def test_unknown_quote_is_404(client):
    assert approve(client, "DQ-NOPE", "S01").status_code == 404


# --- Role checks ---------------------------------------------------------------

def test_specialist_only_quote_is_approved_by_specialist(client):
    r = approve(client, "DQ-24101", "S01")
    assert r.status_code == 200 and r.json()["status"] == "approved"


def test_manager_cannot_skip_specialist_review(client):
    r = approve(client, "DQ-24102", "U01")
    assert r.status_code == 403
    assert client.get("/quotes/DQ-24102", headers=as_user("S01")).json()["status"] == "pending_specialist"


def test_specialist_cannot_give_manager_approval(client):
    assert approve(client, "DQ-24102", "S01").json()["status"] == "pending_approver"
    assert approve(client, "DQ-24102", "S02").status_code == 403


def test_only_the_routed_regional_manager_can_approve(client):
    approve(client, "DQ-24102", "S01")
    assert approve(client, "DQ-24102", "U03").status_code == 403  # East RM, quote is West
    assert approve(client, "DQ-24102", "U05").status_code == 403  # VP is not the routed approver
    r = approve(client, "DQ-24102", "U01")
    assert r.status_code == 200 and r.json()["status"] == "approved"


def test_backup_approver_can_approve_and_out_of_office_manager_cannot(client):
    approve(client, "DQ-24109", "S03")
    assert approve(client, "DQ-24109", "U02").status_code == 403
    assert approve(client, "DQ-24109", "U04").json()["status"] == "approved"


def test_vp_approves_vp_tier_quote(client):
    approve(client, "DQ-24103", "S01")
    assert approve(client, "DQ-24103", "U01").status_code == 403
    assert approve(client, "DQ-24103", "U05").json()["status"] == "approved"


def test_routed_approver_can_reject(client):
    approve(client, "DQ-24104", "S03")
    r = client.post("/quotes/DQ-24104/reject", headers=as_user("U05"), json={"comment": "too deep"})
    assert r.status_code == 200 and r.json()["status"] == "rejected"


# --- Double approval and duplicates --------------------------------------------

def test_double_approval_is_409(client):
    approve(client, "DQ-24101", "S01")
    assert approve(client, "DQ-24101", "S02").status_code == 409


def test_duplicate_cannot_be_approved(client):
    assert client.get("/quotes/DQ-24110", headers=as_user("S01")).json()["status"] == "duplicate"
    assert approve(client, "DQ-24110", "S01").status_code == 409


# --- Audit ---------------------------------------------------------------------

def test_every_action_is_audited_with_who_what_when_and_status_change(client):
    approve(client, "DQ-24102", "U01")  # denied
    approve(client, "DQ-24102", "S01")
    approve(client, "DQ-24102", "U01")
    log = client.get("/quotes/DQ-24102/audit", headers=as_user("S01")).json()
    assert [(e["actor_id"], e["action"], e["status_before"], e["status_after"]) for e in log] == [
        ("system", "received", None, "pending_specialist"),
        ("U01", "approve_denied", "pending_specialist", "pending_specialist"),
        ("S01", "approve", "pending_specialist", "pending_approver"),
        ("U01", "approve", "pending_approver", "approved"),
    ]
    assert all(e["at"] == NOW.isoformat() for e in log)
    assert log[2]["details"]["comment"] == "ok"


# --- Stubbed edit ---------------------------------------------------------------

def test_edit_is_stubbed(client):
    assert client.patch("/quotes/DQ-24101", headers=as_user("S01")).status_code == 501
