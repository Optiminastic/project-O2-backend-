# project-O2-backend

FastAPI + SQLAlchemy + PostgreSQL API for the Project O2 finance platform.
Setup and the run commands are in the repository root `README.md`.

## Client invoice workflow

Every client invoice starts as a proforma and becomes a GST tax invoice only when a manager issues it.

1. **Proforma draft** (`Draft`): editable, numbered `PI/<FY>/<NNNN>`. Its date can be backdated to the 1st of the current month, never into the future. No GST liability yet.
2. **Awaiting Client**: a Finance Manager, CFO or CEO approves the proforma (`send-to-client`), which sends the client a secure link (`/i/<token>`) to approve or request changes. They can also record an offline approval with a note. Executives cannot do either.
3. **Client Approved**: frozen.
4. **Issued** (`Sent`): a Finance Manager, CFO or CEO who did not create the invoice issues it. It gets the next `INV/<FY>/<NNNN>` number, is dated the proforma date when that is in the month of issue (else today, India time), is due by the 15th of the next month, is locked, and the client gets a view link.

- Numbers come from `document_sequences`, are consecutive per Indian financial year, and are never reused (the CEO data erase keeps that table).
- Issuing is refused if `COMPANY_LEGAL_NAME` or `COMPANY_GSTIN` is blank. Optiminastic's registered details and bank account are built-in defaults in `app/config.py`; env vars override them (see `.env.example`).
- The printed document follows Optiminastic's paper template (branded header, ruled grid, CGST/SGST or IGST, amount in words, bank note, seal, signature, footer). `GET /api/invoices/{id}/document` (any signed-in user) and the client link return the same client-safe view, including `place_of_supply` (the client GSTIN's state, or ours for intra-state) and `amount_in_words` (Indian lakh/crore wording). Built in `app/services/invoice_document.py`; drawn by the frontend's `components/invoice/InvoiceDocument.tsx` at `/portal/invoices/<id>/print`.
- Code: `app/services/invoice_workflow.py`, `app/services/numbering.py`, `app/services/invoice_links.py`, `app/routers/public_invoices.py`.
- Design: `docs/superpowers/specs/2026-10-06-invoice-approval-workflow-design.md` in the workspace root.

## Agents are mandatory

Every client and every invoice is credited to an agent.

- The in-house agent **Opti** (`agents.is_house`) is the default for clients who came in directly. It always earns 0% commission, stays active and cannot be deleted. It is created at startup and recreated after a CEO data erase.
- A new invoice credits its client's agent unless another is chosen. The agent can change while the invoice is a proforma and is locked once the tax invoice is issued.
- Deleting an agent moves its clients and proformas to Opti. An agent credited on an issued tax invoice cannot be deleted; deactivate it instead.
- `GET /api/agents/options` gives every finance role a names-only list for pickers (no commission or bank details).
- Code: `app/services/agents.py`.

## TDS and agent MOUs

- TDS always applies to client invoices (no on/off switch). The default rate is 2% (section 194C, or 194J for technical services); it can be changed per invoice.
- Each referral agent's page has **Download MOU (PDF)**: a one-page Memorandum of Understanding with the agent's commission %, when commission is earned and paid, TDS on commission (section 194H, 2%), bank details and signature blocks. Not offered for the in-house agent. Needs `COMPANY_LEGAL_NAME`. Code: `app/services/agent_mou.py` (reportlab).
- Each project's **Client** tab has **Download MOU** and **Send MOU to client**: Optiminastic's standard client MOU, filled in from the client record, with Annexure 1 (scope of work) built from the project's services, SAC codes, start month and contract value. Our signatory and notice email come from `COMPANY_SIGNATORY_NAME`, `COMPANY_SIGNATORY_DESIGNATION`, `COMPANY_SIGNATORY_EMAIL`, `COMPANY_LEGAL_EMAIL` and `COMPANY_LEGAL_STATUS`. Code: `app/services/client_mou.py`.

