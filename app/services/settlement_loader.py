"""Reads one project's records into SettlementInputs. Voided entries and cancelled invoices never enter.

Vendor bill TDS and input GST come from each bill's allocation to this project (app.services.bill_allocation).
Optiminastic's commission on payouts is shared to the project the same way, by taxable value.
A bill that cannot be allocated, or a paid payout that is not tied to a bill line, blocks Reconcile only on a
project with at least one participating vendor; elsewhere it is listed for information (design v6.1, 5 and 7).
A payout on a valid single-project bill (no lines) of a vendor outside the flow is tied to that project by
the bill itself and counts in "Paid to other vendors". For a vendor in the flow it cannot reach a UPS code,
so it is an unlinked payout like any other.
"""

from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.money import dec, rate
from app.models import (
    Agent,
    AgentCashHandover,
    CashEntry,
    CashEntryLine,
    ClientInvoice,
    InvoiceStatus,
    Payment,
    PaymentApproval,
    PayoutAllocation,
    ProjectVendor,
    ProjectVendorService,
    Vendor,
    VendorInvoice,
    VendorInvoiceLine,
)
from app.models.cash import CASH_IN
from app.services.bill_allocation import BASIS_BILL_PROJECT, BASIS_LINES, ProjectShare, allocate_bill, commission_shares
from app.services.cash_rules import PAID_STATUSES, cash_received_on_project
from app.services.settlement import HandoverIn, InvoiceIn, ReceiptIn, SettlementInputs, VendorIn

ZERO = Decimal(0)
UNLINKED_PAYOUT = "Payout #{} is not tied to a bill line; Finance must reconcile it."
_NONE = Decimal("0.00")  # the share recorded for a bill that cannot be allocated
_PAISA_TOLERANCE = Decimal("0.005")


@dataclass
class _Bills:
    """Every vendor bill touching the project, with its share here and any problem."""

    rows: list[dict] = field(default_factory=list)
    shares: dict[int, ProjectShare] = field(default_factory=dict)  # bill id -> share, clean bills only
    commission: dict[int, Decimal] = field(default_factory=dict)  # bill id -> Optiminastic commission here, clean bills only
    basis_of: dict[int, str | None] = field(default_factory=dict)  # bill id -> allocation source
    vendor_of: dict[int, int] = field(default_factory=dict)  # bill id -> vendor id
    gstin_of: dict[int, bool] = field(default_factory=dict)  # bill id -> vendor GSTIN on the bill
    problems: list[str] = field(default_factory=list)

    def single_project(self, vendor_ids: set[int]) -> set[int]:
        """Valid single-project bills of the given vendors."""
        return {b for b, basis in self.basis_of.items() if basis == BASIS_BILL_PROJECT and self.vendor_of[b] in vendor_ids}


def vendor_project_ids(db: Session, vendor_id: int) -> set[int]:
    return {pid for (pid,) in db.query(ProjectVendor.project_id).filter(ProjectVendor.vendor_id == vendor_id)}


def _project_code_ids(db: Session, project_id: int) -> list[int]:
    rows = (db.query(ProjectVendorService.id)
            .join(ProjectVendor, ProjectVendorService.project_vendor_id == ProjectVendor.id)
            .filter(ProjectVendor.project_id == project_id).all())
    return [r[0] for r in rows]


def _touching_bills(db: Session, project_id: int, code_ids: list[int]) -> list[VendorInvoice]:
    """Bills with a line on the project's UPS codes, and lineless bills whose own project is this one."""
    on_lines = db.query(VendorInvoiceLine.vendor_invoice_id).filter(VendorInvoiceLine.assignment_id.in_(code_ids))
    lineless = ~VendorInvoice.lines.any()
    return (db.query(VendorInvoice)
            .filter(or_(VendorInvoice.id.in_(on_lines), (VendorInvoice.project_id == project_id) & lineless))
            .order_by(VendorInvoice.id).all())


