"""Company profile parsers that had no direct test (EVAL-2, D-110).

The SEC companyfacts DEI lookup (shares outstanding, public float) and the
HTML-to-text cleaner, both used by ``refresh_company_profile``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gotham.application.company_profile import agent as cp


class _Resp:
    def __init__(self, status: int, payload: dict):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


def _facts(shares=None, floats=None):
    dei: dict = {}
    if shares is not None:
        dei["EntityCommonStockSharesOutstanding"] = {"units": {"shares": shares}}
    if floats is not None:
        dei["EntityPublicFloat"] = {"units": {"USD": floats}}
    return {"facts": {"dei": dei}}


@pytest.fixture
def http():
    """A fake ``HttpGateway`` (F2, D-137): records the URLs it is asked for."""
    calls: list[str] = []
    gateway = SimpleNamespace(calls=calls, resp=None)

    def get(url, headers=None, timeout=None, **_):
        calls.append(url)
        if isinstance(gateway.resp, Exception):
            raise gateway.resp
        return gateway.resp

    gateway.get = get

    def install(resp):
        gateway.resp = resp
        return calls

    install.gateway = gateway
    return install


def test_latest_shares_and_float_are_picked_by_period_then_filing(http):
    calls = http(
        _Resp(
            200,
            _facts(
                shares=[
                    {
                        "val": 100,
                        "end": "2025-01-20",
                        "filed": "2025-02-01",
                        "form": "10-Q",
                        "accn": "a1",
                    },
                    {
                        "val": 120,
                        "end": "2025-07-20",
                        "filed": "2025-08-01",
                        "form": "10-Q",
                        "accn": "a2",
                    },
                    {
                        "val": 110,
                        "end": "2025-04-20",
                        "filed": "2025-05-01",
                        "form": "10-Q",
                        "accn": "a3",
                    },
                ],
                floats=[
                    {
                        "val": 5.5e9,
                        "end": "2024-06-30",
                        "filed": "2024-11-01",
                        "form": "10-K",
                    },
                    {"val": 6.0e9, "end": "2025-06-30", "filed": "2025-11-01"},
                ],
            ),
        )
    )
    out = cp.extract_latest_dei_from_companyfacts(
        "320193", http=http.gateway, user_agent="test agent"
    )
    assert calls == ["https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json"]
    assert out == {
        "shares_outstanding": 120,
        "shares_as_of": "2025-07-20",
        "shares_citation": "10-Q cover",
        "shares_accession": "a2",
        "public_float_usd": 6.0e9,
        "public_float_as_of": "2025-06-30",
        "public_float_citation": "10-K cover",
    }


@pytest.mark.parametrize(
    "resp",
    [
        _Resp(404, {}),
        _Resp(200, {"facts": {}}),
        _Resp(
            200, _facts(shares=[{"end": "2025-01-01"}], floats=[{"end": "2025-01-01"}])
        ),
        ConnectionError("down"),
    ],
)
def test_missing_or_failed_lookups_give_an_empty_result(http, resp):
    http(resp)
    assert cp.extract_latest_dei_from_companyfacts("1", http=http.gateway) == {}


def test_html_to_clean_text_drops_hidden_parts_and_blank_lines():
    html = (
        "<html><head><style>p{}</style><script>x()</script></head><body>"
        "<ix:header>hidden facts</ix:header><p>Apple&nbsp;&nbsp;Inc.</p>"
        "<noscript>no</noscript><p>   </p><div>Cupertino,\n   California</div>"
        "</body></html>"
    )
    assert cp._html_to_clean_text(html) == "Apple Inc.\nCupertino,\nCalifornia"