## Client receipts

Client receipts (stored as `payments`, `POST /api/invoices/{id}/payments`) are always received by bank: the mode is recorded as `Bank` and the bank name (the account the money came into) is required, with the UTR as reference. Payments recorded earlier keep their old mode (NEFT, UPI, etc.).

`tds_deducted` is optional. Left out, the invoice's remaining expected TDS is counted as deducted once the cash clears everything else (clients pay net of TDS); a part payment that does not clear it counts none.
The bank is chosen from our own accounts (`bank_account_id`), listed on the **Banks** page: `GET/POST /api/banks`, `PATCH/DELETE /api/banks/{id}`. A bank is kept by name and the last four digits of the account only; the receipt saves its label ("IndusInd Bank ··2018") in `bank_name`. Managers and above add, edit and deactivate banks; every role lists the active ones. A bank with receipts cannot be deleted, only deactivated. A typed `bank_name` is still accepted from API callers.

## Input rules

Every request schema uses the shared finance field types in `app/schemas/fields.py`; the identifier formats live in `app/services/identifiers.py`.
A bad value returns 422 with a plain message per field.

- GSTIN: 15 characters, a real state code and a matching check character. PAN: 10 characters with a valid holder type; when a GSTIN is also given, the PAN must be the one inside it.
- IFSC (4 letters, 0, 6 characters), account number (9 to 18 digits), Udyam number, CIN or LLPIN, SAC (4 to 8 digits).
- Phone: Indian mobile, landline with STD code, or +country code. Spaces and dashes are removed before saving.
- Vendor bill numbers follow GST rule 46: up to 16 letters, digits, `-` or `/`. Bank references (UTR, RRN, cheque) are 6 to 22 letters or digits; challan and Form 16A numbers 5 to 20.
- Amounts are rupees with at most 2 decimals, never negative, at most ₹10,000 crore; invoice values, receipts and payment requests must be above zero.
- GST rate must be a slab (0, 5, 12, 18, 28, 40). TDS rate is 0 to 20%.
- Dates: receipts, vendor bills, certificates and deposits cannot be in the future or before 1 July 2017; a receipt cannot predate its invoice; a new invoice's due date cannot be in the past; end dates cannot precede start dates.
- Rejecting a payment needs a reason.
- Identifiers are trimmed and upper-cased. Response schemas stay lenient, so records saved before these rules still load; they must be corrected when next edited.

The portal mirrors these rules on its inputs (`frontend/lib/validation.ts`) so typos are caught while typing.

## Month filter

Taxation (CEO/CFO/Finance Manager, `?month=`): `GET /api/taxation/summary`, `GET /api/taxation/gst/sales`, `GET /api/taxation/gst/purchases`, `GET /api/taxation/tds/clients`, `GET /api/taxation/tds/vendors`, `PATCH /api/taxation/client-tds/{payment_id}/certificate`, `PATCH /api/taxation/vendor-tds/{vendor_invoice_id}/deposit`. Vendor bills take `gst_rate` (0/5/12/18/28/40), `is_interstate` and `tds_section`.

Projects: `GET/POST /api/projects` (`?month=` shows projects running that month), `GET/PATCH/DELETE /api/projects/{id}` (delete refused once vendors have invoiced it), `GET /api/projects/{id}/vendors/{vendor_id}/work-order.pdf` (first download assigns the WO number), `POST .../work-order/send` (emails the PDF; `emailed: false` when SMTP is not set up), `GET /api/projects/{id}/mou.pdf` (the client MOU) and `POST /api/projects/{id}/mou/send` (emails it to the client, CC'd to the client's CC emails, and records `mou_sent_at`; never sent automatically). Vendor invoices take an optional `project_id`.

