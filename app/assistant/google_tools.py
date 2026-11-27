"""Ask O2's Google tools: Gmail, Sheets and Drive, acting in the chatting user's own account.

Searching and reading run at once. Sending mail, changing a sheet and anything in Drive becomes a
confirm card. Deleting moves mail and files to the trash, never a permanent delete.
"""

import base64
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from email.message import EmailMessage
from html import unescape
from urllib.parse import quote

from sqlalchemy.orm import Session

from app.assistant import google_auth
from app.assistant.executor import ToolResult
from app.assistant.google_auth import GoogleError
from app.models import AssistantGoogleAccount, User

PREFIX = "google__"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
DRIVE = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER_MIME = "application/vnd.google-apps.folder"
DRIVE_FIELDS = "id,name,mimeType,modifiedTime,webViewLink"
DRIVE_KINDS = {
    "folder": FOLDER_MIME,
    "spreadsheet": "application/vnd.google-apps.spreadsheet",
    "document": "application/vnd.google-apps.document",
    "pdf": "application/pdf",
}

DEFAULT_RESULTS = 10
MAX_RESULTS = 25
MAX_BODY_CHARS = 4000
MAX_SHEET_ROWS = 200
MAX_UPLOAD_CHARS = 200_000
FIELD_VALUE_MAX = 200
_SHEET_URL_RE = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]+)")
_DRIVE_URL_RE = re.compile(r"/(?:file/d|folders|d)/([A-Za-z0-9_-]+)")
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class GoogleTool:
    name: str
    label: str
    description: str
    parameters: dict
    read_only: bool
    handler: Callable[["Context", dict], dict]

    @property
    def public_name(self) -> str:
        return f"{PREFIX}{self.name}"


@dataclass
class Context:
    db: Session
    user: User
    account: AssistantGoogleAccount

    def call(self, method: str, url: str, **kwargs) -> dict:
        return google_auth.call(self.db, self.account, method, url, **kwargs)


# ---------- argument helpers ----------


def _text(args: dict, key: str, required: bool = True) -> str:
    value = args.get(key)
    value = value.strip() if isinstance(value, str) else ""
    if required and not value:
        raise GoogleError(f"Missing {key}.")
    return value


def _count(args: dict) -> int:
    try:
        return max(1, min(int(args.get("max_results") or DEFAULT_RESULTS), MAX_RESULTS))
    except (TypeError, ValueError):
        return DEFAULT_RESULTS


def _id_from(value: str, pattern: re.Pattern) -> str:
    """Accepts a Google link or a bare id."""
    match = pattern.search(value)
    return match.group(1) if match else value


def _spreadsheet(args: dict) -> str:
    return _id_from(_text(args, "spreadsheet"), _SHEET_URL_RE)


def _rows(args: dict) -> list[list]:
    rows = args.get("rows")
    if not isinstance(rows, list) or not rows or not all(isinstance(r, list) for r in rows):
        raise GoogleError("rows must be a list of rows, each a list of cell values.")
    return rows


def _one_line(value: str) -> str:
    """Header values never carry line breaks, so a value cannot add headers of its own."""
    return " ".join(value.split())


def _addresses(value: str) -> str:
    parts = [p.strip() for p in _one_line(value).split(",") if p.strip()]
    if not parts or not all("@" in p for p in parts):
        raise GoogleError("Give each email address in full, separated by commas.")
    return ", ".join(parts)


# ---------- Gmail ----------


def _headers(message: dict) -> dict:
    return {h["name"].lower(): h["value"] for h in message.get("payload", {}).get("headers", [])}


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")


def _body(part: dict) -> str:
    """The message text: the plain-text part, or the HTML part without tags."""
    plain, html = [], []

    def walk(p: dict) -> None:
        data = p.get("body", {}).get("data")
        if data and p.get("mimeType") == "text/plain":
            plain.append(_decode(data))
        elif data and p.get("mimeType") == "text/html":
            html.append(_decode(data))
        for child in p.get("parts", []) or []:
            walk(child)

    walk(part)
    text = "\n".join(plain) or unescape(_TAG_RE.sub(" ", "\n".join(html)))
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:MAX_BODY_CHARS]


