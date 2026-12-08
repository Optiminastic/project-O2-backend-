"""Builders shared by the cash settlement tests."""

import threading
import time
from decimal import Decimal

from app.database import SessionLocal
from app.models import Agent, CashAgent, Vendor
from tests.conftest import assignment_for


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
