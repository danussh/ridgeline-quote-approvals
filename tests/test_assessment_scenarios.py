"""Approval-rule scenarios required by the assessment, run through the full pipeline.

Checklist: each tier, exact 15% / 25% / $25,000 edges, backup approver, duplicate,
stock API down, low-confidence lines, stale stock, stale reporting export, expired
contract price, and the exact routing_results.json shape for all 10 sample drafts.
"""
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import MappingProxyType

import pytest

from app.drafts import Draft, DraftLine
from app.pipeline import APPROVER_REQUIRED, DUPLICATE, SPECIALIST_ONLY, process_drafts
from app.reporting import Product
from app.routing import route_quote
from tests.conftest import NOW, FixtureStock, down_stock_client


def _run(drafts, data, rules, stock=None, now=NOW):
    return {r.draft.draft_id: r for r in process_drafts(drafts, data, stock or FixtureStock(), now, rules)}


def _reasons(result):
    return [(f.line, f.reason) for f in result.flags]


# --- Expected routing for every sample draft --------------------------------

EXPECTED = {
    # draft_id: (status, approver_id, net_total, effective_discount_pct, duplicate_of)
    "DQ-24101": (SPECIALIST_ONLY, None, 435.23, 8.00, None),
    "DQ-24102": (APPROVER_REQUIRED, "U01", 132.46, 18.00, None),
    "DQ-24103": (APPROVER_REQUIRED, "U05", 728.80, 26.22, None),
    "DQ-24104": (APPROVER_REQUIRED, "U05", 2191.00, 30.00, None),
    "DQ-24105": (SPECIALIST_ONLY, None, 471.20, 5.00, None),
    "DQ-24106": (APPROVER_REQUIRED, "U04", 47652.00, 5.00, None),
    "DQ-24107": (APPROVER_REQUIRED, "U01", 456.54, 15.38, None),
    "DQ-24108": (SPECIALIST_ONLY, None, 1517.40, 10.00, None),
    "DQ-24109": (APPROVER_REQUIRED, "U04", 1409.86, 18.36, None),
    "DQ-24110": (DUPLICATE, None, None, None, "DQ-24102"),
}


def test_all_sample_drafts_route_as_expected(drafts, data, rules):
    results = process_drafts(drafts, data, FixtureStock(), NOW, rules)
    assert [r.draft.draft_id for r in results] == list(EXPECTED)  # same order as draft_quotes.json
    for r in results:
        o = r.to_output()
        assert (o["status"], o["approver_id"], o["net_total"], o["effective_discount_pct"], o["duplicate_of"]) == EXPECTED[r.draft.draft_id], r.draft.draft_id


def test_output_object_matches_deliverable_format(drafts, data, rules):
    for r in process_drafts(drafts, data, FixtureStock(), NOW, rules):
        o = r.to_output()
        assert list(o) == ["draft_id", "status", "net_total", "effective_discount_pct",
                           "approver_id", "specialist_review_flags", "duplicate_of"]
        assert o["status"] in (SPECIALIST_ONLY, APPROVER_REQUIRED, DUPLICATE)
        for key in ("net_total", "effective_discount_pct"):
            assert o[key] is None or round(o[key], 2) == o[key]
        assert all(set(f) == {"line", "reason"} for f in o["specialist_review_flags"])


# --- Tiers and exact edges (real approvers.csv; West customer C1002 -> U01) --

def _route(data, rules, discount, net, customer="C1002"):
    return route_quote(customer_id=customer, prepared_by="S01", effective_discount_pct=Decimal(discount),
                       net_total=Decimal(net), data=data, today=NOW.date(), rules=rules)


@pytest.mark.parametrize("discount, net, tier, approver", [
    ("15.00", "24999.99", "specialist_only", None),   # 15% or less AND under $25k
    ("15.01", "1000.00", "regional_manager", "U01"),  # just over 15%
    ("5.00", "25000.00", "regional_manager", "U01"),  # exactly $25,000 is "or more"
    ("25.00", "1000.00", "regional_manager", "U01"),  # 25% is still "up to 25%"
    ("25.01", "1000.00", "vp_sales", "U05"),          # just over 25%
    ("30.00", "50000.00", "vp_sales", "U05"),         # VP wins over the $25k condition
])
def test_tier_edges(data, rules, discount, net, tier, approver):
    d = _route(data, rules, discount, net)
    assert (d.tier, d.approver_id) == (tier, approver)


