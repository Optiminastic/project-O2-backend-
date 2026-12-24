"""The client proposal for a project, as a PDF on the Optiminastic letterhead.

It follows Optiminastic's proposal format: an opening line to the client, the Scope of Work
(each service the project bills), the Commercials (the contract value before GST), the
Timeline, and a closing signed by our signatory. The same Scope of Work and Commercials are
Annexure 1 of the client MOU (see services/client_mou.py).
"""

import io
from xml.sax.saxutils import escape

from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Flowable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.config import settings
from app.models import Project
from app.services.agent_mou import require_company_name
from app.services.letterhead import draw_letterhead, letterhead_page_options
from app.services.work_order import pdf_money

COMPANY_WEBSITE = "www.optiminastic.com"
AS_PER_QUOTATION = "As per the quotation"
TABLE_LINE = "#cccccc"
TABLE_HEAD = "#f2f2f2"


def proposal_styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    body = ParagraphStyle("p_body", parent=base["BodyText"], fontSize=10, leading=14, spaceAfter=6)
    return {
        "body": body,
        "cell": ParagraphStyle("p_cell", parent=body, spaceAfter=0),
        "head": ParagraphStyle("p_head", parent=body, fontName="Helvetica-Bold", spaceAfter=0),
        "heading": ParagraphStyle("p_heading", parent=body, fontName="Helvetica-Bold", fontSize=12,
                                  spaceBefore=10, spaceAfter=6),
        "title": ParagraphStyle("p_title", parent=body, fontName="Helvetica-Bold", fontSize=18, spaceAfter=10),
    }


def client_name(project: Project) -> str:
    client = project.client
    return (client.legal_name or client.business_name) if client else ""


def scope_rows(project: Project) -> list[tuple[str, str]]:
    """(service, description) for each service the project bills."""
    return [(s.title, s.description or project.description or s.title) for s in project.services]


def commercial_rows(project: Project) -> list[tuple[str, str]]:
    """(description, amount) lines, ending with the taxable amount.

    A project holds one contract value, not an amount per service: a single service carries it
    on its own line; several are summed up on one line.
    """
    amount = pdf_money(project.contract_value) if project.contract_value else AS_PER_QUOTATION
    titles = [s.title for s in project.services]
    if len(titles) == 1:
        lines = [(titles[0], amount)]
    else:
        lines = [(", ".join(titles) or project.title, amount)]
    return lines + [("Taxable amount", amount)]


def _table(head: tuple[str, str], rows: list[tuple[str, str]], styles, bold_last: bool = False) -> Table:
    cells = [[Paragraph(escape(h), styles["head"]) for h in head]]
    for i, (left, right) in enumerate(rows):
        style = styles["head"] if bold_last and i == len(rows) - 1 else styles["cell"]
        cells.append([Paragraph(escape(left), style), Paragraph(escape(right), style)])
    table = Table(cells, colWidths=["62%", "38%"])
    table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, TABLE_LINE),
        ("BACKGROUND", (0, 0), (-1, 0), TABLE_HEAD),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    return table


def scope_and_commercials(project: Project, styles) -> list[Flowable]:
    """The Scope of Work and Commercials, shared by the proposal and the MOU's Annexure 1."""
    return [
        Paragraph("Scope of Work", styles["heading"]),
        _table(("Service", "Description"), scope_rows(project), styles),
        Paragraph("Commercials", styles["heading"]),
        _table(("Description", "Amount (INR)"), commercial_rows(project), styles, bold_last=True),
    ]


def _signature_lines() -> str:
    contact = " | ".join(part for part in (settings.company_signatory_email, COMPANY_WEBSITE) if part)
    return "<br/>".join(escape(line) for line in (
        "Warm regards,", settings.company_signatory_name, settings.company_signatory_designation,
        require_company_name(), contact,
    ) if line)


def render_client_proposal_pdf(project: Project) -> bytes:
    styles = proposal_styles()
    client = escape(client_name(project) or "you")
    story: list[Flowable] = [
        Paragraph("PROPOSAL", styles["title"]),
        Paragraph(
            f"We are pleased to present our proposal for {client}. As a 360° digital marketing and technology "
            "company, we are committed to delivering seamless production management and execution that ensures "
            "top-quality output for your project.", styles["body"]),
        *scope_and_commercials(project, styles),
        Paragraph("Timeline", styles["heading"]),
        Paragraph("The services will be executed as per the schedule and agreed timelines, ensuring efficiency "
                  "and quality at every stage.", styles["body"]),
        Spacer(1, 4 * mm),
        Paragraph(
            "We are confident that our expertise and collaborative approach will ensure the success of this "
            f"project. Looking forward to partnering with {client} and making it a grand success.", styles["body"]),
        Spacer(1, 4 * mm),
        Paragraph(_signature_lines(), styles["body"]),
    ]
    buffer = io.BytesIO()
    SimpleDocTemplate(buffer, title=f"Proposal {project.code}", author=require_company_name(),
                      **letterhead_page_options()).build(story, onFirstPage=draw_letterhead, onLaterPages=draw_letterhead)
    return buffer.getvalue()


def proposal_filename(project: Project) -> str:
    return f"Proposal-{project.code}.pdf"
