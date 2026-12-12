"""
Dual Engine Portfolio Synchronizer (v2)
-----------------------------------------
Merges a monthly TECHNICAL export CSV and a monthly FUNDAMENTAL export CSV,
computes four sub-scores (Momentum / Quality / Valuation / Crisis Resilience),
blends them into a penalty-adjusted Simon Score, classifies every asset into
a quadrant (including Q1A Institutional Sweet Spot), applies a manual macro
regime overlay, detects confirmed month-over-month tripwires, sizes
positions, compares against your current holdings for rebalancing, and
renders an investment-committee dashboard + PDF report.

Run locally:
    streamlit run app.py

Deploy: push this repo to GitHub and connect it at share.streamlit.io
"""

import hmac
import io
import os
from datetime import datetime

import numpy as np
import pandas as pd
import plotly.express as px
import streamlit as st

import history_store as hs
import scoring_engine as se
import quadrant_engine as qe
import regime_engine as re_
import tripwire_engine as tw
import rebalance_engine as rb
from reports import build_pdf_report

# --------------------------------------------------------------------------
# Page config
# --------------------------------------------------------------------------
st.set_page_config(
    page_title="Dual Engine Portfolio Synchronizer",
    page_icon="\U0001F4CA",
    layout="wide",
)

# --------------------------------------------------------------------------
# Column contracts (must match your exporter tools exactly)
# --------------------------------------------------------------------------
FUND_KEY = "Ticker"
TECH_KEY = "Asset"

FUND_REQUIRED = [
    "Ticker", "Section", "Layer", "Structural Weight", "Core",
    "Valuation Status", "Expectations Status", "Quality Status",
    "Valuation Multiplier", "Expectations Burden", "Quality Score",
    "Conviction Score", "Suggested $ Deployment", "Notes",
]

TECH_REQUIRED = [
    "Section", "Layer", "Asset", "Benchmark", "Status", "Health Score",
    "LT Score", "LT Score Basis", "Regime", "Sector Rank", "Sector Percentile",
    "1M Return", "3M Return", "63D Alpha vs BM", "Vol-Adjusted RS",
    "Trend R\u00b2", "RS Acceleration", "200D Trend Slope", "252D Slope",
    "12-1 Rel Mom", "Drawdown Efficiency", "Max Drawdown", "Up Capture",
    "Down Capture", "Up Capture (LT)", "Down Capture (LT)", "Crisis Alpha",
    "Crisis Alpha (LT)", "Real Days", "Data Fill %", "FX Mismatch",
]

# Without these the scores cannot be computed at all.
FUND_CRITICAL = ["Ticker", "Structural Weight", "Valuation Status", "Conviction Score"]
TECH_CRITICAL = ["Asset", "Health Score"]

_BLANK_TOKENS = {"nan", "", "-", "--", "n/a", "na", "none", "null"}


# --------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------
def parse_percent(series: pd.Series) -> pd.Series:
    cleaned = series.astype(str).str.replace("%", "", regex=False).str.strip()
    cleaned = cleaned.where(~cleaned.str.lower().isin(_BLANK_TOKENS), np.nan)
    return pd.to_numeric(cleaned, errors="coerce")


def parse_money(series: pd.Series) -> pd.Series:
    cleaned = (
        series.astype(str)
        .str.replace(",", "", regex=False)
        .str.replace("$", "", regex=False)
        .str.replace("%", "", regex=False)
        .str.strip()
    )
    cleaned = cleaned.where(~cleaned.str.lower().isin(_BLANK_TOKENS), np.nan)
    return pd.to_numeric(cleaned, errors="coerce")


def _warn_and_drop_duplicates(df: pd.DataFrame, key: str, label: str, notes: list) -> pd.DataFrame:
    dupes = df[df.duplicated(subset=[key], keep=False)][key].unique().tolist()
    if dupes:
        notes.append(
            ("warning",
             f"**{label} CSV** had duplicate {key} value(s): {', '.join(map(str, dupes))}. "
             "I kept the first occurrence of each and dropped the rest so downstream "
             "numbers aren't double-counted \u2014 worth checking your exporter for why "
             "the same ticker showed up twice.")
        )
        df = df.drop_duplicates(subset=[key], keep="first")
    return df