def gmail_search(ctx: Context, args: dict) -> dict:
    found = ctx.call("GET", f"{GMAIL}/messages", params={"q": _text(args, "query", required=False), "maxResults": _count(args)})
    messages = []
    for ref in found.get("messages", []):
        m = ctx.call("GET", f"{GMAIL}/messages/{ref['id']}", params={"format": "metadata", "metadataHeaders": ["From", "To", "Subject", "Date"]})
        h = _headers(m)
        messages.append({"message_id": m["id"], "from": h.get("from"), "to": h.get("to"), "subject": h.get("subject"), "date": h.get("date"), "snippet": unescape(m.get("snippet", ""))})
    return {"messages": messages, "total_estimate": found.get("resultSizeEstimate", len(messages))}


def gmail_read(ctx: Context, args: dict) -> dict:
    m = ctx.call("GET", f"{GMAIL}/messages/{quote(_text(args, 'message_id'), safe='')}", params={"format": "full"})
    h = _headers(m)
    return {"message_id": m["id"], "thread_id": m.get("threadId"), "from": h.get("from"), "to": h.get("to"), "cc": h.get("cc"), "subject": h.get("subject"), "date": h.get("date"), "body": _body(m.get("payload", {}))}


def gmail_send(ctx: Context, args: dict) -> dict:
    mail = EmailMessage()
    mail["To"] = _addresses(_text(args, "to"))
    if _text(args, "cc", required=False):
        mail["Cc"] = _addresses(_text(args, "cc", required=False))
    mail["Subject"] = _one_line(_text(args, "subject"))
    mail.set_content(_text(args, "body"))
    payload: dict = {}
    reply_to = _text(args, "reply_to_message_id", required=False)
    if reply_to:
        original = ctx.call("GET", f"{GMAIL}/messages/{quote(reply_to, safe='')}", params={"format": "metadata", "metadataHeaders": ["Message-ID"]})
        message_id = _headers(original).get("message-id")
        if message_id:
            mail["In-Reply-To"] = mail["References"] = message_id
        payload["threadId"] = original.get("threadId")
    payload["raw"] = base64.urlsafe_b64encode(mail.as_bytes()).decode()
    sent = ctx.call("POST", f"{GMAIL}/messages/send", json=payload)
    return {"sent": True, "message_id": sent.get("id"), "from": ctx.account.email}


def gmail_trash(ctx: Context, args: dict) -> dict:
    ctx.call("POST", f"{GMAIL}/messages/{quote(_text(args, 'message_id'), safe='')}/trash")
    return {"moved_to_trash": True}


# ---------- Sheets ----------


def _values_url(spreadsheet: str, cell_range: str, action: str = "") -> str:
    return f"{SHEETS}/{quote(spreadsheet, safe='')}/values/{quote(cell_range, safe='')}{action}"


def sheets_read(ctx: Context, args: dict) -> dict:
    spreadsheet = _spreadsheet(args)
    meta = ctx.call("GET", f"{SHEETS}/{quote(spreadsheet, safe='')}", params={"fields": "properties.title,sheets.properties(title,gridProperties)"})
    tabs = [s["properties"]["title"] for s in meta.get("sheets", [])]
    cell_range = _text(args, "range", required=False) or (tabs[0] if tabs else "A1:Z200")
    values = ctx.call("GET", _values_url(spreadsheet, cell_range)).get("values", [])
    return {"title": meta.get("properties", {}).get("title"), "tabs": tabs, "range": cell_range, "rows": values[:MAX_SHEET_ROWS], "row_count": len(values)}


