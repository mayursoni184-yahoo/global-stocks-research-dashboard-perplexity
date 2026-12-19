import time
import numpy as np
import pandas as pd
import streamlit as st
import yfinance as yf
from core.config import WINDOWS
from core.data import cap, calendar_sessions
from core.historical import indicators, records, calculate_historical_study_summary, calculate_window_metrics_vectorized

KEY="live_us_v1"
RATE_MARKERS=["ratelimit","too many requests","rate limit","429"]
RETRY_WAITS=[15,30,60]
FLAG_LABELS={
    "volume_pass":"Volume > 1.5x 5-day average (today included)",
    "candle_pass":"Open-to-now candle > +2%",
    "sma20_pass":"Price > 20-day SMA",
    "sma200_pass":"Price > 200-day SMA",
    "weekly_sma_pass":"Last completed weekly close > weekly 20 SMA",
    "atr_pass":"ATR(14) > 3% of price",
    "daily_rsi_pass":"Daily RSI between 55 and 90",
    "weekly_rsi_pass":"Weekly RSI at least 55",
    "prior_close_pass":"Price > previous close",
    "two_day_close_pass":"Price > close two sessions ago",
}

def is_rate_limit(message):
    text=str(message).lower()
    return any(x in text for x in RATE_MARKERS)

def market_context(now, schedule):
    opens=pd.to_datetime(schedule["open"],utc=True)
    closes=pd.to_datetime(schedule["close"],utc=True)
    idx=pd.DatetimeIndex(schedule.index).tz_localize(None).normalize()
    open_mask=((opens<=now)&(now<closes)).to_numpy()
    done_mask=(closes<=now).to_numpy()
    if not done_mask.any(): raise ValueError("No completed session in calendar range")
    ctx=dict(is_open=False,session=None,close_utc=None,last_completed=idx[done_mask].max())
    if open_mask.any():
        pos=int(np.flatnonzero(open_mask)[0])
        ctx.update(is_open=True,session=idx[pos],close_utc=closes.iloc[pos])
    return ctx

def _clean(d):
    d=d.rename(columns=str.lower)
    d.index=pd.DatetimeIndex(d.index).tz_localize(None).normalize()
    d=d[~d.index.duplicated(keep="last")].sort_index()
    return d[["open","high","low","close","volume"]].dropna()

@st.cache_data(ttl=21600, show_spinner=False)
def base_history(ticker, last_completed):
    # Keyed by the last completed session so a partial same-day bar is never cached as complete.
    start=(pd.Timestamp.now(tz="UTC")-pd.DateOffset(years=7)).date()
    d=yf.Ticker(ticker).history(start=str(start),interval="1d",auto_adjust=True,raise_errors=True)
    if d.empty: raise ValueError("No daily price history")
    d=_clean(d)
    return d.loc[d.index<=pd.Timestamp(last_completed)]

def fetch_live_bar(ticker, session):
    d=yf.Ticker(ticker).history(period="5d",interval="1d",auto_adjust=True,raise_errors=True)
    if d.empty: return None
    d=_clean(d)
    row=d.loc[d.index==pd.Timestamp(session)]
    return None if row.empty else row

def with_retry(call, sleep=time.sleep, note=None):
    attempt=0
    while True:
        try:
            return call()
        except Exception as e:
            if not is_rate_limit(f"{type(e).__name__}: {e}") or attempt>=len(RETRY_WAITS): raise
            wait=RETRY_WAITS[attempt]; attempt+=1
            if note: note(f"Rate limited — waiting {wait}s (retry {attempt}/{len(RETRY_WAITS)})")
            sleep(wait)

def classify(flags):
    failed=[k for k in FLAG_LABELS if not bool(flags.get(k))]
    if not failed: return "pass",[]
    return ("near" if len(failed)==1 else "other"),failed

def same_day_records(d, stock):
    cutoff=pd.Timestamp.now(tz="UTC").tz_localize(None).normalize()-pd.DateOffset(years=5)
    sig=np.flatnonzero((d.all_filters_pass & (d.index>=cutoff)).to_numpy())
    if len(sig)==0: return pd.DataFrame()
    out=pd.DataFrame({"ticker":stock.ticker,"signal_date":d.index[sig],"entry_status":"Same-day close entry"})
    for label,n in WINDOWS.items():
        include_min=label in ["30d","60d","90d","6m","12m"]
        maxima,minima,hits=calculate_window_metrics_vectorized(d,sig,n,include_min)
        out["max_ret_"+label]=maxima
        out["hit_10pct_"+label]=pd.array(hits,dtype="boolean")
        if include_min: out["min_ret_"+label]=minima
    return out

