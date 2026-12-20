"""Client for the read-only Ridgeline stock API (data/stock_api.md).

Every call has a timeout and is retried with exponential backoff on 503s, timeouts
and connection errors. When retries are exhausted the parts are reported as
"unavailable": the quote carries on with a specialist flag, it is never blocked
and stock is never guessed.
"""
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence

import httpx

from app.config import Settings
from app.drafts import Draft
from app.pricing import Flag

MAX_PARTS_PER_REQUEST = 50  # API limit for GET /v1/stock?part_numbers=
MAX_RETRY_AFTER_SECONDS = 5.0  # cap on the server's retry_after_seconds hint


@dataclass(frozen=True)
class StockReading:
    part_number: str
    warehouses: Mapping[str, int]
    as_of: datetime

    @property
    def total(self) -> int:
        return sum(self.warehouses.values())


@dataclass(frozen=True)
class StockLookup:
    readings: Mapping[str, StockReading] = field(default_factory=dict)
    not_found: FrozenSet[str] = frozenset()
    # Parts whose stock could not be read after all retries.
    unavailable: FrozenSet[str] = frozenset()
    errors: Sequence[str] = ()


class StockAPIError(Exception):
    def __init__(self, message: str, retryable: bool, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


class StockClient:
    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 2.0,
        max_retries: int = 3,
        backoff_seconds: float = 0.5,
        http: Optional[httpx.Client] = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self._http = http or httpx.Client(timeout=timeout_seconds)
        self._sleep = sleep

    @classmethod
    def from_settings(cls, settings: Settings) -> "StockClient":
        return cls(
            settings.stock_api_url,
            timeout_seconds=settings.stock_api_timeout_seconds,
            max_retries=settings.stock_api_max_retries,
            backoff_seconds=settings.stock_api_backoff_seconds,
        )

    def close(self) -> None:
        self._http.close()

    def get_stock(self, part_numbers: Sequence[str]) -> StockLookup:
        unique = list(dict.fromkeys(part_numbers))
        readings: Dict[str, StockReading] = {}
        not_found: set = set()
        unavailable: set = set()
        errors: List[str] = []

        for i in range(0, len(unique), MAX_PARTS_PER_REQUEST):
            chunk = unique[i : i + MAX_PARTS_PER_REQUEST]
            try:
                body = self._get_with_retry("/v1/stock", {"part_numbers": ",".join(chunk)})
                for item in body.get("items", []):
                    r = _parse_reading(item)
                    readings[r.part_number] = r
                not_found.update(body.get("not_found", []))
                # Anything the API neither returned nor listed as not found is unknown, not "in stock".
                unavailable.update(set(chunk) - set(readings) - not_found)
            except StockAPIError as e:
                unavailable.update(chunk)
                errors.append(str(e))

        return StockLookup(readings, frozenset(not_found), frozenset(unavailable), tuple(errors))

    def _get_with_retry(self, path: str, params: Dict[str, str]) -> Dict[str, Any]:
        attempts = self.max_retries + 1
        last: Optional[StockAPIError] = None
        for attempt in range(attempts):
            try:
                return self._get(path, params)
            except StockAPIError as e:
                last = e
                if not e.retryable or attempt == attempts - 1:
                    break
                delay = self.backoff_seconds * (2 ** attempt)
                if e.retry_after is not None:
                    delay = max(delay, min(e.retry_after, MAX_RETRY_AFTER_SECONDS))
                self._sleep(delay)
        assert last is not None
        raise StockAPIError(f"stock API failed after {attempt + 1} attempt(s): {last}", retryable=False)

    def _get(self, path: str, params: Dict[str, str]) -> Dict[str, Any]:
        try:
            resp = self._http.get(self.base_url + path, params=params)
        except httpx.TimeoutException as e:
            raise StockAPIError(f"timeout: {e.__class__.__name__}", retryable=True)
        except httpx.TransportError as e:
            raise StockAPIError(f"connection error: {e.__class__.__name__}", retryable=True)

        if resp.status_code == 200:
            try:
                return resp.json()
            except ValueError:
                raise StockAPIError("invalid JSON in 200 response", retryable=True)
        if resp.status_code in (429, 502, 503, 504):
            retry_after = None
            try:
                retry_after = float(resp.json().get("retry_after_seconds"))
            except (ValueError, TypeError, AttributeError):
                pass
            raise StockAPIError(f"HTTP {resp.status_code}", retryable=True, retry_after=retry_after)
        raise StockAPIError(f"HTTP {resp.status_code}: {resp.text[:200]}", retryable=False)


def _parse_reading(item: Dict[str, Any]) -> StockReading:
    return StockReading(
        part_number=item["part_number"],
        warehouses={k: int(v) for k, v in item["warehouses"].items()},
        as_of=datetime.fromisoformat(item["as_of"]),
    )


def stock_flags(draft: Draft, lookup: StockLookup, now: datetime, rules: Dict[str, Any]) -> List[Flag]:
    """Specialist flags from stock data (approval_rules.md rules 9 and 10, stock part)."""
    cfg = rules["specialist_review"]
    max_age = timedelta(hours=cfg["max_stock_age_hours"])
    flags: List[Flag] = []

    unavailable_lines = [l.line for l in draft.lines if l.part_number in lookup.unavailable]
    if unavailable_lines:
        if len(unavailable_lines) == len(draft.lines):
            flags.append(Flag(None, "stock unavailable after retries"))
        else:
            flags.extend(Flag(n, "stock unavailable after retries") for n in unavailable_lines)

    for l in draft.lines:
        if l.part_number in lookup.not_found and cfg.get("flag_part_not_found_in_stock_api", True):
            flags.append(Flag(l.line, f"part {l.part_number} not found in stock API"))
            continue
        reading = lookup.readings.get(l.part_number)
        if reading is None:
            continue
        if reading.total == 0 and cfg.get("flag_out_of_stock_all_warehouses", True):
            flags.append(Flag(l.line, f"part {l.part_number} out of stock in all warehouses"))
        age = now - reading.as_of
        if age > max_age:
            flags.append(Flag(l.line, f"stock reading is {age.total_seconds() / 3600:.1f}h old (as of {reading.as_of.isoformat()})"))
    return flags