Vendors: `POST /api/vendors` requires `business_name`, `email`, `gst_number`, `address`, `msme` (true/false) and at least one `bank_accounts` entry; `msme_number` (dropped when `msme` is false), `coi`, `phone` and `pan` are optional, and the PAN is taken from the GSTIN when left out. `PATCH /api/vendors/{id}` sends only what changes but cannot blank a required field or leave no bank account.

Bulk invoice upload: `GET /api/invoices/bulk/template` (xlsx), `POST /api/invoices/bulk/preview` (checks a file, creates nothing), `POST /api/invoices/bulk` (creates all rows as draft proformas in one transaction, or returns 422 and creates none).

List endpoints accept `?month=YYYY-MM` (omit it for all time): invoices, dashboard summary, taxation summary/receipts/GST pending, approvals, reports, bank statements, audit trail and vendor invoices.

- Months are Indian calendar months, matching GST and TDS periods. Dates compare directly; timestamps are converted to India time first (`app/core/period.py`).
- Invoices use the tax invoice date, or the proforma date before issue. Payments use the payment date.
- The portal shows one month picker on each of these pages; it opens on the current month and the choice carries across pages for the session.

## Service catalogue and project-based invoicing

The catalogue (`services`) is the one-time list of what Optiminastic sells: title and SAC code (4 to 8 digits). The portal no longer asks for a description or GST rate; the rate stays 18% on the record, and older services keep their description.
On first start the catalogue gets Optiminastic's standard list of 10 services with their SAC codes (`app/services/catalogue_seed.py`), once: a `data_upgrades` marker stops it running again, so a service later renamed or deleted is not brought back. A CEO data erase clears the marker, so the list returns on the next start. `SEED_SERVICE_CATALOGUE=false` turns it off.
Each project bills one or more services (`project_services`), and every new invoice is raised against a project, with one line (`invoice_lines`) per service billed.

- A new project needs a client and at least one active service (`service_ids`; a single `service_id` is still accepted), plus an optional `contract_value`: the fee agreed with the client, before GST. The code is generated (`PRJ-0001`) when left out, a start date is kept as the 1st of its month, and the report is due on the 25th of the next month. The existing `budget` stays the vendor cost budget.
- A new invoice needs `project_id` and either `lines` (`service_id`, `taxable_value`, optional `description`, one per project service) or a single `taxable_value` billed on the project's first service. Each line copies its service's title, SAC code and GST rate; the header totals are the sum of the lines and its service fields mirror the first line, so registers and reports read as before.
- IGST is decided by the client's GSTIN state against ours; `is_interstate` counts only for a client without a GSTIN.
- Moving a proforma to another project re-copies those details. Once the tax invoice is issued it keeps its copy: later project or catalogue edits never rewrite it, and `project_id` is locked like the client. Invoices raised before lines existed read as one line from their header.
- Project figures: `billed` (taxable value of its invoices that are not Cancelled, proformas included), `left_to_bill` (contract value minus billed; null when no contract value is set), `over_contract`, and `margin` (billed minus vendor invoices). Billing past the contract value warns in the invoice form but is allowed.
- A project with client invoices cannot be deleted. A service used on any invoice or project cannot be deleted, only deactivated.
- Bulk upload rows name a project code (column `Project`); the `Service` column names which of its services the row bills when the project has several.
- Finance Managers, the CFO and the CEO maintain the catalogue and projects; every role can raise invoices against a project. "+ New project" in the invoice form is shown only to roles that can create projects.
- Invoices raised before projects have no project; projects made before services were required must be given one before they can be invoiced.
- Clients carry `msme` (yes/no) and an optional Udyam `msme_number`, kept only while `msme` is true.
- Code: `app/services/service_catalog.py` (`project_invoice_fields`), `app/services/projects.py`, `app/routers/projects.py`, `app/routers/invoices.py`, `app/services/bulk_invoices.py`.

## Client MOU and CC emails

Each client can carry one signed MOU (PDF, PNG, JPG or WebP, up to 10 MB), shown on the client's MOU tab.

