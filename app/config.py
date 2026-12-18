from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration, loaded from environment / .env."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+psycopg://o2_admin:o2_secret@localhost:5432/projecto2"
    secret_key: str = "dev-secret-change-me"
    access_token_expire_minutes: int = 720
    algorithm: str = "HS256"
    frontend_origin: str = "http://localhost:3000"
    upload_dir: str = "./uploads"

    # Object storage (Amazon S3). If aws_s3_bucket is set, uploads are written to
    # s3://<bucket>/<prefix> and downloads are served via presigned URLs;
    # otherwise files are written to upload_dir on local disk. Credentials fall
    # back to the standard AWS chain when the explicit keys are left blank.
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_region: str = "ap-south-1"
    aws_s3_bucket: str = ""
    aws_s3_prefix: str = "o2/"

    app_name: str = "Project O2 API"
    api_v1_prefix: str = "/api"

    # Only emails on this domain may sign up or be invited (the workspace).
    workspace_email_domain: str = "optiminastic.com"

    # Outgoing email (team invitations). If smtp_host is blank, sending is
    # skipped gracefully and the invite link is surfaced in the UI / logs instead.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from_email: str = ""
    smtp_from_name: str = "Project O2"
    smtp_reply_to: str = ""
    smtp_use_tls: bool = True
    invite_expire_hours: int = 168  # 7 days
    password_reset_expire_minutes: int = 30

    # Supplier details printed on every proforma and tax invoice. A GST tax
    # invoice is invalid without the supplier's legal name and GSTIN, so issuing
    # is refused when either is blanked. Defaults are Optiminastic's own
    # registered details (public: they appear on every invoice); env overrides.
    company_legal_name: str = "OPTIMINASTIC INFOMEDIA PVT LTD"
    company_address: str = (
        "8 floor, Unit No. 8002, NIBR Corporate Park 1 Aerocity, NIBR Corporate Park, Safed Pool, "
        "Andheri East, Mumbai, Mumbai Suburban, Maharashtra, 400072"
    )
    company_gstin: str = "27AACCO7134Q1ZW"
    company_state: str = "Maharashtra"
    company_pan: str = "AACCO7134Q"
    company_email: str = "info@optiminastic.com"
    company_bank_name: str = "IndusInd Bank Ltd"
    company_bank_account: str = "252122052018"
    company_bank_ifsc: str = "INDB0001075"
    company_bank_branch: str = "SakiNaka Branch"
    # Who signs the client MOU for us, and where clients send legal notices.
    company_legal_status: str = "Private Limited"
    # The MOU is signed by the Head of Finance by default.
    company_signatory_name: str = "Daval Patel"
    company_signatory_designation: str = "Head of Finance"
    company_signatory_email: str = "daval@optiminastic.com"
    company_legal_email: str = "legal@optiminastic.com"
    # Add Optiminastic's standard service list to the catalogue once, at startup.
    seed_service_catalogue: bool = True

    # Client-facing invoice links (/i/<token>).
    invoice_approval_link_days: int = 30
    invoice_view_link_days: int = 365

    # GST verification (GSTVerify — https://gstverify.co.in, GET <url>/{GSTIN}, X-API-Key header). When gst_api_key is blank the /gst endpoint
    # still validates the number and derives PAN + state offline; the legal /
    # trade name and registered address are only fetched when a key is present.
    gst_api_key: str = ""
    gst_api_url: str = "https://gstverify.co.in/api/v1/verify"
    # Local demos only: return a canned GSTVerify-shaped response instead of calling the API.
    gst_api_mock: bool = False

    # Vendor PAN check (Sandbox, https://sandbox.co.in). Whether a vendor's PAN is valid and
    # operative (linked to Aadhaar); an invalid or inoperative PAN means TDS at the higher rate.
    # Blank key or secret: no check, the TDS section's rate applies. Never log the key or secret.
    sandbox_api_key: str = ""
    sandbox_api_secret: str = ""
    sandbox_api_url: str = "https://api.sandbox.co.in"
    # Local demos only: every PAN comes back valid and operative, without calling Sandbox.
    sandbox_api_mock: bool = False

    # Ask O2 assistant (OpenRouter, OpenAI-compatible chat completions). Blank key: the assistant
    # reports "not set up yet" and the rest of the app is unaffected. Never log the key.
    openrouter_api_key: str = ""
    openrouter_model: str = "anthropic/claude-sonnet-4.5"
    openrouter_url: str = "https://openrouter.ai/api/v1/chat/completions"

    # Google sign-in for Ask O2's Gmail, Sheets and Drive tools (each user connects their own account).
    # Blank: the Connect Google card says Google is not set up. Never log the secret.
    google_client_id: str = ""
    google_client_secret: str = ""
    # Where Google sends the user back; blank means <frontend_origin>/portal/assistant/google.
    google_redirect_uri: str = ""

    # Rate limits (app/core/rate_limit.py): wrong-password lockout and a per-IP request cap.
    rate_limit_enabled: bool = True
    # Proxies in front of the API that append to X-Forwarded-For (Coolify's Traefik: 1).
    # Raise it if another proxy such as Cloudflare sits in front; 0 ignores the header.
    trusted_proxy_hops: int = 1

    @field_validator("database_url", mode="after")
    @classmethod
    def _normalize_db_scheme(cls, v: str) -> str:
        # Render / Heroku hand out URLs starting with `postgres://` or
        # `postgresql://`. Our stack uses psycopg3, which needs the explicit
        # `postgresql+psycopg://` driver scheme — rewrite it if missing.
        if v.startswith("postgres://"):
            v = "postgresql://" + v[len("postgres://") :]
        if v.startswith("postgresql://"):
            v = "postgresql+psycopg://" + v[len("postgresql://") :]
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
