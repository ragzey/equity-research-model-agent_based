# Equity Research Pipeline

A local multi-agent equity research desk built with Python and LangGraph. Give it a stock ticker (or company name), and it pulls financial statements, SEC 10-K filings, peer multiples, and market data to produce an initiation-style research memo (**Markdown**, **PDF**, and a **local web GUI**).

> **Disclaimer:** Outputs are illustrative model estimates for research and learning—not investment recommendations or independently verified price targets.

---

## What It Does

The pipeline separates **financial math** from **qualitative research** so AI agents can read filings without hallucinating numbers:

| Layer | Owned By | Responsibilities |
|---|---|---|
| **Valuation & Data Math** | **Python** | Financial statements, cost of debt, CAPM / WACC, operating P&L, three-stage FCFF DCF, peer EV/EBITDA multiples, blended fair value, 12-month price target, sensitivity grid, Bear/Base/Bull cases, and dated catalysts. |
| **Text Analysis & Menus** | **LLM** (OpenAI or Gemini) | Selecting peers from harvested candidates, reading SEC 10-K filings and allowlisted web articles, picking from Python-bounded multiple-choice assumption menus (`low` / `base` / `high`), reviewing/auditing labels, and drafting memo prose. |
| **Guardrails** | **Python** | Strips invented URLs, ungrounded tickers, and fabricated numbers; overwrites forged percentages; blocks banks and REITs before running DCF. |

### Outputs Produced
- **Cover & Valuation Pack:** Current price, blended fair value, 12-month price target (`FV × (1 + Ke) − indicated DPS`), model-implied Buy/Hold/Sell band (±15% convention), and comparison against Yahoo Street consensus.
- **Financial Model:** Explicit operating P&L + unlevered FCFF forecast, 5×5 WACC / terminal-growth sensitivity grid, and evidence-gated Bear / Base / Bull operating scenarios.
- **Audit Trail:** Assumption register with accept/reject and revert logs, WACC build-up appendix, peer table, dated catalysts, and a source list built strictly from ledger URLs.
- **Formats:** Markdown (`outputs/reports/`), formatted PDF, and an interactive local dashboard (`gui.py`).

---

## How It Works

### 1. Pipeline Architecture

Every step reads from and writes to a shared LangGraph state ledger (`src/equity_research/graphs/state.py`):

```text
Aggregator (Yahoo statements + SEC 10-K/companyfacts + peers + bonds + allowlisted web news)
  → Valuation Router
      ├── Out-of-scope (Banks, Insurers, Brokers, REITs) → Unsupported Scope Notice → Writer → Memo Auditor
      └── In-scope Operating Companies:
            → Competitive Analyst ∥ Qualitative Analyst
            → Industry & Macro ∥ Company & Products ∥ Operations (Python)
            → Growth-Path (Python) → Valuation-Mix
            → Assumption Architect (menu labels) → Reviewer (accept/reject) → Assumption Auditor (revert-only)
            → Quant Analyst (Python WACC + P&L + 3-stage FCFF)
            → Post-Quant Arithmetic Check → Sensitivity & Scenarios
            → Lead Writer (Markdown + PDF + GUI pack) → Memo Auditor (narrative & figure lock)
```

### 2. Data Layer
- **Financial Statements (`market_api.py`, `ttm.py`, `sec_facts.py`):** Pulled via `yfinance` and cached locally in SQLite (`tools/cache.py`, default 12-hour TTL). When four complete consecutive quarters end strictly after the latest 10-K, Python sums them into a **Trailing Twelve Months (TTM)** Year-0 operating baseline and uses the single latest quarterly balance sheet for Debt & Cash (while keeping multi-year CAGR and working-capital deltas strictly on annual statements). If Yahoo statements are incomplete, SEC XBRL `companyfacts` fill in the ledger.
- **SEC Filings (`sec_api.py`):** Fetches the latest 10-K (Item 1 Business, Item 1A Risk Factors, Item 7 MD&A, and Item 8 for bond-identifier harvesting), cached for 7 days. Company names automatically map to listed tickers.
- **Web Research (`web_research.py`):** Python fetches allowlisted investor-relations and high-quality financial news pages (via Tavily if configured, plus Yahoo/Finnhub news). The LLM never browses the web directly.

### 3. Cost of Debt & WACC
Corporate bonds trade over-the-counter, so the pipeline uses a hybrid cost-of-debt strategy (`debt_analysis.py`):

```text
           [Are structured TRACE bond YTMs available?]
                        /                \
                      YES                 NO
                      /                    \
      Finnhub Bond API (TRACE)      EBIT / Interest Expense
    + linear interpolation to       → Damodaran synthetic credit
      10-year maturity horizon        rating (AAA–D) + live ^TNX
                      \                    /
                       \                  /
                 Apply 21% US statutory tax shield
                                │
             After-tax Kd + CAPM Ke → WACC → 3-Stage FCFF DCF
```

