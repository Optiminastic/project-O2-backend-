"""Test harness: a dedicated Postgres database, never the real one.

The environment is set before ``app`` is imported because ``app.config`` and
``app.database`` read settings at import time.
"""

import os
import re

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://o2_admin:o2_secret@localhost:5544/projecto2_test",
)
# The database name must end in _test, optionally numbered (projecto2_test2) for parallel runs.
if not re.search(r"_test\d*$", TEST_DATABASE_URL.rsplit("/", 1)[-1]):
    raise RuntimeError(f"Refusing to run tests against a non-test database: {TEST_DATABASE_URL}")

os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["SMTP_HOST"] = ""  # never send real email from tests
os.environ["FRONTEND_ORIGIN"] = "http://testserver"
os.environ["COMPANY_LEGAL_NAME"] = "Test Supplier Pvt Ltd"
os.environ["COMPANY_GSTIN"] = "27AAAAA0000A1Z5"
os.environ["COMPANY_STATE"] = "Maharashtra"
os.environ["SEED_SERVICE_CATALOGUE"] = "false"  # tests seed their own services
os.environ["RATE_LIMIT_ENABLED"] = "false"  # tests/test_rate_limit.py turns it on for itself

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.config import settings  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Client, Project, Service, User, UserRole  # noqa: E402
from app.services.agents import ensure_house_agent, house_agent  # noqa: E402
from app.services.cash_agents import ensure_group_co_cash_agent  # noqa: E402

assert settings.database_url == TEST_DATABASE_URL, "settings did not pick up the test database"


DEFAULT_SERVICE_TITLE = "Finance retainer"


def default_service_id() -> int:
    """The service seeded for every test; invoices cannot be created without one."""
    with SessionLocal() as session:
        return session.query(Service).filter(Service.title == DEFAULT_SERVICE_TITLE).one().id


def project_id_for(client: Client | int, service_id: int | None = None) -> int:
    """A project for the client on the given (or default) service, ready to invoice. One per pair."""
    client_id = client if isinstance(client, int) else client.id
    service_id = service_id or default_service_id()
    code = f"TEST-{client_id}-{service_id}"
    with SessionLocal() as session:
        project = session.query(Project).filter(Project.code == code).first()
        if project is None:
            project = Project(code=code, title="Test engagement", client_id=client_id, service_id=service_id)
            project.services = [session.get(Service, service_id)]
            session.add(project)
            session.commit()
        return project.id


def assignment_for(vendor_id: int, client_id: int | None = None, agreed_cost: float = 1_000_000) -> int:
    """The id of an assigned project service (the default service) for the vendor, ready to bill.

    One per (vendor, client); the vendor is given the service if it does not provide it yet.
    With no client, a stand-in client is used.
    """
    from app.models import ProjectVendor, ProjectVendorService, Vendor  # noqa: PLC0415

    if client_id is None:
        with SessionLocal() as session:
            stand_in = session.query(Client).filter(Client.email == "projects@standin.example").first()
            if stand_in is None:
                stand_in = Client(business_name="Stand-in Client", email="projects@standin.example",
                                  agent_id=house_agent(session).id)
                session.add(stand_in)
                session.commit()
            client_id = stand_in.id
    project_id = project_id_for(client_id)
    with SessionLocal() as session:
        project = session.get(Project, project_id)
        service = session.get(Service, default_service_id())
        vendor = session.get(Vendor, vendor_id)
        if service not in vendor.services:
            vendor.services.append(service)
        pv = next((x for x in project.vendors if x.vendor_id == vendor_id), None)
        if pv is None:
            project.last_vendor_seq = (project.last_vendor_seq or 0) + 1
            pv = ProjectVendor(vendor_id=vendor_id, vendor_seq=project.last_vendor_seq, last_service_seq=1,
                               agreed_cost=agreed_cost)
            pv.services = [ProjectVendorService(service_id=service.id, agreed_cost=agreed_cost,
                                                code=f"{project.code}-V{pv.vendor_seq:02d}-S01")]
            project.vendors.append(pv)
            session.commit()
        return pv.services[0].id


@pytest.fixture(scope="session", autouse=True)
def _schema():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture(autouse=True)
def _no_live_gst_registry(monkeypatch):
    # Tests never call the real GST registry or PAN check; a test that needs one turns on mock mode.
    monkeypatch.setattr(settings, "gst_api_key", "")
    monkeypatch.setattr(settings, "gst_api_mock", False)
    monkeypatch.setattr(settings, "sandbox_api_key", "")
    monkeypatch.setattr(settings, "sandbox_api_secret", "")
    monkeypatch.setattr(settings, "sandbox_api_mock", False)


@pytest.fixture(autouse=True)
def _clean_tables():
    # The app guarantees the in-house "Opti" agent exists (created at startup).
    with SessionLocal() as session:
        ensure_house_agent(session)
        ensure_group_co_cash_agent(session)
        session.add(Service(title=DEFAULT_SERVICE_TITLE, description="Monthly finance retainer", sac_code="998311", gst_rate=18))
        session.commit()
    yield
    names = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _make_user(db, email: str, role: UserRole) -> User:
    user = User(name=email.split("@")[0].title(), email=email, hashed_password=hash_password("x"), role=role)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def auth_header(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user.email, user.role.value, user.name)}"}


@pytest.fixture
def users(db):
    return {
        "exec": _make_user(db, "exec@optiminastic.com", UserRole.FINANCE_EXECUTIVE),
        "manager": _make_user(db, "manager@optiminastic.com", UserRole.FINANCE_MANAGER),
        "cfo": _make_user(db, "cfo@optiminastic.com", UserRole.CFO),
        "ceo": _make_user(db, "ceo@optiminastic.com", UserRole.ADMIN_CEO),
        "coordinator": _make_user(db, "coordinator@optiminastic.com", UserRole.COORDINATOR),
        "compliance": _make_user(db, "compliance@optiminastic.com", UserRole.COMPLIANCE_MANAGER),
    }


@pytest.fixture
def client_row(db):
    row = Client(
        business_name="Acme Traders",
        email="accounts@acme.example",
        gst_number="27BBBBB1111B1Z5",
        agent_id=house_agent(db).id,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


VENDOR_HDFC = {
    "account_holder": "Quanta Research LLP", "bank_name": "HDFC Bank",
    "account_number": "50100123456789", "ifsc_code": "hdfc0001234",
}


def vendor_body(**overrides) -> dict:
    """A complete vendor as the onboarding form sends it."""
    return {
        "business_name": "Quanta Research",
        "email": "accounts@quanta.example",
        "gst_number": "27AAGFQ1234C1ZO",
        "address": "4th Floor, Kamala Mills, Lower Parel, Mumbai 400013",
        "msme": True,
        "msme_number": "udyam-mh-26-0012345",
        "coi": "U72900MH2015PTC123456",
        "bank_accounts": [VENDOR_HDFC],
        **overrides,
    }


def client_body(**overrides) -> dict:
    """A complete client as the intake form sends it: every form field is required."""
    return {
        "business_name": "Globex",
        "email": "ap@globex.example",
        "gst_number": "27AAGFQ1234C1ZO",
        "billing_address": "12 Nariman Point, Mumbai 400021",
        "coi": "U72900MH2015PTC123456",
        "msme": False,
        **overrides,
    }
