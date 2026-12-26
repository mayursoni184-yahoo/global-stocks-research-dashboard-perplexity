from io import StringIO
import gzip
import json
import os
from pathlib import Path
import tempfile
import time
import pandas as pd
import streamlit as st
from core.expanded_us_universe import get_directory, parse_directory, get_dow, combine, universe_hash, URL
from core.data import cap, history, calendar_sessions
from core.historical import indicators, records, calculate_historical_study_summary
from core.marketcap_bulk import decide, summarise, fetch_yahoo_bulk, fetch_nasdaq_api_bulk, parse_csv_bulk, BAND
KEY="expanded_us_v1"
THRESHOLD=1_000_000_000
AUTOSAVE_PATH=os.path.join(tempfile.gettempdir(),"expanded_us_autosave_v1.json")
AUTOSAVE_EVERY=25
SNAPSHOT_PATH=Path(__file__).resolve().parent.parent/"data"/"expanded_us_snapshot.json.gz"
RATE_WAITS=[60,120,240,480,600]
RATE_MARKERS=["ratelimit","too many requests","rate limit","429"]

def encode_frame(frame):
    return json.loads(frame.to_json(orient="table",date_format="iso",index=False))

def decode_frame(obj):
    if not isinstance(obj,dict) or not isinstance(obj.get("data"),list): raise ValueError("Invalid checkpoint table")
    frame=pd.DataFrame(obj["data"])
    for col in frame:
        if col in ("signal_date","entry_date"): frame[col]=pd.to_datetime(frame[col],errors="raise")
        if col.startswith("hit_10pct_"): frame[col]=pd.array(frame[col],dtype="boolean")
    return frame

def export_state(state):
    return json.dumps(dict(version=KEY,threshold=THRESHOLD,
        universe=encode_frame(state["u"]),source_report=state["source_report"],
        universe_hash=universe_hash(state["u"]),diagnostics=state["diag"],
        signals=encode_frame(state["signals"]),created_utc=state["created_utc"],bulk=state.get("bulk")),allow_nan=False)

def import_state(text):
    obj=json.loads(text)
    if obj.get("version")!=KEY or obj.get("threshold")!=THRESHOLD: raise ValueError("Wrong checkpoint version/threshold")
    u=decode_frame(obj["universe"])
    if not {"ticker","name","group","symbol"}.issubset(u.columns) or u.empty or u.ticker.duplicated().any(): raise ValueError("Invalid checkpoint universe")
    if universe_hash(u)!=obj.get("universe_hash"): raise ValueError("Checkpoint universe hash mismatch")
    diag=obj["diagnostics"]
    if not isinstance(diag,list): raise ValueError("Invalid diagnostics")
    tickers=[r["ticker"] for r in diag]
    if len(set(tickers))!=len(tickers) or not set(tickers).issubset(set(u.ticker)): raise ValueError("Invalid processed tickers")
    signals=decode_frame(obj["signals"])
    if not signals.empty:
        required={"ticker","signal_date","entry_status"}
        for h in ["5d","10d","20d","30d","60d","90d","6m","9m","12m"]:
            required.update(["max_ret_"+h,"hit_10pct_"+h])
        required.update("min_ret_"+h for h in ["30d","60d","90d","6m","12m"])
        if not required.issubset(signals.columns): raise ValueError("Checkpoint signal columns missing")
        if not set(signals.ticker).issubset(set(tickers)): raise ValueError("Signal/processed ticker mismatch")
    bulk=obj.get("bulk")
    if bulk is not None and not (isinstance(bulk,dict) and isinstance(bulk.get("caps"),dict)): raise ValueError("Invalid bulk market-cap table")
    return dict(u=u,diag=diag,signals=signals,source_report=obj["source_report"],created_utc=obj["created_utc"],bulk=bulk)

def autosave(state, path=None):
    # Local server-disk copy: survives a browser refresh, NOT an app restart/redeploy/sleep.
    path=path or AUTOSAVE_PATH
    try:
        tmp=path+".tmp"
        with open(tmp,"w",encoding="utf-8") as f: f.write(export_state(state))
        os.replace(tmp,path)
        return True
    except Exception:
        return False

def load_snapshot(path=None):
    path=path or SNAPSHOT_PATH
    with gzip.open(path,"rt",encoding="utf-8") as f: return import_state(f.read())

