# Bug Fixes & Model Updates Log

**Last Updated:** 2026-11-29  
**Tests:** 288 unit tests passing (`python -m unittest discover -s tests -q`)

---

## Update 6 — Round 2 Full-Codebase Double-Check & Hardening (22 Objective Fix Groups + Independent Catches)

### What Was Wrong
A second-pass line-by-line audit of all 57 code files—cross-checked directly against the installed `yfinance` (`1.8.0`), `fpdf2`, and `python-markdown` runtimes—uncovered 22 objective bug groups plus additional independent catches (including one Update 5 regression on non-December SEC XBRL balance sheets):
1. **Live Yahoo Consensus, SEC XBRL & Caching (`consensus.py`, `sec_facts.py`, `market_api.py`, `aggregator.py`, `sec_api.py`, `cache.py`, `peer_analysis.py`, `finnhub_bond.py`, `street.py`):**
   - Live `yfinance` returns `revenue_estimate` and `earnings_estimate` with horizons (`+1y`, `0y`) as **index rows** and metrics (`growth`, `avg`) as **columns**; `consensus.py` queried them transposed, returning blank forward estimates on live tickers.
   - **Update 5 SEC XBRL regression & date/debt bugs:** SEC XBRL tags balance-sheet instants with **calendar** quarters (`CY####Q1I`–`Q4I`), so banning `Q1`–`Q3` dropped annual 10-K balance sheets for non-December fiscal-year companies (Apple, Microsoft, Costco, Walmart, Nvidia, Oracle, Disney). SEC fallbacks also stamped every annual statement as `YYYY-12-31` (breaking TTM freshness checks) and added `LongTermDebtCurrent` on top of inclusive `LongTermDebt` (double-counting current maturities under ASC 470).
   - `market_api.py` read `fast_info` attributes outside `try/except` (`KeyError` wiped out already-fetched `.info` and statements) and omitted `pretty=True` on statement getter fallbacks; `aggregator.py`/`market_api.py` uppercased raw input before `resolve_listed_symbol` (breaking `"Nike"`, `"Ford"`, `"Delta"` on cold caches); `sec_api.py` missed dot-separated US share classes (`BRK.B` → `BRK-B`) and sliced 10-K headings via `.upper()` offsets (drifting on Unicode ligatures like `ﬁ` → `FI`); `cache.py` crashed on `pandas.NA`/`numpy.ndarray`, left serialization outside `try/except`, treated `ttl_seconds <= 0` as valid when `age == 0`, leaked handles on init failure, and parsed non-ISO date-prefixed keys; `peer_analysis.py` allowed duplicate peers to skew medians; `finnhub_bond.py` fetched up to 7 TRACE tick calls before discarding matured bonds; and `street.py` skipped `trailingEps == 0.0` via truthiness and could print `"(0 analysts)"`.
2. **Valuation Math, Credit Ratings & Scenarios (`debt_analysis.py`, `operating_cycle.py`, `operating_scenarios.py`, `valuation_mix.py`, `valuation.py`, `quant.py`, `post_quant_reviewer.py`, `assumption_menus.py`, `share_dilution.py`, `qual_to_quant.py`):**
   - Loss-making indebted firms (`EBIT ≤ 0`) with `$0`/missing cash interest received `ICR = 999.0` → **`AAA`** instead of **`D`** (`15%` spread); closely spaced TRACE bond maturities (`< 0.5 yr` span) could blow up linear 10-year extrapolation; and `re.IGNORECASE` in `refresh_damodaran_spreads` matched English `"a"` as rating `"A"`.
   - Down-revenue years inverted `delta_nwc / abs(delta_revenue)` into `"releasing"` (spuriously unlocking `"light"` `1.25×` STC), and `measure_operating_cycle` did not skip empty/`NaN` stub years or align period dates.
   - `operating_scenarios.py` assumed higher growth always raises value, causing `Bear > Base > Bull` inversions on low-ROIC (`ROIC < WACC`) or loss-making ramps.
   - `valuation_mix.py` fell back to target `market_info` when peer metadata was missing (counting unknown peers as same-industry) and crashed on plain-string `mix_view`.
   - Exact 100 bps spreads (`0.045 - 0.035 = 0.009999999999999995`) failed IEEE-754 `< 0.01` checks and negative WACC was accepted (`valuation.py`, `post_quant_reviewer.py`); `quant.py` failed to guard `NaN` prices/betas/trailing closes, newest all-`NaN` balance-sheet rows, and mismatched TTM EBIT against annual interest fallback; `post_quant_reviewer.py` ran arithmetic checks on non-finite outputs (clearing retryability) and missed `NaN` cash/debt or `<= 0` shares; `assumption_menus.py` left `baseline["stable_sales_to_capital"]` out of sync; `share_dilution.py` lacked the `marketCap / price` multi-class check on statement `Diluted Average Shares`; and `qual_to_quant.py` could round below unrounded `default` and spuriously unlock `"proposed"`.
3. **Research Desk Agents, Prompts & Auditors (`industry_macro.py`, `company_products.py`, `desk.py`, `competitive.py`, `peer_discovery.py`, `independent_auditor.py`, `assumption_menus.py`):**
   - `(?![\d.])` rejected valid verbatim ledger numbers followed by a sentence-ending period (`"0.62."`, `"in 2025."`).
   - `desk.py` skipped CSRP vetoes when absent from `baseline`, raised `KeyError` on missing accepted keys, and left `rationales["high_growth_horizon"]` stale after vetoing `high_growth_years`.
   - `independent_auditor.py` passed literal `"null"`/`"n/a"` strings through `_grounded_text`, failed to clip auto-discovered invented peers present in `competitor_tickers`, failed to normalize whitespace on `_filing_blob` (causing false `UNSOURCED_QUOTE` drops on `\xa0`/extra spaces), updated only the first `model band is **...**` occurrence, and failed to escalate `"pass"` when Python found/fixed issues.
   - `industry_macro.py` used upper-middle index `len//2` instead of true `statistics.median` on even-length peer lists, crashed on non-dict LLM blocks in `_ground_block`, and (along with `company_products.py`) bundled `web_blob` into the SEC `10-K` source catalog entry; `competitive.py` validated LLM picks against unfiltered `candidates` (allowing ETFs back in) and failed on string `"selected"`.
