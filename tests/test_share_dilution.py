"""Tests for diluted share resolution, SBC burden, buybacks, and memo disclosures."""

from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import patch

from equity_research.agents.post_quant_reviewer import post_quant_reviewer_node
from equity_research.agents.quant import quant_analyst_node
from equity_research.tools.report_pack import build_report_pack
from equity_research.tools.sec_facts import statements_from_companyfacts
from equity_research.tools.share_dilution import (
    measure_share_dilution,
    resolve_diluted_shares,
)


class ResolveDilutedSharesTests(unittest.TestCase):
    def test_prefers_latest_quarter_diluted_shares_over_basic(self):
        info = {"sharesOutstanding": 100_000_000, "currentPrice": 50.0}
        income = {
            "Total Revenue": {date(2025, 12, 31): 1_000_000_000},
            "Diluted Average Shares": {date(2025, 12, 31): 103_000_000},
        }
        ttm = {
            "income_anchor": {
                "diluted_shares": 106_000_000,
                "basis": "ttm",
            }
        }
        result = resolve_diluted_shares(info, income, ttm_financials=ttm, share_price=50.0)
        self.assertEqual(result["shares"], 106_000_000.0)
        self.assertEqual(result["basic_shares"], 100_000_000.0)
        self.assertAlmostEqual(result["overhang_pct"], 0.06, places=5)
        self.assertEqual(result["source"], "latest_quarter_diluted_average_shares")

    def test_uses_annual_statement_diluted_shares_when_no_ttm(self):
        info = {"sharesOutstanding": 100_000_000}
        income = {
            "Total Revenue": {date(2025, 12, 31): 1_000_000_000},
            "Diluted Average Shares": {date(2025, 12, 31): 104_000_000},
        }
        result = resolve_diluted_shares(info, income)
        self.assertEqual(result["shares"], 104_000_000.0)
        self.assertAlmostEqual(result["overhang_pct"], 0.04, places=5)
        self.assertEqual(result["source"], "annual_diluted_average_shares")

    def test_uses_implied_shares_when_consistent_with_market_cap(self):
        # Multi-class company: implied shares > 1.35x single-class shares, matches marketCap/price.
        info = {
            "sharesOutstanding": 100_000_000,
            "impliedSharesOutstanding": 160_000_000,
            "marketCap": 8_000_000_000,
            "currentPrice": 50.0,
        }
        income = {
            "Diluted Average Shares": {date(2025, 12, 31): 164_000_000},
        }
        result = resolve_diluted_shares(info, income, share_price=50.0)
        self.assertEqual(result["shares"], 164_000_000.0)
        # Overhang is measured against all-class baseline (160M), not single-class 100M.
        self.assertEqual(result["basic_shares"], 160_000_000.0)
        self.assertAlmostEqual(result["overhang_pct"], 0.025, places=5)
        self.assertEqual(result["source"], "annual_diluted_average_shares")

        result_no_stmt = resolve_diluted_shares(info, None, share_price=50.0)
        self.assertEqual(result_no_stmt["shares"], 160_000_000.0)
        self.assertEqual(result_no_stmt["overhang_pct"], 0.0)
        self.assertEqual(result_no_stmt["source"], "yahoo_impliedSharesOutstanding_multiclass")

    def test_ignores_stale_presplit_statement_shares(self):
        info = {"sharesOutstanding": 100_000_000, "currentPrice": 50.0}
        income = {
            "Total Revenue": {date(2025, 12, 31): 1_000_000_000},
            "Diluted Average Shares": {date(2025, 12, 31): 500_000_000},
        }
        result = resolve_diluted_shares(info, income, share_price=50.0)
        self.assertEqual(result["shares"], 100_000_000.0)
        self.assertEqual(result["overhang_pct"], 0.0)
        self.assertEqual(result["source"], "yahoo_basic_sharesOutstanding")


