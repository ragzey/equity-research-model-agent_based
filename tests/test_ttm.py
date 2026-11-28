"""Unit tests for Trailing Twelve Months (TTM) income anchor and latest-Q balance snapshot."""

from __future__ import annotations

import unittest
from datetime import datetime
from unittest.mock import patch

from equity_research.agents.quant import extract_debt_and_cash, quant_analyst_node
from equity_research.graphs.defaults import initial_state
from equity_research.tools.firm_classifier import (
    calculate_revenue_cagr,
    classify_firm_and_adjust_assumptions,
    extract_operating_pnl_anchor,
)
from equity_research.tools.report_pack import build_report_pack
from equity_research.tools.ttm import (
    build_ttm_income_anchor,
    build_ttm_snapshot,
    extract_latest_quarterly_balance,
)


def _annual_income():
    return {
        datetime(2023, 12, 31): {
            "Total Revenue": 100.0,
            "Operating Income": 15.0,
            "Net Income": 10.0,
            "Interest Expense": -2.0,
            "Diluted EPS": 1.00,
        },
        datetime(2024, 12, 31): {
            "Total Revenue": 110.0,
            "Operating Income": 16.5,
            "Net Income": 11.0,
            "Interest Expense": -2.0,
            "Diluted EPS": 1.10,
        },
        datetime(2025, 12, 31): {
            "Total Revenue": 121.0,
            "Operating Income": 18.15,
            "Net Income": 12.1,
            "Interest Expense": -2.0,
            "Diluted EPS": 1.21,
        },
    }


def _quarterly_income_newer():
    # Q4 2025 + Q1–Q3 2026 (strictly newer than FY 2025-12-31)
    return {
        datetime(2025, 12, 31): {
            "Total Revenue": 32.0,
            "Operating Income": 5.0,
            "Net Income": 3.5,
            "Interest Expense": -0.5,
            "Diluted EPS": 0.35,
        },
        datetime(2026, 3, 31): {
            "Total Revenue": 35.0,
            "Operating Income": 6.0,
            "Net Income": 4.0,
            "Interest Expense": -0.5,
            "Diluted EPS": 0.40,
        },
        datetime(2026, 6, 30): {
            "Total Revenue": 38.0,
            "Operating Income": 7.0,
            "Net Income": 4.5,
            "Interest Expense": -0.5,
            "Diluted EPS": 0.45,
        },
        datetime(2026, 9, 30): {
            "Total Revenue": 45.0,
            "Operating Income": 9.0,
            "Net Income": 6.0,
            "Interest Expense": -0.5,
            "Diluted EPS": 0.60,
        },
    }


def _annual_balance():
    return {
        datetime(2025, 12, 31): {
            "Total Debt": 50.0,
            "Cash And Cash Equivalents": 10.0,
        }
    }


def _quarterly_balance_newer():
    return {
        datetime(2026, 6, 30): {
            "Total Debt": 45.0,
            "Cash And Cash Equivalents": 15.0,
        },
        datetime(2026, 9, 30): {
            "Total Debt": 40.0,
            "Cash And Cash Equivalents": 25.0,
        },
    }


class TtmBuilderTests(unittest.TestCase):
    def test_sums_four_newer_consecutive_quarters(self):
        anchor = build_ttm_income_anchor(_annual_income(), _quarterly_income_newer())
        self.assertIsNotNone(anchor)
        self.assertEqual(anchor["basis"], "ttm")
        self.assertEqual(anchor["period_label"], "TTM (ending 2026-09-30)")
        self.assertAlmostEqual(anchor["revenue"], 150.0)
        self.assertAlmostEqual(anchor["ebit"], 27.0)
        self.assertAlmostEqual(anchor["net_income"], 18.0)
        self.assertAlmostEqual(anchor["interest_expense"], 2.0)
        self.assertAlmostEqual(anchor["reported_eps"], 1.80)
        self.assertEqual(len(anchor["quarters_used"]), 4)

    def test_falls_back_when_fewer_than_four_quarters(self):
        partial = dict(list(_quarterly_income_newer().items())[:3])
        self.assertIsNone(build_ttm_income_anchor(_annual_income(), partial))

    def test_falls_back_when_newest_quarter_matches_annual_date(self):
        same_as_fy = {
            datetime(2025, 3, 31): {"Total Revenue": 28.0, "Operating Income": 4.0},
            datetime(2025, 6, 30): {"Total Revenue": 30.0, "Operating Income": 4.5},
            datetime(2025, 9, 30): {"Total Revenue": 31.0, "Operating Income": 4.65},
            datetime(2025, 12, 31): {"Total Revenue": 32.0, "Operating Income": 5.0},
        }
        self.assertIsNone(build_ttm_income_anchor(_annual_income(), same_as_fy))

    def test_falls_back_on_missing_quarter_gap(self):
        gapped = {
            datetime(2025, 6, 30): {"Total Revenue": 30.0, "Operating Income": 4.0},
            datetime(2026, 3, 31): {"Total Revenue": 35.0, "Operating Income": 6.0},
            datetime(2026, 6, 30): {"Total Revenue": 38.0, "Operating Income": 7.0},
            datetime(2026, 9, 30): {"Total Revenue": 45.0, "Operating Income": 9.0},
        }
        self.assertIsNone(build_ttm_income_anchor(_annual_income(), gapped))

    def test_latest_quarterly_balance_is_snapshot_not_sum(self):
        snapshot = extract_latest_quarterly_balance(
            _annual_balance(), _quarterly_balance_newer()
        )
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["as_of"], "2026-09-30")
        debt, cash, missing = extract_debt_and_cash(
            _annual_balance(), ttm_balance=snapshot
        )
        self.assertEqual(debt, 40.0)
        self.assertEqual(cash, 25.0)
        self.assertFalse(missing)

    def test_older_quarterly_balance_is_ignored(self):
        older_q = {
            datetime(2025, 9, 30): {
                "Total Debt": 99.0,
                "Cash And Cash Equivalents": 1.0,
            }
        }
        self.assertIsNone(
            extract_latest_quarterly_balance(_annual_balance(), older_q)
        )

    def test_partial_quarterly_balance_falls_back_field_by_field_to_annual(self):
        cash_only_q = {
            datetime(2026, 9, 30): {
                "Cash And Cash Equivalents": 25.0,
            }
        }
        snapshot = extract_latest_quarterly_balance(_annual_balance(), cash_only_q)
        self.assertIsNotNone(snapshot)
        debt, cash, missing = extract_debt_and_cash(
            _annual_balance(), ttm_balance=snapshot
        )
        # Must NOT zero out annual debt (50.0) just because quarterly row only had cash.
        self.assertEqual(debt, 50.0)
        self.assertEqual(cash, 25.0)
        self.assertFalse(missing)

        debt_only_q = {
            datetime(2026, 9, 30): {
                "Total Debt": 40.0,
            }
        }
        snapshot2 = extract_latest_quarterly_balance(_annual_balance(), debt_only_q)
        debt2, cash2, missing2 = extract_debt_and_cash(
            _annual_balance(), ttm_balance=snapshot2
        )
        self.assertEqual(debt2, 40.0)
        self.assertEqual(cash2, 10.0)
        self.assertFalse(missing2)