def _bills(db: Session, project_id: int, code_ids: list[int]) -> _Bills:
    out = _Bills()
    projects_by_vendor: dict[int, set[int]] = {}
    for b in _touching_bills(db, project_id, code_ids):
        if b.vendor_id not in projects_by_vendor:
            projects_by_vendor[b.vendor_id] = vendor_project_ids(db, b.vendor_id)
        allocation = allocate_bill(b, projects_by_vendor[b.vendor_id])
        share = None if allocation.problem else allocation.per_project.get(project_id)
        # Decimals here; the snapshot writes them as text through settlement._decimal_text.
        out.rows.append({"bill_id": b.id, "number": b.invoice_number, "source": allocation.basis,
                         "taxable": share.taxable if share else _NONE,
                         "gst": share.gst if share else _NONE,
                         "tds": share.tds if share else _NONE,
                         "problem": allocation.problem})
        out.vendor_of[b.id] = b.vendor_id
        out.basis_of[b.id] = allocation.basis
        out.gstin_of[b.id] = b.vendor_gstin is not None
        if allocation.problem:
            out.problems.append(allocation.problem)
        elif share:
            out.shares[b.id] = share
            out.commission[b.id] = commission_shares(b, allocation).get(project_id, _NONE)
    return out


def paid_approvals_on_bills(db: Session, bill_ids: list[int]) -> list[PaymentApproval]:
    """Paid payouts with an allocation on one of the bills, or raised on one of them without allocations."""
    if not bill_ids:
        return []
    on_bills = db.query(PayoutAllocation.approval_id).filter(PayoutAllocation.vendor_invoice_id.in_(bill_ids))
    return (db.query(PaymentApproval)
            .filter(PaymentApproval.status.in_(PAID_STATUSES),
                    or_(PaymentApproval.id.in_(on_bills),
                        PaymentApproval.vendor_invoice_id.in_(bill_ids) & ~PaymentApproval.allocations.any()))
            .order_by(PaymentApproval.id).all())


def _amount_on_bills(approval: PaymentApproval, bill_ids: set[int]) -> Decimal:
    """The part of a payout that settles the given bills: its allocations on them, or the whole payout
    when it has no allocations and was raised on one of them."""
    if not approval.allocations:
        return dec(approval.amount) if approval.vendor_invoice_id in bill_ids else ZERO
    return sum((dec(a.amount) for a in approval.allocations if a.vendor_invoice_id in bill_ids), ZERO)


def _untied_amount(approval: PaymentApproval, basis_of: dict[int, str | None], tied_bills: set[int]) -> Decimal:
    """The part of a paid payout on the project's bills that no bill line carries.

    A problem bill ties nothing. A bill with lines ties only allocations to a line. A bill in ``tied_bills``
    (a valid single-project bill of a vendor outside the flow) ties its whole amount to its project.
    """
    untied_bills = set(basis_of) - tied_bills
    if not approval.allocations:
        return _amount_on_bills(approval, untied_bills)
    return sum((dec(a.amount) for a in approval.allocations if a.vendor_invoice_id in untied_bills
                and (a.line_id is None or basis_of[a.vendor_invoice_id] != BASIS_LINES)), ZERO)


def _unlinked_payouts(approvals: list[PaymentApproval], basis_of: dict[int, str | None], tied_bills: set[int]) -> list[str]:
    """Paid payouts on the project's bills with an amount no bill line carries, so no UPS code can hold it."""
    return [UNLINKED_PAYOUT.format(a.id) for a in approvals if _untied_amount(a, basis_of, tied_bills) > _PAISA_TOLERANCE]


def _invoices(db: Session, project_id: int) -> list[InvoiceIn]:
    rows = (db.query(ClientInvoice)
            .filter(ClientInvoice.project_id == project_id, ClientInvoice.invoice_number.is_not(None),
                    ClientInvoice.status != InvoiceStatus.CANCELLED)
            .order_by(ClientInvoice.id).all())
    out = []
    for inv in rows:
        agent = db.get(Agent, inv.agent_id) if inv.agent_id else None
        received = sum((dec(p.amount) for p in db.query(Payment).filter_by(invoice_id=inv.id)), ZERO)
        out.append(InvoiceIn(id=inv.id, number=inv.invoice_number, agent_id=inv.agent_id,
                             agent_name=agent.business_name if agent else "-", is_house=bool(agent and agent.is_house),
                             taxable=dec(inv.taxable_value), total=dec(inv.total_amount),
                             client_tds=dec(inv.expected_tds), received=received,
                             commission_rate=inv.agent_commission_rate, commission_amount=inv.agent_commission_amount))
    return out