class MeasureShareDilutionTests(unittest.TestCase):
    def test_flags_high_sbc_net_diluter(self):
        income = {
            "Diluted Average Shares": {
                date(2022, 12, 31): 100_000_000,
                date(2023, 12, 31): 104_000_000,
                date(2024, 12, 31): 108_160_000,
                date(2025, 12, 31): 112_486_400,
            }
        }
        cash_flow = {
            "Stock Based Compensation": {date(2025, 12, 31): 120_000_000},
            "Repurchase Of Capital Stock": {date(2025, 12, 31): -20_000_000},
        }
        share_info = {
            "shares": 112_486_400.0,
            "basic_shares": 108_000_000.0,
            "overhang_pct": 0.041541,
            "source": "annual_diluted_average_shares",
        }
        metrics = measure_share_dilution(
            income,
            cash_flow,
            base_revenue=1_000_000_000.0,
            base_ebit=150_000_000.0,
            market_cap=5_000_000_000.0,
            share_info=share_info,
        )
        self.assertAlmostEqual(metrics["sbc_to_revenue"], 0.12, places=4)
        self.assertAlmostEqual(metrics["sbc_to_ebit"], 0.80, places=4)
        self.assertTrue(metrics["high_sbc_flag"])
        self.assertFalse(metrics["buybacks_cover_sbc"])
        self.assertAlmostEqual(metrics["net_share_cagr"], 0.04, places=3)
        self.assertEqual(metrics["dilution_regime"], "net_diluter")

    def test_identifies_net_repurchaser_covering_sbc(self):
        income = {
            "Diluted Average Shares": {
                date(2022, 12, 31): 100_000_000,
                date(2023, 12, 31): 97_000_000,
                date(2024, 12, 31): 94_090_000,
                date(2025, 12, 31): 91_267_300,
            }
        }
        cash_flow = {
            "Stock Based Compensation": {date(2025, 12, 31): 40_000_000},
            "Repurchase Of Capital Stock": {date(2025, 12, 31): -250_000_000},
        }
        share_info = {
            "shares": 91_267_300.0,
            "basic_shares": 90_000_000.0,
            "overhang_pct": 0.014081,
            "source": "annual_diluted_average_shares",
        }
        metrics = measure_share_dilution(
            income,
            cash_flow,
            base_revenue=2_000_000_000.0,
            base_ebit=500_000_000.0,
            market_cap=10_000_000_000.0,
            share_info=share_info,
        )
        self.assertAlmostEqual(metrics["sbc_to_revenue"], 0.02, places=4)
        self.assertFalse(metrics["high_sbc_flag"])
        self.assertTrue(metrics["buybacks_cover_sbc"])
        self.assertAlmostEqual(metrics["buyback_yield"], 0.025, places=4)
        self.assertAlmostEqual(metrics["net_share_cagr"], -0.03, places=3)
        self.assertEqual(metrics["dilution_regime"], "net_repurchaser")

    def test_skips_cagr_on_unadjusted_split_jump(self):
        income = {
            "Diluted Average Shares": {
                date(2023, 12, 31): 100_000_000,
                date(2024, 12, 31): 200_000_000,
            }
        }
        metrics = measure_share_dilution(
            income,
            {},
            base_revenue=1_000_000_000.0,
            base_ebit=200_000_000.0,
            market_cap=5_000_000_000.0,
            share_info={"shares": 200_000_000.0, "basic_shares": 200_000_000.0, "overhang_pct": 0.0, "source": "yahoo_basic_sharesOutstanding"},
        )
        self.assertIsNone(metrics["net_share_cagr"])
        self.assertEqual(metrics["dilution_regime"], "insufficient")

    def test_cached_iso_string_dates_compute_exact_cagr_and_negative_sbc_clamps_to_zero(self):
        # Cached SQLite dicts store ISO date strings; skipped year (2022 -> 2025 = 3 yrs)
        # must divide by 3 years, not 1. Negative SBC (forfeiture credit) must clamp to 0.
        income = {
            "2022-12-31 00:00:00": {"Diluted Average Shares": 100_000_000},
            "2025-12-31 00:00:00": {"Diluted Average Shares": 112_486_400},
        }
        cash_flow = {
            "2025-12-31 00:00:00": {"Stock Based Compensation": -80_000_000},
        }
        metrics = measure_share_dilution(
            income,
            cash_flow,
            base_revenue=1_000_000_000.0,
            base_ebit=200_000_000.0,
            market_cap=5_000_000_000.0,
            share_info={"shares": 112_486_400.0, "basic_shares": 110_000_000.0, "overhang_pct": 0.0226, "source": "annual_diluted_average_shares"},
        )
        self.assertAlmostEqual(metrics["net_share_cagr"], 0.04, places=3)
        self.assertEqual(metrics["sbc_dollars"], 0.0)
        self.assertEqual(metrics["sbc_to_revenue"], 0.0)
        self.assertFalse(metrics["high_sbc_flag"])