def sheets_append(ctx: Context, args: dict) -> dict:
    res = ctx.call(
        "POST", _values_url(_spreadsheet(args), _text(args, "range"), ":append"),
        params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"}, json={"values": _rows(args)},
    )
    return {"added_rows": res.get("updates", {}).get("updatedRows"), "range": res.get("updates", {}).get("updatedRange")}


def sheets_update(ctx: Context, args: dict) -> dict:
    res = ctx.call("PUT", _values_url(_spreadsheet(args), _text(args, "range")), params={"valueInputOption": "USER_ENTERED"}, json={"values": _rows(args)})
    return {"updated_cells": res.get("updatedCells"), "range": res.get("updatedRange")}


def sheets_clear(ctx: Context, args: dict) -> dict:
    res = ctx.call("POST", _values_url(_spreadsheet(args), _text(args, "range"), ":clear"))
    return {"cleared": res.get("clearedRange")}


def sheets_delete_rows(ctx: Context, args: dict) -> dict:
    spreadsheet, tab = _spreadsheet(args), _text(args, "tab")
    try:
        first, last = int(args.get("first_row")), int(args.get("last_row") or args.get("first_row"))
    except (TypeError, ValueError) as exc:
        raise GoogleError("first_row and last_row are row numbers, starting at 1.") from exc
    if first < 1 or last < first:
        raise GoogleError("first_row and last_row are row numbers, starting at 1, with last_row not before first_row.")
    meta = ctx.call("GET", f"{SHEETS}/{quote(spreadsheet, safe='')}", params={"fields": "sheets.properties(sheetId,title)"})
    sheet_id = next((s["properties"]["sheetId"] for s in meta.get("sheets", []) if s["properties"]["title"] == tab), None)
    if sheet_id is None:
        raise GoogleError(f'No tab named "{tab}" in that spreadsheet.')
    ctx.call("POST", f"{SHEETS}/{quote(spreadsheet, safe='')}:batchUpdate", json={"requests": [
        {"deleteDimension": {"range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": first - 1, "endIndex": last}}},
    ]})
    return {"deleted_rows": last - first + 1, "tab": tab}


def sheets_create(ctx: Context, args: dict) -> dict:
    created = ctx.call("POST", SHEETS, json={"properties": {"title": _one_line(_text(args, "title"))}})
    if args.get("rows"):
        tab = created["sheets"][0]["properties"]["title"]
        ctx.call("POST", _values_url(created["spreadsheetId"], tab, ":append"), params={"valueInputOption": "USER_ENTERED"}, json={"values": _rows(args)})
    return {"spreadsheet_id": created["spreadsheetId"], "url": created.get("spreadsheetUrl")}


# ---------- Drive ----------


