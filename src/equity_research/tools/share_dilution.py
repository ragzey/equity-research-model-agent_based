"""Systematic diluted-share resolution, SBC burden, and buyback/dilution analytics.

Pure Python, no LLM. Follows Damodaran and Mauboussin's no-double-counting rule:
- Future SBC grants are already expensed inside GAAP EBIT / NOPAT (never added back).
- Past grants (existing RSU/option/convertible overhang) belong in the current
  diluted share count denominator (`equity_value / diluted_shares`).
- Multi-year diluted share history and cash-flow buybacks are tracked transparently
  without double-counting future buybacks in an unlevered FCFF DCF.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("ShareDilutionTool")

DILUTED_SHARES_LABELS = (
    "diluted average shares",
    "dilutedaverageshares",
    "weighted average diluted shares",
    "diluted shares",
)
SBC_LABELS = (
    "stock based compensation",
    "stockbasedcompensation",
    "share based compensation",
    "sharebasedcompensation",
)
BUYBACK_LABELS = (
    "repurchase of capital stock",
    "repurchaseofcapitalstock",
    "common stock payments",
    "payments for repurchase of common stock",
)
ISSUANCE_LABELS = (
    "issuance of capital stock",
    "issuanceofcapitalstock",
    "common stock issuance",
    "proceeds from issuance of common stock",
)

# Guardrails against stale pre-split statement rows corrupting live share count.
MAX_STATEMENT_OVERHANG_RATIO = 1.35
MAX_ANNUAL_SHARE_JUMP = 1.50
MIN_ANNUAL_SHARE_DROP = 0.60
HIGH_SBC_REVENUE_THRESHOLD = 0.05
DILUTION_NEUTRAL_BAND = 0.01


def _normalize(value: Any) -> str:
    return str(value).strip().lower()


def _finite(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if numeric != numeric or numeric in (float("inf"), float("-inf")):
        return None
    return numeric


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


def _period_sort_key(value: Any) -> Tuple[int, str]:
    parsed = _to_date(value)
    if parsed is not None:
        return (1, parsed.isoformat())
    return (0, str(value))


def _period_major_rows(
    statement: Optional[Dict[Any, Any]],
    sentinel_tokens: Sequence[str],
) -> Dict[Any, Dict[str, Any]]:
    if not statement or not isinstance(statement, dict):
        return {}
    first_value = next(iter(statement.values()), None)
    if not isinstance(first_value, dict):
        return {}
    first_inner = {_normalize(k) for k in first_value}
    if any(any(token in key for token in sentinel_tokens) for key in first_inner):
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


def _value_for_labels(row: Dict[str, Any], labels: Sequence[str]) -> Optional[float]:
    for label in labels:
        val = _finite(row.get(label))
        if val is not None:
            return val
    return None


def _latest_statement_diluted_shares(
    income_statement: Optional[Dict[Any, Any]],
    ttm_financials: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[float], Optional[str]]:
    ttm_anchor = (
        ttm_financials.get("income_anchor")
        if isinstance(ttm_financials, dict)
        else None
    )
    if isinstance(ttm_anchor, dict):
        q_diluted = _finite(ttm_anchor.get("diluted_shares"))
        if q_diluted is not None and q_diluted > 0:
            return q_diluted, "latest_quarter_diluted_average_shares"

    rows = _period_major_rows(income_statement, ("revenue", "ebit", "shares", "eps"))
    for period in sorted(rows, key=_period_sort_key, reverse=True):
        val = _value_for_labels(rows[period], DILUTED_SHARES_LABELS)
        if val is not None and val > 0:
            return val, "annual_diluted_average_shares"
    return None, None


def resolve_diluted_shares(
    info: Optional[Dict[str, Any]],
    income_statement: Optional[Dict[Any, Any]] = None,
    *,
    ttm_financials: Optional[Dict[str, Any]] = None,
    share_price: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Resolve current fully diluted share count with stock-split guardrails.

    Prefers the highest valid diluted figure among Yahoo `sharesOutstanding`,
    `impliedSharesOutstanding` (dual-class/convertibles), and statement
    `Diluted Average Shares` (only when within 1.0x–1.35x of basic shares so
    unadjusted pre-split statement rows cannot distort valuation).
    """
    market = info or {}
    basic = _finite(market.get("sharesOutstanding"))
    if basic is None or basic <= 0:
        raise ValueError(
            "Positive shares outstanding are required for WACC and per-share DCF."
        )

    best_shares = basic
    effective_basic = basic
    source = "yahoo_basic_sharesOutstanding"

    market_cap = _finite(market.get("marketCap"))
    price: Optional[float] = None
    for candidate_price in (
        share_price,
        market.get("currentPrice"),
        market.get("regularMarketPrice"),
    ):
        parsed_price = _finite(candidate_price)
        if parsed_price is not None and parsed_price > 0:
            price = parsed_price
            break
    cap_implied = (
        market_cap / price
        if (market_cap is not None and market_cap > 0 and price is not None and price > 0)
        else None
    )

    implied = _finite(market.get("impliedSharesOutstanding"))
    if implied is not None and implied > best_shares:
        matches_cap = (
            cap_implied is not None
            and abs(implied - cap_implied) / cap_implied <= 0.15
        )
        if matches_cap or implied <= basic * MAX_STATEMENT_OVERHANG_RATIO:
            best_shares = implied
            if matches_cap and implied > basic * 1.15:
                # Dual/multi-class structure: implied shares represent all common
                # share classes combined, not RSU/option dilution overhang.
                effective_basic = implied
                source = "yahoo_impliedSharesOutstanding_multiclass"
            else:
                source = "yahoo_impliedSharesOutstanding"

    stmt_diluted, stmt_source = _latest_statement_diluted_shares(
        income_statement, ttm_financials=ttm_financials
    )
    if stmt_diluted is not None and stmt_diluted > best_shares:
        stmt_matches_cap = (
            cap_implied is not None
            and abs(stmt_diluted - cap_implied) / cap_implied <= 0.15
        )
        if stmt_matches_cap or stmt_diluted <= best_shares * MAX_STATEMENT_OVERHANG_RATIO:
            prev_single_class = source == "yahoo_basic_sharesOutstanding"
            best_shares = stmt_diluted
            if stmt_matches_cap and prev_single_class and stmt_diluted > basic * 1.15:
                effective_basic = stmt_diluted
                source = f"{stmt_source or 'statement_diluted_average_shares'}_multiclass"
            else:
                source = stmt_source or "statement_diluted_average_shares"

    overhang_pct = (best_shares / effective_basic - 1.0) if effective_basic > 0 else 0.0
    return {
        "shares": float(best_shares),
        "basic_shares": float(effective_basic),
        "overhang_pct": round(overhang_pct, 6),
        "source": source,
    }


