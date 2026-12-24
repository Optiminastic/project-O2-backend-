"""Client MOU (Memorandum of Understanding) for a project, as a PDF on the Optiminastic letterhead.

It follows Optiminastic's MOU format: one table with the date and both parties, the terms and
conditions, and the signatures, then Anx - 1 (the project's Scope of Work and Commercials, as in
the proposal). The client's details come from the client record and ours from the settings; the
client's representative and signature are left for the client to fill in. It is emailed from step 3
of the New project form, and the team can download or resend it from the project page, or remind
the client to return every signed MOU at once from the client's MOU tab.
"""

import io
import re
from enum import Enum
from xml.sax.saxutils import escape

from fastapi import HTTPException, status
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.config import settings
from app.models import Client, Project
from app.services.agent_mou import require_company_name
from app.services.client_proposal import proposal_styles, scope_and_commercials
from app.services.letterhead import draw_letterhead, letterhead_page_options
from app.services.email import send_email, smtp_configured
from app.services.numbering import business_date

# Shown where the client fills in a detail the app does not hold.
BLANK = ""
MISSING = "-"
FILL_IN_LINE = "_" * 30
GST_RATE = 18
PAYMENT_DAYS = 7
LATE_INTEREST_RATE = 24
CLIENT_TDS_RATE = 2
QUOTE_VALID_DAYS = 15
ARCHIVE_MONTHS = 3
NOTICE_DAYS = 30
SIGNING_PLACE = "Mumbai"

# Longest match first: "Private Limited" also ends in "Limited".
_LEGAL_STATUSES = (
    (r"\b(private|pvt\.?)\s+(limited|ltd\.?)", "Private Limited"),
    (r"\bllp\b", "LLP"),
    (r"\b(limited|ltd\.?)\s*$", "Limited"),
)


def legal_status(name: str) -> str:
    """The company form, read from its registered name."""
    for pattern, label in _LEGAL_STATUSES:
        if re.search(pattern, name, re.IGNORECASE):
            return label
    return MISSING


def require_mou_client(project: Project) -> Client:
    if project.client is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Add a client to this project before making its MOU.")
    return project.client


# How the MOU prints a company form (its "Legal Status" row).
_SHORT_LEGAL_STATUS = {"Private Limited": "PVT LTD", "Limited": "LTD", "LLP": "LLP"}


def short_legal_status(name: str) -> str:
    """The company form as the MOU prints it: PVT LTD, LTD or LLP."""
    return _SHORT_LEGAL_STATUS.get(legal_status(name), MISSING)


def mou_parties(project: Project) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(client rows, agency rows) of (label, value), in print order. A blank value prints a line to fill in."""
    client = require_mou_client(project)
    name = client.legal_name or client.business_name
    msme = client.msme_number or ("Yes" if client.msme else MISSING)
    client_rows = [
        ("Company Name", name),
        ("Legal Status", short_legal_status(name)),
        ("Address", client.billing_address or MISSING),
        ("Represented by", BLANK),
        ("Contact Number", client.phone or BLANK),
        ("Email Address", client.email),
        ("GST Number", client.gst_number or MISSING),
        ("MSME Certificate (if any)", msme),
    ]
    agency_rows = [
        ("Company Name", require_company_name()),
        ("Legal Status", settings.company_legal_status),
        ("Register Address", settings.company_address),
        ("Represented by", settings.company_signatory_name),
        ("Email Address", settings.company_signatory_email),
    ]
    return client_rows, agency_rows


def bank_lines() -> list[str]:
    """The Agency's bank account, one line each, as clause 3 prints it."""
    return [
        f"Bank Name: {settings.company_bank_name}",
        f"Bank Branch: {settings.company_bank_branch}",
        f"Branch Code: {settings.company_bank_ifsc}",
        f"Account Number: {settings.company_bank_account}",
        f"GST: {settings.company_gstin} (shall appear on all client or supplier invoices).",
    ]


