"""Normalize what a visitor typed, and hash it so the raw contact is never stored."""

from __future__ import annotations

import hashlib
import hmac
import re
import unicodedata

from .errors import TrialError

_EMAIL = re.compile(r"[^\s@<>\"',;:()\[\]\\]{1,64}@[a-z0-9.-]{1,190}\.[a-z0-9-]{2,63}")
_COMPANY_MAX_CHARS = 60
NAME_MAX_CHARS = 100
_CONTROL = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def _fold(value: str) -> str:
    # 全形的英數與符號（中文輸入法常見）先換成半形，同一個人換輸入法還是同一個人。
    return unicodedata.normalize("NFKC", value).strip()


def normalize_email(value: str) -> str:
    email = _fold(value).lower()
    if not _EMAIL.fullmatch(email) or ".." in email:
        raise TrialError("INVALID_INPUT", "Email 格式不正確。")
    return email


def normalize_phone(value: str) -> str:
    """Digits only, Taiwan's +886 written as a leading 0; an extension stays after ``#``."""
    main, _, extension = _fold(value).lower().replace("ext.", "#").replace("分機", "#").partition("#")
    if re.search(r"[^\d+()\-.\s]", main) or re.search(r"[^\d\-.\s#]", extension):
        raise TrialError("INVALID_INPUT", "電話格式不正確。")
    digits = re.sub(r"\D", "", main)
    if main.lstrip(" (").startswith("+") or digits.startswith("00"):
        digits = digits.removeprefix("00")
        if digits.startswith("886"):
            digits = "0" + digits.removeprefix("886").lstrip("0")
        else:
            digits = f"+{digits}"
    elif digits.startswith("886") and len(digits) >= 11:
        digits = "0" + digits.removeprefix("886").lstrip("0")
    if not 8 <= len(digits.lstrip("+")) <= 15:
        raise TrialError("INVALID_INPUT", "電話格式不正確。")
    extension = re.sub(r"\D", "", extension)
    return f"{digits}#{extension}" if extension else digits


def normalize_company(value: str) -> str:
    if any(unicodedata.category(char) in _CONTROL | {"Co"} for char in value.strip()):
        raise TrialError("INVALID_INPUT", "公司名稱含有不支援的字元。")
    company = re.sub(r"\s+", " ", value).strip()
    if not company or len(company) > _COMPANY_MAX_CHARS or not re.search(r"\w", company):
        raise TrialError("INVALID_INPUT", f"公司名稱請填 1 到 {_COMPANY_MAX_CHARS} 個字。")
    return company


def normalize_name(value: str) -> str:
    """Optional, so an empty name is fine; private-use characters stay (rare surnames use them)."""
    name = value.strip()
    if len(name) > NAME_MAX_CHARS or any(unicodedata.category(char) in _CONTROL for char in name):
        raise TrialError("INVALID_INPUT", "姓名太長或含有不支援的字元。")
    return name


def contact_hash(secret: str, kind: str, value: str) -> str:
    # kind 一起進雜湊：email 與電話剛好同值時也不會撞在一起。
    return hmac.new(secret.encode(), f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()


def company_hash(secret: str, company: str) -> str:
    return contact_hash(secret, "company", _fold(company).casefold())
