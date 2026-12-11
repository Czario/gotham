"""The latest filing names a merged row; older names become aliases (D-213)."""

from gotham.domain.concepts.primary_name import is_newer, merge_names, period_end

OLD = {"concept": "x:CloudRevenue", "label": "Cloud Revenue", "aliases": ["x:Cloud"]}
NEW = {"concept": "x:IntelligentCloudRevenue", "label": "Intelligent Cloud Revenue"}


def test_the_newest_name_and_label_are_kept_and_older_names_become_aliases():
    named = merge_names(NEW, OLD)
    assert named.concept == "x:IntelligentCloudRevenue"
    assert named.label == "Intelligent Cloud Revenue"
    assert named.aliases == ["x:Cloud", "x:CloudRevenue"]  # names only, no labels


def test_an_older_filing_never_takes_the_row_back():
    named = merge_names({**NEW, "aliases": ["x:CloudRevenue"]}, OLD)
    assert named.concept == "x:IntelligentCloudRevenue"
    assert named.aliases == ["x:CloudRevenue", "x:Cloud"]


def test_the_row_name_is_never_its_own_alias_and_nothing_repeats():
    named = merge_names(
        {**NEW, "aliases": ["x:IntelligentCloudRevenue", "x:CloudRevenue"]},
        {**OLD, "aliases": ["x:CloudRevenue"]},
    )
    assert named.aliases == ["x:CloudRevenue"]


def test_period_ends_decide_which_filing_is_newer():
    assert period_end("2022-01-01 00:00:00 to 2023-01-01 00:00:00") == "2022-12-31"
    assert period_end("2022-12-31 00:00:00") == "2022-12-30"
    assert period_end("2024-12-31") == "2024-12-31"
    assert period_end(None) is None
    assert is_newer("2023-12-31", "2022-12-31")
    assert not is_newer("2022-12-31", "2022-12-31")  # same period: stored name stays
    assert not is_newer("2021-12-31", "2022-12-31")
    assert is_newer(None, "2022-12-31")  # unknown: written as before
