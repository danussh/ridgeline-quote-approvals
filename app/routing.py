"""Approval routing (approval_rules.md "Who must approve" table and rule 7).

The discount compared against the tiers is chosen by `discount_basis` in rules.yaml:
"effective" (rule 6, default) or "proposed" (the draft's proposed_discount_pct).

Tiers come from rules.yaml and are evaluated top to bottom; the first tier with a
matching condition wins, and a tier with no conditions is the default. The
required approver is then swapped for their backup (following the chain) when
they are out of office today.

A quote specialist always gives final sign-off (rule 1); `approver_id` is who
approves *after* the specialist, or None when the specialist alone is enough.
"""
import operator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from app.pricing import Flag
from app.reporting import Approver, ReportingData

OPS: Dict[str, Callable[[Any, Any], bool]] = {
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
    "eq": operator.eq,
}
FIELDS = ("discount_pct", "net_total")
DISCOUNT_BASES = ("effective", "proposed")
SPECIALIST_ROLE = "quote_specialist"


@dataclass(frozen=True)
class RoutingDecision:
    tier: str
    discount_basis: str  # "effective" | "proposed", from rules.yaml
    discount_pct_used: Optional[Decimal]  # the value the tiers were compared against
    approver_role: Optional[str]  # None = specialist only
    required_approver_id: Optional[str]  # before backups
    approver_id: Optional[str]  # after backups; None = specialist only (or unresolved, see flags)
    approver_path: Tuple[str, ...]  # e.g. ("U02", "U04") when U02 is out of office
    specialist_id: Optional[str]
    specialist_path: Tuple[str, ...]
    flags: Tuple[Flag, ...]

    @property
    def needs_approver(self) -> bool:
        return self.approver_role is not None


def validate_rules(rules: Dict[str, Any]) -> None:
    """Fail at startup on a malformed rules.yaml rather than mis-routing quotes."""
    if rules.get("discount_basis", "effective") not in DISCOUNT_BASES:
        raise ValueError(f"rules.yaml: discount_basis must be one of {DISCOUNT_BASES}")
    tiers = rules.get("approval_tiers")
    if not tiers:
        raise ValueError("rules.yaml: approval_tiers is empty")
    for i, tier in enumerate(tiers):
        name = tier.get("name") or f"#{i}"
        conditions = tier.get("when_any")
        if conditions is None:
            raise ValueError(f"rules.yaml: tier {name} needs when_any (use [] for the default tier)")
        for c in conditions:
            if c.get("field") not in FIELDS:
                raise ValueError(f"rules.yaml: tier {name} has unknown field {c.get('field')!r}; allowed {FIELDS}")
            if c.get("op") not in OPS:
                raise ValueError(f"rules.yaml: tier {name} has unknown op {c.get('op')!r}; allowed {sorted(OPS)}")
            if not isinstance(c.get("value"), (int, float)):
                raise ValueError(f"rules.yaml: tier {name} condition value must be a number")
    if tiers[-1]["when_any"]:
        raise ValueError("rules.yaml: the last tier must be the default (when_any: [])")
    if any(not t["when_any"] for t in tiers[:-1]):
        raise ValueError("rules.yaml: only the last tier may be the default")


def _condition_matches(cond: Dict[str, Any], values: Mapping[str, Optional[Decimal]]) -> bool:
    actual = values.get(cond["field"])
    if actual is None:
        # Unknown amount (e.g. nothing could be priced): fail safe by escalating.
        return True
    return OPS[cond["op"]](actual, Decimal(str(cond["value"])))


def select_tier(rules: Dict[str, Any], values: Mapping[str, Optional[Decimal]]) -> Dict[str, Any]:
    for tier in rules["approval_tiers"]:
        conditions = tier["when_any"]
        if not conditions or any(_condition_matches(c, values) for c in conditions):
            return tier
    raise AssertionError("validate_rules guarantees a default tier")


def is_out_of_office(a: Approver, today: date) -> bool:
    if a.out_of_office_from is None and a.out_of_office_to is None:
        return False
    start = a.out_of_office_from or date.min
    end = a.out_of_office_to or date.max
    return start <= today <= end