def mou_clauses(project: Project) -> list[tuple[str, list[str]]]:
    """The terms and conditions as (heading, paragraphs), in print order, worded as Optiminastic's MOU."""
    require_mou_client(project)
    return [
        ("General", ["The objective of this collaboration between Client and Agency (" + require_company_name() + ") is to enhance Clients digital marketing efforts and online presence. The parties aim to achieve this objective by leveraging Agency expertise in digital marketing strategies, including search engine optimization (SEO), social media marketing, content creation, and website optimization. By collaborating effectively, the parties seek to increase brand awareness, drive website traffic, improve customer engagement, and ultimately, boost sales of client."]),
        ("Scope of Work", ["The scope of work shall be determined and mutually agreed upon as per Anx - 1. The details, deliverables, timelines, commission and any other relevant terms for each project will be outlined and confirmed in writing prior to the commencement of work."]),
        ("Payment Terms", [
            "The quotation amounts are mentioned in Anx - 1 exclusive of applicable taxes is payable upon thereof into the following bank account of the agency:",
            *bank_lines(),
            f"Confirmation of payment must take place by way of sending such confirmation by email to {settings.company_signatory_email} or any other contact detail shared by the client on further dates.",
            f"Payment should be processed within {PAYMENT_DAYS} working days from the date of the invoice. In case of non-payment, interest at the rate of {LATE_INTEREST_RATE}% per annum shall be charged on the outstanding amount from the date of the invoice until realization. Applicable TDS at {CLIENT_TDS_RATE}% shall be deducted as per prevailing provisions.",
        ]),
        ("Timeline", ["The agreement commences upon verbal and written commitment or on the day both parties sign the agreement. The duration of the agreement is 1 year from the date of signing."]),
        ("Cost Estimates", [f"Cost estimates will indicate amounts to be paid for project execution. The agency's cost estimate price shall always be the net amount exclusive of {GST_RATE}% GST. Payment from the client will be net amount plus applicable taxes ({GST_RATE}% GST). Vendor quotations are only valid for a period of {QUOTE_VALID_DAYS} days and subject to change and dependent upon market factors, or supplier changes, or unforeseen circumstances."]),
        ("Materials supplied by Client", ["Materials provided from the client for execution of production must be in a program and format compatible with agency program and good quality for final finished art material and will include but not be limited to logos, artistic works, photography, videography and complete edited spell-checked copy. If quality is deemed too poor quality for usage, and the agency is required to retouch, amend, enhance or re-create, Agency will pre-quote these and will require client authorisation before proceeding."]),
        ("Dispute Resolution", ["Disputes arising from the agreement shall be resolved amicably between the parties. If amicable resolution is not possible, disputes shall be referred to arbitration under the provisions of the Arbitration and Conciliation Act, 1996. The language used in resolving disputes and arbitration shall be English. The seat of arbitration shall be Mumbai, India. In cases of disputes related to the implementation and management of tasks, the client's decision will be final and binding on the agency. Failure to communicate approvals or decisions in a timely manner will not hold the agency responsible."]),
        ("Amendments", ["Amendments, Corrections and Additions (Managing 'Scope Creep'): Any amendments or additions that are outside the agreed cost estimate may result in further fees on such amendments, or additions made and may include but not be limited to travel, accommodation, consultations, third party costs and or any additional hard costs. Agency will pre-quote these and will require client authorization before proceeding."]),
        ("Data Storage and Online Disclaimer", [f"The agency will at its own discretion back up all its print digital production as well as keep an archive of all original working documents for a period of Three ({ARCHIVE_MONTHS}) months. The agency will not be held liable if such backup material is damaged through to include but not limited to things such as fire, computer failure, CD / DVD failure, power cuts, theft or malicious damage, websites and online third-party applications. With regards websites and digital media hosted by the agency's appointed service provider/s or clients shall not be responsible for websites not functioning through website programmes & website applications or third-party website applications or hosting company's technical problems, or the resulting down time to the client."]),
        ("Copyright", ["Copyright will constitute ownership of all original master files and artwork. All materials purchased, produced, sourced and created for the production of a briefed project by the agency, will have shared copyright to the agency and the Client."]),
        ("Oversights", ["The agency will insist on a final signed off proof / or in writing in an e-mail / or documented verbal go-ahead before proceeding to production."]),
        ("Amendments", ["Any amendments, corrections, or additions to the agreed scope of work may result in additional fees. The agency will provide a quote for such changes and require client authorization before proceeding."]),
        ("Evaluation", ["The Client and the Agency shall evaluate the progress under this agreement during the process of work through regular reporting by the Agency."]),
        ("Recovery Costs", ["The agency is liable to complete the deliverables within the mutually agreed timelines. The client must inform the agency of any requirements at least 7 working days in advance. The client can delay the committed payments of the agency till the time the work is not delivered according to agreed timelines or until the deliveries are met. (As per clause 6) If the agency decides to take any legal actions against the client, then each will bear their own expenses. In the event of the agency having to institute legal action against the client due to delays/withhold in payment despite the agency delivering the agreed deliverables then the client will be liable for the agency's full legal cost incurred to recover the full costs plus interests."]),
        ("Refund policy", [f"In line with providing our customers with the best quality and client experience, we have established a considerate cancellation & refund policy. We plan each project by dividing work into milestones. All projects begin with a complete discovery/analysis and creation of a scope of work document. This is done to make sure that both parties have complete understanding of the work required and thus eliminate the potential for project cancellations, reversals, or disputes. As there is time spent to achieve every milestone and complete every module, a refund is not possible for work already completed. In the event of a project terminated on a mutual basis, the client has control of all completed work and any payment for further development will become void. No previous payment or deposit would be refunded. No payment will be refunded once the client approves mock-up designs and we move into the development phase of the project. There are no partial refunds for projects midway through a milestone phase. No cancellations are entertained for services that our marketing team has offered on special occasions. These are limited time offers and cannot be cancelled. Digital marketing packages are not refundable, but the client may cancel with a notice written {NOTICE_DAYS} days in advance. We do not offer refunds on deposits or payments for projects that are abandoned or lay dormant for more than {NOTICE_DAYS} days."]),
        ("Miscellaneous", [
            "Any or all notices to be given by the parties hereto to each other under this agreement shall be in writing and shall be transmitted",
            "(a) By registered post or by courier service or by personal delivery",
            "(b) By electronic mail as elected by the party giving such notice, at the addresses as mentioned below:",
            f"In the case of notice to agency: {settings.company_legal_email}",
            f"In the case of notice to Client: {require_mou_client(project).email}",
        ]),
    ]


