"""Cash: cash received from vendors and cash paid out, each through a cash agent against UPS codes, with a month-wise overview."""

from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import Date, cast, func
from sqlalchemy.orm import Session, joinedload

from app.core.deps import get_current_user, require_roles
from app.core.money import HUNDRED, dec, rate, to_rupee
from app.core.period import Period, month_period
from app.core.rbac import CASH_AGENT_ROLES, CASH_RECORD_ROLES, HISTORY_ROLES, VOID_ROLES
from app.database import get_db
from app.models import Agent, AgentCashHandover, ClientInvoice, InvoiceStatus, Project, ProjectVendor, ProjectVendorService, User, UserRole, Vendor
from app.models.cash import CASH_IN, CASH_OUT, CashAgent, CashEntry, CashEntryLine
from app.schemas.cash import (
    CashAgentCreate,
    CashAgentOut,
    CashAgentUpdate,
    CashEntryCreate,
    CashEntryOut,
    CashLineOut,
    CashMonthOut,
    PayeeAgentOut,
    ReceiptCorrection,
    UpsCodeOut,
)
from app.schemas.invoice_agent import Reasoned
from app.services import cash_rules
from app.services.audit import log_action
from app.services.cash_agents import cash_by_code
from app.services.locks import assert_not_finalized, lock_projects, lock_rows, projects_of_codes
from app.services.numbering import BUSINESS_TZ

router = APIRouter(prefix="/cash", tags=["cash"])

RECORD_ROLES = CASH_RECORD_ROLES
# A rupee amount within half a paisa is the same amount.
PAISA_TOLERANCE = 0.005
DIRECTION_NOUN = {CASH_IN: "cash received with the agent's commission", CASH_OUT: "cash paid out"}


def split_rupees(amount: float, count: int) -> list[float]:
    """Whole-rupee ``amount`` in ``count`` equal whole-rupee shares; the first shares take any leftover rupees."""
    base, extra = divmod(round(amount), count)
    return [float(base + (1 if i < extra else 0)) for i in range(count)]


def split_equally(amount: float, count: int) -> list[float]:
    """``amount`` in ``count`` equal shares, in paise; the first shares take any leftover paise."""
    paise = round(amount * 100)
    base, extra = divmod(paise, count)
    return [(base + (1 if i < extra else 0)) / 100 for i in range(count)]


def _out(entry: CashEntry, replaced_by_id: int | None = None) -> CashEntryOut:
    agent_name = entry.cash_agent.name if entry.cash_agent else (entry.agent.business_name if entry.agent else None)
    return CashEntryOut(
        id=entry.id,
        direction=entry.direction,
        entry_date=entry.entry_date,
        amount=entry.amount,
        cash_agent_id=entry.cash_agent_id,
        agent_id=entry.agent_id,
        agent_name=agent_name,
        commission_rate=entry.commission_rate or 0.0,
        commission_amount=entry.commission_amount or 0.0,
        vendor_id=entry.vendor_id,
        vendor_name=entry.vendor.business_name if entry.vendor else None,
        note=entry.note,
        lines=[CashLineOut(assignment_id=l.assignment_id, code=l.assignment.code, amount=l.amount) for l in entry.lines],
        created_at=entry.created_at,
        gross_amount=float(entry.gross_amount) if entry.gross_amount is not None else None,
        voided_at=entry.voided_at,
        voided_by_name=entry.voided_by.name if entry.voided_by else None,
        void_reason=entry.void_reason,
        replaces_entry_id=entry.replaces_entry_id,
        replaced_by_entry_id=replaced_by_id,
    )


def _outs(db: Session, entries: list[CashEntry]) -> list[CashEntryOut]:
    ids = [e.id for e in entries]
    replaced_by = dict(
        db.query(CashEntry.replaces_entry_id, CashEntry.id).filter(CashEntry.replaces_entry_id.in_(ids)).all()
    ) if ids else {}
    return [_out(e, replaced_by.get(e.id)) for e in entries]


def _with_details(db: Session):
    return db.query(CashEntry).options(
        joinedload(CashEntry.cash_agent),
        joinedload(CashEntry.vendor),
        joinedload(CashEntry.agent),
        joinedload(CashEntry.voided_by),
        joinedload(CashEntry.lines).joinedload(CashEntryLine.assignment),
    )


