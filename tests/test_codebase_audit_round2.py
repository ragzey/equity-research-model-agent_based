"""Regression tests for Round 2 (Update 6) full-codebase audit bug fixes."""

from __future__ import annotations

import importlib
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd

import gui
from equity_research.agents.company_products import _source_catalog as cp_source_catalog
from equity_research.agents.competitive import _llm_peer_picks
from equity_research.agents.independent_auditor import (
    _grounded_text,
    _resolved_action,
    align_memo_to_pack,
    clip_peer_selection,
    clip_qualitative_evidence,
)
from equity_research.agents.industry_macro import (
    _ground_block,
    _margins_from_snapshot,
    _numbers_in_ledger,
    _source_catalog as im_source_catalog,
)
from equity_research.agents.post_quant_reviewer import post_quant_reviewer_node
from equity_research.agents.quant import (
    _latest_balance_row,
    _latest_market_price,
    quant_analyst_node,
)
from equity_research.agents.writer import (
    _assumption_table,
    _fmt_number,
    _fmt_percent,
    _fmt_usd,
    _key_data_markdown,
    _md_source,
    _street_table,
)
from equity_research.graphs.desk import apply_override_decisions
from equity_research.tools.assumption_menus import (
    _reason_numbers_in_ledger,
    build_assumption_bundle,
)
from equity_research.tools.cache import (
    _parse_iso_key,
    cache_get,
    cache_set,
    to_jsonable,
)
from equity_research.tools.consensus import (
    _eps_from_estimate_frame,
    _growth_and_horizon_from_estimate_frame,
    extract_consensus_growth,
)
from equity_research.tools.debt_analysis import (
    calculate_cost_of_debt,
    interpolate_bond_yields,
    refresh_damodaran_spreads,
)
from equity_research.tools.finnhub_bond import get_outstanding_bonds_for_ticker
from equity_research.tools.market_api import _first_frame, fetch_financial_statements
from equity_research.tools.operating_cycle import measure_operating_cycle
from equity_research.tools.operating_scenarios import build_operating_scenarios
from equity_research.tools.pdf_memo import (
    ResearchNotePDF,
    _parse_table,
    _render_markdown,
    _render_table,
    _write_wrapped,
    write_memo_pdf,
)
from equity_research.tools.peer_analysis import build_peer_comparison_matrix
from equity_research.tools.qual_to_quant import analyze_competitive_moat
from equity_research.tools.report_pack import build_report_pack
from equity_research.tools.sec_api import extract_sec_section, resolve_listed_symbol
from equity_research.tools.sec_facts import statements_from_companyfacts
from equity_research.tools.share_dilution import resolve_diluted_shares
from equity_research.tools.source_register import build_source_register, sources_markdown
from equity_research.tools.street import build_thesis_spine, extract_street_snapshot
from equity_research.tools.valuation import perform_3stage_dcf_valuation
from equity_research.tools.valuation_mix import (
    mix_metrics,
    overlay_ledger_valuation_mix,
)
from equity_research.tools.web_research import (
    MAX_PAGE_BYTES,
    _finnhub_news,
    _usable_url,
    fetch_page_text,
    tavily_include_domains,
)
from equity_research.utils.grounding import (
    has_blocked_link,
    hostname_of,
    normalize_url,
)
from equity_research.utils.llm_client import (
    _error_from_response,
    _response_error_blob,
    llm_session,
    parse_json_object,
    redact_secrets,
    resolve_llm,
)


