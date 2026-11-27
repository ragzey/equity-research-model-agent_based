"""Deterministic tests for lifecycle classification, WACC, and DCF math."""

import unittest
from datetime import datetime

from equity_research.agents.quant import calculate_terminal_wacc
from equity_research.tools.firm_classifier import (
    calculate_revenue_cagr,
    classify_firm_and_adjust_assumptions,
    extract_operating_baseline,
)
from equity_research.tools.valuation import (
    calculate_wacc,
    perform_3stage_dcf_valuation,
)


def sample_income_statement():
    return {
        datetime(2023, 12, 31): {
            "Total Revenue": 100_000_000.0,
            "Operating Income": 15_000_000.0,
        },
        datetime(2024, 12, 31): {
            "Total Revenue": 120_000_000.0,
            "Operating Income": 20_000_000.0,
        },
        datetime(2025, 12, 31): {
            "Total Revenue": 144_000_000.0,
            "Operating Income": 25_000_000.0,
        },
    }


class ClassifierTests(unittest.TestCase):
    def test_period_major_yahoo_shape(self):
        revenue, ebit = extract_operating_baseline(sample_income_statement())
        self.assertEqual(revenue, 144_000_000.0)
        self.assertEqual(ebit, 25_000_000.0)
        # Calendar-day annualization includes the 2024 leap day.
        self.assertAlmostEqual(
            calculate_revenue_cagr(sample_income_statement()), 0.2, places=3
        )

    def test_high_growth_small_cap(self):
        result = classify_firm_and_adjust_assumptions(
            1_000_000_000,
            sample_income_statement(),
            {"sector": "Technology", "industry": "Software"},
        )
        self.assertEqual(result["firm_type"], "High-Growth Small-Cap")
        self.assertEqual(result["size_premium"], 0.02)
        self.assertTrue(result["fcff_supported"])

    def test_scale_up_uses_longer_horizon_and_higher_growth_band(self):
        income = {
            datetime(2023, 12, 31): {
                "Total Revenue": 50_000_000.0,
                "Operating Income": 5_000_000.0,
            },
            datetime(2024, 12, 31): {
                "Total Revenue": 200_000_000.0,
                "Operating Income": 20_000_000.0,
            },
            datetime(2025, 12, 31): {
                "Total Revenue": 530_000_000.0,
                "Operating Income": 75_000_000.0,
            },
        }
        result = classify_firm_and_adjust_assumptions(
            55_000_000_000,
            income,
            {"sector": "Communication Services", "industry": "Internet Content"},
        )
        self.assertEqual(result["firm_type"], "Scale-up High-Growth")
        self.assertEqual(result["high_growth_years"], 8)
        self.assertEqual(result["transition_years"], 5)
        self.assertAlmostEqual(result["high_growth_rate_bounds"][0], 0.20)
        self.assertAlmostEqual(result["high_growth_rate_bounds"][1], 0.50)
        self.assertAlmostEqual(result["high_growth_rate"], 0.50)
        self.assertGreater(result["price_to_sales"], 15)
        self.assertAlmostEqual(result["terminal_margin"], 0.15)

    def test_high_ps_below_scaleup_cagr_stays_large_cap_high_growth(self):
        income = {
            datetime(2024, 12, 31): {
                "Total Revenue": 666_666_667.0,
                "Operating Income": 80_000_000.0,
            },
            datetime(2025, 12, 31): {
                "Total Revenue": 800_000_000.0,
                "Operating Income": 96_000_000.0,
            },
        }
        result = classify_firm_and_adjust_assumptions(
            20_000_000_000,
            income,
            {"sector": "Technology", "industry": "Software"},
        )
        self.assertEqual(result["firm_type"], "High-Growth Large-Cap")
        self.assertGreater(result["price_to_sales"], 15)
        self.assertAlmostEqual(result["high_growth_rate_bounds"][1], 0.20)

    def test_double_digit_cagr_large_cap_is_high_growth_not_mature(self):
        income = {
            datetime(2024, 12, 31): {
                "Total Revenue": 10_000_000_000.0,
                "Operating Income": 2_000_000_000.0,
            },
            datetime(2025, 12, 31): {
                "Total Revenue": 11_200_000_000.0,
                "Operating Income": 2_240_000_000.0,
            },
        }
        result = classify_firm_and_adjust_assumptions(
            50_000_000_000,
            income,
            {"sector": "Consumer Defensive", "industry": "Beverages"},
        )
        self.assertEqual(result["firm_type"], "High-Growth Large-Cap")
        self.assertAlmostEqual(result["high_growth_rate"], 0.12)
        self.assertEqual(result["high_growth_years"], 5)

    def test_mid_single_digit_cagr_large_cap_stays_mature(self):
        income = {
            datetime(2024, 12, 31): {
                "Total Revenue": 50_000_000_000.0,
                "Operating Income": 5_000_000_000.0,
            },
            datetime(2025, 12, 31): {
                "Total Revenue": 53_000_000_000.0,
                "Operating Income": 5_300_000_000.0,
            },
        }
        result = classify_firm_and_adjust_assumptions(
            150_000_000_000,
            income,
            {"sector": "Consumer Cyclical", "industry": "Apparel Retail"},
        )
        self.assertEqual(result["firm_type"], "Mature Large-Cap")
        self.assertEqual(result["high_growth_years"], 3)
        self.assertAlmostEqual(result["high_growth_rate_bounds"][1], 0.07)

    def test_financial_services_firm_is_out_of_scope(self):
        result = classify_firm_and_adjust_assumptions(
            50_000_000_000,
            sample_income_statement(),
            {"sector": "Financial Services", "industry": "Banks—Diversified"},
        )
        self.assertFalse(result["fcff_supported"])

    def test_real_estate_reit_firm_is_out_of_scope(self):
        result = classify_firm_and_adjust_assumptions(
            50_000_000_000,
            sample_income_statement(),
            {"sector": "Real Estate", "industry": "REIT—Industrial"},
        )
        self.assertFalse(result["fcff_supported"])