def snapshot_is_preferred(snapshot_path=None, autosave_path=None):
    snapshot_path=snapshot_path or SNAPSHOT_PATH; autosave_path=autosave_path or AUTOSAVE_PATH
    if not os.path.exists(snapshot_path): return False
    if os.path.exists(autosave_path) and os.path.getmtime(autosave_path)>os.path.getmtime(snapshot_path): return False
    return True

def is_rate_limit(message):
    text=str(message).lower()
    return any(x in text for x in RATE_MARKERS)

def scan_remaining(state, pause, progress, auto_wait=True, sleep=time.sleep, save=autosave):
    done={r["ticker"] for r in state["diag"]}
    todo=state["u"].loc[~state["u"].ticker.isin(done)].sort_values("ticker")
    stopped=False
    now=pd.Timestamp.now(tz="UTC")
    schedule=None
    valid_dates=None
    run_start=time.monotonic()
    started_count=len(state["diag"])
    current_pause=float(pause)
    since_save=0
    state["rate_limit_waits"]=state.get("rate_limit_waits",0)
    for _,stock in todo.iterrows():
        attempt=0
        while True:
            row=dict(ticker=stock.ticker,name=stock["name"],group=stock.group,checked_utc=pd.Timestamp.now(tz="UTC").isoformat())
            progress(len(state["diag"]),len(state["u"]),f"Market-cap check: {stock.ticker}")
            new_signals=None
            requested=False
            bulk=state.get("bulk")
            verdict,bulk_value=decide(stock.ticker,stock.group,bulk,THRESHOLD)
            try:
                if verdict=="lookup":
                    requested=True
                    value,note=cap(stock.ticker,"US")
                else:
                    value=bulk_value
                    note=f"Bulk list ({bulk['source']}, {str(bulk['fetched_utc'])[:10]})"+("" if value is not None else "; not in list")
                row.update(market_cap=value,currency="USD",cap_note=note)
                if verdict=="below" or (value is not None and value<=THRESHOLD):
                    row.update(status="Below/equal USD1bn",signals=0)
                else:
                    progress(len(state["diag"]),len(state["u"]),f"Historical analysis: {stock.ticker}")
                    requested=True
                    data=history(stock.ticker)
                    if schedule is None:
                        lower=f"{now.year-8}-01-01"
                        upper=str((now+pd.Timedelta(days=14)).date())
                        schedule=calendar_sessions("US",lower,upper)
                        ix=pd.DatetimeIndex(schedule.index).tz_localize(None).normalize()
                        closes=pd.to_datetime(schedule["close"],utc=True)
                        valid_dates=ix[(closes<=now).to_numpy()]
                    if data.index.min()<pd.Timestamp(schedule.index.min()).tz_localize(None).normalize():
                        raise ValueError("History predates the common calendar range; update expanded scanner bounds")
                    data=data.loc[data.index.isin(valid_dates)].copy()
                    if len(data)<200: raise ValueError(f"Insufficient completed daily rows: {len(data)}")
                    data=indicators(data,schedule)
                    r=records(data,stock,value)
                    if not r.empty: new_signals=r
                    row.update(status="Signals found" if len(r) else "No matching signal",signals=len(r),daily_rows=len(data))
            except Exception as e:
                row.update(status="Error",signals=0,reason=f"{type(e).__name__}: {e}")
            if row["status"]=="Error" and is_rate_limit(row.get("reason","")):
                # A throttled attempt is NOT recorded, so this stock is retried, not lost as an error.
                if not auto_wait or attempt>=len(RATE_WAITS):
                    stopped=True
                    break
                wait=RATE_WAITS[attempt]; attempt+=1
                state["rate_limit_waits"]+=1
                current_pause=min(5.0,current_pause+1.0)
                save(state)
                for left in range(wait,0,-1):
                    progress(len(state["diag"]),len(state["u"]),f"Rate limited at {stock.ticker}. Waiting {left}s (wait {attempt}/{len(RATE_WAITS)}); pause now {current_pause:.1f}s")
                    sleep(1)
                continue
            if new_signals is not None:
                state["signals"]=pd.concat([state["signals"],new_signals],ignore_index=True)
            state["diag"].append(row)
            break
        if stopped: break
        since_save+=1
        if since_save>=AUTOSAVE_EVERY:
            save(state); since_save=0
        elapsed=time.monotonic()-run_start
        scanned=len(state["diag"])-started_count
        remaining=len(state["u"])-len(state["diag"])
        suffix=f" | Elapsed {elapsed/60:.1f} min"
        if scanned>=10: suffix+=f" | Rough remaining {elapsed/scanned*remaining/60:.0f} min at current pace (waits excluded from the estimate basis only if none occurred)"
        progress(len(state["diag"]),len(state["u"]),stock.ticker+suffix)
        if current_pause>0 and requested: sleep(current_pause)
    save(state)
    state["last_run_elapsed_seconds"]=time.monotonic()-run_start
    return stopped


