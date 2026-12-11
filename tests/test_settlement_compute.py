from decimal import Decimal as D

from app.core.money import StepStatus
from app.services.settlement import STEP_KEYS, HandoverIn, InvoiceIn, ReceiptIn, SettlementInputs, VendorIn, compute, to_json

AGENT_A = 10


def _invoice(id=1, taxable="100", total="118", tds="2", received="116", agent=AGENT_A, rate="4", house=False):
    amount = None if rate is None else D(taxable) * D(rate) / 100
    return InvoiceIn(id=id, number=f"INV-{id}", agent_id=agent, agent_name=f"Agent {agent}", is_house=house,
                     taxable=D(taxable), total=D(total), client_tds=D(tds), received=D(received),
                     commission_rate=None if rate is None else D(rate), commission_amount=amount)


def _vendor(id=1, participating=True, share="99", fee="1.4", agreed="99", paid="114.84", tds="1.98", opti="0"):
    return VendorIn(vendor_id=id, name=f"Vendor {id}", participating=participating,
                    share=D(share) if participating else None, fee=D(fee) if participating else None,
                    agreed_cost=D(agreed), paid=D(paid), tds=D(tds), opti_commission=D(opti), needs_note=False)


def _flowchart_receipt():
    gross = D("113.23224")
    fee = gross * D("0.2") / 100
    return ReceiptIn(id=1, vendor_id=1, amount=gross - fee, gross=gross, fee=fee, rate=D("0.2"))


def _inputs(**over):
    base = dict(invoices=[_invoice()], vendors=[_vendor()], receipts=[_flowchart_receipt()],
                handovers=[HandoverIn(id=1, agent_id=AGENT_A, amount=D("104"))], output_gst=D("18"), input_gst=D("17.82"),
                cash_on_project=D("113.01"))
    base.update(over)
    return SettlementInputs(**base)


def _step(settlement, key, party=None):
    return next(s for s in settlement.steps if s.key == key and (party is None or s.party == party))


def test_flowchart_numbers_exactly():
    s = compute(_inputs())
    assert _step(s, "bank_receipt").expected == D("116")
    assert _step(s, "paid_to_vendor", "Vendor 1").expected == D("114.84")
    assert _step(s, "vendor_keeps", "Vendor 1").expected == D("1.60776")
    assert _step(s, "vendor_hands_over", "Vendor 1").expected == D("113.23224")
    assert _step(s, "cash_agent_keeps").expected == D("0.2264644800")
    assert _step(s, "cash_received").expected == D("113.0057755200")
    assert _step(s, "agent_commission", "Agent 10").expected == D("4")
    assert _step(s, "handed_to_agent", "Agent 10").expected == D("104")
    assert all(step.status == StepStatus.MATCHED for step in s.steps if step.actual is not None)


def test_reconciliation_lines():
    r = compute(_inputs()).reconciliation
    assert r["bank_receipts"] == D("116")
    assert r["paid_to_participating_vendors"] == D("114.84")
    assert r["paid_to_other_vendors"] == D("0")
    assert r["bank_retained"] == D("1.16")
    assert r["cash_received"] == D("113.01")
    assert r["cash_in_hand"] == D("113.01") - D("104")
    assert r["vendor_tds_to_deposit"] == D("1.98")
    assert r["net_gst"] == D("0.18")


def test_vendor_tds_difference_is_shown_not_absorbed():
    s = compute(_inputs(vendors=[_vendor(paid="115.83", tds="0.99")]))
    step = _step(s, "paid_to_vendor", "Vendor 1")
    assert (step.expected, step.actual, step.difference, step.status) == (D("114.84"), D("115.83"), D("0.99"), StepStatus.OVER)
    assert step.detail["vendor_tds"] == D("0.99")


def test_chaining_keeps_a_difference_on_its_own_step():
    s = compute(_inputs(vendors=[_vendor(paid="110")]))
    assert _step(s, "paid_to_vendor", "Vendor 1").status == StepStatus.SHORT
    assert _step(s, "vendor_keeps", "Vendor 1").expected == D("1.54")  # 110 x 1.4%, from the actual


def test_two_participating_vendors_follow_the_allocation_formula():
    vendors = [_vendor(id=1, agreed="60", share="99", paid="0"), _vendor(id=2, agreed="40", share="98", fee="2", paid="0")]
    s = compute(_inputs(vendors=vendors, receipts=[], handovers=[]))
    assert _step(s, "paid_to_vendor", "Vendor 1").expected == D("116") * D("60") / D("100") * D("99") / 100
    assert _step(s, "paid_to_vendor", "Vendor 2").expected == D("116") * D("40") / D("100") * D("98") / 100


def test_non_participating_vendor_changes_nothing_but_the_bank_line():
    vendors = [_vendor(), _vendor(id=2, participating=False, agreed="500", paid="300", tds="6", opti="5")]
    s = compute(_inputs(vendors=vendors))
    assert _step(s, "paid_to_vendor", "Vendor 1").expected == D("114.84")
    assert not [x for x in s.steps if x.party == "Vendor 2"]
    assert s.reconciliation["paid_to_other_vendors"] == D("300")
    assert s.reconciliation["bank_retained"] == D("116") - D("114.84") - D("300")
    assert s.reconciliation["optiminastic_commission_on_payouts"] == D("5")


