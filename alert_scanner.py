#!/usr/bin/env python3
"""4H offset engulfing alerts.

Every 30 minutes, reads 30-minute futures candles, rebuilds the 8 versions of
the 4-hour chart (starting 17:00, 17:30, 18:00 ... 20:30 Central), and sends a
phone notification (ntfy app) when a just-closed 4h candle is an engulfing.

No extra packages needed. Run with --test to send a test notification.
"""
import datetime as dt
import json
import os
import sys
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------- settings
NTFY_TOPIC = os.environ.get("NTFY_TOPIC") or "chris4h-0abb3d88cc"  # subscribe to this in the ntfy app
MARKETS = {                          # your symbol : Yahoo symbol
    "MES": "MES=F",   # Micro S&P 500
    "MNQ": "MNQ=F",   # Micro Nasdaq-100
    "M2K": "M2K=F",   # Micro Russell 2000
    "MCL": "MCL=F",   # Micro Crude Oil
    "MGC": "MGC=F",   # Micro Gold
}
DATA_DELAY_MIN = 12  # Yahoo futures data is ~10 min delayed
ALERT_WINDOW_H = 6   # only alert on 4h candles that closed in the last 6 hours
# -------------------------------------------------------------------------

CT = ZoneInfo("America/Chicago")
HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state.json")


def log(*a):
    print(dt.datetime.now().strftime("%Y-%m-%d %H:%M"), *a, flush=True)


def fetch(sym):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(sym) + "?interval=30m&range=15d")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        js = json.load(r)
    res = js["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    bars = {}
    for i, ts in enumerate(res.get("timestamp") or []):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if None in (o, h, l, c):
            continue
        t = dt.datetime.fromtimestamp(ts, CT).replace(minute=t_min(ts), second=0, microsecond=0)
        if t in bars:  # merge if two pieces land in the same hour
            b = bars[t]
            b["h"], b["l"], b["c"] = max(b["h"], h), min(b["l"], l), c
        else:
            bars[t] = {"t": t, "o": o, "h": h, "l": l, "c": c}
    return [bars[k] for k in sorted(bars)]


VERSIONS = 8          # 4h candles starting every 30 min from 17:00 to 20:30 CT
BAR = dt.timedelta(minutes=30)


def t_min(ts):
    m = dt.datetime.fromtimestamp(ts, CT).minute
    return 0 if m < 30 else 30


def vname(k):
    m = 17 * 60 + 30 * k
    return f"{m // 60}:{m % 60:02d}"


def group_key(t, k):
    """Trading session (starts 17:00 CT) and 4h slot for version k (0..7)."""
    sess = (t + dt.timedelta(hours=7)).date()
    ms = ((t.hour - 17) % 24) * 60 + t.minute     # minutes since 17:00
    return sess, (ms - 30 * k) // 240             # slot -1 = the short piece at the open


def group_end(sess, slot, k):
    start = dt.datetime(sess.year, sess.month, sess.day, 17, tzinfo=CT) - dt.timedelta(days=1)
    end = start + dt.timedelta(minutes=30 * k if slot < 0 else 30 * k + 240 * (slot + 1))
    close = dt.datetime(sess.year, sess.month, sess.day, 16, tzinfo=CT)
    return min(end, close)


def build(bars, k, now):
    groups = []
    for b in bars:
        if b["t"] + BAR > now:   # 30-min candle not finished yet
            break
        key = group_key(b["t"], k)
        if groups and groups[-1]["key"] == key:
            g = groups[-1]
            g["h"], g["l"], g["c"], g["e"] = max(g["h"], b["h"]), min(g["l"], b["l"]), b["c"], b["t"]
        else:
            groups.append({"key": key, "s": b["t"], "e": b["t"], "o": b["o"],
                           "h": b["h"], "l": b["l"], "c": b["c"]})
    # a group is finished if a later group exists, or its 4 hours are over
    for i, g in enumerate(groups):
        g["done"] = i < len(groups) - 1 or group_end(*g["key"], k) <= now
    return [g for g in groups if g["done"]]


def engulf(p, g):
    """Chris's rule. Bullish: sweeps the prior candle's low and closes above
    the prior candle's body. Bearish: sweeps the prior high and closes below
    the prior body. The prior candle can be either colour."""
    body_top, body_bot = max(p["o"], p["c"]), min(p["o"], p["c"])
    if g["l"] < p["l"] and g["c"] > body_top:
        return "bull"
    if g["h"] > p["h"] and g["c"] < body_bot:
        return "bear"
    return None


def fmt(v):
    return f"{v:.5f}".rstrip("0").rstrip(".") if v < 10 else f"{v:.2f}"


def notify(title, msg, tags="chart_with_upwards_trend", prio="high"):
    body = {"topic": NTFY_TOPIC, "title": title, "message": msg,
            "tags": [tags], "priority": 4 if prio == "high" else 3}
    req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=20).read()
    if sys.platform == "darwin":  # also show it on the Mac
        os.system("osascript -e " + json.dumps(f'display notification {json.dumps(msg)} with title {json.dumps(title)}') + " >/dev/null 2>&1")


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except Exception:
        return {"sent": [], "fails": 0}


