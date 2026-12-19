# Gotham — SEC EDGAR Financial & Guidance Pipeline

## Setup
```bash
cp env.example .env
uv sync
uv run playwright install --only-shell chromium
```

docker exec admin_backend-redis-1 redis-cli --scan --pattern 'sec:*'

docker exec admin_backend-redis-1 redis-cli del sec:filings:10kq sec:filings:8k sec:filings:dlq:10kq
---

## SEC HTML sign verification

Filings are stored compressed only, as `<ticker>/<accession>.html.gz` under
`SEC_HTML_DOWNLOAD_PATH` (default `~/sec_html_filings`). A stored filing is never
downloaded again; an old `.htm` is compressed and then removed. The 8-K/6-K
earnings path stores each SEC document it reads the same way, as
`<ticker>/<accession>__<document>.html.gz` (for example the EX-99.1 press release).
The verifier renders the cached filing HTML in a headless browser.

New XBRL filing statement values require a matching visible inline-XBRL fact
in the SEC HTML, including its target period and dimensions. Values without matching
evidence are withheld; this includes derived Q4 and deaccumulated quarterly
values and companyfacts gap fills from XBRL processing. The earnings
text extractor, including 8-K, 6-K, and PDF sources, retains its existing
sign handling and does not use this verification gate.
The verifier uses headless Chromium to check visibility. SEC.gov's Akamai CDN
edge-injected tail `<script>` wrapper before `</body></html>` is stripped at
download and verification time rather than executed. For pages with legitimate
external SEC scripts, the verifier requires Chromium's sandbox, fetches declared
SEC-hosted scripts and images without redirects or browser cookies, and blocks
all other requests (including `POST`s). Inline scripts, event handlers, external
stylesheets, generated CSS content, missing assets, and blocked script requests
are rejected. The Docker worker runs as non-root user `gotham` with
`PLAYWRIGHT_BROWSERS_PATH=/ms-playwright`, `init: true`, `shm_size: "1gb"`, and
`docker/chrome-seccomp.json` so Chromium's OS sandbox (`chromium_sandbox=True`)
is supported inside the container.
Static (unscripted) pages also require the sandbox by default: with
`REQUIRE_CHROMIUM_SANDBOX=1` (the default) the CLI and workers stop at startup
if it cannot start, instead of rendering without it; `REQUIRE_CHROMIUM_SANDBOX=0`
allows the unsandboxed fallback (for example on a host run as root).
Other browser rendering edge cases may remain; this is not a guarantee of
matching every public display.
Existing records are not backfilled or verified.

---

## Commands (`--form` is required)

```bash
# US XBRL (10-K / 10-Q)
uv run main --companies MSFT --form 10k-10q
uv run main --file data/reference/stocks_download.txt --form 10k-10q --year 2020 --end-year 2026
uv run main --companies MSFT --form 10-K --fiscal-year 2025
uv run main --companies MSFT --form 10-Q --fiscal-year 2026 --quarter Q2 -s income

# US Combined (8-K first, then 10-K/10-Q; retains 8-K-only values & guidance)
uv run main --companies MSFT --form 8k-10k-10q --year 2024

# Foreign (20-F first, then 6-K)
uv run main --companies ASML --form 20-F --year 2024
uv run main --companies ASML --form 20f-6k --year 2024

# Earnings only (8-K / 6-K / IR PDF URL / local PDF)
uv run main --companies MSFT --form 8-K --year 2024
uv run main --companies ASML --form 6-K --latest
uv run main --companies MSFT --form 8-K --url https://example.com/release.pdf
uv run main --companies MSFT --form 8-K --pdf /path/to/earnings_release.pdf --upsert
uv run main --companies ASML --form 6-K --accession 0001628280-26-048235

# Latest only (works with any form)
uv run main --companies MSFT --form 10k-10q --latest
uv run main --companies MSFT --form 8-K --latest

# Upsert vs Hard Replace
uv run main --companies MSFT --form 10-Q --fiscal-year 2026 --quarter Q2 --upsert
uv run main --companies MSFT --form 10-Q --fiscal-year 2026 --quarter Q2 --replace

# Guidance only (no financial statement writes)
uv run main --companies MSFT --form 8k-10k-10q --guidence-only --year 2024
uv run main --companies ASML --form 20f-6k --guidence-only --year 2024

# Utilities
uv run main --companies MSFT --profile-only --upsert
uv run main --companies MSFT --fix-hierarchy            # dry run: prints the proposed changes
uv run main --companies MSFT --fix-hierarchy --apply    # validated, backed up, then written
uv run main --companies MSFT --fill-revised  # backfill ONLY revised values for already-inserted companies
uv run load-statement --company AAPL --fiscal-year 2024 --quarter Q1 -s income --upsert
```

