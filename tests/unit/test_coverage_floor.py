"""Coverage floor: package grouping and raising (tests/support/coverage_floor.py)."""

import pytest

from tests.support.coverage_floor import _package_of, check, raised_floor, summarize


@pytest.mark.parametrize(
    ("rel", "package"),
    [
        ("src/gotham/__init__.py", "gotham"),
        ("src/gotham/domain/__init__.py", "gotham/domain"),
        ("src/gotham/domain/forms.py", "gotham/domain"),
        ("src/gotham/domain/periods/fiscal.py", "gotham/domain/periods"),
        (
            "src/gotham/application/filings/steps/persist.py",
            "gotham/application/filings",
        ),
        ("filings_agent/nodes/persist.py", "filings_agent/nodes"),
        (
            "normalization/src/data_normalization_service/services/x.py",
            "normalization/data_normalization_service/services",
        ),
        ("gotham.interface.cli.sec_scraper.py", "(root scripts)"),
        ("shared/guidance.py", "shared"),
    ],
)
def test_package_of(rel, package):
    assert _package_of(rel) == package


def _file(percent, statements=10):
    return {
        "percent": percent,
        "statements": statements,
        "covered": round(percent * statements / 100),
    }


def test_raised_floor_only_raises_and_records_deletions(tmp_path):
    for f in ("a.py", "b.py", "unmeasured.py"):
        (tmp_path / f).write_text("x = 1\n")
    floor = {
        "total": 50.0,
        "files": {
            "a.py": 60.0,
            "b.py": 70.0,
            "unmeasured.py": 40.0,
            "deleted.py": 90.0,
        },
    }
    m = {
        "total": 49.0,
        "files": {"a.py": _file(65.0), "b.py": _file(68.0), "new.py": _file(30.0)},
    }
    assert raised_floor(m, floor, root=tmp_path) == {
        "total": 50.0,
        "files": {"a.py": 65.0, "b.py": 70.0, "new.py": 30.0, "unmeasured.py": 40.0},
    }


def test_raised_floor_gives_empty_files_no_floor(tmp_path):
    m = {"total": 50.0, "files": {"src/gotham/domain/__init__.py": _file(100.0, 0)}}
    assert raised_floor(m, {"total": 50.0, "files": {}}, root=tmp_path)["files"] == {}


def test_check_passes_at_the_floor_and_fails_below_it(tmp_path):
    (tmp_path / "a.py").write_text("")
    floor = {"total": 50.0, "files": {"a.py": 60.0}}
    assert (
        check({"total": 50.0, "files": {"a.py": _file(60.0)}}, floor, root=tmp_path)
        == []
    )
    assert check(
        {"total": 49.0, "files": {"a.py": _file(59.0)}}, floor, root=tmp_path
    ) == [
        "TOTAL 49.0% < floor 50.0%",
        "a.py: 59.0% < floor 60.0%",
    ]


def test_check_fails_when_a_floored_file_is_gone(tmp_path):
    errs = check(
        {"total": 50.0, "files": {}},
        {"total": 50.0, "files": {"gone.py": 10.0}},
        root=tmp_path,
    )
    assert len(errs) == 1 and errs[0].startswith("gone.py: file is gone")


def test_summarize_aggregates_packages_and_total():
    m = summarize({"shared/a.py": _file(50.0, 10), "shared/b.py": _file(100.0, 30)})
    assert m["total"] == 87.5
    assert m["packages"]["shared"] == {"covered": 35, "statements": 40, "percent": 87.5}
