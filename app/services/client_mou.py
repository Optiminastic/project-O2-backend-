"""Client MOU (Memorandum of Understanding) for a project, as a PDF.

The wording is Optiminastic's standard client MOU. The client's details come
from the client record, ours from the settings, and Annexure 1 (the scope)
from the project. It is emailed from step 3 of the New project form, and the team
can download or resend it from the project page, or remind the client to return
every signed MOU at once from the client's MOU tab.
"""

import io
import re
from enum import Enum
from xml.sax.saxutils import escape

from fastapi import HTTPException, status
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.config import settings
from app.models import Client, Project
from app.services.agent_mou import MARGIN, require_company_name
from app.services.email import send_email, smtp_configured
from app.services.numbering import business_date
from app.services.work_order import pdf_money

# Shown where the client fills in a detail the app does not hold.
BLANK = ""
MISSING = "-"
FILL_IN_LINE = "_" * 30
# The client side is represented by its signatory, who signs the MOU.
CLIENT_REPRESENTATIVE = "Signatory"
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


def mou_parties(project: Project) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(client rows, agency rows) of (label, value), in print order."""
    client = require_mou_client(project)
    name = client.legal_name or client.business_name
    msme = client.msme_number or ("Yes" if client.msme else MISSING)
    client_rows = [
        ("Company name", name),
        ("Legal status", legal_status(name)),
        ("Address", client.billing_address or MISSING),
        ("Represented by", CLIENT_REPRESENTATIVE),
        ("Contact number", client.phone or MISSING),
        ("Email address", client.email),
        ("GST number", client.gst_number or MISSING),
        ("MSME certificate", msme),
    ]
    agency_rows = [
        ("Company name", require_company_name()),
        ("Legal status", settings.company_legal_status),
        ("Registered address", settings.company_address),
        ("Represented by", settings.company_signatory_name),
        ("Email address", settings.company_signatory_email),
    ]
    return client_rows, agency_rows


def mou_annexure(project: Project) -> list[tuple[str, str]]:
    """Annexure 1, the scope of work: (label, value) rows from the project."""
    services = [
        f"{s.title} (SAC {s.sac_code})" if s.sac_code else s.title
        for s in project.services
    ]
    contract = (
        f"{pdf_money(project.contract_value)} plus applicable GST" if project.contract_value else "As per the quotation"
    )
    return [
        ("Project", f"{project.code} - {project.title}"),
        ("Brand", project.brand or MISSING),
        ("Services", ", ".join(services) or MISSING),
        ("Start month", project.start_date.strftime("%B %Y") if project.start_date else MISSING),
        ("End date", project.end_date.strftime("%d %b %Y") if project.end_date else MISSING),
        ("Contract value", contract),
        ("Scope of work", project.description or "As discussed and agreed for this project."),
    ]


def _bank_details() -> str:
    return (
        f"Bank name: {settings.company_bank_name}; branch: {settings.company_bank_branch}; "
        f"IFSC: {settings.company_bank_ifsc}; account number: {settings.company_bank_account}. "
        f"GST: {settings.company_gstin} (shall appear on all client or supplier invoices)."
    )


def mou_clauses(project: Project) -> list[tuple[str, str]]:
    """The terms and conditions as (heading, text), in print order."""
    client = require_mou_client(project)
    return [
        ("General", "The objective of this collaboration between the Client and the Agency is to enhance the Client's digital marketing efforts and online presence. The parties aim to achieve this by leveraging the Agency's expertise in digital marketing strategies, including search engine optimization (SEO), social media marketing, content creation and website optimization. By collaborating effectively, the parties seek to increase brand awareness, drive website traffic, improve customer engagement and, ultimately, boost the Client's sales."),
        ("Scope of Work", "The scope of work shall be determined and mutually agreed upon as per Annexure 1. The details, deliverables, timelines, commission and any other relevant terms for each project will be outlined and confirmed in writing before work begins."),
        ("Payment Terms", f"The quotation amounts in Annexure 1 are exclusive of applicable taxes and are payable into the following bank account of the Agency. {_bank_details()} Confirmation of payment must be sent by email to {settings.company_signatory_email} or any other contact the Agency shares later. Payment should be processed within {PAYMENT_DAYS} working days from the date of the invoice. In case of non-payment, interest at {LATE_INTEREST_RATE}% per annum shall be charged on the outstanding amount from the date of the invoice until realization. Applicable TDS at {CLIENT_TDS_RATE}% shall be deducted as per prevailing provisions."),
        ("Timeline", "The agreement commences upon verbal and written commitment, or on the day both parties sign it. The agreement lasts 1 year from the date of signing."),
        ("Cost Estimates", f"Cost estimates indicate the amounts to be paid for project execution. The Agency's cost estimate is always the net amount, exclusive of {GST_RATE}% GST. Payment from the Client will be the net amount plus applicable taxes ({GST_RATE}% GST). Vendor quotations are valid for {QUOTE_VALID_DAYS} days only and may change with market factors, supplier changes or unforeseen circumstances."),
        ("Materials Supplied by the Client", "Materials the Client provides for production must be in a program and format compatible with the Agency's, and of good enough quality for final finished art. They include, but are not limited to, logos, artistic works, photography, videography and complete, edited, spell-checked copy. If the quality is too poor to use and the Agency must retouch, amend, enhance or re-create it, the Agency will quote for this first and needs the Client's authorization before proceeding."),
        ("Dispute Resolution", "Disputes arising from this agreement shall be resolved amicably between the parties. If that is not possible, disputes shall be referred to arbitration under the Arbitration and Conciliation Act, 1996. The language of dispute resolution and arbitration shall be English, and the seat of arbitration shall be Mumbai, India. In disputes about the implementation and management of tasks, the Client's decision will be final and binding on the Agency. The Agency is not responsible for delays caused by approvals or decisions not communicated in time."),
        ("Amendments, Corrections and Additions (Managing Scope Creep)", "Amendments or additions outside the agreed cost estimate may result in further fees, which may include, but are not limited to, travel, accommodation, consultations, third-party costs and other additional hard costs. The Agency will quote for these first and needs the Client's authorization before proceeding."),
        ("Data Storage and Online Disclaimer", f"The Agency will, at its own discretion, back up all its print and digital production and keep an archive of all original working documents for {ARCHIVE_MONTHS} months. The Agency is not liable if this backup is damaged by causes including, but not limited to, fire, computer failure, CD/DVD failure, power cuts, theft or malicious damage, websites and online third-party applications. For websites and digital media hosted by the Agency's appointed service providers, the Agency is not responsible for websites not functioning because of website programmes, website or third-party applications, or the hosting company's technical problems, or for the resulting down time to the Client."),
        ("Copyright", "Copyright constitutes ownership of all original master files and artwork. All materials purchased, produced, sourced and created by the Agency for a briefed project will be under shared copyright between the Agency and the Client."),
        ("Oversights", "The Agency will insist on a final signed-off proof, written approval by email, or a documented verbal go-ahead before proceeding to production."),
        ("Amendments", "Any amendments, corrections or additions to the agreed scope of work may result in additional fees. The Agency will quote for such changes and needs the Client's authorization before proceeding."),
        ("Evaluation", "The Client and the Agency shall evaluate progress under this agreement during the work through regular reporting by the Agency."),
        ("Recovery Costs", "The Agency is liable to complete the deliverables within the mutually agreed timelines. The Client must tell the Agency of any requirements at least 7 working days in advance. The Client may delay committed payments to the Agency until the work is delivered according to the agreed timelines. If the Agency decides to take legal action against the Client, each party will bear its own expenses. If the Agency must take legal action because the Client delays or withholds payment although the Agency delivered the agreed deliverables, the Client will be liable for the Agency's full legal costs incurred to recover the full amount plus interest."),
        ("Refund Policy", f"We plan each project by dividing the work into milestones. Every project begins with a complete discovery and analysis and a scope of work document, so that both parties fully understand the work required and to avoid cancellations, reversals or disputes. As time is spent on every milestone and module, no refund is possible for work already completed. If a project is ended by mutual agreement, the Client keeps all completed work and any payment for further development becomes void; no previous payment or deposit is refunded. No payment is refunded once the Client approves mock-up designs and the project moves into development. There are no partial refunds for projects midway through a milestone. Services offered on special occasions are limited-time offers and cannot be cancelled. Digital marketing packages are not refundable, but the Client may cancel with {NOTICE_DAYS} days' written notice. There are no refunds on deposits or payments for projects abandoned or dormant for more than {NOTICE_DAYS} days."),
        ("Miscellaneous", f"All notices between the parties under this agreement shall be in writing and sent (a) by registered post, courier or personal delivery, or (b) by email, as the sender chooses, to: the Agency at {settings.company_legal_email}; the Client at {client.email}."),
    ]


def _styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    body = ParagraphStyle("body", parent=base["BodyText"], fontSize=9.5, leading=13, spaceAfter=4)
    return {
        "body": body,
        "label": ParagraphStyle("label", parent=body, textColor="#555555"),
        "heading": ParagraphStyle("heading", parent=body, fontName="Helvetica-Bold", fontSize=11, spaceBefore=10, spaceAfter=4),
        "title": ParagraphStyle("title", parent=base["Title"], fontSize=16, spaceAfter=2),
        "subtitle": ParagraphStyle("subtitle", parent=body, alignment=1, textColor="#555555", spaceAfter=12),
        "small": ParagraphStyle("small", parent=body, fontSize=8, textColor="#777777"),
    }


def _rows_table(rows: list[tuple[str, str]], styles: dict[str, ParagraphStyle]) -> Table:
    cells = [
        [Paragraph(escape(label), styles["label"]), Paragraph(escape(value or FILL_IN_LINE), styles["body"])]
        for label, value in rows
    ]
    table = Table(cells, colWidths=[45 * mm, None])
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -1), 0.25, "#dddddd")]))
    return table


def _signature_table(project: Project, styles: dict[str, ParagraphStyle]) -> Table:
    client = require_mou_client(project)

    def column(party: str, name: str, designation: str) -> list[Paragraph]:
        lines = [f"For {party}", f"Name: {name or FILL_IN_LINE}", f"Designation: {designation or FILL_IN_LINE}",
                 f"Signature: {FILL_IN_LINE}", f"Date: {FILL_IN_LINE}", f"Place: {SIGNING_PLACE}"]
        return [Paragraph(escape(line), styles["body"]) for line in lines]

    table = Table([[
        column(require_company_name(), settings.company_signatory_name, settings.company_signatory_designation),
        column(client.legal_name or client.business_name, BLANK, BLANK),
    ]], colWidths="*")
    table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    return table


def render_client_mou_pdf(project: Project) -> bytes:
    company = require_company_name()
    styles = _styles()
    client_rows, agency_rows = mou_parties(project)
    story = [
        Paragraph("Memorandum of Understanding (MoU)", styles["title"]),
        Paragraph(escape(f"Date: {business_date().strftime('%d %b %Y')}"), styles["subtitle"]),
        Paragraph("Parties Involved", styles["heading"]),
        Paragraph("Client", styles["label"]),
        _rows_table(client_rows, styles),
        Spacer(1, 4 * mm),
        Paragraph("Agency", styles["label"]),
        _rows_table(agency_rows, styles),
        Paragraph("Terms &amp; Conditions", styles["heading"]),
    ]
    story += [
        Paragraph(f"<b>{i}. {escape(heading)}:</b> {escape(text)}", styles["body"])
        for i, (heading, text) in enumerate(mou_clauses(project), start=1)
    ]
    story += [
        Paragraph("Annexure 1: Scope of Work", styles["heading"]),
        _rows_table(mou_annexure(project), styles),
        Spacer(1, 12 * mm),
        KeepTogether([_signature_table(project, styles)]),
        Spacer(1, 8 * mm),
        Paragraph("Generated by Project O2.", styles["small"]),
    ]
    buffer = io.BytesIO()
    SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=MARGIN, rightMargin=MARGIN, topMargin=MARGIN, bottomMargin=MARGIN,
        title=f"MOU {project.code}", author=company,
    ).build(story)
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