---

## Workers (Docker & Local)

```bash
docker compose up -d --build                  # build and start single worker container (10kq + 8k)
docker compose restart worker                 # restart after code edits
docker compose logs -f worker

uv run sec-scraper-worker                     # local 10-K/10-Q/20-F worker
uv run earnings-8k-worker                     # local 8-K/6-K/IR PDF worker
```

---

## Flags

| Flag | Description |
| --- | --- |
| `--companies CIK/TICKER [...]` | One or more tickers or CIKs |
| `--file FILE` | Plain-text file with tickers/CIKs |
| `--url URL`, `--filing-url URL` | Direct URL (`8-K`/`6-K`: HTML or PDF URL; `10-K`/`10-Q`/`20-F`: SEC EDGAR URL) |
| `--pdf PATH`, `--pdf-path PATH` | Extract from a local PDF file on disk (`8-K`/`6-K` only) |
| `--form FORM`, `--from FORM` | **Required.** `10-K`, `10-Q`, `10k-10q`, `20-F`, `8-K`, `6-K`, `8k-10k-10q`, `20f-6k` |
| `--year YEAR` | Start year (default: `2010`) |
| `--end-year YEAR` | End year (inclusive) |
| `--fiscal-year YEAR` | Specific fiscal year |
| `--fiscal-quarter Q`, `--quarter`, `-q` | Specific quarter (`Q1`–`Q4` or `1`–`4`; requires `--fiscal-year`) |
| `--statement TYPE`, `-s` | Statement filter: `income`/`is`, `balance_sheet`/`bs`, `cash_flow`/`cf` |
| `--latest` | Process only the newest filing for each company |
| `--upsert` | Non-destructive re-run: updates differing values, fills gaps, keeps extra rows (default skips stored filings) |
| `--replace` | Hard replace after all incoming values pass SEC-cell verification |
| `--guidence-only`, `--guidance-only` | Extract & save guidance only (skips financial statements & company stage) |
| `--profile-only` | Create/update `company_profiles` from SEC submissions, DEI shares, and latest `10-K`/`20-F` |
| `--no-new-concept` | Keep stored hierarchy untouched (map to existing concepts only) |
| `--fill-revised` | Backfill revised values **only** for already-inserted companies (updates existing rows that were revised in later comparative/amended filings; leaves unchanged rows & hierarchies untouched). A normal load runs this pass after each company, except with `--latest`, `--fiscal-year`, `--quarter`, `--dry-run` or `--guidance-only` |
| `--fill-aliases` | Record the concept names every stored filing used, for already-inserted companies: scans SEC filings chronologically, adds each older name to the matching row's `aliases` and makes the newest filing's name the row's own. Labels, values and rows are untouched. Reads the statements only (no filing HTML, no sign check) |
| `--no-revised` | Disable revision tracking, including the pass after each load (enabled by default) |
| `--no-dimensions` | Skip dimensional (segment/product/geography) extraction |
| `--no-reconciliation` | Skip SEC `companyfacts` reconciliation (companyfacts gap fills are not inserted yet) |
| `--fix-hierarchy`, `--fix-hi` | Propose a fixed stored hierarchy and print the changes (dry run); nothing is written |
| `--apply` | With `--fix-hierarchy`: validate, back up to `hierarchy_fix_backups`, then write (merges can move or delete values) |
| `--accession ACC [...]` | Pin exact accession number(s) for `8-K`/`6-K` |
| `--quarterly-only` | Skip annual filings for `8-K`/`6-K` |
| `--dry-run` | Preview `8-K`/`6-K` candidates / test connectivity without LLM calls or writes |
| `--no-download-html-filings` | Skip downloading filing HTML files |
| `--only-download-files` | Download HTML filings only (no extraction or DB writes) |
| `--verbose` / `--debug` | Detailed INFO / DEBUG logs |