def _styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    body = ParagraphStyle("body", parent=base["BodyText"], fontSize=9.5, leading=13, spaceAfter=4, alignment=4)
    return {
        "body": body,
        "cell": ParagraphStyle("cell", parent=body, spaceAfter=0, alignment=0),
        "label": ParagraphStyle("label", parent=body, spaceAfter=0, alignment=0, fontName="Helvetica-Bold"),
        "heading": ParagraphStyle("heading", parent=body, fontName="Helvetica-Bold", fontSize=11, spaceBefore=8, spaceAfter=4),
        "title": ParagraphStyle("title", parent=body, fontName="Helvetica-Bold", fontSize=15, alignment=1, spaceAfter=8),
        "bank": ParagraphStyle("bank", parent=body, fontName="Helvetica-Bold", spaceAfter=1, leftIndent=12),
    }


TABLE_LINE = "#bbbbbb"
SECTION_FILL = "#f2f2f2"


def _parties_table(project: Project, styles: dict[str, ParagraphStyle]) -> Table:
    """One bordered table: the date, then the Client's rows and the Agency's, each under its heading."""
    client_rows, agency_rows = mou_parties(project)
    cells: list[list] = []
    sections: list[int] = []

    def row(label: str, value: str | None, section: bool = False) -> None:
        if section:
            sections.append(len(cells))
            cells.append([Paragraph(escape(label), styles["label"]), ""])
            return
        cells.append([Paragraph(escape(label), styles["label"]),
                      Paragraph(escape(value) if value else FILL_IN_LINE, styles["cell"])])

    row("Date:", business_date().strftime("%d-%b-%y"))
    row("Parties Involved", None, section=True)
    row("Client", None, section=True)
    for label, value in client_rows:
        row(label + ":", value)
    row("Agency", None, section=True)
    for label, value in agency_rows:
        row(label + ":", value)

    table = Table(cells, colWidths=[52 * mm, None])
    style = [("GRID", (0, 0), (-1, -1), 0.5, TABLE_LINE), ("VALIGN", (0, 0), (-1, -1), "TOP")]
    for i in sections:
        style += [("SPAN", (0, i), (1, i)), ("BACKGROUND", (0, i), (1, i), SECTION_FILL)]
    table.setStyle(TableStyle(style))
    return table


