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
    Project,
    ProjectVendor,
    ProjectVendorService,
    Service,
    Vendor,
    VendorInvoice,
    VendorInvoiceLine,
)
from app.services.numbering import business_date
from tests.conftest import assignment_for, auth_header, default_service_id, project_id_for

SLIP = b"%PDF-1.4 signed slip"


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


def code_for(vendor, client_row, agreed_cost=99, project_id=None):
    """The vendor's UPS code on the given project (default: the client's first project)."""
    if project_id is None or project_id == project_id_for(client_row):
        return assignment_for(vendor.id, client_row.id, agreed_cost=agreed_cost)
    with SessionLocal() as session:
        project = session.get(Project, project_id)
        service = session.get(Service, default_service_id())
        project.last_vendor_seq = (project.last_vendor_seq or 0) + 1
        pv = ProjectVendor(vendor_id=vendor.id, vendor_seq=project.last_vendor_seq, last_service_seq=1,
                           agreed_cost=agreed_cost)
        pv.services = [ProjectVendorService(service_id=service.id, agreed_cost=agreed_cost,
                                            code=f"{project.code}-V{pv.vendor_seq:02d}-S01")]
        project.vendors.append(pv)
        session.commit()
        return pv.services[0].id


def plain_project(db, client_row) -> int:
    """A second project for the same client."""
    service = db.get(Service, default_service_id())
    project = Project(code=f"PLAIN-{client_row.id}", title="Second engagement", client_id=client_row.id,
                      service_id=service.id)
    project.services = [service]
    db.add(project)
    db.commit()
    return project.id


def assigned_vendor(db, project_id, n=0):
    """A plain vendor with a ProjectVendor row (no UPS code) on the project."""
    v = plain_vendor(db, n=n)
    project = db.get(Project, project_id)
    project.last_vendor_seq = (project.last_vendor_seq or 0) + 1
    db.add(ProjectVendor(project_id=project_id, vendor_id=v.id, vendor_seq=project.last_vendor_seq))
    db.commit()
    return v


def _numbered_bill(db, vendor, **fields) -> VendorInvoice:
    bill = VendorInvoice(vendor_id=vendor.id, invoice_number="VB-pending", invoice_date=business_date(), **fields)
    db.add(bill)
    db.flush()
    bill.invoice_number = f"VB-{bill.id}"
    return bill


def bill_with_lines(db, vendor, lines, taxable, gst=18.0, tds=2.0) -> int:
    """A vendor bill with one line per (UPS code, amount)."""
    bill = _numbered_bill(db, vendor, invoice_amount=taxable, gst_amount=gst, tds_amount=tds)
    for code, amount in lines:
        db.add(VendorInvoiceLine(vendor_invoice_id=bill.id, assignment_id=code, amount=amount))
    db.commit()
    return bill.id


def lineless_bill(db, vendor, project_id, taxable, gst, tds) -> int:
    bill = _numbered_bill(db, vendor, project_id=project_id, invoice_amount=taxable, gst_amount=gst, tds_amount=tds)
    db.commit()
    return bill.id


def release_payout(db, vendor, code, amount, status=ApprovalStatus.PAYMENT_RELEASED, lines=None, tds=0.0):
    """A payout to the vendor on one UPS code; returns the approval id.

    ``lines`` splits the amount over several bill lines of the code, one allocation each.
    ``tds`` is the vendor TDS deducted on the bill.
    """
    parts = lines if lines is not None else [amount]
    invoice = VendorInvoice(vendor_id=vendor.id, invoice_number=f"B-{vendor.id}-{code}-{status.name}",
                            invoice_date=business_date(), invoice_amount=sum(parts), tds_amount=tds)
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


def full_flow_project(client, users, db, client_row, verify_slip=True) -> int:
    """The flowchart project end to end: invoice 100 + 18 GST - 2 TDS through agent A at 4%, a participating
    vendor (99, 1.4) paid 114.84, 113.01 cash back through a cash agent at 0.2%, and 104 handed to agent A."""
    agent = referral_agent(db, rate=4.0)
    client_row = db.merge(client_row)
    client_row.agent_id = agent.id
    db.commit()
    project_id = project_id_for(client_row)
    invoice_id = issued_invoice(client, users, client_row, agent_id=agent.id, taxable=100)
    receipt = {"payment_date": business_date().isoformat(), "bank_name": "HDFC Bank", "bank_reference": "UTRFLOW001",
               "allocations": [{"invoice_id": invoice_id, "amount": 116}]}
    res = client.post("/api/invoices/receipts", json=receipt, headers=auth_header(users["exec"]))
    assert res.status_code == 201, res.text

    vendor = participating_vendor(db)
    code = code_for(vendor, client_row)
    release_payout(db, vendor, code, 114.84, tds=1.98)
    cash = {"direction": "IN", "entry_date": str(business_date()), "amount": 113.01, "assignment_ids": [code],
            "cash_agent_id": cash_agent(db, rate=0.2).id, "vendor_id": vendor.id}
    res = client.post("/api/cash", json=cash, headers=auth_header(users["manager"]))
    assert res.status_code == 201, res.text

    handover = {"agent_id": agent.id, "amount": 104, "handover_date": str(business_date()), "received_by": "Ramesh"}
    res = client.post(f"/api/projects/{project_id}/handovers", json=handover, headers=auth_header(users["exec"]))
    assert res.status_code == 201, res.text
    handover_id = res.json()["id"]
    res = client.post(f"/api/projects/{project_id}/handovers/{handover_id}/slip",
                      files={"file": ("slip.pdf", SLIP, "application/pdf")}, headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    if verify_slip:
        res = client.post(f"/api/projects/{project_id}/handovers/{handover_id}/verify", headers=auth_header(users["cfo"]))
        assert res.status_code == 200, res.text
    return project_id