def _diluted_share_history(
    income_statement: Optional[Dict[Any, Any]],
) -> List[Tuple[Any, float]]:
    rows = _period_major_rows(income_statement, ("revenue", "ebit", "shares", "eps"))
    history: List[Tuple[Any, float]] = []
    for period, row in rows.items():
        val = _value_for_labels(row, DILUTED_SHARES_LABELS)
        if val is not None and val > 0:
            history.append((period, val))
    history.sort(key=lambda item: _period_sort_key(item[0]))
    return history


def _calculate_net_share_cagr(
    income_statement: Optional[Dict[Any, Any]],
) -> Optional[float]:
    history = _diluted_share_history(income_statement)
    if len(history) < 2:
        return None
    sample = history[-4:]
    # Guard against unadjusted stock splits or mega-mergers distorting annual CAGR.
    for idx in range(len(sample) - 1):
        prev_val = sample[idx][1]
        next_val = sample[idx + 1][1]
        ratio = next_val / prev_val
        if ratio > MAX_ANNUAL_SHARE_JUMP or ratio < MIN_ANNUAL_SHARE_DROP:
            logger.info(
                "Skipping net share CAGR due to abnormal single-year share jump (%.2fx).",
                ratio,
            )
            return None
    start_period, start_shares = sample[0]
    end_period, end_shares = sample[-1]
    start_dt = _to_date(start_period)
    end_dt = _to_date(end_period)
    if start_dt is not None and end_dt is not None:
        years = max((end_dt - start_dt).days / 365.25, 1.0)
    else:
        years = float(len(sample) - 1)
    return (end_shares / start_shares) ** (1.0 / years) - 1.0