4. **Charts, PDF Export, Reports & Web Dashboard (`gui_static/charts.js`, `pdf_memo.py`, `report_pack.py`, `source_register.py`, `writer.py`, `gui_static/app.js`, `gui_static/style.css`, `gui_templates/index.html`, `gui.py`):**
   - `charts.js` coerced `null` marker bounds with `Number(null) === 0`, pulling the Exhibit 1 x-axis below `$0` on every stock; `app.js` coerced `Number(null) === 0` into `"0 analysts."`, left `runBtn` permanently disabled on `/api/run` network/500 errors, allowed `Ctrl+Enter` double submits, had an `openReport()` race condition, left stale download links on `showError()`, and wrapped 6–7 `.cover` cells awkwardly under `.rating`.
   - `pdf_memo.py` left `multi_cell()` cursor at the right margin (`new_x="RIGHT"` default in `fpdf2`), pushing wrapped lines off-page; drew the page 2+ header rule through the header text; rendered table bodies at `10pt` (larger than `7pt` headings); and split Markdown tables on escaped `\|`.
   - `report_pack.py` fabricated `$0m` net debt / market EV on banks/REITs lacking balance-sheet inputs and omitted `target_median` fallback; `writer.py` & `app.js` formatted sales-growth gaps as `%` instead of percentage points (`pp`), lacked `|` escaping across tables and `%7C`/`%28`/`%29` encoding on Markdown URLs, crashed formatters on `NaN`/`""`, and printed `"weighted 0.00% against the DCF"` when no peer multiple existed; and `gui.py` served stale cached PDFs when `_memo.md` was newer.
5. **Security, Privacy, Grounding & Cleanup (`finnhub_bond.py`, `peer_discovery.py`, `web_research.py`, `grounding.py`, `llm_client.py`, `gui.py`, `test_tool.py`, `llm_synthesis.py`):**
   - Finnhub requests passed `FINNHUB_API_KEY` as a `?token=` URL parameter (exposing it in `HTTPError` logs and the GUI stream), `redact_secrets` missed `tvly-`/`token=`/`api_key=`/`X-Finnhub-Token`, and `llm_client.py` logged unredacted `logger.exception` frames.
   - `web_research.py` appended company IR domains *after* 40 `HIGH_QUALITY_DOMAINS` before slicing `[:40]` (dropping 100% of first-party IR sites from Tavily queries), followed HTTP redirects with `allow_redirects=True` before allowlist validation (redirect SSRF risk) with unbounded body downloads, and missed `#fragment` suffix checks / strict `http(s)://` prefixes in `_usable_url`.
   - `gui.py` HTML link sanitizer lacked `re.DOTALL`, `html.unescape`, and control-character stripping (allowing `[x](java\nscript:alert(1))` bypasses); `grounding.py` crashed with `ValueError` on malformed IPv6 placeholders (`https://[url]`); `llm_client.py` returned inner child dicts from truncated top-level JSON, leaked outer provider keys into nested different-provider sessions, let stale env `LLM_PROVIDER` beat explicit session `model`, and missed Gemini list-wrapped error responses (`[{"error": ...}]`); and `test_tool.py` executed live SEC EDGAR requests at import time.

### What Changed
- **Live Feeds, SEC XBRL & Cache (`consensus.py`, `sec_facts.py`, `market_api.py`, `aggregator.py`, `sec_api.py`, `cache.py`, `peer_analysis.py`, `finnhub_bond.py`, `street.py`):**
  - Updated `consensus.py` (`schema_version: 2`) to read native `yfinance` row-indexed horizons (`+1y`, `0y`) and metric columns (`growth`, `avg`) with transposed compatibility and accurate horizon source labels.
  - Updated `sec_facts.py` (`schema_version: 4`) to remove the `Q1`–`Q3` balance-sheet calendar-quarter ban, preserve real fiscal year-end dates from income-statement `end` dates, enforce `≤ 35`-day proximity matching on balance-sheet instants against each FY's actual end date, rank concepts strictly by `target_years` overlap (preventing out-of-range subsequent-event dates from overriding `LongTermDebtNoncurrent`), and avoid double-counting `LongTermDebtCurrent` when inclusive `LongTermDebt` is selected; invalidated stale Update 5 `sec_companyfacts` entries cached inside `market_api.py` (`sec_schema_version >= 4`).
  - Guarded `fast_info` reads in `market_api.py`, passed `pretty=True` on all Yahoo statement getters, passed raw stripped symbols to `resolve_listed_symbol` (`aggregator.py`, `market_api.py`), normalized US dot share-class tickers (`BRK.B` → `BRK-B`) and eliminated `.upper()` offset drift in `sec_api.py`, hardened `cache.py` for `pandas.NA`/`numpy`/unserializable objects/`ttl <= 0`/connection cleanup/strict ISO keys/timezone-aware `stored_at` UTC normalization, deduplicated peers in `peer_analysis.py`, validated bond maturity before TRACE tick calls in `finnhub_bond.py`, and fixed `trailingEps == 0.0`, `NaN` fallbacks (`_first_finite`/`_positive`), & `0 analysts` handling in `street.py`.
