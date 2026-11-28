"""Quant Analyst: lifecycle classification, capital costs, WACC, and FCFF DCF."""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Sequence

import yfinance as yf

from ..graphs.state import EquityResearchState
from ..tools.cache import TTL_TREASURY, cache_get, cache_set
from ..tools.debt_analysis import calculate_cost_of_debt, extract_ebit_and_interest
from ..tools.firm_classifier import (
    classify_firm_and_adjust_assumptions,
    extract_operating_pnl_anchor,
    MAX_HIGH_GROWTH_RATE,
    MAX_HIGH_GROWTH_YEARS,
    MIN_HIGH_GROWTH_YEARS,
    SCALEUP_STRETCH_RATE,
)
from ..tools.assumption_menus import clip_terminal_growth, is_scale_up_lifecycle
from ..tools.operating_cycle import clip_sales_to_capital
from ..tools.share_dilution import measure_share_dilution, resolve_diluted_shares
from ..tools.valuation import calculate_wacc, perform_3stage_dcf_valuation

logger = logging.getLogger("QuantAnalyst")

MARGINAL_TAX_RATE = 0.21
EQUITY_RISK_PREMIUM = 0.05
TREASURY_10Y_TICKER = "^TNX"
TERMINAL_GROWTH_DEFAULT = 0.025
# Damodaran mature-company beta rail for perpetual terminal value (years N+1 onward).
TERMINAL_BETA_FLOOR = 0.80
TERMINAL_BETA_CAP = 1.20
TERMINAL_SPREAD_FLOOR = 0.02

DEBT_LABELS = ("total debt",)
CURRENT_DEBT_LABELS = ("current debt", "current debt and capital lease obligation")
LONG_DEBT_LABELS = (
    "long term debt",
    "long term debt and capital lease obligation",
)
CASH_LABELS = (
    "cash cash equivalents and short term investments",
    "cash and cash equivalents",
    "cash cash equivalents and federal funds sold",
)


def _latest_market_price(stock: Optional[yf.Ticker], info: Dict[str, Any]) -> float:
    price = info.get("currentPrice") or info.get("regularMarketPrice")
    if price is None and stock is not None:
        history = stock.history(period="5d")
        if history is not None and not history.empty:
            price = history["Close"].iloc[-1]
    if price is None or float(price) <= 0:
        raise ValueError("A positive current stock price is required.")
    return float(price)


def fetch_ten_year_treasury_yield() -> float:
    """Live 10-year Treasury yield from Yahoo (^TNX is quoted in percent)."""
    cached = cache_get("treasury", "10y", TTL_TREASURY)
    if cached is not None:
        return float(cached)
    logger.info("Fetching live 10-year Treasury yield from %s", TREASURY_10Y_TICKER)
    treasury = yf.Ticker(TREASURY_10Y_TICKER)
    try:
        info = treasury.info or {}
    except Exception:
        info = {}
    yield_percent = info.get("regularMarketPrice") or info.get("currentPrice")
    if yield_percent is None:
        history = treasury.history(period="5d")
        if history is not None and not history.empty:
            yield_percent = history["Close"].iloc[-1]
    if yield_percent is None or float(yield_percent) <= 0:
        raise ValueError("Could not fetch a valid live 10-year Treasury yield.")
    result = float(yield_percent) / 100.0
    logger.info("Live 10-year Treasury yield: %.2f%%", result * 100)
    cache_set("treasury", "10y", result)
    return result


def _normalize(value: Any) -> str:
    return str(value).strip().lower()


def _max_period(keys: Any) -> Any:
    items = list(keys)
    try:
        return max(items)
    except TypeError:
        return max(items, key=lambda k: str(k))