def _paid_on_codes(db: Session, code_ids: list[int]) -> Decimal:
    if not code_ids:
        return ZERO
    amounts = (db.query(PayoutAllocation.amount)
               .join(VendorInvoiceLine, PayoutAllocation.line_id == VendorInvoiceLine.id)
               .join(PaymentApproval, PayoutAllocation.approval_id == PaymentApproval.id)
               .filter(VendorInvoiceLine.assignment_id.in_(code_ids), PaymentApproval.status.in_(PAID_STATUSES))
               .all())
    return sum((dec(a) for (a,) in amounts), ZERO)


def _vendors(db: Session, project_id: int, bills: _Bills, approvals: list[PaymentApproval]) -> list[VendorIn]:
    out = []
    for pv in db.query(ProjectVendor).filter_by(project_id=project_id).order_by(ProjectVendor.id):
        vendor = db.get(Vendor, pv.vendor_id)
        code_ids = [s.id for s in pv.services]
        paid = _paid_on_codes(db, code_ids)
        if not vendor.in_cash_settlement:
            lineless = bills.single_project({vendor.id})
            paid += sum((_amount_on_bills(a, lineless) for a in approvals), ZERO)
        tds = sum((share.tds for bill_id, share in bills.shares.items() if bills.vendor_of[bill_id] == vendor.id), ZERO)
        opti = sum((c for bill_id, c in bills.commission.items() if bills.vendor_of[bill_id] == vendor.id), ZERO)
        out.append(VendorIn(vendor_id=vendor.id, name=vendor.business_name, participating=vendor.in_cash_settlement,
                            share=vendor.bill_share_rate, fee=vendor.cash_return_fee_rate, agreed_cost=dec(pv.agreed_cost),
                            paid=paid, tds=tds, opti_commission=opti,
                            needs_note=vendor.in_cash_settlement and opti > 0))
    return out


def _receipts(db: Session, project_id: int) -> list[ReceiptIn]:
    rows = (db.query(CashEntry).join(CashEntryLine, CashEntryLine.entry_id == CashEntry.id)
            .join(ProjectVendorService, CashEntryLine.assignment_id == ProjectVendorService.id)
            .join(ProjectVendor, ProjectVendorService.project_vendor_id == ProjectVendor.id)
            .join(Vendor, CashEntry.vendor_id == Vendor.id)
            .filter(ProjectVendor.project_id == project_id, CashEntry.direction == CASH_IN,
                    CashEntry.voided_at.is_(None), Vendor.bill_share_rate.is_not(None))
            .distinct().order_by(CashEntry.id).all())
    return [ReceiptIn(id=e.id, vendor_id=e.vendor_id, amount=dec(e.amount), gross=e.gross_amount,
                      fee=dec(e.commission_amount), rate=rate(e.commission_rate)) for e in rows]


def _handovers(db: Session, project_id: int) -> list[HandoverIn]:
    rows = (db.query(AgentCashHandover)
            .filter(AgentCashHandover.project_id == project_id, AgentCashHandover.voided_at.is_(None))
            .order_by(AgentCashHandover.id))
    return [HandoverIn(id=h.id, agent_id=h.agent_id, amount=Decimal(h.amount)) for h in rows]


def _dedupe(messages: list[str]) -> list[str]:
    return list(dict.fromkeys(messages))


def load_inputs(db: Session, project_id: int) -> SettlementInputs:
    code_ids = _project_code_ids(db, project_id)
    bills = _bills(db, project_id, code_ids)
    invoices = _invoices(db, project_id)
    approvals = paid_approvals_on_bills(db, list(bills.basis_of))
    vendors = _vendors(db, project_id, bills, approvals)
    outside_flow = {v.vendor_id for v in vendors if not v.participating}
    unlinked = _unlinked_payouts(approvals, bills.basis_of, bills.single_project(outside_flow))
    problems = _dedupe(bills.problems + unlinked)
    participating_project = any(v.participating for v in vendors)
    input_gst = sum((share.gst for bill_id, share in bills.shares.items() if bills.gstin_of[bill_id]), ZERO)
    return SettlementInputs(
        invoices=invoices, vendors=vendors, receipts=_receipts(db, project_id), handovers=_handovers(db, project_id),
        output_gst=sum((i.total - i.taxable for i in invoices), ZERO), input_gst=input_gst,
        cash_on_project=cash_received_on_project(db, project_id),
        flags=problems if participating_project else [], information=[] if participating_project else problems,
        bill_allocations=bills.rows,
    )