def _synthetic(data, list_price, qty, discount):
    """One-line draft for a product with a known list price and no contract price."""
    product = Product("TEST1", "test", "test", "EA", Decimal(list_price), "active", None, "DAL")
    data = replace(data, products=MappingProxyType(dict(data.products, TEST1=product)))
    draft = Draft("DQ-T", "RFQ-T", "C1002", NOW - timedelta(hours=1), "S01", Decimal(discount),
                  (DraftLine(1, "TEST1", "test", qty, "EA", 0.99),))
    return draft, data


@pytest.mark.parametrize("list_price, qty, discount, status", [
    ("100.00", 1, "15", SPECIALIST_ONLY),       # effective exactly 15.00%
    ("100.00", 1, "15.01", APPROVER_REQUIRED),  # 15.01%
    ("100.00", 1, "25", APPROVER_REQUIRED),     # exactly 25.00% -> regional manager, not VP
    ("29411.77", 1, "15", APPROVER_REQUIRED),   # net 25,000.00 exactly at 15% -> regional manager
    ("29411.75", 1, "15", SPECIALIST_ONLY),     # net 24,999.99 at 15%
])
def test_edges_end_to_end_through_pricing(data, rules, list_price, qty, discount, status):
    draft, data = _synthetic(data, list_price, qty, discount)
    r = process_drafts([draft], data, FixtureStock(), NOW, rules)[0]
    assert r.status == status, (r.priced.net_total, r.priced.effective_discount_pct)


def test_25_pct_goes_to_regional_manager_and_25_01_to_vp_end_to_end(data, rules):
    for discount, approver in (("25", "U01"), ("25.01", "U05")):
        draft, d = _synthetic(data, "100.00", 1, discount)
        assert process_drafts([draft], d, FixtureStock(), NOW, rules)[0].routing.approver_id == approver


# --- Backup approver ----------------------------------------------------------

def test_out_of_office_regional_manager_routes_to_backup(drafts, data, rules):
    # C1010 is Central; Central RM U02 is out 2026-10-12..16; backup is U04.
    r = _run(drafts, data, rules)["DQ-24109"]
    assert r.routing.required_approver_id == "U02"
    assert r.routing.approver_path == ("U02", "U04")
    assert r.to_output()["approver_id"] == "U04"


def test_backup_not_used_once_manager_is_back(drafts, data, rules):
    r = _run(drafts, data, rules, now=datetime.fromisoformat("2026-10-19T09:30:00-05:00"))["DQ-24109"]
    assert r.routing.approver_id == "U02"


# --- Duplicates ---------------------------------------------------------------

def test_duplicate_draft_gets_no_approval_request_and_no_stock_call(drafts, data, rules):
    stock = FixtureStock()
    r = _run(drafts, data, rules, stock)["DQ-24110"]
    o = r.to_output()
    assert o["status"] == DUPLICATE and o["duplicate_of"] == "DQ-24102"
    assert o["approver_id"] is None and r.routing is None
    assert len(stock.calls) == 9  # one per non-duplicate draft


def test_same_rfq_after_24h_is_a_new_quote(drafts, data, rules):
    original = next(d for d in drafts if d.draft_id == "DQ-24102")
    late = replace(original, draft_id="DQ-LATE", created_at=original.created_at + timedelta(hours=24, minutes=1))
    r = _run([original, late], data, rules)["DQ-LATE"]
    assert r.status == APPROVER_REQUIRED and r.duplicate_of is None


# --- Stock API down -----------------------------------------------------------

def test_stock_api_down_marks_stock_unavailable_without_blocking(drafts, data, rules):
    calls = []
    results = _run(drafts, data, rules, stock=down_stock_client(calls))
    assert len(calls) == 9 * 4  # 9 non-duplicate drafts x (1 try + 3 retries)
    for draft_id, (status, approver, net, eff, dup) in EXPECTED.items():
        r = results[draft_id]
        # Pricing and routing still happen: nothing is blocked or guessed.
        assert (r.status, r.to_output()["approver_id"]) == (status, approver)
        if status != DUPLICATE:
            assert (None, "stock unavailable after retries") in _reasons(r)
            assert not any("out of stock" in reason or "old" in reason for _, reason in _reasons(r))


