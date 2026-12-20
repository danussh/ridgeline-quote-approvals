"""Shared fixtures: the real sample data pack (read-only) and offline stock sources."""
import json
from datetime import datetime
from typing import List, Sequence

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from app.config import REPO_ROOT
from app.drafts import load_drafts
from app.reporting import load_reporting_data
from app.stock import StockClient, StockLookup, _parse_reading

DATA = REPO_ROOT / "data"
NOW = datetime.fromisoformat("2026-10-12T09:30:00-05:00")


class FixtureStock:
    """Serves data/stock_fixture.json like the mock API with no failures; records calls."""

    def __init__(self):
        with (DATA / "stock_fixture.json").open("r", encoding="utf-8") as f:
            self._items = json.load(f)
        self.calls: List[List[str]] = []

    def get_stock(self, part_numbers: Sequence[str]) -> StockLookup:
        self.calls.append(list(part_numbers))
        found = {p: _parse_reading(self._items[p]) for p in part_numbers if p in self._items}
        return StockLookup(found, frozenset(set(part_numbers) - set(found)))

    def close(self) -> None:
        pass


def down_stock_client(calls: list) -> StockClient:
    """A real StockClient whose every request fails to connect (stock API down)."""

    def handler(request):
        calls.append(request)
        raise httpx.ConnectError("connection refused", request=request)

    return StockClient("http://stock", max_retries=3, backoff_seconds=0.5,
                       http=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)


@pytest.fixture(scope="session")
def rules():
    return yaml.safe_load((REPO_ROOT / "rules.yaml").read_text())


@pytest.fixture(scope="session")
def data():
    return load_reporting_data(DATA / "reporting_db")


@pytest.fixture(scope="session")
def drafts():
    return load_drafts(DATA / "draft_quotes.json")


@pytest.fixture
def store(tmp_path, drafts, data, rules):
    """A fresh SQLite store holding the 10 processed sample drafts."""
    from app.pipeline import process_drafts
    from app.store import Store

    s = Store(tmp_path / "test.db")
    for r in process_drafts(drafts, data, FixtureStock(), NOW, rules):
        s.save_result(r, actor_id="system")
    return s


@pytest.fixture
def client(store):
    from app.main import app, get_store

    app.dependency_overrides[get_store] = lambda: store
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def as_user(user_id):
    return {"X-User-Id": user_id}


def approve(client, draft_id, user_id, comment="ok"):
    return client.post(f"/quotes/{draft_id}/approve", headers=as_user(user_id), json={"comment": comment})


def reject(client, draft_id, user_id, comment="no"):
    return client.post(f"/quotes/{draft_id}/reject", headers=as_user(user_id), json={"comment": comment})
