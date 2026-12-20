from datetime import datetime, timedelta
from decimal import Decimal

from app.drafts import Draft, DraftLine
from app.duplicates import detect_duplicates, find_duplicate

RULES = {"duplicates": {"window_hours": 24}}
T0 = datetime.fromisoformat("2026-10-12T08:00:00-05:00")


def _draft(draft_id, rfq_id="RFQ-1", lines=(("P1", 3), ("P2", 5)), at=T0):
    return Draft(
        draft_id, rfq_id, "C1", at, "S01", Decimal("10"),
        tuple(DraftLine(i + 1, pn, "desc", qty, "EA", 0.97) for i, (pn, qty) in enumerate(lines)),
    )


def test_same_rfq_and_lines_within_window_is_duplicate():
    assert find_duplicate(_draft("B", at=T0 + timedelta(hours=1)), [_draft("A")], RULES) == "A"


def test_line_order_and_numbering_do_not_matter():
    b = _draft("B", lines=(("P2", 5), ("P1", 3)), at=T0 + timedelta(minutes=5))
    assert find_duplicate(b, [_draft("A")], RULES) == "A"


def test_different_quantity_is_not_duplicate():
    b = _draft("B", lines=(("P1", 3), ("P2", 6)), at=T0 + timedelta(hours=1))
    assert find_duplicate(b, [_draft("A")], RULES) is None


def test_different_rfq_is_not_duplicate():
    assert find_duplicate(_draft("B", rfq_id="RFQ-2", at=T0 + timedelta(hours=1)), [_draft("A")], RULES) is None


def test_outside_24h_window_is_not_duplicate_and_boundary_is_inclusive():
    assert find_duplicate(_draft("B", at=T0 + timedelta(hours=24, seconds=1)), [_draft("A")], RULES) is None
    assert find_duplicate(_draft("B", at=T0 + timedelta(hours=24)), [_draft("A")], RULES) == "A"


def test_chain_of_resubmissions_points_to_first_original():
    drafts = [_draft("A"), _draft("B", at=T0 + timedelta(hours=1)), _draft("C", at=T0 + timedelta(hours=2))]
    assert detect_duplicates(drafts, RULES) == {"A": None, "B": "A", "C": "A"}