def evaluate_stock(stock, base, live_row, schedule):
    data=pd.concat([base,live_row]) if live_row is not None else base
    full=indicators(data,schedule)
    last=full.iloc[-1]
    flags={k:bool(last[k]) for k in FLAG_LABELS}
    prev=full.close.iloc[-2] if len(full)>1 else np.nan
    metrics=dict(price=float(last.close),change_pct=float((last.close/prev-1)*100) if prev==prev else np.nan,
        open_to_now_pct=float(last.daily_candle_return_pct),volume=float(last.volume),
        volume_ratio=float(last.volume/last.volume_sma_5) if last.volume_sma_5 else np.nan,
        daily_rsi=float(last.daily_rsi_14),weekly_rsi=float(last.weekly_rsi_14),atr_pct=float(last.atr_pct),
        bar_date=full.index[-1])
    return flags,metrics

def history_stats(rec):
    if rec is None or rec.empty: return dict(past_signals=0,past_hit_30d=np.nan,past_med_max_30d=np.nan,past_completed_30d=0)
    h=rec["hit_10pct_30d"].dropna(); m=rec["max_ret_30d"].dropna()
    return dict(past_signals=len(rec),past_completed_30d=len(h),
        past_hit_30d=float(h.astype(float).mean()*100) if len(h) else np.nan,
        past_med_max_30d=float(m.median()) if len(m) else np.nan)

def scan_universe(universe, ctx, schedule, progress, fetch_base=None, fetch_live=None, sleep=time.sleep):
    fetch_base=fetch_base or base_history; fetch_live=fetch_live or fetch_live_bar
    rows=[]; diag=[]; rec_frames=[]; same_frames=[]; consecutive=0; aborted=False
    last_completed=str(ctx["last_completed"].date()); total=len(universe)
    for i,(_,stock) in enumerate(universe.iterrows(),1):
        note=lambda text,t=stock.ticker: progress(i-1,total,f"{t}: {text}")
        progress(i-1,total,stock.ticker)
        d=dict(ticker=stock.ticker,name=stock["name"])
        try:
            base=with_retry(lambda: fetch_base(stock.ticker,last_completed),sleep,note)
            if len(base)<200:
                d.update(status="Insufficient history",detail=f"{len(base)} completed rows"); diag.append(d); consecutive=0; continue
            live=None
            if ctx["is_open"]:
                live=with_retry(lambda: fetch_live(stock.ticker,ctx["session"]),sleep,note)
                if live is None:
                    d.update(status="No live bar yet",detail="Provider returned no bar for today"); diag.append(d); consecutive=0; continue
            consecutive=0
            full_hist=indicators(base,schedule)
            rec=records(full_hist,stock,np.nan)
            if not rec.empty: rec_frames.append(rec)
            same=same_day_records(full_hist,stock)
            if not same.empty: same_frames.append(same)
            flags,metrics=evaluate_stock(stock,base,live,schedule)
            kind,failed=classify(flags)
            row=dict(ticker=stock.ticker,name=stock["name"],kind=kind,failed=[FLAG_LABELS[k] for k in failed],**metrics,**history_stats(rec))
            row.update({k:v for k,v in flags.items()})
            rows.append(row)
            d.update(status={"pass":"Passes all filters","near":"Fails one filter","other":"Fails 2+ filters"}[kind],
                     detail="; ".join(FLAG_LABELS[k] for k in failed),bar_date=str(metrics["bar_date"].date()),
                     stale_base=bool(base.index.max()<ctx["last_completed"]))
        except Exception as e:
            text=f"{type(e).__name__}: {e}"
            d.update(status="Rate limited" if is_rate_limit(text) else "Error",detail=text)
            consecutive=consecutive+1 if is_rate_limit(text) else 0
            if consecutive>=3: aborted=True
        diag.append(d)
        if aborted: break
        sleep(0.1)
    return pd.DataFrame(rows),pd.DataFrame(diag),rec_frames,same_frames,aborted

def attach_caps(rows, threshold, cap_fn=None, sleep=time.sleep):
    cap_fn=cap_fn or cap
    out=rows.copy()
    out["market_cap"]=np.nan; out["cap_status"]="Not checked"
    for idx,r in out.iterrows():
        if r["kind"] not in ("pass","near"): continue
        try:
            value,note=with_retry(lambda: cap_fn(r["ticker"],"US"),sleep)
            out.loc[idx,"market_cap"]=value
            out.loc[idx,"cap_status"]="Eligible" if value>threshold else "At/below threshold"
        except Exception as e:
            out.loc[idx,"cap_status"]=f"Unavailable: {type(e).__name__}: {e}"[:140]
    return out

