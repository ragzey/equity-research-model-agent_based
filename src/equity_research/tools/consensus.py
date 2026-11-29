"""Labeled forward growth from Yahoo analyst estimates, not management guidance."""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Tuple

import yfinance as yf

from .cache import TTL_CONSENSUS, cache_get, cache_set

logger = logging.getLogger("ConsensusGrowth")

CONSENSUS_ABS_CAP = 0.80


def _as_growth(value: Any, *, already_decimal: bool = False) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    if not already_decimal and abs(number) > 1.5:
        number /= 100.0
    if number <= -0.50 or number > CONSENSUS_ABS_CAP:
        return None
    return number


def _as_eps(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    if abs(number) > 1_000_000:
        return None
    return number


def _lookup_key(keys: Any, targets: Tuple[str, ...]) -> Optional[Any]:
    try:
        mapping = {str(item).strip().lower(): item for item in keys}
    except Exception:
        return None
    for target in targets:
        if target in mapping:
            return mapping[target]
    return None


def _estimate_cell(frame: Any, horizon: str, metric_names: Tuple[str, ...]) -> Optional[Any]:
    """Read (horizon, metric) supporting both native yfinance rows and transposed tables."""
    index = getattr(frame, "index", None)
    columns = getattr(frame, "columns", None)
    if index is None or columns is None:
        return None

    # Native yfinance layout: period horizons (+1y, 0y) are rows; metrics (growth, avg) are columns.
    row_key = _lookup_key(index, (horizon.lower(),))
    col_key = _lookup_key(columns, metric_names)
    if row_key is not None and col_key is not None:
        try:
            return frame.loc[row_key, col_key]
        except Exception:
            pass

    # Transposed compatibility layout: horizons are columns; metrics are rows.
    t_col = _lookup_key(columns, (horizon.lower(),))
    t_row = _lookup_key(index, metric_names)
    if t_row is not None and t_col is not None:
        try:
            return frame.loc[t_row, t_col]
        except Exception:
            pass

    return None


def _growth_and_horizon_from_estimate_frame(
    frame: Any,
) -> Tuple[Optional[float], Optional[str]]:
    if frame is None or getattr(frame, "empty", None):
        return None, None
    for horizon in ("+1y", "0y"):
        parsed = _as_growth(
            _estimate_cell(frame, horizon, ("growth",)),
            already_decimal=True,
        )
        if parsed is not None:
            return parsed, horizon
    return None, None


def _growth_from_estimate_frame(frame: Any) -> Optional[float]:
    growth, _horizon = _growth_and_horizon_from_estimate_frame(frame)
    return growth


def _eps_from_estimate_frame(frame: Any) -> Tuple[Optional[float], Optional[float]]:
    if frame is None or getattr(frame, "empty", None):
        return None, None
    for horizon in ("+1y", "0y"):
        eps = _as_eps(_estimate_cell(frame, horizon, ("avg", "average", "mean")))
        growth = _as_growth(
            _estimate_cell(frame, horizon, ("growth",)),
            already_decimal=True,
        )
        if eps is not None or growth is not None:
            return eps, growth
    return None, None


def extract_consensus_growth(
    ticker: str,
    info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Read Yahoo +1y (or 0y) revenue-estimate growth when present.

    Trailing `revenueGrowth` is used only if the estimate table is missing.
    This is sell-side consensus, not a company forecast.
    """
    from .sec_api import resolve_listed_symbol

    clean = resolve_listed_symbol(ticker) or ticker.strip().upper()
    cached = cache_get("consensus", clean, TTL_CONSENSUS)
    if (
        isinstance(cached, dict)
        and "forward_eps" in cached
        and int(cached.get("schema_version") or 1) >= 2
    ):
        return cached

    source = None
    growth = None
    forward_eps = None
    eps_growth = None
    try:
        stock = yf.Ticker(clean)
        growth, horizon = _growth_and_horizon_from_estimate_frame(
            getattr(stock, "revenue_estimate", None)
        )
        if growth is not None and horizon:
            source = f"yahoo_revenue_estimate_{horizon}"
        try:
            forward_eps, eps_growth = _eps_from_estimate_frame(
                getattr(stock, "earnings_estimate", None)
            )
        except Exception:
            logger.exception("Yahoo earnings_estimate unavailable for %s", clean)
    except Exception:
        logger.exception("Yahoo estimate tables unavailable for %s", clean)

    if growth is None:
        growth = _as_growth((info or {}).get("revenueGrowth"), already_decimal=True)
        if growth is not None:
            source = "yahoo_info_revenueGrowth_trailing"

    result = {
        "growth": growth,
        "source": source,
        "label": (
            "Yahoo sell-side consensus / reported growth; not management guidance"
            if source
            else None
        ),
        "forward_eps": forward_eps,
        "eps_growth": eps_growth,
        "schema_version": 2,
    }
    if growth is not None or forward_eps is not None or eps_growth is not None:
        cache_set("consensus", clean, result)
    return result


def blend_high_growth_rate(
    historical_rate: float,
    bounds: Tuple[float, float],
    consensus: Optional[Dict[str, Any]] = None,
) -> Tuple[float, str]:
    """Average historical CAGR with consensus, then re-apply the firm-type bounds."""
    low, high = bounds
    historical = min(max(float(historical_rate), low), high)
    source = str((consensus or {}).get("source") or "")
    consensus_growth = (consensus or {}).get("growth")
    if consensus_growth is None:
        return historical, "High-growth rate from bounded historical revenue CAGR."
    if "trailing" in source.lower():
        return (
            historical,
            (
                f"High-growth rate {historical:.1%} uses bounded historical CAGR only. "
                f"{source} is trailing reported growth, not a forward estimate, so it "
                "was not blended into the DCF."
            ),
        )
    consensus_growth = min(max(float(consensus_growth), -0.50), CONSENSUS_ABS_CAP)
    blended = 0.5 * historical + 0.5 * consensus_growth
    applied = min(max(blended, low), high)
    rationale = (
        f"High-growth rate {applied:.1%} is a 50/50 blend of bounded historical "
        f"CAGR {historical:.1%} and {consensus.get('source')} {consensus_growth:.1%}, "
        f"then clipped to the firm-type band {low:.1%}-{high:.1%}. "
        "This is labeled consensus, not a management forecast."
    )
    return applied, rationale