- **Valuation Math, Credit Ratings & Scenarios (`debt_analysis.py`, `operating_cycle.py`, `operating_scenarios.py`, `valuation_mix.py`, `valuation.py`, `quant.py`, `post_quant_reviewer.py`, `assumption_menus.py`, `share_dilution.py`, `qual_to_quant.py`):**
  - Assigned `ICR = 0.0` (`D`) when `EBIT ≤ 0` and interest is zero/missing, flat-clamped `< 0.5`-year bond spans with sane extrapolation bounds, and made Damodaran rating regex case-sensitive; restricted incremental working-capital classification to material positive revenue growth (`≥ 1%`) with `NaN`-stub filtering and date alignment; ranked Bear/Base/Bull operating scenarios by exact DCF evaluation so `Bear ≤ Base ≤ Bull` holds even when `ROIC < WACC` or ramping from losses; isolated peer metadata from target `market_info` in `valuation_mix.py`; added IEEE-754 `1e-12` spread tolerance, positive WACC validation, `NaN` guards & non-clobber `live_info` merging (`quant.py`, `assumption_menus.py`, `share_dilution.py`, `report_pack.py`), matched annual EBIT/interest ICR fallback, retryable non-finite handling, `stable_sales_to_capital` baseline sync, dual-class statement share checks, and unrounded default retention.
- **Desk Agents & Auditors (`industry_macro.py`, `company_products.py`, `desk.py`, `competitive.py`, `peer_discovery.py`, `independent_auditor.py`, `assumption_menus.py`):**
  - Replaced `(?![\d.])` with `(?!(?:\d|\.\d))`, fixed CSRP rejection & horizon rationale sync in `desk.py`, rejected `"null"`/`"none"`/`"n/a"` narrative overwrites, fixed auto-discovered peer clipping (including empty-harvest non-pinned runs while preserving `discovered_peers=None` compatibility), normalized `_filing_blob` whitespace, aligned both Street mean and median 12-month targets and all `model band is **...**` occurrences and action escalation in `independent_auditor.py`, switched to `statistics.median` + `isinstance(block, dict)` guards, removed `web_blob` from SEC 10-K source catalogs in both `industry_macro.py` and `company_products.py`, and validated `competitive.py` LLM picks against non-passive `ranked` candidates.
- **Charts, PDF, Reports & Web GUI (`gui_static/charts.js`, `pdf_memo.py`, `report_pack.py`, `source_register.py`, `writer.py`, `gui_static/app.js`, `gui_static/style.css`, `gui_templates/index.html`, `gui.py`):**
  - Added `finiteNum()` across `charts.js` (and safe negative/equal `niceBounds` expansion); fixed `pdf_memo.py` `multi_cell` margins (`new_x="LMARGIN", new_y="NEXT"`), page 2+ header rule spacing, `7pt` table body font with font restoration, masthead fill-color reset (`set_fill_color(*WHITE)` + `cell_fill_mode="NONE"` so BUY/SELL/NAVY banner colors never paint over table body cells), and unescaped-pipe Markdown table parsing; preserved `None` net debt/EV on banks, added `target_median` fallback across Key Data/Exhibit 1/GUI cover, switched growth gaps to `pp`, escaped pipes and Markdown URL delimiters across `writer.py`/`source_register.py`, fixed `app.js` analyst-count/empty-string null coercion, submit error recovery, `Ctrl+Enter` guard, `openReport()` race condition, non-destructive `loadMeta()` refresh after completion, `.cover-cells` responsive grid, cache-busting `?v=research16`, RFC 8259 JSON `NaN`/`Inf` sanitization (`_json_clean`, `allow_nan=False`), and stale PDF auto-rebuild in `gui.py`.
- **Security, Grounding & Cleanup (`finnhub_bond.py`, `peer_discovery.py`, `web_research.py`, `grounding.py`, `llm_client.py`, `gui.py`, `test_tool.py`, `llm_synthesis.py`):**
  - Moved all Finnhub endpoints to `X-Finnhub-Token` HTTP headers, expanded `redact_secrets` (`tvly-`, `token=`, `api_key=`, `X-Finnhub-Token`), and replaced unredacted `logger.exception` in `llm_client.py`/`web_research.py`/`peer_discovery.py`.
  - Placed first-party IR domains first in `tavily_include_domains`, enforced `allow_redirects=False` with a 5-hop pre-validated redirect loop, case-insensitive HTTP header lookups (`Location`/`Content-Type`), and `1.5 MB` streaming cap in `fetch_page_text`, hardened `_usable_url`, upgraded `gui.py` `_render_memo_html` to `BeautifulSoup` DOM-level tag/attribute allowlist sanitization (dropping active/media tags, comments, event handlers, arbitrary CSS, and newline/entity `href` bypasses while adding `target="_blank" rel="noopener noreferrer"` on external links), caught `ValueError` on invalid IPv6 URLs (stripping `#fragment` before trailing `/`) in `grounding.py`, hardened `llm_client.py` against truncated JSON, cross-provider nested-session key leakage (including `os.environ`-injected opaque keys), stale `LLM_PROVIDER`, and list-wrapped Gemini errors, and guarded `test_tool.py` under `if __name__ == "__main__":`.
- **Tests (`tests/test_codebase_audit_round2.py`):** Added 28 multi-assertion regression tests covering all 5 fix groups plus second-pass and final verification catches (`288/288` total unit tests passing).