def resolve_available(
    approver_id: str, approvers: Mapping[str, Approver], today: date, max_hops: int, use_backup: bool = True
) -> Tuple[Optional[str], Tuple[str, ...], Optional[str]]:
    """Follow backup_approver_id from an out-of-office approver.

    Returns (available_id or None, path walked, problem description or None).
    """
    path: List[str] = []
    current: Optional[str] = approver_id
    while current is not None:
        if current in path:
            return None, tuple(path), f"backup chain loops back to {current}; all approvers out of office"
        a = approvers.get(current)
        if a is None:
            return None, tuple(path + [current]), f"approver {current} not in reporting database"
        path.append(current)
        if not is_out_of_office(a, today):
            return current, tuple(path), None
        if not use_backup:
            return None, tuple(path), f"approver {current} out of office and backups disabled"
        if len(path) > max_hops:
            return None, tuple(path), f"no available approver within {max_hops} backup hop(s) of {approver_id}"
        current = a.backup_approver_id
    return None, tuple(path), f"approver {path[-1]} out of office with no backup"


def find_approver_for_role(
    role: str, region: Optional[str], match_region: bool, approvers: Mapping[str, Approver]
) -> Optional[Approver]:
    candidates = [
        a for a in approvers.values()
        if a.role == role and (not match_region or a.region == region)
    ]
    # Deterministic if the export ever has two people in the same seat.
    return min(candidates, key=lambda a: a.approver_id) if candidates else None


def route_quote(
    *,
    customer_id: str,
    prepared_by: Optional[str],
    effective_discount_pct: Optional[Decimal],
    net_total: Optional[Decimal],
    proposed_discount_pct: Optional[Decimal] = None,
    data: ReportingData,
    today: date,
    rules: Dict[str, Any],
) -> RoutingDecision:
    ooo = rules.get("out_of_office", {})
    use_backup = ooo.get("use_backup_approver", True)
    max_hops = int(ooo.get("max_backup_hops", 3))
    flags: List[Flag] = []

    # Specialist who gives final sign-off: the one who prepared the draft, or their backup.
    specialist_id: Optional[str] = None
    specialist_path: Tuple[str, ...] = ()
    preparer = data.approvers.get(prepared_by) if prepared_by else None
    if preparer is not None and preparer.role == SPECIALIST_ROLE:
        specialist_id, specialist_path, problem = resolve_available(prepared_by, data.approvers, today, max_hops, use_backup)
        if problem:
            flags.append(Flag(None, f"specialist routing: {problem}"))
    else:
        flags.append(Flag(None, f"prepared_by {prepared_by!r} is not a known quote specialist; assign a specialist"))

    basis = rules.get("discount_basis", "effective")
    discount = effective_discount_pct if basis == "effective" else proposed_discount_pct
    tier = select_tier(rules, {"discount_pct": discount, "net_total": net_total})
    role = tier.get("approver_role")
    if role is None:
        return RoutingDecision(tier["name"], basis, discount, None, None, None, (), specialist_id, specialist_path, tuple(flags))

    customer = data.customers.get(customer_id)
    region = customer.region if customer else None
    match_region = bool(tier.get("match_customer_region"))
    if match_region and region is None:
        flags.append(Flag(None, f"customer {customer_id} has no region; cannot pick a {role}"))
        return RoutingDecision(tier["name"], basis, discount, role, None, None, (), specialist_id, specialist_path, tuple(flags))

    required = find_approver_for_role(role, region, match_region, data.approvers)
    if required is None:
        where = f" for region {region}" if match_region else ""
        flags.append(Flag(None, f"no {role}{where} in approvers table"))
        return RoutingDecision(tier["name"], basis, discount, role, None, None, (), specialist_id, specialist_path, tuple(flags))

    approver_id, path, problem = resolve_available(required.approver_id, data.approvers, today, max_hops, use_backup)
    if problem:
        # Never fall through to "specialist only": the quote waits for a person to assign an approver.
        flags.append(Flag(None, f"approver routing: {problem}"))
    return RoutingDecision(tier["name"], basis, discount, role, required.approver_id, approver_id, path, specialist_id, specialist_path, tuple(flags))
