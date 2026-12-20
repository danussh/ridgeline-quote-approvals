"""Read-only loader for draft quotes produced by the extraction team."""
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class DraftLine:
    line: int
    part_number: str
    description: str
    quantity: int
    unit: str
    extraction_confidence: float


@dataclass(frozen=True)
class Draft:
    draft_id: str
    rfq_id: str
    customer_id: str
    created_at: datetime
    prepared_by: str
    proposed_discount_pct: Decimal
    lines: Tuple[DraftLine, ...]
    note: Optional[str] = None


def parse_draft(raw: Dict[str, Any]) -> Draft:
    return Draft(
        draft_id=raw["draft_id"],
        rfq_id=raw["rfq_id"],
        customer_id=raw["customer_id"],
        created_at=datetime.fromisoformat(raw["created_at"]),
        prepared_by=raw["prepared_by"],
        # str() first so 8 or 7.5 become exact Decimals, not float approximations.
        proposed_discount_pct=Decimal(str(raw["proposed_discount_pct"])),
        lines=tuple(
            DraftLine(
                line=l["line"],
                part_number=l["part_number"],
                description=l["description"],
                quantity=l["quantity"],
                unit=l["unit"],
                extraction_confidence=l["extraction_confidence"],
            )
            for l in raw["lines"]
        ),
        note=raw.get("note"),
    )


def load_drafts(path: Path) -> List[Draft]:
    with path.open("r", encoding="utf-8") as f:
        return [parse_draft(d) for d in json.load(f)["drafts"]]
