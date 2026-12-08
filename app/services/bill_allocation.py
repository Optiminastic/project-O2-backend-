"""Splitting a vendor bill's taxable value, GST and TDS over the projects it belongs to.

Work in whole paise. Each line gets floor(total x line / sum) paise; the leftover paise go one each
to the lines with the largest remainders, equal remainders to the lower line id, so the parts always
add up exactly to the bill's totals. A bill with no lines goes wholly to its one project. A bill
that cannot be allocated reliably carries a problem and no shares; amounts are never adjusted.
"""

from dataclasses import dataclass, field
from decimal import Decimal

from app.core.money import dec

BASIS_LINES = "bill_line_allocation"
BASIS_BILL_PROJECT = "single_project_bill"
NEEDS_RECONCILIATION = "needs_reconciliation"
_LINE_TOLERANCE_PAISE = 1


@dataclass(frozen=True)
class ProjectShare:
    taxable: Decimal
    gst: Decimal
    tds: Decimal


@dataclass(frozen=True)
class BillAllocation:
    bill_id: int
    number: str | None
    basis: str | None
    per_project: dict[int, ProjectShare] = field(default_factory=dict)
    problem: str | None = None


def _paise(value: float) -> int:
    return int(dec(value) * 100)


def _rupees(paise: int) -> Decimal:
    return (Decimal(paise) / 100).quantize(Decimal("0.01"))


def split_paise(total_paise: int, weights: list[tuple[int, int]]) -> dict[int, int]:
    weight_sum = sum(w for _, w in weights)
    if weight_sum <= 0:
        raise ValueError("weights must add up to more than zero")
    base, remainders = {}, []
    for line_id, weight in weights:
        share, remainder = divmod(total_paise * weight, weight_sum)
        base[line_id] = share
        remainders.append((-remainder, line_id))
    for _, line_id in sorted(remainders)[: total_paise - sum(base.values())]:
        base[line_id] += 1
    return base


def _problem(bill, message: str) -> BillAllocation:
    return BillAllocation(bill.id, bill.invoice_number, NEEDS_RECONCILIATION, {}, message)


def _by_bill_project(bill, vendor_project_ids: set[int]) -> BillAllocation:
    if bill.project_id is None or bill.project is None or bill.project_id not in vendor_project_ids:
        return _problem(bill, f"Bill {bill.invoice_number} has no lines and no valid project.")
    share = ProjectShare(_rupees(_paise(bill.invoice_amount)), _rupees(_paise(bill.gst_amount)), _rupees(_paise(bill.tds_amount)))
    return BillAllocation(bill.id, bill.invoice_number, BASIS_BILL_PROJECT, {bill.project_id: share})


def _zero_value_bill(bill, lines) -> BillAllocation:
    # Nothing to weigh a split by: fine when there is nothing to split, otherwise Finance must look.
    if _paise(bill.gst_amount) or _paise(bill.tds_amount):
        return _problem(bill, f"Bill {bill.invoice_number}: its lines total ₹0.00, so its GST and TDS cannot be split.")
    zero = ProjectShare(_rupees(0), _rupees(0), _rupees(0))
    shares = {p: zero for p in sorted({line.assignment.project_vendor.project_id for line in lines})}
    return BillAllocation(bill.id, bill.invoice_number, BASIS_LINES, shares)


def _by_lines(bill, lines) -> BillAllocation:
    for line in lines:
        if _paise(line.amount) < 0:
            return _problem(bill, f"Bill {bill.invoice_number}: line #{line.id} has a negative amount (₹{_rupees(_paise(line.amount))}).")
    weights = [(line.id, _paise(line.amount)) for line in lines]
    lines_total, taxable = sum(w for _, w in weights), _paise(bill.invoice_amount)
    if abs(lines_total - taxable) > _LINE_TOLERANCE_PAISE:
        return _problem(bill, f"Bill {bill.invoice_number}: lines total ₹{_rupees(lines_total)} but taxable value is "
                              f"₹{_rupees(taxable)} (difference ₹{_rupees(abs(lines_total - taxable))}).")
    if lines_total == 0:
        return _zero_value_bill(bill, lines)
    gst = split_paise(_paise(bill.gst_amount), weights)
    tds = split_paise(_paise(bill.tds_amount), weights)
    totals: dict[int, list[int]] = {}
    for line, (line_id, weight) in zip(lines, weights):
        t = totals.setdefault(line.assignment.project_vendor.project_id, [0, 0, 0])
        t[0] += weight
        t[1] += gst[line_id]
        t[2] += tds[line_id]
    shares = {p: ProjectShare(_rupees(a), _rupees(g), _rupees(d)) for p, (a, g, d) in sorted(totals.items())}
    return BillAllocation(bill.id, bill.invoice_number, BASIS_LINES, shares)


def allocate_bill(bill, vendor_project_ids: set[int]) -> BillAllocation:
    lines = sorted(bill.lines, key=lambda line: line.id)
    return _by_lines(bill, lines) if lines else _by_bill_project(bill, vendor_project_ids)


def commission_shares(bill, allocation: BillAllocation) -> dict[int, Decimal]:
    """Optiminastic's commission on the bill, split over its projects by their share of the taxable value,
    exact to the paisa like GST and TDS. A bill that needs reconciliation gives no shares."""
    if allocation.problem:
        return {}
    weights = [(project_id, _paise(share.taxable)) for project_id, share in allocation.per_project.items()]
    commission = _paise(bill.commission_amount)
    if commission == 0 or sum(w for _, w in weights) <= 0:
        return {project_id: _rupees(0) for project_id in allocation.per_project}
    return {project_id: _rupees(paise) for project_id, paise in split_paise(commission, weights).items()}