def _latest_cashflow_metrics(
    cash_flow_statement: Optional[Dict[Any, Any]],
) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    rows = _period_major_rows(
        cash_flow_statement,
        ("stock", "share", "repurchase", "operating", "cash", "depreciation", "capital"),
    )
    if not rows:
        return None, None, None
    for period in sorted(rows, key=_period_sort_key, reverse=True):
        row = rows[period]
        sbc = _value_for_labels(row, SBC_LABELS)
        buybacks = _value_for_labels(row, BUYBACK_LABELS)
        issuance = _value_for_labels(row, ISSUANCE_LABELS)
        if sbc is not None or buybacks is not None or issuance is not None:
            return (
                max(sbc, 0.0) if sbc is not None else None,
                abs(buybacks) if buybacks is not None else None,
                abs(issuance) if issuance is not None else None,
            )
    return None, None, None


def _latest_annual_revenue_ebit(
    income_statement: Optional[Dict[Any, Any]],
) -> Tuple[Optional[float], Optional[float]]:
    rows = _period_major_rows(
        income_statement, ("revenue", "ebit", "operating income", "shares", "eps")
    )
    for period in sorted(rows, key=_period_sort_key, reverse=True):
        row = rows[period]
        rev = _value_for_labels(row, ("total revenue", "revenue"))
        ebit = _value_for_labels(row, ("ebit", "operating income", "operatingincome"))
        if rev is not None and rev > 0:
            return rev, ebit
    return None, None


def measure_share_dilution(
    income_statement: Optional[Dict[Any, Any]],
    cash_flow_statement: Optional[Dict[Any, Any]],
    *,
    base_revenue: Optional[float],
    base_ebit: Optional[float],
    market_cap: Optional[float],
    share_info: Dict[str, Any],
) -> Dict[str, Any]:
    """Compute SBC burden, buyback coverage, and historical net dilution regime."""
    sbc, buybacks, issuance = _latest_cashflow_metrics(cash_flow_statement)
    annual_rev, annual_ebit = _latest_annual_revenue_ebit(income_statement)
    # Match annual cash-flow SBC against annual revenue/EBIT when available.
    rev = annual_rev if (annual_rev is not None and annual_rev > 0) else _finite(base_revenue)
    ebit = annual_ebit if annual_ebit is not None else _finite(base_ebit)
    cap = _finite(market_cap)

    sbc_to_revenue = (sbc / rev) if (sbc is not None and rev and rev > 0) else None
    sbc_to_ebit = (sbc / ebit) if (sbc is not None and ebit and ebit > 0) else None
    high_sbc_flag = bool(
        sbc_to_revenue is not None and sbc_to_revenue >= HIGH_SBC_REVENUE_THRESHOLD
    )
    buyback_yield = (buybacks / cap) if (buybacks is not None and cap and cap > 0) else None
    buybacks_cover_sbc = (
        bool(buybacks >= sbc)
        if (buybacks is not None and sbc is not None and sbc > 0)
        else None
    )

    net_share_cagr = _calculate_net_share_cagr(income_statement)
    if net_share_cagr is None:
        regime = "insufficient"
    elif net_share_cagr > DILUTION_NEUTRAL_BAND:
        regime = "net_diluter"
    elif net_share_cagr < -DILUTION_NEUTRAL_BAND:
        regime = "net_repurchaser"
    else:
        regime = "neutral"

    return {
        "diluted_shares": share_info.get("shares"),
        "basic_shares": share_info.get("basic_shares"),
        "overhang_pct": share_info.get("overhang_pct"),
        "diluted_shares_source": share_info.get("source"),
        "sbc_dollars": sbc,
        "sbc_to_revenue": round(sbc_to_revenue, 6) if sbc_to_revenue is not None else None,
        "sbc_to_ebit": round(sbc_to_ebit, 6) if sbc_to_ebit is not None else None,
        "high_sbc_flag": high_sbc_flag,
        "buyback_dollars": buybacks,
        "issuance_dollars": issuance,
        "buyback_yield": round(buyback_yield, 6) if buyback_yield is not None else None,
        "buybacks_cover_sbc": buybacks_cover_sbc,
        "net_share_cagr": round(net_share_cagr, 6) if net_share_cagr is not None else None,
        "dilution_regime": regime,
        "accounting_note": (
            "GAAP EBIT already deducts ongoing Stock-Based Compensation (ASC 718), "
            "so FCFF is not double-penalized for future grants; existing RSU/option "
            "overhang is captured via the current diluted share count."
        ),
    }