class Group1LiveFeedsSecCacheTests(unittest.TestCase):
    def test_consensus_native_yfinance_row_horizons_and_transposed_compat(self):
        # Native yfinance 1.8.0 layout: period horizons as index rows, metrics as columns.
        native_rev = pd.DataFrame(
            {"avg": [100e9, 110e9, 410e9, 460e9], "growth": [0.08, 0.09, 0.11, 0.145]},
            index=["0q", "+1q", "0y", "+1y"],
        )
        native_eps = pd.DataFrame(
            {"avg": [1.50, 1.65, 6.20, 7.15], "growth": [0.05, 0.06, 0.10, 0.15]},
            index=["0q", "+1q", "0y", "+1y"],
        )

        class FakeTicker:
            revenue_estimate = native_rev
            earnings_estimate = native_eps

        with patch("equity_research.tools.consensus.cache_get", return_value=None), patch(
            "equity_research.tools.consensus.cache_set"
        ), patch("equity_research.tools.sec_api.resolve_listed_symbol", return_value="AAPL"), patch(
            "equity_research.tools.consensus.yf.Ticker", return_value=FakeTicker()
        ):
            out = extract_consensus_growth("AAPL", info={})
        self.assertAlmostEqual(out["growth"], 0.145)
        self.assertEqual(out["source"], "yahoo_revenue_estimate_+1y")
        self.assertAlmostEqual(out["forward_eps"], 7.15)
        self.assertEqual(out["schema_version"], 2)

        # Fallback to 0y when +1y is NaN.
        native_rev_0y = pd.DataFrame(
            {"avg": [410e9, 460e9], "growth": [0.095, float("nan")]},
            index=["0y", "+1y"],
        )
        g_0y, h_0y = _growth_and_horizon_from_estimate_frame(native_rev_0y)
        self.assertAlmostEqual(g_0y, 0.095)
        self.assertEqual(h_0y, "0y")

        # Legacy transposed layout (horizons as columns, metrics as rows) remains supported.
        transposed_rev = pd.DataFrame(
            {"0y": [0.07], "+1y": [0.12]},
            index=["growth"],
        )
        g_t, h_t = _growth_and_horizon_from_estimate_frame(transposed_rev)
        self.assertAlmostEqual(g_t, 0.12)
        self.assertEqual(h_t, "+1y")
        eps_val, eps_g = _eps_from_estimate_frame(native_eps)
        self.assertAlmostEqual(eps_val, 7.15)
        self.assertAlmostEqual(eps_g, 0.15)

    def test_sec_facts_non_december_fy_balance_sheets_and_debt_dedup(self):
        # Apple-style September fiscal year-end tagged CY2024Q3I on 10-K balance sheets.
        payload = {
            "facts": {
                "us-gaap": {
                    "RevenueFromContractWithCustomerExcludingAssessedTax": {
                        "units": {
                            "USD": [
                                {
                                    "form": "10-K",
                                    "fp": "FY",
                                    "fy": 2024,
                                    "start": "2023-10-01",
                                    "end": "2024-09-28",
                                    "val": 391_000_000_000.0,
                                    "filed": "2024-11-01",
                                },
                                {
                                    "form": "10-K",
                                    "fp": "FY",
                                    "fy": 2025,
                                    "start": "2024-09-29",
                                    "end": "2025-09-27",
                                    "val": 416_000_000_000.0,
                                    "filed": "2025-11-01",
                                },
                            ]
                        }
                    },
                    "OperatingIncomeLoss": {
                        "units": {
                            "USD": [
                                {
                                    "form": "10-K",
                                    "fp": "FY",
                                    "fy": 2024,
                                    "start": "2023-10-01",
                                    "end": "2024-09-28",
                                    "val": 123_000_000_000.0,
                                    "filed": "2024-11-01",
                                },
                                {
                                    "form": "10-K",
                                    "fp": "FY",
                                    "fy": 2025,
                                    "start": "2024-09-29",
                                    "end": "2025-09-27",
                                    "val": 133_000_000_000.0,
                                    "filed": "2025-11-01",
                                },
                            ]
                        }
                    },
                    "CashAndCashEquivalentsAtCarryingValue": {
                        "units": {
                            "USD": [
                                {
                                    "form": "10-K",
                                    "fp": "FY",
                                    "fy": 2024,
                                    "frame": "CY2024Q3I",
                                    "end": "2024-09-28",
                                    "val": 29_900_000_000.0,
                                    "filed": "2024-11-01",
                                },
                                {
                                    "form": "10-K",
                                    "fp": "FY",
                                    "fy": 2025,
                                    "frame": "CY2025Q3I",
                                    "end": "2025-09-27",
                                    "val": 35_000_000_000.0,
                                    "filed": "2025-11-01",
                                },
                                # Mid-year footnote instant (>35 days drift) must be ignored.
                                {
                                    "form": "10-K",
                                    "fp": "FY",
                                    "fy": 2025,
                                    "frame": "CY2025Q1I",
                                    "end": "2025-03-29",
                                    "val": 10_000_000_000.0,
                                    "filed": "2025-11-01",
                                },
                            ]
                        }
                    },
                    # Inclusive LongTermDebt ($100B) overlaps LongTermDebtCurrent ($15B).
                    "LongTermDebt": {
                        "units": {
                            "USD": [
                                {
                                    "form": "10-K",
                                    "fp": "FY",
                                    "fy": 2025,
                                    "frame": "CY2025Q3I",
                                    "end": "2025-09-27",
                                    "val": 100_000_000_000.0,
                                    "filed": "2025-11-01",
                                }
                            ]
                        }
                    },
                    "LongTermDebtCurrent": {
                        "units": {
                            "USD": [
                                {
                                    "form": "10-K",
                                    "fp": "FY",
                                    "fy": 2025,
                                    "frame": "CY2025Q3I",
                                    "end": "2025-09-27",
                                    "val": 15_000_000_000.0,
                                    "filed": "2025-11-01",
                                }
                            ]
                        }
                    },
                }
            }
        }
        out = statements_from_companyfacts(payload)
        self.assertIsNotNone(out)
        self.assertEqual(out["schema_version"], 4)
        # Real fiscal year-end dates preserved instead of fabricated Dec 31.
        self.assertIn(date(2025, 9, 27), out["income_statement"]["Total Revenue"])
        self.assertNotIn(date(2025, 12, 31), out["income_statement"]["Total Revenue"])
        # Q3I annual balance sheet kept, Q1I mid-year footnote rejected.
        self.assertEqual(
            out["balance_sheet"]["Cash And Cash Equivalents"][date(2025, 9, 27)],
            35_000_000_000.0,
        )
        # Inclusive LongTermDebt not double-counted with LongTermDebtCurrent.
        self.assertEqual(
            out["balance_sheet"]["Total Debt"][date(2025, 9, 27)],
            100_000_000_000.0,
        )

    def test_market_api_fast_info_keyerror_and_pretty_getter(self):
        class BrokenFastInfo:
            def __getattr__(self, name):
                raise KeyError(name)

        class FakeTicker:
            info = {"currentPrice": 120.0, "sharesOutstanding": 80e6}
            fast_info = BrokenFastInfo()
            income_stmt = pd.DataFrame(
                {pd.Timestamp("2025-12-31"): [1e9, 2e8]},
                index=["Total Revenue", "EBIT"],
            )
            balance_sheet = pd.DataFrame(
                {pd.Timestamp("2025-12-31"): [5e8, 1e8]},
                index=["Total Debt", "Cash And Cash Equivalents"],
            )
            cashflow = pd.DataFrame(
                {pd.Timestamp("2025-12-31"): [1.5e8]},
                index=["Operating Cash Flow"],
            )
            quarterly_income_stmt = pd.DataFrame()
            quarterly_balance_sheet = pd.DataFrame()
            quarterly_cashflow = pd.DataFrame()

        with patch("equity_research.tools.market_api.cache_get", return_value=None), patch(
            "equity_research.tools.market_api.cache_set"
        ), patch("equity_research.tools.sec_api.resolve_listed_symbol", return_value="FAKE"), patch(
            "equity_research.tools.market_api.ticker_engine.Ticker", return_value=FakeTicker()
        ):
            data = fetch_financial_statements("FAKE")
        self.assertIsNotNone(data)
        self.assertEqual(data["info"]["currentPrice"], 120.0)
        self.assertIn(pd.Timestamp("2025-12-31"), data["income_statement"])

        # _first_frame passes pretty=True on getter fallbacks (both direct and via alias map).
        class GetterOnlyTicker:
            def get_income_stmt(self, pretty: bool = False):
                idx = ["Total Revenue"] if pretty else ["TotalRevenue"]
                return pd.DataFrame({pd.Timestamp("2025-12-31"): [500.0]}, index=idx)

        frame = _first_frame(GetterOnlyTicker(), ("income_stmt",))
        self.assertIsNotNone(frame)
        self.assertIn("Total Revenue", frame.index)
        frame2 = _first_frame(GetterOnlyTicker(), ("get_income_stmt",))
        self.assertIsNotNone(frame2)
        self.assertIn("Total Revenue", frame2.index)

    def test_symbol_resolution_mixed_case_share_class_and_ligature_sec_extract(self):
        sec_map = {
            "0": {"ticker": "NKE", "title": "NIKE, Inc.", "cik_str": 320187},
            "1": {"ticker": "BRK-B", "title": "BERKSHIRE HATHAWAY INC", "cik_str": 1067983},
        }
        self.assertEqual(resolve_listed_symbol("Nike", sec_map), "NKE")
        self.assertEqual(resolve_listed_symbol("BRK.B", sec_map), "BRK-B")
        # Foreign exchange-suffixed ticker is not rewritten to VOD-L when absent from SEC map.
        self.assertEqual(resolve_listed_symbol("VOD.L", sec_map) or "VOD.L", "VOD.L")

        # Ligature 'ﬁ' expands to 2 chars ('FI') under .upper(); section slice must not drift.
        prefix = ("financial ﬁlings and ﬂows " * 80) + "\n"
        body = (
            "ITEM 1A. RISK FACTORS\n"
            + ("Key operational and regulatory risks affect revenue. " * 60)
            + "\nITEM 1B. UNRESOLVED STAFF COMMENTS\n"
        )
        extracted = extract_sec_section(prefix + body, "1A")
        self.assertIsNotNone(extracted)
        self.assertTrue(extracted.startswith("ITEM 1A. RISK FACTORS"))

    def test_cache_na_numpy_ttl_zero_unserializable_and_iso_key(self):
        cleaned = to_jsonable(
            {
                "na": pd.NA,
                "arr": np.array([1.0, float("nan"), 3.0]),
                "inf": float("inf"),
            }
        )
        self.assertIsNone(cleaned["na"])
        self.assertEqual(cleaned["arr"], [1.0, None, 3.0])
        self.assertIsNone(cleaned["inf"])
        self.assertEqual(_parse_iso_key("2025-12-31_extra"), "2025-12-31_extra")
        self.assertEqual(_parse_iso_key("2025-12-31"), datetime(2025, 12, 31, 0, 0))

        class Unserializable:
            pass

        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "c.sqlite"
            with patch.dict(os.environ, {"CACHE_DB_PATH": str(db_file)}, clear=False):
                # Unserializable payload should be handled gracefully without crashing.
                cache_set("ns", "bad", {"obj": Unserializable()})
                cache_set("ns", "ok", {"v": 42})
                # ttl_seconds <= 0 always expires.
                self.assertIsNone(cache_get("ns", "ok", 0))
                self.assertEqual(cache_get("ns", "ok", 60), {"v": 42})

    def test_peer_dedup_matured_bond_header_auth_and_street_zero_eps(self):
        calls = []

        def fake_metrics(sym):
            calls.append(sym)
            return {
                "ticker": sym,
                "forward_pe": 20.0 if sym == "MSFT" else 30.0,
                "ev_to_ebitda": 10.0 if sym == "MSFT" else 20.0,
            }

        with patch(
            "equity_research.tools.peer_analysis.fetch_relative_valuation_metrics",
            side_effect=fake_metrics,
        ):
            matrix = build_peer_comparison_matrix("AAPL", ["MSFT", "MSFT", "GOOGL", "AAPL"])
        self.assertEqual(matrix["competitors"], ["MSFT", "GOOGL"])
        self.assertEqual(matrix["peer_medians"]["ev_to_ebitda"], 15.0)

        # Matured bond profile must skip tick calls and use X-Finnhub-Token header.
        captured_calls = []

        def fake_get(url, params=None, headers=None, timeout=None):
            captured_calls.append((url, params, headers))
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"maturityDate": "2020-01-01", "coupon": 3.5}
            return resp

        with patch.dict(os.environ, {"FINNHUB_API_KEY": "fh_secret_123"}, clear=False), patch(
            "equity_research.tools.finnhub_bond.cache_get", return_value=None
        ), patch("equity_research.tools.finnhub_bond.cache_set"), patch(
            "equity_research.tools.finnhub_bond.requests.get", side_effect=fake_get
        ):
            bonds = get_outstanding_bonds_for_ticker(["US0378331005"])
        self.assertIsNone(bonds)
        self.assertEqual(len(captured_calls), 1)
        self.assertNotIn("token", captured_calls[0][1] or {})
        self.assertEqual((captured_calls[0][2] or {}).get("X-Finnhub-Token"), "fh_secret_123")

        # Zero trailingEps preserved and 0 analysts not printed in thesis spine.
        snap = extract_street_snapshot({"trailingEps": 0.0, "epsTrailingTwelveMonths": 5.0})
        self.assertEqual(snap["trailing_eps"], 0.0)
        spine = build_thesis_spine(
            {
                "has_street": True,
                "target_mean": 100.0,
                "n_analysts": 0,
                "pt_gap": 0.10,
                "rows": [
                    {
                        "item": "12-month price target",
                        "model": 110.0,
                        "street": 100.0,
                        "gap": 0.10,
                    }
                ],
            }
        )
        self.assertIn("$100.00", spine)
        self.assertNotIn("0 analysts", spine)


