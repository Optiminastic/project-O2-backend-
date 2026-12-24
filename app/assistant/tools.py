"""What the assistant can do: one entry per O2 API action. Each tool's input schema is read from the
app's own OpenAPI document, so a tool always matches the endpoint it calls.

Adding a tool is one line in ``TOOLS``. Reads run at once; writes become a confirm card; downloads
show a button. Nothing under /auth, /public or /admin is ever a tool.
"""

from dataclasses import dataclass
from typing import Literal

Kind = Literal["read", "write", "download"]
MAX_REF_DEPTH = 8


@dataclass(frozen=True)
class Tool:
    name: str
    kind: Kind
    method: str
    path: str  # under the API prefix, e.g. "/projects/{project_id}"
    description: str
    # Write tools: the confirm card's sentence. {name} fills from the arguments (path, query or body).
    summary: str = ""
    # Upload endpoints: the multipart field the attached file goes into.
    file_field: str = ""


def _r(name: str, path: str, description: str) -> Tool:
    return Tool(name, "read", "GET", path, description)


def _rf(name: str, path: str, description: str, file_field: str) -> Tool:
    """A read that takes an attached file (POST, saves nothing), so it runs at once like any read."""
    return Tool(name, "read", "POST", path, description, file_field=file_field)


def _w(name: str, method: str, path: str, description: str, summary: str, file_field: str = "") -> Tool:
    return Tool(name, "write", method, path, description, summary, file_field)


def _d(name: str, path: str, description: str) -> Tool:
    return Tool(name, "download", "GET", path, description)


