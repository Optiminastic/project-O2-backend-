"""Idempotent schema upgrades applied at startup.

Production does not run Alembic on deploy, and ``create_all()`` only creates
missing tables, never new columns or enum values. Each statement here is safe
to run on every start. Keep in step with the matching Alembic revision.
"""

import logging

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.config import settings

logger = logging.getLogger("o2.schema")

# Matches alembic revision d4a7c2e9f1b8 (invoice approval workflow).
INVOICE_WORKFLOW = (
    "ALTER TYPE invoicestatus ADD VALUE IF NOT EXISTS 'AWAITING_CLIENT'",
    "ALTER TYPE invoicestatus ADD VALUE IF NOT EXISTS 'CHANGES_REQUESTED'",
    "ALTER TYPE invoicestatus ADD VALUE IF NOT EXISTS 'CLIENT_APPROVED'",
    """
    DO $$ BEGIN
        CREATE TYPE clientapprovalmethod AS ENUM ('LINK', 'MANUAL');
    EXCEPTION WHEN duplicate_object THEN NULL;
    END $$
    """,
    """
    ALTER TABLE client_invoices
        ADD COLUMN IF NOT EXISTS proforma_number VARCHAR(60),
        ADD COLUMN IF NOT EXISTS proforma_date DATE,
        ADD COLUMN IF NOT EXISTS sac_code VARCHAR(12),
        ADD COLUMN IF NOT EXISTS created_by_id INTEGER REFERENCES users(id),
        ADD COLUMN IF NOT EXISTS client_approved_at TIMESTAMPTZ,
        ADD COLUMN IF NOT EXISTS client_approval_method clientapprovalmethod,
        ADD COLUMN IF NOT EXISTS client_approver_name VARCHAR(160),
        ADD COLUMN IF NOT EXISTS client_approval_note TEXT,
        ADD COLUMN IF NOT EXISTS change_request_note TEXT,
        ADD COLUMN IF NOT EXISTS change_requested_by VARCHAR(160),
        ADD COLUMN IF NOT EXISTS issued_by_id INTEGER REFERENCES users(id),
        ADD COLUMN IF NOT EXISTS issued_at TIMESTAMPTZ
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_client_invoices_proforma_number ON client_invoices (proforma_number)",
    "ALTER TABLE client_invoices ALTER COLUMN invoice_number DROP NOT NULL",
    "ALTER TABLE client_invoices ALTER COLUMN invoice_date DROP NOT NULL",
)


# Matches alembic revision e8b3f5a1c7d2 (mandatory agents). Runs in two parts
# around creating the in-house agent, which the backfill needs.
AGENTS_COLUMNS = (
    "ALTER TABLE agents ADD COLUMN IF NOT EXISTS is_house BOOLEAN NOT NULL DEFAULT false",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_agents_house ON agents (is_house) WHERE is_house",
)
AGENTS_BACKFILL = (
    # Records with no agent came in directly: credit the in-house agent (no commission).
    "UPDATE clients SET agent_id = (SELECT id FROM agents WHERE is_house) WHERE agent_id IS NULL",
    "UPDATE client_invoices SET agent_id = (SELECT id FROM agents WHERE is_house) WHERE agent_id IS NULL",
    "ALTER TABLE clients ALTER COLUMN agent_id SET NOT NULL",
    "ALTER TABLE client_invoices ALTER COLUMN agent_id SET NOT NULL",
)

# Matches alembic revision f2d9a6c4b1e3 (service catalogue). The services table
# itself is created by create_all() before these run.
SERVICES = (
    """
    ALTER TABLE client_invoices
        ADD COLUMN IF NOT EXISTS service_id INTEGER REFERENCES services(id),
        ADD COLUMN IF NOT EXISTS service_title VARCHAR(200)
    """,
)

# Matches alembic revision a7c3e9d2f4b6 (payments received by bank).
PAYMENTS_BANK = (
    "ALTER TYPE paymentmode ADD VALUE IF NOT EXISTS 'BANK'",
    "ALTER TABLE payments ADD COLUMN IF NOT EXISTS bank_name VARCHAR(120)",
)

# Matches alembic revision c5f1a8e3d7b9 (vendor onboarding). The
# vendor_bank_accounts table itself is created by create_all() before these run.
VENDOR_ONBOARDING = (
    """
    ALTER TABLE vendors
        ADD COLUMN IF NOT EXISTS msme_number VARCHAR(30),
        ADD COLUMN IF NOT EXISTS coi VARCHAR(120)
    """,
    # Carry each vendor's single legacy bank account into the new table, once.
    """
    INSERT INTO vendor_bank_accounts (vendor_id, account_holder, bank_name, account_number, ifsc_code, created_at, updated_at)
    SELECT v.id, COALESCE(v.bank_account_holder, v.business_name), COALESCE(v.bank_name, ''),
           v.account_number, COALESCE(v.ifsc_code, ''), now(), now()
    FROM vendors v
    WHERE v.account_number IS NOT NULL AND v.account_number <> ''
      AND NOT EXISTS (SELECT 1 FROM vendor_bank_accounts b WHERE b.vendor_id = v.id)
    """,
)

# Matches alembic revision d8a2f6c1e4b7 (projects). The projects and
# project_vendors tables are created by create_all() before these run.
PROJECTS = (
    "ALTER TABLE vendor_invoices ADD COLUMN IF NOT EXISTS project_id INTEGER REFERENCES projects(id)",
    "CREATE INDEX IF NOT EXISTS ix_vendor_invoices_project_id ON vendor_invoices (project_id)",
    # Each old per-vendor allocation becomes a project with that one vendor, once.
    """
    INSERT INTO projects (code, title, description, client_id, budget, start_date, end_date,
                          expected_report_date, status, created_at, updated_at)
    SELECT 'ALLOC-' || a.id, a.project_name, a.scope_of_work, a.client_id, a.agreed_cost, a.start_date,
           a.end_date, a.expected_report_date, a.status, now(), now()
    FROM vendor_allocations a
    WHERE NOT EXISTS (SELECT 1 FROM projects p WHERE lower(p.code) = lower('ALLOC-' || a.id))
    """,
    """
    INSERT INTO project_vendors (project_id, vendor_id, work_percent, agreed_cost, work_order_outdated,
                                 created_at, updated_at)
    SELECT p.id, a.vendor_id, a.allocation_percent, a.agreed_cost, false, now(), now()
    FROM vendor_allocations a
    JOIN projects p ON p.code = 'ALLOC-' || a.id
    WHERE NOT EXISTS (SELECT 1 FROM project_vendors pv WHERE pv.project_id = p.id)
    """,
    """
    UPDATE vendor_invoices vi SET project_id = p.id
    FROM projects p
    WHERE vi.project_id IS NULL AND vi.allocation_id IS NOT NULL AND p.code = 'ALLOC-' || vi.allocation_id
    """,
)

# Matches alembic revision e3b7c9a2d5f1 (GST and TDS tracking).
TAX_TRACKING = (
    """
    ALTER TABLE payments
        ADD COLUMN IF NOT EXISTS tds_certificate_number VARCHAR(60),
        ADD COLUMN IF NOT EXISTS tds_certificate_date DATE
    """,
    """
    ALTER TABLE vendor_invoices
        ADD COLUMN IF NOT EXISTS gst_rate DOUBLE PRECISION,
        ADD COLUMN IF NOT EXISTS is_interstate BOOLEAN NOT NULL DEFAULT false,
        ADD COLUMN IF NOT EXISTS cgst DOUBLE PRECISION,
        ADD COLUMN IF NOT EXISTS sgst DOUBLE PRECISION,
        ADD COLUMN IF NOT EXISTS igst DOUBLE PRECISION,
        ADD COLUMN IF NOT EXISTS vendor_gstin VARCHAR(30),
        ADD COLUMN IF NOT EXISTS tds_section VARCHAR(30),
        ADD COLUMN IF NOT EXISTS tds_deposited_on DATE,
        ADD COLUMN IF NOT EXISTS tds_challan_number VARCHAR(60)
    """,
    # Invoices paid "total minus TDS" before TDS counted towards settlement were left
    # Partially Paid with the TDS shown as pending. Settle them on cash plus TDS.
    """
    UPDATE client_invoices i
    SET amount_pending = GREATEST(ROUND((i.total_amount - s.settled)::numeric, 2), 0),
        status = CASE WHEN s.settled >= i.total_amount - 0.01 THEN 'FULLY_PAID'::invoicestatus ELSE i.status END
    FROM (
        SELECT invoice_id, SUM(amount + COALESCE(tds_deducted, 0)) AS settled
        FROM payments GROUP BY invoice_id
    ) s
    WHERE s.invoice_id = i.id AND i.status = 'PARTIALLY_PAID'
    """,
)


# Matches alembic revision f6c2b8d4a1e3 (project-based invoicing).
PROJECT_INVOICING = (
    """
    ALTER TABLE projects
        ADD COLUMN IF NOT EXISTS service_id INTEGER REFERENCES services(id),
        ADD COLUMN IF NOT EXISTS contract_value DOUBLE PRECISION NOT NULL DEFAULT 0
    """,
    "CREATE INDEX IF NOT EXISTS ix_projects_service_id ON projects (service_id)",
    "ALTER TABLE client_invoices ADD COLUMN IF NOT EXISTS project_id INTEGER REFERENCES projects(id)",
    "CREATE INDEX IF NOT EXISTS ix_client_invoices_project_id ON client_invoices (project_id)",
)


# Matches alembic revision a7d3e9c5b2f4 (forms per the PROJECT O2 sheet).
FORMS_PER_SHEET = (
    """
    ALTER TABLE clients
        ADD COLUMN IF NOT EXISTS msme BOOLEAN NOT NULL DEFAULT false,
        ADD COLUMN IF NOT EXISTS msme_number VARCHAR(40)
    """,
    """
    CREATE TABLE IF NOT EXISTS project_services (
        project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        service_id INTEGER NOT NULL REFERENCES services(id),
        PRIMARY KEY (project_id, service_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_project_services_service_id ON project_services (service_id)",
    # Projects made when a project billed one service keep it as their only service.
    """
    INSERT INTO project_services (project_id, service_id)
    SELECT id, service_id FROM projects WHERE service_id IS NOT NULL
    ON CONFLICT DO NOTHING
    """,
    """
    CREATE TABLE IF NOT EXISTS invoice_lines (
        id SERIAL PRIMARY KEY,
        invoice_id INTEGER NOT NULL REFERENCES client_invoices(id) ON DELETE CASCADE,
        position INTEGER NOT NULL DEFAULT 0,
        service_id INTEGER REFERENCES services(id),
        service_title VARCHAR(200) NOT NULL,
        description TEXT,
        sac_code VARCHAR(12),
        gst_rate DOUBLE PRECISION NOT NULL DEFAULT 18,
        taxable_value DOUBLE PRECISION NOT NULL DEFAULT 0,
        gst_amount DOUBLE PRECISION NOT NULL DEFAULT 0,
        cgst DOUBLE PRECISION NOT NULL DEFAULT 0,
        sgst DOUBLE PRECISION NOT NULL DEFAULT 0,
        igst DOUBLE PRECISION NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_invoice_lines_invoice_id ON invoice_lines (invoice_id)",
)


# Matches alembic revision b8e4f1a6c3d9 (our bank accounts, named with their last four digits).
COMPANY_BANKS = (
    """
    CREATE TABLE IF NOT EXISTS company_banks (
        id SERIAL PRIMARY KEY,
        name VARCHAR(160) NOT NULL,
        account_last4 VARCHAR(4) NOT NULL,
        is_active BOOLEAN NOT NULL DEFAULT true,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_company_banks_name_last4 ON company_banks (lower(name), account_last4)",
    "ALTER TABLE payments ADD COLUMN IF NOT EXISTS bank_account_id INTEGER REFERENCES company_banks(id)",
    "CREATE INDEX IF NOT EXISTS ix_payments_bank_account_id ON payments (bank_account_id)",
)


# Matches alembic revision c9f5a2b7d4e1 (one-time data steps, e.g. the standard service list).
DATA_UPGRADES = (
    """
    CREATE TABLE IF NOT EXISTS data_upgrades (
        name VARCHAR(80) PRIMARY KEY,
        applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
)


# Matches alembic revision d2b6e8a4c1f7 (coordinator role).
COORDINATOR_ROLE = ("ALTER TYPE userrole ADD VALUE IF NOT EXISTS 'COORDINATOR'",)


# Matches alembic revision e3c7f9b5d2a8 (one receipt across several invoices).
MULTI_INVOICE_RECEIPTS = (
    "ALTER TABLE payments ADD COLUMN IF NOT EXISTS receipt_ref VARCHAR(36)",
    "CREATE INDEX IF NOT EXISTS ix_payments_receipt_ref ON payments (receipt_ref)",
)


# Matches alembic revision f4d8a2c6e9b3 (group company vendors, default TDS section).
VENDOR_GROUP_AND_TDS = (
    "ALTER TABLE vendors ADD COLUMN IF NOT EXISTS is_group_company BOOLEAN NOT NULL DEFAULT false",
    "ALTER TABLE vendors ADD COLUMN IF NOT EXISTS default_tds_section VARCHAR(30)",
)


# Matches alembic revision a5e9b3d7f1c4 (e-invoice reference on tax invoices).
E_INVOICE = ("ALTER TABLE client_invoices ADD COLUMN IF NOT EXISTS irn VARCHAR(64)",)

# Vendor form per the sheet: MSME is a Yes/No, its Udyam number optional. A vendor
# that already has a Udyam number is an MSME.
VENDOR_MSME = (
    "ALTER TABLE vendors ADD COLUMN IF NOT EXISTS msme BOOLEAN NOT NULL DEFAULT false",
    "UPDATE vendors SET msme = true WHERE msme = false AND COALESCE(msme_number, '') <> ''",
)


# Matches alembic revision c8e2a6f4d1b7 (vendors assigned to projects per service).
# Each vendor already on a project becomes one assigned service: the project's first
# service at the vendor's full agreed cost, coded <project code>-V<nn>-S01. Old bills
# for that vendor on that project are charged against it.
PROJECT_VENDOR_SERVICES = (
    """
    CREATE TABLE IF NOT EXISTS vendor_services (
        vendor_id INTEGER NOT NULL REFERENCES vendors(id) ON DELETE CASCADE,
        service_id INTEGER NOT NULL REFERENCES services(id),
        PRIMARY KEY (vendor_id, service_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_vendor_services_service_id ON vendor_services (service_id)",
    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS last_vendor_seq INTEGER NOT NULL DEFAULT 0",
    """
    ALTER TABLE project_vendors
        ADD COLUMN IF NOT EXISTS vendor_seq INTEGER NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS last_service_seq INTEGER NOT NULL DEFAULT 0
    """,
    """
    CREATE TABLE IF NOT EXISTS project_vendor_services (
        id SERIAL PRIMARY KEY,
        project_vendor_id INTEGER NOT NULL REFERENCES project_vendors(id) ON DELETE CASCADE,
        service_id INTEGER NOT NULL REFERENCES services(id),
        code VARCHAR(60) NOT NULL UNIQUE,
        agreed_cost DOUBLE PRECISION NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_project_vendor_services_service UNIQUE (project_vendor_id, service_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_project_vendor_services_project_vendor_id ON project_vendor_services (project_vendor_id)",
    "CREATE INDEX IF NOT EXISTS ix_project_vendor_services_service_id ON project_vendor_services (service_id)",
    """
    CREATE TABLE IF NOT EXISTS vendor_invoice_lines (
        id SERIAL PRIMARY KEY,
        vendor_invoice_id INTEGER NOT NULL REFERENCES vendor_invoices(id) ON DELETE CASCADE,
        assignment_id INTEGER NOT NULL REFERENCES project_vendor_services(id),
        amount DOUBLE PRECISION NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_vendor_invoice_lines_vendor_invoice_id ON vendor_invoice_lines (vendor_invoice_id)",
    "CREATE INDEX IF NOT EXISTS ix_vendor_invoice_lines_assignment_id ON vendor_invoice_lines (assignment_id)",
    # Number the vendors already on each project V01, V02... in the order they were added.
    """
    UPDATE project_vendors pv SET vendor_seq = n.seq
    FROM (
        SELECT id, (SELECT COALESCE(MAX(vendor_seq), 0) FROM project_vendors x WHERE x.project_id = p.project_id)
                   + row_number() OVER (PARTITION BY project_id ORDER BY id) AS seq
        FROM project_vendors p WHERE vendor_seq = 0
    ) n
    WHERE pv.id = n.id
    """,
    """
    UPDATE projects p SET last_vendor_seq = s.top
    FROM (SELECT project_id, MAX(vendor_seq) AS top FROM project_vendors GROUP BY project_id) s
    WHERE s.project_id = p.id AND p.last_vendor_seq < s.top
    """,
    # One assigned service per existing vendor on a project with a service.
    """
    INSERT INTO project_vendor_services (project_vendor_id, service_id, code, agreed_cost, created_at, updated_at)
    SELECT pv.id, p.service_id, p.code || '-V' || lpad(pv.vendor_seq::text, 2, '0') || '-S01', pv.agreed_cost,
           now(), now()
    FROM project_vendors pv JOIN projects p ON p.id = pv.project_id
    WHERE p.service_id IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM project_vendor_services s WHERE s.project_vendor_id = pv.id)
    """,
    """
    UPDATE project_vendors pv SET last_service_seq = 1
    WHERE pv.last_service_seq = 0 AND EXISTS (SELECT 1 FROM project_vendor_services s WHERE s.project_vendor_id = pv.id)
    """,
    # The vendor provides the services it is assigned.
    """
    INSERT INTO vendor_services (vendor_id, service_id)
    SELECT DISTINCT pv.vendor_id, s.service_id
    FROM project_vendor_services s JOIN project_vendors pv ON pv.id = s.project_vendor_id
    ON CONFLICT DO NOTHING
    """,
    # An old bill on a project charges the vendor's service there, when it has exactly one.
    """
    INSERT INTO vendor_invoice_lines (vendor_invoice_id, assignment_id, amount)
    SELECT vi.id, MIN(s.id), vi.invoice_amount
    FROM vendor_invoices vi
    JOIN project_vendors pv ON pv.project_id = vi.project_id AND pv.vendor_id = vi.vendor_id
    JOIN project_vendor_services s ON s.project_vendor_id = pv.id
    WHERE NOT EXISTS (SELECT 1 FROM vendor_invoice_lines l WHERE l.vendor_invoice_id = vi.id)
    GROUP BY vi.id, vi.invoice_amount
    HAVING COUNT(s.id) = 1
    """,
)


# Matches alembic revision d9f3b7a2e5c1 (Optiminastic commission, vendor invoice
# documents, vendor payouts split over bills and their service lines).
VENDOR_PAYOUTS = (
    "ALTER TABLE vendors ADD COLUMN IF NOT EXISTS commission_rate DOUBLE PRECISION NOT NULL DEFAULT 0",
    """
    ALTER TABLE vendor_invoices
        ADD COLUMN IF NOT EXISTS commission_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS commission_amount DOUBLE PRECISION NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS amount_payable DOUBLE PRECISION NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS document_path VARCHAR(500),
        ADD COLUMN IF NOT EXISTS document_name VARCHAR(200)
    """,
    # Bills from before commissions: the vendor is paid the whole net payable.
    "UPDATE vendor_invoices SET amount_payable = net_payable - commission_amount WHERE amount_payable = 0 AND net_payable > 0",
    # The commission is no longer kept back: unpaid bills pay the vendor the whole net payable.
    # Bills with a payment released keep what they had, so nothing already paid is reopened.
    "UPDATE vendor_invoices SET amount_payable = net_payable WHERE status = 'PENDING' AND amount_payable < net_payable",
    "ALTER TABLE payment_approvals ADD COLUMN IF NOT EXISTS vendor_id INTEGER REFERENCES vendors(id)",
    "CREATE INDEX IF NOT EXISTS ix_payment_approvals_vendor_id ON payment_approvals (vendor_id)",
    """
    CREATE TABLE IF NOT EXISTS payout_allocations (
        id SERIAL PRIMARY KEY,
        approval_id INTEGER NOT NULL REFERENCES payment_approvals(id) ON DELETE CASCADE,
        vendor_invoice_id INTEGER NOT NULL REFERENCES vendor_invoices(id),
        line_id INTEGER REFERENCES vendor_invoice_lines(id),
        amount DOUBLE PRECISION NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_payout_allocations_approval_id ON payout_allocations (approval_id)",
    "CREATE INDEX IF NOT EXISTS ix_payout_allocations_vendor_invoice_id ON payout_allocations (vendor_invoice_id)",
    "CREATE INDEX IF NOT EXISTS ix_payout_allocations_line_id ON payout_allocations (line_id)",
    # A payout raised against one bill before allocations settles that bill.
    """
    INSERT INTO payout_allocations (approval_id, vendor_invoice_id, line_id, amount)
    SELECT a.id, a.vendor_invoice_id, NULL, a.net_payable
    FROM payment_approvals a
    WHERE a.vendor_invoice_id IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM payout_allocations x WHERE x.approval_id = a.id)
    """,
    """
    UPDATE payment_approvals a SET vendor_id = vi.vendor_id
    FROM vendor_invoices vi
    WHERE a.vendor_invoice_id = vi.id AND a.vendor_id IS NULL
    """,
)


# Matches alembic revision e1a4c7b9d2f6 (supplier details as printed on a vendor bill).
VENDOR_INVOICE_SUPPLIER = (
    """
    ALTER TABLE vendor_invoices
        ADD COLUMN IF NOT EXISTS supplier_name VARCHAR(200),
        ADD COLUMN IF NOT EXISTS supplier_address TEXT,
        ADD COLUMN IF NOT EXISTS supplier_coi VARCHAR(120)
    """,
)


# Matches alembic revision f7b2d5e8a3c4 (agent email optional, client's other emails).
AGENT_EMAIL_AND_CLIENT_EMAILS = (
    "ALTER TABLE agents ALTER COLUMN email DROP NOT NULL",
    "ALTER TABLE clients ADD COLUMN IF NOT EXISTS other_emails TEXT",
)


# Matches alembic revision b8d3f6a2c9e5 (the vendor GST check saved on each vendor invoice).
VENDOR_GST_CHECK = (
    """
    ALTER TABLE vendor_invoices
        ADD COLUMN IF NOT EXISTS gst_check_status VARCHAR(20),
        ADD COLUMN IF NOT EXISTS gst_check_message TEXT,
        ADD COLUMN IF NOT EXISTS gst_checked_at TIMESTAMPTZ
    """,
)


# Matches alembic revision c2e7a9d4f1b6 (Optiminastic's Form 26AS; clients' TAN).
FORM_26AS = (
    "ALTER TABLE clients ADD COLUMN IF NOT EXISTS tan VARCHAR(10)",
    "CREATE INDEX IF NOT EXISTS ix_clients_tan ON clients (tan)",
    """
    CREATE TABLE IF NOT EXISTS form_26as_statements (
        id SERIAL PRIMARY KEY,
        financial_year VARCHAR(7) NOT NULL,
        quarter INTEGER NOT NULL,
        pan VARCHAR(10),
        file_path VARCHAR(300) NOT NULL,
        file_name VARCHAR(200) NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_form_26as_quarter UNIQUE (financial_year, quarter)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS form_26as_deductors (
        id SERIAL PRIMARY KEY,
        statement_id INTEGER NOT NULL REFERENCES form_26as_statements(id) ON DELETE CASCADE,
        tan VARCHAR(10) NOT NULL,
        name VARCHAR(200) NOT NULL,
        amount_paid NUMERIC(14, 2) NOT NULL,
        tds_deducted NUMERIC(14, 2) NOT NULL,
        tds_deposited NUMERIC(14, 2) NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_form_26as_deductors_statement_id ON form_26as_deductors (statement_id)",
    "CREATE INDEX IF NOT EXISTS ix_form_26as_deductors_tan ON form_26as_deductors (tan)",
)


def _run(engine: Engine, statements: tuple[str, ...]) -> None:
    # AUTOCOMMIT: ALTER TYPE ... ADD VALUE must not share a transaction with later statements.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        for stmt in statements:
            try:
                conn.execute(text(stmt))
            except Exception as exc:  # noqa: BLE001 - log and keep starting; the API reports real failures
                logger.error("Schema upgrade failed: %s (%s)", stmt.strip().splitlines()[0], exc)


# Matches alembic revision e1a7c3f9b2d4 (Ask O2 assistant). The tables come from create_all;
# this keeps the pending-action lookup fast on databases created before the model had the index.
# Matches alembic revision a3c8e1f5b9d2 (cash received / paid out to agents, against UPS codes).
CASH = (
    """
    CREATE TABLE IF NOT EXISTS cash_entries (
        id SERIAL PRIMARY KEY,
        direction VARCHAR(3) NOT NULL,
        entry_date DATE NOT NULL,
        amount DOUBLE PRECISION NOT NULL DEFAULT 0,
        agent_id INTEGER REFERENCES agents(id),
        note TEXT,
        created_by_id INTEGER REFERENCES users(id),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_cash_entries_direction ON cash_entries (direction)",
    "CREATE INDEX IF NOT EXISTS ix_cash_entries_entry_date ON cash_entries (entry_date)",
    "CREATE INDEX IF NOT EXISTS ix_cash_entries_agent_id ON cash_entries (agent_id)",
    """
    CREATE TABLE IF NOT EXISTS cash_entry_lines (
        id SERIAL PRIMARY KEY,
        entry_id INTEGER NOT NULL REFERENCES cash_entries(id) ON DELETE CASCADE,
        assignment_id INTEGER NOT NULL REFERENCES project_vendor_services(id),
        amount DOUBLE PRECISION NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_cash_entry_lines_entry_id ON cash_entry_lines (entry_id)",
    "CREATE INDEX IF NOT EXISTS ix_cash_entry_lines_assignment_id ON cash_entry_lines (assignment_id)",
)


# Matches alembic revision f2c8a5e1b7d4 (cash agents: their own list, each cash entry through one).
CASH_AGENTS = (
    """
    CREATE TABLE IF NOT EXISTS cash_agents (
        id SERIAL PRIMARY KEY,
        name VARCHAR(200) NOT NULL,
        phone VARCHAR(40),
        commission_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
        is_group_company BOOLEAN NOT NULL DEFAULT false,
        is_active BOOLEAN NOT NULL DEFAULT true,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_cash_agents_name ON cash_agents (name)",
    """
    ALTER TABLE cash_entries
        ADD COLUMN IF NOT EXISTS cash_agent_id INTEGER REFERENCES cash_agents(id),
        ADD COLUMN IF NOT EXISTS commission_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS commission_amount DOUBLE PRECISION NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS vendor_id INTEGER REFERENCES vendors(id)
    """,
    "CREATE INDEX IF NOT EXISTS ix_cash_entries_cash_agent_id ON cash_entries (cash_agent_id)",
    "CREATE INDEX IF NOT EXISTS ix_cash_entries_vendor_id ON cash_entries (vendor_id)",
)


# Matches alembic revision a7c3e9d2f5b8 (TDS checks: the vendor's PAN status, clients' Form 16A).
TDS_CHECKS = (
    """
    ALTER TABLE vendors
        ADD COLUMN IF NOT EXISTS pan_status VARCHAR(20),
        ADD COLUMN IF NOT EXISTS pan_checked_at TIMESTAMPTZ
    """,
    """
    CREATE TABLE IF NOT EXISTS client_tds_certificates (
        id SERIAL PRIMARY KEY,
        client_id INTEGER NOT NULL REFERENCES clients(id),
        financial_year VARCHAR(7) NOT NULL,
        quarter INTEGER NOT NULL,
        certificate_number VARCHAR(60) NOT NULL,
        certificate_date DATE NOT NULL,
        tds_amount DOUBLE PRECISION NOT NULL,
        file_path VARCHAR(300) NOT NULL,
        file_name VARCHAR(200) NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_client_tds_certificate_quarter UNIQUE (client_id, financial_year, quarter)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_client_tds_certificates_client_id ON client_tds_certificates (client_id)",
)


# Matches alembic revision d8e2f4a6c1b9 (a client's MOU and proposal files).
CLIENT_DOCUMENTS = (
    """
    ALTER TABLE clients
        ADD COLUMN IF NOT EXISTS mou_path VARCHAR(500),
        ADD COLUMN IF NOT EXISTS mou_name VARCHAR(200)
    """,
)

# The proposal file was dropped: clients carry only the MOU.
CLIENT_PROPOSAL_DROPPED = (
    """
    ALTER TABLE clients
        DROP COLUMN IF EXISTS proposal_path,
        DROP COLUMN IF EXISTS proposal_name
    """,
)


# Matches alembic revision b3d7f1a9c5e2 (when the client MOU was last emailed).
PROJECT_MOU = ("ALTER TABLE projects ADD COLUMN IF NOT EXISTS mou_sent_at TIMESTAMPTZ",)


ASSISTANT = ("CREATE INDEX IF NOT EXISTS ix_assistant_actions_status ON assistant_actions (status)",)


# Cash settlement flow (docs/superpowers/specs/2026-12-08-cash-settlement-design.md).
INSERT_ONLY_FUNCTION = """
    CREATE OR REPLACE FUNCTION o2_insert_only() RETURNS trigger AS $$
    BEGIN
        IF TG_OP = 'DELETE' AND current_setting('o2.allow_wipe', true) = 'on' THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION '% rows are insert-only', TG_TABLE_NAME;
    END
    $$ LANGUAGE plpgsql
"""
# Triggers are attached to every entry.
INSERT_ONLY_TABLES = (
    "settlement_snapshots", "settlement_events", "cash_receipt_corrections", "invoice_agent_events", "ca_clearance_events",
)


def insert_only_trigger(table: str) -> tuple[str, ...]:
    # One statement (PostgreSQL 14+), so there is never a moment at startup when the table has no trigger.
    return (
        f"CREATE OR REPLACE TRIGGER {table}_insert_only BEFORE UPDATE OR DELETE ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION o2_insert_only()",
    )


SETTLEMENT = (
    "ALTER TABLE vendors ADD COLUMN IF NOT EXISTS bill_share_rate NUMERIC(8,4)",
    "ALTER TABLE vendors ADD COLUMN IF NOT EXISTS cash_return_fee_rate NUMERIC(8,4)",
    """ALTER TABLE cash_entries
        ADD COLUMN IF NOT EXISTS gross_amount NUMERIC(18,6),
        ADD COLUMN IF NOT EXISTS voided_at TIMESTAMPTZ,
        ADD COLUMN IF NOT EXISTS voided_by_id INTEGER REFERENCES users(id),
        ADD COLUMN IF NOT EXISTS void_reason TEXT,
        ADD COLUMN IF NOT EXISTS replaces_entry_id INTEGER UNIQUE REFERENCES cash_entries(id)""",
    """ALTER TABLE client_invoices
        ADD COLUMN IF NOT EXISTS agent_commission_rate NUMERIC(8,4),
        ADD COLUMN IF NOT EXISTS agent_commission_amount NUMERIC(18,6)""",
    """CREATE TABLE IF NOT EXISTS agent_cash_handovers (
        id SERIAL PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        agent_id INTEGER NOT NULL REFERENCES agents(id),
        amount NUMERIC(18,6) NOT NULL CHECK (amount > 0),
        handover_date DATE NOT NULL,
        received_by VARCHAR(160) NOT NULL,
        created_by_id INTEGER REFERENCES users(id),
        slip_path VARCHAR(500), slip_name VARCHAR(200),
        slip_uploaded_by_id INTEGER REFERENCES users(id), slip_uploaded_at TIMESTAMPTZ,
        slip_verified_by_id INTEGER REFERENCES users(id), slip_verified_at TIMESTAMPTZ,
        voided_at TIMESTAMPTZ, voided_by_id INTEGER REFERENCES users(id), void_reason TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS ix_agent_cash_handovers_project_id ON agent_cash_handovers (project_id)",
    "CREATE INDEX IF NOT EXISTS ix_agent_cash_handovers_agent_id ON agent_cash_handovers (agent_id)",
    """CREATE TABLE IF NOT EXISTS settlement_snapshots (
        id SERIAL PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        version INTEGER NOT NULL,
        snapshot JSONB NOT NULL,
        content_hash VARCHAR(64) NOT NULL,
        finalized_by_id INTEGER NOT NULL REFERENCES users(id),
        finalized_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_settlement_snapshots_project_version UNIQUE (project_id, version))""",
    """CREATE TABLE IF NOT EXISTS project_settlements (
        id SERIAL PRIMARY KEY,
        project_id INTEGER NOT NULL UNIQUE REFERENCES projects(id),
        status VARCHAR(20) NOT NULL DEFAULT 'Draft',
        current_snapshot_id INTEGER REFERENCES settlement_snapshots(id),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS settlement_events (
        id SERIAL PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        from_status VARCHAR(20) NOT NULL, to_status VARCHAR(20) NOT NULL,
        snapshot_id INTEGER REFERENCES settlement_snapshots(id),
        reason TEXT,
        user_id INTEGER NOT NULL REFERENCES users(id),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS ix_settlement_events_project_id ON settlement_events (project_id)",
    """CREATE TABLE IF NOT EXISTS cash_receipt_corrections (
        id SERIAL PRIMARY KEY,
        cash_entry_id INTEGER NOT NULL REFERENCES cash_entries(id),
        old_gross_amount NUMERIC(18,6), new_gross_amount NUMERIC(18,6) NOT NULL,
        old_commission_amount NUMERIC(18,6), new_commission_amount NUMERIC(18,6) NOT NULL,
        reason TEXT NOT NULL,
        corrected_by_id INTEGER NOT NULL REFERENCES users(id),
        corrected_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS ix_cash_receipt_corrections_entry ON cash_receipt_corrections (cash_entry_id)",
    """CREATE TABLE IF NOT EXISTS invoice_agent_events (
        id SERIAL PRIMARY KEY,
        invoice_id INTEGER NOT NULL REFERENCES client_invoices(id),
        kind VARCHAR(40) NOT NULL,
        old_agent_id INTEGER REFERENCES agents(id), new_agent_id INTEGER REFERENCES agents(id),
        old_rate NUMERIC(8,4), new_rate NUMERIC(8,4),
        old_amount NUMERIC(18,6), new_amount NUMERIC(18,6),
        reason TEXT,
        user_id INTEGER REFERENCES users(id),
        batch_id VARCHAR(36),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS ix_invoice_agent_events_invoice ON invoice_agent_events (invoice_id)",
    "ALTER TABLE invoice_agent_events ADD COLUMN IF NOT EXISTS batch_id VARCHAR(36)",
    "CREATE INDEX IF NOT EXISTS ix_invoice_agent_events_batch ON invoice_agent_events (batch_id)",
    """CREATE TABLE IF NOT EXISTS ca_clearance_events (
        id SERIAL PRIMARY KEY,
        gate_key VARCHAR(40) NOT NULL,
        action VARCHAR(10) NOT NULL CHECK (action IN ('enabled', 'disabled')),
        document_path VARCHAR(500), document_name VARCHAR(200), document_sha256 VARCHAR(64),
        note TEXT, reason TEXT,
        user_id INTEGER NOT NULL REFERENCES users(id),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_ca_clearance_enable_has_letter CHECK (action <> 'enabled' OR document_path IS NOT NULL),
        CONSTRAINT ck_ca_clearance_disable_has_reason CHECK (action <> 'disabled' OR reason IS NOT NULL))""",
    """CREATE TABLE IF NOT EXISTS compliance_gates (
        id SERIAL PRIMARY KEY,
        key VARCHAR(40) NOT NULL UNIQUE,
        enabled BOOLEAN NOT NULL DEFAULT false,
        current_event_id INTEGER REFERENCES ca_clearance_events(id),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    "INSERT INTO compliance_gates (key, enabled) VALUES ('cash_settlement', false) ON CONFLICT (key) DO NOTHING",
    INSERT_ONLY_FUNCTION,
    *(stmt for table in INSERT_ONLY_TABLES for stmt in insert_only_trigger(table)),
)

# Matches alembic revision e6b2d8f4a1c3 (tiered payout approvals: Head of Finance, CFO, CEO).
# Existing payouts keep approval_round 0, which is how a payout already waiting for the CEO
# stays approvable by the CEO alone.
PAYOUT_STAGES = (
    "ALTER TYPE approvalstatus ADD VALUE IF NOT EXISTS 'SUBMITTED_HOF' BEFORE 'SUBMITTED_CFO'",
    "ALTER TYPE approvalstatus ADD VALUE IF NOT EXISTS 'HOF_REJECTED' BEFORE 'SUBMITTED_CFO'",
    "ALTER TABLE payment_approvals ADD COLUMN IF NOT EXISTS approval_round INTEGER NOT NULL DEFAULT 0",
    """CREATE TABLE IF NOT EXISTS payout_stage_approvals (
        id SERIAL PRIMARY KEY,
        approval_id INTEGER NOT NULL REFERENCES payment_approvals(id),
        round INTEGER NOT NULL,
        stage VARCHAR(20) NOT NULL,
        user_id INTEGER NOT NULL REFERENCES users(id),
        approver_name VARCHAR(120) NOT NULL,
        approver_role VARCHAR(40) NOT NULL,
        comment TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_payout_stage_approvals_stage UNIQUE (approval_id, round, stage),
        CONSTRAINT uq_payout_stage_approvals_user UNIQUE (approval_id, round, user_id))""",
    "CREATE INDEX IF NOT EXISTS ix_payout_stage_approvals_approval_id ON payout_stage_approvals (approval_id)",
    INSERT_ONLY_FUNCTION,
    *insert_only_trigger("payout_stage_approvals"),
)

# Matches alembic revision f3a9c6e2d8b1 (payout approval table: OM, CM, Head of Finance, CFO,
# Admin by amount). Existing payouts keep approval_scheme 1 and finish on the chain they started.
APPROVAL_TABLE = (
    "ALTER TYPE userrole ADD VALUE IF NOT EXISTS 'COMPLIANCE_MANAGER'",
    "ALTER TYPE approvalstatus ADD VALUE IF NOT EXISTS 'SUBMITTED_OM' BEFORE 'SUBMITTED_HOF'",
    "ALTER TYPE approvalstatus ADD VALUE IF NOT EXISTS 'OM_REJECTED' BEFORE 'SUBMITTED_HOF'",
    "ALTER TYPE approvalstatus ADD VALUE IF NOT EXISTS 'SUBMITTED_CM' BEFORE 'SUBMITTED_HOF'",
    "ALTER TYPE approvalstatus ADD VALUE IF NOT EXISTS 'CM_REJECTED' BEFORE 'SUBMITTED_HOF'",
    "ALTER TABLE payment_approvals ADD COLUMN IF NOT EXISTS approval_scheme INTEGER NOT NULL DEFAULT 1",
)

# The in-house agent earns no commission by fixed rule. Older issued invoices of that agent get
# 0% and Rs 0, with one insert-only event and one audit entry each. Touches only invoices whose
# rate is still null, so running it again changes nothing.
HOUSE_AGENT_COMMISSION_BACKFILL = """
    WITH targets AS (
        SELECT ci.id, ci.invoice_number, ci.agent_id
        FROM client_invoices ci JOIN agents a ON a.id = ci.agent_id
        WHERE a.is_house AND ci.invoice_number IS NOT NULL AND ci.agent_commission_rate IS NULL
        FOR UPDATE OF ci
    ), updated AS (
        UPDATE client_invoices ci SET agent_commission_rate = 0, agent_commission_amount = 0
        FROM targets t WHERE ci.id = t.id
        RETURNING t.id, t.invoice_number, t.agent_id
    ), events AS (
        INSERT INTO invoice_agent_events (invoice_id, kind, new_agent_id, new_rate, new_amount, reason)
        SELECT id, 'house_agent_zero', agent_id, 0, 0, 'Fixed rule: the in-house agent earns no commission.' FROM updated
        RETURNING invoice_id
    )
    INSERT INTO audit_logs (actor_name, actor_role, action, entity_type, entity_id, detail)
    SELECT 'System', 'SYSTEM', 'Recorded in-house agent commission', 'ClientInvoice', u.id,
           u.invoice_number || ' Opti 0% = ₹0 (fixed rule)'
    FROM updated u JOIN events e ON e.invoice_id = u.id
"""


def backfill_house_agent_commission(engine: Engine) -> int:
    with engine.begin() as conn:
        return conn.execute(text(HOUSE_AGENT_COMMISSION_BACKFILL)).rowcount


# One-time access reset asked for on 18 Dec 2026: keep only this admin, who invites everyone again.
ACCESS_RESET_JOB = "2026-12-18-keep-only-sakshi"
ACCESS_RESET_KEEP_EMAIL = "sakshi@optiminastic.com"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", None}


def reset_access_once(engine: Engine, job: str = ACCESS_RESET_JOB, keep_email: str = ACCESS_RESET_KEEP_EMAIL) -> None:
    """Once per database: make ``keep_email`` the only active user, as Admin/CEO (who invites people),
    deactivate everyone else (their sessions stop working at once) and cancel pending invitations.
    Users are deactivated, not deleted, so the records they made keep their names."""
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS one_time_jobs (name TEXT PRIMARY KEY, ran_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        claimed = conn.execute(text("INSERT INTO one_time_jobs (name) VALUES (:job) ON CONFLICT DO NOTHING"), {"job": job}).rowcount
        if not claimed:
            return
        kept = conn.execute(
            text("UPDATE users SET role = 'ADMIN_CEO', is_active = true WHERE email = :email"), {"email": keep_email}
        ).rowcount
        if not kept:
            logger.error("Access reset %s skipped: no user %s, so nobody was deactivated.", job, keep_email)
            return
        revoked = conn.execute(text("UPDATE users SET is_active = false WHERE email <> :email AND is_active"), {"email": keep_email}).rowcount
        invites = conn.execute(text("UPDATE invitations SET status = 'REVOKED' WHERE status = 'PENDING'")).rowcount
        logger.warning("Access reset %s: kept %s as Admin/CEO, deactivated %d users, revoked %d invitations.",
                       job, keep_email, revoked, invites)


USERS_DELETE_JOB = "2026-12-22-delete-all-users-but-sakshi"
# Users referenced from these columns go when their row is deleted; every other reference is emptied.
FK_CASCADE = "c"


def _references_to_users(conn) -> list[tuple[str, str, str]]:
    """(table, column, on-delete action) for every foreign key that points at users."""
    return conn.execute(text("""
        SELECT c.conrelid::regclass::text, a.attname, c.confdeltype
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
        WHERE c.contype = 'f' AND c.confrelid = 'users'::regclass""")).all()


def delete_users_once(engine: Engine, job: str = USERS_DELETE_JOB, keep_email: str = ACCESS_RESET_KEEP_EMAIL) -> None:
    """Once per database: delete every user except ``keep_email`` (made Admin/CEO) and every invitation,
    keeping all business records. Records that named a deleted user keep their stored names (audit log,
    approver names) and have the user link emptied. Insert-only history tables are opened for that one
    update inside the same transaction, so either everything happens or nothing does."""
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS one_time_jobs (name TEXT PRIMARY KEY, ran_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        claimed = conn.execute(text("INSERT INTO one_time_jobs (name) VALUES (:job) ON CONFLICT DO NOTHING"), {"job": job}).rowcount
        if not claimed:
            return
        conn.execute(text(f"SET LOCAL lock_timeout = '{ONE_TIME_JOB_LOCK_TIMEOUT}'"))
        kept = conn.execute(
            text("UPDATE users SET role = 'ADMIN_CEO', is_active = true WHERE email = :email RETURNING id"), {"email": keep_email}
        ).scalar()
        if kept is None:
            logger.error("User delete %s skipped: no user %s, so nobody was deleted.", job, keep_email)
            return
        conn.execute(text("DELETE FROM invitations"))
        for table, column, on_delete in _references_to_users(conn):
            if on_delete == FK_CASCADE:
                continue
            guarded = table in INSERT_ONLY_TABLES
            if guarded:
                conn.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER {table}_insert_only"))
            conn.execute(text(f'ALTER TABLE {table} ALTER COLUMN "{column}" DROP NOT NULL'))
            conn.execute(text(f'UPDATE {table} SET "{column}" = NULL WHERE "{column}" IS NOT NULL AND "{column}" <> :kept'),
                         {"kept": kept})
            if guarded:
                conn.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER {table}_insert_only"))
        deleted = conn.execute(text("DELETE FROM users WHERE id <> :kept"), {"kept": kept}).rowcount
        logger.warning("User delete %s: kept %s as Admin/CEO, deleted %d users and all invitations.", job, keep_email, deleted)


# Matches alembic revision a9e4c1d7b3f2 (Ops role: records cash, nothing else).
OPERATIONS_ROLE = ("ALTER TYPE userrole ADD VALUE IF NOT EXISTS 'OPERATIONS'",)

# Matches alembic revision b4d7e2a9c6f1 (the Form 16A we issue each vendor per quarter).
VENDOR_FORM_16A = (
    """
    CREATE TABLE IF NOT EXISTS vendor_tds_certificates (
        id SERIAL PRIMARY KEY,
        vendor_id INTEGER NOT NULL REFERENCES vendors(id),
        financial_year VARCHAR(7) NOT NULL,
        quarter INTEGER NOT NULL,
        certificate_number VARCHAR(60) NOT NULL,
        certificate_date DATE NOT NULL,
        tds_amount DOUBLE PRECISION NOT NULL,
        file_path VARCHAR(300) NOT NULL,
        file_name VARCHAR(200) NOT NULL,
        emailed_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_vendor_tds_certificate_quarter UNIQUE (vendor_id, financial_year, quarter)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_vendor_tds_certificates_vendor_id ON vendor_tds_certificates (vendor_id)",
)


# Every API worker runs these at startup; this lock makes them take turns instead of racing for table locks.
UPGRADE_LOCK_KEY = 702_202_612
# A one-time job waits this long for a table lock, then gives up and retries at the next start.
ONE_TIME_JOB_LOCK_TIMEOUT = "15s"


def apply(engine: Engine) -> None:
    if engine.dialect.name != "postgresql":
        return
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as lock_conn:
        lock_conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": UPGRADE_LOCK_KEY})
        try:
            _apply(engine)
        finally:
            lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": UPGRADE_LOCK_KEY})


def _run_one_time_job(job, engine: Engine) -> None:
    # A failed job rolls back (its claim too) and runs again at the next start; it never stops the API.
    try:
        job(engine)
    except Exception:  # noqa: BLE001 - log and keep starting
        logger.exception("One-time job %s failed; it will retry at the next start.", job.__name__)


def _apply(engine: Engine) -> None:
    _run(
        engine,
        INVOICE_WORKFLOW + AGENTS_COLUMNS + SERVICES + PAYMENTS_BANK + VENDOR_ONBOARDING + PROJECTS + TAX_TRACKING
        + PROJECT_INVOICING + FORMS_PER_SHEET + COMPANY_BANKS + DATA_UPGRADES + COORDINATOR_ROLE + MULTI_INVOICE_RECEIPTS
        + VENDOR_GROUP_AND_TDS + E_INVOICE + VENDOR_MSME + PROJECT_VENDOR_SERVICES + VENDOR_PAYOUTS
        + VENDOR_INVOICE_SUPPLIER + AGENT_EMAIL_AND_CLIENT_EMAILS + ASSISTANT + CASH + CLIENT_DOCUMENTS + CLIENT_PROPOSAL_DROPPED + CASH_AGENTS + TDS_CHECKS
        + PROJECT_MOU + SETTLEMENT + PAYOUT_STAGES + VENDOR_GST_CHECK + FORM_26AS + APPROVAL_TABLE + OPERATIONS_ROLE + VENDOR_FORM_16A,
    )
    _ensure_house_agent(engine)
    backfill_house_agent_commission(engine)
    _ensure_group_co_cash_agent(engine)
    if settings.seed_service_catalogue:
        _seed_service_catalogue(engine)
    _run(engine, AGENTS_BACKFILL)
    if engine.url.host not in LOCAL_HOSTS:  # production only, never a local or test database
        _run_one_time_job(reset_access_once, engine)
        _run_one_time_job(delete_users_once, engine)


def _seed_service_catalogue(engine: Engine) -> None:
    from app.services.catalogue_seed import seed_standard_services  # local import: services import models

    try:
        with Session(engine) as db:
            seed_standard_services(db)
            db.commit()
    except Exception as exc:  # noqa: BLE001 - never block startup over the catalogue
        logger.error("Adding the standard service list failed: %s", exc)


def _ensure_group_co_cash_agent(engine: Engine) -> None:
    from app.services.cash_agents import ensure_group_co_cash_agent  # local import: services import models

    with Session(engine) as db:
        ensure_group_co_cash_agent(db)
        db.commit()


def _ensure_house_agent(engine: Engine) -> None:
    from app.services.agents import ensure_house_agent  # local import: services import models

    with Session(engine) as db:
        ensure_house_agent(db)
        db.commit()