def load_fundamental(file, notes: list) -> pd.DataFrame:
    df = pd.read_csv(file)
    df.columns = [c.strip() for c in df.columns]
    blocking = [c for c in FUND_CRITICAL if c not in df.columns]
    if blocking:
        raise ValueError(f"Fundamental CSV is missing required column(s): {', '.join(blocking)}")
    missing = [c for c in FUND_REQUIRED if c not in df.columns]
    if missing:
        notes.append(("warning", f"**Fundamental CSV** is missing expected column(s): {missing}."))
    df["Structural Weight (%)"] = parse_percent(df["Structural Weight"])
    if "Suggested $ Deployment" in df.columns:
        df["Suggested $ Deployment"] = parse_money(df["Suggested $ Deployment"])
    for col in ["Valuation Multiplier", "Expectations Burden", "Quality Score", "Conviction Score"]:
        if col in df.columns:
            df[col] = parse_money(df[col].astype(str).str.replace("x", "", regex=False))
    df["Ticker"] = df["Ticker"].astype(str).str.strip()
    df = _warn_and_drop_duplicates(df, "Ticker", "Fundamental", notes)
    return df


def load_technical(file, notes: list) -> pd.DataFrame:
    df = pd.read_csv(file)
    df.columns = [c.strip() for c in df.columns]
    blocking = [c for c in TECH_CRITICAL if c not in df.columns]
    if blocking:
        raise ValueError(f"Technical CSV is missing required column(s): {', '.join(blocking)}")
    missing = [c for c in TECH_REQUIRED if c not in df.columns]
    if missing:
        notes.append(("warning", f"**Technical CSV** is missing expected column(s): {missing}."))
    numeric_candidates = [
        "Health Score", "LT Score", "Sector Percentile", "1M Return", "3M Return",
        "63D Alpha vs BM", "Vol-Adjusted RS", "Trend R\u00b2", "RS Acceleration",
        "200D Trend Slope", "252D Slope", "12-1 Rel Mom", "Drawdown Efficiency",
        "Max Drawdown", "Up Capture", "Down Capture", "Up Capture (LT)",
        "Down Capture (LT)", "Crisis Alpha", "Crisis Alpha (LT)", "Real Days",
        "Data Fill %",
    ]
    for col in numeric_candidates:
        if col in df.columns:
            df[col] = parse_money(df[col])
    df["Asset"] = df["Asset"].astype(str).str.strip()
    df = _warn_and_drop_duplicates(df, "Asset", "Technical", notes)

    # Structural Health Score (70% LT / 30% Health, used for quadrant
    # classification) only means anything if these two are genuinely
    # independent signals. If the Technical Engine's sidebar "Long-Term
    # Mode" checkbox was on when this export was generated, Health Score
    # is set equal to LT Score by that tool's own design - which silently
    # collapses Structural Health into a duplicate of LT Score alone, and
    # also means the euphoria/liquidity-trap vetoes and tripwires (which
    # read raw Health Score) are running on 252-day data instead of the
    # 63-day tactical signal they're meant to react to.
    if "Health Score" in df.columns and "LT Score" in df.columns:
        both = df[["Health Score", "LT Score"]].dropna()
        if len(both) >= 10:
            identical_pct = (both["Health Score"] == both["LT Score"]).mean()
            if identical_pct > 0.95:
                notes.append((
                    "warning",
                    f"**Health Score and LT Score are identical in {identical_pct:.0%} "
                    "of rows** in this Technical export. This happens when the Technical "
                    "Engine's '\U0001F6E1\uFE0F Long-Term Mode' checkbox was ON at export time "
                    "(it sets Health Score = LT Score by design). If that wasn't intended, "
                    "re-export with Long-Term Mode off - otherwise Structural Health "
                    "Score collapses to a duplicate of LT Score alone, and the vetoes/"
                    "tripwires (which read raw Health Score) are reacting to 252-day "
                    "data instead of 63-day tactical data."
                ))
    return df