class SecFactsAndIntegrationTests(unittest.TestCase):
    def test_sec_companyfacts_extracts_sbc_buybacks_and_diluted_shares(self):
        def _usd(val_24: float, val_25: float) -> dict:
            return {
                "units": {
                    "USD": [
                        {"form": "10-K", "fp": "FY", "fy": 2024, "val": val_24, "filed": "2025-02-01"},
                        {"form": "10-K", "fp": "FY", "fy": 2025, "val": val_25, "filed": "2026-02-01"},
                    ]
                }
            }

        payload = {
            "facts": {
                "us-gaap": {
                    "Revenues": _usd(1_000.0, 1_200.0),
                    "OperatingIncomeLoss": _usd(200.0, 260.0),
                    "CashAndCashEquivalentsAtCarryingValue": _usd(150.0, 180.0),
                    "ShareBasedCompensation": _usd(60.0, 72.0),
                    "PaymentsForRepurchaseOfCommonStock": _usd(40.0, 50.0),
                    "WeightedAverageNumberOfDilutedSharesOutstanding": {
                        "units": {
                            "shares": [
                                {"form": "10-K", "fp": "FY", "fy": 2024, "val": 100.0, "filed": "2025-02-01"},
                                {"form": "10-K", "fp": "FY", "fy": 2025, "val": 104.0, "filed": "2026-02-01"},
                            ]
                        }
                    },
                }
            }
        }
        result = statements_from_companyfacts(payload)
        self.assertIsNotNone(result)
        self.assertEqual(result["income_statement"]["Diluted Average Shares"][date(2025, 12, 31)], 104.0)
        self.assertEqual(result["cash_flow_statement"]["Stock Based Compensation"][date(2025, 12, 31)], 72.0)
        self.assertEqual(result["cash_flow_statement"]["Repurchase Of Capital Stock"][date(2025, 12, 31)], 50.0)

    def test_quant_uses_diluted_shares_and_records_share_dilution(self):
        base_income = {
            "Total Revenue": {
                date(2023, 12, 31): 800_000_000,
                date(2024, 12, 31): 900_000_000,
                date(2025, 12, 31): 1_000_000_000,
            },
            "EBIT": {
                date(2023, 12, 31): 160_000_000,
                date(2024, 12, 31): 180_000_000,
                date(2025, 12, 31): 200_000_000,
            },
            "Interest Expense": {date(2025, 12, 31): 5_000_000},
            "Diluted Average Shares": {
                date(2023, 12, 31): 100_000_000,
                date(2024, 12, 31): 103_000_000,
                date(2025, 12, 31): 106_000_000,
            },
        }
        balance = {
            "Total Debt": {date(2025, 12, 31): 100_000_000},
            "Cash And Cash Equivalents": {date(2025, 12, 31): 200_000_000},
        }
        cash_flow = {
            "Stock Based Compensation": {date(2025, 12, 31): 80_000_000},
            "Repurchase Of Capital Stock": {date(2025, 12, 31): -20_000_000},
        }
        state = {
            "ticker": "TEST",
            "market_info": {
                "currentPrice": 25.0,
                "sharesOutstanding": 100_000_000,
                "beta": 1.1,
                "sector": "Technology",
                "industry": "Software",
            },
            "income_statement": base_income,
            "balance_sheet": balance,
            "cash_flow_statement": cash_flow,
        }
        with patch("equity_research.agents.quant.fetch_ten_year_treasury_yield", return_value=0.04):
            out = quant_analyst_node(state)

        summary = out["valuation_summary"]
        inputs = summary["valuation_date_inputs"]
        dilution = summary["share_dilution"]
        self.assertEqual(inputs["shares_outstanding"], 106_000_000.0)
        self.assertEqual(inputs["basic_shares_outstanding"], 100_000_000.0)
        self.assertAlmostEqual(inputs["diluted_overhang_pct"], 0.06, places=5)
        self.assertEqual(inputs["diluted_shares_source"], "annual_diluted_average_shares")
        self.assertTrue(dilution["high_sbc_flag"])
        self.assertAlmostEqual(dilution["sbc_to_revenue"], 0.08, places=4)
        self.assertEqual(dilution["dilution_regime"], "net_diluter")

    def test_reviewer_high_sbc_warning_and_report_pack_disclosures(self):
        state = {
            "ticker": "TEST",
            "is_math_verified": True,
            "calculated_dcf_value": 100.0,
            "discount_rate": 0.09,
            "valuation_method": "corporate_fcff",
            "market_info": {"longName": "Test Corp", "industry": "Software"},
            "valuation_summary": {
                "valuation_method": "corporate_fcff",
                "cost_of_equity": 0.10,
                "valuation_date_inputs": {
                    "share_price": 90.0,
                    "shares_outstanding": 106_000_000.0,
                    "basic_shares_outstanding": 100_000_000.0,
                    "diluted_overhang_pct": 0.06,
                    "diluted_shares_source": "annual_diluted_average_shares",
                    "market_cap": 9_540_000_000.0,
                    "beta": 1.1,
                    "risk_free_rate": 0.04,
                    "market_equity_risk_premium": 0.05,
                    "company_specific_risk_premium": 0.0,
                    "total_debt": 100_000_000.0,
                    "cash_and_equivalents": 200_000_000.0,
                },
                "applied_dcf_assumptions": {
                    "high_growth_rate": 0.12,
                    "high_growth_years": 5,
                    "transition_years": 5,
                    "terminal_margin": 0.18,
                    "terminal_growth_rate": 0.025,
                    "sales_to_capital": 1.8,
                },
                "firm_classification": {"firm_type": "High-Growth Large-Cap", "size_premium": 0.005},
                "cost_of_debt": {
                    "method_used": "Synthetic Credit Rating (Fallback)",
                    "pre_tax_cost_of_debt": 0.05,
                    "after_tax_cost_of_debt": 0.0395,
                    "marginal_tax_rate_applied": 0.21,
                    "details": {"synthetic_rating": "A", "damodaran_spreads_as_of": "2026-01-05"},
                },
                "wacc": {"wacc": 0.09, "weight_equity": 0.95, "weight_debt": 0.05},
                "dcf": {
                    "enterprise_value": 10_500_000_000.0,
                    "equity_value": 10_600_000_000.0,
                    "intrinsic_value_per_share": 100.0,
                    "terminal_wacc_applied": 0.085,
                    "terminal_growth_rate_applied": 0.025,
                    "terminal_value_share_of_enterprise_value": 0.65,
                    "projections": [{"year": 1, "fcff": 500_000_000.0}],
                },
                "share_dilution": {
                    "diluted_shares": 106_000_000.0,
                    "basic_shares": 100_000_000.0,
                    "overhang_pct": 0.06,
                    "diluted_shares_source": "annual_diluted_average_shares",
                    "sbc_to_revenue": 0.08,
                    "high_sbc_flag": True,
                    "buyback_yield": 0.01,
                    "buybacks_cover_sbc": False,
                    "net_share_cagr": 0.03,
                    "dilution_regime": "net_diluter",
                },
            },
        }

        review = post_quant_reviewer_node(state)
        self.assertTrue(review["is_math_verified"])
        self.assertEqual(review["review_action"], "warn")
        codes = [item["code"] for item in review["review_findings"]]
        self.assertIn("HIGH_SBC_BURDEN", codes)

        pack = build_report_pack(state)
        assumption = next(
            row for row in pack["assumptions"] if row["item"] == "Share count, SBC & buybacks"
        )
        self.assertIn("8.0% rev", assumption["value"])
        self.assertIn("not double-penalized", assumption["justification"])
        key_labels = {row["label"]: row["value"] for row in pack["key_data"]}
        self.assertEqual(key_labels["SBC % of revenue"], "8.0%")
        self.assertEqual(key_labels["Historical share change (CAGR)"], "+3.0%/yr")


if __name__ == "__main__":
    unittest.main()
