"""The cash settlement of one project, computed in Decimal from plain inputs (no database here).

Source of truth: the flowchart in docs/superpowers/specs/2026-12-08-cash-settlement-design.md.
Each step's expected value comes from the previous step's actual when it exists, else its expected,
so a difference shows on the step where it happened. Only vendors in the flow take part in steps
4 to 8; others appear only in the bank reconciliation.
"""

from collections import defaultdict
from dataclasses import asdict, dataclass, field
from decimal import Decimal

from app.core.money import StepStatus, pct, step_status

FORMULA_VERSION = "2026-12-08.v6"
ZERO = Decimal(0)
# Every step key compute() can produce; reconcile notes are keyed by these.
STEP_KEYS = frozenset({"invoiced", "bank_receipt", "paid_to_vendor", "vendor_keeps", "vendor_hands_over",
                       "cash_agent_keeps", "cash_received", "agent_commission", "handed_to_agent"})
# Steps whose actual is never recorded (the flowchart's "-" actual): Not yet there is not a difference.
DERIVED_STEPS = frozenset({"vendor_keeps", "agent_commission"})


@dataclass(frozen=True)
class InvoiceIn:
    id: int
    number: str
    agent_id: int
    agent_name: str
    is_house: bool
    taxable: Decimal
    total: Decimal
    client_tds: Decimal
    received: Decimal
    commission_rate: Decimal | None
    commission_amount: Decimal | None


@dataclass(frozen=True)
class VendorIn:
    vendor_id: int
    name: str
    participating: bool
    share: Decimal | None
    fee: Decimal | None
    agreed_cost: Decimal
    paid: Decimal
    tds: Decimal
    opti_commission: Decimal
    needs_note: bool


@dataclass(frozen=True)
class ReceiptIn:
    id: int
    vendor_id: int
    amount: Decimal
    gross: Decimal | None
    fee: Decimal
    rate: Decimal


@dataclass(frozen=True)
class HandoverIn:
    id: int
    agent_id: int
    amount: Decimal


@dataclass(frozen=True)
class SettlementInputs:
    invoices: list[InvoiceIn]
    vendors: list[VendorIn]
    receipts: list[ReceiptIn]
    handovers: list[HandoverIn]
    output_gst: Decimal
    input_gst: Decimal
    # Every non-voided cash receipt on the project, any vendor: the physical cash (cash_rules.cash_received_on_project).
    cash_on_project: Decimal
    flags: list[str] = field(default_factory=list)
    information: list[str] = field(default_factory=list)
    bill_allocations: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class Step:
    key: str
    label: str
    party: str | None
    expected: Decimal | None
    actual: Decimal | None
    difference: Decimal | None
    status: StepStatus
    detail: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Settlement:
    steps: list[Step]
    reconciliation: dict[str, Decimal]
    blockers: list[str]
    information: list[str] = field(default_factory=list)
    bill_allocations: list[dict] = field(default_factory=list)


def _step(key, label, party, expected, actual, flagged=False, detail=None) -> Step:
    difference = None if expected is None or actual is None else actual - expected
    status = StepStatus.NEEDS_RECONCILIATION if flagged else step_status(expected, actual)
    return Step(key, label, party, expected, actual, difference, status, detail or {})


def _fact(key, label, actual) -> Step:
    """A step with nothing to compare against (the flowchart's "-" expected): it simply is what it is."""
    return Step(key, label, None, None, actual, None, StepStatus.MATCHED, {})


def _base(actual: Decimal | None, expected: Decimal | None) -> Decimal:
    return actual if actual is not None and actual != ZERO else (expected or ZERO)