def _clause_flowables(project: Project, styles: dict[str, ParagraphStyle]) -> list:
    out = []
    for number, (heading, paragraphs) in enumerate(mou_clauses(project), start=1):
        first, *rest = paragraphs
        out.append(Paragraph(f"<b>{number}. {escape(heading)}:</b> {escape(first)}", styles["body"]))
        bank = set(bank_lines())
        out += [Paragraph(escape(p), styles["bank"] if p in bank else styles["body"]) for p in rest]
    return out


def _signature_table(project: Project, styles: dict[str, ParagraphStyle]) -> Table:
    client = require_mou_client(project)

    def column(name: str, designation: str) -> Paragraph:
        lines = [f"Name: {name or FILL_IN_LINE}", f"Designation: {designation or FILL_IN_LINE}",
                 f"Signature: {FILL_IN_LINE}", f"Date: {FILL_IN_LINE}", f"Place: {SIGNING_PLACE}"]
        return Paragraph("<br/>".join(escape(line) for line in lines), styles["cell"])

    table = Table([
        [Paragraph(escape(f"For {require_company_name()}"), styles["label"]),
         Paragraph(escape(f"For {client.legal_name or client.business_name}"), styles["label"])],
        [column(settings.company_signatory_name, settings.company_signatory_designation), column(BLANK, BLANK)],
    ], colWidths="*")
    table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, TABLE_LINE), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                               ("TOPPADDING", (0, 1), (-1, 1), 6), ("BOTTOMPADDING", (0, 1), (-1, 1), 6)]))
    return table


def render_client_mou_pdf(project: Project) -> bytes:
    company = require_company_name()
    styles = _styles()
    story = [
        Paragraph("Memorandum of Understanding (MoU)", styles["title"]),
        _parties_table(project, styles),
        Paragraph("Terms &amp; Condition", styles["heading"]),
        *_clause_flowables(project, styles),
        Spacer(1, 6 * mm),
        KeepTogether([_signature_table(project, styles)]),
        PageBreak(),
        Paragraph("Anx - 1", styles["title"]),
        *scope_and_commercials(project, proposal_styles()),
    ]
    buffer = io.BytesIO()
    SimpleDocTemplate(buffer, title=f"MOU {project.code}", author=company, **letterhead_page_options()).build(
        story, onFirstPage=draw_letterhead, onLaterPages=draw_letterhead,
    )
    return buffer.getvalue()


def mou_filename(project: Project) -> str:
    return f"MOU-{project.code}.pdf"


def client_recipients(client: Client) -> tuple[str, list[str]]:
    """(to, cc): the client's official email, copied to its CC list."""
    return client.email, [e for e in (client.cc_emails or "").split(",") if e]


def mou_recipients(project: Project) -> tuple[str, list[str]]:
    """(to, cc) for a project's MOU: its client's official email and CC list."""
    return client_recipients(require_mou_client(project))


