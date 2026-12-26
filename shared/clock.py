"""Dates in Indian time, because budgets and reports follow the Indian calendar."""
from datetime import date, datetime, timedelta, timezone

INDIA = timezone(timedelta(hours=5, minutes=30))


def india_now() -> datetime:
    return datetime.now(INDIA)


def india_today() -> date:
    return india_now().date()
