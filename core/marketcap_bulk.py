import io
import json
import math
import time
import pandas as pd

BAND=0.10
NASDAQ_EXCHANGES=["NMS","NGM","NCM"]

def norm_symbol(symbol):
    return str(symbol).strip().upper().replace("/","-").replace(".","-")

def _to_float(value):
    if value is None: return None
    text=str(value).replace("$","").replace(",","").strip()
    if text in ("","NA","N/A","NaN","nan","None","--"): return None
    try:
        number=float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) and number>0 else None

def make_bulk(caps, source, complete, full_table, note=""):
    return dict(caps=caps,source=source,complete=bool(complete),full_table=bool(full_table),
                fetched_utc=pd.Timestamp.now(tz="UTC").isoformat(),note=note)

def fetch_yahoo_bulk(min_cap=1_000_000, screen=None, equity_query=None, max_pages=25, sleep=time.sleep):
    """Yahoo screener: Nasdaq-listed stocks above min_cap (default: essentially all), largest first, 250 per page."""
    if screen is None or equity_query is None:
        import yfinance as yf
        screen=screen or yf.screen
        equity_query=equity_query or yf.EquityQuery
    query=equity_query("and",[equity_query("gt",["intradaymarketcap",float(min_cap)]),
                              equity_query("is-in",["exchange",*NASDAQ_EXCHANGES])])
    caps={}; total=None; complete=False
    for page in range(max_pages):
        response=screen(query,offset=page*250,size=250,sortField="intradaymarketcap",sortAsc=False)
        quotes=(response or {}).get("quotes") or []
        if total is None and isinstance(response,dict): total=response.get("total")
        for q in quotes:
            value=_to_float(q.get("marketCap") if q.get("marketCap") is not None else q.get("intradaymarketcap"))
            if q.get("symbol") and value: caps[norm_symbol(q["symbol"])]=value
        if len(quotes)<250 or (total is not None and len(caps)>=total):
            complete=True; break
        sleep(1)
    if len(caps)<200: raise ValueError(f"Yahoo screener returned only {len(caps)} stocks")
    return make_bulk(caps,"Yahoo screener",complete,True,f"min {min_cap:,.0f}; total reported {total}")

def fetch_nasdaq_api_bulk(get=None):
    """Nasdaq.com screener table (all listed stocks, one request). May refuse cloud servers."""
    if get is None:
        import requests
        get=lambda url,**k: requests.get(url,**k)
    headers={"User-Agent":"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36","Accept":"application/json, text/plain, */*"}
    response=get("https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=25&offset=0&download=true",headers=headers,timeout=20)
    response.raise_for_status()
    rows=((response.json().get("data") or {}).get("rows")) or []
    caps={}
    for r in rows:
        value=_to_float(r.get("marketCap"))
        if r.get("symbol") and value: caps[norm_symbol(r["symbol"])]=value
    if len(caps)<1000: raise ValueError(f"Nasdaq screener returned only {len(caps)} priced stocks")
    return make_bulk(caps,"Nasdaq.com screener",True,True)

def parse_csv_bulk(text):
    frame=pd.read_csv(io.StringIO(text),dtype=str,keep_default_na=False)
    lower={c.strip().lower():c for c in frame.columns}
    sym=lower.get("symbol"); cap=next((lower[k] for k in lower if k.replace(" ","")=="marketcap"),None)
    if sym is None or cap is None: raise ValueError("CSV needs Symbol and Market Cap columns")
    caps={}
    for s,c in zip(frame[sym],frame[cap]):
        value=_to_float(c)
        if s.strip() and value: caps[norm_symbol(s)]=value
    if len(caps)<200: raise ValueError(f"CSV contains only {len(caps)} stocks with a market cap")
    return make_bulk(caps,"Uploaded CSV",True,True)

def decide(ticker, group, bulk, threshold, band=BAND):
    """Returns ('eligible',cap) | ('below',cap or None) | ('lookup',None)."""
    if not bulk or not bulk.get("caps"): return ("lookup",None)
    value=bulk["caps"].get(norm_symbol(ticker))
    if value is not None:
        if value>=threshold*(1+band): return ("eligible",value)
        if value<=threshold*(1-band): return ("below",value)
        return ("lookup",None)
    return ("lookup",None)   # absent from the table: never assume it is small

def summarise(universe, bulk, threshold):
    counts=dict(eligible=0,below=0,lookup=0)
    for t,g in zip(universe["ticker"],universe["group"]): counts[decide(t,g,bulk,threshold)[0]]+=1
    return counts
