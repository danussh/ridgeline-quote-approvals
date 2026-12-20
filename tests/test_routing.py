from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from types import MappingProxyType

import pytest
import yaml

from app.config import REPO_ROOT
from app.reporting import Approver, Customer, ReportingData
from app.routing import resolve_available, route_quote, validate_rules

TODAY = date(2026, 10, 12)
RULES = yaml.safe_load((REPO_ROOT / "rules.yaml").read_text())
OUT = (date(2026, 10, 12), date(2026, 10, 16))


def _approver(aid, role, region, backup, out=(None, None)):
    return Approver(aid, aid, role, region, backup, out[0], out[1])


# Mirrors data/reporting_db/approvers.csv: U02 (Central) is out of office this week.
APPROVERS = {
    "U01": _approver("U01", "regional_manager", "West", "U04"),
    "U02": _approver("U02", "regional_manager", "Central", "U04", OUT),
    "U03": _approver("U03", "regional_manager", "East", "U04"),
    "U04": _approver("U04", "sales_operations_director", "ALL", "U05"),
    "U05": _approver("U05", "vp_sales", "ALL", None),
    "S01": _approver("S01", "quote_specialist", "ALL", "S02"),
    "S02": _approver("S02", "quote_specialist", "ALL", "S03"),
    "S03": _approver("S03", "quote_specialist", "ALL", "S01"),
}
CUSTOMERS = {
    "CW": Customer("CW", "West Co", "West", "contract"),
    "CC": Customer("CC", "Central Co", "Central", "contract"),
}


def _data(approvers=APPROVERS):
    return ReportingData(
        exported_at=datetime.fromisoformat("2026-10-11T02:00:00-05:00"),
        products=MappingProxyType({}),
        customers=MappingProxyType(CUSTOMERS),
        contract_prices=MappingProxyType({}),
        approvers=MappingProxyType(approvers),
    )


def _route(discount, net, customer="CW", prepared_by="S01", approvers=APPROVERS, rules=RULES):
    return route_quote(
        customer_id=customer,
        prepared_by=prepared_by,
        effective_discount_pct=None if discount is None else Decimal(str(discount)),
        net_total=None if net is None else Decimal(str(net)),
        data=_data(approvers),
        today=TODAY,
        rules=rules,
    )


# --- one test per tier -------------------------------------------------------

def test_tier_specialist_only_at_15_pct_and_under_25k():
    d = _route(15, "24999.99")
    assert d.tier == "specialist_only" and d.approver_id is None and not d.needs_approver
    assert d.specialist_id == "S01"


def test_tier_regional_manager_for_discount_over_15():
    d = _route("15.01", 1000)
    assert (d.tier, d.approver_id) == ("regional_manager", "U01")


def test_tier_regional_manager_for_net_total_25k_or_more_even_with_low_discount():
    d = _route(5, 25000)
    assert (d.tier, d.approver_id) == ("regional_manager", "U01")


def test_tier_regional_manager_at_exactly_25_pct():
    assert _route(25, 1000).tier == "regional_manager"


def test_tier_vp_for_discount_over_25():
    d = _route("25.01", 1000)
    assert (d.tier, d.approver_id) == ("vp_sales", "U05")


def test_regional_manager_is_picked_by_customer_region():
    assert _route(20, 1000, customer="CW").required_approver_id == "U01"
    assert _route(20, 1000, customer="CC").required_approver_id == "U02"


# --- backups -----------------------------------------------------------------

def test_out_of_office_regional_manager_routes_to_backup():
    d = _route(20, 1000, customer="CC")
    assert d.required_approver_id == "U02"
    assert d.approver_id == "U04"
    assert d.approver_path == ("U02", "U04")
    assert d.flags == ()


def test_backup_chain_is_followed_when_backup_is_also_out():
    approvers = dict(APPROVERS, U04=replace(APPROVERS["U04"], out_of_office_from=OUT[0], out_of_office_to=OUT[1]))
    d = _route(20, 1000, customer="CC", approvers=approvers)
    assert d.approver_id == "U05" and d.approver_path == ("U02", "U04", "U05")


def test_out_of_office_dates_are_inclusive():
    a = APPROVERS["U02"]
    assert resolve_available("U02", APPROVERS, date(2026, 10, 16), 3)[0] == "U04"
    assert resolve_available("U02", APPROVERS, date(2026, 10, 17), 3)[0] == "U02"
    assert resolve_available("U02", APPROVERS, date(2026, 10, 11), 3)[0] == "U02"
    assert a.out_of_office_to == date(2026, 10, 16)


def test_nobody_available_is_flagged_not_downgraded_to_specialist_only():
    approvers = {k: replace(v, out_of_office_from=OUT[0], out_of_office_to=OUT[1]) for k, v in APPROVERS.items()}
    d = _route(30, 1000, approvers=approvers)
    assert d.needs_approver and d.approver_id is None
    assert any("out of office with no backup" in f.reason for f in d.flags)
    # Specialists form a loop S01 -> S02 -> S03 -> S01 when all are out.
    assert d.specialist_id is None
    assert any("loops back" in f.reason for f in d.flags)


def test_max_backup_hops_is_respected():
    assert resolve_available("U02", APPROVERS, TODAY, max_hops=0)[0] is None


def test_out_of_office_specialist_routes_to_backup_specialist():
    approvers = dict(APPROVERS, S01=replace(APPROVERS["S01"], out_of_office_from=OUT[0], out_of_office_to=OUT[1]))
    d = _route(5, 100, approvers=approvers)
    assert d.specialist_id == "S02" and d.specialist_path == ("S01", "S02")


# --- fail-safe behaviour -----------------------------------------------------

def test_unknown_amounts_escalate_to_the_top_tier():
    assert _route(None, None).tier == "vp_sales"


def test_thresholds_come_from_rules_yaml():
    rules = yaml.safe_load((REPO_ROOT / "rules.yaml").read_text())
    rules["approval_tiers"][1]["when_any"][0]["value"] = 10  # regional manager above 10%
    assert _route(12, 1000, rules=rules).tier == "regional_manager"
    assert _route(12, 1000).tier == "specialist_only"


def test_validate_rules_accepts_repo_rules_and_rejects_bad_ones():
    validate_rules(RULES)
    bad = yaml.safe_load((REPO_ROOT / "rules.yaml").read_text())
    bad["approval_tiers"][0]["when_any"][0]["op"] = "greater"
    with pytest.raises(ValueError, match="unknown op"):
        validate_rules(bad)
    no_default = yaml.safe_load((REPO_ROOT / "rules.yaml").read_text())
    no_default["approval_tiers"].pop()
    with pytest.raises(ValueError, match="default"):
        validate_rules(no_default)


def test_validate_rules_rejects_unknown_discount_basis():
    bad = dict(RULES, discount_basis="gross")
    with pytest.raises(ValueError, match="discount_basis"):
        validate_rules(bad)


def test_proposed_basis_with_missing_proposed_discount_escalates():
    assert _route(5, 1000, rules=dict(RULES, discount_basis="proposed")).tier == "vp_sales"
