from collections import defaultdict
from datetime import date, timedelta

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.core.rbac import RELEASE_ROLES
from app.core.deps import get_current_user, require_roles
from app.models import (
    Client,
    Vendor,
    ClientInvoice,
    Payment,
    PaymentApproval,
    VendorInvoice,
    BankTransaction,
    User,
    UserRole,
    ApprovalStatus,
    VerificationStatus,
    PROFORMA_STAGES,
)
from app.schemas.misc import DashboardSummary, CashflowPoint, ProfitOut, ProjectProfitOut
from app.core.period import Period, month_period
from app.services import profit as profit_svc
from app.services import tax_registers
from app.services.approval import STAGE_WAITING_ON, STAGES, barred_as_maker
from app.services.group_companies import visible_payouts

_MONTH_ABBR = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

router = APIRouter(prefix="/dashboard", tags=["dashboard"])

PENDING_APPROVAL_STATES = {
    ApprovalStatus.SUBMITTED_OM,
    ApprovalStatus.SUBMITTED_CM,
    ApprovalStatus.SUBMITTED_HOF,
    ApprovalStatus.SUBMITTED_CFO,
    ApprovalStatus.SUBMITTED_CEO,
    ApprovalStatus.PAYMENT_READY,
}
# How many payouts the dashboard lists.
APPROVALS_QUEUE_SIZE = 6


def _actionable_statuses(user: User) -> set[ApprovalStatus]:
    """The pending statuses that wait on this user: an approver's own stage, and for the
    Finance Manager also payouts ready to be marked paid. Anyone else sees every pending payout."""
    own = {stage.waiting for stage in STAGES.values() if stage.role == user.role}
    if not own:
        return PENDING_APPROVAL_STATES
    if user.role in RELEASE_ROLES:  # the OM and Head of Finance also mark payouts paid
        own.add(ApprovalStatus.PAYMENT_READY)
    return own


def _awaits(approval: PaymentApproval, user: User, statuses: set[ApprovalStatus]) -> bool:
    if approval.status not in statuses:
        return False
    # A stage its raiser may not sign (maker-checker) does not wait on them.
    stage = STAGE_WAITING_ON.get(approval.status)
    own_stage = stage is not None and stage.role == user.role
    return not (own_stage and barred_as_maker(approval, stage.key, user))


