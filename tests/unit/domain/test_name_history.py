"""A row's name history: which tag was reported for which periods and by which filing (D-232)."""

from gotham.domain.concepts.name_history import merge_histories, record_name


def _hist(*sightings):
    history = None
    for concept, period, accession in sightings:
        history = record_name(
            history, concept=concept, period=period, accession=accession
        )
    return history


def test_one_entry_per_name_with_its_first_and_last_period_and_filing():
    history = _hist(
        ("x:Revenue", "2015-12-31", "a-15"),
        ("x:Revenue", "2017-12-31", "a-17"),
        ("x:Revenue", "2016-12-31", "a-16"),
        ("x:NetSales", "2018-12-31", "a-18"),
    )
    revenue, sales = history
    assert (revenue["first_period"], revenue["first_accession"]) == (
        "2015-12-31",
        "a-15",
    )
    assert (revenue["last_period"], revenue["last_accession"]) == ("2017-12-31", "a-17")
    assert (sales["first_period"], sales["last_accession"]) == ("2018-12-31", "a-18")


def test_a_later_filing_repeating_a_period_does_not_replace_the_original_filing():
    history = _hist(("x:R", "2015-12-31", "orig"), ("x:R", "2015-12-31", "later"))
    (entry,) = history
    assert entry["first_accession"] == entry["last_accession"] == "orig"


def test_an_older_period_seen_later_extends_the_start():
    (entry,) = _hist(("x:R", "2016-12-31", "a-16"), ("x:R", "2014-12-31", "a-17"))
    assert (entry["first_period"], entry["first_accession"]) == ("2014-12-31", "a-17")


def test_recording_the_same_sighting_again_changes_nothing():
    once = _hist(("x:R", "2016-12-31", "a"))
    assert record_name(once, concept="x:R", period="2016-12-31", accession="a") == once


def test_two_histories_merge_by_name_and_widen_the_periods():
    a = _hist(("x:R", "2015-12-31", "a-15"), ("x:Old", "2013-12-31", "a-13"))
    b = _hist(("x:R", "2019-12-31", "a-19"))
    merged = merge_histories(a, b)
    assert [e["concept"] for e in merged] == ["x:Old", "x:R"]
    assert merged[1]["first_period"] == "2015-12-31"
    assert merged[1]["last_period"] == "2019-12-31"


def test_a_dated_filing_replaces_a_seed_source_and_unknown_dates_sort_first():
    seeded = record_name(None, concept="x:R", source="seed")
    both = record_name(seeded, concept="x:R", period="2016-12-31", accession="a")
    assert both[0]["source"] == "filing" and both[0]["first_period"] == "2016-12-31"
    mixed = merge_histories(
        record_name(None, concept="x:New", period="2020-12-31"),
        record_name(None, concept="x:Unknown", source="seed"),
    )
    assert mixed[0]["concept"] == "x:Unknown"