### Academic, Regulatory & Technical References
1. **U.S. Securities and Exchange Commission (SEC), *EDGAR Application Programming Interfaces (`companyfacts` & XBRL Calendar Frames)* ([https://www.sec.gov/edgar/sec-api-documentation](https://www.sec.gov/edgar/sec-api-documentation)) & FASB *ASC 470 (Debt)* / *US-GAAP Financial Reporting Taxonomy* ([https://www.fasb.org/xbrl](https://www.fasb.org/xbrl)):** Calendar-quarter instant frame conventions (`CY####Q1I`–`Q4I`) for non-December fiscal year-ends and US-GAAP debt taxonomy boundaries distinguishing inclusive `LongTermDebt` from `LongTermDebtNoncurrent` and `LongTermDebtCurrent`.
2. **Aswath Damodaran (NYU Stern), *Investment Valuation*, 3rd ed. (Wiley, 2012) & Synthetic Credit Rating / Reinvestment Methodology ([https://pages.stern.nyu.edu/~adamodar/](https://pages.stern.nyu.edu/~adamodar/)):** Distressed synthetic credit-rating assignment (`D`) for operating losses (`EBIT ≤ 0`), incremental working-capital reinvestment treatment on growing vs. contracting sales, and value-based Bear/Base/Bull ranking when `ROIC < WACC`.
3. **IEEE Std 754-2019 (*IEEE Standard for Floating-Point Arithmetic*), IETF RFC 8259 (*The JavaScript Object Notation (JSON) Data Interchange Format*, §6 Numbers), & ECMA-262 (*ECMAScript Language Specification — `ToNumber`*):** Floating-point rounding tolerance on exact 100 bps WACC–`g` spreads, non-finite `NaN` fallback handling, RFC 8259 finite-number JSON serialization (`allow_nan=False`), and explicit null guards preventing JavaScript `Number(null) === 0` chart and count coercion bugs.
4. **fpdf2 Documentation (*`multi_cell` `XPos`/`YPos` Cursor Behavior & Tables / `TableCellFillMode`*, [https://py-pdf.github.io/fpdf2/](https://py-pdf.github.io/fpdf2/)) & `yfinance` Documentation ([https://ranaroussi.github.io/yfinance/](https://ranaroussi.github.io/yfinance/)):** Explicit `new_x="LMARGIN", new_y="NEXT"` line wrapping, table body font and fill-color isolation (`cell_fill_mode="NONE"`), native row-indexed estimate frames (`+1y`, `0y`), `pretty=True` statement getters, and `FastInfo` `KeyError` behavior.
5. **OWASP Foundation — *SSRF Prevention Cheat Sheet*, *XSS Prevention Cheat Sheet*, & *Logging Cheat Sheet* ([https://cheatsheetseries.owasp.org/](https://cheatsheetseries.owasp.org/)); Finnhub REST API Authentication ([https://finnhub.io/docs/api/authentication](https://finnhub.io/docs/api/authentication)); IETF RFC 9110 (*HTTP Semantics*, §5.1 Field Names); & WHATWG *URL Standard* ([https://url.spec.whatwg.org/](https://url.spec.whatwg.org/)):** Pre-hop redirect allowlisting (`allow_redirects=False`), case-insensitive HTTP header parsing, response size caps, DOM-level HTML tag/attribute allowlisting with HTML-entity/control-character normalization before URL scheme allowlisting, HTTP header API authentication (`X-Finnhub-Token`) and log redaction, and safe handling of malformed IPv6 host syntax.

---

## Update 5 — Full Codebase Bug, Data-Parsing & Reliability Audit (22 Objective Fixes)

### What Was Wrong
A line-by-line audit of every Python, HTML, and JavaScript file in the repository identified 22 objective coding, data-parsing, report-rendering, and app-reliability bugs across four areas:
1. **Valuation & Scenario Edge Cases:** Peer margins inside `(-1%, +1%)` were scaled up `100×` (`0.80%` read as `80.0%`); profitable `High-Growth Small-Cap` firms missed the `12%` terminal margin floor; Bear/Base/Bull scenarios could invert (`Bull < Base` on scale-ups using `"fade"`/`"harvest"` reinvestment or `"light"` terminal STC, and `Bear > Base` when Reviewer vetoed consensus-blended growth); lease-only debt with missing/`NaN` interest crashed `quant_analyst` or triggered a false `"D"` credit rating; partial quarterly balance sheets missing `Long Term Debt` dropped long-term debt; annual SBC was divided by TTM revenue; and `$0` inventory wiped out `CCC` when `COGS` was omitted.
2. **Financial Data & SEC Parsing:** Quarterly Yahoo frames inside annual fallback lists could masquerade as full-year annuals (~75% undervaluation); SEC `companyfacts` lacked 12-month duration filtering (allowing 90-day Q4 footnote facts to overwrite annual revenue) and ranked discontinued pre-2018 XBRL tags (`SalesRevenueNet`) ahead of current ASC 606 tags; 1–5 letter company names (`"Intel"`, `"Adobe"`) bypassed SEC ticker lookup; unanchored `"ITEM 7"` searches matched inline `"See Item 7"` references; `>150%` decimal consensus growth was divided by `100`; and Finnhub network timeouts crashed `aggregator` while `cusip_to_isin` skipped CUSIP check-digit validation.
3. **Desk Audit, Memo Auditor & PDF Export:** `assumption_auditor` overwrote prior Reviewer `"reject"` decisions with `"accept"`; `independent_auditor` deleted the `### Company products` Markdown table on narrative rewrites, overwrote `terminal WACC` and `bear/bull/Street` price targets via overly broad regexes, and flagged false `MISSING_OUTPUTS` errors on banks/REITs; acronyms (`TTM`, `SBC`, `RSU`, `EPS`, `ROIC`) were flagged as "invented tickers"; and `pdf_memo.py` printed literal `?` for `−`, `Δ`, `→`, `≥`, `≤` while stripping `_` underscores.
4. **LLM Routing, SQLite Cache & Web GUI:** `_env_api_key` could fall back across vendors (`sk-...` to Gemini); `cache.py` leaked unclosed SQLite handles and ran `CREATE TABLE` DDL on every read while empty API failures were cached for hours; `url_on_ledger` allowed invented sub-paths under root domains; and `gui.py`/`app.js` froze live logs at 400 lines and lacked raw-HTML / `javascript:` link sanitization.

### What Changed
- **Valuation & Scenarios (`qual_to_quant.py`, `competitive.py`, `peer_analysis.py`, `firm_classifier.py`, `valuation.py`, `assumption_menus.py`, `operating_scenarios.py`, `valuation_mix.py`, `debt_analysis.py`, `quant.py`, `share_dilution.py`, `operating_cycle.py`):**
  - Fixed percentage-point peer margin conversion (`margin / 100.0`), enforced `max(0.12, min(current_margin, 0.18))` on `High-Growth Small-Cap`, ordered scenario choices monotonically with Bear `<=` Base `<=` Bull bounds, `"light"` terminal STC `>=` `"base"`, and `$0.00` limited-liability flooring on scenario peer multiples (matching `report_pack.py`), handled zero/missing/`NaN` cash interest on lease debt cleanly, preserved annual `Long Term Debt` on partial quarterly balance sheets, matched annual SBC to annual revenue, and kept `DIO = 0` on `$0` inventory software firms.
- **Yahoo, SEC & Bond Ingestion (`market_api.py`, `sec_facts.py`, `sec_api.py`, `qualitative.py`, `consensus.py`, `finnhub_bond.py`, `bond_identifiers.py`, `aggregator.py`, `price_history.py`):**
  - Separated annual vs. quarterly Yahoo attributes and rejected all-`NaN` frames; added 330–400 day annual duration filtering, fiscal year-end balance-sheet instant tie-breaking (ignoring `Q1`–`Q3` mid-year footnote instants inside 10-Ks), and most-recent-fiscal-year XBRL concept ranking in `sec_facts.py`; fixed short company-name resolution (`"Intel"` → `INTC`, `"Adobe"` → `ADBE`) and line-anchored 10-K `ITEM` headings; fixed Yahoo decimal consensus parsing and annual-only forward EPS columns; caught `requests.RequestException` on Finnhub bond lookups, skipped matured bonds, and added ANSI X9.6 `is_valid_cusip()` check-digit verification.
- **Desk, Memo Auditor & PDF (`desk.py`, `assumption_audit.py`, `assumption_auditor.py`, `independent_auditor.py`, `industry_macro.py`, `writer.py`, `report_pack.py`, `source_register.py`, `catalysts.py`, `street.py`, `pdf_memo.py`):**
  - Preserved prior Reviewer `"reject"` decisions through `assumption_auditor`; preserved Markdown tables and backslash safety in `_replace_heading_block`; added negative lookbehinds so `align_memo_to_pack` never overwrites Terminal WACC or Bear/Bull/Street targets; skipped Quant error checks on out-of-scope banks/REITs; added finance acronyms (`TTM`, `SBC`, `RSU`, `EPS`, `ROIC`, etc.) to `_KNOWN_CAPS`/`_KNOWN_TOKENS`; and mapped Unicode math symbols (`−`, `Δ`, `→`, `≥`, `≤`, `…`, `€`) while preserving `_` underscores in `pdf_memo.py`.
- **Client, Cache, Grounding, CLI & GUI (`llm_client.py`, `cache.py`, `grounding.py`, `peer_discovery.py`, `web_research.py`, `main.py`, `gui.py`, `gui_static/app.js`, `gui_templates/index.html`):**
  - Blocked cross-vendor API key fallbacks, switched `_ENV_LOCK` to `RLock`, and hardened fenced/preamble JSON extraction; closed SQLite handles via `contextlib.closing` with true one-time table init per DB file and stopped caching empty transient API failures; enforced exact normalized URL matching in `url_on_ledger` and post-redirect host allowlist checks in `fetch_page_text`; split comma-separated CLI `--peers`/`--target-bonds`; and fixed the 400-line GUI log freeze, historical PDF valuation dates, raw-HTML escaping, and `https?://` link scheme allowlisting.
- **Tests (`tests/test_codebase_audit_fixes.py`):** Added 14 multi-assertion regression tests covering all 4 bug groups (`260/260` total unit tests passing).

### Academic, Regulatory & Technical References
1. **U.S. Securities and Exchange Commission (SEC), *EDGAR XBRL API (`companyfacts`) Documentation* ([https://www.sec.gov/edgar/sec-api-documentation](https://www.sec.gov/edgar/sec-api-documentation)) & FASB *ASC 606 (Revenue from Contracts with Customers)*:** Distinguishing full-year (~365-day) flow disclosures from 90-day interim/Q4 footnote facts inside 10-K filings, and prioritizing active post-ASC 606 revenue tags (`RevenueFromContractWithCustomerExcludingAssessedTax`) over deprecated `SalesRevenueNet` series.
2. ** Accredited Standards Committee X9 (*ANSI X9.6 — Financial Services CUSIP Standard*) & *ISO 6166 (International Securities Identification Number — ISIN)*:** Modulus-10 "Double-Add-Double" check-digit validation on 9-character CUSIP identifiers prior to 12-character ISIN derivation.
3. **Aswath Damodaran (NYU Stern), *Investment Valuation*, 3rd ed. (Wiley, 2012) & Synthetic Credit Rating Methodology ([https://pages.stern.nyu.edu/~adamodar/](https://pages.stern.nyu.edu/~adamodar/)):** Interest-coverage synthetic rating treatment for firms with lease liabilities and near-zero cash interest expense, lifecycle terminal-margin floors, and monotonic scenario analysis.
4. **OWASP Foundation, *Cross-Site Scripting (XSS) Prevention Cheat Sheet* ([https://cheatsheetseries.owasp.org/](https://cheatsheetseries.owasp.org/)):** Escaping untrusted HTML tags prior to Markdown rendering and restricting hyperlinks to `http://` and `https://` schemes.

---

## Update 4 — True Diluted Shares, Stock-Based Compensation (SBC) & Buyback Analytics

### What Was Wrong
- Previously, `quant.py` read Yahoo's basic `sharesOutstanding` and labeled it **"Diluted shares"** in the research memo, even though Yahoo's `sharesOutstanding` excludes unvested RSUs, employee stock options, and convertible/dual-class share overhang.
- Additionally, the pipeline pulled the cash-flow statement but never surfaced **Stock-Based Compensation (`SBC`) as a % of revenue**, **share buyback coverage vs. SBC**, or **historical diluted share count trend (`net_share_cagr`)**—leaving analysts blind to heavy dilution on software/growth stocks.
- **No Double-Counting Principle:** Because GAAP Operating Income (`EBIT`) already deducts ongoing SBC under `ASC 718` and the model's unlevered `FCFF = NOPAT − ΔRevenue / STC` never adds SBC back, future SBC grants are already accounted for in the cash-flow numerator. Penalizing future FCFF a second time (or adding back SBC as "free cash") would violate valuation consistency; the correct systematic fix is using **true diluted shares** for existing overhang while auditing SBC burden and buybacks transparently.

### What Changed
- **New pure-Python module `src/equity_research/tools/share_dilution.py`:**
  - `resolve_diluted_shares()`: Resolves current fully diluted shares by checking Yahoo `sharesOutstanding`, `impliedSharesOutstanding` (when consistent with `marketCap / price` or within `1.35×`), and the latest statement `Diluted Average Shares` (preferring newest-quarter TTM `diluted_shares`, with a `1.35×` stock-split guardrail so stale pre-split rows never corrupt valuation).
  - `measure_share_dilution()`: Parses `Stock Based Compensation`, `Repurchase Of Capital Stock`, and `Issuance Of Capital Stock` from the cash-flow statement; calculates `sbc_to_revenue`, `sbc_to_ebit`, `high_sbc_flag` (`≥ 5%` of revenue), `buyback_yield`, `buybacks_cover_sbc`, and multi-year `net_share_cagr` (with `[0.60×, 1.50×]` single-year split-jump protection) to classify `dilution_regime` (`net_diluter`, `net_repurchaser`, `neutral`, or `insufficient`).
- **TTM & SEC fallback support (`ttm.py`, `sec_facts.py`):**
  - `ttm.py`: Stores the single newest quarter's `diluted_shares` (never summed across quarters) on `ttm_financials.income_anchor`.
  - `sec_facts.py`: Extracts `Stock Based Compensation`, `Repurchase Of Capital Stock`, and `Diluted Average Shares` (`WeightedAverageNumberOfDilutedSharesOutstanding`) in SEC XBRL `companyfacts` fallbacks.
- **Quant, Reviewer & Memo Disclosures (`quant.py`, `post_quant_reviewer.py`, `report_pack.py`, `writer.py`):**
  - `quant.py`: Uses `resolve_diluted_shares()` for `market_cap`, WACC, per-share DCF, and `base_eps`, and records `share_dilution` metrics + diluted share provenance on `valuation_summary`.
  - `post_quant_reviewer.py`: Emits a non-blocking `HIGH_SBC_BURDEN` warning when `SBC ≥ 5%` of revenue without blocking math verification.
  - `report_pack.py` & `writer.py`: Added a `Share count, SBC & buybacks` row in the Assumption Register, conditional `SBC % of revenue` and `Historical share change (CAGR)` rows in Key Data, `Diluted shares basis` in Appendix A, and a clear no-double-counting SBC note in Methodology Limitations.
- **Tests (`tests/test_share_dilution.py`):** Added 11 unit tests covering diluted-share selection, dual-class implied shares (without false multi-class overhang), split guardrails, cached ISO date-string CAGR & negative-SBC clamping, high-SBC diluters vs. net repurchasers, SEC XBRL extraction, Quant integration, Reviewer warnings, and report-pack disclosures.

### Academic & Practitioner References
1. **Aswath Damodaran (NYU Stern), *Investment Valuation: Tools and Techniques for Determining the Value of Any Asset*, 3rd ed. (Wiley, 2012) & NYU Stern Valuation Notes ([https://pages.stern.nyu.edu/~adamodar/](https://pages.stern.nyu.edu/~adamodar/)):** Establishes the separation between **past grants** (existing equity overhang captured in diluted shares / option value) and **future grants** (treated as an ongoing operating expense inside EBIT/FCFF) so stock-based compensation is neither ignored nor double-counted.
2. **Michael J. Mauboussin & Dan Callahan (Morgan Stanley Counterpoint Global), *Stock-Based Compensation: Unpacking the Issues* (2023):** Demonstrates why SBC is a real economic expense that should remain deducted in free cash flow alongside fully diluted share counts, and highlights the distinction between buybacks that genuinely return capital versus buybacks that merely offset SBC dilution.
3. **CFA Institute, *Equity Asset Valuation*, 4th ed. (Wiley, 2020):** Recommends valuing per-share equity on a fully diluted share basis and maintaining capital-return consistency in unlevered FCFF DCF models without double-counting future share repurchases.

---

## Update 3 — Trailing Twelve Months (TTM) Operating Baseline & Latest-Quarter Balance Sheet

### What Was Wrong
- Previously, `market_api.py` and `firm_classifier.py` started every DCF forecast from the company's **latest full fiscal year (10-K)**, even when 1–3 newer quarterly filings had already been reported.
- Meanwhile, share price, market cap, and peer EV/EBITDA multiples reflected **today's** market—creating up to an 11-month timing mismatch between Year-0 cash flows/net debt and the live share price.

### What Changed
- **New module `src/equity_research/tools/ttm.py`:** Pure-Python TTM builder and validator:
  - Sums the **4 newest consecutive quarters** (spaced 60–125 days apart) into a TTM operating anchor (`revenue`, `ebit`, `net_income`, `interest_expense`, `reported_eps`) strictly when the newest quarter ends more than 30 days after the latest annual 10-K.
  - Takes the **single most recent quarterly balance sheet** (never summed!) for `Total Debt` and `Cash & Cash Equivalents` when newer than the annual balance sheet.
  - Falls back cleanly to audited annual statements whenever 4 complete newer quarters are unavailable (e.g., right after a 10-K filing or on SEC-only runs).
- **Pipeline & Quant wiring (`market_api.py`, `state.py`, `defaults.py`, `aggregator.py`, `firm_classifier.py`, `assumption_menus.py`, `growth_path.py`, `valuation_mix.py`, `quant.py`):**
  - Stores validated `ttm_financials` separately on the shared ledger so **multi-year Revenue CAGR** and **Operating Cycle (`operating_cycle.py`)** remain strictly on clean annual statements without partial-period distortion.
  - Applies TTM to DCF Year-0 flows, operating margin, Price-to-Sales, interest coverage, and latest quarterly Debt/Cash for WACC and the Enterprise-to-Equity bridge.
- **Disclosures (`report_pack.py`, `writer.py`):** Added an explicit `Operating baseline` row in the Assumption Register, updated the Operating Forecast table's `Last reported` period label to `TTM (ending YYYY-MM-DD)` vs. annual, and added `Balance sheet basis (debt & cash)` to Appendix A.
- **Tests (`tests/test_ttm.py`):** Added 10 unit tests verifying 4-quarter summation, partial/stale/gapped fallbacks, single-quarter balance snapshots with field-by-field annual fallback, preserved annual CAGR, Quant wiring, and report-pack disclosures.

### Academic & Practitioner References
1. **Aswath Damodaran (NYU Stern), *Investment Valuation: Tools and Techniques for Determining the Value of Any Asset*, 3rd ed. (Wiley, 2012) & *The Dark Side of Valuation*, 3rd ed. (Pearson, 2018):** Recommends updating base-year revenues, operating income, and debt from the latest 10-K to **Trailing Twelve Months (TTM)** whenever newer interim 10-Q filings exist so valuation inputs reflect current operating run-rates.
2. **CFA Institute, *Equity Asset Valuation*, 4th ed. (Wiley, 2020):** Recommends trailing-twelve-month (LTM/TTM) operating baselines and most-recent interim balance-sheet debt/cash so the Enterprise-to-Equity value bridge aligns with live market capitalization.
3. **Joshua Rosenbaum & Joshua Pearl, *Investment Banking: Valuation, LBOs, M&A, and IPOs*, 3rd ed. (Wiley, 2020):** Standard Wall Street LTM (Last Twelve Months) convention for aligning DCF Year-0 anchors and peer trading multiples (`EV/EBITDA`) to the same trailing 12-month window.

---

## Update 2 — Economy-Linked Mature-Beta Terminal WACC (Replacing Fixed 8.0% Cap)

### What Was Wrong
- In `src/equity_research/agents/quant.py`, while **initial WACC** (Years 1–5) was properly calculated from live 10-Year Treasury (`^TNX`), beta × ERP, size/company-specific premia, and TRACE/Damodaran after-tax Cost of Debt, the **terminal WACC** (Year 11+ perpetuity, typically 65%–85% of DCF enterprise value) was capped by a hardcoded constant (`TERMINAL_WACC_TARGET = 0.08`):
  ```python
  terminal_wacc = max(terminal_growth + 0.02, min(0.08, max(wacc, 0.065)))
  ```
- This caused three valuation distortions:
  1. **Disconnected from live interest rates:** When 10-Year Treasury yields sit around 4.5% and ERP is 5.0%, even an average S&P 500 equity cost is ~9.5%, yet every firm with WACC above 8.0% was forced down to 8.0% in perpetuity.
  2. **Erased risk differences on risky firms:** A steady retailer (`β = 0.90`, WACC 8.8%) and a volatile high-beta growth firm (`β = 1.80`, WACC 14.5%) both received the exact same `8.0%` terminal WACC, inflating terminal values for risky companies.
  3. **Asymmetric floor:** Very low historical betas could keep discount rates abnormally low forever without drifting toward market risk.

### What Changed
- **`src/equity_research/agents/quant.py`:** Replaced `TERMINAL_WACC_TARGET = 0.08` with `calculate_terminal_wacc()`:
  1. **Mature Beta Convergence:** Pulls current beta halfway toward `1.0` (`0.5 × β + 0.5 × 1.0`), clamped within `[0.80, 1.20]` (`TERMINAL_BETA_FLOOR = 0.80`, `TERMINAL_BETA_CAP = 1.20`).
  2. **Economy-Linked Mature Cost of Equity:** Recomputes `terminal_ke = Rf + terminal_beta × ERP` using the live 10-Year Treasury (`^TNX`) and reviewed ERP, fading out temporary small-cap size and company-specific premia as the firm reaches steady state.
  3. **Real Capital Weights & Debt Cost:** Blends `terminal_ke` with the firm's actual after-tax Cost of Debt (`weight_equity × terminal_ke + weight_debt × after_tax_Kd`), retaining the `terminal_growth + 200 bp` safety floor (`TERMINAL_SPREAD_FLOOR = 0.02`).
- **`src/equity_research/tools/report_pack.py` & `src/equity_research/agents/writer.py`:** Added explicit **Terminal WACC**, **Terminal beta (0.80–1.20 mature fade)**, and **Terminal cost of equity** disclosures to the Assumption Register and Appendix A (WACC build-up).
- **`tests/test_valuation.py`:** Added `TerminalWaccTests` (5 new tests covering the `1.20` cap, `0.80` floor, mid-range fade, live `Rf` sensitivity, and `g + 2%` spread floor).

### Academic & Practitioner References
1. **Aswath Damodaran (NYU Stern), *Investment Valuation: Tools and Techniques for Determining the Value of Any Asset*, 3rd ed. (Wiley, 2012), Chapter 12 — "Closure in Valuation: Estimating Terminal Value":** Recommends that as a firm transitions into perpetual stable growth, its equity beta should move toward `1.0`—typically bounded inside **`0.80–1.20`** (the empirical range covering roughly two-thirds of mature US operating firms)—and temporary startup/small-cap premia should fade as the firm matures.
2. **Aswath Damodaran, NYU Stern Valuation Resources & Lecture Notes (*Closure in Valuation / Intrinsic Valuation*):** [https://pages.stern.nyu.edu/~adamodar/](https://pages.stern.nyu.edu/~adamodar/) — Emphasizes tying terminal cost of capital to the live risk-free rate and equity risk premium rather than a fixed nominal discount rate, and keeping terminal WACC internally consistent with perpetual growth (`g`).
3. **Marshall E. Blume, "Betas and Their Regression Tendencies," *The Journal of Finance*, Vol. 30, No. 3 (June 1975), pp. 785–795:** Foundational empirical study demonstrating that historical equity betas exhibit mean reversion toward the market average (`1.0`) over multi-year horizons.
4. **Tim Koller, Marc Goedhart, & David Wessels (McKinsey & Company), *Valuation: Measuring and Managing the Value of Companies*, 7th ed. (Wiley, 2020):** Recommends grounding continuing-value (terminal) cost of capital in steady-state business risk and current interest-rate conditions rather than an arbitrary constant cap.

---

## Update 1 — Phase 1 Objective Bug Fixes & Pipeline Cleanup

**Date:** 2026-11-27  
**Scope:** Objective bug fixes, wasted AI call removal, early bank/REIT exit, and code hygiene

### 1. Fixed silent 80% → 50% growth cap on Scale-Up stocks
- **What was wrong:** For hyper-growth `Scale-up High-Growth` stocks whose growth-path view is `still_ramping`, the assumption menu intentionally offered an **80%** stretch growth option (`SCALEUP_STRETCH_RATE`). Even when the Architect selected it and both the Reviewer and Assumption Auditor approved it, `quant_analyst_node` silently clamped `high_growth_rate` back down to the classifier's `50%` base ceiling (`high_growth_rate_bounds = [0.20, 0.50]`). Meanwhile, the Bull scenario used 80%, causing a silent mismatch.
- **What changed:** Updated `src/equity_research/agents/quant.py` to raise `band_high` to `SCALEUP_STRETCH_RATE` (`0.80`) when `firm_type` is a scale-up and `growth_path_packet.scale_view.view == "still_ramping"`. Mature and standard high-growth companies keep their existing caps unchanged.
- **Test added:** `test_quant_preserves_approved_scale_up_stretch_growth` in `tests/test_growth_path.py`.

### 2. Removed wasted AI calls whose decisions were always overwritten by Python
- **What was wrong:**
  - `src/equity_research/agents/operations.py` made a paid LLM call (`chat_json(..., required=True)`), then `_reconcile()` unconditionally discarded the AI's structured views (`cash_conversion`, `working_capital`, `reinvestment`) in favor of Python's calculated views.
  - `src/equity_research/agents/growth_path.py` made a paid LLM call on scale-up tickers, then `overlay_ledger_growth_path()` unconditionally overwrote all four structured views (`scale_view`, `horizon_view`, `reinvestment_path`, `margin_path`) with Python's ledger views.
  - Both calls burned API credits, added latency, and created avoidable crash points on transient AI errors without affecting valuation outputs.
- **What changed:** Converted `operations_node` and `growth_path_node` to build their structured packets and ledger-grounded narratives purely in Python (saving 1–2 API calls per run). `lead_writer` still receives both packets and writes the report prose.
- **Tests updated:** `tests/test_operations.py` and `tests/test_growth_path.py` now assert that neither node calls `chat_json`.

### 3. Stopped out-of-scope Banks & REITs before running paid research agents
- **What was wrong:**
  - `aggregator` already identified out-of-scope financial firms (`is_financial = True`) on Step 1, yet the LangGraph workflow ran `competitive_analyst`, `qualitative_analyst`, `industry_macro`, and `company_products` (4 paid AI calls) before `valuation_router` finally skipped FCFF.
  - Real Estate Investment Trusts (`sector = "Real Estate"`) were not excluded even though standard corporate FCFF is unsuitable for REITs for similar accounting reasons as banks.
- **What changed:**
  - Added `"real estate"` to `UNSUPPORTED_FCFF_SECTORS` in `src/equity_research/tools/firm_classifier.py`.
  - Moved `valuation_router` directly after `aggregator` in `src/equity_research/graphs/graph.py` (with a lightweight `research_fanout` node for supported operating companies) so banks, insurers, brokers, and REITs route straight to `unsupported_financial` → `lead_writer` without running paid research agents.
  - Updated out-of-scope disclosure wording in `src/equity_research/agents/valuation_router.py` and `src/equity_research/agents/writer.py`.
- **Tests updated/added:** Added `test_real_estate_reit_firm_is_out_of_scope` in `tests/test_valuation.py` and updated graph-edge assertions in `tests/test_growth_path.py`, `tests/test_operations.py`, `tests/test_valuation_mix.py`, `tests/test_auditor.py`, and `tests/test_assumption_architect.py`.

### 4. Code hygiene & deterministic retry cap
- **What was wrong:**
  - `src/equity_research/agents/company_products.py` had 4 accidentally duplicated `from ... import ...` lines (lines 31–34).
  - `src/equity_research/agents/post_quant_reviewer.py` allowed `MAX_REVISIONS = 3` retries back to `quant_analyst`, even though `quant_analyst` runs deterministic Python formulas on cached inputs.
- **What changed:** Removed the duplicate imports in `company_products.py` and lowered `MAX_REVISIONS` to `1` in `post_quant_reviewer.py`.

---

## Files Changed
- `BUG_FIXES.md` (new)
- `src/equity_research/agents/company_products.py`
- `src/equity_research/agents/growth_path.py`
- `src/equity_research/agents/operations.py`
- `src/equity_research/agents/post_quant_reviewer.py`
- `src/equity_research/agents/quant.py`
- `src/equity_research/agents/valuation_router.py`
- `src/equity_research/agents/writer.py`
- `src/equity_research/graphs/graph.py`
- `src/equity_research/tools/firm_classifier.py`
- `tests/test_assumption_architect.py`
- `tests/test_auditor.py`
- `tests/test_growth_path.py`
- `tests/test_operations.py`
- `tests/test_valuation.py`
- `tests/test_valuation_mix.py`

---

## Deferred for Future Discussion (Judgmental Valuation Changes)
The following items remain deferred for separate design review:
- R&D / intangible reinvestment adjustments
- Streamlining overlapping AI research calls and relaxing exact-substring quote checks
- International / non-US tax rates and country risk premiums
