from datetime import date, datetime

from pydantic import BaseModel, EmailStr, ConfigDict, Field, field_validator, model_validator

from app.schemas.fields import (
    OptionalTan,
    OptionalCin,
    Gstin,
    LongText,
    Name,
    OptionalName,
    OptionalPhone,
    OptionalText,
    OptionalUdyam,
)

MSME_NUMBER_REQUIRED = "Enter the Udyam registration number for an MSME client."
MAX_CC_EMAILS = 10


def clean_cc_emails(emails: list[str] | None, primary: str | None) -> list[str]:
    """Each address once, lower-cased, without the primary email."""
    seen: list[str] = []
    for e in emails or []:
        e = e.strip().lower()
        if e and e != (primary or "").strip().lower() and e not in seen:
            seen.append(e)
    return seen


class ClientCreate(BaseModel):
    """The client intake form: every field on it is required.

    Business name, email, GSTIN, address and the MSME answer must be sent, and an MSME
    client also needs its Udyam number. The COI is optional. ``cc_emails`` are
    copied on the client's invoice emails. The agent falls back to the in-house
    "Opti" agent when not sent. Legal name, phone, category and notes are not on the
    form and stay optional.
    """

    business_name: Name
    legal_name: OptionalName = None
    email: EmailStr
    cc_emails: list[EmailStr] = Field(default=[], max_length=MAX_CC_EMAILS)
    phone: OptionalPhone = None
    billing_address: LongText
    gst_number: Gstin
    # The TAN the client deducts TDS under; matches the client to its entries in our Form 26AS.
    tan: OptionalTan = None
    coi: OptionalCin = None
    msme: bool
    # The Udyam registration number, kept only for (and required of) an MSME client.
    msme_number: OptionalUdyam = None
    category: OptionalName = None
    notes: OptionalText = None
    agent_id: int | None = None

    @model_validator(mode="after")
    def _msme_number_only_for_msme(self):
        if not self.msme:
            self.msme_number = None
        elif not self.msme_number:
            raise ValueError(MSME_NUMBER_REQUIRED)
        self.cc_emails = clean_cc_emails(self.cc_emails, self.email)
        return self


class ClientUpdate(BaseModel):
    """An edit sends only what changes, but cannot blank a required field."""

    business_name: Name | None = None
    legal_name: OptionalName = None
    email: EmailStr | None = None
    # When sent, replaces the list.
    cc_emails: list[EmailStr] | None = Field(default=None, max_length=MAX_CC_EMAILS)
    phone: OptionalPhone = None
    billing_address: LongText | None = None
    gst_number: Gstin | None = None
    tan: OptionalTan = None
    coi: OptionalCin = None
    msme: bool | None = None
    msme_number: OptionalUdyam = None
    category: OptionalName = None
    notes: OptionalText = None
    agent_id: int | None = None


class ClientOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    business_name: str
    legal_name: str | None = None
    email: EmailStr
    cc_emails: list[str] = []
    phone: str | None = None
    billing_address: str | None = None
    gst_number: str | None = None
    tan: str | None = None
    coi: str | None = None
    msme: bool = False
    msme_number: str | None = None
    category: str | None = None
    notes: str | None = None
    agent_id: int | None = None
    # Only the uploaded files' names: the stored paths are never exposed.
    mou_name: str | None = None
    created_at: datetime

    @field_validator("cc_emails", mode="before")
    @classmethod
    def _split_emails(cls, value):
        if isinstance(value, str):
            return [e for e in value.split(",") if e]
        return value or []


class ClientMouProject(BaseModel):
    """One of a client's projects, with when its MOU was emailed (None if not yet)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    code: str
    title: str
    start_date: date | None
    mou_sent_at: datetime | None


class MouReminderSent(BaseModel):
    """The signed-MOU reminder: who it went to and how many project MOUs it carried."""

    to_email: str
    cc: list[str]
    emailed: bool
    # Not emailed because sending failed, though email is set up (false when email is not set up).
    failed: bool = False
    projects: int
