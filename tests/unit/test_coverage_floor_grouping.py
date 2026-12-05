"""Coverage floor: package grouping and raising (tests/support/coverage_floor.py)."""

import pytest

from tests.support.coverage_floor import _package_of, raised_floor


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
        ("sec_scraper_cli.py", "(root scripts)"),
        ("shared/guidance.py", "shared"),
    ],
)
def test_package_of(rel, package):
    assert _package_of(rel) == package


def _pkg(percent, statements=10):
    return {"percent": percent, "statements": statements, "covered": 0}


def test_raised_floor_only_raises_and_keeps_unmeasured_floors():
    floor = {"total": 50.0, "packages": {"a": 60.0, "b": 70.0, "gone": 40.0}}
    m = {"total": 49.0, "packages": {"a": _pkg(65.0), "b": _pkg(68.0)}}
    assert raised_floor(m, floor) == {
        "total": 50.0,
        "packages": {"a": 65.0, "b": 70.0, "gone": 40.0},
    }


def test_raised_floor_skips_new_empty_packages_but_keeps_recorded_ones():
    floor = {"total": 50.0, "packages": {"old_empty": 100.0}}
    m = {
        "total": 50.0,
        "packages": {"gotham/domain": _pkg(100.0, 0), "old_empty": _pkg(100.0, 0)},
    }
    assert raised_floor(m, floor)["packages"] == {"old_empty": 100.0}