# --------------------------------------------------------------------------
# Full scoring pipeline
# --------------------------------------------------------------------------
def score_merged(
    merged: pd.DataFrame, weights: dict, total_capital: float, regime: str, apply_sizing_gate: bool
) -> pd.DataFrame:
    df = merged.copy()

    df = se.compute_sub_scores(df)
    df["Euphoria Veto"] = df.apply(se.euphoria_veto, axis=1)
    df["Liquidity Trap"] = df.apply(se.liquidity_trap_veto, axis=1)

    composite = se.compute_composite_score(df, weights)
    df["Simon Score (Pre-Penalty)"] = composite.round(1)
    df["Simon Score"] = se.apply_veto_penalties(composite, df["Euphoria Veto"], df["Liquidity Trap"])

    df["Structural Health Score"] = se.compute_structural_health(df)
    df["Quadrant"] = df.apply(qe.classify_quadrant, axis=1)

    layer_col = "Layer_fund" if "Layer_fund" in df.columns else "Layer"
    section_col = "Section_fund" if "Section_fund" in df.columns else "Section"
    df = re_.apply_regime_overlay(df, regime, layer_col, section_col)
    df["Simon Score"] = (df["Simon Score"] + df["Regime Adjustment"]).clip(0, 100).round(1)

    df["Technical Multiplier"] = df["Health Score"].apply(se.technical_multiplier)
    df["Conviction Multiplier"] = (df["Conviction Score"].fillna(0) / 100.0).round(3)
    df["Computed Allocation (Pre-Quadrant-Gate) ($)"] = (
        total_capital
        * (df["Structural Weight (%)"].fillna(0) / 100.0)
        * df["Conviction Multiplier"]
        * df["Technical Multiplier"]
    ).round(0)

    if apply_sizing_gate:
        df["Quadrant Sizing Gate"] = df["Quadrant"].map(qe.QUADRANT_SIZING_GATE).fillna(0.0)
    else:
        df["Quadrant Sizing Gate"] = 1.0

    df["Computed Allocation ($)"] = (
        df["Computed Allocation (Pre-Quadrant-Gate) ($)"] * df["Quadrant Sizing Gate"]
    ).round(0)
    df.loc[df["Euphoria Veto"] | df["Liquidity Trap"], "Computed Allocation ($)"] = 0

    return df


# --------------------------------------------------------------------------
# Settings, password and history database
# --------------------------------------------------------------------------
def get_setting(name: str) -> str:
    try:
        if name in st.secrets:
            return str(st.secrets[name])
    except FileNotFoundError:  # no secrets.toml at all
        pass
    return os.environ.get(name, "")


@st.cache_resource(show_spinner=False)
def open_history(url: str):
    return hs.connect(url)


app_password = get_setting("APP_PASSWORD")
if app_password and not st.session_state.get("authed"):
    entered = st.text_input("Password", type="password")
    if entered and hmac.compare_digest(entered.encode(), app_password.encode()):
        st.session_state.authed = True
        st.rerun()
    if entered:
        st.error("Wrong password.")
    st.stop()

history_db, history_note = None, ""
database_url = get_setting("DATABASE_URL")
if database_url:
    if not app_password and not database_url.startswith("sqlite"):
        history_note = "History is off: set APP_PASSWORD too, so visitors can't read your saved months."
    else:
        try:
            history_db = open_history(database_url)
        except Exception as e:  # message withheld: it can echo connection details
            history_note = f"History is off: could not open the database ({type(e).__name__})."

# --------------------------------------------------------------------------
# UI - Sidebar
# --------------------------------------------------------------------------
st.sidebar.title("\U0001F4C1 Monthly Upload")
technical_file = st.sidebar.file_uploader("Technical Engine CSV", type=["csv"], key="tech")
fundamental_file = st.sidebar.file_uploader("Fundamental Engine CSV", type=["csv"], key="fund")

files_ready = technical_file is not None and fundamental_file is not None
current_sig = (
    (technical_file.name, technical_file.size, fundamental_file.name, fundamental_file.size)
    if files_ready else None
)

process_clicked = st.sidebar.button(
    "\u2699\ufe0f Process files",
    type="primary",
    disabled=not files_ready,
    use_container_width=True,
)
if not files_ready:
    st.sidebar.caption("Upload both files above to enable processing.")
elif st.session_state.get("data_ready") and st.session_state.get("processed_sig") == current_sig:
    st.sidebar.caption("\u2705 Processed \u2014 tweak weights/regime freely below, or re-upload new files and process again.")
else:
    st.sidebar.caption("Files loaded. Click **Process files** to parse, merge, and score them.")

st.sidebar.markdown("---")
st.sidebar.subheader("\u23F1\ufe0f Tripwire comparison (optional)")
prev_scored_file = st.sidebar.file_uploader(
    "Previous month's SCORED export (downloaded from this app last time)",
    type=["csv"], key="prev",
)

data_month = None
if history_db is not None:
    picked = st.sidebar.date_input(
        "Month this data belongs to", value=datetime.now().date(),
        help="Any day in the month. It is saved, and compared, under that month.",
    )
    data_month = picked.strftime("%Y-%m")
    st.sidebar.caption("Last month is loaded from the database automatically. An upload above overrides it.")