@router.get("/codes", response_model=list[UpsCodeOut])
def ups_codes(
    vendor_id: int | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Every UPS code (or one vendor's), newest project first, with the cash each has carried so far."""
    q = (
        db.query(ProjectVendorService)
        .join(ProjectVendor, ProjectVendorService.project_vendor_id == ProjectVendor.id)
        .join(Project, ProjectVendor.project_id == Project.id)
        .options(
            joinedload(ProjectVendorService.service),
            joinedload(ProjectVendorService.project_vendor).joinedload(ProjectVendor.project),
            joinedload(ProjectVendorService.project_vendor).joinedload(ProjectVendor.vendor),
        )
    )
    if vendor_id is not None:
        q = q.filter(ProjectVendor.vendor_id == vendor_id)
    rows = q.order_by(Project.id.desc(), ProjectVendorService.code).all()
    carried = cash_by_code(db, [r.id for r in rows])
    needing = cash_rules.codes_needing_reconciliation(db, [r.id for r in rows])
    def in_flow(r: ProjectVendorService) -> bool:
        return bool(r.project_vendor.vendor and r.project_vendor.vendor.in_cash_settlement)

    owed = {r.id: cash_rules.payable_and_commission_on_code(db, r.id) for r in rows}
    return [
        UpsCodeOut(
            id=r.id,
            code=r.code,
            project_id=r.project_vendor.project_id,
            project_code=r.project_vendor.project.code,
            project_title=r.project_vendor.project.title,
            service_title=r.service.title if r.service else "",
            vendor_id=r.project_vendor.vendor_id,
            vendor_name=r.project_vendor.vendor.business_name if r.project_vendor.vendor else "",
            agreed_cost=r.agreed_cost or 0.0,
            cash_received=round(carried.get((r.id, CASH_IN), 0.0), 2),
            cash_paid=round(carried.get((r.id, CASH_OUT), 0.0), 2),
            needs_reconciliation=r.id in needing,
            paid_to_vendor=float(cash_rules.paid_to_vendor_on_code(db, r.id)) if in_flow(r) else None,
            gross_received=round(float(cash_rules.gross_received_on_code(db, r.id)), 2) if in_flow(r) else None,
            cash_return_fee_rate=(float(r.project_vendor.vendor.cash_return_fee_rate)
                                  if in_flow(r) and r.project_vendor.vendor.cash_return_fee_rate is not None else None),
            vendor_payable=float(owed[r.id][0]),
            vendor_commission=float(owed[r.id][1]),
            payable_less_commission=float(owed[r.id][0] - owed[r.id][1]),
            received_with_commission=float(cash_rules.receipts_with_commission_on_code(db, r.id)),
        )
        for r in rows
    ]


# ---------- Cash agents ----------


@router.get("/payee-agents", response_model=list[PayeeAgentOut])
def payee_agents(db: Session = Depends(get_db), _: User = Depends(require_roles(*RECORD_ROLES))):
    """The agents (from the Agents page) cash can be paid out to: active, not the in-house one."""
    rows = (db.query(Agent).filter(Agent.is_active.is_(True), Agent.is_house.is_(False))
            .order_by(Agent.business_name).all())
    return [PayeeAgentOut(id=a.id, name=a.business_name, commission_rate=a.commission_rate or 0.0) for a in rows]


@router.get("/agents", response_model=list[CashAgentOut])
def cash_agents(db: Session = Depends(get_db), _: User = Depends(require_roles(*RECORD_ROLES))):
    """Every cash agent, Group Co first, then active ones by name."""
    return (
        db.query(CashAgent)
        .order_by(CashAgent.is_group_company.desc(), CashAgent.is_active.desc(), CashAgent.name)
        .all()
    )


@router.post("/agents", response_model=CashAgentOut, status_code=201)
def create_cash_agent(payload: CashAgentCreate, db: Session = Depends(get_db), user: User = Depends(require_roles(*CASH_AGENT_ROLES))):
    agent = CashAgent(name=payload.name, phone=payload.phone, commission_rate=payload.commission_rate)
    db.add(agent)
    db.flush()
    log_action(db, user, "Created cash agent", "CashAgent", agent.id, f"{agent.name} · {agent.commission_rate}%")
    db.commit()
    db.refresh(agent)
    return agent


@router.patch("/agents/{agent_id}", response_model=CashAgentOut)
def update_cash_agent(
    agent_id: int,
    payload: CashAgentUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_roles(*CASH_AGENT_ROLES)),
):
    agent = db.get(CashAgent, agent_id)
    if agent is None:
        raise HTTPException(404, "Cash agent not found")
    changes = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if agent.is_group_company:
        if changes.get("commission_rate", 0) != 0:
            raise HTTPException(400, f"{agent.name} earns no commission; its rate stays at 0%.")
        if changes.get("is_active") is False:
            raise HTTPException(400, f"{agent.name} is built in and cannot be made inactive.")
    for key, value in changes.items():
        setattr(agent, key, value)
    log_action(db, user, "Updated cash agent", "CashAgent", agent.id, agent.name)
    db.commit()
    db.refresh(agent)
    return agent


# ---------- Cash entries ----------


@router.get("", response_model=list[CashEntryOut])
def list_entries(
    direction: str | None = Query(None, pattern="^(IN|OUT)$"),
    period: Period | None = Depends(month_period),
    voided: bool = Query(False),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    q = _with_details(db).filter(CashEntry.voided_at.is_not(None) if voided else CashEntry.voided_at.is_(None))
    if direction:
        q = q.filter(CashEntry.direction == direction)
    if period:
        q = q.filter(period.dates(CashEntry.entry_date))
    return _outs(db, q.order_by(CashEntry.entry_date.desc(), CashEntry.id.desc()).all())


def _cash_agent(db: Session, agent_id: int) -> CashAgent:
    agent = db.get(CashAgent, agent_id)
    if agent is None:
        raise HTTPException(404, "Cash agent not found")
    if not agent.is_active:
        raise HTTPException(400, f"{agent.name} is inactive, so cash cannot be recorded through them.")
    return agent


def _payee_agent(db: Session, agent_id: int) -> Agent:
    """The agent (from the Agents page) cash is paid out to: active, and never the in-house one."""
    agent = db.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(404, "Agent not found")
    if agent.is_house:
        raise HTTPException(400, f"{agent.business_name} is the in-house agent; cash is not paid out to it.")
    if not agent.is_active:
        raise HTTPException(400, f"{agent.business_name} is inactive, so cash cannot be paid out to them.")
    return agent


def _receipt_vendor(db: Session, payload: CashEntryCreate, codes: list[ProjectVendorService]) -> Vendor | None:
    """A cash receipt names the vendor the cash came from, and only that vendor's UPS codes."""
    if payload.direction == CASH_OUT:
        if payload.vendor_id is not None:
            raise HTTPException(400, "Only a cash receipt names a vendor.")
        return None
    if payload.vendor_id is None:
        raise HTTPException(400, "Choose the vendor the cash was received from.")
    vendor = db.get(Vendor, payload.vendor_id)
    if vendor is None:
        raise HTTPException(404, "Vendor not found")
    others = [c.code for c in codes if c.project_vendor.vendor_id != vendor.id]
    if others:
        raise HTTPException(400, f"{', '.join(others)} {'is' if len(others) == 1 else 'are'} not {vendor.business_name}'s UPS code{'s' if len(others) > 1 else ''}.")
    return vendor


def _check_within_ups_amount(db: Session, direction: str, shares: dict[int, float], by_id: dict[int, ProjectVendorService]) -> None:
    """The cash on a UPS code, each way, can never go past the code's amount (its agreed cost).

    For cash received the shares are gross (cash + the agent's commission), and the limit may also
    be what the vendor's bills charge on the code with GST and after TDS, less the vendor's
    commission, when that is higher.
    """
    carried = cash_by_code(db, list(shares))
    noun = DIRECTION_NOUN[direction]
    for aid, share in shares.items():
        code = by_id[aid]
        limit = code.agreed_cost or 0.0
        if direction == CASH_IN:
            limit = max(limit, float(cash_rules.payable_less_commission_on_code(db, aid)))
        before = (float(cash_rules.receipts_with_commission_on_code(db, aid)) if direction == CASH_IN
                  else carried.get((aid, direction), 0.0))
        if before + share > limit + PAISA_TOLERANCE:
            left = max(limit - before, 0.0)
            raise HTTPException(
                400,
                f"{code.code}: ₹{share:,.2f} more takes the {noun} to ₹{before + share:,.2f}, over its ₹{limit:,.2f} limit"
                f" (₹{left:,.2f} left). Lower the amount or choose more UPS codes.",
            )


@router.post("", response_model=CashEntryOut, status_code=201)
def record_entry(payload: CashEntryCreate, db: Session = Depends(get_db), user: User = Depends(require_roles(*RECORD_ROLES))):
    today = datetime.now(BUSINESS_TZ).date()
    if payload.entry_date > today:
        raise HTTPException(400, "The date cannot be in the future.")
    project_ids = projects_of_codes(db, payload.assignment_ids)
    if len(project_ids) == 0:
        raise HTTPException(404, "UPS code not found")
    lock_projects(db, project_ids)
    lock_rows(db, ProjectVendorService, payload.assignment_ids)
    codes = (
        db.query(ProjectVendorService)
        .options(joinedload(ProjectVendorService.project_vendor))
        .filter(ProjectVendorService.id.in_(payload.assignment_ids))
        .all()
    )
    if len(codes) != len(payload.assignment_ids):
        raise HTTPException(404, "UPS code not found")
    assert_not_finalized(db, project_ids)
    replaced = cash_rules.check_replacement(db, payload.replaces_entry_id, payload.direction)
    payee = _payee_agent(db, payload.agent_id) if payload.agent_id is not None else None
    agent = _cash_agent(db, payload.cash_agent_id) if payload.cash_agent_id is not None else None
    vendor = _receipt_vendor(db, payload, codes)

    by_id = {c.id: c for c in codes}
    in_flow = vendor is not None and vendor.in_cash_settlement
    if in_flow:
        # A cash-flow vendor's settlement matches its cash to the paisa, so it keeps paise.
        amount = round(payload.amount, 2)
        shares = dict(zip(payload.assignment_ids, split_equally(payload.amount, len(payload.assignment_ids))))
    else:
        # All other cash is recorded in whole rupees, rounded to the nearest; so are its shares and commission.
        amount = float(to_rupee(dec(payload.amount)))
        if amount <= 0:
            raise HTTPException(400, "The amount rounds to ₹0. Cash is recorded to the nearest rupee.")
        shares = dict(zip(payload.assignment_ids, split_rupees(amount, len(payload.assignment_ids))))
    gross: Decimal | None = None
    if in_flow:
        agent_rate = rate(agent.commission_rate)
        if agent_rate >= HUNDRED:
            raise HTTPException(400, f"{agent.name} has a {agent_rate}% rate, so a gross amount cannot be worked out.")
        received = dec(amount)
        gross = cash_rules.gross_from_received(received, agent_rate)
        cash_rules.check_receipt_caps(db, {a: dec(x) for a, x in shares.items()}, gross, received, by_id)
        commission_amount = round(float(gross - received), 2)
    elif payload.direction == CASH_IN:
        # The cash received plus the agent's commission is what the vendor paid back against the
        # UPS codes: gross = received x 100 / (100 - agent rate).
        agent_rate = rate(agent.commission_rate)
        if agent_rate >= HUNDRED:
            raise HTTPException(400, f"{agent.name} has a {agent_rate}% rate, so a gross amount cannot be worked out.")
        received = dec(amount)
        gross = received + to_rupee(cash_rules.gross_from_received(received, agent_rate) - received)
        scale = float(gross / received)
        _check_within_ups_amount(db, payload.direction, {a: x * scale for a, x in shares.items()}, by_id)
        commission_amount = float(gross - received)
    else:
        _check_within_ups_amount(db, payload.direction, shares, by_id)
        # Paid straight to an agent: no one carried it, so there is no carrying commission.
        commission_amount = float(to_rupee(dec(amount) * rate(agent.commission_rate) / HUNDRED)) if agent else 0.0
    entry = CashEntry(
        direction=payload.direction,
        entry_date=payload.entry_date,
        amount=amount,
        cash_agent_id=agent.id if agent else None,
        agent_id=payee.id if payee else None,
        commission_rate=agent.commission_rate if agent else 0.0,
        commission_amount=commission_amount,
        gross_amount=gross,
        vendor_id=vendor.id if vendor else None,
        note=(payload.note or "").strip() or None,
        created_by_id=user.id,
        replaces_entry_id=replaced.id if replaced else None,
        lines=[CashEntryLine(assignment_id=aid, assignment=by_id[aid], amount=share) for aid, share in shares.items()],
    )
    db.add(entry)
    db.flush()
    what = f"Recorded cash received from {vendor.business_name}" if vendor else "Recorded cash paid out"
    codes_text = ", ".join(by_id[a].code for a in payload.assignment_ids)
    log_action(db, user, what, "CashEntry", entry.id, f"₹{entry.amount:,.2f} {f'through {agent.name}' if agent else f'to {payee.business_name}'} on {codes_text}"
               + (f" (gross ₹{gross:,.2f})" if gross is not None else "")
               + (f" replacing #{replaced.id}" if replaced else ""))
    db.commit()
    return _outs(db, [_with_details(db).filter(CashEntry.id == entry.id).one()])[0]


@router.delete("/{entry_id}", status_code=405)
def delete_entry(entry_id: int, _: User = Depends(get_current_user)):
    raise HTTPException(405, cash_rules.NO_DELETE)


@router.post("/{entry_id}/void", response_model=CashEntryOut)
def void_entry(entry_id: int, payload: Reasoned, db: Session = Depends(get_db),
               user: User = Depends(require_roles(*VOID_ROLES))):
    cash_rules.void_entry(db, entry_id, payload.reason, user)
    db.commit()
    return _outs(db, [_with_details(db).filter(CashEntry.id == entry_id).one()])[0]


@router.post("/{entry_id}/correct", response_model=CashEntryOut)
def correct_entry(entry_id: int, payload: ReceiptCorrection, db: Session = Depends(get_db),
                  user: User = Depends(require_roles(*HISTORY_ROLES))):
    cash_rules.correct_older_receipt(db, entry_id, payload.gross_amount, payload.commission_amount, payload.reason, user)
    db.commit()
    return _outs(db, [_with_details(db).filter(CashEntry.id == entry_id).one()])[0]


def _months_back(today: date, count: int) -> list[str]:
    """``count`` months ending with this one, oldest first, as YYYY-MM."""
    out, y, m = [], today.year, today.month
    for _ in range(count):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out[::-1]


@router.get("/overview", response_model=list[CashMonthOut])
def overview(
    months: int = Query(12, ge=1, le=36),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Month by month: total invoice value raised (taxable + GST), and cash received and paid out.

    ``cash_paid`` includes non-voided agent handovers; ``handed_to_agents`` is that part on its own.
    """
    keys = _months_back(datetime.now(BUSINESS_TZ).date(), months)
    start = date(int(keys[0][:4]), int(keys[0][5:]), 1)

    inv_day = func.coalesce(ClientInvoice.invoice_date, cast(ClientInvoice.created_at, Date))
    inv_month = func.to_char(inv_day, "YYYY-MM")
    invoices = {
        m: (taxable or 0.0, gst or 0.0, total or 0.0, n)
        for m, taxable, gst, total, n in db.query(
            inv_month, func.sum(ClientInvoice.taxable_value), func.sum(ClientInvoice.gst_amount),
            func.sum(ClientInvoice.total_amount), func.count(ClientInvoice.id),
        )
        .filter(ClientInvoice.status != InvoiceStatus.CANCELLED, inv_day >= start)
        .group_by(inv_month)
        .all()
    }
    cash_month = func.to_char(CashEntry.entry_date, "YYYY-MM")
    cash: dict[tuple[str, str], float] = {
        (m, d): total or 0.0
        for m, d, total in db.query(cash_month, CashEntry.direction, func.sum(CashEntry.amount))
        .filter(CashEntry.entry_date >= start, CashEntry.voided_at.is_(None))
        .group_by(cash_month, CashEntry.direction)
        .all()
    }
    handover_month = func.to_char(AgentCashHandover.handover_date, "YYYY-MM")
    handed: dict[str, float] = {
        m: float(total or 0)
        for m, total in db.query(handover_month, func.sum(AgentCashHandover.amount))
        .filter(AgentCashHandover.handover_date >= start, AgentCashHandover.voided_at.is_(None))
        .group_by(handover_month)
        .all()
    }
    rows = []
    for m in keys:
        taxable, gst, total, n = invoices.get(m, (0.0, 0.0, 0.0, 0))
        rows.append(CashMonthOut(
            month=m, invoice_taxable=round(taxable, 2), invoice_gst=round(gst, 2), invoice_total=round(total, 2),
            invoice_count=n, cash_received=round(cash.get((m, CASH_IN), 0.0), 2),
            cash_paid=round(cash.get((m, CASH_OUT), 0.0) + handed.get(m, 0.0), 2),
            handed_to_agents=round(handed.get(m, 0.0), 2),
        ))
    return rows
