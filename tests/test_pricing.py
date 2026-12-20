from datetime import date, datetime
from decimal import Decimal
from types import MappingProxyType

from app.drafts import Draft, DraftLine
from app.pricing import price_draft, select_unit_price
from app.reporting import ContractPrice, Customer, Product, ReportingData

TODAY = date(2026, 10, 12)
RULES = {"pricing": {"flag_expired_contract": True}}


def _product(pn, list_price):
    return Product(pn, "desc", "cat", "EA", Decimal(list_price), "active", None, "DAL")


def _contract(pn, price, valid_from, valid_to, customer="C1"):
    return ContractPrice(customer, pn, Decimal(price), date.fromisoformat(valid_from), date.fromisoformat(valid_to))


def _data(products, contracts=()):
    cps = {}
    for c in contracts:
        cps.setdefault((c.customer_id, c.part_number), []).append(c)
    return ReportingData(
        exported_at=datetime.fromisoformat("2026-10-11T02:00:00-05:00"),
        products=MappingProxyType({p.part_number: p for p in products}),
        customers=MappingProxyType({"C1": Customer("C1", "Acme", "West", "contract")}),
        contract_prices=MappingProxyType({k: tuple(v) for k, v in cps.items()}),
        approvers=MappingProxyType({}),
    )


def _draft(lines, discount="10"):
    return Draft(
        draft_id="DQ-1",
        rfq_id="RFQ-1",
        customer_id="C1",
        created_at=datetime.fromisoformat("2026-10-12T08:00:00-05:00"),
        prepared_by="S01",
        proposed_discount_pct=Decimal(discount),
        lines=tuple(DraftLine(i + 1, pn, "desc", qty, "EA", 0.97) for i, (pn, qty) in enumerate(lines)),
    )


def test_valid_contract_price_is_used_including_boundary_days():
    contracts = (_contract("P1", "8.00", "2026-10-12", "2026-10-12"),)
    assert select_unit_price(Decimal("10.00"), contracts, TODAY) == (Decimal("8.00"), "contract", None)


def test_no_contract_uses_list_price_without_flag():
    assert select_unit_price(Decimal("10.00"), (), TODAY) == (Decimal("10.00"), "list", None)


def test_expired_contract_uses_list_price_and_flags_line():
    data = _data([_product("P1", "10.00")], [_contract("P1", "8.00", "2025-01-01", "2025-12-31")])
    q = price_draft(_draft([("P1", 10)], discount="0"), data, TODAY, RULES)
    assert q.lines[0].unit_price == Decimal("10.00")
    assert q.lines[0].price_source == "list"
    assert len(q.flags) == 1 and q.flags[0].line == 1 and "expired" in q.flags[0].reason


def test_discount_applies_on_top_of_contract_price_and_effective_discount_uses_list_total():
    # Contract 8.00 vs list 10.00, plus 10% proposed: net 7.20/unit -> effective 28%, not 10%.
    data = _data([_product("P1", "10.00")], [_contract("P1", "8.00", "2026-01-01", "2026-12-31")])
    q = price_draft(_draft([("P1", 10)], discount="10"), data, TODAY, RULES)
    assert q.list_total == Decimal("100.00")
    assert q.net_total == Decimal("72.00")
    assert q.effective_discount_pct == Decimal("28.00")


def test_unknown_part_is_flagged_and_not_priced():
    data = _data([_product("P1", "10.00")])
    q = price_draft(_draft([("P1", 1), ("NOPE", 5)]), data, TODAY, RULES)
    assert q.lines[1].price_source == "unpriced"
    assert q.net_total == Decimal("9.00")
    assert any(f.line == 2 and "not in reporting database" in f.reason for f in q.flags)
