"""Service configuration from environment variables (optionally via .env)."""
import os
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict

import yaml
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent

# Monday, October 12, 2026, 09:30 Central (CDT, UTC-5), per data/approval_rules.md.
DEFAULT_NOW = "2026-10-12T09:30:00-05:00"

load_dotenv(REPO_ROOT / ".env")


def _env(name: str, default: str) -> str:
    # Treat empty values (e.g. copied straight from .env.example) as unset.
    value = os.environ.get(name, "").strip()
    return value or default


def _path(name: str, default: str) -> Path:
    p = Path(_env(name, default))
    return p if p.is_absolute() else REPO_ROOT / p


def _parse_now(raw: str) -> datetime:
    now = datetime.fromisoformat(raw)
    if now.tzinfo is None:
        raise ValueError(f"NOW must include a UTC offset, got {raw!r}")
    return now


@dataclass(frozen=True)
class Settings:
    now: datetime
    rules_path: Path
    reporting_db_dir: Path
    drafts_path: Path
    database_path: Path
    output_path: Path
    stock_api_url: str
    stock_api_timeout_seconds: float
    stock_api_max_retries: int
    stock_api_backoff_seconds: float


READ_ONLY_DIR = REPO_ROOT / "data"


def _ensure_writable_outside_data(name: str, path: Path) -> None:
    # data/ is the read-only data pack (reporting export, drafts, stock fixture).
    resolved = path.resolve()
    if resolved == READ_ONLY_DIR.resolve() or READ_ONLY_DIR.resolve() in resolved.parents:
        raise ValueError(f"{name} must not be inside data/ (read-only): {path}")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings(
        now=_parse_now(_env("NOW", DEFAULT_NOW)),
        rules_path=_path("RULES_PATH", "rules.yaml"),
        reporting_db_dir=_path("REPORTING_DB_DIR", "data/reporting_db"),
        drafts_path=_path("DRAFTS_PATH", "data/draft_quotes.json"),
        database_path=_path("DATABASE_PATH", "quotes.db"),
        output_path=_path("OUTPUT_PATH", "outputs/routing_results.json"),
        stock_api_url=_env("STOCK_API_URL", "http://localhost:8080").rstrip("/"),
        stock_api_timeout_seconds=float(_env("STOCK_API_TIMEOUT_SECONDS", "2")),
        stock_api_max_retries=int(_env("STOCK_API_MAX_RETRIES", "3")),
        stock_api_backoff_seconds=float(_env("STOCK_API_BACKOFF_SECONDS", "0.5")),
    )
    _ensure_writable_outside_data("DATABASE_PATH", settings.database_path)
    _ensure_writable_outside_data("OUTPUT_PATH", settings.output_path)
    return settings


@lru_cache(maxsize=1)
def get_rules() -> Dict[str, Any]:
    with get_settings().rules_path.open() as f:
        return yaml.safe_load(f)