elif history_note:
    st.sidebar.warning(history_note)

st.sidebar.markdown("---")
st.sidebar.subheader("\U0001F4BC Current holdings (optional)")
portfolio_file = st.sidebar.file_uploader(
    "Current portfolio CSV (Ticker, Shares, Current Value)", type=["csv"], key="portfolio",
)

st.sidebar.markdown("---")
st.sidebar.subheader("\U0001F30D Macro regime overlay")
regime = st.sidebar.selectbox("Current regime", re_.REGIME_OPTIONS, index=0)
st.sidebar.caption(
    "Manual, rules-based overlay using your Section/Layer tags "
    "(e.g. royalties get boosted in Crisis mode). Not a live data feed."
)

st.sidebar.markdown("---")
st.sidebar.subheader("\u2696\ufe0f Simon Score weights")

WEIGHT_PRESETS = {
    "Conservative": {"mom": 0.20, "qual": 0.35, "val": 0.30, "crisis": 0.15},
    "Balanced": {"mom": 0.35, "qual": 0.25, "val": 0.25, "crisis": 0.15},
    "Aggressive": {"mom": 0.50, "qual": 0.15, "val": 0.20, "crisis": 0.15},
}
for slot, val in WEIGHT_PRESETS["Balanced"].items():
    st.session_state.setdefault(f"w_{slot}", val)

st.sidebar.caption("Start from a preset, then fine-tune below.")
preset_cols = st.sidebar.columns(3)
for col, (label, defaults) in zip(preset_cols, WEIGHT_PRESETS.items()):
    if col.button(label, use_container_width=True):
        for slot, val in defaults.items():
            st.session_state[f"w_{slot}"] = val
        st.rerun()

w_mom = st.sidebar.slider("Momentum weight", 0.0, 1.0, step=0.05, key="w_mom")
w_qual = st.sidebar.slider("Quality weight", 0.0, 1.0, step=0.05, key="w_qual")
w_val = st.sidebar.slider("Valuation weight", 0.0, 1.0, step=0.05, key="w_val")
w_crisis = st.sidebar.slider("Crisis Resilience weight", 0.0, 1.0, step=0.05, key="w_crisis")
weight_sum = w_mom + w_qual + w_val + w_crisis
if abs(weight_sum - 1.0) > 0.001:
    st.sidebar.caption(f"\u2696\ufe0f Weights sum to {weight_sum:.2f}, not 1.00 \u2014 the score still computes fine, just isn't a clean blend.")
st.sidebar.caption(
    "Euphoria-veto names are scored \u00d70.60, liquidity-trap names \u00d70.70, "
    "on top of whatever you dial in above."
)

st.sidebar.markdown("---")
total_capital = st.sidebar.number_input(
    "Total portfolio capital ($)", min_value=0, value=250_000, step=5_000
)

st.sidebar.markdown("---")
st.sidebar.subheader("\U0001F6AA Quadrant-gated sizing")
apply_sizing_gate = st.sidebar.checkbox(
    "Discount new deployment by quadrant quality", value=True,
)
with st.sidebar.expander("What this does"):
    st.write(
        "The raw formula (capital \u00d7 structural weight \u00d7 conviction \u00d7 "
        "technical multiplier) already zeroes out Health < 40 names, but it doesn't "
        "discount **Q3: Rented Momentum** (Health is green there) or the Neutral-status "
        "quadrants \u2014 so without this gate, Watch/Q4B names can still receive "
        "full-size dollar allocations despite having no confirmed edge. This gate "
        "gives Q1A/Q1/Q1B/Q1C 100%, Q2/Q3 35%, and everything else (Watch, Q4B, Q4C, "
        "Q4) 0% of the raw formula, for NEW money only. Euphoria/liquidity-trap vetoes "
        "still force $0 regardless of this setting."
    )

# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
st.title("\U0001F4CA Dual Engine Portfolio Synchronizer")
st.caption(
    "Monthly Conviction Allocation Machine \u2014 upload both engines to generate "
    "penalty-adjusted scores, quadrants, vetoes, confirmed tripwires, sizing, and rebalancing."
)