def universe_choices():
    choices={}
    saved=st.session_state.get("universe_US")
    if saved is not None: choices["Nasdaq-100 + Dow (loaded on the US page)"]=lambda: saved[0]
    else:
        from core.universes import load
        choices["Nasdaq-100 + Dow"]=lambda: load("US")[0]
    ex=st.session_state.get("expanded_us_v1")
    if ex and ex.get("diag"):
        ok=[r["ticker"] for r in ex["diag"] if r.get("status") in ("Signals found","No matching signal")]
        if ok:
            def build(ok=ok,ex=ex):
                u=ex["u"]; return u.loc[u.ticker.isin(ok)].reset_index(drop=True)
            choices[f"Expanded study: {len(ok):,} stocks already found above $1bn"]=build
    return choices

def _fmt_table(frame, cols):
    return frame[cols].rename(columns=cols)

def render_live_us(now=None):
    st.title("Live US — Today's Candidates")
    st.caption("Applies the same ten-condition filter used in the historical studies to today's bar. Research tool, not investment advice.")
    now=now if now is not None else pd.Timestamp.now(tz="UTC")
    try:
        schedule=calendar_sessions("US",f"{now.year-8}-01-01",str((now+pd.Timedelta(days=14)).date()))
        ctx=market_context(now,schedule)
    except Exception as e:
        st.error(f"Trading calendar unavailable: {type(e).__name__}: {e}"); return
    eastern=now.tz_convert("America/New_York")
    if ctx["is_open"]:
        close_et=ctx["close_utc"].tz_convert("America/New_York")
        st.success(f"US market OPEN — provisional mode. It is {eastern:%H:%M} ET; today's session closes {close_et:%H:%M} ET.")
        st.warning("Today's bar is incomplete. Volume so far can only rise, but price, RSI and candle can still change, so a stock can pass now and fail by the close. The historical tables below assume entry at a CLOSE after the signal day is complete, not an intraday price.")
    else:
        st.info(f"US market CLOSED ({eastern:%a %H:%M} ET). Showing the latest completed session: {ctx['last_completed']:%Y-%m-%d}. These are end-of-day confirmed.")
    choices=universe_choices()
    c1,c2=st.columns(2)
    with c1: pick=st.selectbox("Universe",list(choices),key="lv_universe")
    with c2: threshold=st.selectbox("Minimum current market cap (USD)",[500_000_000,1_000_000_000],format_func=lambda v:f"> ${v/1e9:g} billion",key="lv_threshold")
    st.caption("Scan time grows with universe size: each stock needs price history on the first scan and one live request on later scans. A rate-limit abort leaves a partial result, clearly labelled.")
    if st.button("Scan now",type="primary",key="lv_scan"):
        try: universe=choices[pick]().sort_values("ticker").reset_index(drop=True)
        except Exception as e:
            st.error(f"Universe unavailable: {type(e).__name__}: {e}"); return
        bar=st.progress(0.0); msg=st.empty()
        def progress(done,total,text): bar.progress(min(1.0,done/total)); msg.write(f"{done}/{total} — {text}")
        rows,diag,rec_frames,same_frames,aborted=scan_universe(universe,ctx,schedule,progress)
        msg.write("Checking market caps for candidates..."); 
        if not rows.empty: rows=attach_caps(rows,threshold)
        bar.empty(); msg.empty()
        st.session_state[KEY]=dict(rows=rows,diag=diag,hist=pd.concat(rec_frames,ignore_index=True) if rec_frames else pd.DataFrame(),
            same=pd.concat(same_frames,ignore_index=True) if same_frames else pd.DataFrame(),aborted=aborted,ctx=ctx,
            threshold=threshold,universe=pick,total=len(universe),fetched=pd.Timestamp.now(tz="UTC"))
    res=st.session_state.get(KEY)
    if res is None:
        st.info("Click Scan now."); return
    rows,diag=res["rows"],res["diag"]
    fetched=res["fetched"].tz_convert("America/New_York")
    mode="provisional intraday" if res["ctx"]["is_open"] else "end-of-day confirmed"
    st.caption(f"Scan fetched {fetched:%Y-%m-%d %H:%M} ET ({mode}). Quotes come from Yahoo Finance and are informational, not a trading feed; delays vary by exchange.")
    evaluated=len(rows)
    passing=rows[(rows["kind"]=="pass")&(rows["cap_status"]=="Eligible")] if evaluated else rows
    near=rows[(rows["kind"]=="near")&(rows["cap_status"]=="Eligible")] if evaluated else rows
    m1,m2,m3,m4=st.columns(4)
    m1.metric("Evaluated / universe",f"{evaluated} / {res['total']}"); m2.metric("Pass all filters",len(passing)); m3.metric("Fail exactly one",len(near))
    m4.metric("Errors / skipped",int((~diag.status.isin(["Passes all filters","Fails one filter","Fails 2+ filters"])).sum()) if not diag.empty else 0)
    if res["aborted"] or evaluated<res["total"]: st.warning("PARTIAL COVERAGE — some stocks were not evaluated (rate limits, missing data or history). Review the diagnostics below before relying on the list.")
    unverified=rows[(rows["kind"]=="pass")&(rows["cap_status"]!="Eligible")] if evaluated else rows
    st.subheader("Candidates passing every filter")
    st.caption("Ordered by volume ratio (volume versus the filter's 5-day average). This ordering is a presentation choice, not a validated quality score. Past-signal columns come from this stock's own history and are small samples.")
    if passing.empty: st.info("No stock currently passes all ten conditions with the market-cap requirement met.")
    else:
        show=passing.sort_values("volume_ratio",ascending=False).copy()
        show["market_cap_bn"]=show.market_cap/1e9
        table=show[["ticker","name","price","change_pct","open_to_now_pct","volume","volume_ratio","daily_rsi","weekly_rsi","atr_pct","market_cap_bn","past_signals","past_completed_30d","past_hit_30d","past_med_max_30d"]].rename(columns={
            "ticker":"Ticker","name":"Name","price":"Price","change_pct":"Day change %","open_to_now_pct":"Open-to-now %","volume":"Volume so far",
            "volume_ratio":"Vol ratio (x5d avg)","daily_rsi":"Daily RSI","weekly_rsi":"Weekly RSI","atr_pct":"ATR %","market_cap_bn":"Mkt cap $bn",
            "past_signals":"Past signals (5y)","past_completed_30d":"Completed 30d","past_hit_30d":"Past 30d 10%-hit %","past_med_max_30d":"Past median max 30d %"})
        st.dataframe(table.round(2),hide_index=True)
        st.download_button("Download candidates",table.to_csv(index=False),"live_us_candidates.csv",key="lv_dl_pass")
    if not unverified.empty:
        st.warning("Passed the technical filter but market cap could not be confirmed above the threshold: "+", ".join(f"{r.ticker} ({r.cap_status})" for r in unverified.itertuples()))
    with st.expander(f"Near misses — fail exactly one condition ({len(near)})"):
        st.caption("Not signals. Shown so you can see what is close. Choosing to trade them would be a different strategy with no track record here.")
        if near.empty: st.write("None.")
        else:
            nm=near.assign(**{"Failed condition":near.failed.map(lambda x:x[0]),"Mkt cap $bn":near.market_cap/1e9}).sort_values("volume_ratio",ascending=False)
            st.dataframe(nm[["ticker","name","Failed condition","price","change_pct","volume_ratio","daily_rsi","weekly_rsi","atr_pct","Mkt cap $bn"]].round(2),hide_index=True)
    st.subheader("Historical performance of this filter (same universe)")
    hist,same=res["hist"],res["same"]
    st.caption("Completed daily bars only, last five years, current constituents (survivorship bias; no historical market-cap test). 10%-hit uses future daily HIGHS and is not an executed profit. Overlapping signals are not independent trades.")
    tab1,tab2=st.tabs(["Act on the signal day (entry at that day's close)","Original study (entry at next session's close)"])
    for tab,frame,label in [(tab1,same,"same-day"),(tab2,hist,"next-close")]:
        with tab:
            if frame.empty: st.info("No historical signal records."); continue
            s=calculate_historical_study_summary(frame)
            st.write(f"{s['total_signal_records']:,} signal records across {s['unique_stocks']:,} stocks.")
            hs=s["horizon_summary"]
            st.dataframe(hs.style.format({c:"{:.2f}%" for c in hs if c not in ["Horizon","Completed Signals"]},na_rep="NA"),hide_index=True)
            ys=s["year_summary"]
            st.dataframe(ys.style.format({c:"{:.2f}%" for c in ys if c not in ["signal_year","total_signal_records","unique_stocks"]},na_rep="NA"),hide_index=True)
            st.download_button("Download "+label+" signal records",frame.to_csv(index=False),f"live_us_{label}_history.csv",key="lv_dl_"+label)
    st.caption("The same-day tab is the closest match to acting on today's signal, but it still assumes a closing price. An intraday entry at a different price has not been tested.")
    with st.expander("Every stock — status and failed conditions"):
        st.dataframe(diag,hide_index=True)
        if evaluated:
            flags=rows[["ticker","kind"]+list(FLAG_LABELS)].rename(columns=FLAG_LABELS)
            st.dataframe(flags,hide_index=True)
