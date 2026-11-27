"""Read a vendor's bill (PDF or image) with the AI model and turn it into the bill form's fields.

The model only proposes values. Every value is checked here before it reaches the form: the UPS code
must be one of the vendor's own codes, the GST rate one of the GST slabs, the date a real date and the
amounts positive. Anything that fails a check comes back empty, for the user to fill in.
"""

from __future__ import annotations

import base64
import json
import re
from collections import OrderedDict
from datetime import date

from app.assistant import llm
from app.schemas.project import VendorAssignmentOut
from app.schemas.vendor import BillReading, BillReadingLine
from app.services.identifiers import gstin_error
from app.services.taxation import GST_RATE_SLABS

MAX_TEXT = 300
MAX_INVOICE_NUMBER = 60
PROMPT = """You read a vendor's invoice for an Indian finance team. Reply with JSON only, no prose, in this shape:
{{"invoice_number": string|null, "invoice_date": "YYYY-MM-DD"|null, "supplier_gstin": string|null,
"supplier_name": string|null, "supplier_address": string|null, "gst_rate": number|null,
"lines": [{{"code": string|null, "description": string, "amount": number}}]}}

Rules:
- supplier_* is the business that issued the invoice (the seller), not the buyer. The buyer is {company}.
- amount is each line's value BEFORE GST, in rupees, as a plain number.
- gst_rate is the GST percentage charged (IGST, or CGST + SGST added together), for example 18.
- code: the vendor works on these jobs (UPS codes). Pick the code a line is for, by a printed code or by the
  service it describes. Use null when no job clearly matches. Never invent a code.
{codes}
- Use null for anything you cannot read."""


class BillUnreadable(Exception):
    """The model's reply was not the JSON asked for."""


def _data_url(content: bytes, content_type: str) -> str:
    return f"data:{content_type};base64,{base64.b64encode(content).decode()}"


def _file_part(content: bytes, filename: str, content_type: str) -> dict:
    if content_type == "application/pdf":
        return {"type": "file", "file": {"filename": filename, "file_data": _data_url(content, content_type)}}
    return {"type": "image_url", "image_url": {"url": _data_url(content, content_type)}}


def _code_list(assignments: list[VendorAssignmentOut]) -> str:
    if not assignments:
        return "  (The vendor has no jobs yet: use null for every code.)"
    return "\n".join(f"  {a.code}: {a.service_title} on {a.project_code} {a.project_title}" for a in assignments)


def _json_object(text: str) -> dict:
    """The JSON object in the reply, allowing for a ```json fence around it."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise BillUnreadable()
    try:
        data = json.loads(text[start : end + 1])
    except ValueError as exc:
        raise BillUnreadable() from exc
    if not isinstance(data, dict):
        raise BillUnreadable()
    return data


def _text(value, limit: int = MAX_TEXT) -> str | None:
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    return value[:limit] or None


def _date(value) -> date | None:
    try:
        parsed = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    # A bill is never dated in the future.
    return parsed if parsed and parsed <= date.today() else None


def _gstin(value) -> str | None:
    """A GSTIN that passes the same checks as the form, checksum included; a misread one is dropped."""
    cleaned = re.sub(r"\s", "", _text(value, 20) or "").upper()
    return cleaned if cleaned and gstin_error(cleaned) is None else None


def _rate(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if float(value) in GST_RATE_SLABS else None


def _amount(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return round(float(value), 2)


def _lines(raw, assignments: list[VendorAssignmentOut]) -> list[BillReadingLine]:
    """Lines matched to the vendor's codes. Lines on the same code are added together."""
    by_code = {a.code.upper(): a for a in assignments}
    merged: OrderedDict[str, BillReadingLine] = OrderedDict()
    unmatched: list[BillReadingLine] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or (amount := _amount(item.get("amount"))) is None:
            continue
        description = _text(item.get("description")) or ""
        match = by_code.get((_text(item.get("code"), 40) or "").upper())
        if match is None:
            unmatched.append(BillReadingLine(description=description, amount=amount))
        elif match.code in merged:
            merged[match.code].amount = round(merged[match.code].amount + amount, 2)
        else:
            merged[match.code] = BillReadingLine(
                assignment_id=match.id, code=match.code, service_title=match.service_title, description=description, amount=amount
            )
    return [*merged.values(), *unmatched]


def _project_id(lines: list[BillReadingLine], assignments: list[VendorAssignmentOut]) -> int | None:
    """The project, when every matched line is on the same one (a bill covers one project)."""
    projects = {a.id: a.project_id for a in assignments}
    found = {projects[line.assignment_id] for line in lines if line.assignment_id in projects}
    return found.pop() if len(found) == 1 else None


def _notes(lines: list[BillReadingLine], project_id: int | None) -> list[str]:
    notes = []
    unmatched = sum(1 for line in lines if line.assignment_id is None)
    if unmatched:
        notes.append(f"{unmatched} line{'s' if unmatched != 1 else ''} could not be matched to a UPS code. Enter those amounts yourself.")
    if project_id is None and any(line.assignment_id for line in lines):
        notes.append("The lines are on more than one project. A bill covers one project, so choose it and check the amounts.")
    return notes


def read_bill(
    content: bytes, filename: str, content_type: str, assignments: list[VendorAssignmentOut], company_name: str
) -> BillReading:
    """Ask the model to read the bill, then keep only values that pass the checks above."""
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": PROMPT.format(company=company_name, codes=_code_list(assignments))},
                _file_part(content, filename, content_type),
            ],
        }
    ]
    data = _json_object(llm.chat(messages, []).text)
    lines = _lines(data.get("lines"), assignments)
    project_id = _project_id(lines, assignments)
    return BillReading(
        invoice_number=_text(data.get("invoice_number"), MAX_INVOICE_NUMBER),
        invoice_date=_date(data.get("invoice_date")),
        supplier_gstin=_gstin(data.get("supplier_gstin")),
        supplier_name=_text(data.get("supplier_name")),
        supplier_address=_text(data.get("supplier_address")),
        gst_rate=_rate(data.get("gst_rate")),
        project_id=project_id,
        lines=lines,
        notes=_notes(lines, project_id),
    )
