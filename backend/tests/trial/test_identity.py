from __future__ import annotations

import pytest

from app.trial.errors import TrialError
from app.trial.identity import (
    company_hash,
    contact_hash,
    normalize_company,
    normalize_email,
    normalize_phone,
)


@pytest.mark.parametrize("value", [
    "0912345678", "0912-345-678", "+886 912 345 678", "886912345678",
    "+886(0)912-345-678", "+88600912345678", "００８８６９１２３４５６７８", "０９１２３４５６７８",
])
def test_one_phone_number_written_many_ways(value):
    assert normalize_phone(value) == "0912345678"


def test_extensions_and_foreign_numbers_stay_distinct():
    assert normalize_phone("06-1234567 分機 12") == "061234567#12"
    assert normalize_phone("+1 415 555 0100") == "+14155550100"


@pytest.mark.parametrize("value", ["12345", "phone: 0912345678", "9" * 20, ""])
def test_bad_phones_are_refused(value):
    with pytest.raises(TrialError):
        normalize_phone(value)


def test_email_ignores_case_width_and_spaces():
    assert normalize_email("  Ａmy@Example.COM ") == "amy@example.com"


@pytest.mark.parametrize("value", ["amy", "a@b", "a b@example.com", "a@ex..com", "<a>@b.com"])
def test_bad_emails_are_refused(value):
    with pytest.raises(TrialError):
        normalize_email(value)


@pytest.mark.parametrize("value", ["", "   ", "---", "字" * 61, "a\nb", "a\u202eb"])
def test_bad_companies_are_refused(value):
    with pytest.raises(TrialError):
        normalize_company(value)


def test_hashes_depend_on_the_secret_and_the_kind():
    assert contact_hash("a", "email", "x") != contact_hash("b", "email", "x")
    assert contact_hash("a", "email", "x") != contact_hash("a", "phone", "x")
    assert company_hash("a", "ＡＢＣ") == company_hash("a", "abc")