def save_state(st):
    st["sent"] = st["sent"][-1000:]
    with open(STATE, "w") as f:
        json.dump(st, f)


def scan(now=None, fetcher=fetch, send=notify):
    now = now or dt.datetime.now(CT) - dt.timedelta(minutes=DATA_DELAY_MIN)
    st = load_state()
    sent = set(st["sent"])
    ok = 0
    found = []
    for name, sym in MARKETS.items():
        try:
            bars = fetcher(sym)
            ok += 1
        except Exception as e:
            log(name, "fetch failed:", e)
            continue
        for k in range(VERSIONS):
            gs = build(bars, k, now)
            for p, g in zip(gs, gs[1:]):
                hit = engulf(p, g)
                if not hit:
                    continue
                end = g["e"] + BAR
                key = f"{name}|{vname(k)}|{g['s'].isoformat()}"
                if key in sent or now - end > dt.timedelta(hours=ALERT_WINDOW_H):
                    continue
                side = hit
                arrow = "▲" if side == "bull" else "▼"
                title = f"{arrow} {name} {'BULLISH' if side == 'bull' else 'BEARISH'} engulfing"
                if side == "bull":
                    how = f"Swept prior low {fmt(p['l'])} (to {fmt(g['l'])}), closed above prior body {fmt(max(p['o'], p['c']))}"
                else:
                    how = f"Swept prior high {fmt(p['h'])} (to {fmt(g['h'])}), closed below prior body {fmt(min(p['o'], p['c']))}"
                msg = (f"4h {vname(k)} version\n"
                       f"Candle {g['s']:%a %H:%M}–{end:%H:%M} CT closed {fmt(g['c'])}\n"
                       + how)
                found.append((key, title, msg, side))
    for key, title, msg, side in found:
        try:
            send(title, msg, "green_circle" if side == "bull" else "red_circle")
            sent.add(key)
            st["sent"].append(key)
            log("SENT", title, "|", msg.replace("\n", " | "))
        except Exception as e:
            log("notify failed:", e)
    if ok == 0:
        st["fails"] = st.get("fails", 0) + 1
        if st["fails"] == 3:
            try:
                send("4H alerts: no price data", "Couldn't get prices from Yahoo 3 hours in a row. Tell Claude to switch the price source.", "warning", "default")
            except Exception:
                pass
    else:
        st["fails"] = 0
    save_state(st)
    log(f"checked {ok}/{len(MARKETS)} markets, {len(found)} new signals")


if __name__ == "__main__":
    if "--test" in sys.argv:
        notify("4H alerts are set up", "You'll get a notification here when a 4h engulfing closes on any of the 8 versions.", "white_check_mark", "default")
        print("Test notification sent.")
    else:
        scan()