if not technical_file or not fundamental_file:
    st.info("Upload both the **Technical** and **Fundamental** CSVs in the sidebar to run the engine.")
    st.markdown("#### How this works")
    walk_cols = st.columns(3)
    with walk_cols[0]:
        st.markdown("**1. You upload two exports**")
        st.caption("Technical Engine CSV + Fundamental Engine CSV, matched by ticker.")
    with walk_cols[1]:
        st.markdown("**2. I blend & score**")
        st.caption("Momentum, Quality, Valuation, and Crisis Resilience roll into one penalty-adjusted Simon Score.")
    with walk_cols[2]:
        st.markdown("**3. You get a call to act on**")
        st.caption("Quadrant, sizing, vetoes, tripwires vs. last month, and rebalance suggestions \u2014 ready to export.")
    st.caption(
        "Optional add-ons in the sidebar \u2014 last month's scored export and your current "
        "holdings \u2014 unlock tripwire detection and Buy/Hold/Trim/Exit calls."
    )
    st.stop()

# Process (parse + merge) only runs when the button is clicked, or was already
# run for these exact files earlier in the session.
if process_clicked:
    with st.spinner("Parsing and merging the two exports\u2026"):
        _run_notes = []
        try:
            technical_file.seek(0)
            fundamental_file.seek(0)
            _technical_df = load_technical(technical_file, _run_notes)
            _fundamental_df = load_fundamental(fundamental_file, _run_notes)
        except ValueError as e:
            st.error(str(e))
            st.stop()
        _merged = pd.merge(
            _technical_df, _fundamental_df,
            left_on=TECH_KEY, right_on=FUND_KEY,
            how="inner", suffixes=("_tech", "_fund"),
        )
        st.session_state.update(dict(
            technical_df=_technical_df,
            fundamental_df=_fundamental_df,
            merged=_merged,
            fund_only=_fundamental_df[~_fundamental_df[FUND_KEY].isin(_technical_df[TECH_KEY])],
            tech_only=_technical_df[~_technical_df[TECH_KEY].isin(_fundamental_df[FUND_KEY])],
            run_notes=_run_notes,
            processed_sig=current_sig,
            data_ready=True,
        ))
    st.toast("Files processed \u2014 dashboard is up to date.", icon="\u2705")

# Files changed since the last successful process -> treat cached data as stale.
if st.session_state.get("processed_sig") != current_sig:
    st.session_state.data_ready = False

if not st.session_state.get("data_ready"):
    st.info(
        "Technical and Fundamental files are loaded. Click **\u2699\ufe0f Process files** in the "
        "sidebar to parse, merge, and score them."
    )
    st.stop()

merged = st.session_state.merged
fund_only = st.session_state.fund_only
tech_only = st.session_state.tech_only
run_notes = st.session_state.run_notes

weights = {"momentum": w_mom, "quality": w_qual, "valuation": w_val, "crisis": w_crisis}
scored = score_merged(merged, weights, total_capital, regime, apply_sizing_gate)

# ---- Session notes ---------------------------------------------------------
if run_notes:
    with st.expander(f"\U0001F4DD What I noticed this run ({len(run_notes)})", expanded=False):
        for kind, msg in run_notes:
            (st.warning if kind == "warning" else st.info)(msg)

# ---- Top metrics ----------------------------------------------------------
c1, c2, c3, c4, c5, c6 = st.columns(6)
c1.metric("Dual-Engine Assets", len(scored))
c2.metric("Q1A Sweet Spot", int((scored["Quadrant"] == "Q1A: Institutional Sweet Spot").sum()))
c3.metric("Euphoria Alerts", int(scored["Euphoria Veto"].sum()))
c4.metric("Liquidity Traps", int(scored["Liquidity Trap"].sum()))
c5.metric("Fundamental-only", len(fund_only))
c6.metric("Technical-only", len(tech_only))

if regime != "Neutral (no adjustment)":
    st.caption(f"\U0001F30D Regime overlay active: **{regime}** \u2014 scores above already include the adjustment.")

n_eup = int(scored["Euphoria Veto"].sum())
n_lt = int(scored["Liquidity Trap"].sum())
if n_eup or n_lt:
    bits = []
    if n_eup:
        bits.append(f"{n_eup} name(s) hit an Euphoria Veto (scored \u00d70.60)")
    if n_lt:
        bits.append(f"{n_lt} name(s) hit a Liquidity Trap (scored \u00d70.70)")
    st.caption("\u26a1 " + " and ".join(bits) + " \u2014 see the Quadrant breakdown below for which ones.")

