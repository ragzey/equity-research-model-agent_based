# Bug Fixes & Pipeline Cleanup Log

**Date:** 2026-11-27  
**Scope:** Phase 1 — Objective bug fixes, wasted AI call removal, early bank/REIT exit, and code hygiene  
**Tests:** 220 unit tests passing (`python -m unittest discover -s tests -q`)

---

## Summary of Fixes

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
The following items were intentionally kept out of this bug-fix pass and deferred for separate design review:
- Long-run discount rate cap (`TERMINAL_WACC_TARGET = 0.08` in `quant.py`)
- Trailing Twelve Months (TTM) vs. latest annual 10-K base year
- Stock-based compensation (SBC) / share dilution and buybacks
- R&D / intangible reinvestment adjustments