- `POST /clients/{id}/mou` (multipart `file`) uploads or replaces; `GET` downloads; `DELETE` removes.
- Uploading and removing follow the client edit roles (Finance Manager, CFO, CEO); anyone signed in can download.
- `ClientOut` shows `mou_name`; storage paths are never returned.
- `cc_emails` (up to 10) are copied on the client's invoice emails; the email goes to the client's main `email`.

## Vendor bills

- `POST /vendors/{vendor_id}/invoices/read` (multipart `file`) reads a vendor's bill with the AI model (the OpenRouter key Ask O2 uses) and returns the form's fields: invoice number, date, supplier GSTIN, name and address, GST rate, and the amount per UPS code. Nothing is saved.
- What the model returns is checked before it reaches the form: a UPS code must be one of the vendor's own, the GST rate a GST slab, the GSTIN must pass its checksum, the date cannot be in the future and amounts must be positive. Anything else comes back empty, with `notes` saying what to check.
- Without an OpenRouter key it answers 503; a model failure is 502; an unreadable reply is 422.
- Creating a bill: a missing `tds_section` uses the vendor's usual section, and IGST is decided by the supplier GSTIN's state against ours (`is_interstate` counts only when the state is unknown), as for client invoices.
- Each bill shows `last_paid_at`: when the latest released payout covering it went out.
- Ask O2 reads an attached bill with `read_vendor_bill` before recording it, instead of guessing from the file name.
- The supplier GSTIN of an invoice with GST is checked with the GST registry when GSTVerify is set up: a GSTIN the registry does not know, or one that is not Active (cancelled, suspended), is refused with 400. With no provider, or when the lookup fails, the invoice is saved: an outage never blocks recording.
- In the app, an uploaded invoice must match the form before saving: the supplier is the vendor, and the business name, GSTIN, invoice number, date and UPS codes (with their amounts, within a rupee) are those read from the file. Otherwise saving is refused as an incorrect invoice. Only fields the model could read are compared.
- Code: `app/services/bill_reader.py`, `app/routers/vendors.py`, `app/routers/gst.py` (`purchase_gstin_problem`).

## Cash and cash agents

- Cash agents (`/cash/agents`) are kept apart from referral agents: name, phone and commission %. The built-in Group Co agent earns 0%, cannot be given a commission and stays active. Finance Managers, the CFO and the CEO add and edit them.
- Every cash entry (`POST /cash`) is recorded through an active cash agent (`cash_agent_id`); the agent's commission is saved on the entry. A cash receipt also names the vendor (`vendor_id`), and every UPS code on it must be that vendor's.
- The cash on a UPS code can never go past the code's amount (its agreed cost), each way: received and paid out are capped separately.
- `GET /cash/codes?vendor_id=` lists one vendor's codes, each with its amount and the cash it has carried each way.
- Cash outward entries made before cash agents keep their referral agent's name.
- Cash entries are never deleted: `DELETE /cash/{id}` answers 405, and a mistake is voided (see Cash settlement).
- Code: `app/routers/cash.py`, `app/services/cash_agents.py`, `app/models/cash.py`.

## Cash settlement

- Cash settlement follows the flowchart: the client pays gross, the vendor is paid, keeps its fee, hands the rest to the cash agent, and the cash agent keeps its cut and hands the commission-adjusted amount to Group Co.
- The rules below apply only to vendors in the cash flow.
  Every other vendor keeps the earlier behaviour exactly.
- Amounts are `NUMERIC(18, 6)` and rates `NUMERIC(8, 4)`.
  All settlement maths is in `Decimal`, with a match tolerance of 0.01.

### In-app CA gate

