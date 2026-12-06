"""Pin how company-profile data is normalized and merged (company_profile/agent.py).

The merge helpers decide which leadership list, ages, auditor and directors end
up in ``company_profiles`` when a 10-K, a proxy (DEF 14A) and 8-Ks disagree.
They had no direct tests. These pin CURRENT behavior, right or wrong.
"""

from __future__ import annotations

import copy

import pytest

from gotham.application.company_profile import agent as cp


@pytest.mark.parametrize(
    ("cik", "acc", "doc", "url"),
    [
        (
            "0000320193",
            "0000320193-23-000106",
            "aapl.htm",
            "https://www.sec.gov/Archives/edgar/data/320193/000032019323000106/aapl.htm",
        ),
        (
            "320193",
            "0000320193-23-000106",
            "",
            "https://www.sec.gov/Archives/edgar/data/320193/000032019323000106/",
        ),
    ],
)
def test_sec_archive_url(cik, acc, doc, url):
    assert cp._sec_archive_url(cik, acc, doc) == url


@pytest.mark.parametrize(
    ("raw", "out"),
    [
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ("```\n[1]\n```", "[1]"),
        ('  {"a": 1}  ', '{"a": 1}'),
        (None, ""),
    ],
)
def test_strip_json_fences(raw, out):
    assert cp._strip_json_fences(raw) == out


@pytest.mark.parametrize(
    ("name", "out"),
    [
        ("Timothy D. Cook", "timothy cook"),
        ("Tim Cook", "tim cook"),
        ("Luca  Maestri", "luca maestri"),
        ("", ""),
    ],
)
def test_norm_person_name(name, out):
    assert cp._norm_person_name(name) == out


def test_person_social_fields_are_filled_and_kept_from_existing():
    people = [
        {"name": "Timothy D. Cook", "x": "  ", "linkedin": None},
        {"name": "Jeff Williams", "x": "https://x.com/jw", "linkedin": " "},
        "not a person",
    ]
    existing = [
        {
            "name": "Timothy Cook",
            "x": "https://x.com/tim",
            "linkedin": "https://linkedin.com/in/tc",
        }
    ]
    out = cp._ensure_person_social_fields(people, existing)
    assert out == [
        {
            "name": "Timothy D. Cook",
            "x": "https://x.com/tim",
            "linkedin": "https://linkedin.com/in/tc",
        },
        {"name": "Jeff Williams", "x": "https://x.com/jw", "linkedin": None},
    ]


def test_normalize_extracted_profile_maps_and_drops_fields():
    parsed = {
        "website": " https://example.com ",
        "social_media": {
            "x": " https://x.com/e ",
            "linkedin": None,
            "tiktok": "dropped",
        },
        "overview": {"summary": "s"},
        "workforce": {"total_employees": 10},
        "auditor": " KPMG LLP ",
        "leadership": {"as_of": "2023", "executives": [{"name": "A B"}]},
        "segments": {"items": []},
        "facilities": {"total_sq_ft": 5},
        "shares": {"outstanding": 7, "float": None},
        "unknown": 1,
    }
    assert cp._normalize_extracted_profile(parsed) == {
        "website": "https://example.com",
        "social_media": {"x": "https://x.com/e", "linkedin": None},
        "overview": {"summary": "s"},
        "workforce": {"total_employees": 10},
        "key_facts": {"auditor": "KPMG LLP"},
        "leadership": {
            "as_of": "2023",
            "executives": [{"name": "A B", "x": None, "linkedin": None}],
        },
        "segments": {"items": []},
        "facilities": {"total_sq_ft": 5},
        "shares": {"outstanding": 7},
    }


@pytest.mark.parametrize(
    "parsed",
    [None, [], {"social_media": {"x": None}, "shares": {"a": None}}],
)
def test_normalize_extracted_profile_returns_empty(parsed):
    assert cp._normalize_extracted_profile(parsed) == {}


def _execs(*rows):
    return [
        dict(zip(("name", "age", "is_ceo", "is_cfo"), r, strict=True)) for r in rows
    ]


def test_proxy_merge_sets_directors_and_auditor_fallback():
    incoming: dict = {}
    existing = {
        "board_of_directors": {
            "directors": [{"name": "Al Gore", "x": "https://x.com/ag"}]
        }
    }
    proxy = {
        "board_of_directors": {"as_of": "2024", "directors": [{"name": "Al Gore"}]},
        "auditor": " EY ",
    }
    cp._merge_proxy_into_incoming(
        incoming,
        existing,
        proxy,
        proxy_filed_date="2024-01-05",
        annual_filed_date="2023-11-03",
    )
    assert incoming == {
        "board_of_directors": {
            "as_of": "2024",
            "directors": [
                {"name": "Al Gore", "x": "https://x.com/ag", "linkedin": None}
            ],
        },
        "key_facts": {"auditor": "EY"},
    }


def test_proxy_merge_keeps_the_10k_auditor():
    incoming = {"key_facts": {"auditor": "KPMG"}}
    cp._merge_proxy_into_incoming(
        incoming,
        None,
        {"auditor": "EY"},
        proxy_filed_date="2024",
        annual_filed_date="2023",
    )
    assert incoming == {"key_facts": {"auditor": "KPMG"}}


def test_proxy_merge_ignores_non_dict_and_empty_executives():
    incoming: dict = {}
    cp._merge_proxy_into_incoming(
        incoming, None, "nope", proxy_filed_date="", annual_filed_date=""
    )
    cp._merge_proxy_into_incoming(
        incoming,
        None,
        {"leadership": {"executives": [{"age": 3}]}},
        proxy_filed_date="",
        annual_filed_date="",
    )
    assert incoming == {}