class ValuationTests(unittest.TestCase):
    def test_zero_debt_wacc_equals_cost_of_equity(self):
        result = calculate_wacc(100, 10, 0, 0.10, 0.05)
        self.assertAlmostEqual(result["wacc"], 0.10)
        self.assertEqual(result["weight_debt"], 0)

    def test_transition_reaches_terminal_assumptions(self):
        result = perform_3stage_dcf_valuation(
            base_revenue=100,
            base_ebit=15,
            sales_to_capital=1.5,
            high_growth_rate=0.15,
            wacc=0.10,
            terminal_wacc=0.08,
            shares_outstanding=10,
            total_debt=20,
            cash_and_equivalents=10,
            high_growth_years=2,
            transition_years=3,
            terminal_growth_rate=0.025,
            terminal_margin=0.12,
            stable_sales_to_capital=2.0,
        )
        last = result["projections"][-1]
        self.assertAlmostEqual(last["growth_rate"], 0.025)
        self.assertAlmostEqual(last["operating_margin"], 0.12)
        self.assertAlmostEqual(last["sales_to_capital"], 2.0)
        self.assertAlmostEqual(last["wacc"], 0.08)
        self.assertGreater(result["enterprise_value"], 0)

    def test_pnl_precedes_fcff_and_eps_uses_shares(self):
        result = perform_3stage_dcf_valuation(
            base_revenue=100,
            base_ebit=20,
            sales_to_capital=2.0,
            high_growth_rate=0.10,
            wacc=0.10,
            terminal_wacc=0.08,
            shares_outstanding=10,
            total_debt=0,
            cash_and_equivalents=0,
            high_growth_years=1,
            transition_years=1,
            terminal_growth_rate=0.025,
            terminal_margin=0.20,
            stable_sales_to_capital=2.0,
            interest_expense=5.0,
        )
        year1 = result["projections"][0]
        self.assertAlmostEqual(year1["revenue"], 110.0)
        self.assertAlmostEqual(year1["ebit"], 22.0)
        self.assertAlmostEqual(year1["interest_expense"], 5.0)
        self.assertAlmostEqual(year1["ebt"], 17.0)
        self.assertAlmostEqual(year1["net_income"], 17.0 * 0.79)
        self.assertAlmostEqual(year1["eps"], year1["net_income"] / 10)
        self.assertAlmostEqual(year1["nopat"], 22.0 * 0.79)
        self.assertAlmostEqual(year1["fcff"], year1["nopat"] - (10.0 / 2.0))
        self.assertIn("Revenue grows", result["pnl_method"])

    def test_rejects_unsafe_terminal_spread(self):
        with self.assertRaises(ValueError):
            perform_3stage_dcf_valuation(
                base_revenue=100,
                base_ebit=15,
                sales_to_capital=1.5,
                high_growth_rate=0.10,
                wacc=0.08,
                terminal_wacc=0.03,
                shares_outstanding=10,
                total_debt=0,
                cash_and_equivalents=0,
                terminal_growth_rate=0.025,
            )