class TtmIntegrationTests(unittest.TestCase):
    def test_classifier_uses_ttm_margin_and_ps_while_keeping_annual_cagr(self):
        annual = _annual_income()
        ttm = build_ttm_snapshot(
            annual,
            _annual_balance(),
            _quarterly_income_newer(),
            _quarterly_balance_newer(),
        )
        annual_cagr = calculate_revenue_cagr(annual)
        classified = classify_firm_and_adjust_assumptions(
            1500.0,
            annual,
            {"sector": "Technology", "industry": "Software"},
            ttm_financials=ttm,
        )
        # Annual CAGR is still ~10% (100 -> 110 -> 121), unaffected by TTM.
        self.assertAlmostEqual(classified["historical_revenue_cagr"], annual_cagr, places=6)
        # Current margin and P/S reflect TTM (27 / 150 = 18%, 1500 / 150 = 10x).
        self.assertAlmostEqual(classified["current_operating_margin"], 27.0 / 150.0)
        self.assertAlmostEqual(classified["price_to_sales"], 10.0)

    def test_anchor_falls_back_cleanly_without_ttm(self):
        anchor = extract_operating_pnl_anchor(_annual_income(), ttm_financials=None)
        self.assertEqual(anchor["basis"], "annual")
        self.assertAlmostEqual(anchor["revenue"], 121.0)

    @patch("equity_research.agents.quant.fetch_ten_year_treasury_yield", return_value=0.045)
    def test_quant_and_report_pack_apply_ttm_and_disclose_basis(self, _rf):
        annual = _annual_income()
        bal = _annual_balance()
        ttm = build_ttm_snapshot(
            annual, bal, _quarterly_income_newer(), _quarterly_balance_newer()
        )
        state = initial_state("TEST", "2026")
        state.update(
            {
                "income_statement": annual,
                "balance_sheet": bal,
                "ttm_financials": ttm,
                "market_info": {
                    "longName": "Test Corp",
                    "sector": "Technology",
                    "industry": "Software",
                    "currentPrice": 150.0,
                    "sharesOutstanding": 10.0,
                    "beta": 1.1,
                },
                "is_math_verified": True,
            }
        )
        result = quant_analyst_node(state)
        summary = result["valuation_summary"]
        applied = summary["applied_dcf_assumptions"]
        inputs = summary["valuation_date_inputs"]

        self.assertAlmostEqual(applied["base_revenue"], 150.0)
        self.assertAlmostEqual(applied["base_ebit"], 27.0)
        self.assertEqual(applied["base_period"], "TTM (ending 2026-09-30)")
        self.assertEqual(applied["base_period_basis"], "ttm")
        self.assertAlmostEqual(inputs["total_debt"], 40.0)
        self.assertAlmostEqual(inputs["cash_and_equivalents"], 25.0)
        self.assertEqual(inputs["balance_sheet_basis"], "Latest quarter (2026-09-30)")

        state.update(result)
        pack = build_report_pack(state)
        self.assertEqual(pack["pnl_forecast"][0]["year"], "TTM (ending 2026-09-30)")
        baseline_row = next(
            row for row in pack["assumptions"] if row["item"] == "Operating baseline"
        )
        self.assertEqual(baseline_row["value"], "TTM (ending 2026-09-30)")
        self.assertIn("Latest quarter (2026-09-30)", baseline_row["justification"])


if __name__ == "__main__":
    unittest.main()