def test_proxy_leadership_is_used_when_there_is_no_base():
    incoming: dict = {}
    proxy = {"leadership": {"executives": _execs(("Tim Cook", 62, True, False))}}
    cp._merge_proxy_into_incoming(
        incoming, None, proxy, proxy_filed_date="2024-01-05", annual_filed_date=""
    )
    assert incoming["leadership"] == {
        "as_of": "2024-01-05",
        "executives": _execs(("Tim Cook", 62, True, False)),
    }


def test_newer_proxy_wins_and_borrows_missing_ages():
    incoming = {
        "leadership": {
            "as_of": "2023-09-30",
            "executives": _execs(
                ("Timothy D. Cook", 62, True, False), ("Old Cfo", 60, False, True)
            ),
        }
    }
    proxy = {
        "leadership": {
            "executives": _execs(
                ("Tim Cook", None, True, False), ("New Cfo", 50, False, True)
            )
        }
    }
    cp._merge_proxy_into_incoming(
        incoming,
        None,
        proxy,
        proxy_filed_date="2024-01-05",
        annual_filed_date="2023-11-03",
    )
    assert incoming["leadership"] == {
        "as_of": "2024-01-05",
        "executives": _execs(
            ("Tim Cook", None, True, False), ("New Cfo", 50, False, True)
        ),
    }  # "Tim Cook" != "timothy cook": two-token names are not shortened


def test_newer_10k_stays_authoritative_and_takes_proxy_ages():
    existing = {
        "leadership": {
            "as_of": "2023-09-30",
            "executives": _execs(
                ("Timothy D. Cook", None, True, False),
                ("Luca Maestri", 60, False, True),
            ),
        }
    }
    proxy = {
        "leadership": {
            "as_of": "2023-01-05",
            "executives": _execs(
                ("Timothy X. Cook", 62, True, False),
                ("Old Ceo", 70, True, False),
                ("Other Cfo", 55, False, True),
                ("Jeff Williams", 59, False, False),
            ),
        }
    }
    incoming: dict = {}
    before = copy.deepcopy(existing)
    cp._merge_proxy_into_incoming(
        incoming,
        existing,
        proxy,
        proxy_filed_date="2023-01-05",
        annual_filed_date="2023-11-03",
    )
    assert incoming["leadership"] == {
        "as_of": "2023-09-30",
        "executives": _execs(
            ("Timothy D. Cook", 62, True, False),
            ("Luca Maestri", 60, False, True),
            ("Jeff Williams", 59, False, False),
        ),
    }
    assert existing == before


def test_find_latest_filing_in_submissions():
    subs = {
        "filings": {
            "recent": {
                "form": ["8-K", "10-q", "10-K"],
                "accessionNumber": ["a1", "a2", "a3"],
                "filingDate": ["2024-02-01", "2024-01-15"],
                "reportDate": ["", "2023-12-30", "2023-09-30"],
                "primaryDocument": ["x.htm", "q.htm", "k.htm"],
            }
        }
    }
    assert cp._find_latest_filing_in_submissions(subs, {"10-Q", "10-K"}) == {
        "form": "10-q",
        "accession": "a2",
        "filed_date": "2024-01-15",
        "report_date": "2023-12-30",
        "primary_document": "q.htm",
    }
    assert cp._find_latest_filing_in_submissions(subs, {"10-K"})["filed_date"] == ""
    assert cp._find_latest_filing_in_submissions(subs, {"20-F"}) is None
    assert cp._find_latest_filing_in_submissions({}, {"10-K"}) is None


def test_8k_delta_applies_departures_and_appointments():
    incoming: dict = {}
    existing = {
        "leadership": {
            "executives": [
                {"name": "Old Cfo", "is_cfo": True},
                {"name": "Tim Cook", "is_ceo": True},
            ]
        }
    }
    delta = {
        "auditor": " PwC ",
        "leadership_changes": [
            {"name": "Old CFO", "action": "Departed", "effective_date": "2024-03-01"},
            {
                "name": " New Cfo ",
                "action": "appointed",
                "title": " CFO ",
                "age": 48,
                "is_cfo": 1,
            },
            {"name": "", "action": "appointed"},
            "junk",
        ],
    }
    cp._apply_8k_delta_to_incoming(incoming, existing, delta)
    assert incoming == {
        "key_facts": {"auditor": "PwC"},
        "leadership": {
            "as_of": "2024-03-01",
            "executives": [
                {"name": "Tim Cook", "is_ceo": True},
                {
                    "name": "New Cfo",
                    "age": 48,
                    "title": "CFO",
                    "is_ceo": False,
                    "is_cfo": True,
                },
            ],
        },
    }


@pytest.mark.parametrize("delta", [None, {}, {"leadership_changes": []}])
def test_8k_delta_without_changes_leaves_leadership(delta):
    incoming = {"leadership": {"as_of": "x", "executives": []}}
    cp._apply_8k_delta_to_incoming(incoming, None, delta)
    assert incoming == {"leadership": {"as_of": "x", "executives": []}}


@pytest.mark.parametrize(
    "fn,raw,out",
    [
        ("_format_fy_end", "0930", "September 30"),
        ("_format_fy_end", "1331", "1331"),  # month 13: left as given
        ("_format_fy_end", None, ""),
        ("_format_ein", "123456789", "12-3456789"),
        ("_format_ein", " 12-34 ", "12-34"),  # not 9 digits: left as given
        ("_is_meaningful", 0, True),  # any other value counts, even 0
        ("_is_meaningful", "  ", False),
        ("_is_meaningful", [], False),
    ],
)
def test_profile_field_formatting(fn, raw, out):
    assert getattr(cp, fn)(raw) == out