total_suggested = scored["Computed Allocation ($)"].sum()
utilization = (total_suggested / total_capital * 100) if total_capital else 0
u1, u2 = st.columns(2)
u1.metric("Total Suggested New Deployment", f"${total_suggested:,.0f}")
u2.metric("Capital Utilization", f"{utilization:.0f}%", help="Suggested deployment as a % of total portfolio capital.")
if utilization > 100:
    st.warning(
        f"\u26a0\ufe0f Suggested new deployment (${total_suggested:,.0f}) is above your stated "
        f"capital (${total_capital:,.0f}) \u2014 and that's expected, not a bug. Each name is sized "
        "independently from its own structural weight, so the book can add up to more than "
        "100% even with quadrant gating on. Read the ranking as a priority order for a "
        "limited monthly contribution, not a shopping list to fill all at once."
    )

st.markdown("---")

# ---- Tripwires --------------------------------------------------------
st.subheader("\U0001F6A8 What changed since last month")
prev_scored, prev_source = None, ""
try:
    if prev_scored_file is not None:
        prev_scored_file.seek(0)
        prev_scored, prev_source = pd.read_csv(prev_scored_file), "the uploaded export"
    elif history_db is not None:
        prev_month, prev_scored = hs.load_previous(history_db, data_month)
        prev_source = f"saved month {prev_month}"
except Exception as e:
    st.warning(f"Could not load the previous month ({type(e).__name__}).")

if prev_scored is not None:
    st.caption(f"Comparing against {prev_source}.")
    try:

        # Quadrant Momentum (Phase 1: informational only, does not affect
        # Computed Allocation $). Reuses the same prev_scored upload the
        # tripwire detector already relies on - no new file, no new state.
        if "Quadrant" in prev_scored.columns and TECH_KEY in prev_scored.columns:
            prev_quad_map = prev_scored.set_index(TECH_KEY)["Quadrant"]
            scored["Prev Quadrant"] = scored[TECH_KEY].map(prev_quad_map)
            scored["Quadrant Momentum"] = scored.apply(
                lambda r: qe.quadrant_momentum(r["Prev Quadrant"], r["Quadrant"]), axis=1
            )
            scored["Quadrant Momentum Label"] = scored["Quadrant Momentum"].map(
                qe.QUADRANT_MOMENTUM_LABELS
            )

        # Plain-language recap comparing this run to the prior upload, before the raw table.
        story_bits = []
        if "Quadrant" in prev_scored.columns:
            prev_q1a = int((prev_scored["Quadrant"] == "Q1A: Institutional Sweet Spot").sum())
            cur_q1a = int((scored["Quadrant"] == "Q1A: Institutional Sweet Spot").sum())
            delta = cur_q1a - prev_q1a
            if delta > 0:
                story_bits.append(f"**{delta} more** name(s) moved into Q1A: Institutional Sweet Spot ({prev_q1a} \u2192 {cur_q1a}).")
            elif delta < 0:
                story_bits.append(f"**{-delta} fewer** name(s) are in Q1A: Institutional Sweet Spot now ({prev_q1a} \u2192 {cur_q1a}).")
        if "Euphoria Veto" in prev_scored.columns:
            prev_eup = int(pd.Series(prev_scored["Euphoria Veto"]).astype(str).str.lower().eq("true").sum())
            cur_eup = int(scored["Euphoria Veto"].sum())
            if cur_eup != prev_eup:
                story_bits.append(f"Euphoria vetoes went from {prev_eup} to {cur_eup}.")
        if "Liquidity Trap" in prev_scored.columns:
            prev_lt = int(pd.Series(prev_scored["Liquidity Trap"]).astype(str).str.lower().eq("true").sum())
            cur_lt = int(scored["Liquidity Trap"].sum())
            if cur_lt != prev_lt:
                story_bits.append(f"Liquidity traps went from {prev_lt} to {cur_lt}.")

        if "Quadrant Momentum" in scored.columns:
            n_up = int(scored["Quadrant Momentum"].fillna(0).gt(0).sum())
            n_down = int(scored["Quadrant Momentum"].fillna(0).lt(0).sum())
            if n_up or n_down:
                story_bits.append(
                    f"Quadrant Momentum: {n_up} name(s) upgraded, {n_down} downgraded "
                    "since last month\u2014see the Quadrant breakdown below."
                )

        tripwires = tw.detect_tripwires(scored, prev_scored)
        if not tripwires.empty:
            story_bits.append(f"{len(tripwires)} threshold crossing(s) fired this month \u2014 see the table below.")

        if story_bits:
            st.markdown(" ".join(story_bits))
        else:
            st.caption("Nothing material shifted versus the previous month.")

        if tripwires.empty:
            st.write("No threshold crossings detected vs. the previous month.")
        else:
            st.dataframe(tripwires, width="stretch", hide_index=True)
            st.caption(
                "Upward Health crossings are marked Confirmed only when 63D Alpha vs "
                "Benchmark is positive and the current Regime isn't Bear."
            )
    except Exception as e:
        tripwires = pd.DataFrame()
        st.warning(f"Could not compare to previous export: {e}")
