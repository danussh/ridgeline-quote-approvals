"""Process draft quotes: duplicates -> pricing -> stock -> review flags -> routing.

Run on the sample drafts:  python -m app.pipeline
Writes outputs/routing_results.json and stores quotes + audit entries in SQLite.
Nothing is written to SAP or to data/.
"""
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence

from app.drafts import Draft
from app.duplicates import detect_duplicates
from app.pricing import Flag, PricedQuote, price_draft
from app.reporting import ReportingData
from app.review import low_confidence_flags, reporting_export_flags
from app.routing import RoutingDecision, route_quote
from app.stock import StockLookup, stock_flags

SPECIALIST_ONLY = "specialist_only"
APPROVER_REQUIRED = "approver_required"
DUPLICATE = "duplicate"


class StockSource(Protocol):
    def get_stock(self, part_numbers: Sequence[str]) -> StockLookup: ...


@dataclass(frozen=True)
class QuoteResult:
    draft: Draft
    status: str
    duplicate_of: Optional[str]
    priced: Optional[PricedQuote]
    routing: Optional[RoutingDecision]
    flags: List[Flag]

    def to_output(self) -> Dict[str, Any]:
        """One object in outputs/routing_results.json (challenge Deliverable 1)."""
        return {
            "draft_id": self.draft.draft_id,
            "status": self.status,
            "net_total": _num(self.priced.net_total) if self.priced else None,
            "effective_discount_pct": _num(self.priced.effective_discount_pct) if self.priced else None,
            "approver_id": self.routing.approver_id if self.routing else None,
            "specialist_review_flags": [{"line": f.line, "reason": f.reason} for f in self.flags],
            "duplicate_of": self.duplicate_of,
        }


def _num(value: Optional[Decimal]) -> Optional[float]:
    return None if value is None else float(value)


def process_drafts(
    drafts: Sequence[Draft],
    data: ReportingData,
    stock: StockSource,
    now: datetime,
    rules: Dict[str, Any],
) -> List[QuoteResult]:
    """Return one result per draft, in input order."""
    duplicates = detect_duplicates(drafts, rules)
    export_flags = reporting_export_flags(data.exported_at, now, rules)
    results: List[QuoteResult] = []

    for d in drafts:
        if duplicates[d.draft_id]:
            # Rule 11: no second approval request, so no pricing, stock calls or routing.
            results.append(QuoteResult(d, DUPLICATE, duplicates[d.draft_id], None, None, []))
            continue

        priced = price_draft(d, data, now.date(), rules)
        lookup = stock.get_stock([l.part_number for l in d.lines])
        routing = route_quote(
            customer_id=d.customer_id,
            prepared_by=d.prepared_by,
            effective_discount_pct=priced.effective_discount_pct,
            net_total=priced.net_total,
            proposed_discount_pct=d.proposed_discount_pct,
            data=data,
            today=now.date(),
            rules=rules,
        )
        flags = (
            low_confidence_flags(d, rules)
            + list(priced.flags)
            + stock_flags(d, lookup, now, rules)
            + export_flags
            + list(routing.flags)
        )
        status = APPROVER_REQUIRED if routing.needs_approver else SPECIALIST_ONLY
        results.append(QuoteResult(d, status, None, priced, routing, flags))
    return results


def write_output(results: Sequence[QuoteResult], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump([r.to_output() for r in results], f, indent=2)
        f.write("\n")


def main() -> None:
    from app import clock
    from app.config import get_rules, get_settings
    from app.drafts import load_drafts
    from app.reporting import get_reporting_data
    from app.routing import validate_rules
    from app.stock import StockClient
    from app.store import Store

    settings, rules = get_settings(), get_rules()
    validate_rules(rules)
    client = StockClient.from_settings(settings)
    try:
        results = process_drafts(load_drafts(settings.drafts_path), get_reporting_data(), client, clock.now(), rules)
    finally:
        client.close()
    write_output(results, settings.output_path)
    store = Store(settings.database_path)
    for r in results:
        store.save_result(r, actor_id="system")
    for r in results:
        o = r.to_output()
        print(f"{o['draft_id']}  {o['status']:17} approver={o['approver_id'] or '-':4} net={o['net_total']} "
              f"eff={o['effective_discount_pct']} dup={o['duplicate_of'] or '-'} flags={len(o['specialist_review_flags'])}")
    print(f"wrote {settings.output_path}")


if __name__ == "__main__":
    main()
