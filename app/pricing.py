"""Pricing (approval_rules.md rules 3-6).

3. Contract price when one exists and valid_from <= today <= valid_to, else list price.
4. Contract price exists but expired -> list price, and flag the line for the specialist.
5. proposed_discount_pct applies on top of the line price (contract or list).
6. Effective discount = 1 - (net total / total at list price).

Prices are never changed here beyond those rules; a person approves every quote.
"""
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, List, Optional, Tuple

from app.drafts import Draft
from app.reporting import ContractPrice, ReportingData

CENT = Decimal("0.01")
HUNDRED = Decimal("100")


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Flag:
    line: Optional[int]  # None = applies to the whole quote
    reason: str


@dataclass(frozen=True)
class PricedLine:
    line: int
    part_number: str
    quantity: int
    list_price: Optional[Decimal]
    unit_price: Optional[Decimal]  # contract or list, before the proposed discount
    price_source: str  # "contract" | "list" | "unpriced"
    list_total: Decimal
    net_total: Decimal


@dataclass(frozen=True)
class PricedQuote:
    draft_id: str
    lines: Tuple[PricedLine, ...]
    list_total: Decimal
    net_total: Decimal
    effective_discount_pct: Optional[Decimal]
    flags: Tuple[Flag, ...]


def select_unit_price(
    list_price: Decimal, contracts: Tuple[ContractPrice, ...], today: date
) -> Tuple[Decimal, str, Optional[str]]:
    """Return (unit_price, source, flag_reason) per rules 3 and 4."""
    valid = [c for c in contracts if c.valid_from <= today <= c.valid_to]
    if valid:
        # Several overlapping windows shouldn't happen; take the most recently started one.
        best = max(valid, key=lambda c: c.valid_from)
        return best.contract_price, "contract", None
    expired = [c for c in contracts if c.valid_to < today]
    if expired:
        last = max(expired, key=lambda c: c.valid_to)
        return list_price, "list", f"contract price expired {last.valid_to.isoformat()}; list price used"
    future = [c for c in contracts if c.valid_from > today]
    if future:
        first = min(future, key=lambda c: c.valid_from)
        return list_price, "list", f"contract price not valid until {first.valid_from.isoformat()}; list price used"
    return list_price, "list", None


def price_draft(draft: Draft, data: ReportingData, today: date, rules: Dict[str, Any]) -> PricedQuote:
    flag_expired = rules.get("pricing", {}).get("flag_expired_contract", True)
    discount_factor = 1 - draft.proposed_discount_pct / HUNDRED
    flags: List[Flag] = []
    lines: List[PricedLine] = []

    if draft.customer_id not in data.customers:
        flags.append(Flag(None, f"customer {draft.customer_id} not in reporting database; contract prices not applied"))

    for dl in draft.lines:
        product = data.products.get(dl.part_number)
        if product is None:
            # No list price to anchor on: don't guess. Leave the line out of the totals for the specialist.
            flags.append(Flag(dl.line, f"part {dl.part_number} not in reporting database; line not priced"))
            lines.append(PricedLine(dl.line, dl.part_number, dl.quantity, None, None, "unpriced", Decimal(0), Decimal(0)))
            continue

        contracts = data.contract_prices.get((draft.customer_id, dl.part_number), ())
        unit_price, source, reason = select_unit_price(product.list_price, contracts, today)
        if reason and flag_expired:
            flags.append(Flag(dl.line, reason))

        lines.append(
            PricedLine(
                line=dl.line,
                part_number=dl.part_number,
                quantity=dl.quantity,
                list_price=product.list_price,
                unit_price=unit_price,
                price_source=source,
                list_total=_money(product.list_price * dl.quantity),
                net_total=_money(unit_price * dl.quantity * discount_factor),
            )
        )

    list_total = sum((l.list_total for l in lines), Decimal(0))
    net_total = sum((l.net_total for l in lines), Decimal(0))
    effective = _money((1 - net_total / list_total) * HUNDRED) if list_total else None

    return PricedQuote(
        draft_id=draft.draft_id,
        lines=tuple(lines),
        list_total=list_total,
        net_total=net_total,
        effective_discount_pct=effective,
        flags=tuple(flags),
    )