else:
    tripwires = pd.DataFrame()
    st.caption("No earlier month yet: upload last month's scored export, or save this month to history, to enable tripwires.")

st.markdown("---")

# ---- Heatmap ----------------------------------------------------------
st.subheader("\U0001F5FA\ufe0f Structural Health vs. Conviction Heat Map")
st.caption(
    "X-axis is **Structural Health** (70% LT Score / 30% Health Score) - the "
    "signal that now drives quadrant color. Raw Health Score (tactical, still "
    "the deployment throttle and tripwire input) is in the hover tooltip."
)
plot_df = scored.copy()
plot_df["Deployment Size"] = plot_df["Computed Allocation ($)"].clip(lower=100)
fig = px.scatter(
    plot_df,
    x="Structural Health Score", y="Conviction Score",
    color="Quadrant", size="Deployment Size",
    hover_name=TECH_KEY,
    hover_data=["Simon Score", "Health Score", "Computed Allocation ($)", "Valuation Status"],
    color_discrete_map=qe.QUADRANT_COLORS,
    height=550,
)
fig.add_vline(x=60, line_dash="dot", line_color="gray")
fig.add_hline(y=65, line_dash="dot", line_color="gray")
st.plotly_chart(fig, width="stretch")

st.markdown("---")

# ---- Quadrant tabs ------------------------------------------------------
st.subheader("\U0001F4CB Quadrant breakdown")
display_cols = [
    TECH_KEY, "Section_tech", "Simon Score", "Momentum Score", "Quality Composite",
    "Valuation Score", "Crisis Resilience Score", "Structural Health Score", "Health Score",
    "Conviction Score",
    "Valuation Status", "Expectations Burden", "Euphoria Veto", "Liquidity Trap",
    "Regime Adjustment", "Technical Multiplier", "Quadrant Sizing Gate",
    "Prev Quadrant", "Quadrant Momentum Label",
    "Computed Allocation (Pre-Quadrant-Gate) ($)", "Computed Allocation ($)",
]
display_cols = [c for c in display_cols if c in scored.columns]

tabs = st.tabs([q for q in qe.QUADRANT_ORDER] + ["All assets"])
for tab, name in zip(tabs[:-1], qe.QUADRANT_ORDER):
    with tab:
        sub = scored[scored["Quadrant"] == name][display_cols].sort_values(
            "Simon Score", ascending=False
        )
        st.dataframe(sub, width="stretch", hide_index=True)

with tabs[-1]:
    st.dataframe(
        scored[display_cols].sort_values("Simon Score", ascending=False),
        width="stretch", hide_index=True,
    )

st.markdown("---")

# ---- Portfolio rebalancing ------------------------------------------------
st.subheader("\U0001F504 Portfolio Rebalancing")
if portfolio_file is not None:
    try:
        portfolio_file.seek(0)
        portfolio_df = rb.load_portfolio(portfolio_file)
        weight_total = st.session_state.fundamental_df["Structural Weight (%)"].sum()
        rebalance_df, unmatched_holdings = rb.compute_rebalance(scored, portfolio_df, weight_total)
        st.caption(
            "Target weight is the Structural Weight from your Fundamental CSV. "
            "Weak technicals only pause new buying; Exit is reserved for vetoed names, "
            "Q4: Broken and zero-weight names."
        )
        rebal_cols = [
            TECH_KEY, "Held", "Current Value", "Current Weight (%)", "Target Weight (%)",
            "Quadrant", "Euphoria Veto", "Liquidity Trap", "Recommendation",
        ]
        rebal_cols = [c for c in rebal_cols if c in rebalance_df.columns]
        st.dataframe(
            rebalance_df[rebal_cols].sort_values("Held", ascending=False),
            width="stretch", hide_index=True,
        )
        if not unmatched_holdings.empty:
            st.caption(
                f"\u26a0\ufe0f {len(unmatched_holdings)} held ticker(s) not found in this month's "
                "dual-engine universe (no technical and/or fundamental match): "
                + ", ".join(unmatched_holdings['Ticker'].tolist())
            )
    except Exception as e:
        st.warning(f"Could not process portfolio file: {e}")
        rebalance_df = pd.DataFrame()
