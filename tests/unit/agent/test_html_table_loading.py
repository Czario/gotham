"""Direct tests for the filings HTML-table helpers (reading cached filings
and the BeautifulSoup fallback indexer)."""

from __future__ import annotations

from gotham.application.filings.tools import html_table as ht

_HTML = """<html><body>
<p>CONSOLIDATED STATEMENTS OF OPERATIONS</p>
<table><caption>Income  statement</caption>
<tr><th>Item</th><th>2024</th></tr>
<tr><td>Revenue</td><td>$</td><td>1,300</td></tr>
<tr><td>Cost&nbsp;of sales</td><td>(700)</td></tr>
<tr><td>Net income</td><td>600</td></tr>
</table>
<div hidden><table><tr><td>a</td></tr><tr><td>b</td></tr><tr><td>c</td></tr></table></div>
<table><tr><td>too</td></tr><tr><td>short</td></tr></table>
</body></html>"""


def test_load_filing_html_prefers_memory_then_the_local_cache(tmp_path, monkeypatch):
    acc = "0000320193-24-000123"
    assert ht.load_filing_html(html_text="<p>x</p>", accession_number=acc) == "<p>x</p>"
    assert ht.load_filing_html(accession_number=None) is None
    assert ht.load_filing_html(accession_number=acc, html_dir=str(tmp_path)) is None
    folder = tmp_path / "AAPL"
    folder.mkdir()
    (folder / f"{acc}.htm").write_text(_HTML)
    got = ht.load_filing_html(
        accession_number=acc, ticker="aapl", html_dir=str(tmp_path)
    )
    assert got is not None and "Net income" in got


def test_load_filing_html_swallows_lookup_errors(monkeypatch):
    from gotham.infrastructure.documents import mda

    def boom(*_a, **_k):
        raise OSError("disk gone")

    monkeypatch.setattr(mda, "resolve_html_dir", boom)
    assert ht.load_filing_html(accession_number="0000320193-24-000123") is None


def test_index_falls_back_to_beautifulsoup(monkeypatch):
    from gotham.infrastructure.verification import sec_html_gate

    def no_browser(_html):
        raise RuntimeError("no chromium")

    monkeypatch.setattr(sec_html_gate, "render_filing_dom_snapshot", no_browser)
    tables, lines = ht._index_html_tables(_HTML)
    assert len(tables) == 1  # hidden and short tables dropped
    table = tables[0]
    assert table["rows"][1] == ["Revenue", "1,300"]  # "$" cells dropped
    assert table["rows"][2] == ["Cost of sales", "(700)"]
    assert "Income statement" in table.get("title", "")
    assert any("Net income" in line for line in lines)


def test_format_table_row_marks_hierarchy_cues():
    tbl = {
        "rows": [["Item", "2024"], ["Revenue", "1"], ["Total", "2"], ["Net", "3"]],
        "row_styles": [
            {"bold": True},
            {"indent_level": 2},
            {"bold": True, "top_rule": True},
            {"double_bottom": True},
        ],
    }
    assert ht._format_table_row(tbl, 0) == "[0] Item | 2024"
    assert ht._format_table_row(tbl, 1) == "[1] {indent=2} Revenue | 1"
    assert ht._format_table_row(tbl, 2) == "[2] {bold,subtotal-line} Total | 2"
    assert ht._format_table_row(tbl, 3) == "[3] {total-double-line} Net | 3"
    assert ht._format_table_row(tbl, 9) == "[9] "