- **Explicit ISINs:** Pass corporate bond ISINs via `--target-bonds` (always takes priority). Otherwise, `bond_identifiers.py` harvests check-digit-validated ISIN/CUSIP candidates from 10-K debt footnotes.
- **Fallback:** Uses the dated Damodaran spread snapshot in `data/damodaran_spreads.json` plus live 10-Year Treasury (`^TNX`).

### 4. Lifecycle Classification & Valuation Mix
- **Lifecycle Buckets (`firm_classifier.py`):** Classifies firms by market cap, trailing revenue CAGR, and Price-to-Sales into *Mature*, *High-Growth* (10%+ CAGR), or *Scale-up High-Growth* (P/S ≥ 15× and CAGR ≥ 25%).
- **Bounded Menus (`assumption_menus.py`):** The Assumption Architect can only pick discrete labels (`low`, `base`, `high`, `compress`, `extend`, `heavy`, `light`, `fade`), never free-typed growth rates. Stretch labels require ledger evidence, and both the Reviewer and Assumption Auditor can veto/revert choices back to the baseline before Quant runs.
- **Blended Fair Value (`valuation_mix.py`):** Blends DCF with peer-median EV/EBITDA using Python-owned labels (`dcf_heavy` 90/10, `base` 70/30, `balanced` 55/45, or 100% DCF when no usable peer multiple exists). Distressed low-multiple peer outliers are excluded from the peer median.

---

## Project Structure

```text
.
├── main.py                      # CLI entry point
├── gui.py                       # Local Flask web dashboard (localhost:5050)
├── data/damodaran_spreads.json  # Dated synthetic credit rating spread table
├── gui_templates/ & gui_static/ # Local dashboard frontend
├── outputs/reports/             # Generated Markdown, PDF, and GUI JSON files (gitignored)
├── tests/                       # Unit test suite (288 tests)
└── src/equity_research/
    ├── agents/                  # LangGraph nodes (Aggregator, research agents, Quant, Writer, Auditors)
    ├── graphs/                  # Shared state ledger, desk handoffs, and compiled StateGraph
    ├── prompts/                 # System and user prompts for LLM agents
    ├── tools/                   # Pure-Python valuation, data fetching, caching, menus, and PDF/report builders
    └── utils/                   # OpenAI/Gemini client and URL/ticker grounding helpers
```

---

## Setup & Usage

### 1. Install Dependencies
```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
cp .env.example .env
```

### 2. Configure Environment (`.env`)
- **`SEC_USER_AGENT` (required for 10-K filings):** Replace the placeholder with a real app name and contact email per SEC EDGAR fair-access rules.
- **LLM API key (required for research/writing agents):** Set `OPENAI_API_KEY` (`sk-…`) or `GEMINI_API_KEY` / `GOOGLE_API_KEY` (`AIza…`), or paste it directly in the GUI. Default Gemini model is `gemini-2.5-flash`; OpenAI GPT-5.x models automatically omit `temperature`.
- **`FINNHUB_API_KEY` (optional):** Enables live TRACE bond yields and Finnhub peer/news lookups.
- **`TAVILY_API_KEY` (optional):** Enables allowlisted web-research search queries.

### 3. Run via CLI
```powershell
# Basic run (auto-discovers peers and bond candidates)
.\.venv\Scripts\python main.py --ticker MSFT

# Optional overrides for peers, bond ISINs, or provider/model
.\.venv\Scripts\python main.py --ticker MSFT --target-year 2026 `
  --peers AAPL GOOGL AMZN `
  --target-bonds US594918AH34 `
  --llm-provider gemini