def _latest_balance_row(balance_sheet: Dict[Any, Any]) -> Dict[str, Any]:
    if not balance_sheet:
        return {}
    first_value = next(
        (v for v in balance_sheet.values() if isinstance(v, dict) and v),
        None,
    )
    if not isinstance(first_value, dict):
        return {}

    # market_api DataFrame.to_dict(): {period: {line item: value}}
    first_keys = {_normalize(key) for key in first_value}
    if any("debt" in key or "cash" in key or "asset" in key for key in first_keys):
        latest = _max_period(balance_sheet.keys())
        return {_normalize(k): v for k, v in (balance_sheet[latest] or {}).items()}

    # Metric-major compatibility: {line item: {period: value}}
    result: Dict[str, Any] = {}
    for metric, observations in balance_sheet.items():
        if isinstance(observations, dict) and observations:
            latest = _max_period(observations.keys())
            result[_normalize(metric)] = observations[latest]
    return result


def _first_number(row: Dict[str, Any], labels: Sequence[str]) -> Optional[float]:
    for label in labels:
        value = row.get(label)
        if value is None:
            continue
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            continue
        if numeric == numeric and numeric not in (float("inf"), float("-inf")):
            return numeric
    return None


def _extract_debt_from_row(
    row: Dict[str, Any],
    *,
    fallback_row: Optional[Dict[str, Any]] = None,
) -> Optional[float]:
    total_debt = _first_number(row, DEBT_LABELS)
    if total_debt is not None:
        return total_debt
    current = _first_number(row, CURRENT_DEBT_LABELS)
    long_term = _first_number(row, LONG_DEBT_LABELS)
    if current is None and long_term is None:
        return None
    if fallback_row is not None:
        if long_term is None and _first_number(fallback_row, LONG_DEBT_LABELS) is not None:
            return None
        if current is None and _first_number(fallback_row, CURRENT_DEBT_LABELS) is not None:
            return None
    return (current or 0.0) + (long_term or 0.0)


def extract_debt_and_cash(
    balance_sheet: Dict[Any, Any],
    *,
    ttm_balance: Optional[Dict[str, Any]] = None,
) -> tuple[float, float, bool]:
    """Extract latest total debt and cash (preferring a newer quarterly snapshot,
    with field-by-field fallback to annual so a partial quarter never zeros out debt/cash)."""
    annual_row = _latest_balance_row(balance_sheet)
    q_row = (
        ttm_balance.get("row")
        if isinstance(ttm_balance, dict) and isinstance(ttm_balance.get("row"), dict)
        else None
    )
    total_debt = (
        _extract_debt_from_row(q_row, fallback_row=annual_row)
        if q_row is not None
        else None
    )
    if total_debt is None:
        total_debt = _extract_debt_from_row(annual_row)
    if total_debt is None:
        total_debt = 0.0

    cash = _first_number(q_row, CASH_LABELS) if q_row is not None else None
    if cash is None:
        cash = _first_number(annual_row, CASH_LABELS)
    cash_missing = cash is None
    if cash_missing:
        cash = 0.0
        logger.warning("Cash field unavailable; using zero and flagging this in summary.")
    return max(total_debt, 0.0), max(cash, 0.0), cash_missing


def calculate_terminal_wacc(
    *,
    beta: float,
    risk_free_rate: float,
    market_erp: float,
    weight_equity: float,
    weight_debt: float,
    after_tax_cost_of_debt: float,
    terminal_growth: float,
) -> Dict[str, Any]:
    """
    Calculate an economy-linked terminal WACC using mature-beta convergence.

    Pulls current beta halfway toward 1.0, clamps to [0.80, 1.20], fades out
    temporary size and company-specific premia, and blends mature cost of
    equity with after-tax cost of debt using the firm's capital weights.
    """
    blended_beta = 0.5 * float(beta) + 0.5 * 1.0
    terminal_beta = min(TERMINAL_BETA_CAP, max(TERMINAL_BETA_FLOOR, blended_beta))
    terminal_ke = float(risk_free_rate) + terminal_beta * float(market_erp)
    raw_terminal_wacc = (
        float(weight_equity) * terminal_ke
        + float(weight_debt) * float(after_tax_cost_of_debt)
    )
    floor = float(terminal_growth) + TERMINAL_SPREAD_FLOOR
    terminal_wacc = max(floor, raw_terminal_wacc)
    return {
        "terminal_beta": round(terminal_beta, 4),
        "terminal_cost_of_equity": round(terminal_ke, 6),
        "terminal_wacc": round(terminal_wacc, 6),
        "spread_floor_applied": terminal_wacc > raw_terminal_wacc + 1e-12,
    }


