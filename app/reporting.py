"""Read-only loader for the nightly reporting database export (data/reporting_db/).

Files are only ever opened for reading. Nothing in this module writes to the
reporting export or anywhere under data/.
"""
import csv
import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Dict, List, Mapping, Optional, Tuple

from app.config import get_settings


@dataclass(frozen=True)
class Product:
    part_number: str
    description: str
    category: str
    unit: str
    list_price: Decimal
    status: str
    replaced_by: Optional[str]
    primary_warehouse: str


@dataclass(frozen=True)
class Customer:
    customer_id: str
    name: str
    region: str
    pricing_tier: str


@dataclass(frozen=True)
class ContractPrice:
    customer_id: str
    part_number: str
    contract_price: Decimal
    valid_from: date
    valid_to: date


@dataclass(frozen=True)
class Approver:
    approver_id: str
    name: str
    role: str
    region: str
    backup_approver_id: Optional[str]
    out_of_office_from: Optional[date]
    out_of_office_to: Optional[date]


@dataclass(frozen=True)
class ReportingData:
    exported_at: datetime
    products: Mapping[str, Product]
    customers: Mapping[str, Customer]
    # Keyed by (customer_id, part_number); a list because a pair may have several validity windows.
    contract_prices: Mapping[Tuple[str, str], Tuple[ContractPrice, ...]]
    approvers: Mapping[str, Approver]


def _rows(path: Path) -> List[Dict[str, str]]:
    with path.open("r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _opt(value: str) -> Optional[str]:
    return value.strip() or None


def _opt_date(value: str) -> Optional[date]:
    value = value.strip()
    return date.fromisoformat(value) if value else None


def load_reporting_data(db_dir: Path) -> ReportingData:
    with (db_dir / "export_metadata.json").open("r", encoding="utf-8") as f:
        metadata = json.load(f)
    exported_at = datetime.fromisoformat(metadata["exported_at"])

    products = {
        r["part_number"]: Product(
            part_number=r["part_number"],
            description=r["description"],
            category=r["category"],
            unit=r["unit"],
            list_price=Decimal(r["list_price"]),
            status=r["status"],
            replaced_by=_opt(r["replaced_by"]),
            primary_warehouse=r["primary_warehouse"],
        )
        for r in _rows(db_dir / "products.csv")
    }

    customers = {
        r["customer_id"]: Customer(
            customer_id=r["customer_id"],
            name=r["name"],
            region=r["region"],
            pricing_tier=r["pricing_tier"],
        )
        for r in _rows(db_dir / "customers.csv")
    }

    contract_prices: Dict[Tuple[str, str], List[ContractPrice]] = {}
    for r in _rows(db_dir / "contract_prices.csv"):
        cp = ContractPrice(
            customer_id=r["customer_id"],
            part_number=r["part_number"],
            contract_price=Decimal(r["contract_price"]),
            valid_from=date.fromisoformat(r["valid_from"]),
            valid_to=date.fromisoformat(r["valid_to"]),
        )
        contract_prices.setdefault((cp.customer_id, cp.part_number), []).append(cp)

    approvers = {
        r["approver_id"]: Approver(
            approver_id=r["approver_id"],
            name=r["name"],
            role=r["role"],
            region=r["region"],
            backup_approver_id=_opt(r["backup_approver_id"]),
            out_of_office_from=_opt_date(r["out_of_office_from"]),
            out_of_office_to=_opt_date(r["out_of_office_to"]),
        )
        for r in _rows(db_dir / "approvers.csv")
    }

    # Read-only views so callers can't mutate the snapshot in memory either.
    return ReportingData(
        exported_at=exported_at,
        products=MappingProxyType(products),
        customers=MappingProxyType(customers),
        contract_prices=MappingProxyType({k: tuple(v) for k, v in contract_prices.items()}),
        approvers=MappingProxyType(approvers),
    )


@lru_cache(maxsize=1)
def get_reporting_data() -> ReportingData:
    return load_reporting_data(get_settings().reporting_db_dir)
