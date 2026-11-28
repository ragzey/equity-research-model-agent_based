"""Trailing Twelve Months (TTM) income anchor and latest-quarter balance snapshot.

Pure Python, no LLM. Annual statements remain the source of truth for multi-year
revenue CAGR and working-capital deltas; TTM updates Year-0 operating flows and
latest net debt only when four complete, consecutive quarters end strictly after
the latest annual fiscal period.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("TTMTool")

REVENUE_LABELS = ("total revenue", "revenue")
EBIT_LABELS = ("ebit", "operating income", "operatingincome")
NET_INCOME_LABELS = (
    "net income",
    "net income common stockholders",
    "net income applicable to common shares",
    "netincome",
)
INTEREST_LABELS = (
    "interest expense",
    "interestexpense",
    "interest expense non operating",
    "interest expense, net",
    "interest expense net of interest income",
)
EPS_LABELS = (
    "diluted eps",
    "diluted earnings per share",
    "dilutedeps",
    "basic eps",
    "basic earnings per share",
    "basiceps",
)
DILUTED_SHARES_LABELS = (
    "diluted average shares",
    "dilutedaverageshares",
    "weighted average diluted shares",
    "diluted shares",
)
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

MIN_NEWER_DAYS = 30
MIN_QUARTER_GAP_DAYS = 60
MAX_QUARTER_GAP_DAYS = 125


def _normalize(value: Any) -> str:
    return str(value).strip().lower()


def _to_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def _value_for_labels(row: Dict[str, Any], labels: Sequence[str]) -> Optional[float]:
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


def _period_major_rows(
    statement: Optional[Dict[Any, Any]],
    sentinel_tokens: Sequence[str],
) -> Dict[Any, Dict[str, Any]]:
    """Normalize period-major or metric-major statement dicts to period-major."""
    if not statement or not isinstance(statement, dict):
        return {}
    first_value = next(iter(statement.values()), None)
    if not isinstance(first_value, dict):
        return {}
    first_inner = {_normalize(k) for k in first_value}
    if any(
        any(token in key for token in sentinel_tokens)
        for key in first_inner
    ):
        return {
            period: {_normalize(k): v for k, v in values.items()}
            for period, values in statement.items()
            if isinstance(values, dict)
        }
    rows: Dict[Any, Dict[str, Any]] = {}
    for metric, observations in statement.items():
        if not isinstance(observations, dict):
            continue
        for period, value in observations.items():
            rows.setdefault(period, {})[_normalize(metric)] = value
    return rows


def _latest_annual_income_date(annual_income: Optional[Dict[Any, Any]]) -> Optional[date]:
    rows = _period_major_rows(annual_income, ("revenue", "ebit", "operating income"))
    dates: List[date] = []
    for period, row in rows.items():
        rev = _value_for_labels(row, REVENUE_LABELS)
        ebit = _value_for_labels(row, EBIT_LABELS)
        dt = _to_date(period)
        if dt is not None and rev is not None and rev > 0 and ebit is not None:
            dates.append(dt)
    return max(dates) if dates else None


def build_ttm_income_anchor(
    annual_income: Optional[Dict[Any, Any]],
    quarterly_income: Optional[Dict[Any, Any]],
) -> Optional[Dict[str, Any]]:
    """Sum the 4 newest consecutive quarters when strictly newer than the annual 10-K."""
    q_rows = _period_major_rows(quarterly_income, ("revenue", "ebit", "operating income"))
    if not q_rows:
        return None

    by_date: Dict[date, Tuple[Any, Dict[str, Any]]] = {}
    for period, row in q_rows.items():
        dt = _to_date(period)
        rev = _value_for_labels(row, REVENUE_LABELS)
        ebit = _value_for_labels(row, EBIT_LABELS)
        if dt is None or rev is None or rev <= 0 or ebit is None:
            continue
        if dt not in by_date:
            by_date[dt] = (period, row)

    if len(by_date) < 4:
        return None

    ordered_dates = sorted(by_date.keys(), reverse=True)
    top4_dates = ordered_dates[:4]
    newest_date = top4_dates[0]

    latest_annual = _latest_annual_income_date(annual_income)
    if latest_annual is not None and (newest_date - latest_annual).days <= MIN_NEWER_DAYS:
        return None

    for idx in range(3):
        gap = (top4_dates[idx] - top4_dates[idx + 1]).days
        if not (MIN_QUARTER_GAP_DAYS <= gap <= MAX_QUARTER_GAP_DAYS):
            logger.info(
                "Skipping TTM income anchor: irregular quarter gap (%d days) between %s and %s.",
                gap,
                top4_dates[idx],
                top4_dates[idx + 1],
            )
            return None

    top4_rows = [by_date[d][1] for d in top4_dates]
    total_revenue = sum(float(_value_for_labels(r, REVENUE_LABELS)) for r in top4_rows)
    if total_revenue <= 0:
        return None
    total_ebit = sum(float(_value_for_labels(r, EBIT_LABELS)) for r in top4_rows)

    ni_vals = [_value_for_labels(r, NET_INCOME_LABELS) for r in top4_rows]
    total_ni = sum(float(v) for v in ni_vals) if all(v is not None for v in ni_vals) else None

    int_vals = [_value_for_labels(r, INTEREST_LABELS) for r in top4_rows]
    total_interest = (
        sum(abs(float(v)) for v in int_vals) if all(v is not None for v in int_vals) else None
    )

    eps_vals = [_value_for_labels(r, EPS_LABELS) for r in top4_rows]
    total_eps = (
        round(sum(float(v) for v in eps_vals), 6)
        if all(v is not None for v in eps_vals)
        else None
    )

    newest_period = by_date[newest_date][0]
    newest_diluted_shares = _value_for_labels(top4_rows[0], DILUTED_SHARES_LABELS)
    return {
        "period": newest_period,
        "period_label": f"TTM (ending {newest_date.isoformat()})",
        "as_of": newest_date.isoformat(),
        "basis": "ttm",
        "quarters_used": [d.isoformat() for d in top4_dates],
        "revenue": total_revenue,
        "ebit": total_ebit,
        "net_income": total_ni,
        "interest_expense": total_interest,
        "reported_eps": total_eps,
        "diluted_shares": newest_diluted_shares,
    }


def _has_debt_or_cash(row: Dict[str, Any]) -> bool:
    return any(
        _value_for_labels(row, labels) is not None
        for labels in (DEBT_LABELS, CURRENT_DEBT_LABELS, LONG_DEBT_LABELS, CASH_LABELS)
    )


def extract_latest_quarterly_balance(
    annual_balance: Optional[Dict[Any, Any]],
    quarterly_balance: Optional[Dict[Any, Any]],
) -> Optional[Dict[str, Any]]:
    """Return the single newest quarterly balance-sheet snapshot when newer than annual."""
    q_rows = _period_major_rows(quarterly_balance, ("debt", "cash", "asset"))
    if not q_rows:
        return None

    a_rows = _period_major_rows(annual_balance, ("debt", "cash", "asset"))
    annual_dates = [
        dt
        for period, row in a_rows.items()
        if (dt := _to_date(period)) is not None and _has_debt_or_cash(row)
    ]
    latest_annual = max(annual_dates) if annual_dates else None

    q_candidates: List[Tuple[date, Dict[str, Any]]] = []
    for period, row in q_rows.items():
        dt = _to_date(period)
        if dt is not None and _has_debt_or_cash(row):
            q_candidates.append((dt, row))
    if not q_candidates:
        return None

    q_candidates.sort(key=lambda item: item[0], reverse=True)
    newest_date, newest_row = q_candidates[0]
    if latest_annual is not None and (newest_date - latest_annual).days <= MIN_NEWER_DAYS:
        return None

    return {
        "as_of": newest_date.isoformat(),
        "basis": "latest_quarter",
        "row": newest_row,
    }


def build_ttm_snapshot(
    annual_income: Optional[Dict[Any, Any]],
    annual_balance: Optional[Dict[Any, Any]],
    quarterly_income: Optional[Dict[Any, Any]],
    quarterly_balance: Optional[Dict[Any, Any]],
) -> Optional[Dict[str, Any]]:
    """Build combined TTM income anchor + latest-quarter balance snapshot when newer."""
    income_anchor = build_ttm_income_anchor(annual_income, quarterly_income)
    balance_snapshot = extract_latest_quarterly_balance(annual_balance, quarterly_balance)
    if income_anchor is None and balance_snapshot is None:
        return None
    return {
        "income_anchor": income_anchor,
        "balance_snapshot": balance_snapshot,
    }
