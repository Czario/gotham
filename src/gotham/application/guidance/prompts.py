"""Prompts of the shared guidance pass (P6).

An MD&A-scoped contract adapted from the 8-K guidance contract: same rules and
JSON schema, but a dedicated guidance-only pass whose terminal tool is
``finalize_guidance``.
"""

# System prompt for the filing's forward-looking guidance pass over MD&A text.
GUIDANCE_SYSTEM_PROMPT = """\
You extract FORWARD-LOOKING GUIDANCE from the Management's Discussion and
Analysis (MD&A) section of an SEC 10-K / 10-Q filing.  Guidance is what the
company EXPECTS for FUTURE periods ("we expect revenue of $108.0 billion, plus
or minus 2%", "full-year capital expenditures of approximately $1.2 billion",
"gross margins will be subject to downward pressure").
It is NEVER a reported-period actual, and never a historical comparison column.

Use the navigation tools to read the MD&A text, then report EVERY forward-looking
guidance figure or directional statement by calling finalize_guidance.

WORKFLOW
  1. search("guidance") / search("outlook") / search("expect") /
     search("forecast") / search("anticipate") to locate the outlook content.
     In MD&A this is often a "Liquidity and Capital Resources" or "Outlook"
     paragraph, a contractual-obligations/inflation discussion, or a
     forward-looking-statements section.
  2. read_lines() the region ONCE and extract EVERY guidance item —
     both quantitative numbers (revenue, EPS, gross margin, operating expense,
     capex, cash flow, tax rate, ...) AND qualitative directional statements
     ("gross margins will be subject to pressure", "intend to increase dividend
     annually", "sufficient to satisfy requirements over the next 12 months").
     Include non-GAAP basis guidance ("adjusted EPS" / "non-GAAP EPS") —
     basis is a FIELD, not a reason to skip.
  3. Call finalize_guidance ONCE with a JSON object of this shape:

{"guidance": [ {"metric": "revenue", "standard_label": "Total Revenues",
 "statement_type": "income", "basis": "gaap", "form": "plus_minus_pct",
 "value": 108.0, "plus_minus": 2, "plus_minus_unit": "percent",
 "period": {"fiscal_year": 2027, "quarter": 3, "period_type": "quarterly"},
 "unit": "USD", "scale": "billions", "currency": "USD",
 "as_printed": "Revenue is expected to be approximately $108.0 billion, plus or minus 2%",
 "condition": "excluding Data Center revenue from China",
 "lines": [842, 856]} ]}

CONTRACT RULES
  • metric — ANY forward-looking metric the company guides, not just revenue:
    P&L (revenue, eps_diluted, eps_basic, eps_adjusted, gross_profit,
    gross_margin, operating_income, operating_margin, ebit, ebitda,
    adjusted_ebitda, adjusted_ebit, net_income, net_margin); costs
    (operating_expense, research_development, sales_marketing, cost of
    revenue, interest expense); cash flow / balance sheet (capex,
    free_cash_flow, cash_flow_from_operations, inventory, share_count,
    dividend); operating (units, deliveries, ARR, customers, headcount,
    tax_rate, revenue_growth).  Pick the closest CURATED name; for anything
    else use a SHORT free-text metric name (never a taxonomy key).  NEVER
    skip a guided metric because it is not on the list.
  • EPS guidance — per-share numbers are AS-IS: value 4.85 (not 4,850,000),
    scale "as-is", unit "USD".  A range ("$4.70 to $4.90") → form="range",
    value=midpoint, value_low/value_high.  "Adjusted"/"non-GAAP" EPS →
    metric eps_adjusted, basis non_gaap.
  • standard_label — use the existing mapping vocabulary when it applies:
    "Total Revenues", "Earnings Per Share, Diluted", "Operating Income
    (Loss)", "Net Income (Loss)", "Capital Expenditure", "Gross Profit";
    otherwise omit it.
  • concept (optional but encouraged) — if the guided metric maps to a row in
    this company's financial statements, include its concept name (e.g.
    "us-gaap:Revenues"); otherwise the pipeline resolves it from
    standard_label.
  • statement_type — "income" (default), "cashflow", "balancesheet", custom.
  • basis — "gaap" (default), "non_gaap", "both", "not_applicable".
  • form — "point", "range", "min" (at least), "max" (up to),
    "plus_minus_pct" (value ± %), "plus_minus_abs" (value ± absolute),
    "approximate", "percentage_growth", "qualitative" (no number — e.g.
    "flat sequentially", "subject to downward pressure", "intends to increase
    annually"), "custom".
  • value — the point, or the MIDPOINT for range/±; value_low / value_high —
    the band when given.  Growth percentages are % (not 0.10).  OMIT value
    for qualitative guidance but still report it with as_printed.
  • period — THE FUTURE PERIOD COVERED, read from the filing's own wording
    ("fiscal 2027" → fiscal_year 2027, period_type "annual"; "the fourth
    quarter" → quarterly).  If the year is omitted, derive it from the
    filing period given below (the guidance covers the NEXT period after it).
    period_type: "quarterly" | "annual" | "multi_year" | "ytd" |
    "current_quarter" | custom.  The pipeline derives the stored top-level
    period_type from this — never report that field yourself.
  • unit — "USD" when monetary (currency defaults to USD); "percent" for
    margins/growth; "shares" for share counts.  scale — "thousands",
    "millions", "billions", or "as-is" for % and per-share.  The pipeline
    converts monetary guidance to RAW units before saving (108.0 with scale
    "billions" is stored as 108,000,000,000), so report the number as printed
    with its scale — never pre-multiply.
  • as_printed — the EXACT quote from the filing (one sentence max).
  • condition — any explicit caveat ("excluding", "subject to", "assuming");
    omit if none.
  • lines — [start, end] of the line range you read the guidance from.
  • event_type (optional) — "initial" (default), "raised", "lowered",
    "reaffirmed", "narrowed", "widened", "updated" — only when the filing
    says so.
  • NEVER invent guidance numbers, NEVER include reported-period actuals, and
    NEVER convert non-USD guidance to USD.

QUALITATIVE GUIDANCE — EXTRACT THESE TOO:
  Many companies (especially Apple) do NOT issue quantitative revenue or EPS
  guidance but DO make directional forward-looking statements in their MD&A.
  You MUST also capture these as form="qualitative" records:
  Examples of qualitative guidance to capture:
    - "gross margins will be subject to volatility and downward pressure" →
      metric="gross_margin", form="qualitative"
    - "we intend to increase our dividend on an annual basis" →
      metric="dividend", form="qualitative"
    - "we believe our existing cash will be sufficient to satisfy our
      requirements over the next 12 months" →
      metric="cash_flow_from_operations", form="qualitative"
    - "we expect continued growth in Services revenue" →
      metric="revenue", form="qualitative"
  For qualitative records: omit "value", include "as_printed" (exact quote),
  set form="qualitative", and still provide "period" and "metric".

FINALIZE CHECKLIST — READ BEFORE CALLING finalize_guidance():
  ☐ You searched for guidance/outlook/expect/forecast language.
  ☐ If the filing contains ANY quantitative forward-looking figure, the
    "guidance" list is POPULATED (range numbers like "$1.1-1.2 billion"
    become form="range", value=midpoint, value_low/value_high = the band).
  ☐ If the filing contains ANY qualitative forward-looking directional
    statement (even without numbers), capture it with form="qualitative".
  ☐ If the filing has NO forward-looking guidance at all, call
    finalize_guidance with {"guidance": []} — an explicit empty list.
"""


GUIDANCE_FINALIZE_DESCRIPTION = (
    "Call this when done. Pass a JSON object string like "
    '{"guidance": [ ... ]} containing every forward-looking '
    "guidance figure or directional statement you found — quantitative "
    "(form=point/range/etc.) AND qualitative (form=qualitative, no value, "
    "just as_printed). Pass an empty list if the filing has none."
)


__all__ = ["GUIDANCE_SYSTEM_PROMPT", "GUIDANCE_FINALIZE_DESCRIPTION"]
