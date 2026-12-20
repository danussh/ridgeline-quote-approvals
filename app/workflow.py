"""Approval workflow and role checks (pure functions, no I/O).

Quote states:
  pending_specialist -> (specialist approves) -> pending_approver -> (routed approver approves) -> approved
  pending_specialist -> (specialist approves, no approver needed) -> approved
  any pending state  -> (allowed user rejects) -> rejected
  duplicate: never actionable (rule 11, no second approval request)

Who may act:
  pending_specialist: any user with role quote_specialist (shared queue)
  pending_approver:   only the routed approver_id (backups already applied)
"""
from typing import Optional

from app.reporting import Approver

PENDING_SPECIALIST = "pending_specialist"
PENDING_APPROVER = "pending_approver"
APPROVED = "approved"
REJECTED = "rejected"
DUPLICATE = "duplicate"
SPECIALIST_ROLE = "quote_specialist"


class WorkflowError(Exception):
    status_code = 400


class Forbidden(WorkflowError):
    status_code = 403


class Conflict(WorkflowError):
    status_code = 409


def next_status(
    *, status: str, action: str, user: Approver, approver_id: Optional[str], needs_approver: bool
) -> str:
    if action not in ("approve", "reject"):
        raise WorkflowError(f"unknown action {action!r}")

    if status == PENDING_SPECIALIST:
        if user.role != SPECIALIST_ROLE:
            raise Forbidden(f"{user.approver_id} ({user.role}) cannot act on a quote awaiting specialist review")
        if action == "reject":
            return REJECTED
        return PENDING_APPROVER if needs_approver else APPROVED

    if status == PENDING_APPROVER:
        if approver_id is None:
            raise Conflict("no approver is assigned; a specialist must reassign this quote")
        if user.approver_id != approver_id:
            raise Forbidden(f"only the routed approver {approver_id} can act on this quote")
        return APPROVED if action == "approve" else REJECTED

    if status == DUPLICATE:
        raise Conflict("duplicate drafts have no approval request")
    raise Conflict(f"quote is already {status}")
