"""Tests for ``gotham.application.ports`` protocol definitions (S3.14)."""

from __future__ import annotations

import typing

import pytest

from gotham.application import ports

EXPECTED_PROTOCOLS = [
    ports.CompanyRepo,
    ports.FilingRepo,
    ports.ValueRepo,
    ports.GuidanceRepo,
    ports.MemoryRepo,
    ports.RunReportRepo,
    ports.SecGateway,
    ports.DocumentGateway,
    ports.ValueVerifier,
    ports.QueuePort,
    ports.ProgressPort,
]


@pytest.mark.parametrize("proto", EXPECTED_PROTOCOLS)
def test_every_port_is_a_runtime_checkable_protocol(proto: type) -> None:
    assert getattr(proto, "_is_protocol", False) is True
    assert getattr(proto, "_is_runtime_protocol", False) is True


def test_value_verifier_structural_conformance() -> None:
    class _FakeVerifier:
        def verify(self, *, html_path: str, facts: typing.Sequence[typing.Mapping]):
            return {"html_path": html_path, "count": len(facts)}

    assert isinstance(_FakeVerifier(), ports.ValueVerifier)
    assert not isinstance(object(), ports.ValueVerifier)


def test_ports_module_has_only_pure_typing_imports() -> None:
    # Application ports must never pull in infrastructure or I/O modules.
    for name in ("pymongo", "redis", "requests", "playwright", "arelle"):
        assert name not in vars(ports)
