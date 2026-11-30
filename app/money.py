"""Convert USD amounts at order boundaries to integer cents."""

from decimal import Decimal, ROUND_HALF_UP


def order_total_cents(quantity: float, unit_price: float) -> int:
    total = Decimal(str(quantity)) * Decimal(str(unit_price))
    return int((total * 100).to_integral_value(rounding=ROUND_HALF_UP))