TOOLS: tuple[Tool, ...] = (
    # Lookups
    _r("dashboard_summary", "/dashboard/summary", "Headline numbers: receivable, payable, pending approvals, GST payable."),
    _r("profit_overview", "/dashboard/profit", "Profit (client invoices less vendor invoices, before GST) for a month, and the projects under the 9.4% CEO alert rate or the 1% minimum. CEO and CFO only."),
    _r("list_projects", "/projects", "List projects."),
    _r("get_project", "/projects/{project_id}", "One project with its services, vendors, UPS codes, billing and margins."),
    _r("list_clients", "/clients", "List clients."),
    _r("get_client", "/clients/{client_id}", "One client with its details."),
    _r("client_mou_projects", "/clients/{client_id}/mou/projects", "A client's projects with when each MOU was emailed."),
    _r("list_vendors", "/vendors", "List vendors with their services and bank accounts."),
    _r("get_vendor", "/vendors/{vendor_id}", "One vendor."),
    _r("vendor_payables", "/vendors/{vendor_id}/payables", "A vendor's bills and what is still due on each."),
    _r("vendor_assignments", "/vendors/{vendor_id}/assignments", "A vendor's jobs (UPS codes) with agreed cost, invoiced and paid."),
    _r("list_vendor_invoices", "/vendors/invoices/all", "All vendor bills."),
    _r("list_services", "/services", "The service catalogue: ids, titles, SAC codes."),
    _r("list_invoices", "/invoices", "List proforma and tax invoices."),
    _r("get_invoice", "/invoices/{invoice_id}", "One invoice with its lines and status."),
    _r("invoice_payments", "/invoices/{invoice_id}/payments", "Payments recorded against an invoice."),
    _r("invoice_timeline", "/invoices/{invoice_id}/timeline", "An invoice's history."),
    _r("list_approvals", "/approvals", "Payment requests and their status."),
    _r("get_approval", "/approvals/{approval_id}", "One payment request."),
    _r("lookup_gstin", "/gst/{gstin}", "Check a GSTIN: registered name, PAN and state."),
    # Projects
    _w("create_project", "POST", "/projects", "Create a project.", "Create project {title}"),
    _w("update_project", "PATCH", "/projects/{project_id}",
       "Edit a project. Sending vendors replaces all its vendor assignments.", "Update project {project_id}"),
    _w("delete_project", "DELETE", "/projects/{project_id}", "Delete a project.", "Delete project {project_id}"),
    _w("send_work_order", "POST", "/projects/{project_id}/vendors/{vendor_id}/work-order/send",
       "Email a vendor its work order.", "Email the work order for {project_id} to {vendor_id}"),
    # Clients
    _w("create_client", "POST", "/clients", "Create a client.", "Create client {business_name}"),
    _w("update_client", "PATCH", "/clients/{client_id}", "Edit a client.", "Update client {client_id}"),
    _w("delete_client", "DELETE", "/clients/{client_id}", "Delete a client.", "Delete client {client_id}"),
    _w("attach_client_mou", "POST", "/clients/{client_id}/mou",
       "Attach (or replace) the client's signed MOU file. Needs file_id.",
       "Attach the {kind} to client {client_id}", file_field="file"),
    _w("remove_client_mou", "DELETE", "/clients/{client_id}/mou",
       "Remove a client's MOU file.", "Remove the MOU from client {client_id}"),
    # Vendors
    _w("create_vendor", "POST", "/vendors", "Onboard a vendor.", "Onboard vendor {business_name}"),
    _w("update_vendor", "PATCH", "/vendors/{vendor_id}", "Edit a vendor.", "Update vendor {vendor_id}"),
    _w("verify_vendor", "POST", "/vendors/{vendor_id}/verify", "Mark a vendor verified.", "Verify vendor {vendor_id}"),
    _w("check_vendor_pan", "POST", "/vendors/{vendor_id}/pan-check",
       "Look up a vendor's PAN now: operative, inoperative (not linked to Aadhaar) or invalid. "
       "An inoperative or invalid PAN means TDS at 20% on their invoices.",
       "Check the PAN of vendor {vendor_id}"),
    _w("set_vendor_services", "PUT", "/vendors/{vendor_id}/services",
       "Set the services a vendor provides.", "Set the services {vendor_id} provides"),
    _rf("read_vendor_bill", "/vendors/{vendor_id}/invoices/read",
        "Read an attached vendor bill: invoice number, date, supplier, GST rate and the amount on each of the "
        "vendor's UPS codes (assignment_id). Saves nothing. Use it before create_vendor_invoice.", file_field="file"),
    _w("create_vendor_invoice", "POST", "/vendors/invoices",
       "Record a vendor's bill against its UPS codes.", "Record vendor bill {invoice_number}"),
    _w("attach_vendor_bill", "POST", "/vendors/invoices/{invoice_id}/document",
       "Attach the vendor's own bill file to a recorded vendor bill. Needs file_id.",
       "Attach the file to vendor bill {invoice_id}", file_field="file"),
    # Invoices
    _w("create_invoice", "POST", "/invoices", "Raise a proforma invoice.", "Raise a proforma for {client_id}"),
    _w("update_invoice", "PATCH", "/invoices/{invoice_id}", "Edit an invoice.", "Update invoice {invoice_id}"),
    _w("delete_invoice", "DELETE", "/invoices/{invoice_id}", "Delete an invoice.", "Delete invoice {invoice_id}"),
    _w("duplicate_invoice", "POST", "/invoices/{invoice_id}/duplicate",
       "Copy an invoice into a new proforma.", "Duplicate invoice {invoice_id}"),
    _w("send_invoice_to_client", "POST", "/invoices/{invoice_id}/send-to-client",
       "Approve a proforma and send it to the client.", "Send invoice {invoice_id} to the client"),
    _w("record_client_approval", "POST", "/invoices/{invoice_id}/client-approval",
       "Record that the client approved the proforma.", "Record the client's approval of {invoice_id}"),
    _w("issue_invoice", "POST", "/invoices/{invoice_id}/issue",
       "Issue the tax invoice from an approved proforma.", "Issue the tax invoice for {invoice_id}"),
    _w("return_invoice", "POST", "/invoices/{invoice_id}/return",
       "Send an invoice back for changes.", "Return invoice {invoice_id} for changes"),
    _w("record_invoice_payment", "POST", "/invoices/{invoice_id}/payments",
       "Record a client payment against one invoice.", "Record a payment on invoice {invoice_id}"),
    _w("record_receipt", "POST", "/invoices/receipts",
       "Record one client receipt across several invoices.", "Record a client receipt"),
    # Payments
    _w("create_payment_request", "POST", "/approvals",
       "Request a payment to a payee that is not a vendor bill, such as rent.", "Request a payment to {payee_name}"),
    _w("request_vendor_payout", "POST", "/approvals/vendor-payout",
       "Request a payout to a vendor against its bills.", "Request a payout to {vendor_id}"),
    _w("submit_approval", "POST", "/approvals/{approval_id}/submit",
       "Submit a payment request for approval. It goes to the Head of Finance, then the CFO, and from Rs 10 lakh also the CEO.",
       "Submit payment request {approval_id} for approval"),
    _w("decide_approval", "POST", "/approvals/{approval_id}/decide",
       "Approve or reject the stage a payment request is waiting on (Head of Finance, CFO or CEO), as that stage's role.",
       "Approval decision on payment request {approval_id}"),
    _w("release_payment", "POST", "/approvals/{approval_id}/release",
       "Release an approved payment, with its bank reference (UTR) if known.", "Release payment {approval_id}"),
    # Documents
    _d("invoice_document", "/invoices/{invoice_id}/document", "Download an invoice PDF."),
    _d("work_order_pdf", "/projects/{project_id}/vendors/{vendor_id}/work-order.pdf", "Download a vendor's work order PDF."),
    _d("vendor_bill_file", "/vendors/invoices/{invoice_id}/document", "Download a vendor's bill file."),
    _d("client_form16a_file", "/taxation/client-tds-certificates/{certificate_id}/file", "Download a client's Form 16A file."),
    _d("vendor_form16a_file", "/taxation/vendor-tds-certificates/{certificate_id}/file",
       "Download the Form 16A we issued a vendor."),
    _d("project_mou_pdf", "/projects/{project_id}/mou.pdf", "Download a project's client MOU PDF."),
    _d("project_proposal_pdf", "/projects/{project_id}/proposal.pdf", "Download a project's client proposal PDF."),
    _d("client_mou", "/clients/{client_id}/mou", "Download a client's signed MOU."),
    # ---- Phase 2 ----
    # More lookups
    _r("dashboard_revenue", "/dashboard/revenue", "Revenue over time."),
    _r("list_vendor_allocations", "/vendors/allocations/all", "Vendor allocations."),
    _r("taxation_summary", "/taxation/summary", "GST and TDS position for a period."),
    _r("gst_sales_register", "/taxation/gst/sales", "GST on sales (output tax) register."),
    _r("gst_purchases_register", "/taxation/gst/purchases", "GST on purchases (input credit) register."),
    _r("tds_clients_register", "/taxation/tds/clients", "TDS that clients deducted from our receipts."),
    _r("client_form16a_list", "/taxation/client-tds-certificates",
       "Clients' Form 16A by quarter, each compared with the TDS on their receipts (matched, short or excess)."),
    _r("tds_vendors_register", "/taxation/tds/vendors", "TDS we deducted from vendor bills."),
    _r("vendor_form16a_list", "/taxation/vendor-tds-certificates",
       "The Form 16A we issued vendors by quarter, each compared with the TDS on their bills (matched, short or excess)."),
    _r("taxation_receipts", "/taxation/receipts", "Client receipts, for taxation."),
    _r("gst_calculator", "/taxation/gst/preview", "Work out GST on an amount."),
    _r("tds_calculator", "/taxation/tds/preview", "Work out TDS on an amount."),
    _r("list_reports", "/reports", "Vendor reports and their review status."),
    _r("list_bank_statements", "/verification/statements", "Uploaded bank statements."),
    _r("get_bank_statement", "/verification/statements/{statement_id}", "One bank statement with its transactions and matches."),
    _r("list_banks", "/banks", "Optiminastic's own bank accounts."),
    _r("list_cash_entries", "/cash", "Cash received from vendors and cash paid out, through cash agents, against UPS codes; filter by direction IN or OUT and month."),
    _r("list_cash_ups_codes", "/cash/codes", "UPS codes cash can be recorded against (filter by vendor_id), with each one's amount and the cash it has carried each way."),
    _r("list_cash_agents", "/cash/agents", "Cash agents (name, phone, commission %), including the built-in Group Co agent at 0%."),
    _r("list_cash_payee_agents", "/cash/payee-agents", "Agents from the Agents page that cash can be paid out to (active, not the in-house agent)."),
    _r("vendor_cash_settlement_impact", "/vendors/{vendor_id}/cash-settlement-impact", "How many older cash receipts of a vendor still need a gross amount correction before it can join the cash settlement flow."),
    _r("list_project_handovers", "/projects/{project_id}/handovers", "A project's cash handovers to agents (agent commission paid in cash), with slip and verification state."),
    _r("project_settlement", "/projects/{project_id}/settlement", "A project's cash settlement view: expected against actual amounts, state and warnings."),
    _r("list_settlement_versions", "/projects/{project_id}/settlement/versions", "The finalized settlement snapshots of a project, newest first."),
    _r("get_settlement_version", "/projects/{project_id}/settlement/versions/{version}", "One finalized settlement snapshot of a project."),
    _r("invoice_agent_events", "/invoices/{invoice_id}/agent-events", "The history of an invoice's agent and commission rate changes and confirmations."),
    _r("cash_settlement_gate", "/compliance/cash-settlement", "Whether the CA clearance gate for cash settlement is on or off."),
    _r("cash_settlement_gate_history", "/compliance/cash-settlement/history", "Every time the cash settlement gate was turned on or off, by whom and why."),
    _r("cash_overview", "/cash/overview", "Month by month: total invoice value (taxable and GST), cash received and cash paid out."),
    _r("list_agents", "/agents", "Sales agents."),
    _r("get_agent", "/agents/{agent_id}", "One sales agent."),
    _r("agent_options", "/agents/options", "Agents to choose from when creating a client (ids and names)."),
    _r("list_team_members", "/team/members", "People with an O2 account and their roles."),
    _r("list_invitations", "/team/invitations", "Team invitations and their status."),
    _r("audit_trail", "/audit", "The audit trail: who did what, and when."),
    Tool("preview_bulk_invoices", "read", "POST", "/invoices/bulk/preview",
         "Check an attached invoice sheet row by row without creating anything. Needs file_id.", file_field="file"),
    Tool("preview_bulk_services", "read", "POST", "/services/bulk/preview",
         "Check an attached service sheet row by row without creating anything. Needs file_id.", file_field="file"),
    # Projects: one vendor at a time
    _w("set_project_vendor", "PUT", "/projects/{project_id}/vendors/{vendor_id}",
       "Add or change one vendor on a project with its services and costs.", "Set {vendor_id} on project {project_id}"),
    _w("remove_project_vendor", "DELETE", "/projects/{project_id}/vendors/{vendor_id}",
       "Take a vendor off a project.", "Remove {vendor_id} from project {project_id}"),
    _w("create_vendor_allocation", "POST", "/vendors/allocations", "Record a vendor allocation.",
       "Record a vendor allocation for {vendor_id}"),
    # Bulk uploads
    _w("import_bulk_invoices", "POST", "/invoices/bulk",
       "Create proformas from an attached sheet (all rows or none). Preview it first. Needs file_id.",
       "Create proformas from the attached sheet", file_field="file"),
    _w("import_bulk_services", "POST", "/services/bulk",
       "Add services from an attached sheet. Preview it first. Needs file_id.",
       "Add services from the attached sheet", file_field="file"),
    # Services
    _w("create_service", "POST", "/services", "Add a service to the catalogue.", "Add service {title}"),
    _w("update_service", "PATCH", "/services/{service_id}", "Edit a service.", "Update service {service_id}"),
    _w("delete_service", "DELETE", "/services/{service_id}", "Delete or deactivate a service.", "Delete service {service_id}"),
    # Taxation
    _w("record_client_tds_certificate", "PATCH", "/taxation/client-tds/{payment_id}/certificate",
       "Record the TDS certificate a client gave for a payment.", "Record the TDS certificate for payment #{payment_id}"),
    _w("record_client_form16a", "POST", "/taxation/client-tds-certificates",
       "Record a client's Form 16A for a quarter (financial_year like 2026-27, quarter 1 to 4) with the TDS it shows. "
       "Needs file_id. It is compared with the TDS on the client's receipts in that quarter.",
       "Record Form 16A {certificate_number} for client {client_id}", file_field="file"),
    _w("remove_client_form16a", "DELETE", "/taxation/client-tds-certificates/{certificate_id}",
       "Remove a client's Form 16A recorded by mistake.", "Remove Form 16A #{certificate_id}"),
    _w("record_vendor_form16a", "POST", "/taxation/vendor-tds-certificates",
       "Record the Form 16A we issued a vendor for a quarter (financial_year like 2026-27, quarter 1 to 4) with the TDS "
       "it shows. Needs file_id. It is compared with the TDS on the vendor's bills in that quarter.",
       "Record Form 16A {certificate_number} for vendor {vendor_id}", file_field="file"),
    _w("send_vendor_form16a", "POST", "/taxation/vendor-tds-certificates/{certificate_id}/send",
       "Email a vendor the Form 16A we issued them.", "Email Form 16A #{certificate_id} to the vendor"),
    _w("remove_vendor_form16a", "DELETE", "/taxation/vendor-tds-certificates/{certificate_id}",
       "Remove a vendor's Form 16A recorded by mistake.", "Remove vendor Form 16A #{certificate_id}"),
    _w("record_vendor_tds_deposit", "PATCH", "/taxation/vendor-tds/{vendor_invoice_id}/deposit",
       "Record that the TDS on a vendor bill was deposited.", "Record the TDS deposit for vendor bill {vendor_invoice_id}"),
    # Reports
    _w("create_report", "POST", "/reports", "Record a vendor report.", "Record report {project_name}"),
    _w("review_report", "POST", "/reports/{report_id}/review", "Approve or reject a vendor report.", "Review report #{report_id}"),
    _w("email_report", "POST", "/reports/{report_id}/email", "Email a report.", "Email report #{report_id}"),
    # Bank statements
    _w("upload_bank_statement", "POST", "/verification/statements",
       "Upload an attached bank statement to match against invoices. Needs file_id.",
       "Upload the attached bank statement", file_field="file"),
    _w("match_transaction", "POST", "/verification/transactions/{txn_id}/match",
       "Match a bank transaction to a record.", "Match bank transaction #{txn_id}"),
    _w("reconcile_transaction", "POST", "/verification/transactions/{txn_id}/reconcile",
       "Mark a bank transaction reconciled.", "Reconcile bank transaction #{txn_id}"),
    # Banks
    _w("create_bank", "POST", "/banks", "Add an Optiminastic bank account.", "Add bank account {name}"),
    _w("update_bank", "PATCH", "/banks/{bank_id}", "Edit an Optiminastic bank account.", "Update bank account {bank_id}"),
    _w("delete_bank", "DELETE", "/banks/{bank_id}", "Remove an Optiminastic bank account.", "Remove bank account {bank_id}"),
    _w("record_cash", "POST", "/cash", "Record cash received from a vendor through a cash agent (needs vendor_id, cash_agent_id and only that vendor's UPS codes), or cash paid out to an agent from the Agents page (agent_id), against UPS codes (divided equally). The cash on a UPS code cannot go past its limit.", "Record cash of {amount}"),
    _w("create_cash_agent", "POST", "/cash/agents", "Add a cash agent: name, phone and commission %.", "Add cash agent {name}"),
    _w("update_cash_agent", "PATCH", "/cash/agents/{agent_id}", "Change a cash agent's name, phone, commission % or active state. Group Co stays at 0% and active.", "Update cash agent {agent_id}"),
    _w("send_project_mou", "POST", "/projects/{project_id}/mou/send", "Email a project's client MOU to the client, copying its CC addresses.", "Email the MOU of project {project_id}"),
    _w("remind_client_signed_mou", "POST", "/clients/{client_id}/mou/remind",
       "Email the client one reminder to return the signed MOU of every project whose MOU was sent.",
       "Remind client {client_id} to return signed MOUs"),
    # Agents
    _w("create_agent", "POST", "/agents", "Add a sales agent.", "Add agent {business_name}"),
    _w("update_agent", "PATCH", "/agents/{agent_id}", "Edit a sales agent.", "Update agent {agent_id}"),
    _w("delete_agent", "DELETE", "/agents/{agent_id}", "Remove a sales agent.", "Remove agent {agent_id}"),
    # Team
    _w("invite_team_member", "POST", "/team/invitations", "Invite someone to O2 with a role.", "Invite {email} to O2"),
    _w("resend_invitation", "POST", "/team/invitations/{invite_id}/resend", "Send an invitation again.",
       "Resend invitation #{invite_id}"),
    _w("revoke_invitation", "POST", "/team/invitations/{invite_id}/revoke", "Cancel an invitation.",
       "Revoke invitation #{invite_id}"),
    _w("revoke_member_access", "POST", "/team/members/{user_id}/revoke",
       "Turn off a member's access; they are signed out and can be invited back.", "Revoke access for member #{user_id}"),
    # More documents
    _d("bank_statement_file", "/verification/statements/{statement_id}/download", "Download a bank statement file."),
    _d("agent_mou_pdf", "/agents/{agent_id}/mou.pdf", "Download a sales agent's MOU."),
    _d("invoice_bulk_template", "/invoices/bulk/template", "Download the bulk invoice sheet template."),
    _d("service_bulk_template", "/services/bulk/template", "Download the bulk service sheet template."),
)

