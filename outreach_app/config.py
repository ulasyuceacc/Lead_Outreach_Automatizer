"""Configuration & environment loader for outreach_app (standalone)."""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / "outreach.db"
KEY_PATH = DATA_DIR / ".fernet.key"
OAUTH_SECRETS_PATH = DATA_DIR / "google_oauth_client.json"

APP_HOST = os.environ.get("OUTREACH_HOST", "127.0.0.1")
APP_PORT = int(os.environ.get("OUTREACH_PORT", "8050"))
APP_BASE_URL = os.environ.get("OUTREACH_BASE_URL", f"http://{APP_HOST}:{APP_PORT}")

# Gmail OAuth2 Scopes: read inbox, send emails, create/modify labels/drafts, user email profile
GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/userinfo.email",
    "openid",
]


def load_env_var(name: str, default: str = "") -> str:
    """Read an environment variable from process env or local .env files."""
    val = os.environ.get(name, "").strip()
    if val:
        return val
    prefix = f"{name}="
    for env_file in (BASE_DIR / ".env", BASE_DIR.parent / ".env"):
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line.startswith(prefix):
                    v = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if v:
                        return v
    return default


def load_gemini_api_key() -> str:
    """Optionally reuse GEMINI_API_KEY from environment or parent .env for AI personalization."""
    return load_env_var("GEMINI_API_KEY", "")


BRAND_NAME = load_env_var("OUTREACH_BRAND_NAME", "OutreachAI")
BRAND_DOMAIN = load_env_var("OUTREACH_BRAND_DOMAIN", "example.com")
SENDER_NAME = load_env_var("OUTREACH_SENDER_NAME", "Adınız Soyadınız")
# Address that gets a notifier email whenever a campaign reply arrives (overridable in UI settings)
NOTIFY_EMAIL = load_env_var("OUTREACH_NOTIFY_EMAIL", "")