class Group2ValuationCreditScenarioTests(unittest.TestCase):
    def test_loss_making_zero_interest_is_D_bond_extrap_clamps_and_damodaran_case_sensitive(self):
        # EBIT <= 0 with zero/missing interest must get D (15% spread), NOT AAA.
        res_loss = calculate_cost_of_debt(
            risk_free_rate=0.04,
            ebit=-50_000_000.0,
            interest_expense=0.0,
        )
        self.assertEqual(res_loss["details"]["synthetic_rating"], "D")
        self.assertGreaterEqual(res_loss["pre_tax_cost_of_debt"], 0.18)

        # Positive EBIT with zero interest still gets AAA.
        res_prof = calculate_cost_of_debt(
            risk_free_rate=0.04,
            ebit=50_000_000.0,
            interest_expense=0.0,
        )
        self.assertEqual(res_prof["details"]["synthetic_rating"], "AAA")

        # Closely spaced maturities (<0.5yr span) flat-clamp instead of exploding.
        ytm = interpolate_bond_yields(
            [
                {"maturity_years": 5.00, "ytm": 0.045},
                {"maturity_years": 5.02, "ytm": 0.050},
            ],
            target_maturity=10.0,
        )
        self.assertAlmostEqual(ytm, 0.050)

        # Case-sensitive rating regex must not match English word 'a' as rating 'A'.
        html = (
            "<p>Consider a firm paying 9.99% on debt.</p>"
            "<table>"
            "<tr><td>AAA</td><td>0.60%</td></tr>"
            "<tr><td>AA</td><td>0.75%</td></tr>"
            "<tr><td>A+</td><td>0.95%</td></tr>"
            "<tr><td>A</td><td>1.10%</td></tr>"
            "<tr><td>A-</td><td>1.30%</td></tr>"
            "<tr><td>BBB</td><td>1.60%</td></tr>"
            "<tr><td>BB</td><td>2.50%</td></tr>"
            "<tr><td>B</td><td>4.50%</td></tr>"
            "<tr><td>CCC</td><td>8.00%</td></tr>"
            "<tr><td>D</td><td>15.00%</td></tr>"
            "</table>"
        )
        fake_resp = MagicMock()
        fake_resp.raise_for_status.return_value = None
        fake_resp.text = html
        with patch.dict(os.environ, {"DAMODARAN_REFRESH": "1"}, clear=False), patch(
            "equity_research.tools.debt_analysis.requests.get", return_value=fake_resp
        ), patch("equity_research.tools.debt_analysis.cache_set"):
            table = refresh_damodaran_spreads()
        self.assertIsNotNone(table)
        a_bucket = next(b for b in table["buckets"] if b["rating"] == "A")
        self.assertAlmostEqual(a_bucket["spread"], 0.0110)

    def test_operating_cycle_down_year_not_releasing_and_skips_nan_stub(self):
        income = {
            date(2026, 12, 31): {"Total Revenue": float("nan"), "Cost Of Revenue": float("nan")},
            date(2025, 12, 31): {"Total Revenue": 900.0, "Cost Of Revenue": 540.0},
            date(2024, 12, 31): {"Total Revenue": 1000.0, "Cost Of Revenue": 600.0},
        }
        balance = {
            date(2026, 12, 31): {"Accounts Receivable": float("nan")},
            date(2025, 12, 31): {"Accounts Receivable": 180.0, "Inventory": 90.0, "Accounts Payable": 90.0},
            date(2024, 12, 31): {"Accounts Receivable": 200.0, "Inventory": 100.0, "Accounts Payable": 100.0},
        }
        cycle = measure_operating_cycle(income, balance)
        # NWC/sales = 180/900 = 20% -> absorbing, NOT releasing due to shrinking sales.
        self.assertEqual(cycle["working_capital_view"], "absorbing")

    def test_operating_scenarios_monotonic_on_low_roic_and_loss_making(self):
        # Low-ROIC firm (margin 5%, STC 0.6, WACC 12%): higher growth destroys value.
        low_roic_state = {
            "ticker": "LOWR",
            "dcf_overrides": {
                "architect_menus": {
                    "high_growth_rate": {"low": 0.02, "base": 0.08, "high": 0.15},
                    "high_growth_years": {"compress": 3, "base": 5, "extend": 7},
                    "terminal_growth_rate": {"low": 0.015, "base": 0.025, "high": 0.035},
                    "terminal_margin": {"baseline": 0.05, "proposed": 0.06},
                    "sales_to_capital": {"heavy": 0.45, "base": 0.60, "light": 0.85},
                },
                "architect_allowed": {
                    "high_growth_rate": ["low", "base", "high"],
                    "high_growth_years": ["compress", "base", "extend"],
                    "terminal_growth_rate": ["low", "base", "high"],
                    "terminal_margin": ["baseline", "proposed"],
                    "sales_to_capital": ["heavy", "base", "light"],
                },
                "architect_choices": {},
            },
            "valuation_summary": {
                "cost_of_equity": 0.12,
                "firm_classification": {"firm_type": "Mature Large-Cap", "stable_sales_to_capital": 0.60},
                "valuation_date_inputs": {
                    "shares_outstanding": 100.0,
                    "total_debt": 50.0,
                    "cash_and_equivalents": 20.0,
                    "risk_free_rate": 0.04,
                },
                "applied_dcf_assumptions": {
                    "base_revenue": 1000.0,
                    "base_ebit": 50.0,
                    "sales_to_capital": 0.60,
                    "stable_sales_to_capital": 0.60,
                    "high_growth_rate": 0.08,
                    "high_growth_years": 5,
                    "transition_years": 5,
                    "terminal_margin": 0.05,
                    "terminal_growth_rate": 0.025,
                },
                "dcf": {"wacc_applied": 0.12, "terminal_wacc_applied": 0.11},
            },
        }
        sc = build_operating_scenarios(low_roic_state)
        self.assertIsNotNone(sc)
        self.assertLessEqual(sc["cases"]["bear"]["dcf_per_share"], sc["cases"]["base"]["dcf_per_share"] + 1e-6)
        self.assertLessEqual(sc["cases"]["base"]["dcf_per_share"], sc["cases"]["bull"]["dcf_per_share"] + 1e-6)
        self.assertLess(sc["cases"]["bear"]["dcf_per_share"], sc["cases"]["bull"]["dcf_per_share"])

    def test_valuation_mix_peer_metadata_isolation_and_string_mix_view(self):
        state = {
            "ticker": "TGT",
            "market_info": {"industry": "Software", "sector": "Technology"},
            "peer_metadata": {"TGT": {"industry": "Software", "sector": "Technology"}},
            "peer_comparison_matrix": {"competitors": ["P1", "P2"], "metrics": {}},
        }
        m = mix_metrics(state)
        self.assertEqual(m["peer_count"], 2)
        self.assertEqual(m["same_industry_count"], 0)
        self.assertEqual(m["same_sector_count"], 0)

        overlay = overlay_ledger_valuation_mix({"mix_view": "balanced", "metrics": m}, state)
        self.assertIsInstance(overlay, dict)

    def test_valuation_ieee754_negative_wacc_quant_post_quant_menus_dilution_q2q(self):
        # Exact 100 bps IEEE-754 spread (0.045 - 0.035 = 0.009999999999999995) must pass.
        dcf = perform_3stage_dcf_valuation(
            base_revenue=1000.0,
            base_ebit=150.0,
            high_growth_rate=0.06,
            high_growth_years=3,
            transition_years=3,
            terminal_margin=0.15,
            terminal_growth_rate=0.035,
            sales_to_capital=2.0,
            wacc=0.045,
            terminal_wacc=0.045,
            total_debt=100.0,
            cash_and_equivalents=50.0,
            shares_outstanding=100.0,
        )
        self.assertGreater(dcf["intrinsic_value_per_share"], 0.0)

        # Negative WACC must be rejected.
        with self.assertRaises(ValueError):
            perform_3stage_dcf_valuation(
                base_revenue=1000.0,
                base_ebit=150.0,
                high_growth_rate=0.06,
                high_growth_years=3,
                transition_years=3,
                terminal_margin=0.15,
                terminal_growth_rate=0.02,
                sales_to_capital=2.0,
                wacc=-0.01,
                terminal_wacc=0.08,
                total_debt=0.0,
                cash_and_equivalents=0.0,
                shares_outstanding=100.0,
            )

        # _latest_balance_row skips newest all-NaN period.
        row = _latest_balance_row(
            {
                date(2026, 12, 31): {"Total Debt": float("nan"), "Cash": float("nan")},
                date(2025, 12, 31): {"Total Debt": 100.0, "Cash": 50.0},
            }
        )
        self.assertEqual(row["total debt"], 100.0)

        # _latest_market_price skips NaN currentPrice and trailing NaN close.
        fake_stock = MagicMock()
        fake_stock.history.return_value = pd.DataFrame({"Close": [95.0, 99.5, float("nan")]})
        self.assertAlmostEqual(_latest_market_price(fake_stock, {"currentPrice": float("nan")}), 99.5)

        # post_quant_reviewer preserves retryability on nonfinite intrinsic value & flags NaN bridge/0 shares.
        review_nf = post_quant_reviewer_node(
            {
                "ticker": "NF",
                "calculated_dcf_value": float("nan"),
                "discount_rate": 0.09,
                "valuation_summary": {
                    "valuation_date_inputs": {
                        "total_debt": 0.0,
                        "cash_and_equivalents": 0.0,
                        "shares_outstanding": 10.0,
                    },
                    "wacc": {"wacc": 0.09, "terminal_wacc": 0.085},
                    "dcf": {
                        "intrinsic_value_per_share": float("nan"),
                        "terminal_wacc_applied": 0.085,
                        "terminal_growth_rate_applied": 0.025,
                        "enterprise_value": 100.0,
                        "equity_value": 100.0,
                    },
                },
            }
        )
        codes_nf = {f["code"] for f in review_nf["review_findings"]}
        self.assertIn("NONFINITE_OUTPUTS", codes_nf)
        self.assertEqual(review_nf["review_action"], "retry")

        review_bridge = post_quant_reviewer_node(
            {
                "ticker": "BR",
                "calculated_dcf_value": 10.0,
                "discount_rate": 0.09,
                "valuation_summary": {
                    "valuation_date_inputs": {
                        "total_debt": float("nan"),
                        "cash_and_equivalents": 0.0,
                        "shares_outstanding": 0.0,
                    },
                    "wacc": {"wacc": 0.09, "terminal_wacc": 0.085},
                    "dcf": {
                        "intrinsic_value_per_share": 10.0,
                        "terminal_wacc_applied": 0.085,
                        "terminal_growth_rate_applied": 0.025,
                        "enterprise_value": 100.0,
                        "equity_value": 100.0,
                    },
                },
            }
        )
        codes_br = {f["code"] for f in review_bridge["review_findings"]}
        self.assertIn("NONFINITE_BRIDGE_INPUTS", codes_br)
        self.assertIn("INVALID_SHARES", codes_br)

        # TTM-to-annual interest fallback pairs with annual EBIT in Quant ICR.
        state_icr = {
            "ticker": "TTMICR",
            "market_info": {"currentPrice": 50.0, "sharesOutstanding": 100e6, "beta": 1.0, "sector": "Technology"},
            "income_statement": {
                date(2024, 12, 31): {"Total Revenue": 800e6, "EBIT": 100e6, "Interest Expense": 50e6},
                date(2025, 12, 31): {"Total Revenue": 1000e6, "EBIT": 100e6, "Interest Expense": 50e6},
            },
            # Validated TTM anchor has 4x higher EBIT (400M) but NO interest expense.
            "ttm_financials": {
                "income_anchor": {
                    "period": date(2026, 3, 31),
                    "period_label": "TTM (ending 2026-03-31)",
                    "basis": "ttm",
                    "revenue": 1200e6,
                    "ebit": 400e6,
                    "interest_expense": None,
                }
            },
            "balance_sheet": {
                date(2025, 12, 31): {"Total Debt": 200e6, "Cash And Cash Equivalents": 50e6}
            },
            "cash_flow_statement": {},
        }
        with patch("equity_research.agents.quant.fetch_ten_year_treasury_yield", return_value=0.04):
            q_out = quant_analyst_node(state_icr)
        # DCF keeps TTM EBIT (400M), while synthetic ICR pairs annual EBIT (100M) / annual Interest (50M) = 2.0.
        self.assertAlmostEqual(
            q_out["valuation_summary"]["applied_dcf_assumptions"]["base_ebit"],
            400e6,
        )
        self.assertAlmostEqual(
            q_out["valuation_summary"]["cost_of_debt"]["details"]["interest_coverage_ratio"],
            2.0,
            places=2,
        )

        # Dual-class marketCap/price check accepts full-company statement diluted shares
        # even when >1.35x single-class sharesOutstanding and impliedSharesOutstanding is absent.
        dil = resolve_diluted_shares(
            {"currentPrice": 100.0, "marketCap": 100e9, "sharesOutstanding": 500e6},
            {date(2025, 12, 31): {"Diluted Average Shares": 1_020e6}},
        )
        self.assertAlmostEqual(dil["shares"], 1_020e6, delta=1e3)
        self.assertEqual(dil["overhang_pct"], 0.0)
        self.assertIn("multiclass", dil["source"])

        # qual_to_quant rounding must not drop below unrounded default.
        adj_margin, _ = analyze_competitive_moat(
            target_margin=0.20,
            peer_comparison_matrix={
                "target": "T",
                "metrics": {"P1": {"operating_margin_pct": 14.0}},
            },
            default_terminal_margin=0.18004,
        )
        self.assertEqual(adj_margin, 0.18004)

        # assumption_menus syncs baseline stable_sales_to_capital when observed STC updates.
        menus = build_assumption_bundle(
            {
                "ticker": "SYNC",
                "market_info": {"currentPrice": 100.0, "sharesOutstanding": 10e6, "sector": "Technology"},
                "income_statement": {
                    date(2024, 12, 31): {"Total Revenue": 800e6, "EBIT": 120e6},
                    date(2025, 12, 31): {"Total Revenue": 1000e6, "EBIT": 150e6},
                },
                "operations_packet": {
                    "applicable": True,
                    "metrics": {"observed_sales_to_capital": 2.90},
                },
            }
        )
        self.assertEqual(
            menus["baseline"]["stable_sales_to_capital"],
            menus["proposed"]["stable_sales_to_capital"],
        )