```

### 4. Run the Local GUI
```powershell
.\.venv\Scripts\python gui.py
```
Open [http://127.0.0.1:5050](http://127.0.0.1:5050) (binds to localhost only). Restart after code changes and hard-refresh the browser if static assets change.

### 5. Run Unit Tests
```powershell
$env:PYTHONPATH = "$PWD\src"
.\.venv\Scripts\python -m unittest discover -s tests -q
```

---

## Scope & Limitations

- **Supported Firms:** Non-financial operating companies only.
- **Excluded Sectors:** Banks, insurers, brokers (`Financial Services` / `Financials`), and REITs (`Real Estate`) are detected from Yahoo's sector metadata and exit right after data aggregation without generating a fabricated FCFF model.
- **Data Proxies & Caveats:**
  - Book debt is used as a market-debt proxy in WACC.
  - Marginal tax rate defaults to the 21% US statutory federal rate (not a cash tax or international tax forecast).
  - Finnhub does not provide an "all bonds for ticker X" endpoint; 10-K harvested ISINs are best-effort candidates, not a security master.
  - Yahoo Finance statements and consensus estimates can be incomplete, lagged, or restated.
  - OpenBB is a planned future data gateway and is not wired in yet.
- **Hallucination Boundary:** Python locks all valuation numbers, URLs, and peer tickers, but LLM prose can still paraphrase filing sentences imperfectly; the Reviewer, Assumption Auditor, and Memo Auditor serve as checks rather than a substitute for human analyst judgment.

---

## Updates & Fixes

For full file-by-file details, see [`BUG_FIXES.md`](BUG_FIXES.md). Historical build logs are kept in [`FINAL_MODEL.md`](FINAL_MODEL.md), [`PROJECT_LOG.md`](PROJECT_LOG.md), [`WORK_LOG.md`](WORK_LOG.md), and [`IMPLEMENTATION_LOG.md`](IMPLEMENTATION_LOG.md).

### Recent Fixes & Updates (288 Tests Passing)
- **Round 2 full-codebase double-check & hardening (`22` objective fix groups + second-pass verification catches across `tools/`, `agents/`, `graphs/`, `utils/`, `gui.py`, and `gui_static/`):** Fixed live `yfinance` row-indexed `revenue_estimate`/`earnings_estimate` parsing, SEC XBRL non-December fiscal-year balance sheets (`Q1I`–`Q3I` calendar frames), real fiscal year-end dates, `target_years` concept priority, stale Update 5 `sec_companyfacts` cache invalidation, and ASC 470 `LongTermDebt` vs. `LongTermDebtCurrent` deduplication; guarded Yahoo `fast_info` `KeyError`s, `pretty=True` getters, mixed-case company names (`Nike`), dot share-classes (`BRK.B` → `BRK-B`), Unicode ligature 10-K slicing, and `pandas.NA`/`numpy`/timezone-aware `stored_at` caching; assigned `D` synthetic ratings to loss-making zero-interest debt, flat-clamped `<0.5yr` TRACE bond extrapolations, stopped down-revenue years from misclassifying working capital as `"releasing"`, guaranteed monotonic `Bear ≤ Base ≤ Bull` scenarios on `ROIC < WACC` / loss-making firms, isolated peer metadata from target `market_info`, guarded `NaN` fallbacks & non-clobber live quote merges, and added IEEE-754 100 bps tolerance; fixed sentence-ending ledger number grounding, desk CSRP vetoes & horizon rationales, Memo Auditor `"null"` guards / auto-discovered & empty-harvest peer clipping / whitespace normalization / Street median PT alignment / action escalation; fixed `charts.js` `Number(null) === 0` axis squashing and negative `niceBounds`, `pdf_memo.py` `fpdf2` off-page wrapping / header-rule strike-through / 7pt table font / masthead fill-color bleed into table cells / escaped `\|` parsing, bank `net_debt=None`, `target_median` fallback, `pp` growth gaps, RFC 8259 JSON `NaN` sanitization, and GUI error/race/stale-PDF handling; and moved Finnhub auth to `X-Finnhub-Token` headers, prioritized first-party IR domains in Tavily, blocked off-allowlist redirect SSRF with case-insensitive header parsing and 1.5 MB streaming caps, upgraded `gui.py` to `BeautifulSoup` DOM-level HTML tag/attribute allowlist sanitization, and hardened `llm_client.py` truncation & nested cross-provider sessions. Grounded in SEC EDGAR XBRL & FASB ASC 470, Damodaran (*Investment Valuation*), IEEE 754-2019, IETF RFC 8259 & RFC 9110, ECMA-262, `fpdf2`/`yfinance` docs, OWASP SSRF/XSS/Logging Cheat Sheets, Finnhub API Auth docs, and WHATWG URL Standard — full citations in [`BUG_FIXES.md`](BUG_FIXES.md).
- **Full codebase bug, parsing & reliability audit (`22` objective fixes across `tools/`, `agents/`, `utils/`, `main.py`, and `gui.py`):** Fixed sub-1% peer margin `100×` scaling, `High-Growth Small-Cap` 12% terminal margin floor, Bear/Base/Bull scenario inversions, lease-only/`NaN` interest coverage, partial quarterly long-term debt fallback, SEC XBRL 10-K Q4 footnote duration filtering & ASC 606 tag ranking, short company-name ticker resolution (`Intel` → `INTC`, `Adobe` → `ADBE`), ANSI X9.6 CUSIP check-digit validation, Reviewer rejection preservation in `assumption_auditor`, Memo Auditor table/Terminal WACC protection, PDF Unicode math rendering (`−`, `Δ`, `→`), SQLite handle closing, exact URL grounding, and GUI HTML sanitization / live-log pagination. Grounded in SEC EDGAR XBRL specifications, FASB ASC 606, ANSI X9.6 / ISO 6166, Damodaran (*Investment Valuation*), and OWASP XSS standards — full citations in [`BUG_FIXES.md`](BUG_FIXES.md).
- **True diluted shares, SBC burden & buyback analytics (`share_dilution.py`, `ttm.py`, `sec_facts.py`, `quant.py`, `post_quant_reviewer.py`, `report_pack.py`, `writer.py`):** Replaced Yahoo's basic `sharesOutstanding` with split-guarded fully diluted shares (incorporating latest-quarter/annual `Diluted Average Shares` and `impliedSharesOutstanding`), tracks `SBC % of revenue`, buyback coverage, and multi-year diluted share CAGR, and flags `HIGH_SBC_BURDEN` (`≥ 5%` of revenue) while preserving GAAP EBIT SBC deduction to prevent double-counting. Grounded in Aswath Damodaran (*Investment Valuation*, NYU Stern: [pages.stern.nyu.edu/~adamodar/](https://pages.stern.nyu.edu/~adamodar/)), Mauboussin & Callahan (*Stock-Based Compensation: Unpacking the Issues*, 2023), and CFA Institute (*Equity Asset Valuation*, 4th ed.) — full citations in [`BUG_FIXES.md`](BUG_FIXES.md).
- **Trailing Twelve Months (TTM) Year-0 baseline (`ttm.py`, `market_api.py`, `firm_classifier.py`, `quant.py`):** When Yahoo provides four complete, consecutive quarters newer than the latest annual 10-K, DCF Year-0 flows (`Revenue`, `EBIT`, `Net Income`, `Interest`, `EPS`), operating margin, and `P/S` now use TTM and Net Debt uses the single latest quarter snapshot, while multi-year CAGR and `operating_cycle.py` stay on clean annual history. Grounded in Damodaran (*Investment Valuation* / *The Dark Side of Valuation*), CFA Institute (*Equity Asset Valuation*, 4th ed.), and Rosenbaum & Pearl (*Investment Banking*, 3rd ed.) — full citations in [`BUG_FIXES.md`](BUG_FIXES.md).
- **Economy-linked Terminal WACC (`quant.py`, `report_pack.py`, `writer.py`):** Replaced the hardcoded `8.0%` terminal WACC cap (`TERMINAL_WACC_TARGET`) with a mature-beta fade (pulling beta halfway toward `1.0`, clamped to `0.80–1.20`), fading temporary size/company-specific premia, and recalculating terminal WACC from live `^TNX`, ERP, and after-tax Cost of Debt (floored at `g + 200 bp`). Grounded in Aswath Damodaran (*Investment Valuation*, Ch. 12, NYU Stern: [pages.stern.nyu.edu/~adamodar/](https://pages.stern.nyu.edu/~adamodar/)), Blume (*Journal of Finance*, 1975), and McKinsey (*Valuation*, 7th ed.) — full citations in [`BUG_FIXES.md`](BUG_FIXES.md).
- **Scale-up stretch growth bug (`quant.py`):** Fixed a silent clamp that chopped approved `Scale-up High-Growth` (`still_ramping`) 80% stretch growth rates back down to the 50% base cap.
- **Removed ignored AI calls (`operations.py`, `growth_path.py`):** Both nodes previously made paid LLM calls whose structured labels were unconditionally overwritten by Python. They now run purely in Python, saving 1–2 API calls per run with identical valuation math.
- **Early exit for banks & REITs (`graph.py`, `firm_classifier.py`):** Added `Real Estate` (REITs) alongside financial firms as out of scope and moved `valuation_router` directly after `aggregator`, saving 4 wasted AI calls on unsupported tickers.
- **Code hygiene (`company_products.py`, `post_quant_reviewer.py`):** Removed duplicate imports and lowered `MAX_REVISIONS` from 3 to 1 on deterministic math checks.

### Earlier Desk Milestones (Aug 2026)
- Added `Scale-up High-Growth` lifecycle, `Growth-Path` logic, and Python-labeled `Valuation-Mix` (`90/10`, `70/30`, `55/45`) so trailing EV/EBITDA does not distort early hyper-growth valuations.
- Grounded industry cycles in trailing peer/target growth, dropped distressed low-multiple peer outliers from EV/EBITDA medians, and prevented stacked recession assumptions on steady mature compounders.
- Added the independent pre-Quant `Assumption Auditor` (revert-only), operating P&L + Bear/Base/Bull scenarios, dated catalysts, Model-vs-Street comparison, SEC `companyfacts` fallback, and allowlisted web research.
