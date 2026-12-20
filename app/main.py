"""Review API: list quotes, approve/reject them, read the audit log.

Auth is a stub: the caller's user ID comes from the X-User-Id header and is looked up in
reporting_db/approvers.csv. Production: SSO (OIDC/SAML) token, roles from the identity provider.
"""
from contextlib import asynccontextmanager
from typing import List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

from app import clock
from app.config import get_rules, get_settings
from app.reporting import Approver, get_reporting_data
from app.routing import validate_rules
from app.store import NotFound, Store
from app.workflow import WorkflowError

_store: Optional[Store] = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Fail fast if the reporting export or rules are missing or malformed.
    validate_rules(get_rules())
    get_reporting_data()
    yield


app = FastAPI(title="Ridgeline Quote Approvals", lifespan=lifespan)


def get_store() -> Store:
    global _store
    if _store is None:
        _store = Store(get_settings().database_path)
    return _store


def current_user(x_user_id: Optional[str] = Header(default=None)) -> Approver:
    if not x_user_id:
        raise HTTPException(401, "X-User-Id header required")
    user = get_reporting_data().approvers.get(x_user_id)
    if user is None:
        raise HTTPException(403, f"unknown user {x_user_id}")
    return user


class Decision(BaseModel):
    comment: Optional[str] = None


@app.get("/health")
def health() -> dict:
    data = get_reporting_data()
    return {
        "status": "ok",
        "now": clock.now().isoformat(),
        "rules_version": get_rules().get("version"),
        "reporting_exported_at": data.exported_at.isoformat(),
    }


@app.post("/process")
def process(store: Store = Depends(get_store), user: Approver = Depends(current_user)) -> List[dict]:
    """Process data/draft_quotes.json, store the quotes and write outputs/routing_results.json."""
    from app.drafts import load_drafts
    from app.pipeline import process_drafts, write_output
    from app.stock import StockClient

    settings = get_settings()
    client = StockClient.from_settings(settings)
    try:
        results = process_drafts(load_drafts(settings.drafts_path), get_reporting_data(), client, clock.now(), get_rules())
    finally:
        client.close()
    write_output(results, settings.output_path)
    for r in results:
        store.save_result(r, actor_id=user.approver_id)
    return [r.to_output() for r in results]


@app.get("/quotes")
def list_quotes(status: Optional[str] = None, store: Store = Depends(get_store), _: Approver = Depends(current_user)) -> List[dict]:
    return store.list(status)


@app.get("/quotes/{draft_id}")
def get_quote(draft_id: str, store: Store = Depends(get_store), _: Approver = Depends(current_user)) -> dict:
    try:
        return store.get(draft_id)
    except NotFound:
        raise HTTPException(404, f"quote {draft_id} not found")


@app.get("/quotes/{draft_id}/audit")
def get_audit(draft_id: str, store: Store = Depends(get_store), _: Approver = Depends(current_user)) -> List[dict]:
    try:
        store.get(draft_id)
    except NotFound:
        raise HTTPException(404, f"quote {draft_id} not found")
    return store.audit(draft_id)


@app.get("/audit")
def list_audit(
    actor_id: Optional[str] = None,
    draft_id: Optional[str] = None,
    store: Store = Depends(get_store),
    _: Approver = Depends(current_user),
) -> List[dict]:
    """Full record of who did what and when, optionally filtered by actor or quote."""
    return store.audit(draft_id=draft_id, actor_id=actor_id)


def _act(draft_id: str, action: str, body: Decision, store: Store, user: Approver) -> dict:
    try:
        return store.act(draft_id, user, action, body.comment)
    except NotFound:
        raise HTTPException(404, f"quote {draft_id} not found")
    except WorkflowError as e:
        raise HTTPException(e.status_code, str(e))


@app.post("/quotes/{draft_id}/approve")
def approve(draft_id: str, body: Decision = Decision(), store: Store = Depends(get_store), user: Approver = Depends(current_user)) -> dict:
    return _act(draft_id, "approve", body, store, user)


@app.post("/quotes/{draft_id}/reject")
def reject(draft_id: str, body: Decision = Decision(), store: Store = Depends(get_store), user: Approver = Depends(current_user)) -> dict:
    return _act(draft_id, "reject", body, store, user)


@app.patch("/quotes/{draft_id}")
def edit_quote(draft_id: str, _: Approver = Depends(current_user)) -> dict:
    # Stub. Production: specialist edits lines/discount -> audit before/after per field ->
    # re-run price_draft + stock + route_quote -> new routing replaces the old one, status
    # resets to pending_specialist, and any earlier approvals are void.
    raise HTTPException(501, "editing is not implemented; an edit would reprice, re-check stock and reroute the quote")