def compute(inputs: SettlementInputs) -> Settlement:
    steps: list[Step] = []
    blockers: list[str] = list(inputs.flags)

    invoiced = sum((i.taxable for i in inputs.invoices), ZERO)
    steps.append(_fact("invoiced", "Invoiced (taxable)", invoiced))

    expected_receipt = sum((i.total - i.client_tds for i in inputs.invoices), ZERO)
    received = sum((i.received for i in inputs.invoices), ZERO)
    steps.append(_step("bank_receipt", "Bank receipt", None, expected_receipt, received or None))
    receipt_base = _base(received, expected_receipt)

    flow = [v for v in inputs.vendors if v.participating]
    others = [v for v in inputs.vendors if not v.participating]
    pool = sum((v.agreed_cost for v in flow), ZERO)

    handed_total_expected = ZERO
    handed_total_actual = ZERO
    # Only receipts from vendors in the flow enter steps 6 to 8; the loader filters too.
    flow_ids = {v.vendor_id for v in flow}
    receipts = [r for r in inputs.receipts if r.vendor_id in flow_ids]
    receipts_without_gross = [r for r in receipts if r.gross is None]
    for r in receipts_without_gross:
        blockers.append(f"Cash receipt #{r.id} has no gross amount.")

    for v in flow:
        weight = v.agreed_cost / pool if pool else ZERO
        expected_paid = receipt_base * weight * v.share / 100
        paid = v.paid or None
        steps.append(_step("paid_to_vendor", "Paid to vendor", v.name, expected_paid, paid, flagged=v.needs_note,
                           detail={"vendor_tds": v.tds}))
        if v.needs_note:
            blockers.append(f"{v.name} has a payout with an Optiminastic commission to explain.")
        paid_base = _base(v.paid, expected_paid)
        keeps = pct(paid_base, v.fee)
        steps.append(_step("vendor_keeps", "Vendor keeps", v.name, keeps, None))
        expected_handed = paid_base - keeps
        mine = [r for r in receipts if r.vendor_id == v.vendor_id]
        flagged = any(r.gross is None for r in mine)
        actual_handed = sum((r.gross for r in mine if r.gross is not None), ZERO) if mine else None
        steps.append(_step("vendor_hands_over", "Vendor hands to cash agent", v.name, expected_handed, actual_handed,
                           flagged=flagged))
        handed_total_expected += expected_handed
        handed_total_actual += actual_handed or ZERO

    if receipts:
        expected_fee = sum((pct(r.gross, r.rate) for r in receipts if r.gross is not None), ZERO)
        actual_fee = sum(((r.gross - r.amount) for r in receipts if r.gross is not None), ZERO)
        steps.append(_step("cash_agent_keeps", "Cash agent keeps", None, expected_fee, actual_fee,
                           flagged=bool(receipts_without_gross)))
        cash_actual = sum((r.amount for r in receipts), ZERO)
        cash_expected = _base(handed_total_actual, handed_total_expected) - expected_fee
        if receipts_without_gross:
            cash_expected = None
        steps.append(_step("cash_received", "Cash received", None, cash_expected, cash_actual))
    else:
        steps.append(_step("cash_agent_keeps", "Cash agent keeps", None, None, None))
        steps.append(_step("cash_received", "Cash received", None, None, None))

    by_agent: dict[int, list[InvoiceIn]] = defaultdict(list)
    for i in inputs.invoices:
        by_agent[i.agent_id].append(i)
    handed_by_agent: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for h in inputs.handovers:
        handed_by_agent[h.agent_id] += h.amount
    for agent_id, invoices in by_agent.items():
        name = invoices[0].agent_name
        missing = [i for i in invoices if i.commission_amount is None]
        for i in missing:
            blockers.append(f"{i.number} has no captured agent rate.")
        commission = sum((i.commission_amount for i in invoices if i.commission_amount is not None), ZERO)
        steps.append(_step("agent_commission", "Agent commission", name, commission, None, flagged=bool(missing),
                           detail={"invoices": ", ".join(i.number for i in invoices)}))
        if invoices[0].is_house:
            continue
        expected_handover = sum((i.taxable + (i.commission_amount or ZERO) for i in invoices), ZERO)
        actual = handed_by_agent.get(agent_id)
        steps.append(_step("handed_to_agent", "Cash handed to agent", name, expected_handover, actual, flagged=bool(missing)))

    paid_flow = sum((v.paid for v in flow), ZERO)
    paid_others = sum((v.paid for v in others), ZERO)
    handed = sum((h.amount for h in inputs.handovers), ZERO)
    reconciliation = {
        "bank_receipts": received,
        "paid_to_participating_vendors": paid_flow,
        "paid_to_other_vendors": paid_others,
        "bank_retained": received - paid_flow - paid_others,
        "cash_received": inputs.cash_on_project,
        "handed_to_agents": handed,
        "cash_in_hand": inputs.cash_on_project - handed,
        "vendor_tds_to_deposit": sum((v.tds for v in inputs.vendors), ZERO),
        "net_gst": inputs.output_gst - inputs.input_gst,
        "optiminastic_commission_on_payouts": sum((v.opti_commission for v in others), ZERO),
    }
    return Settlement(steps=steps, reconciliation=reconciliation, blockers=blockers,
                      information=list(inputs.information), bill_allocations=list(inputs.bill_allocations))


_MIN_PLACES = Decimal("0.01")


def _decimal_text(value: Decimal) -> str:
    """Plain digits, trailing zeros dropped but never below two places: 114.840000 -> "114.84", 300 -> "300.00"."""
    trimmed = value.normalize()
    if trimmed.as_tuple().exponent > -2:
        trimmed = trimmed.quantize(_MIN_PLACES)
    return format(trimmed, "f")


def _jsonable(value):
    if isinstance(value, Decimal):
        return _decimal_text(value)
    if isinstance(value, StepStatus):
        return value.value
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def to_json(settlement: Settlement, inputs: SettlementInputs) -> dict:
    return _jsonable({"formula_version": FORMULA_VERSION, "inputs": asdict(inputs), "settlement": asdict(settlement)})