def _no_debt_result(risk_free_rate: float) -> Dict[str, Any]:
    return {
        "method_used": "No Debt (zero WACC weight)",
        "pre_tax_cost_of_debt": risk_free_rate,
        "after_tax_cost_of_debt": risk_free_rate * (1 - MARGINAL_TAX_RATE),
        "marginal_tax_rate_applied": MARGINAL_TAX_RATE,
        "details": {"debt_weight_expected": 0.0},
    }


def quant_analyst_node(state: EquityResearchState) -> Dict[str, Any]:
    """Return a partial LangGraph update with WACC, DCF value, and audit details."""
    ticker = state["ticker"].strip().upper()
    income_statement = state.get("income_statement") or {}
    balance_sheet = state.get("balance_sheet") or {}
    if not income_statement or not balance_sheet:
        raise ValueError("Aggregator must populate income and balance sheets before Quant.")

    stock = None
    info = dict(state.get("market_info") or {})
    needs_live_quote = not (
        info.get("currentPrice") or info.get("regularMarketPrice")
    ) or not info.get("sharesOutstanding") or info.get("beta") is None
    if needs_live_quote:
        stock = yf.Ticker(ticker)
        try:
            live_info = stock.info or {}
        except Exception:
            live_info = {}
        info = {**info, **live_info}
    share_price = _latest_market_price(stock, info)
    beta = info.get("beta")
    if beta is None:
        raise ValueError("Beta is unavailable; provide a reviewed beta before running CAPM.")
    ttm_financials = state.get("ttm_financials")
    share_info = resolve_diluted_shares(
        info,
        income_statement,
        ttm_financials=ttm_financials,
        share_price=share_price,
    )
    shares = float(share_info["shares"])
    beta_value = float(beta)
    market_cap = share_price * shares

    risk_free_rate = fetch_ten_year_treasury_yield()
    assumptions = classify_firm_and_adjust_assumptions(
        market_cap, income_statement, info, ttm_financials=ttm_financials
    )
    if not assumptions["fcff_supported"]:
        raise ValueError(
            "This FCFF framework is not suitable for financial-services firms."
        )

    overrides = state.get("dcf_overrides") or {}
    market_erp = float(
        overrides.get("market_equity_risk_premium", EQUITY_RISK_PREMIUM)
    )
    company_risk_premium = float(
        overrides.get("company_specific_risk_premium", 0.0)
    )
    high_growth_years = int(
        overrides.get("high_growth_years", assumptions["high_growth_years"])
    )
    terminal_margin = float(
        overrides.get("terminal_margin", assumptions["terminal_margin"])
    )
    if not MIN_HIGH_GROWTH_YEARS <= high_growth_years <= MAX_HIGH_GROWTH_YEARS:
        raise ValueError(
            f"Reviewed high-growth horizon must be between {MIN_HIGH_GROWTH_YEARS} "
            f"and {MAX_HIGH_GROWTH_YEARS} years."
        )
    if not -0.20 <= terminal_margin <= 0.35:
        raise ValueError("Reviewed terminal margin must be between -20% and 35%.")
    if not 0.03 <= market_erp <= 0.08:
        raise ValueError("Reviewed market ERP must be between 3% and 8%.")
    if not 0 <= company_risk_premium <= 0.0125:
        raise ValueError("Company-specific risk premium must be between 0% and 1.25%.")
    high_growth_rate = float(
        overrides.get("high_growth_rate", assumptions["high_growth_rate"])
    )
    bounds = assumptions.get("high_growth_rate_bounds") or [0.0, 0.40]
    band_low, band_high = float(bounds[0]), float(bounds[1])
    scale_view = str(
        ((state.get("growth_path_packet") or {}).get("scale_view") or {}).get("view")
        or ""
    ).strip().lower()
    if is_scale_up_lifecycle(assumptions.get("firm_type")) and scale_view == "still_ramping":
        band_high = max(band_high, SCALEUP_STRETCH_RATE)
    high_growth_rate = min(max(high_growth_rate, band_low), band_high)
    if not 0.0 <= high_growth_rate <= MAX_HIGH_GROWTH_RATE:
        raise ValueError(
            f"Reviewed high-growth rate must be between 0% and {MAX_HIGH_GROWTH_RATE:.0%}."
        )
    ops_stc = ((state.get("operations_packet") or {}).get("metrics") or {}).get(
        "observed_sales_to_capital"
    )
    stc_fallback = (
        ops_stc if ops_stc is not None else assumptions["sales_to_capital"]
    )
    stable_fallback = max(
        float(stc_fallback),
        float(assumptions.get("stable_sales_to_capital") or stc_fallback),
    )
    sales_to_capital = clip_sales_to_capital(
        overrides.get("sales_to_capital", stc_fallback),
        stc_fallback,
    )
    stable_sales_to_capital = clip_sales_to_capital(
        overrides.get("stable_sales_to_capital", stable_fallback),
        stable_fallback,
    )

    anchor = extract_operating_pnl_anchor(
        income_statement, ttm_financials=ttm_financials
    )
    base_revenue = float(anchor["revenue"])
    base_ebit = float(anchor["ebit"])
    base_net_income = anchor.get("net_income")
    reported_eps = anchor.get("reported_eps")
    if reported_eps is not None:
        base_eps = reported_eps
        base_eps_basis = "ttm_statement" if anchor.get("basis") == "ttm" else "statement"
    elif base_net_income is not None:
        base_eps = base_net_income / shares
        base_eps_basis = "ni_per_share"
    else:
        base_eps = None
        base_eps_basis = None
    ttm_balance = (
        ttm_financials.get("balance_snapshot")
        if isinstance(ttm_financials, dict)
        else None
    )
    balance_sheet_basis = (
        f"Latest quarter ({ttm_balance['as_of']})"
        if isinstance(ttm_balance, dict) and ttm_balance.get("as_of")
        else "Annual balance sheet"
    )
    total_debt, cash, cash_missing = extract_debt_and_cash(
        balance_sheet, ttm_balance=ttm_balance
    )
    ebit_icr, interest_icr = extract_ebit_and_interest(income_statement)
    raw_interest = (
        anchor.get("interest_expense")
        if anchor.get("interest_expense") is not None
        else interest_icr
    )
    interest_expense: Optional[float] = None
    if raw_interest is not None:
        try:
            parsed_int = float(raw_interest)
            if parsed_int == parsed_int and parsed_int not in (float("inf"), float("-inf")):
                interest_expense = abs(parsed_int)
        except (TypeError, ValueError):
            interest_expense = None
    ebit = base_ebit if base_ebit is not None else ebit_icr
    outstanding_bonds = state.get("outstanding_bonds") or []

    if total_debt == 0 and not outstanding_bonds:
        debt_results = _no_debt_result(risk_free_rate)
    else:
        debt_results = calculate_cost_of_debt(
            ebit=ebit,
            interest_expense=interest_expense if interest_expense is not None else 0.0,
            outstanding_bonds=outstanding_bonds or None,
            risk_free_rate=risk_free_rate,
            marginal_tax_rate=MARGINAL_TAX_RATE,
        )

    cost_of_equity = (
        risk_free_rate
        + beta_value * market_erp
        + assumptions["size_premium"]
        + company_risk_premium
    )
    wacc_results = calculate_wacc(
        share_price=share_price,
        shares_outstanding=shares,
        total_debt=total_debt,
        cost_of_equity=cost_of_equity,
        after_tax_cost_of_debt=debt_results["after_tax_cost_of_debt"],
    )
    wacc = wacc_results["wacc"]

    terminal_growth = clip_terminal_growth(
        overrides.get("terminal_growth_rate"),
        risk_free_rate,
        firm_type=assumptions.get("firm_type"),
        packet=state.get("industry_macro_packet"),
    )
    terminal_wacc_details = calculate_terminal_wacc(
        beta=beta_value,
        risk_free_rate=risk_free_rate,
        market_erp=market_erp,
        weight_equity=wacc_results["weight_equity"],
        weight_debt=wacc_results["weight_debt"],
        after_tax_cost_of_debt=debt_results["after_tax_cost_of_debt"],
        terminal_growth=terminal_growth,
    )
    terminal_wacc = terminal_wacc_details["terminal_wacc"]
    wacc_results = {**wacc_results, **terminal_wacc_details}

    dcf_results = perform_3stage_dcf_valuation(
        base_revenue=base_revenue,
        base_ebit=base_ebit,
        sales_to_capital=sales_to_capital,
        high_growth_rate=high_growth_rate,
        wacc=wacc,
        terminal_wacc=terminal_wacc,
        shares_outstanding=shares,
        total_debt=total_debt,
        cash_and_equivalents=cash,
        high_growth_years=high_growth_years,
        transition_years=assumptions["transition_years"],
        terminal_growth_rate=terminal_growth,
        terminal_margin=terminal_margin,
        stable_sales_to_capital=stable_sales_to_capital,
        marginal_tax_rate=MARGINAL_TAX_RATE,
        interest_expense=float(interest_expense or 0.0),
    )

    share_dilution = measure_share_dilution(
        income_statement,
        state.get("cash_flow_statement"),
        base_revenue=base_revenue,
        base_ebit=base_ebit,
        market_cap=market_cap,
        share_info=share_info,
    )

    summary = dict(state.get("valuation_summary") or {})
    summary.update(
        {
            "valuation_date_inputs": {
                "share_price": share_price,
                "shares_outstanding": shares,
                "basic_shares_outstanding": share_info["basic_shares"],
                "diluted_overhang_pct": share_info["overhang_pct"],
                "diluted_shares_source": share_info["source"],
                "market_cap": market_cap,
                "beta": beta_value,
                "risk_free_rate": risk_free_rate,
                "market_equity_risk_premium": market_erp,
                "company_specific_risk_premium": company_risk_premium,
                "total_debt": total_debt,
                "cash_and_equivalents": cash,
                "cash_field_missing": cash_missing,
                "balance_sheet_basis": balance_sheet_basis,
                "indicated_dividend": info.get("dividendRate")
                or info.get("trailingAnnualDividendRate"),
                "fifty_two_week_low": info.get("fiftyTwoWeekLow"),
                "fifty_two_week_high": info.get("fiftyTwoWeekHigh"),
            },
            "firm_classification": assumptions,
            "dcf_overrides_applied": overrides or None,
            "operating_cycle": (
                (state.get("operations_packet") or {}).get("metrics") or {}
            ),
            "share_dilution": share_dilution,
            "applied_dcf_assumptions": {
                "base_revenue": base_revenue,
                "base_ebit": base_ebit,
                "base_net_income": base_net_income,
                "base_eps": base_eps,
                "base_eps_basis": base_eps_basis,
                "base_period": anchor.get("period_label"),
                "base_period_basis": anchor.get("basis", "annual"),
                "interest_expense": float(interest_expense or 0.0),
                "high_growth_years": high_growth_years,
                "transition_years": assumptions["transition_years"],
                "terminal_margin": terminal_margin,
                "high_growth_rate": high_growth_rate,
                "sales_to_capital": sales_to_capital,
                "stable_sales_to_capital": stable_sales_to_capital,
                "terminal_growth_rate": terminal_growth,
                "terminal_beta": terminal_wacc_details["terminal_beta"],
                "terminal_cost_of_equity": terminal_wacc_details["terminal_cost_of_equity"],
                "terminal_wacc": terminal_wacc,
            },
            "cost_of_equity": cost_of_equity,
            "cost_of_debt": debt_results,
            "wacc": wacc_results,
            "dcf": dcf_results,
        }
    )
    logger.info(
        "%s valuation complete | WACC %.2f%% | intrinsic value %.2f",
        ticker,
        wacc * 100,
        dcf_results["intrinsic_value_per_share"],
    )
    return {
        "discount_rate": wacc,
        "calculated_dcf_value": dcf_results["intrinsic_value_per_share"],
        "valuation_summary": summary,
    }
