"""Compares current holdings (uploaded) against your intended portfolio and
issues Buy More / Hold / Trim / Exit / New Buy recommendations.

Target weight is the Structural Weight from the Fundamental CSV (the intended
size of the position), NOT this month's new-money allocation. Quadrant gating
and weak Health only block new buying; they never trigger a sale by themselves.
Exit is reserved for vetoed names, Q4: Broken, and names whose Structural
Weight is explicitly zero.

Expected current-portfolio CSV columns (case-insensitive match on Ticker):
    Ticker, Shares, Cost Basis (optional), Current Value (or Current Price + Shares)
"""

import numpy as np
import pandas as pd

SWEET_SPOT_QUADRANTS = {"Q1A: Institutional Sweet Spot", "Q1: Macro Anchor"}


def _to_number(series: pd.Series) -> pd.Series:
    """Accepts plain numbers and formatted text such as "$10,000" or "1,250"."""
    cleaned = series.astype(str).str.replace(r"[$,\s]", "", regex=True)
    return pd.to_numeric(cleaned, errors="coerce")


def load_portfolio(file) -> pd.DataFrame:
    df = pd.read_csv(file)
    df.columns = [c.strip() for c in df.columns]
    by_lower = {c.lower(): c for c in df.columns}
    renames = {by_lower.get("ticker", df.columns[0]): "Ticker"}
    for name in ("Shares", "Current Value", "Current Price"):
        if name.lower() in by_lower:
            renames[by_lower[name.lower()]] = name
    df = df.rename(columns=renames)
    df["Ticker"] = df["Ticker"].astype(str).str.strip()
    for name in ("Shares", "Current Value", "Current Price"):
        if name in df.columns:
            df[name] = _to_number(df[name])
    if "Current Value" not in df.columns:
        if not {"Current Price", "Shares"}.issubset(df.columns):
            raise ValueError("needs a 'Current Value' column, or both 'Current Price' and 'Shares'")
        df["Current Value"] = df["Current Price"] * df["Shares"]

    # Several lots of one ticker are one position. If any lot's value is
    # unreadable, the whole position is unknown rather than understated.
    value = df.groupby("Ticker", sort=False)["Current Value"].agg(lambda v: v.sum(skipna=False))
    out = value.reset_index()
    if "Shares" in df.columns:
        out["Shares"] = out["Ticker"].map(df.groupby("Ticker")["Shares"].sum(min_count=1))
    return out


def _recommend(row) -> str:
    held = bool(row.get("Held"))
    veto = bool(row.get("Euphoria Veto")) or bool(row.get("Liquidity Trap"))
    quadrant = row.get("Quadrant", "")
    current, target = row.get("Current Weight (%)"), row.get("Target Weight (%)")
    new_money = row.get("Computed Allocation ($)", 0) > 0

    if not held:
        if not veto and quadrant in SWEET_SPOT_QUADRANTS and new_money:
            return "\U0001F195 New Buy"
        return "\u2014 No Action"

    if veto or quadrant == "Q4: Broken":
        return "\U0001F534 Exit"
    if pd.isna(current):
        return "\u26a0\ufe0f Check holding value"
    if pd.isna(target):
        return "\u26a0\ufe0f Check structural weight"
    if target == 0:
        return "\U0001F534 Exit"
    if current > target * 1.25:
        return "\U0001F7E1 Trim"
    if current < target * 0.75 and new_money:
        return "\U0001F7E2 Buy More"
    return "\u26aa Hold"


def compute_rebalance(scored: pd.DataFrame, portfolio_df: pd.DataFrame, weight_total: float):
    """`weight_total` is the sum of Structural Weight (%) across the whole
    Fundamental CSV. Above 100 the targets are scaled down to add up to 100;
    otherwise they are used as given (the remainder is treated as cash)."""
    merged = scored.merge(
        portfolio_df, left_on="Asset", right_on="Ticker", how="left",
        suffixes=("", "_pos"), indicator="_match",
    )
    merged["Held"] = merged.pop("_match") == "both"

    total_value = portfolio_df["Current Value"].sum()
    if total_value > 0:
        merged["Current Weight (%)"] = (merged["Current Value"] / total_value * 100).round(2)
    else:
        merged["Current Weight (%)"] = np.nan

    scale = 100.0 / weight_total if weight_total > 100 else 1.0
    merged["Target Weight (%)"] = (merged["Structural Weight (%)"] * scale).round(2)

    merged["Recommendation"] = merged.apply(_recommend, axis=1)

    # Also surface holdings that don't appear in the scored dual-engine universe at all
    unmatched = portfolio_df[~portfolio_df["Ticker"].isin(scored["Asset"])]

    return merged, unmatched
