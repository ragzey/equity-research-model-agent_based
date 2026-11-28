"""Regression tests for the 22 full-codebase audit bug fixes."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import gui
import main as cli_main
from equity_research.agents.assumption_auditor import assumption_auditor_node
from equity_research.agents.competitive import _as_margin as comp_as_margin
from equity_research.agents.independent_auditor import (
    _replace_heading_block,
    align_memo_to_pack,
    independent_auditor_node,
    novel_tickers,
)
from equity_research.agents.industry_macro import _novel_caps
from equity_research.agents.quant import extract_debt_and_cash, quant_analyst_node
from equity_research.graphs.defaults import initial_state
from equity_research.tools.assumption_menus import stable_sales_to_capital_for_label
from equity_research.tools.bond_identifiers import extract_bond_isins, is_valid_cusip
from equity_research.tools.finnhub_bond import _years_to_maturity
from equity_research.tools.firm_classifier import classify_firm_and_adjust_assumptions
from equity_research.tools.market_api import _INCOME_ATTRS, _frame_to_dict
from equity_research.tools.operating_cycle import measure_operating_cycle
from equity_research.tools.operating_scenarios import build_operating_scenarios
from equity_research.tools.pdf_memo import _latin, write_memo_pdf
from equity_research.tools.qual_to_quant import _as_margin as q2q_as_margin
from equity_research.tools.sec_api import extract_sec_section, resolve_listed_symbol
from equity_research.tools.sec_facts import statements_from_companyfacts
from equity_research.tools.share_dilution import measure_share_dilution
from equity_research.utils.grounding import url_on_ledger
from equity_research.utils.llm_client import llm_session, parse_json_object, resolve_llm


class Group1ValuationAndScenarioFixTests(unittest.TestCase):
    def test_peer_margin_sub_one_percent_not_scaled_100x(self):
        self.assertAlmostEqual(q2q_as_margin(0.80), 0.0080)
        self.assertAlmostEqual(q2q_as_margin(-0.22), -0.0022)
        self.assertAlmostEqual(comp_as_margin(0.50), 0.0050)

    def test_high_growth_small_cap_profitable_margin_respects_12pct_floor(self):
        income = {
            "Total Revenue": {date(2023, 12, 31): 500_000_000, date(2025, 12, 31): 750_000_000},
            "EBIT": {date(2023, 12, 31): 1_000_000, date(2025, 12, 31): 1_500_000},
        }
        res = classify_firm_and_adjust_assumptions(
            1_000_000_000.0, income, {"sector": "Technology", "industry": "Software"}
        )
        self.assertEqual(res["firm_type"], "High-Growth Small-Cap")
        self.assertEqual(res["terminal_margin"], 0.12)

    def test_light_stc_never_below_baseline_and_scenarios_do_not_invert(self):
        self.assertGreaterEqual(
            stable_sales_to_capital_for_label("light", 1.3, 2.0),
            stable_sales_to_capital_for_label("base", 1.3, 2.0),
        )
        # Reviewer rejected consensus-blended base rate (0.16) back to historical CAGR (0.10).
        state = {
            "ticker": "TEST",
            "dcf_overrides": {
                "architect_menus": {
                    "high_growth_rate": {"low": 0.08, "base": 0.16, "high": 0.20},
                    "high_growth_years": {"compress": 3, "base": 5, "extend": 7},
                    "terminal_growth_rate": {"low": 0.015, "base": 0.025, "high": 0.035},
                    "terminal_margin": {"baseline": 0.18, "proposed": 0.18},
                    "sales_to_capital": {"heavy": 1.2, "base": 1.3, "fade": 1.65, "harvest": 2.0},
                },
                "architect_allowed": {
                    "high_growth_rate": ["base"],
                    "high_growth_years": ["base", "extend"],
                    "terminal_growth_rate": ["base"],
                    "terminal_margin": ["baseline"],
                    "sales_to_capital": ["base", "fade", "harvest"],
                },
                "architect_choices": {"sales_to_capital": "fade"},
            },
            "valuation_summary": {
                "cost_of_equity": 0.10,
                "firm_classification": {"firm_type": "Scale-up High-Growth", "stable_sales_to_capital": 2.0},
                "valuation_date_inputs": {
                    "shares_outstanding": 100.0,
                    "total_debt": 0.0,
                    "cash_and_equivalents": 50.0,
                    "risk_free_rate": 0.04,
                },
                "applied_dcf_assumptions": {
                    "base_revenue": 1000.0,
                    "base_ebit": 150.0,
                    "sales_to_capital": 1.65,
                    "stable_sales_to_capital": 2.0,
                    "high_growth_rate": 0.10,
                    "high_growth_years": 5,
                    "transition_years": 5,
                    "terminal_margin": 0.18,
                    "terminal_growth_rate": 0.025,
                },
                "dcf": {"wacc_applied": 0.09, "terminal_wacc_applied": 0.085},
            },
        }
        scenarios = build_operating_scenarios(state)
        self.assertIsNotNone(scenarios)
        bear_dcf = scenarios["cases"]["bear"]["dcf_per_share"]
        base_dcf = scenarios["cases"]["base"]["dcf_per_share"]
        bull_dcf = scenarios["cases"]["bull"]["dcf_per_share"]
        self.assertLessEqual(bear_dcf, base_dcf + 1e-6)
        self.assertGreaterEqual(bull_dcf + 1e-6, base_dcf)

    def test_lease_debt_with_nan_interest_and_partial_quarterly_debt(self):
        balance = {
            "Current Debt": {date(2025, 12, 31): 1_000_000_000.0},
            "Long Term Debt": {date(2025, 12, 31): 5_000_000_000.0},
            "Cash And Cash Equivalents": {date(2025, 12, 31): 500_000_000.0},
        }
        q_balance = {
            "as_of": "2026-03-31",
            "row": {"current debt": 1_100_000_000.0, "long term debt": float("nan")},
        }
        debt, cash, _ = extract_debt_and_cash(balance, ttm_balance=q_balance)
        self.assertEqual(debt, 6_000_000_000.0)
        self.assertEqual(cash, 500_000_000.0)

        state = {
            "ticker": "LEASE",
            "market_info": {
                "currentPrice": 50.0,
                "sharesOutstanding": 100_000_000,
                "beta": 1.0,
                "sector": "Technology",
            },
            "income_statement": {
                "Total Revenue": {date(2024, 12, 31): 800_000_000, date(2025, 12, 31): 1_000_000_000},
                "EBIT": {date(2024, 12, 31): 150_000_000, date(2025, 12, 31): 200_000_000},
                "Interest Expense": {date(2025, 12, 31): float("nan")},
            },
            "balance_sheet": balance,
            "cash_flow_statement": {},
        }
        with patch("equity_research.agents.quant.fetch_ten_year_treasury_yield", return_value=0.04):
            out = quant_analyst_node(state)
        self.assertEqual(
            out["valuation_summary"]["cost_of_debt"]["details"]["synthetic_rating"],
            "AAA",
        )

    def test_sbc_ratio_uses_matching_annual_revenue_and_zero_inventory_keeps_ccc(self):
        income = {
            date(2025, 12, 31): {
                "Total Revenue": 1_000_000_000.0,
                "EBIT": 200_000_000.0,
            },
            date(2024, 12, 31): {
                "Total Revenue": 800_000_000.0,
                "EBIT": 150_000_000.0,
            },
        }
        cf = {date(2025, 12, 31): {"Stock Based Compensation": 60_000_000.0}}
        # Pass higher TTM base_revenue (1.5B); SBC ratio should still use 1.0B annual revenue = 6%.
        dilution = measure_share_dilution(
            income,
            cf,
            base_revenue=1_500_000_000.0,
            base_ebit=300_000_000.0,
            market_cap=10_000_000_000.0,
            share_info={"shares": 100.0, "basic_shares": 100.0, "overhang_pct": 0.0, "source": "yahoo_basic_sharesOutstanding"},
        )
        self.assertAlmostEqual(dilution["sbc_to_revenue"], 0.06, places=4)

        bs = {
            date(2025, 12, 31): {
                "Accounts Receivable": 100_000_000.0,
                "Inventory": 0.0,
                "Accounts Payable": 50_000_000.0,
            }
        }
        cycle = measure_operating_cycle(income, bs)
        self.assertIsNotNone(cycle["ccc_days"])
        self.assertEqual(cycle["dio_days"], 0.0)


class Group2DataIngestionFixTests(unittest.TestCase):
    def test_market_api_excludes_quarterlies_from_annual_and_rejects_all_nan(self):
        for attr in _INCOME_ATTRS:
            self.assertNotIn("quarter", attr)
        df = pd.DataFrame({"2025-12-31": [float("nan"), float("nan")]}, index=["Total Revenue", "EBIT"])
        self.assertIsNone(_frame_to_dict(df))

    def test_sec_facts_filters_q4_footnotes_and_prefers_recent_concepts(self):
        payload = {
            "facts": {
                "us-gaap": {
                    # Legacy discontinued concept has MORE rows (5 old years) than active concept (2 recent years).
                    "SalesRevenueNet": {
                        "units": {
                            "USD": [
                                {"form": "10-K", "fp": "FY", "fy": y, "val": 50.0, "filed": f"{y+1}-02-01"}
                                for y in (2013, 2014, 2015, 2016, 2017)
                            ]
                        }
                    },
                    "RevenueFromContractWithCustomerExcludingAssessedTax": {
                        "units": {
                            "USD": [
                                {
                                    "form": "10-K",
                                    "fp": "FY",
                                    "fy": 2024,
                                    "start": "2024-01-01",
                                    "end": "2024-12-31",
                                    "val": 1000.0,
                                    "filed": "2025-02-15",
                                },
                                {
                                    "form": "10-K",
                                    "fp": "FY",
                                    "fy": 2025,
                                    "start": "2025-01-01",
                                    "end": "2025-12-31",
                                    "val": 1200.0,
                                    "filed": "2026-02-15",
                                },
                                # Trailing 3-month Q4 footnote inside the same 10-K!
                                {
                                    "form": "10-K",
                                    "fp": "FY",
                                    "fy": 2025,
                                    "frame": "CY2025Q4",
                                    "start": "2025-10-01",
                                    "end": "2025-12-31",
                                    "val": 320.0,
                                    "filed": "2026-02-15",
                                },
                            ]
                        }
                    },
                    "OperatingIncomeLoss": {
                        "units": {
                            "USD": [
                                {"form": "10-K", "fp": "FY", "fy": 2024, "start": "2024-01-01", "end": "2024-12-31", "val": 200.0, "filed": "2025-02-15"},
                                {"form": "10-K", "fp": "FY", "fy": 2025, "start": "2025-01-01", "end": "2025-12-31", "val": 250.0, "filed": "2026-02-15"},
                            ]
                        }
                    },
                    "CashAndCashEquivalentsAtCarryingValue": {
                        "units": {
                            "USD": [
                                {"form": "10-K", "fp": "FY", "fy": 2025, "end": "2025-12-31", "val": 500.0, "filed": "2026-02-15"},
                                # Mid-year footnote instant inside the same 10-K must not overwrite year-end cash.
                                {"form": "10-K", "fp": "FY", "fy": 2025, "frame": "CY2025Q2I", "end": "2025-06-30", "val": 120.0, "filed": "2026-02-15"},
                                {"form": "10-K", "fp": "FY", "fy": 2025, "end": "2025-03-31", "val": 90.0, "filed": "2026-02-15"},
                            ]
                        }
                    },
                }
            }
        }
        out = statements_from_companyfacts(payload)
        self.assertIsNotNone(out)
        self.assertEqual(out["fiscal_years"], [2024, 2025])
        self.assertEqual(out["income_statement"]["Total Revenue"][date(2025, 12, 31)], 1200.0)
        self.assertEqual(out["balance_sheet"]["Cash And Cash Equivalents"][date(2025, 12, 31)], 500.0)

    def test_short_company_names_and_10k_heading_anchoring(self):
        sec_map = {"0": {"ticker": "INTC", "title": "INTEL CORP", "cik_str": 50863}}
        self.assertEqual(resolve_listed_symbol("Intel", sec_map), "INTC")
        self.assertEqual(resolve_listed_symbol("Adobe", {}), "ADBE")

        doc = (
            "Forward-looking note: See Item 7 for liquidity details.\n"
            + ("Intro prose. " * 250)
            + "\nITEM 7. MANAGEMENT'S DISCUSSION AND ANALYSIS\n"
            + ("Real MD&A discussion of revenue and margins. " * 100)
            + "\nITEM 7A. QUANTITATIVE AND QUALITATIVE DISCLOSURES\n"
        )
        sec = extract_sec_section(doc, "7")
        self.assertIsNotNone(sec)
        self.assertTrue(sec.startswith("ITEM 7."))
        self.assertIn("Real MD&A discussion", sec)

    def test_cusip_validation_and_matured_bonds_rejected(self):
        self.assertTrue(is_valid_cusip("037833100"))
        self.assertFalse(is_valid_cusip("037833109"))
        self.assertEqual(
            extract_bond_isins("Senior notes due 2029 CUSIP 037833109"),
            [],
        )
        self.assertIsNone(_years_to_maturity("2020-01-01"))


class Group3DeskAuditorAndPdfFixTests(unittest.TestCase):
    @patch("equity_research.agents.assumption_auditor.chat_json", return_value=None)
    def test_assumption_auditor_preserves_reviewer_rejections(self, _mock_chat):
        state = initial_state("TJX", "2026")
        state.update(
            {
                "income_statement": {
                    datetime(2024, 12, 31): {"Total Revenue": 50e9, "Operating Income": 5e9},
                    datetime(2025, 12, 31): {"Total Revenue": 53e9, "Operating Income": 5.3e9},
                },
                "peer_metadata": {"TJX": {"market_cap": 150e9, "sector": "Consumer Cyclical"}},
                "dcf_overrides": {
                    "architect_choices": {"terminal_margin": "baseline", "high_growth_rate": "base"},
                    "decisions": [
                        {"key": "terminal_margin", "action": "reject", "reason": "Reviewer vetoed moat lift."},
                        {"key": "high_growth_rate", "action": "accept", "reason": "In line."},
                    ],
                    "terminal_margin": 0.10,
                    "company_specific_risk_premium": 0.0,
                    "high_growth_years": 3,
                    "high_growth_rate": 0.06,
                    "terminal_growth_rate": 0.025,
                    "sales_to_capital": 2.2,
                    "desk_mode": "llm",
                },
            }
        )
        res = assumption_auditor_node(state)
        by_key = {row["key"]: row for row in res["dcf_overrides"]["decisions"]}
        self.assertEqual(by_key["terminal_margin"]["action"], "reject")
        self.assertIn("Reviewer vetoed", by_key["terminal_margin"]["reason"])

    @patch("equity_research.agents.independent_auditor.write_memo_pdf", return_value=None)
    @patch("equity_research.agents.independent_auditor.chat_json")
    def test_memo_auditor_preserves_tables_terminal_wacc_and_handles_financials(self, mock_chat, _pdf):
        memo = (
            "### Company products\n\n"
            "| Driver | View |\n|---|---|\n| Mix | rising |\n\n"
            "Old narrative.\n\n### Next section\n\nBody.\n"
        )
        replaced = _replace_heading_block(memo, "### Company products", r"New narrative with \Delta path.")
        self.assertIn("| Mix | rising |", replaced)
        self.assertIn(r"New narrative with \Delta path.", replaced)

        aligned, findings = align_memo_to_pack(
            "Terminal WACC of 7.85% and bear-case 12-month price target of $85.00.",
            {"wacc": 0.09, "price_target_12m": 110.0},
        )
        self.assertIn("7.85%", aligned)
        self.assertIn("$85.00", aligned)
        self.assertEqual(findings, [])

        mock_chat.return_value = {"quant": {"action": "pass", "issues": []}}
        bank_state = initial_state("JPM", "2026")
        bank_state["is_financial"] = True
        bank_state["valuation_method"] = "unsupported_financial"
        out = independent_auditor_node(bank_state)
        self.assertEqual(out["audit_report"]["agents"]["quant"]["findings"], [])

    def test_acronyms_and_pdf_unicode_clean(self):
        self.assertEqual(novel_tickers("TTM revenue and SBC per RSU affect EPS and ROIC.", {"AAPL"}), [])
        self.assertEqual(_novel_caps("TTM revenue and SBC per RSU affect EPS and ROIC.", {"AAPL"}), [])

        cleaned = _latin("Rf − 50bp → ΔRevenue ≥ 0")
        self.assertNotIn("?", cleaned)
        self.assertIn("->", cleaned)
        self.assertIn("Delta Revenue", cleaned)

        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "test.pdf"
            write_memo_pdf("# Note\n\nKey `high_growth_rate` and `dcf_heavy`.\n", pdf_path)
            self.assertTrue(pdf_path.is_file())


class Group4ClientGroundingAndGuiFixTests(unittest.TestCase):
    @patch.dict(
        os.environ,
        {"OPENAI_API_KEY": "sk-testopenai123", "GEMINI_API_KEY": "", "GOOGLE_API_KEY": "", "LLM_PROVIDER": "gemini"},
        clear=False,
    )
    def test_env_key_does_not_leak_openai_secret_to_gemini_and_nested_session_works(self):
        key, _model, provider = resolve_llm()
        self.assertEqual(provider, "gemini")
        self.assertEqual(key, "")

        with llm_session(api_key="sk-outer", model="gpt-4o-mini"):
            with llm_session(api_key="sk-inner", model="gpt-4o-mini"):
                k_in, _, p_in = resolve_llm()
                self.assertEqual(k_in, "sk-inner")
                self.assertEqual(p_in, "openai")

        parsed = parse_json_object('Note {see Item 1A}: ```json\n{"action": "pass"}\n```')
        self.assertEqual(parsed, {"action": "pass"})

    def test_url_grounding_exact_match_and_gui_html_sanitization(self):
        from equity_research.tools.cache import _INITIALIZED_DBS, cache_get, cache_set
        from equity_research.tools.operating_scenarios import _relative_price

        self.assertFalse(
            url_on_ledger("https://reuters.com/2026/invented-story", ["https://reuters.com"])
        )
        self.assertTrue(
            url_on_ledger("https://www.reuters.com/tech/ai/", ["https://reuters.com/tech/ai"])
        )
        html = gui._render_memo_html(
            "P/S < 15x <https://sec.gov/test> <img src=x onerror=alert(1)> "
            "<svg/onload=alert(1) [bad](&#106;avascript:alert(1)) [d](data:text/html,hi)"
        )
        self.assertNotIn("<img", html)
        self.assertNotIn("<svg", html)
        self.assertNotIn("javascript", html.lower())
        self.assertNotIn("&#106;", html.lower())
        self.assertNotIn("data:text/html", html.lower())
        self.assertIn('href="https://sec.gov/test"', html)
        self.assertEqual(cli_main._normalize_symbols(["MSFT,GOOGL", "AMZN"]), ["MSFT", "GOOGL", "AMZN"])

        # Negative implied equity value from high debt floors at 0.0 to match report_pack.
        rel_state = {
            "ticker": "DEBT",
            "peer_comparison_matrix": {
                "target": "DEBT",
                "competitors": ["PEER"],
                "peer_medians": {"ev_to_ebitda": 5.0},
                "metrics": {"DEBT": {"ev_to_ebitda": 10.0, "ebitda": 100.0}},
            },
        }
        rel_inputs = {
            "market_cap": 200.0,
            "total_debt": 900.0,
            "cash_and_equivalents": 50.0,
            "shares_outstanding": 100.0,
        }
        self.assertEqual(_relative_price(rel_state, rel_inputs), 0.0)

        # Cache initializes once per DB file and recovers cleanly if recreated at the same path.
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "cache.sqlite"
            with patch.dict(os.environ, {"CACHE_DB_PATH": str(db_file)}, clear=False):
                cache_set("ns", "k1", {"v": 1})
                self.assertIn(str(db_file.resolve()), _INITIALIZED_DBS)
                self.assertEqual(cache_get("ns", "k1", 60), {"v": 1})
                db_file.unlink()
                cache_set("ns", "k2", {"v": 2})
                self.assertEqual(cache_get("ns", "k2", 60), {"v": 2})


if __name__ == "__main__":
    unittest.main()