class TerminalWaccTests(unittest.TestCase):
    def test_high_beta_fades_to_cap_and_is_not_clamped_to_8_percent(self):
        result = calculate_terminal_wacc(
            beta=1.80,
            risk_free_rate=0.045,
            market_erp=0.05,
            weight_equity=0.90,
            weight_debt=0.10,
            after_tax_cost_of_debt=0.045,
            terminal_growth=0.035,
        )
        # 0.5*1.8 + 0.5 = 1.4 -> clamped to 1.20 -> terminal Ke = 10.5%
        # terminal WACC = 0.9*10.5% + 0.1*4.5% = 9.90%
        self.assertAlmostEqual(result["terminal_beta"], 1.20)
        self.assertAlmostEqual(result["terminal_cost_of_equity"], 0.105)
        self.assertAlmostEqual(result["terminal_wacc"], 0.099)
        self.assertFalse(result["spread_floor_applied"])

    def test_low_beta_floors_at_0_80(self):
        result = calculate_terminal_wacc(
            beta=0.40,
            risk_free_rate=0.045,
            market_erp=0.05,
            weight_equity=1.0,
            weight_debt=0.0,
            after_tax_cost_of_debt=0.04,
            terminal_growth=0.025,
        )
        # 0.5*0.4 + 0.5 = 0.70 -> floored at 0.80 -> terminal Ke = 8.5%
        self.assertAlmostEqual(result["terminal_beta"], 0.80)
        self.assertAlmostEqual(result["terminal_wacc"], 0.085)

    def test_mid_beta_moves_halfway_toward_one(self):
        result = calculate_terminal_wacc(
            beta=1.20,
            risk_free_rate=0.04,
            market_erp=0.05,
            weight_equity=1.0,
            weight_debt=0.0,
            after_tax_cost_of_debt=0.04,
            terminal_growth=0.025,
        )
        self.assertAlmostEqual(result["terminal_beta"], 1.10)
        self.assertAlmostEqual(result["terminal_wacc"], 0.095)

    def test_terminal_wacc_tracks_live_risk_free_rate(self):
        low_rf = calculate_terminal_wacc(
            beta=1.0,
            risk_free_rate=0.03,
            market_erp=0.05,
            weight_equity=1.0,
            weight_debt=0.0,
            after_tax_cost_of_debt=0.03,
            terminal_growth=0.02,
        )
        high_rf = calculate_terminal_wacc(
            beta=1.0,
            risk_free_rate=0.055,
            market_erp=0.05,
            weight_equity=1.0,
            weight_debt=0.0,
            after_tax_cost_of_debt=0.05,
            terminal_growth=0.02,
        )
        self.assertAlmostEqual(high_rf["terminal_wacc"] - low_rf["terminal_wacc"], 0.025)

    def test_respects_terminal_growth_spread_floor(self):
        result = calculate_terminal_wacc(
            beta=0.80,
            risk_free_rate=0.01,
            market_erp=0.03,
            weight_equity=0.5,
            weight_debt=0.5,
            after_tax_cost_of_debt=0.02,
            terminal_growth=0.03,
        )
        self.assertAlmostEqual(result["terminal_wacc"], 0.05)
        self.assertTrue(result["spread_floor_applied"])


if __name__ == "__main__":
    unittest.main()
