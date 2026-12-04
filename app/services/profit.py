"""Profit: what clients are invoiced less what vendors invoice, overall and per project.

Profit is on taxable values (before GST): client invoices (proformas included, cancelled
excluded, as the project page counts them) less vendor invoices. A project's profit rate is
its profit as a percentage of what the client is invoiced.

Two thresholds, from the requirement sheet:
* below PROFIT_ALERT_RATE (9.4%) the CEO is alerted;
* below PROFIT_MINIMUM_RATE (1%) the project is under the minimum profit.
"""

from dataclasses import dataclass

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.period import Period
from app.models import ClientInvoice, InvoiceStatus, Project, VendorInvoice

PROFIT_ALERT_RATE = 9.4
PROFIT_MINIMUM_RATE = 1.0

LEVEL_BELOW_MINIMUM = "below_minimum"
LEVEL_BELOW_ALERT = "below_alert"


@dataclass(frozen=True)
class Totals:
    invoice_taxable: float
    invoice_gst: float
    invoice_total: float
    vendor_cost: float

    @property
    def profit(self) -> float:
        return round(self.invoice_taxable - self.vendor_cost, 2)

    @property
    def profit_rate(self) -> float | None:
        return profit_rate(self.invoice_taxable, self.vendor_cost)


@dataclass(frozen=True)
class ProjectProfit:
    project_id: int
    code: str
    title: str
    client_name: str | None
    billed: float
    vendor_cost: float
    profit: float
    profit_rate: float | None
    level: str | None


def profit_rate(billed: float, vendor_cost: float) -> float | None:
    """Profit as a percentage of what is billed; None when nothing is billed yet."""
    if billed <= 0:
        return None
    return round((billed - vendor_cost) / billed * 100, 2)


def level_of(billed: float, vendor_cost: float) -> str | None:
    """Which threshold a project's profit is under, if any. Costs with nothing billed are under both."""
    rate = profit_rate(billed, vendor_cost)
    if rate is None:
        return LEVEL_BELOW_MINIMUM if vendor_cost > 0 else None
    if rate < PROFIT_MINIMUM_RATE:
        return LEVEL_BELOW_MINIMUM
    if rate < PROFIT_ALERT_RATE:
        return LEVEL_BELOW_ALERT
    return None


def period_totals(db: Session, period: Period | None) -> Totals:
    """Client invoice value (taxable, GST, total) and vendor cost in the period, or all time."""
    invoice_day = func.coalesce(ClientInvoice.invoice_date, ClientInvoice.proforma_date)
    inv_q = db.query(
        func.sum(ClientInvoice.taxable_value), func.sum(ClientInvoice.gst_amount), func.sum(ClientInvoice.total_amount)
    ).filter(ClientInvoice.status != InvoiceStatus.CANCELLED)
    vendor_q = db.query(func.sum(VendorInvoice.invoice_amount))
    if period:
        inv_q = inv_q.filter(period.dates(invoice_day))
        vendor_q = vendor_q.filter(period.dates(VendorInvoice.invoice_date))
    taxable, gst, total = inv_q.one()
    return Totals(
        invoice_taxable=round(taxable or 0.0, 2),
        invoice_gst=round(gst or 0.0, 2),
        invoice_total=round(total or 0.0, 2),
        vendor_cost=round(vendor_q.scalar() or 0.0, 2),
    )


def low_profit_projects(db: Session) -> list[ProjectProfit]:
    """Every project whose profit is under the CEO alert rate, lowest rate first. Two grouped queries."""
    billed = dict(
        db.query(ClientInvoice.project_id, func.sum(ClientInvoice.taxable_value))
        .filter(ClientInvoice.project_id.isnot(None), ClientInvoice.status != InvoiceStatus.CANCELLED)
        .group_by(ClientInvoice.project_id)
        .all()
    )
    cost = dict(
        db.query(VendorInvoice.project_id, func.sum(VendorInvoice.invoice_amount))
        .filter(VendorInvoice.project_id.isnot(None))
        .group_by(VendorInvoice.project_id)
        .all()
    )
    flagged = {
        pid: level
        for pid in set(billed) | set(cost)
        if (level := level_of(billed.get(pid) or 0.0, cost.get(pid) or 0.0))
    }
    if not flagged:
        return []
    projects = db.query(Project).options(joinedload(Project.client)).filter(Project.id.in_(flagged)).all()
    rows = []
    for p in projects:
        b, c = round(billed.get(p.id) or 0.0, 2), round(cost.get(p.id) or 0.0, 2)
        rows.append(ProjectProfit(
            project_id=p.id, code=p.code, title=p.title, client_name=p.client.business_name if p.client else None,
            billed=b, vendor_cost=c, profit=round(b - c, 2), profit_rate=profit_rate(b, c), level=flagged[p.id],
        ))
    # Lowest first; nothing billed (no rate) counts as the lowest.
    return sorted(rows, key=lambda r: (r.profit_rate if r.profit_rate is not None else float("-inf"), r.code))
