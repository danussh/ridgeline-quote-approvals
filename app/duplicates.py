"""Duplicate drafts (approval_rules.md rule 11).

A draft with the same rfq_id and the same lines as a draft received in the last
24 hours is a duplicate: no second approval request is created for it.

"Same lines" = the same multiset of (part_number, quantity, unit). Line numbers,
descriptions and extraction confidence are ignored, since a re-extraction of the
same RFQ can renumber lines or reword descriptions.
"""
from collections import Counter
from datetime import timedelta
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

from app.drafts import Draft

LineKey = FrozenSet[Tuple[Tuple[str, int, str], int]]


def line_signature(draft: Draft) -> LineKey:
    counts = Counter((l.part_number.strip().upper(), l.quantity, l.unit.strip().upper()) for l in draft.lines)
    return frozenset(counts.items())


def find_duplicate(draft: Draft, originals: Iterable[Draft], rules: Dict[str, Any]) -> Optional[str]:
    """Return the draft_id this draft duplicates, or None.

    `originals` should hold only non-duplicate drafts, so a chain of resubmissions
    always points back to the first one.
    """
    window = timedelta(hours=rules["duplicates"]["window_hours"])
    sig = line_signature(draft)
    matches = [
        o
        for o in originals
        if o.draft_id != draft.draft_id
        and o.rfq_id == draft.rfq_id
        and timedelta(0) <= draft.created_at - o.created_at <= window
        and line_signature(o) == sig
    ]
    if not matches:
        return None
    return min(matches, key=lambda o: o.created_at).draft_id


def detect_duplicates(drafts: Iterable[Draft], rules: Dict[str, Any]) -> Dict[str, Optional[str]]:
    """Map each draft_id to the draft_id it duplicates (or None), in received order."""
    result: Dict[str, Optional[str]] = {}
    originals: List[Draft] = []
    for d in sorted(drafts, key=lambda d: d.created_at):
        dup_of = find_duplicate(d, originals, rules)
        result[d.draft_id] = dup_of
        if dup_of is None:
            originals.append(d)
    return result