- The `compliance_gates` row `cash_settlement` is off by default.
- Only the CEO turns it on (with the CA's letter uploaded) or off (with a reason).
  There is no environment variable for it.
- Every change is kept with who, when, why and the letter.
- While it is off, the Settlement tab shows "Not cleared for live use. Pending CA review." and finalize is refused.
- `GET /compliance/cash-settlement`, `POST /compliance/cash-settlement/enable`, `POST /compliance/cash-settlement/disable`, `GET /compliance/cash-settlement/history`, `GET /compliance/cash-settlement/letters/{event_id}`.

### Roles

- Finance Executive records cash and handovers.
- Void, correct and confirm a historical commission rate: CEO, CFO and Finance Manager only.
- Changing the agent on an issued invoice: CEO only.

### Cash entries

- Cash history is void-only.
  `POST /cash/{entry_id}/void` (with a reason) keeps the entry and marks it void, so totals exclude it.
- For a vendor in the flow, a receipt carries gross and the grossed-up fee, and cannot go past the code's gross cap.
- A receipt that would overtake an older open receipt of the same vendor is refused until the older one is dealt with.
- `POST /cash/{entry_id}/correct` fixes an older receipt by voiding it and recording the corrected one.
- `GET /vendors/{vendor_id}/cash-settlement-impact` shows what putting a vendor in the flow would change.

### Agent commission

- The agent's commission rate is captured on the invoice when it is issued.
- `POST /invoices/{invoice_id}/agent-rate/confirm` confirms a historical rate.
- `POST /invoices/agent-rate/batch/preview` and `POST /invoices/agent-rate/batch/confirm` confirm many invoices at once.
- `POST /invoices/{invoice_id}/agent/change` changes the agent (CEO only).
- `GET /invoices/{invoice_id}/agent-events` lists every capture, confirmation and change.
- Existing in-house agents are backfilled by the migration.

### Handovers

- `GET`, `POST /projects/{project_id}/handovers` list and record cash handed over (vendor to agent, agent to Group Co).
- `POST .../handovers/{handover_id}/slip` and `GET .../slip` attach and download the slip.
- `POST .../handovers/{handover_id}/verify` and `POST .../void` verify or void a handover.

### Settlement

- `GET /projects/{project_id}/settlement` gives expected against actual amounts per step and the project's state.
- States move through `POST .../settlement/reconcile`, `unreconcile`, `finalize` and `reopen`.
- Finalize writes a versioned, immutable snapshot.
  `GET .../settlement/versions` and `GET .../settlement/versions/{version}` read them.
- Reopening starts a new version and never edits an old snapshot.

### History is never deleted

- Cash entries, handovers, snapshots, gate events and agent events are insert-only tables.
- Corrections void or append rows, and every write is audit-logged before commit.
- Locks are taken in one order only: projects by id, then UPS code rows by id, then the entry row.
- Code: `app/routers/cash.py`, `app/routers/handovers.py`, `app/routers/settlement.py`, `app/routers/compliance.py`, `app/routers/invoice_agents.py`, `app/services/cash_rules.py`, `app/services/handovers.py`, `app/services/settlement*.py`, `app/services/compliance_gate.py`.
- Design: `docs/superpowers/specs/2026-12-08-cash-settlement-design.md`.

## Profit

- Profit is client invoices (proformas included, cancelled excluded) less vendor invoices, before GST. A project's rate is its profit as a percentage of what the client is invoiced.
- `GET /dashboard/profit` (CEO and CFO) gives the month's invoice value, vendor cost, profit and rate, and every project under the 9.4% alert rate, lowest first; under 1% is the minimum and shows in red.
- The CEO's dashboard and the Audit page show these projects as a profit alert.
- Code: `app/services/profit.py` (`PROFIT_ALERT_RATE`, `PROFIT_MINIMUM_RATE`).

## TDS checks

- **Vendor PAN.** A vendor whose PAN is invalid, or inoperative because it is not linked to Aadhaar, has TDS deducted at 20% (or the section's rate when higher).
- The PAN (or the one inside the GSTIN) is looked up with Sandbox (`POST /kyc/pan/search`) when an invoice is recorded, and the result is kept on the vendor for 30 days.
- `POST /vendors/{id}/pan-check` looks it up now. Changing a vendor's PAN or GSTIN clears the last result.
- Set `SANDBOX_API_KEY` and `SANDBOX_API_SECRET` to turn it on. Without them, or when Sandbox is down, the section's rate applies and invoices are never held up.
- Only the outcome is kept. The name, contact details and Aadhaar digits Sandbox returns are discarded.
- The old non-filer check (section 206AB) is not done: it was omitted from 1 April 2025.
- **Client Form 16A.** `POST /taxation/client-tds-certificates` (form fields and the file) records a client's certificate for one quarter of a financial year.
- It is compared with the TDS on that client's receipts paid in the quarter: matched (within a rupee), short (the client has not deposited all they kept back) or excess (a receipt is missing TDS).
- Saving it writes the certificate number on those receipts. Removing it clears them.
- Code: `app/services/pan_check.py`, `app/services/sandbox_api.py`, `app/services/client_tds_certificates.py`.

## Ask O2 assistant

- Code: `app/assistant/` (`llm.py` OpenRouter client, `tools.py` tool list, `describe.py` confirm cards, `executor.py`, `runner.py`, `views.py`) and `app/routers/assistant.py`.
- Settings: `OPENROUTER_API_KEY` (blank turns the assistant off), `OPENROUTER_MODEL` (default `anthropic/claude-sonnet-4.5`), `OPENROUTER_URL`.
  The key is never logged.
- Endpoints, CEO and CFO only (403 for everyone else), under `/api/assistant`:
  - `GET /status`
  - `GET`, `POST /conversations`; `GET`, `DELETE /conversations/{id}`
  - `POST /conversations/{id}/messages` with `{text, file_ids}`
  - `POST /conversations/{id}/files` (PDF, image, CSV or XLSX, up to 10 MB)
  - `POST /actions/{id}/confirm`, `POST /actions/{id}/cancel`
- Reads run at once.
  A write is saved as a pending action and runs only on confirm: once, for the user who asked, within 30 minutes.
- A confirmed action calls O2's own API in process with the user's own token, so every permission check, validation rule and audit entry applies.
- Cash settlement reads (settlement view, snapshots, handovers, agent events, gate status) are tools.
  Void, correct, handover writes, agent changes, the CA gate and reconcile, finalize and reopen are never tools (`NEVER_A_TOOL` in `tests/test_assistant.py`).
- Adding a tool is one line in `TOOLS`.
  Its input schema comes from the app's OpenAPI document.
  Paths under `/auth`, `/public` and `/admin` are never tools.
- Tables: `assistant_conversations`, `assistant_messages`, `assistant_actions`, `assistant_files` (Alembic `e1a7c3f9b2d4`).

### Plugins and saved commands

- Plugins are remote MCP servers (Streamable HTTP), for example Razorpay, Stripe, Zapier or any open-source server you host.
  Code: `app/assistant/mcp_client.py` (the MCP client), `app/assistant/plugins.py` (directory, URL checks, the agent's view), `app/assistant/secrets.py`, `app/routers/assistant_plugins.py`.
- The CEO adds, turns off and removes plugins; the CEO and CFO see and use them.
- A plugin's URL and auth headers are stored encrypted with a key derived from `SECRET_KEY`, and never returned by the API.
  Changing `SECRET_KEY` means plugins must be added again.
- Plugin URLs must be https and resolve to public addresses (no localhost, private or cloud-metadata ranges); redirects are not followed.
- Plugin tools appear to the model as `plugin<id>__<tool>`, up to 40 per plugin.
  A tool the server marks `readOnlyHint` runs at once; anything else is a confirm card, like O2's own writes.
- Endpoints under `/api/assistant`:
  - `GET /plugins` (directory and connected plugins), `POST /plugins`, `POST /plugins/{id}/refresh`, `PATCH /plugins/{id}` with `{enabled}`, `DELETE /plugins/{id}`
  - `GET`, `POST /commands`; `PUT`, `DELETE /commands/{id}`
- Saved commands appear in the "/" menu under "Your commands" and drop their prompt into the message box.
  Built-in names (`clients`, `gst`, ...) are reserved.
- Tables: `assistant_plugins`, `assistant_commands` (Alembic `b7e4d1a9c3f6`).

### Google: Gmail, Sheets and Drive

- Each CEO or CFO connects their own Google account on the Plugins page; the agent acts as whoever is chatting.
  Code: `app/assistant/google_auth.py` (sign-in, tokens), `app/assistant/google_tools.py` (the tools), `app/routers/assistant_google.py`.
- Tools appear to the model as `google__<tool>`:
  - Gmail: `gmail_search`, `gmail_read`, `gmail_send` (also replies), `gmail_trash`.
  - Sheets: `sheets_read`, `sheets_append`, `sheets_update`, `sheets_clear`, `sheets_delete_rows`, `sheets_create`.
  - Drive: `drive_search`, `drive_upload` (text or a chat attachment), `drive_create_folder`, `drive_trash`.
- Search and read run at once; everything else is a confirm card.
  Deleting moves mail and files to the trash, never a permanent delete.
- Tokens are stored encrypted (same key as plugins) and never returned; disconnecting revokes them at Google.
- Endpoints under `/api/assistant/google`: `GET` (status), `POST /start` (sign-in URL), `POST /connect` with `{code, state}`, `DELETE`.
- Table: `assistant_google_accounts` (Alembic `c3a9e5f1d7b2`).

One-time setup in Google Cloud (console.cloud.google.com), signed in as a Workspace admin:
1. Create a project, then enable the Gmail API, Google Sheets API and Google Drive API.
2. OAuth consent screen: user type **Internal** (only company accounts; no Google review needed).
   Add the scopes `gmail.modify`, `spreadsheets`, `drive`, `openid`, `email`.
3. Credentials, Create credentials, OAuth client ID, type **Web application**.
   Authorised redirect URI: `<FRONTEND_ORIGIN>/portal/assistant/google`, exactly as the Plugins page shows it.
   Add `http://localhost:3000/portal/assistant/google` too for local use.
4. Put the client ID and secret in the API's environment as `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`, then redeploy.

## Schema changes

Production does not run Alembic on deploy.
Each schema change ships as an Alembic revision and as idempotent statements in `app/schema_upgrades.py`, which run at startup.

```bash
alembic upgrade head   # local, when you want the revision history in step
```

## Tests

Tests run against a separate `projecto2_test` database in the same Postgres container and refuse any database whose name does not end in `_test`.

```bash
docker exec projecto2-db psql -U o2_admin -d postgres -c "create database projecto2_test"   # once
pip install -r requirements-dev.txt
python -m pytest
```

## Locked out

Nobody can sign in? Set a new password from the server; nothing else changes:

```
docker compose exec api python -m app.reset_password
```

It lists the CEO accounts, asks for the email and the new password (typed twice, never shown), and reactivates the account.

## Rate limits

Set in `app/core/rate_limit.py`.
- 5 wrong passwords for one email lock that email for 15 minutes, even with the right password.
- 20 failed logins from one IP in 15 minutes block that IP's logins.
- Signup and invite links: 20 requests per IP per 15 minutes.
- The whole API: 300 requests per IP per minute.
- A right password clears the email's count. A blocked call gets 429 with `Retry-After`.

Counts are in memory, per worker, and reset on restart.
The client IP is read from `X-Forwarded-For` behind the proxy: `TRUSTED_PROXY_HOPS=1` for Coolify's Traefik; raise it if Cloudflare sits in front.
`RATE_LIMIT_ENABLED=false` turns the limits off (tests do this).
A locked-out CEO can wait 15 minutes, or restart the API.
