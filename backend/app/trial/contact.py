"""Hold a visitor's contact details so that only the holder of the code can read them.

代碼只在建立試用的回應裡出現一次，資料庫存不到；兩把金鑰都由代碼導出，所以拿到資料庫、
備份或 WAL 的人解不開。代碼有 192 位元的亂數，不需要另外用慢速雜湊。
"""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_CODE = re.compile(r"[A-Za-z0-9_-]{32}")


@dataclass(frozen=True, slots=True)
class Contact:
    # 個資不進 repr：例外訊息與除錯輸出會把物件印出來。
    name: str = field(repr=False)
    phone: str = field(repr=False)
    email: str = field(repr=False)
    company: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class SealedContact:
    code_hash: str = field(repr=False)
    nonce: bytes = field(repr=False)
    ciphertext: bytes = field(repr=False)


def _derive(code: str, purpose: bytes) -> bytes:
    return HKDF(
        algorithm=SHA256(), length=32, salt=None, info=b"openvman:trial-contact:v1:" + purpose,
    ).derive(code.encode())


def new_code() -> str:
    return secrets.token_urlsafe(24)


def lookup_hash(code: str) -> str | None:
    """What the database is searched by; None for anything that cannot be a code."""
    return _derive(code, b"lookup").hex() if _CODE.fullmatch(code) else None


def seal(code: str, trial_id: str, contact: Contact) -> SealedContact:
    code_hash = lookup_hash(code)
    if code_hash is None:
        raise ValueError("not a contact code")
    nonce = secrets.token_bytes(12)
    plain = json.dumps(
        [contact.name, contact.phone, contact.email, contact.company], ensure_ascii=False,
    )
    # 綁試用編號：把別列的密文搬過來也解不開。
    ciphertext = AESGCM(_derive(code, b"encrypt")).encrypt(
        nonce, plain.encode(), trial_id.encode(),
    )
    return SealedContact(code_hash, nonce, ciphertext)


def unseal(code: str, trial_id: str, sealed: SealedContact) -> Contact:
    plain = AESGCM(_derive(code, b"encrypt")).decrypt(
        sealed.nonce, sealed.ciphertext, trial_id.encode(),
    )
    return Contact(*json.loads(plain))
