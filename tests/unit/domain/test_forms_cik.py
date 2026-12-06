"""domain/forms.py CIK helpers (C11b)."""

from gotham.domain.forms import cik_variants, pad_cik


def test_pad_cik():
    assert pad_cik("320193") == "0000320193"
    assert pad_cik(" 320193 ") == "0000320193"
    assert pad_cik(320193) == "0000320193"
    assert pad_cik("CIK320193") == "CIK320193"
    assert pad_cik(None) == ""


def test_cik_variants():
    assert cik_variants("320193") == ["0000320193", "320193"]
    assert cik_variants("000") == ["0000000000", "0", "000"]
    assert cik_variants("abc") == ["abc"]
    assert cik_variants("") == []
