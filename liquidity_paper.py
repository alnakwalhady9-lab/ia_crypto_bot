"""Closed M15 bars only. Paper ledger, no order routing. Run with balance and lots."""
import datetime as dt
import json
import math
import os
import sys
import time
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
ROOT = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", ".")
FILE = os.path.join(ROOT, "liquidity.json")


def session(t):
    local = dt.datetime.fromtimestamp(t, NY)
    return local.date() + dt.timedelta(days=int(local.hour >= 17))


def setup(rows, bottom, top):
    # Reflect prices for shorts so both directions obey the same rules.
    for side in (1, -1):
        floor, target = (bottom, top) if side == 1 else (-top, -bottom)
        bars = [(side*o, max(side*h, side*l), min(side*h, side*l), side*c)
                for t,o,h,l,c in rows]
        pivot = level = gap = broken = sweep = None
        for i, (o,h,l,c) in enumerate(bars):
            if h >= target:
                break
            if i >= 4 and bars[i-2][1] > max(bars[k][1] for k in (i-4,i-3,i-1,i)):
                pivot = bars[i-2][1]
            if l < floor and (sweep is None or l < sweep):
                sweep, start, level, broken, gap = l, i, pivot, None, None
                continue
            if level is None:
                continue
            if broken is None and c > level and bars[i-1][3] <= level:
                broken = i
            if i >= start+2 and (broken is None or i <= broken+1):
                a = bars[i-2][1]
                if l > a and bars[i-1][3] > bars[i-1][0]:
                    gap = (a,l,i)
            if gap is None:
                continue
            a,b,formed = gap
            if c < a:
                gap = None
                continue
            if broken is None or i <= max(formed, broken):
                continue
            po,_,pl,pc = bars[i-1]
            if (((l <= b and h >= a) or (i-1 > formed and pl <= b and bars[i-1][1] >= a)) and c > o and pc < po
                    and o <= pc and c >= po and c-o >= .6*(h-l)):
                stop = round(a-.10, 2)
                if i == len(bars)-1 and stop < c < target:
                    return [side,side*stop,side*target]
                level = None


def step(s, bar, history, lots, allow=True):
    t,o,h,l,c = bar
    p = s['position']
    if p:
        d,entry,sl,tp = p
        worst,best = (l,h) if d == 1 else (h,l)
        # Stop first when intrabar ordering cannot be established.
        if d*(worst-sl) <= 0:
            exit_price = o if d*(o-sl) < 0 else sl
        elif d*(best-tp) >= 0:
            exit_price = tp
        else:
            return
        pnl = round(d*(exit_price-entry)*lots*100,2)
        s['balance'] = round(s['balance']+pnl,2)
        s['position'] = None
        s['closed'] += 1
        return dict(exit=exit_price,pnl=pnl)
    if not allow or s['balance'] <= 0:
        return
    days = {}
    for row in history:
        days.setdefault(session(row[0]), []).append(row)
    if len(days) < 2:
        return
    prev,today = list(days.values())[-2:]
    if len(prev) < 80 or any(y[0]-x[0]!=900 for x,y in zip(prev,prev[1:])) or any(y[0]-x[0]!=900 for x,y in zip(today,today[1:])):
        return
    sig = setup(today,min(x[3] for x in prev),max(x[2] for x in prev))
    if sig:
        d,sl,tp = sig
        s['position'] = [d,c,sl,tp]
        return dict(side='BUY' if d==1 else 'SELL',entry=c,stop=sl,target=tp)


def twelve():
    import requests
    r = requests.get('https://api.twelvedata.com/time_series',params=dict(
        symbol='XAU/USD',interval='15min',outputsize=500,timezone='UTC',
        apikey=os.environ['TWELVE_DATA_API_KEY']),timeout=20)
    r.raise_for_status()
    rows = {}
    for v in r.json()['values']:
        t = int(dt.datetime.fromisoformat(v['datetime']).replace(tzinfo=dt.timezone.utc).timestamp())
        o,h,l,c = (float(v[k]) for k in ('open','high','low','close'))
        if not (t%900 == 0 and math.isfinite(h) and 0 < l <= min(o,c) <= max(o,c) <= h):
            raise ValueError('bad candle')
        if t+900 <= time.time():
            rows[t] = (t,o,h,l,c)
    return sorted(rows.values())


def alltick():
    import requests
    import uuid
    query = dict(trace=str(uuid.uuid4()),data=dict(code="GOLD",kline_type=3,
                 kline_timestamp_end=0,query_kline_num=500,adjust_type=0))
    r = requests.get("https://quote.alltick.co/quote-b-api/kline",
                     params=dict(token=os.environ["ALLTICK_API_TOKEN"],
                                 query=json.dumps(query,separators=(",",":"))),timeout=20)
    r.raise_for_status()
    rows = {}
    for v in r.json()["data"]["kline_list"]:
        t = int(v["timestamp"])
        if t > 10**12:
            t //= 1000
        o,h,l,c = (float(v[k+"_price"]) for k in ("open","high","low","close"))
        if not (t%900 == 0 and math.isfinite(h) and 0 < l <= min(o,c) <= max(o,c) <= h):
            raise ValueError("bad candle")
        if t+900 <= time.time():
            rows[t] = (t,o,h,l,c)
    return sorted(rows.values())


def candles(source):
    for provider in (twelve,alltick):
        if source and provider.__name__ != source:
            continue
        try:
            rows = provider()
            if len(rows) >= 180 and (source or time.time()-rows[-1][0] < 1800 or dt.datetime.now(NY).weekday() >= 5):
                return provider.__name__, rows
        except Exception as exc:
            print(provider.__name__,type(exc).__name__,flush=True)
    raise RuntimeError("no complete price history")


def signal_ready():
    import threading
    from http.server import HTTPServer, BaseHTTPRequestHandler

    class Check(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/ready" else 404)
            self.end_headers()

    server = HTTPServer(("0.0.0.0",int(os.getenv("PORT","8080"))), Check)
    threading.Thread(target=server.serve_forever,daemon=True).start()


def run(initial,lots):
    ready = False
    if os.path.exists(FILE):
        with open(FILE) as f:
            s = json.load(f)
        assert s['settings'] == [initial,lots]
    else:
        s = dict(balance=initial,settings=[initial,lots],position=None,closed=0,last=0)
    print('PAPER XAU/USD',s,flush=True)
    while True:
        try:
            source, rows = candles(s.get('source'))
            s['source'] = source
            if s['position'] and s['last'] not in [x[0] for x in rows]:
                raise RuntimeError('history gap')
            for i,row in enumerate(rows):
                t = row[0]
                if t <= s['last'] or (not s['last'] and i != len(rows)-1):
                    continue
                new = s.copy()
                event = step(new,row,rows[:i+1],lots,i==len(rows)-1 and time.time()-t<1020)
                new['last'] = t
                with open(FILE+'.tmp','w') as f:
                    json.dump(new,f)
                os.replace(FILE+'.tmp',FILE)
                s = new
                print(t,s,event,flush=True)
                if event:
                    with open(os.path.join(ROOT,'trades.jsonl'),'a') as f:
                        print(json.dumps(dict(t=t,event=event,state=s)),file=f)
            if not ready:
                signal_ready()
                ready = True
            delay = 915-time.time()%900 if time.time()-rows[-1][0]<1800 else 180
        except Exception as exc:
            print('paper scan failed',type(exc).__name__,flush=True)
            delay = 180 if ready else 45
        time.sleep(delay)


if __name__ == '__main__':
    run(float(sys.argv[1]),float(sys.argv[2]))
