"""SEC companyfacts XBRL fallback when Yahoo statements are empty."""

from __future__ import annotations

import logging
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .cache import TTL_SEC, cache_get, cache_set
from .sec_api import _sec_get, get_cik_for_ticker

logger = logging.getLogger("SECFacts")

INCOME_CONCEPTS: Dict[str, Tuple[str, ...]] = {
    "Total Revenue": (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
    ),
    "Operating Income": ("OperatingIncomeLoss",),
    "Net Income": ("NetIncomeLoss",),
    "Interest Expense": ("InterestExpense", "InterestExpenseDebt"),
    "Cost Of Revenue": (
        "CostOfGoodsAndServicesSold",
        "CostOfRevenue",
        "CostOfGoodsSold",
    ),
}
EPS_CONCEPTS: Tuple[str, ...] = ("EarningsPerShareDiluted",)

BALANCE_CONCEPTS: Dict[str, Tuple[str, ...]] = {
    "Accounts Receivable": ("AccountsReceivableNetCurrent",),
    "Inventory": ("InventoryNet",),
    "Accounts Payable": ("AccountsPayableCurrent",),
    "Net PPE": ("PropertyPlantAndEquipmentNet",),
    "Cash And Cash Equivalents": (
        "CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsAndShortTermInvestments",
    ),
    "Current Debt": (
        "LongTermDebtCurrent",
        "CommercialPaper",
        "ShortTermBorrowings",
    ),
    "Long Term Debt": (
        "LongTermDebtNoncurrent",
        "LongTermDebt",
        "LongTermDebtAndCapitalLeaseObligations",
    ),
}

CASHFLOW_CONCEPTS: Dict[str, Tuple[str, ...]] = {
    "Operating Cash Flow": ("NetCashProvidedByUsedInOperatingActivities",),
    "Depreciation": (
        "DepreciationDepletionAndAmortization",
        "Depreciation",
    ),
    "Capital Expenditure": (
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsToAcquireProductiveAssets",
    ),
    "Stock Based Compensation": (
        "ShareBasedCompensation",
        "AllocatedShareBasedCompensationExpense",
    ),
    "Repurchase Of Capital Stock": (
        "PaymentsForRepurchaseOfCommonStock",
        "PaymentsForRepurchaseOfEquity",
    ),
}

_USD_UNIT_KEYS = ("USD", "usd")
_SHARE_UNIT_KEYS = ("USD/shares", "USD/share", "pure")
_SHARE_COUNT_UNIT_KEYS = ("shares", "SHARES")


_INCLUSIVE_LT_DEBT_CONCEPTS = frozenset({"LongTermDebt"})
_CURRENT_LT_DEBT_CONCEPTS = frozenset({"LongTermDebtCurrent"})
_BALANCE_DATE_MAX_DRIFT_DAYS = 35