class Group3DeskAgentsAuditorsTests(unittest.TestCase):
    def test_sentence_ending_period_allowed_in_number_grounding(self):
        self.assertTrue(_numbers_in_ledger("Implied sales-to-capital is 0.62.", "STC 0.62"))
        self.assertFalse(_numbers_in_ledger("Implied sales-to-capital is 0.6.", "STC 0.62"))
        self.assertTrue(_reason_numbers_in_ledger("Revenue grew in 2025.", "FY 2025 revenue"))

    def test_desk_csrp_veto_missing_key_and_horizon_rationale_sync(self):
        baseline = {
            "high_growth_years": 5,
            "sales_to_capital": 1.5,
            "stable_sales_to_capital": 1.8,
            "terminal_growth_rate": 0.025,
        }
        proposed = {
            "high_growth_years": 7,
            "sales_to_capital": 1.9,
            "stable_sales_to_capital": 2.0,
            "company_specific_risk_premium": 0.0075,
            "rationales": {"high_growth_horizon": "Extended to 7 years."},
        }
        applied = apply_override_decisions(
            proposed,
            baseline,
            [
                {"key": "company_specific_risk_premium", "action": "reject", "reason": "No material risk."},
                {"key": "high_growth_years", "action": "reject", "reason": "Insufficient moat."},
                {"key": "sales_to_capital", "action": "reject", "reason": "Keep baseline."},
                {"key": "terminal_growth_rate", "action": "accept", "reason": "Missing key falls back cleanly."},
            ],
        )
        self.assertEqual(applied["company_specific_risk_premium"], 0.0)
        self.assertEqual(applied["high_growth_years"], 5)
        self.assertEqual(applied["stable_sales_to_capital"], 1.8)
        self.assertEqual(applied["terminal_growth_rate"], 0.025)
        self.assertIn("Insufficient moat.", applied["rationales"]["high_growth_horizon"])

    def test_independent_auditor_null_peer_clip_whitespace_two_bands_and_escalation(self):
        self.assertIsNone(_grounded_text("null", allowed={"AAPL"}, background="some text"))
        self.assertIsNone(_grounded_text("N/A", allowed={"AAPL"}, background="some text"))

        # Auto-discovered invented peer must be clipped even when present in competitor_tickers.
        peer_state = {
            "ticker": "AAPL",
            "competitor_tickers": ["MSFT", "FAKE"],
            "discovered_peers": {"candidates": [{"ticker": "MSFT"}, {"ticker": "GOOGL"}]},
            "peer_selection": {"mode": "llm", "selected": ["MSFT", "FAKE"]},
        }
        peer_fix, findings = clip_peer_selection(peer_state)
        self.assertIsNotNone(peer_fix)
        self.assertEqual(peer_fix["peer_selection"]["selected"], ["MSFT"])
        self.assertEqual(peer_fix["competitor_tickers"], ["MSFT"])
        self.assertTrue(any(f["code"] == "INVENTED_PEER" for f in findings))

        # Normalized whitespace keeps real 10-K excerpt with \xa0 and extra spaces.
        kept, q_findings = clip_qualitative_evidence(
            {
                "sec_filing_sections": {"item_1a": "Supply\xa0chain   disruptions could hurt margins."},
                "qualitative_evidence": [
                    {"section": "Item 1A", "excerpt": "Supply chain disruptions could hurt margins."}
                ],
            }
        )
        self.assertIsNone(kept)
        self.assertEqual(q_findings, [])

        # Both 'model band is **...**' occurrences must be updated.
        memo = (
            "In summary, the model band is **SELL**.\n\n"
            "## Catalysts\n\nThe model band is **SELL** based on 12m PT.\n"
        )
        aligned, m_findings = align_memo_to_pack(memo, {"model_rating": "Buy"})
        self.assertNotIn("**SELL**", aligned)
        self.assertEqual(aligned.count("model band is **BUY**"), 2)
        self.assertTrue(m_findings)

        # Escalate 'pass' to 'flag' / 'correct' when Python found issues.
        self.assertEqual(_resolved_action("pass", has_findings=True), "flag")
        self.assertEqual(_resolved_action("pass", has_findings=True, has_correction=True), "correct")

    def test_industry_macro_even_median_nondict_catalog_and_competitive_etf(self):
        # True median on even-length peer list: [10, 12, 20, 30] -> 16.0 (not 20.0).
        _target_m, peer_med, _ticker = _margins_from_snapshot(
            {
                "target": "AAPL",
                "metrics": {
                    "AAPL": {"operating_margin_pct": 30.0},
                    "P1": {"operating_margin_pct": 10.0},
                    "P2": {"operating_margin_pct": 12.0},
                    "P3": {"operating_margin_pct": 20.0},
                    "P4": {"operating_margin_pct": 30.0},
                },
            }
        )
        self.assertAlmostEqual(peer_med, 16.0)

        # Non-dict block does not crash _ground_block.
        grounded = _ground_block(
            "not_a_dict",
            view_key="view",
            allowed={"strong", "insufficient"},
            ledger_text="test",
            source_catalog=[],
        )
        self.assertEqual(grounded["view"], "insufficient")

        # Web research text is NOT bundled into the SEC 10-K catalog entry.
        web_state = {
            "sec_filing_metadata": {"filing_url": "https://www.sec.gov/10k"},
            "sec_filing_sections": {"item_1": "Apple makes iPhone."},
            "web_research": [
                {"url": "https://www.reuters.com/a", "title": "Reuters", "excerpt": "Web-only demand surge."}
            ],
        }
        im_cat = im_source_catalog(web_state, filing_text="Apple makes iPhone.")
        cp_cat = cp_source_catalog(web_state, filing_text="Apple makes iPhone.")
        im_filing = next(row for row in im_cat if row.get("used_for") == "filing")
        cp_filing = next(row for row in cp_cat if row.get("used_for") == "filing")
        self.assertNotIn("Web-only demand surge", im_filing["excerpt"])
        self.assertNotIn("Web-only demand surge", cp_filing["excerpt"])

        # Competitive _llm_peer_picks rejects ETF missing from ranked and handles string selected.
        candidates = [{"ticker": "SPY"}, {"ticker": "MSFT"}]
        ranked = {"ranked": [{"ticker": "MSFT"}], "selected": ["MSFT"], "rejected": []}
        with patch(
            "equity_research.agents.competitive.chat_json",
            return_value={"selected": ["SPY", "MSFT"], "rationale": "Peers."},
        ):
            picked = _llm_peer_picks("AAPL", "Consumer Electronics", "Technology", candidates, ranked)
        self.assertEqual(picked["selected"], ["MSFT"])

        with patch(
            "equity_research.agents.competitive.chat_json",
            return_value={"selected": "MSFT", "rationale": "Single peer string."},
        ):
            picked_str = _llm_peer_picks("AAPL", "Consumer Electronics", "Technology", candidates, ranked)
        self.assertEqual(picked_str["selected"], ["MSFT"])


