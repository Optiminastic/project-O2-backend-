"""Builders shared by the cash settlement tests."""

import threading
import time
from decimal import Decimal

from app.database import SessionLocal
from app.models import (
    Agent,
    ApprovalStatus,
    CashAgent,
    PaymentApproval,
    PayoutAllocation,
    Vendor,
    VendorInvoice,
    VendorInvoiceLine,
)
from app.services.numbering import business_date
from tests.conftest import assignment_for, auth_header, project_id_for


def participating_vendor(db, n=0, share="99", fee="1.4"):
    v = Vendor(business_name=f"Flow Vendor {n}", email=f"flow{n}@vendor.example",
               bill_share_rate=Decimal(share), cash_return_fee_rate=Decimal(fee))
    db.add(v)
    db.commit()
    return v


def plain_vendor(db, n=0):
    v = Vendor(business_name=f"Plain Vendor {n}", email=f"plain{n}@vendor.example")
    db.add(v)
    db.commit()
    return v


def referral_agent(db, rate=4.0, name="Agent A"):
    a = Agent(business_name=name, commission_rate=rate, is_active=True)
    db.add(a)
    db.commit()
    return a


def cash_agent(db, rate=0.2, name="Cash Carrier"):
    a = CashAgent(name=name, commission_rate=rate, is_active=True)
    db.add(a)
    db.commit()
    return a


def code_for(vendor, client_row, agreed_cost=99):
    return assignment_for(vendor.id, client_row.id, agreed_cost=agreed_cost)


def release_payout(db, vendor, code, amount, status=ApprovalStatus.PAYMENT_RELEASED, lines=None):
    """A payout to the vendor on one UPS code; returns the approval id.

    ``lines`` splits the amount over several bill lines of the code, one allocation each.
    """
    parts = lines if lines is not None else [amount]
    invoice = VendorInvoice(vendor_id=vendor.id, invoice_number=f"B-{vendor.id}-{code}-{status.name}",
                            invoice_date=business_date(), invoice_amount=sum(parts))
    db.add(invoice)
    db.flush()
    approval = PaymentApproval(payee_name=vendor.business_name, amount=amount, vendor_id=vendor.id,
                               vendor_invoice_id=invoice.id, status=status)
    db.add(approval)
    db.flush()
    for part in parts:
        line = VendorInvoiceLine(vendor_invoice_id=invoice.id, assignment_id=code, amount=part)
        db.add(line)
        db.flush()
        db.add(PayoutAllocation(approval_id=approval.id, vendor_invoice_id=invoice.id, line_id=line.id, amount=part))
    db.commit()
    return approval.id


def run_while_locked(lock_fn, request_fn, then_fn, wait=0.5):
    """Hold a lock in one session, start ``request_fn`` in a thread, check it is blocked,
    run ``then_fn`` in the locking session and commit, then return the request's result.

    Proves a request waits for the lock and re-reads totals after it gets it.
    """
    holder = SessionLocal()
    result = {}
    try:
        lock_fn(holder)
        worker = threading.Thread(target=lambda: result.setdefault("value", request_fn()))
        worker.start()
        time.sleep(wait)
        assert worker.is_alive(), "the request did not wait for the lock"
        then_fn(holder)
        holder.commit()
        worker.join(timeout=10)
        assert not worker.is_alive(), "the request never finished"
        return result["value"]
    finally:
        holder.close()


def proforma(client, users, client_row, agent_id=None, taxable=100):
    """A draft proforma. ``agent_id=None`` keeps the client's default agent (the in-house Opti)."""
    body = {"project_id": project_id_for(client_row), "service_description": "Settlement test service",
            "taxable_value": taxable}
    if agent_id is not None:
        body["agent_id"] = agent_id
    res = client.post("/api/invoices", json=body, headers=auth_header(users["exec"]))
    assert res.status_code == 201, res.text
    return res.json()["id"]


def issued_invoice(client, users, client_row, agent_id=None, taxable=100):
    """Take a new proforma through send, client approval and issue; returns the invoice id."""
    invoice_id = proforma(client, users, client_row, agent_id=agent_id, taxable=taxable)
    sent = client.post(f"/api/invoices/{invoice_id}/send-to-client", headers=auth_header(users["coordinator"]))
    assert sent.status_code == 200, sent.text
    token = sent.json()["link_url"].rsplit("/", 1)[-1]
    approved = client.post(f"/api/public/invoices/{token}/approve", json={"name": "R. Shah"})
    assert approved.status_code == 200, approved.text
    issued = client.post(f"/api/invoices/{invoice_id}/issue", headers=auth_header(users["manager"]))
    assert issued.status_code == 200, issued.text
    return invoice_id
