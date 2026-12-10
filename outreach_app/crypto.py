"""Fernet symmetric encryption for OAuth2 refresh tokens and SMTP/IMAP passwords."""

from __future__ import annotations

from cryptography.fernet import Fernet

from .config import KEY_PATH


def _get_fernet() -> Fernet:
    if KEY_PATH.exists():
        key = KEY_PATH.read_bytes().strip()
    else:
        key = Fernet.generate_key()
        KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
        KEY_PATH.write_bytes(key)
    return Fernet(key)


def encrypt_secret(plain: str | None) -> str:
    if not plain:
        return ""
    return _get_fernet().encrypt(plain.encode("utf-8")).decode("utf-8")


def decrypt_secret(token: str | None) -> str:
    if not token:
        return ""
    try:
        return _get_fernet().decrypt(token.encode("utf-8")).decode("utf-8")
    except Exception:
        return ""