# --- Specialist review flags -------------------------------------------------

def test_low_confidence_lines_are_flagged_below_085_only(drafts, data, rules):
    results = _run(drafts, data, rules)
    assert (3, "extraction confidence 0.62") in _reasons(results["DQ-24105"])
    assert (3, "extraction confidence 0.79") in _reasons(results["DQ-24109"])
    assert not any(line == 2 for line, _ in _reasons(results["DQ-24105"]))  # 0.91
    assert not any("confidence" in reason for _, reason in _reasons(results["DQ-24103"]))  # 0.88


def test_low_confidence_still_goes_to_specialist_first_even_when_specialist_only(drafts, data, rules):
    r = _run(drafts, data, rules)["DQ-24105"]
    assert r.status == SPECIALIST_ONLY and r.flags


def test_stock_flags_from_api(drafts, data, rules):
    results = _run(drafts, data, rules)
    assert (3, "part RL120374 not found in stock API") in _reasons(results["DQ-24103"])
    assert (1, "part RL110322 out of stock in all warehouses") in _reasons(results["DQ-24108"])
    assert any(line == 1 and "49.5h old" in reason for line, reason in _reasons(results["DQ-24104"]))


def test_expired_contract_is_flagged_and_list_price_used(drafts, data, rules):
    r = _run(drafts, data, rules)["DQ-24107"]
    assert (1, "contract price expired 2025-12-31; list price used") in _reasons(r)
    assert r.priced.lines[0].unit_price == Decimal("8.40")


def test_reporting_export_older_than_36h_flags_every_quote(drafts, data, rules):
    exported = data.exported_at  # 2026-10-11 02:00 CDT
    at_limit = _run(drafts, data, rules, now=exported + timedelta(hours=36))
    past_limit = _run(drafts, data, rules, now=exported + timedelta(hours=36, minutes=1))
    assert not any("reporting data" in reason for r in at_limit.values() for _, reason in _reasons(r))
    for r in past_limit.values():
        if r.status != DUPLICATE:
            assert any(line is None and "reporting data is 36.0h old" in reason for line, reason in _reasons(r))


def test_sample_export_is_fresh_at_configured_now(drafts, data, rules):
    # 31.5h old at 2026-10-12 09:30 -> no export flag.
    assert not any("reporting data" in reason for r in _run(drafts, data, rules).values() for _, reason in _reasons(r))


# --- discount_basis: effective (rule 6, default) vs proposed ------------------

def test_default_basis_is_effective(rules):
    assert rules["discount_basis"] == "effective"


def test_proposed_basis_routes_on_proposed_discount(drafts, data, rules):
    proposed_rules = dict(rules, discount_basis="proposed")
    results = _run(drafts, data, proposed_rules)
    changed = {
        "DQ-24103": (APPROVER_REQUIRED, "U04"),  # proposed 22% -> Central RM (U02 out -> U04), not VP
        "DQ-24107": (SPECIALIST_ONLY, None),     # proposed 12% -> no manager, despite 15.38% off list
    }
    for draft_id, (status, approver, net, eff, dup) in EXPECTED.items():
        r = results[draft_id]
        o = r.to_output()
        assert (o["status"], o["approver_id"]) == changed.get(draft_id, (status, approver)), draft_id
        # The reported effective discount is unchanged; only the routing basis differs.
        assert o["effective_discount_pct"] == eff
    assert results["DQ-24103"].routing.discount_pct_used == Decimal("22")


@pytest.mark.parametrize("proposed, tier", [("15", "specialist_only"), ("15.01", "regional_manager"),
                                            ("25", "regional_manager"), ("25.01", "vp_sales")])
def test_proposed_basis_edges(data, rules, proposed, tier):
    d = route_quote(customer_id="C1002", prepared_by="S01", effective_discount_pct=Decimal("0"),
                    net_total=Decimal("1000"), proposed_discount_pct=Decimal(proposed),
                    data=data, today=NOW.date(), rules=dict(rules, discount_basis="proposed"))
    assert d.tier == tier