class Group4ChartsPdfReportsGuiTests(unittest.TestCase):
    def test_pdf_memo_layout_margins_header_rule_table_font_and_escaped_pipes(self):
        # Escaped \| stays inside one table cell.
        rows, _ = _parse_table(
            [
                "| Source | Detail |",
                "|---|---|",
                r"| Reuters | Apple Results \| Q4 |",
            ],
            0,
        )
        self.assertEqual(rows, [["Source", "Detail"], ["Reuters", "Apple Results | Q4"]])

        # Verify cursor stays at l_margin after _write_wrapped and caller font restored after _render_table.
        pdf = ResearchNotePDF({"ticker": "TEST", "company_name": "Test Corp"})
        pdf.set_compression(False)
        pdf.add_page()
        pdf.set_font("Helvetica", size=10)
        _write_wrapped(pdf, "Word " * 40, 5)
        self.assertAlmostEqual(pdf.get_x(), pdf.l_margin, places=1)
        _render_table(pdf, rows)
        self.assertEqual(pdf.font_size_pt, 10)
        # Force a page 2 so header() runs and verify header rule is below header text.
        pdf.add_page()
        _render_markdown(pdf, "## Section Two\n\nBody paragraph.\n", skip_opening_masthead=False)
        raw_bytes = bytes(pdf.output())
        raw_text = raw_bytes.decode("latin-1")
        # Table rendered at 7pt font inside PDF stream, and 10pt restored for body.
        self.assertIn("7.00 Tf", raw_text)
        self.assertIn("(Apple Results | Q4) Tj", raw_text)
        # All wrapped lines start at left margin (not pushed off-page to right margin).
        import re as _re

        word_xs = [
            float(m.group(1))
            for m in _re.finditer(r"BT ([0-9.]+) [0-9.]+ Td [^\n]*\(Word Word", raw_text)
        ]
        self.assertGreaterEqual(len(word_xs), 2)
        self.assertTrue(all(x < 60.0 for x in word_xs), word_xs)
        # Header divider line Y is strictly below header text Y (PDF origin is bottom-left).
        hdr_text = _re.search(r"BT [0-9.]+ ([0-9.]+) Td [^\n]*\(Equity Research  \|  TEST\)", raw_text)
        hdr_line = _re.search(r"45\.35 ([0-9.]+) m 566\.65 \1 l S", raw_text)
        self.assertIsNotNone(hdr_text)
        self.assertIsNotNone(hdr_line)
        self.assertLess(float(hdr_line.group(1)), float(hdr_text.group(1)))

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "note.pdf"
            write_memo_pdf(
                "## Executive summary\n\n" + ("Long narrative sentence. " * 25) + "\n\n| A | B |\n|---|---|\n| x \\| y | 1 |\n",
                out_path,
                identity={"ticker": "TEST", "company_name": "Test Corp", "rating": "HOLD"},
            )
            self.assertTrue(out_path.is_file())
            self.assertGreater(out_path.stat().st_size, 1000)

    def test_report_pack_bank_net_debt_none_and_street_median_fallback(self):
        bank_state = {
            "ticker": "JPM",
            "is_financial": True,
            "valuation_method": "unsupported_financial",
            "market_info": {"longName": "JPMorgan Chase", "currentPrice": 200.0, "marketCap": 580e9},
            "valuation_summary": {
                "valuation_method": "unsupported_financial",
                "valuation_date_inputs": {"share_price": 200.0, "market_cap": 580e9},
            },
        }
        bank_pack = build_report_pack(bank_state)
        self.assertIsNone(bank_pack["net_debt"])
        self.assertIsNone(bank_pack["market_ev"])

        median_state = {
            "ticker": "MED",
            "is_math_verified": True,
            "calculated_dcf_value": 120.0,
            "discount_rate": 0.09,
            "market_info": {"currentPrice": 100.0, "targetMedianPrice": 145.0},
            "street_snapshot": {"target_mean": None, "target_median": 145.0, "n_analysts": 12},
            "valuation_summary": {
                "valuation_method": "corporate_fcff",
                "cost_of_equity": 0.10,
                "valuation_date_inputs": {
                    "share_price": 100.0,
                    "shares_outstanding": 10e6,
                    "market_cap": 1e9,
                    "total_debt": 100e6,
                    "cash_and_equivalents": 50e6,
                },
                "applied_dcf_assumptions": {"high_growth_rate": 0.10},
            },
        }
        med_pack = build_report_pack(median_state)
        kd = {row["label"]: row["value"] for row in med_pack["key_data"]}
        self.assertEqual(kd.get("Street median 12-month PT"), "$145.00")
        self.assertTrue(
            any(pt["label"] == "Street median PT" and pt["value"] == 145.0 for pt in med_pack["valuation_points"])
        )

        # Source register recognizes target_median and escapes URL delimiters in Markdown.
        src_rows = build_source_register(median_state)
        self.assertTrue(any(row["item"] == "Street consensus" for row in src_rows))
        md = sources_markdown(
            [{"item": "Web", "detail": "A | B", "source": "Reuters", "url": "https://reuters.com/a(1)|b c", "used_for": "test"}]
        )
        self.assertIn("https://reuters.com/a%281%29%7Cb%20c", md)

    def test_writer_pp_gap_pipe_escaping_nan_formatters_and_md_url(self):
        self.assertEqual(_fmt_number(float("nan")), "N/A")
        self.assertEqual(_fmt_percent(float("inf")), "N/A")
        self.assertEqual(_fmt_usd(""), "N/A")

        st = _street_table(
            {
                "has_street": True,
                "n_analysts": 0,
                "rows": [
                    {
                        "item": "Near-term sales growth",
                        "model": 0.12,
                        "street": 0.10,
                        "gap": 0.02,
                        "kind": "percent",
                        "tests": "Top-line | pace",
                    }
                ],
            }
        )
        self.assertIn("+2.0 pp", st)
        self.assertNotIn("0 analysts", st)
        self.assertIn(r"Top-line \| pace", st)

        kd_md = _key_data_markdown({"key_data": [{"label": "A | B", "value": "1 | 2"}]})
        self.assertIn(r"A \| B", kd_md)
        as_md = _assumption_table(
            {"assumptions": [{"item": "X", "value": "1", "justification": "a | b\nc", "source": "S"}]}
        )
        self.assertIn(r"a \| b c", as_md)
        self.assertEqual(
            _md_source({}, url="https://sec.gov/a(1)|b"),
            "[source](https://sec.gov/a%281%29%7Cb)",
        )

    def test_gui_newline_xss_stale_pdf_rebuild_and_js_null_guards(self):
        rendered = gui._render_memo_html(
            "[x](java\nscript:alert(1)) [y](java&#x0a;script:alert(2)) "
            "[ok](https://www.sec.gov/Archives/test.htm)"
        )
        self.assertNotIn("javascript", rendered.lower())
        self.assertNotIn("alert(1)", rendered.lower())
        self.assertNotIn("alert(2)", rendered.lower())
        self.assertIn('href="https://www.sec.gov/Archives/test.htm"', rendered)

        # /api/files/<name> rebuilds PDF when _memo.md is newer than _memo.pdf.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            md_path = tmp_dir / "TEST_2026-01-01_memo.md"
            pdf_path = tmp_dir / "TEST_2026-01-01_memo.pdf"
            pdf_path.write_bytes(b"%PDF-stale")
            old_ts = time.time() - 120
            os.utime(pdf_path, (old_ts, old_ts))
            md_path.write_text("## Executive summary\n\nFresh content.\n", encoding="utf-8")

            with patch.object(gui, "REPORTS_DIR", tmp_dir):
                client = gui.app.test_client()
                with client.get("/api/files/TEST_2026-01-01_memo.pdf") as resp:
                    self.assertEqual(resp.status_code, 200)
                    body_bytes = resp.data
                self.assertNotEqual(body_bytes, b"%PDF-stale")
                self.assertTrue(body_bytes.startswith(b"%PDF-"))

        # Static checks on JS/HTML fixes.
        root = Path(__file__).resolve().parents[1]
        charts_js = (root / "gui_static" / "charts.js").read_text(encoding="utf-8")
        self.assertIn("function finiteNum(", charts_js)
        self.assertNotIn("Number(point[key])", charts_js)
        self.assertNotIn("Number(point.low)", charts_js)
        app_js = (root / "gui_static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function fmtSignedPp(", app_js)
        self.assertIn("reportRequestId", app_js)
        index_html = (root / "gui_templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn("charts.js?v=research16", index_html)
        self.assertIn("app.js?v=research16", index_html)


class Group5SecurityGroundingLlmTests(unittest.TestCase):
    def test_web_research_tavily_first_party_redirect_ssrf_and_finnhub_header(self):
        domains = tavily_include_domains(["https://investor.apple.com"])
        self.assertLessEqual(len(domains), 40)
        self.assertEqual(domains[0], "apple.com")

        self.assertFalse(_usable_url("https://www.sec.gov/report.pdf#page=2"))
        self.assertFalse(_usable_url("httpbad://www.sec.gov/doc"))
        self.assertTrue(_usable_url("https://www.sec.gov/doc.htm#section1"))

        # Off-allowlist redirect must be blocked BEFORE requesting the redirect destination.
        seen_urls = []

        def fake_get(url, **kwargs):
            seen_urls.append(url)
            self.assertFalse(kwargs.get("allow_redirects", True))
            resp = MagicMock()
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            resp.status_code = 302
            resp.headers = {"Location": "https://evil.example.com/internal"}
            return resp

        with patch("equity_research.tools.web_research.requests.get", side_effect=fake_get):
            text = fetch_page_text("https://www.reuters.com/markets/test")
        self.assertEqual(text, "")
        self.assertEqual(seen_urls, ["https://www.reuters.com/markets/test"])

        # Streaming byte cap truncates oversized HTML responses cleanly.
        big_resp = MagicMock()
        big_resp.__enter__.return_value = big_resp
        big_resp.__exit__.return_value = False
        big_resp.status_code = 200
        big_resp.url = "https://www.reuters.com/markets/big"
        big_resp.headers = {"Content-Type": "text/html"}
        big_resp.encoding = "utf-8"
        big_resp.iter_content.return_value = [b"a" * 500_000] * 10
        with patch("equity_research.tools.web_research.requests.get", return_value=big_resp):
            body = fetch_page_text("https://www.reuters.com/markets/big")
        self.assertLessEqual(len(body), MAX_PAGE_BYTES)

        # Finnhub news sends X-Finnhub-Token header, never query token.
        news_resp = MagicMock()
        news_resp.raise_for_status.return_value = None
        news_resp.json.return_value = []
        with patch.dict(os.environ, {"FINNHUB_API_KEY": "fh_news_secret"}, clear=False), patch(
            "equity_research.tools.web_research.requests.get", return_value=news_resp
        ) as mock_get:
            _finnhub_news("AAPL")
        call_kwargs = mock_get.call_args.kwargs
        self.assertNotIn("token", call_kwargs.get("params") or {})
        self.assertEqual((call_kwargs.get("headers") or {}).get("X-Finnhub-Token"), "fh_news_secret")

    def test_grounding_invalid_ipv6_url_does_not_crash(self):
        self.assertEqual(hostname_of("https://[url]"), "")
        self.assertEqual(normalize_url("https://[url]#frag"), "https://[url]")
        self.assertTrue(has_blocked_link("See https://[url]", ["https://www.reuters.com/a"]))

    def test_llm_client_redaction_truncation_nested_session_and_gemini_list_error(self):
        scrubbed = redact_secrets(
            "tvly-dev-abcdef123456 https://finnhub.io/x?symbol=AAPL&token=fh_sec&api_key=k999 "
            "X-Finnhub-Token: fh_header_sec"
        )
        self.assertNotIn("abcdef123456", scrubbed)
        self.assertNotIn("fh_sec", scrubbed)
        self.assertNotIn("k999", scrubbed)
        self.assertNotIn("fh_header_sec", scrubbed)

        # Truncated outer JSON object must return None, NOT an inner dict.
        self.assertIsNone(
            parse_json_object('{"action": "reject", "nested": {"k": 1}, "reason": "cut off')
        )
        # Preamble prose with braces before valid JSON still parses.
        self.assertEqual(
            parse_json_object('Note {see Item 1A}: {"action": "pass"}'),
            {"action": "pass"},
        )

        # Nested different-provider session must NOT leak outer OpenAI key into Gemini.
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "sk-env-openai1234",
                "GEMINI_API_KEY": "",
                "GOOGLE_API_KEY": "",
                "LLM_PROVIDER": "openai",
            },
            clear=False,
        ):
            with llm_session(api_key="sk-outer-secret99", model="gpt-4o-mini", provider="openai"):
                with llm_session(provider="gemini"):
                    key, model, provider = resolve_llm()
                    self.assertEqual(provider, "gemini")
                    self.assertEqual(key, "")
                    self.assertTrue(model.startswith("gemini"))
                # Outer restored cleanly.
                k_out, m_out, p_out = resolve_llm()
                self.assertEqual(k_out, "sk-outer-secret99")
                self.assertEqual(p_out, "openai")

        # Explicit session model beats stale env LLM_PROVIDER.
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "sk-env-openai1234",
                "GEMINI_API_KEY": "AIzaSyEnvGemini999",
                "LLM_PROVIDER": "openai",
            },
            clear=False,
        ):
            with llm_session(model="gemini-2.5-flash"):
                key, model, provider = resolve_llm()
                self.assertEqual(provider, "gemini")
                self.assertEqual(key, "AIzaSyEnvGemini999")
                self.assertEqual(model, "gemini-2.5-flash")

        # Gemini list-wrapped error response unwrapped cleanly.
        resp = MagicMock()
        resp.status_code = 400
        resp.reason = "Bad Request"
        resp.text = ""
        resp.json.return_value = [{"error": {"message": "Unsupported temperature parameter"}}]
        self.assertIn("temperature", _response_error_blob(resp))
        self.assertIn("Unsupported temperature parameter", _error_from_response(resp, "gemini"))

    def test_test_tool_import_has_no_network_side_effect(self):
        root = str(Path(__file__).resolve().parents[1])
        if root not in sys.path:
            sys.path.insert(0, root)
        sys.modules.pop("test_tool", None)
        with patch("equity_research.tools.sec_api.fetch_latest_10k_text") as mock_fetch:
            importlib.import_module("test_tool")
            mock_fetch.assert_not_called()

    def test_second_pass_verification_catches(self):
        import json as _json
        import re as _re
        import zlib as _zlib

        from equity_research.tools.assumption_menus import _target_margin_and_cap
        from equity_research.tools.street import build_street_comparison

        # 1. PDF table body cells must NOT inherit dark BUY/SELL/NAVY masthead fill color.
        with tempfile.TemporaryDirectory() as tmp:
            pdf_out = Path(tmp) / "buy_table.pdf"
            write_memo_pdf(
                "## Table\n\n| Metric | Value |\n|---|---|\n| Row 1 | 100 |\n",
                pdf_out,
                identity={
                    "ticker": "TST",
                    "company_name": "Test Corp",
                    "rating": "BUY",
                    "price_target": 120.0,
                    "share_price": 90.0,
                    "upside": 0.333,
                },
            )
            streams = _re.findall(rb"stream\r?\n(.*?)\r?\nendstream", pdf_out.read_bytes(), _re.S)
            page_stream = _zlib.decompress(streams[0]).decode("latin-1", "replace")
            # BUY green (39, 103, 73 -> 0.1529 0.4039 0.2863 rg) must not paint table rows.
            table_start = page_stream.index("(Metric) Tj")
            self.assertNotIn("0.1529 0.4039 0.2863 rg", page_stream[table_start:])

        # 2. GUI JSON responses and sidecars sanitize NaN/Inf to RFC 8259 null.
        bad_state = {
            "ticker": "NAN",
            "calculated_dcf_value": float("nan"),
            "valuation_summary": {
                "valuation_date_inputs": {"share_price": float("nan"), "market_cap": float("inf")}
            },
        }
        summ = gui.summarize_state(bad_state)
        self.assertIsNone(summ["display_value"])
        self.assertIsNone(summ["model_value"])
        self.assertNotIn("NaN", _json.dumps(summ, allow_nan=False))

        # 3. sec_facts concept priority not stolen by out-of-range subsequent-event year.
        sec_payload = {
            "facts": {
                "us-gaap": {
                    "Revenues": {
                        "units": {
                            "USD": [
                                {"form": "10-K", "fp": "FY", "start": "2024-01-01", "end": "2024-12-31", "val": 1000.0, "filed": "2025-02-01"},
                                {"form": "10-K", "fp": "FY", "start": "2025-01-01", "end": "2025-12-31", "val": 1100.0, "filed": "2026-02-01"},
                            ]
                        }
                    },
                    "OperatingIncomeLoss": {
                        "units": {
                            "USD": [
                                {"form": "10-K", "fp": "FY", "start": "2024-01-01", "end": "2024-12-31", "val": 200.0, "filed": "2025-02-01"},
                                {"form": "10-K", "fp": "FY", "start": "2025-01-01", "end": "2025-12-31", "val": 220.0, "filed": "2026-02-01"},
                            ]
                        }
                    },
                    "LongTermDebtNoncurrent": {
                        "units": {
                            "USD": [
                                {"form": "10-K", "fp": "FY", "end": "2024-12-31", "val": 400.0, "filed": "2025-02-01"},
                                {"form": "10-K", "fp": "FY", "end": "2025-12-31", "val": 450.0, "filed": "2026-02-01"},
                            ]
                        }
                    },
                    "LongTermDebt": {
                        "units": {
                            "USD": [
                                {"form": "10-K", "fp": "FY", "end": "2024-12-31", "val": 500.0, "filed": "2025-02-01"},
                                {"form": "10-K", "fp": "FY", "end": "2025-12-31", "val": 550.0, "filed": "2026-02-01"},
                                {"form": "10-K", "fp": "FY", "end": "2026-01-20", "val": 600.0, "filed": "2026-02-01"},
                            ]
                        }
                    },
                    "LongTermDebtCurrent": {
                        "units": {
                            "USD": [
                                {"form": "10-K", "fp": "FY", "end": "2025-12-31", "val": 100.0, "filed": "2026-02-01"},
                            ]
                        }
                    },
                }
            }
        }
        sec_res = statements_from_companyfacts(sec_payload)
        self.assertEqual(sec_res["balance_sheet"]["Long Term Debt"][date(2025, 12, 31)], 450.0)
        self.assertEqual(sec_res["balance_sheet"]["Total Debt"][date(2025, 12, 31)], 550.0)

        # 4. market_api invalidates stale Update 5 sec_companyfacts cache lacking sec_schema_version >= 4.
        stale_sec = {
            "income_statement": {date(2025, 12, 31): {"Total Revenue": 100.0}},
            "balance_sheet": {},
            "cash_flow_statement": {},
            "ttm_financials": None,
            "statement_source": "sec_companyfacts",
            "info": {},
        }
        fresh_sec = {
            "income_statement": {date(2025, 9, 27): {"Total Revenue": 200.0}},
            "balance_sheet": {date(2025, 9, 27): {"Total Debt": 50.0}},
            "cash_flow_statement": {},
            "schema_version": 4,
        }
        empty_ticker = MagicMock()
        empty_ticker.info = {}
        empty_ticker.fast_info = None
        for attr in (
            "financials",
            "incomestmt",
            "income_stmt",
            "yearly_income_stmt",
            "balance_sheet",
            "balancesheet",
            "yearly_balance_sheet",
            "cash_flow",
            "cashflow",
            "yearly_cashflow",
            "quarterly_financials",
            "quarterly_income_stmt",
            "quarterly_balance_sheet",
            "quarterly_balancesheet",
        ):
            setattr(empty_ticker, attr, pd.DataFrame())
        for getter in ("get_income_stmt", "get_balance_sheet", "get_cash_flow"):
            setattr(empty_ticker, getter, MagicMock(return_value=pd.DataFrame()))
        with patch("equity_research.tools.market_api.cache_get", return_value=stale_sec), patch(
            "equity_research.tools.market_api.cache_set"
        ), patch("equity_research.tools.sec_api.resolve_listed_symbol", return_value="AAPL"), patch(
            "equity_research.tools.market_api.ticker_engine.Ticker", return_value=empty_ticker
        ), patch(
            "equity_research.tools.sec_facts.fetch_companyfacts_statements", return_value=fresh_sec
        ):
            refreshed = fetch_financial_statements("AAPL")
        self.assertIsNotNone(refreshed)
        self.assertEqual(refreshed.get("sec_schema_version"), 4)
        self.assertIn(date(2025, 9, 27), refreshed["income_statement"])

        # 5. NaN fallbacks in street.py, report_pack.py, assumption_menus.py, share_dilution.py.
        snap = extract_street_snapshot(
            {
                "forwardEps": float("nan"),
                "epsForward": 6.5,
                "trailingEps": float("nan"),
                "epsTrailingTwelveMonths": 5.2,
            }
        )
        self.assertEqual(snap["forward_eps"], 6.5)
        self.assertEqual(snap["trailing_eps"], 5.2)
        cmp = build_street_comparison(
            snapshot={"target_mean": float("nan"), "target_median": 120.0},
            model_price_target=130.0,
            model_year1_eps=6.0,
            model_growth=0.1,
        )
        self.assertEqual(cmp["rows"][0]["street"], 120.0)
        self.assertIsNone(cmp["target_mean"])

        rp = build_report_pack(
            {
                "ticker": "RPN",
                "market_info": {"currentPrice": float("nan"), "regularMarketPrice": 88.0, "marketCap": 1e9},
                "valuation_summary": {
                    "valuation_date_inputs": {
                        "share_price": float("nan"),
                        "total_debt": 0.0,
                        "cash_and_equivalents": 0.0,
                    }
                },
            }
        )
        self.assertEqual(rp["share_price"], 88.0)

        _tm, mcap, _bl = _target_margin_and_cap(
            {
                "ticker": "NANM",
                "market_info": {
                    "marketCap": float("nan"),
                    "currentPrice": float("nan"),
                    "regularMarketPrice": 150.0,
                    "sharesOutstanding": 100e6,
                },
                "income_statement": {date(2025, 12, 31): {"Total Revenue": 1000e6, "EBIT": 150e6}},
            }
        )
        self.assertAlmostEqual(mcap, 15e9)

        dil = resolve_diluted_shares(
            {"currentPrice": float("nan"), "regularMarketPrice": 100.0, "marketCap": 100e9, "sharesOutstanding": 500e6},
            {date(2025, 12, 31): {"Diluted Average Shares": 1020e6}},
        )
        self.assertAlmostEqual(dil["shares"], 1020e6, delta=1e3)
        self.assertIn("multiclass", dil["source"])

        # 6. quant.py live_info merge preserves existing valid market_info fields against None.
        fake_t = MagicMock()
        fake_t.info = {"beta": 1.1, "currentPrice": None, "sharesOutstanding": None}
        fake_t.history.return_value = pd.DataFrame()
        q_state = {
            "ticker": "OVW",
            "market_info": {"currentPrice": 150.0, "sharesOutstanding": 100e6, "sector": "Technology"},
            "income_statement": {
                date(2024, 12, 31): {"Total Revenue": 800e6, "EBIT": 100e6, "Interest Expense": 10e6},
                date(2025, 12, 31): {"Total Revenue": 1000e6, "EBIT": 120e6, "Interest Expense": 10e6},
            },
            "balance_sheet": {date(2025, 12, 31): {"Total Debt": 100e6, "Cash And Cash Equivalents": 50e6}},
            "cash_flow_statement": {},
        }
        with patch("equity_research.agents.quant.yf.Ticker", return_value=fake_t), patch(
            "equity_research.agents.quant.fetch_ten_year_treasury_yield", return_value=0.04
        ):
            q_ok = quant_analyst_node(q_state)
        self.assertGreater(q_ok["calculated_dcf_value"], 0.0)

        # 7. web_research handles lowercase redirect 'location' and 'content-type' headers.
        def fake_lower_redirect(url, **kwargs):
            r = MagicMock()
            r.__enter__.return_value = r
            r.__exit__.return_value = False
            if "step1" in url:
                r.status_code = 302
                r.headers = {"location": "https://www.reuters.com/step2"}
            else:
                r.status_code = 200
                r.url = url
                r.headers = {"content-type": "text/html; charset=utf-8"}
                r.encoding = "utf-8"
                r.iter_content.return_value = [b"<html><body><p>Reuters story body</p></body></html>"]
            return r

        with patch("equity_research.tools.web_research.requests.get", side_effect=fake_lower_redirect):
            body_redir = fetch_page_text("https://www.reuters.com/step1")
        self.assertIn("Reuters story body", body_redir)

        # 8. Nested different-provider llm_session isolates opaque outer keys written to os.environ.
        with patch.dict(
            os.environ,
            {"OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "GOOGLE_API_KEY": "", "LLM_PROVIDER": ""},
            clear=False,
        ):
            with llm_session(api_key="opaque-openai-proxy-key", provider="openai"):
                with llm_session(provider="gemini"):
                    inner_k, _inner_m, inner_p = resolve_llm()
                    self.assertEqual(inner_p, "gemini")
                    self.assertEqual(inner_k, "")
                outer_k, _outer_m, outer_p = resolve_llm()
                self.assertEqual(outer_p, "openai")
                self.assertEqual(outer_k, "opaque-openai-proxy-key")

        # 9. grounding normalize_url strips #fragment before trailing slash on invalid IPv6 fallback.
        self.assertEqual(normalize_url("https://[url]/#frag"), "https://[url]")

        # 10. independent_auditor aligns Street median 12-month target as well as mean.
        aligned_med, med_findings = align_memo_to_pack(
            "The Street median 12-month target is $110.00 versus model.",
            {"street": {"target_mean": None, "target_median": 145.0}},
        )
        self.assertIn("$145.00", aligned_med)
        self.assertTrue(med_findings)

    def test_clip_peer_selection_empty_harvest_and_pinned_compat(self):
        # Non-pinned run with present discovered_peers and empty candidates must clip invented peers
        # even when competitive.py overwrote competitor_tickers with those picks.
        empty_harvest_state = {
            "ticker": "AAPL",
            "competitor_tickers": ["FAKE", "INVENTED"],
            "discovered_peers": {"target": "AAPL", "candidates": [], "sources_used": []},
            "peer_selection": {"mode": "llm", "selected": ["FAKE", "INVENTED"]},
            "peer_comparison_matrix": {"target": "AAPL", "competitors": ["FAKE", "INVENTED"]},
        }
        fix, findings = clip_peer_selection(empty_harvest_state)
        self.assertIsNotNone(fix)
        self.assertEqual(fix["peer_selection"]["selected"], [])
        self.assertEqual(fix["peer_selection"]["auditor_clipped"], ["FAKE", "INVENTED"])
        self.assertEqual(fix["competitor_tickers"], [])
        self.assertEqual(fix["matrix"]["competitors"], [])
        self.assertEqual(findings[0]["code"], "INVENTED_PEER")

        # Empty harvest with empty selected should not raise a false finding.
        clean_empty_state = {
            "ticker": "AAPL",
            "competitor_tickers": None,
            "discovered_peers": {"target": "AAPL", "candidates": [], "sources_used": []},
            "peer_selection": {"mode": "llm", "selected": []},
        }
        self.assertEqual(clip_peer_selection(clean_empty_state), (None, []))

        # Pinned run with empty discovered_peers (normal aggregator output) trusts competitor_tickers.
        pinned_state = {
            "ticker": "AAPL",
            "competitor_tickers": ["MSFT", "GOOGL"],
            "discovered_peers": {"target": "AAPL", "candidates": [], "sources_used": []},
            "peer_selection": {"mode": "pinned", "selected": ["MSFT", "FAKE"]},
        }
        pinned_fix, pinned_findings = clip_peer_selection(pinned_state)
        self.assertIsNotNone(pinned_fix)
        self.assertEqual(pinned_fix["peer_selection"]["selected"], ["MSFT"])
        self.assertEqual(pinned_fix["peer_selection"]["auditor_clipped"], ["FAKE"])
        self.assertTrue(pinned_findings)

        pinned_ok = dict(pinned_state)
        pinned_ok["peer_selection"] = {"mode": "pinned", "selected": ["MSFT", "GOOGL"]}
        self.assertEqual(clip_peer_selection(pinned_ok), (None, []))

        # Synthetic unit-test compatibility: discovered_peers is None.
        compat_state = {
            "ticker": "AAPL",
            "competitor_tickers": None,
            "discovered_peers": None,
            "peer_selection": {"selected": ["MSFT"]},
        }
        self.assertEqual(clip_peer_selection(compat_state), (None, []))

        # Even when discovered_peers and competitor_tickers are None, target cannot be its own peer.
        self_peer_state = {
            "ticker": "AAPL",
            "competitor_tickers": None,
            "discovered_peers": None,
            "peer_selection": {"selected": ["AAPL", "MSFT"]},
        }
        self_fix, _ = clip_peer_selection(self_peer_state)
        self.assertIsNotNone(self_fix)
        self.assertEqual(self_fix["peer_selection"]["selected"], ["MSFT"])

    def test_cache_get_timezone_aware_stored_at(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "tz_cache.sqlite"
            with patch.dict(os.environ, {"CACHE_DB_PATH": str(db_path)}):
                cache_set("tz", "seed", {"ok": True})
                now_utc = datetime.now(timezone.utc)
                fresh_plus00 = (now_utc - timedelta(seconds=30)).isoformat(timespec="seconds")
                fresh_z = (now_utc - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
                fresh_minus5 = (
                    (now_utc - timedelta(seconds=30))
                    .astimezone(timezone(timedelta(hours=-5)))
                    .isoformat(timespec="seconds")
                )
                stale_minus5 = (
                    (now_utc - timedelta(hours=2))
                    .astimezone(timezone(timedelta(hours=-5)))
                    .isoformat(timespec="seconds")
                )
                conn = sqlite3.connect(db_path)
                try:
                    rows = [
                        ("tz:plus00", '{"v": 1}', fresh_plus00),
                        ("tz:zulu", '{"v": 2}', fresh_z),
                        ("tz:minus5_fresh", '{"v": 3}', fresh_minus5),
                        ("tz:minus5_stale", '{"v": 4}', stale_minus5),
                        ("tz:bad_ts", '{"v": 5}', "not-a-timestamp"),
                    ]
                    conn.executemany(
                        "INSERT OR REPLACE INTO cache (cache_key, payload, stored_at) VALUES (?, ?, ?)",
                        rows,
                    )
                    conn.commit()
                finally:
                    conn.close()

                self.assertEqual(cache_get("tz", "plus00", 300), {"v": 1})
                self.assertEqual(cache_get("tz", "zulu", 300), {"v": 2})
                self.assertEqual(cache_get("tz", "minus5_fresh", 300), {"v": 3})
                self.assertIsNone(cache_get("tz", "minus5_stale", 300))
                self.assertIsNone(cache_get("tz", "bad_ts", 300))

    def test_gui_dom_sanitization_defense_in_depth(self):
        # Valid Markdown tables (with alignment), links, autolinks, fenced code blocks, and '<' math survive cleanly.
        valid_md = (
            "## Summary\n\n"
            "P/S < 15x with [SEC filing](https://www.sec.gov/test?a=1&b=2 \"10-K\"), "
            "<https://sec.gov/auto>, and [jump](#appendix).\n\n"
            "| Metric | Value |\n"
            "| :--- | ---: |\n"
            "| Price | $100.00 |\n\n"
            "```python\n"
            "x = 1 < 2\n"
            "```\n\n"
            "![tracking](https://evil.test/pixel.png) ![bad](javascript:alert(1))\n"
        )
        rendered = gui._render_memo_html(valid_md)
        self.assertIn("<table>", rendered)
        self.assertIn("text-align: right", rendered)
        self.assertIn('class="language-python"', rendered)
        self.assertIn("P/S &lt; 15x", rendered)
        self.assertIn('href="https://www.sec.gov/test?a=1&amp;b=2"', rendered)
        self.assertIn('rel="noopener noreferrer"', rendered)
        self.assertIn('target="_blank"', rendered)
        self.assertIn('href="#appendix"', rendered)
        self.assertNotIn("<img", rendered.lower())
        self.assertNotIn("evil.test", rendered.lower())

        # Direct DOM sanitizer defense-in-depth blocks tags/attributes even without pre-escaping.
        hostile_html = (
            '<p onclick="alert(1)">Hello<!-- secret -->'
            '<script>alert("xss")</script>'
            '<svg onload="alert(2)"><animate onbegin="alert(3)"/></svg>'
            '<iframe srcdoc="<script>alert(4)</script>"></iframe>'
            '<style>body{display:none}</style>'
            '<a href="https://sec.gov/ok" onmouseover="alert(5)" style="color:red">ok</a>'
            '<a href="&amp;#106;avascript:alert(6)">dbl</a>'
            '<table><tr><td style="text-align:right;background:url(javascript:alert(7))">1</td></tr></table>'
            '<code class="evil language-json">{"a":1}</code>'
            '<marquee onmouseover="alert(8)">kept text</marquee></p>'
        )
        cleaned = gui._sanitize_rendered_html(hostile_html)
        for forbidden in (
            "<script",
            "<svg",
            "<iframe",
            "<style",
            "<marquee",
            "onclick",
            "onmouseover",
            "onload",
            "alert(",
            "secret",
            "background:url",
            "evil",
        ):
            self.assertNotIn(forbidden, cleaned.lower())
        self.assertIn('href="https://sec.gov/ok"', cleaned)
        self.assertIn('href="#"', cleaned)
        self.assertIn('class="language-json"', cleaned)
        self.assertIn("kept text", cleaned)

    def test_write_memo_pdf_realistic_multipage_geometry_and_cells(self):
        from fpdf import FPDF
        from fpdf.errors import FPDFException
        from equity_research.tools import pdf_memo

        pnl_rows = "\n".join(
            f"| {2025 + i} | {'Base' if i == 0 else 'High growth'} | ${120_000 + i * 10_000:,.1f}m | "
            f"${36_000 + i * 3_500:,.1f}m | {30.0 + i * 0.2:.1f}% | ${28_000 + i * 2_800:,.1f}m | "
            f"${14.0 + i * 1.4:.2f} | ${25_000 + i * 2_500:,.1f}m |"
            for i in range(11)
        )
        source_rows = "\n".join(
            [
                r"| 10-K filing | FY2025 Form 10-K \| Item 1, 1A, 7 | [SEC EDGAR \| AAPL](https://www.sec.gov/Archives/edgar/data/0000320193/aapl-2025.htm) | Financials and risk factors |",
                r"| Consensus | 42 analysts \| Mean PT $245.50 | [Yahoo Finance \| Analysis](https://finance.yahoo.com/quote/AAPL/analysis/) | Street benchmark |",
            ]
            * 8
        )
        bullets = "\n".join(
            f"- **Driver {i}:** Revenue expands {10 + i * 0.5:.1f}% with Δ margin +{i * 10} bps → WACC 8.5% (≥ g + 200 bps)."
            for i in range(1, 16)
        )
        memo = (
            "# Apple Inc. (AAPL)\n\n"
            "## Executive Summary\n\n"
            "> Model output only; ±15% convention.\n\n"
            f"{bullets}\n\n"
            "## Operating Forecast\n\n"
            "| Year | Stage | Revenue | EBIT | Margin | Net income | EPS | FCFF |\n"
            "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
            f"{pnl_rows}\n\n"
            "## Source Register\n\n"
            "| Input | What was used | Source | Used for |\n"
            "| --- | --- | --- | --- |\n"
            f"{source_rows}\n"
        )
        identity = {
            "company_name": "Apple Inc.",
            "ticker": "AAPL",
            "exchange": "NMS",
            "industry": "Consumer Electronics",
            "country": "United States",
            "rating": "BUY",
            "price_target": 265.40,
            "share_price": 212.10,
            "upside": 0.2513,
            "valuation_date": date(2026, 11, 29),
        }

        orig_multi_cell = FPDF.multi_cell
        fpdf_errors = []

        def spy_multi_cell(pdf_self, *args, **kwargs):
            try:
                return orig_multi_cell(pdf_self, *args, **kwargs)
            except FPDFException as exc:
                fpdf_errors.append(str(exc))
                raise

        orig_render_table = pdf_memo._render_table
        orig_write_wrapped = pdf_memo._write_wrapped
        in_table = [False]
        table_fallbacks = []

        def spy_render_table(pdf_obj, rows):
            in_table[0] = True
            try:
                return orig_render_table(pdf_obj, rows)
            finally:
                in_table[0] = False

        def spy_write_wrapped(pdf_obj, text, height):
            if in_table[0]:
                table_fallbacks.append(text)
            return orig_write_wrapped(pdf_obj, text, height)

        with tempfile.TemporaryDirectory() as tmp:
            out_pdf = Path(tmp) / "AAPL_multi.pdf"
            with patch.object(FPDF, "multi_cell", spy_multi_cell), patch.object(
                pdf_memo, "_render_table", spy_render_table
            ), patch.object(pdf_memo, "_write_wrapped", spy_write_wrapped):
                write_memo_pdf(memo, out_pdf, identity=identity)
            raw = out_pdf.read_bytes()

        self.assertEqual(fpdf_errors, [])
        self.assertEqual(table_fallbacks, [])
        streams = []
        for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.DOTALL):
            try:
                streams.append(zlib.decompress(match.group(1)).decode("latin-1", "replace"))
            except Exception:
                pass
        self.assertGreaterEqual(len(streams), 2)

        l_pt = 16 * 72 / 25.4
        r_pt = (215.9 - 16) * 72 / 25.4
        saw_escaped_pipe = False
        saw_page2_header = False
        for page_idx, stream in enumerate(streams, 1):
            for x_str, _y_str in re.findall(r"([-\d.]+)\s+([-\d.]+)\s+Td", stream):
                x_val = float(x_str)
                self.assertGreaterEqual(x_val, l_pt - 2.0)
                self.assertLessEqual(x_val, r_pt + 2.0)
            for x_str, _y_str, w_str, _h_str in re.findall(
                r"([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+re", stream
            ):
                x_val, w_val = float(x_str), float(w_str)
                self.assertGreaterEqual(x_val, l_pt - 2.0)
                self.assertLessEqual(x_val + w_val, r_pt + 2.0)
            buy_fills = re.findall(r"0\.15[23]\d*\s+0\.40[34]\d*\s+0\.28[67]\d*\s+rg", stream)
            if page_idx == 1:
                self.assertEqual(len(buy_fills), 1)
            else:
                self.assertEqual(len(buy_fills), 0)
                header_text = re.search(
                    r"([\d.]+)\s+([\d.]+)\s+Td.*?\(Equity Research  \|  AAPL\)", stream
                )
                header_rule = re.search(
                    r"45\.35\s+([\d.]+)\s+m\s+566\.65\s+([\d.]+)\s+l\s+S", stream
                )
                self.assertIsNotNone(header_text)
                self.assertIsNotNone(header_rule)
                # PDF Y axis increases upward, so the rule line must sit strictly below the header text.
                self.assertGreater(float(header_text.group(2)), float(header_rule.group(1)))
                saw_page2_header = True
            if "FY2025 Form 10-K | Item 1" in stream:
                saw_escaped_pipe = True
        self.assertTrue(saw_page2_header)
        self.assertTrue(saw_escaped_pipe)


if __name__ == "__main__":
    unittest.main()