def _parse_iso_date(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def _annual_points_dated(
    fact: Any,
    unit_keys: Sequence[str] = _USD_UNIT_KEYS,
    *,
    is_flow: bool = False,
    target_end_dates: Optional[Dict[int, date]] = None,
) -> Dict[int, Tuple[Optional[date], float]]:
    if not isinstance(fact, dict):
        return {}
    units = fact.get("units") if isinstance(fact.get("units"), dict) else {}
    rows: List[Dict[str, Any]] = []
    for key in unit_keys:
        payload = units.get(key)
        if isinstance(payload, list):
            rows.extend(item for item in payload if isinstance(item, dict))
    by_fy: Dict[int, Tuple[Tuple[int, str, str], Optional[date], float]] = {}
    for row in rows:
        form = str(row.get("form") or "")
        if form not in {"10-K", "10-K/A"}:
            continue
        if str(row.get("fp") or "").upper() not in {"", "FY"}:
            continue
        frame = str(row.get("frame") or "").upper()
        start_dt = _parse_iso_date(row.get("start"))
        end_dt = _parse_iso_date(row.get("end"))
        if is_flow:
            if "Q" in frame:
                continue
            if start_dt is not None and end_dt is not None:
                span_days = (end_dt - start_dt).days
                if span_days < 330 or span_days > 400:
                    continue
        try:
            value = float(row.get("val"))
            if end_dt is not None:
                # 52/53-week fiscal years ending in the first week of January belong to prior FY.
                fy = end_dt.year - 1 if (end_dt.month == 1 and end_dt.day <= 7) else end_dt.year
            else:
                fy = int(row.get("fy"))
        except (TypeError, ValueError):
            continue
        if value != value or value in (float("inf"), float("-inf")):
            continue
        proximity_rank = 0
        if not is_flow and target_end_dates and fy in target_end_dates and end_dt is not None:
            expected_end = target_end_dates[fy]
            drift = abs((end_dt - expected_end).days)
            if drift > _BALANCE_DATE_MAX_DRIFT_DAYS:
                continue
            proximity_rank = -drift
        end_str = end_dt.isoformat() if end_dt is not None else ""
        filed = str(row.get("filed") or "")
        sort_key = (proximity_rank, end_str, filed)
        previous = by_fy.get(fy)
        if previous is None or sort_key >= previous[0]:
            by_fy[fy] = (sort_key, end_dt, value)
    return {fy: (entry[1], entry[2]) for fy, entry in by_fy.items()}


def _annual_points(
    fact: Any,
    unit_keys: Sequence[str] = _USD_UNIT_KEYS,
    *,
    is_flow: bool = False,
    target_end_dates: Optional[Dict[int, date]] = None,
) -> Dict[int, float]:
    dated = _annual_points_dated(
        fact,
        unit_keys=unit_keys,
        is_flow=is_flow,
        target_end_dates=target_end_dates,
    )
    return {fy: pair[1] for fy, pair in dated.items()}


def _best_series_dated(
    gaap: Dict[str, Any],
    names: Sequence[str],
    unit_keys: Sequence[str] = _USD_UNIT_KEYS,
    *,
    is_flow: bool = False,
    target_years: Optional[Sequence[int]] = None,
    target_end_dates: Optional[Dict[int, date]] = None,
) -> Tuple[Optional[str], Dict[int, Tuple[Optional[date], float]]]:
    best_name: Optional[str] = None
    best: Dict[int, Tuple[Optional[date], float]] = {}
    best_rank: Tuple[int, int] = (-1, -1)
    target_set = set(target_years) if target_years else None
    for name in names:
        series = _annual_points_dated(
            gaap.get(name),
            unit_keys=unit_keys,
            is_flow=is_flow,
            target_end_dates=target_end_dates,
        )
        if not series:
            continue
        if target_set is not None:
            overlap = [fy for fy in series if fy in target_set]
            if not overlap:
                continue
            rank = (max(overlap), len(overlap))
        else:
            rank = (max(series.keys()), len(series))
        if rank > best_rank:
            best_name = name
            best = series
            best_rank = rank
    return best_name, best


def _best_series(
    gaap: Dict[str, Any],
    names: Sequence[str],
    unit_keys: Sequence[str] = _USD_UNIT_KEYS,
    *,
    is_flow: bool = False,
    target_years: Optional[Sequence[int]] = None,
    target_end_dates: Optional[Dict[int, date]] = None,
) -> Dict[int, float]:
    _name, dated = _best_series_dated(
        gaap,
        names,
        unit_keys=unit_keys,
        is_flow=is_flow,
        target_years=target_years,
        target_end_dates=target_end_dates,
    )
    return {fy: pair[1] for fy, pair in dated.items()}


def _to_period_map(
    series: Dict[int, float],
    years: Iterable[int],
    fy_end_dates: Optional[Dict[int, date]] = None,
) -> Dict[date, float]:
    dates = fy_end_dates or {}
    return {
        dates.get(int(year), date(int(year), 12, 31)): series[year]
        for year in years
        if year in series
    }


def _statement_from_concepts(
    gaap: Dict[str, Any],
    concepts: Dict[str, Tuple[str, ...]],
    years: Sequence[int],
    unit_keys: Sequence[str] = _USD_UNIT_KEYS,
    *,
    is_flow: bool = False,
    fy_end_dates: Optional[Dict[int, date]] = None,
    target_end_dates: Optional[Dict[int, date]] = None,
    selected_concepts: Optional[Dict[str, str]] = None,
) -> Dict[str, Dict[date, float]]:
    statement: Dict[str, Dict[date, float]] = {}
    for label, names in concepts.items():
        chosen_name, dated = _best_series_dated(
            gaap,
            names,
            unit_keys=unit_keys,
            is_flow=is_flow,
            target_years=years,
            target_end_dates=target_end_dates,
        )
        series = {fy: pair[1] for fy, pair in dated.items()}
        mapped = _to_period_map(series, years, fy_end_dates=fy_end_dates)
        if mapped:
            statement[label] = mapped
            if selected_concepts is not None and chosen_name:
                selected_concepts[label] = chosen_name
    return statement


def _merge_debt(
    balance: Dict[str, Dict[date, float]],
    selected_concepts: Optional[Dict[str, str]] = None,
) -> None:
    current = balance.get("Current Debt") or {}
    long_term = balance.get("Long Term Debt") or {}
    periods = set(current) | set(long_term)
    if not periods:
        return
    concepts = selected_concepts or {}
    # In US-GAAP XBRL (ASC 470), `LongTermDebt` already includes `LongTermDebtCurrent`,
    # whereas `LongTermDebtNoncurrent` excludes it. Avoid double-counting current maturities.
    overlaps_current = (
        concepts.get("Long Term Debt") in _INCLUSIVE_LT_DEBT_CONCEPTS
        and concepts.get("Current Debt") in _CURRENT_LT_DEBT_CONCEPTS
    )
    total: Dict[date, float] = {}
    for period in periods:
        cur_val = float(current.get(period) or 0.0)
        lt_val = float(long_term.get(period) or 0.0)
        if overlaps_current and period in long_term:
            total[period] = max(lt_val, cur_val)
        else:
            total[period] = cur_val + lt_val
    balance["Total Debt"] = total


def statements_from_companyfacts(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Turn a companyfacts JSON blob into Yahoo-like metric-major statements."""
    facts = payload.get("facts") if isinstance(payload, dict) else None
    if not isinstance(facts, dict):
        return None
    gaap = facts.get("us-gaap") if isinstance(facts.get("us-gaap"), dict) else {}
    if not gaap:
        return None
    _rev_name, revenue_dated = _best_series_dated(
        gaap, INCOME_CONCEPTS["Total Revenue"], is_flow=True
    )
    _ebit_name, ebit_dated = _best_series_dated(
        gaap, INCOME_CONCEPTS["Operating Income"], is_flow=True
    )
    years = sorted(set(revenue_dated) & set(ebit_dated))[-4:]
    if len(years) < 1:
        years = sorted(revenue_dated)[-4:]
    if not years:
        return None

    # Preserve real fiscal year-end dates from the income statement (e.g. Sep 28 for AAPL,
    # Jun 30 for MSFT, Jan 26 for NVDA) rather than fabricating YYYY-12-31.
    observed_end_dates: Dict[int, date] = {}
    fy_end_dates: Dict[int, date] = {}
    for fy in years:
        dt = (
            (revenue_dated.get(fy) or (None, 0.0))[0]
            or (ebit_dated.get(fy) or (None, 0.0))[0]
        )
        if dt is not None:
            observed_end_dates[fy] = dt
            fy_end_dates[fy] = dt
        else:
            fy_end_dates[fy] = date(int(fy), 12, 31)

    income = _statement_from_concepts(
        gaap,
        INCOME_CONCEPTS,
        years,
        is_flow=True,
        fy_end_dates=fy_end_dates,
    )
    eps = _best_series(
        gaap,
        EPS_CONCEPTS,
        unit_keys=_SHARE_UNIT_KEYS,
        is_flow=True,
        target_years=years,
    )
    mapped_eps = _to_period_map(eps, years, fy_end_dates=fy_end_dates)
    if mapped_eps:
        income["Diluted EPS"] = mapped_eps
    diluted_shares = _best_series(
        gaap,
        ("WeightedAverageNumberOfDilutedSharesOutstanding",),
        unit_keys=_SHARE_COUNT_UNIT_KEYS,
        is_flow=True,
        target_years=years,
    )
    mapped_shares = _to_period_map(diluted_shares, years, fy_end_dates=fy_end_dates)
    if mapped_shares:
        income["Diluted Average Shares"] = mapped_shares
    if "Total Revenue" not in income:
        return None
    balance_concepts_used: Dict[str, str] = {}
    balance = _statement_from_concepts(
        gaap,
        BALANCE_CONCEPTS,
        years,
        is_flow=False,
        fy_end_dates=fy_end_dates,
        target_end_dates=observed_end_dates or None,
        selected_concepts=balance_concepts_used,
    )
    _merge_debt(balance, selected_concepts=balance_concepts_used)
    cash_flow = _statement_from_concepts(
        gaap,
        CASHFLOW_CONCEPTS,
        years,
        is_flow=True,
        fy_end_dates=fy_end_dates,
    )
    if not balance:
        return None
    return {
        "income_statement": income,
        "balance_sheet": balance,
        "cash_flow_statement": cash_flow,
        "statement_source": "sec_companyfacts",
        "fiscal_years": years,
        "schema_version": 4,
    }


def fetch_companyfacts_statements(ticker: str) -> Optional[Dict[str, Any]]:
    """Download XBRL companyfacts and return statement dicts for the DCF ledger."""
    cik = get_cik_for_ticker(ticker)
    if not cik:
        logger.warning("No CIK for %s; cannot use SEC companyfacts fallback.", ticker)
        return None
    cached = cache_get("sec_facts_statements", cik, TTL_SEC)
    if (
        isinstance(cached, dict)
        and cached.get("income_statement")
        and int(cached.get("schema_version") or 1) >= 4
    ):
        logger.info("Using cached SEC companyfacts statements for CIK %s", cik)
        return cached
    try:
        payload = cache_get("sec_companyfacts", cik, TTL_SEC)
        if not isinstance(payload, dict):
            url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
            logger.info("Fetching SEC companyfacts from %s", url)
            payload = _sec_get(url).json()
            if isinstance(payload, dict):
                cache_set("sec_companyfacts", cik, payload)
        statements = statements_from_companyfacts(payload if isinstance(payload, dict) else {})
        if not statements:
            logger.error("SEC companyfacts for CIK %s did not yield usable statements.", cik)
            return None
        cache_set("sec_facts_statements", cik, statements)
        logger.info(
            "SEC companyfacts fallback produced statements for %s | years %s",
            ticker,
            statements.get("fiscal_years"),
        )
        return statements
    except Exception:
        logger.exception("SEC companyfacts fallback failed for %s", ticker)
        return None