@router.get("/revenue", response_model=list[CashflowPoint])
def revenue(
    range_: str = Query("monthly", alias="range"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Real received-revenue series, bucketed by week / month / year from actual payments."""
    payments = db.query(Payment).all()
    today = date.today()
    rng = range_.lower()

    if rng == "weekly":
        # Last 8 weeks (oldest → newest), keyed by each date's Monday.
        this_monday = today - timedelta(days=today.weekday())
        buckets = [0.0] * 8
        for p in payments:
            pm = p.payment_date - timedelta(days=p.payment_date.weekday())
            idx = 7 - ((this_monday - pm).days // 7)
            if 0 <= idx < 8:
                buckets[idx] += p.amount
        return [CashflowPoint(label=f"W{i + 1}", value=round(buckets[i], 2)) for i in range(8)]

    if rng == "yearly":
        buckets = [0.0] * 5
        for p in payments:
            idx = 4 - (today.year - p.payment_date.year)
            if 0 <= idx < 5:
                buckets[idx] += p.amount
        years = [today.year - (4 - i) for i in range(5)]
        return [CashflowPoint(label=str(years[i]), value=round(buckets[i], 2)) for i in range(5)]

    # Monthly (default) — last 12 months.
    seq: list[tuple[int, int]] = []
    for back in range(11, -1, -1):
        mm, yy = today.month - back, today.year
        while mm <= 0:
            mm += 12
            yy -= 1
        seq.append((yy, mm))
    idxmap = {key: i for i, key in enumerate(seq)}
    buckets = [0.0] * 12
    for p in payments:
        key = (p.payment_date.year, p.payment_date.month)
        if key in idxmap:
            buckets[idxmap[key]] += p.amount
    return [CashflowPoint(label=_MONTH_ABBR[seq[i][1]], value=round(buckets[i], 2)) for i in range(12)]


@router.get("/summary", response_model=DashboardSummary)
def summary(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    invoice_q = db.query(ClientInvoice)
    approval_q = visible_payouts(db.query(PaymentApproval), user)
    vendor_q = db.query(VendorInvoice)
    txn_q = db.query(BankTransaction)
    if period:
        invoice_q = invoice_q.filter(period.dates(func.coalesce(ClientInvoice.invoice_date, ClientInvoice.proforma_date)))
        approval_q = approval_q.filter(period.timestamps(PaymentApproval.created_at))
        vendor_q = vendor_q.filter(period.dates(VendorInvoice.invoice_date))
        txn_q = txn_q.filter(period.dates(BankTransaction.txn_date))
    all_invoices = invoice_q.all()
    # Proformas carry no receivable and no GST liability until issued.
    invoices = [i for i in all_invoices if i.status not in PROFORMA_STAGES]
    approvals = approval_q.order_by(PaymentApproval.created_at.desc(), PaymentApproval.id.desc()).all()
    vendor_invoices = vendor_q.all()
    txns = txn_q.all()

    net_receivable = round(sum(i.amount_pending for i in invoices), 2)
    net_payable = round(sum(vi.net_payable for vi in vendor_invoices), 2)
    # GST to pay for the period after input credit, the same figure the Taxation page shows.
    gst = tax_registers.tax_summary(db, period)
    pending_approvals = sum(1 for a in approvals if a.status in PENDING_APPROVAL_STATES)

    reconciled = sum(1 for t in txns if t.verification_status == VerificationStatus.RECONCILED)
    matched = sum(
        1
        for t in txns
        if t.verification_status
        in {VerificationStatus.AUTO_MATCHED, VerificationStatus.MANUALLY_MATCHED, VerificationStatus.RECONCILED}
    )
    reconciliation_rate = round((matched / len(txns) * 100.0), 2) if txns else 0.0

    recent = sorted(all_invoices, key=lambda i: i.created_at, reverse=True)[:6]
    recent_invoices = [
        {
            "id": i.id,
            "invoice_number": i.display_number,
            "client_id": i.client_id,
            "total_amount": i.total_amount,
            "amount_pending": i.amount_pending,
            "status": i.status.value,
            "is_locked": i.is_locked,
        }
        for i in recent
    ]

    # Filtered to what waits on the caller before it is cut, so nothing of theirs falls off the list.
    actionable = _actionable_statuses(user)
    queue = [a for a in approvals if _awaits(a, user, actionable)][:APPROVALS_QUEUE_SIZE]
    approvals_queue = [
        {
            "id": a.id,
            "payee_name": a.payee_name,
            "amount": a.amount,
            "net_payable": a.net_payable,
            "status": a.status.value,
        }
        for a in queue
    ]

    # Monthly cashflow from received payments (by invoice payments).
    buckets: dict[str, float] = defaultdict(float)
    for inv in invoices:
        for p in inv.payments:
            key = p.payment_date.strftime("%b")
            buckets[key] += p.amount
    month_order = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    cashflow = [
        {"label": m, "value": round(buckets[m], 2)} for m in month_order if m in buckets
    ]
    if not cashflow:
        cashflow = [{"label": m, "value": 0} for m in month_order[:6]]

    return DashboardSummary(
        total_clients=db.query(Client).count(),
        total_vendors=db.query(Vendor).count(),
        total_invoices=len(invoices),
        net_receivable=net_receivable,
        net_payable=net_payable,
        pending_approvals=pending_approvals,
        gst_payable=gst.net_gst_payable,
        reconciliation_rate=reconciliation_rate,
        recent_invoices=recent_invoices,
        approvals_queue=approvals_queue,
        cashflow=cashflow,
    )


# Who sees profit and the low-profit alerts: the CEO, who is alerted, and the CFO.
PROFIT_ROLES = (UserRole.ADMIN_CEO, UserRole.CFO)


@router.get("/profit", response_model=ProfitOut)
def profit(
    period: Period | None = Depends(month_period),
    db: Session = Depends(get_db),
    _: User = Depends(require_roles(*PROFIT_ROLES)),
):
    """Profit for the period (client invoices less vendor invoices, before GST), and the projects
    whose profit is under the 9.4% alert rate (all time), lowest first."""
    totals = profit_svc.period_totals(db, period)
    return ProfitOut(
        alert_rate=profit_svc.PROFIT_ALERT_RATE,
        minimum_rate=profit_svc.PROFIT_MINIMUM_RATE,
        invoice_taxable=totals.invoice_taxable,
        invoice_gst=totals.invoice_gst,
        invoice_total=totals.invoice_total,
        vendor_cost=totals.vendor_cost,
        profit=totals.profit,
        profit_rate=totals.profit_rate,
        low_profit_projects=[ProjectProfitOut(**vars(p)) for p in profit_svc.low_profit_projects(db)],
    )