else:
    rebalance_df = pd.DataFrame()
    st.caption(
        "Upload your current holdings CSV (columns: Ticker, Shares, Current Value) "
        "in the sidebar to get Buy More / Hold / Trim / Exit recommendations."
    )

st.markdown("---")

# ---- Coverage gaps ------------------------------------------------------
with st.expander(f"\U0001F50D Fundamental-only tickers ({len(fund_only)}) \u2014 no technical match"):
    st.dataframe(fund_only, width="stretch", hide_index=True)
with st.expander(f"\U0001F50D Technical-only tickers ({len(tech_only)}) \u2014 no fundamental match"):
    st.dataframe(tech_only, width="stretch", hide_index=True)

st.markdown("---")

# ---- History --------------------------------------------------------------
if history_db is not None:
    st.subheader("\U0001F5C4\ufe0f Month-by-month history")
    try:
        already = data_month in hs.saved_months(history_db)
        label = f"Replace saved {data_month}" if already else f"Save {data_month} to history"
        if st.button(label, type="primary"):
            n_saved = hs.save_month(history_db, data_month, scored)
            st.success(f"Saved {n_saved} assets for {data_month}.")
        history_df = hs.load_all(history_db)
        if history_df.empty:
            st.caption("Nothing saved yet.")
        else:
            metric = st.selectbox(
                "Measure", ["Simon Score", "Health Score", "Conviction Score", "Computed Allocation ($)"]
            )
            top_assets = scored.sort_values("Simon Score", ascending=False)[TECH_KEY].head(5).tolist()
            chosen = st.multiselect(
                "Assets", sorted(history_df[TECH_KEY].unique()),
                default=[a for a in top_assets if a in set(history_df[TECH_KEY])],
            )
            shown = history_df[history_df[TECH_KEY].isin(chosen)]
            if not shown.empty:
                trend = px.line(shown, x="Month", y=metric, color=TECH_KEY, markers=True)
                trend.update_xaxes(type="category")
                st.plotly_chart(trend, width="stretch")
                st.dataframe(
                    shown.pivot(index=TECH_KEY, columns="Month", values="Quadrant"), width="stretch"
                )
    except Exception as e:
        st.warning(f"History is unavailable right now ({type(e).__name__}).")
    st.markdown("---")

# ---- Exports ------------------------------------------------------------
st.subheader("\U0001F4E4 Exports")
col_a, col_b = st.columns(2)

csv_buffer = io.StringIO()
scored.to_csv(csv_buffer, index=False)
today = datetime.now().strftime("%Y-%m-%d")

with col_a:
    st.download_button(
        "\u2b07\ufe0f Download scored CSV (use as next month's tripwire baseline)",
        data=csv_buffer.getvalue(),
        file_name=f"scored_export_{today}.csv",
        mime="text/csv",
    )

with col_b:
    pdf_bytes = build_pdf_report(scored, tripwires, rebalance_df, total_capital, today, regime)
    st.download_button(
        "\u2b07\ufe0f Download Investment Committee PDF",
        data=pdf_bytes,
        file_name=f"committee_report_{today}.pdf",
        mime="application/pdf",
    )

# ---- Run recap --------------------------------------------------------
st.markdown("---")
top_names = scored.sort_values("Simon Score", ascending=False).head(3)
recap_lines = [f"**This run, in brief:**"]
if not top_names.empty:
    top_str = ", ".join(
        f"{row[TECH_KEY]} ({row['Simon Score']:.0f})" for _, row in top_names.iterrows()
    )
    recap_lines.append(f"- Top-ranked: {top_str}")
recap_lines.append(f"- Suggested new deployment: ${total_suggested:,.0f} ({utilization:.0f}% of capital)")
if not tripwires.empty:
    recap_lines.append(f"- {len(tripwires)} tripwire(s) fired since last month")
if n_eup or n_lt:
    recap_lines.append(f"- {n_eup} Euphoria Veto(s), {n_lt} Liquidity Trap(s) held back from full sizing")
st.caption("\n".join(recap_lines))
