"""The only source of "current time" in the service.

Never call datetime.now()/utcnow()/date.today() elsewhere: the policy is evaluated
as of a configured instant (NOW env var), which keeps runs and tests reproducible.
"""
from datetime import date, datetime

from app.config import get_settings


def now() -> datetime:
    return get_settings().now


def today() -> date:
    # The service's local date, in NOW's own offset (Central for the sample data).
    return now().date()
