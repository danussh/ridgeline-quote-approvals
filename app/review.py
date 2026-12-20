"""Specialist review flags not covered by pricing or stock (approval_rules.md rules 8 and 10)."""
from datetime import datetime, timedelta
from typing import Any, Dict, List

from app.drafts import Draft
from app.pricing import Flag


def low_confidence_flags(draft: Draft, rules: Dict[str, Any]) -> List[Flag]:
    threshold = rules["specialist_review"]["min_extraction_confidence"]
    return [
        Flag(l.line, f"extraction confidence {l.extraction_confidence:.2f}")
        for l in draft.lines
        if l.extraction_confidence < threshold
    ]


def reporting_export_flags(exported_at: datetime, now: datetime, rules: Dict[str, Any]) -> List[Flag]:
    max_age = timedelta(hours=rules["specialist_review"]["max_reporting_export_age_hours"])
    age = now - exported_at
    if age > max_age:
        return [Flag(None, f"reporting data is {age.total_seconds() / 3600:.1f}h old (exported {exported_at.isoformat()}); confirm prices")]
    return []
