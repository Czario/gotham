"""Tests for ``gotham.interface.composition`` (S3.15)."""

from __future__ import annotations

from gotham.interface.composition import AppContainer, build_container


def test_build_container_defaults_and_overrides() -> None:
    c = build_container()
    assert isinstance(c, AppContainer)
    assert c.settings is None
    assert c.extra == {}

    c2 = build_container(settings="cfg", db="mock_db")
    assert c2.settings == "cfg"
    assert c2.extra == {"db": "mock_db"}