def _quoted(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def drive_search(ctx: Context, args: dict) -> dict:
    query = ["trashed = false"]
    name = _text(args, "query", required=False)
    if name:
        query.append(f"name contains {_quoted(name)}")
    kind = _text(args, "kind", required=False).lower()
    if kind in DRIVE_KINDS:
        query.append(f"mimeType = {_quoted(DRIVE_KINDS[kind])}")
    found = ctx.call("GET", DRIVE, params={
        "q": " and ".join(query), "pageSize": _count(args), "orderBy": "modifiedTime desc",
        "fields": f"files({DRIVE_FIELDS})", "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
    })
    return {"files": found.get("files", [])}


def _upload_body(args: dict, ctx: Context) -> tuple[bytes, str]:
    file_id = args.get("file_id")
    if file_id is not None:
        from app.assistant.executor import _attachment, _read  # noqa: PLC0415

        attachment = _attachment(ctx.db, file_id, ctx.user)
        if attachment is None:
            raise GoogleError("That attached file was not found.")
        return _read(attachment.file_path), attachment.content_type
    content = args.get("content")
    if not isinstance(content, str) or not content:
        raise GoogleError("Give the file's content, or the file_id of a file attached in this chat.")
    if len(content) > MAX_UPLOAD_CHARS:
        raise GoogleError("That text is too long to upload in one go.")
    return content.encode(), _text(args, "mime_type", required=False) or "text/plain"


def drive_upload(ctx: Context, args: dict) -> dict:
    data, mime = _upload_body(args, ctx)
    metadata: dict = {"name": _one_line(_text(args, "name"))}
    folder = _text(args, "folder_id", required=False)
    if folder:
        metadata["parents"] = [_id_from(folder, _DRIVE_URL_RE)]
    boundary = f"o2-{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(metadata)}\r\n"
        f"--{boundary}\r\nContent-Type: {mime}\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--".encode()
    created = ctx.call(
        "POST", DRIVE_UPLOAD, params={"uploadType": "multipart", "fields": DRIVE_FIELDS, "supportsAllDrives": "true"},
        content=body, headers={"Content-Type": f"multipart/related; boundary={boundary}"},
    )
    return {"file": created}


def drive_create_folder(ctx: Context, args: dict) -> dict:
    metadata: dict = {"name": _one_line(_text(args, "name")), "mimeType": FOLDER_MIME}
    parent = _text(args, "parent_id", required=False)
    if parent:
        metadata["parents"] = [_id_from(parent, _DRIVE_URL_RE)]
    return {"folder": ctx.call("POST", DRIVE, params={"fields": DRIVE_FIELDS, "supportsAllDrives": "true"}, json=metadata)}


def drive_trash(ctx: Context, args: dict) -> dict:
    file_id = _id_from(_text(args, "file_id"), _DRIVE_URL_RE)
    moved = ctx.call("PATCH", f"{DRIVE}/{quote(file_id, safe='')}", params={"fields": "id,name", "supportsAllDrives": "true"}, json={"trashed": True})
    return {"moved_to_trash": moved.get("name") or file_id}


# ---------- the tool list ----------


def _schema(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required}


_S = {"type": "string"}
_ROWS = {"type": "array", "items": {"type": "array", "items": {}}, "description": "Rows of cell values, e.g. [[\"Name\", 100]]."}
_SPREADSHEET = {"type": "string", "description": "The spreadsheet's link or id."}
_RANGE = {"type": "string", "description": "A1 range with the tab name, e.g. \"Sheet1!A1:D20\" or just \"Sheet1\"."}
_MAX = {"type": "integer", "description": f"At most {MAX_RESULTS}."}

TOOLS = [
    GoogleTool("gmail_search", "Search Gmail", "Search the user's Gmail. query uses Gmail search syntax, e.g. \"from:ravi invoice newer_than:7d\".",
               _schema({"query": _S, "max_results": _MAX}, []), True, gmail_search),
    GoogleTool("gmail_read", "Read an email", "Read one email in full by message_id (from gmail_search).",
               _schema({"message_id": _S}, ["message_id"]), True, gmail_read),
    GoogleTool("gmail_send", "Send an email", "Send an email from the user's Gmail. to and cc are comma-separated addresses. Pass reply_to_message_id to reply in that thread.",
               _schema({"to": _S, "cc": _S, "subject": _S, "body": _S, "reply_to_message_id": _S}, ["to", "subject", "body"]), False, gmail_send),
    GoogleTool("gmail_trash", "Move an email to the trash", "Move one email to the Gmail trash by message_id.",
               _schema({"message_id": _S}, ["message_id"]), False, gmail_trash),
    GoogleTool("sheets_read", "Read a Google Sheet", "Read a Google Sheet: its tabs and the rows in range (the first tab when no range).",
               _schema({"spreadsheet": _SPREADSHEET, "range": _RANGE}, ["spreadsheet"]), True, sheets_read),
    GoogleTool("sheets_append", "Add rows to a Google Sheet", "Add rows after the last filled row of a tab.",
               _schema({"spreadsheet": _SPREADSHEET, "range": _RANGE, "rows": _ROWS}, ["spreadsheet", "range", "rows"]), False, sheets_append),
    GoogleTool("sheets_update", "Change cells in a Google Sheet", "Overwrite the cells in range with rows.",
               _schema({"spreadsheet": _SPREADSHEET, "range": _RANGE, "rows": _ROWS}, ["spreadsheet", "range", "rows"]), False, sheets_update),
    GoogleTool("sheets_clear", "Clear cells in a Google Sheet", "Empty the cells in range (the rows stay).",
               _schema({"spreadsheet": _SPREADSHEET, "range": _RANGE}, ["spreadsheet", "range"]), False, sheets_clear),
    GoogleTool("sheets_delete_rows", "Delete rows from a Google Sheet", "Delete rows first_row to last_row (numbered from 1) from one tab; rows below move up.",
               _schema({"spreadsheet": _SPREADSHEET, "tab": _S, "first_row": {"type": "integer"}, "last_row": {"type": "integer"}}, ["spreadsheet", "tab", "first_row"]), False, sheets_delete_rows),
    GoogleTool("sheets_create", "Create a Google Sheet", "Create a new Google Sheet, optionally with rows.",
               _schema({"title": _S, "rows": _ROWS}, ["title"]), False, sheets_create),
    GoogleTool("drive_search", "Search Google Drive", "Find files in the user's Google Drive by name. kind: folder, spreadsheet, document or pdf.",
               _schema({"query": _S, "kind": _S, "max_results": _MAX}, []), True, drive_search),
    GoogleTool("drive_upload", "Put a file in Google Drive", "Create a file in Drive from text content (mime_type e.g. text/csv) or from a file attached in this chat (file_id).",
               _schema({"name": _S, "content": _S, "mime_type": _S, "file_id": {"type": "integer"}, "folder_id": _S}, ["name"]), False, drive_upload),
    GoogleTool("drive_create_folder", "Create a Drive folder", "Create a folder in Google Drive.",
               _schema({"name": _S, "parent_id": _S}, ["name"]), False, drive_create_folder),
    GoogleTool("drive_trash", "Move a Drive file to the trash", "Move a Drive file or folder to the trash by its id or link.",
               _schema({"file_id": _S}, ["file_id"]), False, drive_trash),
]
_BY_NAME = {t.public_name: t for t in TOOLS}


def find(public_name: str) -> GoogleTool | None:
    return _BY_NAME.get(public_name or "")


def tool_schemas(db: Session, user: User) -> list[dict]:
    """The Google tools, only for a user who connected Google on a server where it is set up."""
    if not google_auth.is_configured() or google_auth.account_for(db, user) is None:
        return []
    return [
        {"type": "function", "function": {"name": t.public_name, "description": f"[Google] {t.description}", "parameters": t.parameters}}
        for t in TOOLS
    ]


def _value(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= FIELD_VALUE_MAX else text[: FIELD_VALUE_MAX - 1] + "…"


def describe(db: Session, user: User, tool: GoogleTool, args: dict) -> dict:
    """The confirm card: what will happen, in which Google account, with what."""
    account = google_auth.account_for(db, user)
    fields = [{"label": "Google account", "value": account.email if account else "Not connected"}]
    fields += [{"label": k.replace("_", " ").capitalize(), "value": _value(v)} for k, v in args.items() if v not in (None, "", [])]
    return {"summary": tool.label, "fields": fields}


def run(db: Session, user: User, tool: GoogleTool, args: dict) -> ToolResult:
    account = google_auth.account_for(db, user)
    if account is None or not google_auth.is_configured():
        return ToolResult(ok=False, status=409, data=None, error="Google is not connected. Connect it in Ask O2, Plugins.")
    try:
        return ToolResult(ok=True, status=200, data=tool.handler(Context(db, user, account), args))
    except GoogleError as exc:
        return ToolResult(ok=False, status=400, data=None, error=str(exc))
