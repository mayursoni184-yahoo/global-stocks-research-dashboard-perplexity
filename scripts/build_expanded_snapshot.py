"""Build the Expanded US study headlessly and save it as data/expanded_us_snapshot.json.gz.
Run nightly by GitHub Actions; the Streamlit page opens with this file instead of scanning live."""
import gzip
import os
import sys
import time
from pathlib import Path

import pandas as pd

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from core.expanded_us_universe import get_directory, parse_directory, get_dow, combine, URL
from core import expanded_us_ui as ui
from core.marketcap_bulk import fetch_yahoo_bulk, fetch_nasdaq_api_bulk

OUT=ROOT/"data"/"expanded_us_snapshot.json.gz"
PAUSE=0.5
STOP_RETRIES=6
STOP_WAIT=1200
MAX_ERROR_SHARE=0.03

def log(message):
    print(f"[{pd.Timestamp.now(tz='UTC'):%H:%M:%S}] {message}",flush=True)

def load_universe():
    text=get_directory()
    n,audit,source_time=parse_directory(text)
    d,dsource=get_dow()
    u=combine(n,d); stamp=pd.Timestamp.now(tz="UTC").isoformat()
    report=dict(nasdaq_source=URL,directory_creation=source_time,dow_source=dsource,loaded_utc=stamp,
                raw_directory_rows=len(audit),nasdaq_candidates=len(n),combined_unique=len(u))
    return u,report,stamp

def load_bulk(fetchers):
    for name,fetch in fetchers:
        try:
            bulk=fetch(); log(f"Bulk market caps from {name}: {len(bulk['caps']):,} stocks"); return bulk
        except Exception as e:
            log(f"Bulk source {name} failed: {type(e).__name__}: {e}")
    log("No bulk market-cap source worked; every stock will need an individual lookup")
    return None

def build_snapshot(out=OUT, pause=PAUSE, sleep=time.sleep, universe_loader=load_universe,
                   fetchers=(("Yahoo screener",fetch_yahoo_bulk),("Nasdaq.com",fetch_nasdaq_api_bulk))):
    u,report,stamp=universe_loader()
    state=dict(u=u,diag=[],signals=pd.DataFrame(),source_report=report,created_utc=stamp)
    bulk=load_bulk(fetchers)
    if bulk: state["bulk"]=bulk
    last_logged=[0]
    def progress(done,total,text):
        if done-last_logged[0]>=100 or done==total:
            last_logged[0]=done; log(f"{done:,}/{total:,} attempted — {text}")
    def run_until_done():
        for attempt in range(STOP_RETRIES+1):
            stopped=ui.scan_remaining(state,pause,progress,auto_wait=True,sleep=sleep,save=lambda s:None)
            if not stopped: return True
            log(f"Rate limited after automatic waits; pausing {STOP_WAIT//60} minutes (retry {attempt+1}/{STOP_RETRIES})")
            sleep(STOP_WAIT)
        return False
    finished=run_until_done()
    if finished:
        failed={r["ticker"] for r in state["diag"] if r["status"]=="Error"}
        if failed:
            log(f"Retrying {len(failed)} errored stocks once")
            state["diag"]=[r for r in state["diag"] if r["ticker"] not in failed]
            finished=run_until_done()
    attempted=len(state["diag"]); errors=sum(r["status"]=="Error" for r in state["diag"])
    log(f"Attempted {attempted:,}/{len(u):,}; errors {errors}; signal records {len(state['signals']):,}")
    if not finished or attempted<len(u) or errors>MAX_ERROR_SHARE*len(u):
        raise SystemExit("Snapshot incomplete or too many errors; previous snapshot left untouched")
    out=Path(out); out.parent.mkdir(parents=True,exist_ok=True)
    tmp=out.with_suffix(out.suffix+".tmp")
    with gzip.open(tmp,"wt",encoding="utf-8",compresslevel=9) as f: f.write(ui.export_state(state))
    os.replace(tmp,out)
    ui.load_snapshot(out)   # reload to prove the file is valid
    log(f"Snapshot written: {out} ({out.stat().st_size/1e6:.1f} MB)")
    return state

if __name__=="__main__":
    build_snapshot()
