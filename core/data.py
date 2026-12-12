import numpy as np
import pandas as pd
import yfinance as yf
import streamlit as st
import exchange_calendars as xcals
from core.config import MARKETS
@st.cache_data(ttl=86400, show_spinner=False)
def calendar_sessions(market, start, end):
    cal=xcals.get_calendar(MARKETS[market]["calendar"], start=start, end=end)
    schedule=cal.schedule.loc[start:end]
    return schedule
@st.cache_data(ttl=3600, show_spinner=False)
def history(ticker):
    start=(pd.Timestamp.now(tz="UTC")-pd.DateOffset(years=7)).date()
    d=yf.Ticker(ticker).history(start=str(start), interval="1d",auto_adjust=True,raise_errors=True)
    if d.empty: raise ValueError("No daily price history")
    d=d.rename(columns=str.lower)
    d.index=pd.DatetimeIndex(d.index).tz_localize(None).normalize()
    d=d[~d.index.duplicated(keep="last")].sort_index()
    return d[["open","high","low","close","volume"]].dropna()
def completed(d, market):
    now=pd.Timestamp.now(tz="UTC")
    start=str(d.index.min().date()); end=str((now+pd.Timedelta(days=14)).date())
    sched=calendar_sessions(market,start,end)
    ix=pd.DatetimeIndex(sched.index).tz_localize(None).normalize()
    closes=pd.to_datetime(sched["close"],utc=True)
    valid=ix[(closes<=now).to_numpy()]
    return d.loc[d.index.isin(valid)].copy(), sched

def _positive(value):
    try:
        number=float(value)
    except (TypeError, ValueError):
        return None
    return number if np.isfinite(number) and number>0 else None

def _fast(ticker_obj, key):
    try:
        return ticker_obj.fast_info[key]
    except Exception:
        return None

def _snapshot(ticker):
    t=yf.Ticker(ticker)
    try:
        info=t.get_info() or {}
    except Exception as info_error:
        info={}
        info_failure=f"{type(info_error).__name__}: {info_error}"
    else:
        info_failure=None
    kind=info.get("quoteType")
    if kind and kind!="EQUITY": raise ValueError(f"Unsupported instrument type: {kind}")
    quote=info.get("currency") or _fast(t,"currency")
    raw=_positive(info.get("marketCap"))
    source="Provider info marketCap"
    if raw is None:
        raw=_positive(_fast(t,"market_cap"))
        source="Provider fast_info market_cap fallback"
    if raw is None:
        price=_positive(_fast(t,"last_price")); shares=_positive(_fast(t,"shares"))
        if price is not None and shares is not None:
            raw=price*shares
            source="Estimated fast_info last_price x shares fallback"
    if raw is None:
        detail=f"; info request failed: {info_failure}" if info_failure else ""
        raise ValueError("Market cap unavailable from info and fast_info"+detail)
    return raw, quote, source, info, t

@st.cache_data(ttl=21600, show_spinner=False)
def cap(ticker, market):
    raw, quote, source, info, t = _snapshot(ticker)
    expected=MARKETS[market]["currency"]
    if quote==expected:
        return raw, f"{source}; quote currency {quote}; current snapshot"
    if market=="UK" and quote in ("GBp","GBX"):
        price=info.get("currentPrice") or info.get("regularMarketPrice") or _fast(t,"last_price")
        shares=info.get("sharesOutstanding") or _fast(t,"shares")
        if not price or not shares: raise ValueError("GBp quote: need price and shares to validate market-cap scale")
        estimate=float(price)/100*float(shares)
        if estimate<=0: raise ValueError("Invalid shares/price for GBP validation")
        if abs(raw/estimate-1)<0.2:
            return raw,f"{source}; GBP scale validated against GBp price x shares / 100 (20% tolerance)"
        if abs((raw/100)/estimate-1)<0.2:
            return raw/100,f"{source}; pence scale validated against shares; converted to GBP"
        raise ValueError("Ambiguous marketCap scale: disagrees with GBp price x shares / 100")
    raise ValueError(f"Unsupported or missing quote currency {quote!r}; no automatic FX conversion")