_BY_NAME = {t.name: t for t in TOOLS}


def tool_by_name(name: str) -> Tool | None:
    return _BY_NAME.get(name)


def path_params(tool: Tool) -> set[str]:
    return {part[1:-1] for part in tool.path.split("/") if part.startswith("{")}


def _resolve(schema, components: dict, refs: int = 0):
    """Inline $refs and drop title annotations so the model sees one plain schema.

    ``refs`` counts followed references only, which stops a self-referencing model from looping;
    ordinary nesting is kept in full. A property that happens to be called "title" is kept: only a
    string-valued "title" is an annotation.
    """
    if isinstance(schema, list):
        return [_resolve(s, components, refs) for s in schema]
    if not isinstance(schema, dict):
        return schema
    if "$ref" in schema:
        if refs >= MAX_REF_DEPTH:
            return {"type": "object"}
        return _resolve(components.get(schema["$ref"].rsplit("/", 1)[-1], {}), components, refs + 1)
    return {
        k: _resolve(v, components, refs)
        for k, v in schema.items()
        if not (k == "title" and isinstance(v, str))
    }


def _parameters(tool: Tool, openapi: dict) -> dict:
    op = openapi["paths"]["/api" + tool.path][tool.method.lower()]
    components = openapi.get("components", {}).get("schemas", {})
    properties: dict = {}
    required: list[str] = []
    for param in op.get("parameters", []):
        if param.get("in") not in ("path", "query"):
            continue
        properties[param["name"]] = _resolve(param.get("schema", {}), components)
        if param.get("required"):
            required.append(param["name"])
    content = op.get("requestBody", {}).get("content", {})
    if tool.file_field:
        properties["file_id"] = {"type": "integer", "description": "Id of a file the user attached to this chat."}
        required.append("file_id")
        properties.update(_form_properties(op, components))
    elif "application/json" in content:
        properties["body"] = _resolve(content["application/json"]["schema"], components)
        if op["requestBody"].get("required"):
            required.append("body")
    return {"type": "object", "properties": properties, "required": required}


