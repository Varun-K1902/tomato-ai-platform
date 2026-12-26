"""Money as whole numbers. 1 rupee = 1,000,000,000 nano rupees, so adding never loses precision."""
from decimal import ROUND_HALF_UP, Decimal

from shared import settings

NANO_PER_RUPEE = 1_000_000_000
TOKENS_PER_PRICE_UNIT = 1_000_000


def rupees_to_nano(rupees: float) -> int:
    return int(Decimal(str(rupees)) * NANO_PER_RUPEE)


def nano_to_rupees(nano: int) -> float:
    return float(Decimal(nano) / NANO_PER_RUPEE)


def token_cost_nano(prompt_tokens: int, completion_tokens: int, input_usd: str, output_usd: str) -> int:
    """Cost of one call. Prices are in US dollars per one million tokens."""
    usd = prompt_tokens * Decimal(str(input_usd)) + completion_tokens * Decimal(str(output_usd))
    nano = usd / TOKENS_PER_PRICE_UNIT * Decimal(settings.USD_TO_INR) * NANO_PER_RUPEE
    return int(nano.to_integral_value(rounding=ROUND_HALF_UP))