class MouDelivery(str, Enum):
    """What happened to an MOU email."""

    SENT = "sent"
    NOT_SET_UP = "not_set_up"  # no SMTP settings, so nothing was tried
    FAILED = "failed"  # SMTP is set up but the send failed


def send_client_mou_email(project: Project, pdf: bytes) -> MouDelivery:
    """Email the MOU to the client, and say whether it went out, email is not set up, or sending failed."""
    client = require_mou_client(project)
    to_email, cc = mou_recipients(project)
    sender = require_company_name()
    subject = f"MOU from {sender}: {project.code} {project.title}"
    text = (
        f"Dear {client.business_name},\n\n"
        f"Please find attached the Memorandum of Understanding for {project.title}. "
        f"Please review it, sign it and send the signed copy back to {settings.company_signatory_email}.\n\n"
        f"{settings.company_signatory_name}\n{settings.company_signatory_designation}\n{sender}"
    )
    e = escape
    html = f"""\
<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:520px;margin:0 auto;color:#111">
  <h2 style="font-weight:600;margin:0 0 4px">Memorandum of Understanding</h2>
  <p style="color:#555;margin:0 0 20px">From {e(sender)} · {e(project.code)} {e(project.title)}</p>
  <p>Dear {e(client.business_name)},</p>
  <p>Please find the MOU for <strong>{e(project.title)}</strong> attached. Please review it, sign it and send the signed copy back to {e(settings.company_signatory_email)}.</p>
  <p>{e(settings.company_signatory_name)}<br>{e(settings.company_signatory_designation)}<br>{e(sender)}</p>
</div>"""
    sent = send_email(
        to_email=to_email, subject=subject, text=text, html=html, cc=cc,
        attachments=[(mou_filename(project), pdf, "application/pdf")],
    )
    if sent:
        return MouDelivery.SENT
    # send_email reports both cases as False; tell them apart for the user and the audit trail.
    return MouDelivery.FAILED if smtp_configured() else MouDelivery.NOT_SET_UP


def send_signed_mou_reminder(client: Client, projects: list[Project]) -> MouDelivery:
    """Remind the client to sign and return the MOUs of ``projects``, each attached again."""
    to_email, cc = client_recipients(client)
    sender = require_company_name()
    lines = [f"{p.code} - {p.title}" for p in projects]
    subject = f"Reminder: signed MOU{'s' if len(projects) > 1 else ''} pending from {client.business_name}"
    text = (
        f"Dear {client.business_name},\n\n"
        "This is a reminder to sign and return the Memorandum of Understanding for:\n"
        + "".join(f"- {line}\n" for line in lines)
        + f"\nThe MOUs are attached again. Please send the signed copies to {settings.company_signatory_email}.\n\n"
        f"{settings.company_signatory_name}\n{settings.company_signatory_designation}\n{sender}"
    )
    e = escape
    items = "".join(f"<li>{e(line)}</li>" for line in lines)
    html = f"""\
<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:520px;margin:0 auto;color:#111">
  <h2 style="font-weight:600;margin:0 0 4px">Signed MOU reminder</h2>
  <p style="color:#555;margin:0 0 20px">From {e(sender)}</p>
  <p>Dear {e(client.business_name)},</p>
  <p>This is a reminder to sign and return the Memorandum of Understanding for:</p>
  <ul>{items}</ul>
  <p>The MOUs are attached again. Please send the signed copies to {e(settings.company_signatory_email)}.</p>
  <p>{e(settings.company_signatory_name)}<br>{e(settings.company_signatory_designation)}<br>{e(sender)}</p>
</div>"""
    attachments = [(mou_filename(p), render_client_mou_pdf(p), "application/pdf") for p in projects]
    sent = send_email(to_email=to_email, subject=subject, text=text, html=html, cc=cc, attachments=attachments)
    if sent:
        return MouDelivery.SENT
    return MouDelivery.FAILED if smtp_configured() else MouDelivery.NOT_SET_UP
