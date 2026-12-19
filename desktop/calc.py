"""Bill totals, exactly as the KhataShop web app calculates them (app/services/billing.py).

The sync service recalculates every offline bill with the web app's own code and refuses
it if the total differs, so this file must stay in step with the web app
(tests/test_desktop.py compares the two).

  * GST per line: round2(line total x GST%)
  * CGST = SGST = round2(total GST / 2)
  * Service charge = subtotal x service % rounded to whole rupees
  * Container charge = % of subtotal or a fixed amount (pickup / delivery only)
  * Grand total = everything, rounded to whole rupees (half up); the difference is the round-off
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

ZERO = Decimal("0")
TWO_PLACES = Decimal("0.01")
MAX_LINES = 200
MAX_QUANTITY = 999
ITEM_NAME_MAX = 40
ORDER_TYPES = {1: "Dine-in", 2: "Pickup", 3: "Delivery"}


def round2(value) -> Decimal:
    return Decimal(str(value)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


@dataclass
class Line:
    item_id: int
    name: str
    rate: Decimal
    quantity: int
    gst_percent: Decimal
    total: Decimal = field(init=False)
    gst_amount: Decimal = field(init=False)

    def __post_init__(self):
        self.rate = round2(self.rate)
        self.gst_percent = Decimal(str(self.gst_percent))
        self.total = round2(self.rate * self.quantity)
        self.gst_amount = round2(self.total * self.gst_percent / 100)


@dataclass
class Totals:
    lines: list
    subtotal: Decimal
    cgst: Decimal
    sgst: Decimal
    service_cost: Decimal
    container_charges: Decimal
    round_off: Decimal
    grand_total: Decimal
    total_quantity: int


def container_amount(subtotal: Decimal, mode, value) -> Decimal:
    if not mode or subtotal <= 0:
        return ZERO
    value = max(ZERO, Decimal(str(value)))
    if mode == "percent":
        return round2(subtotal * value / 100)
    if mode == "amount":
        return round2(value)
    raise ValueError(f"Unknown container charge mode: {mode}")


def calculate(lines: list, service_percent=ZERO, container_mode=None, container_value=ZERO) -> Totals:
    subtotal = round2(sum((line.total for line in lines), ZERO))
    gst_sum = sum((line.gst_amount for line in lines), ZERO)
    half = round2(gst_sum / 2)
    service = (subtotal * Decimal(str(service_percent)) / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    container = container_amount(subtotal, container_mode, Decimal(str(container_value)))
    exact = round2(subtotal + half + half + service + container)
    grand = exact.quantize(Decimal("1"), rounding=ROUND_HALF_UP).quantize(TWO_PLACES)
    return Totals(
        lines=lines,
        subtotal=subtotal,
        cgst=half,
        sgst=half,
        service_cost=round2(service),
        container_charges=container,
        round_off=grand - exact,
        grand_total=grand,
        total_quantity=sum(line.quantity for line in lines),
    )


def financial_period(day) -> tuple:
    """Quarter and session as the web app stores them (Q1 = Apr-Jun; session = calendar year)."""
    month = day.month
    quarter = "Q4" if month <= 3 else "Q1" if month <= 6 else "Q2" if month <= 9 else "Q3"
    return day.year, quarter