def _form_properties(op: dict, components: dict) -> dict:
    """The plain fields sent alongside an uploaded file: everything in the form except the file."""
    form = op.get("requestBody", {}).get("content", {}).get("multipart/form-data", {})
    schema = _resolve(form.get("schema", {}), components)
    return {
        k: v for k, v in schema.get("properties", {}).items()
        if v.get("format") != "binary" and "contentMediaType" not in v
    }


def form_fields(tool: Tool, openapi: dict) -> set[str]:
    """Names of the plain form fields an upload tool sends with its file."""
    if not tool.file_field:
        return set()
    op = openapi["paths"]["/api" + tool.path][tool.method.lower()]
    return set(_form_properties(op, openapi.get("components", {}).get("schemas", {})))


def tool_schemas(openapi: dict) -> list[dict]:
    """The tools as the chat API takes them."""
    return [
        {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": _parameters(t, openapi)}}
        for t in TOOLS
    ]


def split_arguments(tool: Tool, args: dict) -> tuple[dict, dict, dict | list | None, int | None]:
    """Path params, query params, JSON body and file id, from one tool call's arguments."""
    names = path_params(tool)
    path = {k: args[k] for k in names if k in args}
    body = args.get("body") if isinstance(args.get("body"), (dict, list)) else None
    file_id = args.get("file_id") if tool.file_field else None
    query = {k: v for k, v in args.items() if k not in names and k not in ("body", "file_id") and v is not None}
    return path, query, body, file_id