def render_expanded():
    st.title("Expanded US — All Nasdaq + Dow")
    st.caption("Expanded-US v6 — opens with the prebuilt nightly snapshot when available; bulk market-cap pre-screen, automatic rate-limit waiting and local auto-save.")
    st.info("Current USD market cap strictly greater than $1 billion. Existing US/UK pages and historical engine are unchanged.")
    st.warning("Current listings/current market caps introduce selection and survivorship bias. Directory classification is heuristic; inspect excluded instruments in the audit.")
    with st.expander("Universe source options / audit"):
        st.write("Leave uploads empty for automatic Nasdaq directory + Dow retrieval. Use browser-downloaded source files only if automatic retrieval fails.")
        st.code(URL,language=None)
        directory=st.file_uploader("Optional Nasdaq directory .txt",type=["txt"],key="ex_directory")
        dow_csv=st.file_uploader("Optional Dow CSV: symbol,name (30 distinct tickers)",type=["csv"],key="ex_dow")
        st.caption("Common/ordinary shares, ADRs and beneficial-interest shares are candidates. Funds, tests, warrants, units, preferred shares, rights and unclassified names are excluded by the directory loader rules. USD market-cap validation is checked separately.")
    if st.button("Load expanded universe / Start fresh",key="ex_load"):
        try:
            text=directory.getvalue().decode("utf-8-sig") if directory else get_directory()
            n,audit,source_time=parse_directory(text)
            if dow_csv:
                d=pd.read_csv(dow_csv,dtype=str,keep_default_na=False)
                if not {"symbol","name"}.issubset(d.columns): raise ValueError("Dow CSV requires symbol,name")
                d=d[["symbol","name"]].copy();d["group"]="Dow"
                d["ticker"]=d.symbol.str.strip().str.replace(".","-",regex=False)
                dsource="User CSV; membership not independently verified"
            else: d,dsource=get_dow()
            u=combine(n,d);stamp=pd.Timestamp.now(tz="UTC").isoformat()
            report=dict(nasdaq_source="User directory" if directory else URL,directory_creation=source_time,
                        dow_source=dsource,loaded_utc=stamp,raw_directory_rows=len(audit),nasdaq_candidates=len(n),combined_unique=len(u))
            st.session_state[KEY]=dict(u=u,diag=[],signals=pd.DataFrame(),source_report=report,created_utc=stamp)
            st.session_state[KEY+"_audit"]=audit
            if os.path.exists(AUTOSAVE_PATH):
                try: os.remove(AUTOSAVE_PATH)
                except OSError: pass
        except Exception as e: st.error(f"Universe load failed: {type(e).__name__}: {e}")
    if st.session_state.get(KEY) is None and snapshot_is_preferred():
        try:
            st.session_state[KEY]=load_snapshot(); st.session_state[KEY+"_snapshot"]=True
        except Exception as e: st.error(f"Prebuilt snapshot could not be loaded: {type(e).__name__}: {e}")
    if st.session_state.get(KEY) is None and os.path.exists(AUTOSAVE_PATH):
        saved_at=pd.Timestamp(os.path.getmtime(AUTOSAVE_PATH),unit="s",tz="UTC")
        st.info(f"An auto-saved study from {saved_at:%Y-%m-%d %H:%M} UTC is on the server. It survives a browser refresh but not an app restart or redeploy.")
        if st.button("Restore auto-saved progress",key="ex_restore_auto"):
            try:
                with open(AUTOSAVE_PATH,encoding="utf-8") as f: st.session_state[KEY]=import_state(f.read())
                st.rerun()
            except Exception as e: st.error(f"Auto-save restore failed: {e}")
    with st.expander("Optional recovery — restore a previous checkpoint"):
        checkpoint=st.file_uploader("Your expanded-US JSON checkpoint",type=["json"],key="ex_restore")
        if st.button("Restore checkpoint",key="ex_restore_go"):
            try:
                if checkpoint is None: raise ValueError("Choose a checkpoint first")
                state=import_state(checkpoint.getvalue().decode("utf-8"))
                st.session_state[KEY]=state;st.session_state.pop(KEY+"_audit",None)
                st.success("Restored combined results and progress; no merging required.")
            except Exception as e: st.error(f"Restore failed: {e}")
    state=st.session_state.get(KEY)
    if state is None:
        st.info("Click Load expanded universe, then Run / Continue Full Study.");return
    if st.session_state.get(KEY+"_snapshot"):
        checked=[r.get("checked_utc") for r in state["diag"] if r.get("checked_utc")]
        built=max(checked)[:16].replace("T"," ") if checked else str(state["created_utc"])[:16]
        st.success(f"Showing the prebuilt nightly snapshot (last stock checked {built} UTC). Nothing needs to run. Use Start fresh only if you want your own new run.")
    st.write(f"Loaded candidate universe: {len(state['u']):,} unique tickers.")
    with st.expander("Loaded source report and full candidate list"):
        st.json(state["source_report"]);st.dataframe(state["u"],hide_index=True)
        st.download_button("Download candidate universe",state["u"].to_csv(index=False),"expanded_us_universe.csv",key="ex_u_dl")
        audit=st.session_state.get(KEY+"_audit")
        if audit is not None:
            st.dataframe(audit,hide_index=True)
            st.download_button("Download inclusion/exclusion audit",audit.to_csv(index=False),"nasdaq_security_audit.csv",key="ex_a_dl")
    with st.expander("Advanced scan controls"):
        st.markdown("**Market-cap pre-screen (recommended)**")
        st.caption("Gets market caps for many stocks at once, so stocks clearly outside the $1bn rule need no individual request. Stocks within 10% of $1bn, Dow stocks and any stock missing from the list are still checked individually.")
        b1,b2=st.columns(2)
        if b1.button("Pre-screen from Yahoo screener",key="ex_bulk_yahoo"):
            try:
                with st.spinner("Fetching bulk market caps..."): state["bulk"]=fetch_yahoo_bulk()
            except Exception as e: st.error(f"Yahoo pre-screen failed: {type(e).__name__}: {e}")
        if b2.button("Pre-screen from Nasdaq.com",key="ex_bulk_nasdaq"):
            try:
                with st.spinner("Fetching bulk market caps..."): state["bulk"]=fetch_nasdaq_api_bulk()
            except Exception as e: st.error(f"Nasdaq.com pre-screen failed: {type(e).__name__}: {e}")
        csv_file=st.file_uploader("Or upload the Nasdaq.com screener CSV (nasdaq.com/market-activity/stocks/screener, Download CSV)",type=["csv"],key="ex_bulk_csv")
        if csv_file is not None and st.button("Use uploaded CSV",key="ex_bulk_csv_go"):
            try: state["bulk"]=parse_csv_bulk(csv_file.getvalue().decode("utf-8-sig"))
            except Exception as e: st.error(f"CSV pre-screen failed: {e}")
        bulk=state.get("bulk")
        if bulk:
            pending=state["u"].loc[~state["u"].ticker.isin({r["ticker"] for r in state["diag"]})]
            c=summarise(pending,bulk,THRESHOLD)
            st.success(f"Pre-screen active: {bulk['source']} ({len(bulk['caps']):,} stocks, fetched {str(bulk['fetched_utc'])[:16]} UTC). Remaining {len(pending):,} candidates: {c['eligible']:,} treated as above $1bn, {c['below']:,} excluded without a request, {c['lookup']:,} still need an individual market-cap check.")
            if not bulk["complete"]: st.warning("The list may be incomplete, so absent stocks are checked individually.")
            if st.button("Clear pre-screen",key="ex_bulk_clear"): state.pop("bulk",None)
        else: st.info("No pre-screen loaded: every candidate needs an individual market-cap request (slow and rate-limit prone).")
        pause=st.selectbox("Starting pause per stock (seconds)",[0.5,1.0,2.0,3.0,5.0],index=0,key="ex_pause_v4")
        auto_wait=st.checkbox("Wait and retry automatically when Yahoo rate-limits (up to ~25 minutes per stock)",value=True,key="ex_autowait")
        st.caption("After each rate-limit wait the pause grows by 1 second (maximum 5). These are conservative guesses, not provider-approved limits.")
        if st.button("Requeue failed stocks only",key="ex_requeue"):
            failed={r["ticker"] for r in state["diag"] if r["status"]=="Error"}
            state["diag"]=[r for r in state["diag"] if r["ticker"] not in failed]
            st.info(f"Requeued {len(failed)} errors. Click Run / Continue Full Study to retry them.")
    st.caption("Candidate count is BEFORE market-cap filtering. With a pre-screen loaded, most stocks are filtered without individual requests; otherwise every candidate needs a cap lookup.")
    st.caption("One click processes all remaining candidates. Keep this tab open: a closed tab or sleeping app stops the run. Progress is auto-saved on the server every 25 stocks and at each rate-limit wait.")
    if st.button("Run / Continue Full Study",type="primary",key="ex_run_full"):
        bar=st.progress(len(state["diag"])/len(state["u"]));msg=st.empty()
        def progress(done,total,ticker):
            bar.progress(min(1.0,done/total));msg.write(f"Attempted {done:,} / {total:,} — {ticker}")
        stopped=scan_remaining(state,pause,progress,auto_wait=auto_wait)
        bar.empty();msg.empty()
        if stopped: st.warning("Yahoo kept rate-limiting after the automatic waits (or auto-wait is off). The throttled stock was not recorded as an error, so it will be retried. Progress is kept; wait longer, then click Run / Continue Full Study.")
    diag=pd.DataFrame(state["diag"]);signals=state["signals"]
    attempted=len(diag);errors=int((diag.status=="Error").sum()) if attempted else 0
    c1,c2,c3=st.columns(3)
    c1.metric("Attempted / candidates",f"{attempted} / {len(state['u'])}");c2.metric("Errors",errors);c3.metric("Signal records",len(signals))
    if attempted:
        eligible=int(diag["status"].isin(["Signals found","No matching signal"]).sum())
        below=int((diag["status"]=="Below/equal USD1bn").sum())
        st.caption(f"Successfully analysed above $1bn: {eligible:,} | At/below $1bn: {below:,} | Errors: {errors:,} | Rate-limit waits so far: {state.get('rate_limit_waits',0)}. Signal records may contain many dates per stock.")
    if attempted<len(state["u"]) or errors: st.warning("Partial / incomplete coverage: remaining candidates or errors exist. Tables combine all successfully evaluated stocks so far.")
    else: st.success("All candidates attempted without recorded errors. Market-cap and other eligibility exclusions still apply.")
    if not signals.empty:
        summary=calculate_historical_study_summary(signals)
        st.subheader("Forward Outcome Summary")
        h=summary["horizon_summary"]
        st.dataframe(h.style.format({c:"{:.2f}%" for c in h if c not in ["Horizon","Completed Signals"]},na_rep="NA"),hide_index=True)
        st.download_button("Download combined outcome summary",h.to_csv(index=False),"expanded_us_outcomes.csv",key="ex_h_dl")
        st.subheader("Historical Signals by Year")
        y=summary["year_summary"]
        st.dataframe(y.style.format({c:"{:.2f}%" for c in y if c not in ["signal_year","total_signal_records","unique_stocks"]},na_rep="NA"),hide_index=True)
        st.download_button("Download combined yearly summary",y.to_csv(index=False),"expanded_us_years.csv",key="ex_y_dl")
        st.subheader("Individual Historical Signal Records")
        st.dataframe(signals.sort_values("signal_date",ascending=False),hide_index=True)
        st.download_button("Download ALL combined signal records",signals.to_csv(index=False),"expanded_us_signals.csv",key="ex_s_dl")
        st.caption("10% hits use future highs, not an executed profit or terminal return. Incomplete horizons are excluded. Overlapping signals are not independent portfolio trades.")
    else: st.info("No signal records yet. Run the study and review diagnostics.")
    st.subheader("Every-stock diagnostics")
    st.dataframe(diag,hide_index=True)
    st.download_button("Download combined diagnostics",diag.to_csv(index=False),"expanded_us_diagnostics.csv",key="ex_d_dl")
    with st.expander("Backup you control — download a checkpoint"):
        st.write("The server auto-save is temporary: an app restart, redeploy or sleep deletes it. Download a checkpoint yourself for a durable copy.")
        st.download_button("Download checkpoint backup",export_state(state),"expanded_us_checkpoint.json",mime="application/json",key="ex_checkpoint_dl")