def test_commission_and_handover_per_agent_and_none_for_the_house_agent():
    invoices = [_invoice(id=1, agent=10, rate="4"), _invoice(id=2, agent=20, rate="5"),
                _invoice(id=3, agent=30, rate="0", house=True)]
    s = compute(_inputs(invoices=invoices, handovers=[]))
    assert _step(s, "agent_commission", "Agent 10").expected == D("4")
    assert _step(s, "agent_commission", "Agent 20").expected == D("5")
    assert _step(s, "handed_to_agent", "Agent 20").expected == D("105")
    assert not [x for x in s.steps if x.key == "handed_to_agent" and x.party == "Agent 30"]


def test_uncaptured_rate_blocks_and_flags():
    s = compute(_inputs(invoices=[_invoice(rate=None)]))
    assert _step(s, "agent_commission", "Agent 10").status == StepStatus.NEEDS_RECONCILIATION
    assert "INV-1 has no captured agent rate." in s.blockers


def test_receipt_without_gross_flags_steps_six_and_seven():
    old = ReceiptIn(id=9, vendor_id=1, amount=D("113.01"), gross=None, fee=D("0.23"), rate=D("0.2"))
    s = compute(_inputs(receipts=[old]))
    assert _step(s, "vendor_hands_over", "Vendor 1").status == StepStatus.NEEDS_RECONCILIATION
    assert _step(s, "cash_agent_keeps").status == StepStatus.NEEDS_RECONCILIATION
    assert _step(s, "cash_received").actual == D("113.01")
    assert "Cash receipt #9 has no gross amount." in s.blockers


def test_no_cash_yet_is_waiting():
    s = compute(_inputs(receipts=[], handovers=[]))
    assert _step(s, "cash_received").status == StepStatus.NOT_YET


def test_to_json_is_plain_strings_with_the_formula_version():
    import json

    inputs = _inputs()
    data = to_json(compute(inputs), inputs)
    assert data["formula_version"] == "2026-12-08.v6"
    assert data["settlement"]["reconciliation"]["bank_receipts"] == "116.00"
    assert data["settlement"]["steps"][2]["expected"] == "114.84"
    assert data["settlement"]["steps"][0]["status"] == "matched"
    json.dumps(data)  # nothing left that JSON cannot carry


def test_flags_block_information_does_not_and_bill_allocations_pass_through():
    rows = [{"bill_id": 7, "number": "VB-7", "source": "single_project_bill", "taxable": "100.00",
             "gst": "18.00", "tds": "2.00", "problem": None}]
    s = compute(_inputs(flags=["Bill VB-1 has no lines and no valid project."],
                        information=["Bill VB-2 has no lines and no valid project."], bill_allocations=rows))
    assert s.blockers[0] == "Bill VB-1 has no lines and no valid project."
    assert "Bill VB-2 has no lines and no valid project." not in s.blockers
    assert s.information == ["Bill VB-2 has no lines and no valid project."]
    assert s.bill_allocations == rows


def test_a_receipt_from_a_vendor_outside_the_flow_is_ignored():
    plain = _vendor(id=2, participating=False, agreed="500", paid="300", tds="0")
    before = compute(_inputs(vendors=[_vendor(), plain]))
    stray = ReceiptIn(id=8, vendor_id=2, amount=D("50"), gross=None, fee=D("0.1"), rate=D("0.2"))
    after = compute(_inputs(vendors=[_vendor(), plain], receipts=[_flowchart_receipt(), stray]))
    assert not [b for b in after.blockers if "Cash receipt" in b]
    for key in ("cash_agent_keeps", "cash_received"):
        assert _step(after, key) == _step(before, key)


def test_every_step_key_is_known_to_reconcile_notes():
    s = compute(_inputs())
    assert {step.key for step in s.steps} == STEP_KEYS


def test_bill_allocation_rows_are_written_as_decimal_text():
    rows = [{"bill_id": 1, "source": "bill_line_allocation", "taxable": D("60.00"), "gst": D("10.8"), "tds": D("0"),
             "problem": None}]
    out = to_json(compute(_inputs(bill_allocations=rows)), _inputs(bill_allocations=rows))
    (row,) = out["settlement"]["bill_allocations"]
    assert (row["taxable"], row["gst"], row["tds"]) == ("60.00", "10.80", "0.00")


def test_reconciliation_cash_counts_every_receipt_while_steps_stay_flow_only():
    s = compute(_inputs(cash_on_project=D("613.01")))
    assert _step(s, "cash_received").actual == D("113.0057755200")
    assert s.reconciliation["cash_received"] == D("613.01")
    assert s.reconciliation["cash_in_hand"] == D("509.01")


def test_not_yet_steps_with_an_expected_value_need_a_note():
    from app.services.settlement_state import _unexplained
    s = compute(_inputs(receipts=[], handovers=[], cash_on_project=D("0")))
    assert _unexplained(s, {}) == ["Vendor hands to cash agent (Vendor 1)", "Cash handed to agent (Agent 10)"]
    notes = {"vendor_hands_over:Vendor 1": "Cash due Monday", "handed_to_agent:Agent 10": "After cash arrives"}
    assert _unexplained(s, notes) == []
    assert _unexplained(compute(_inputs()), {}) == []
