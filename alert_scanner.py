#!/usr/bin/env python3
"""4H offset engulfing alerts.

Every 30 minutes, reads 30-minute futures candles, rebuilds the 8 versions of
the 4-hour chart (starting 17:00, 17:30, 18:00 ... 20:30 Central), and sends a
phone notification (ntfy app) when a just-closed 4h candle is an engulfing.
Times in the alerts are shown in Calgary time with AM/PM.
Only full 4-hour candles count: short candles at the open or close are skipped.

No extra packages needed. Run with --test to send a test notification.
"""
import datetime as dt
import json
import base64
import io
import os
import subprocess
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
NAMES = {                            # full names used in the alerts
    "MES": "Micro S&P 500", "MNQ": "Micro Nasdaq-100", "M2K": "Micro Russell 2000",
    "MCL": "Micro Crude Oil", "MGC": "Micro Gold",
}
DATA_DELAY_MIN = 12  # Yahoo futures data is ~10 min delayed
ALERT_WINDOW_H = 6   # only alert on 4h candles that closed in the last 6 hours
# -------------------------------------------------------------------------

CT = ZoneInfo("America/Chicago")
MT = dt.timezone(dt.timedelta(hours=-6))   # Calgary (Alberta Time, UTC-6 all year since Nov 2026)


def clock(t):
    """Calgary time like 3:30 PM."""
    return t.astimezone(MT).strftime("%I:%M %p").lstrip("0")


def day_clock(t):
    """Calgary time like Mon 3:30 PM."""
    return t.astimezone(MT).strftime("%a ") + clock(t)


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


def vkey(k):
    """Fixed ID of version k (its Central start time), used to remember sent alerts."""
    m = 17 * 60 + 30 * k
    return f"{m // 60}:{m % 60:02d}"


def vname(k):
    """Start time of version k in Calgary time, like 5:30 PM."""
    m = 17 * 60 + 30 * k
    d = dt.datetime.now(CT)
    return clock(dt.datetime(d.year, d.month, d.day, m // 60, m % 60, tzinfo=CT))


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


def is_full(g, k):
    """True if this candle is a full 4 hours: not the short piece at the 5 PM open,
    and not the short last piece cut off by the 4 PM close."""
    sess, slot = g["key"]
    if slot < 0:
        return False
    start = dt.datetime(sess.year, sess.month, sess.day, 17, tzinfo=CT) - dt.timedelta(days=1)
    s = start + dt.timedelta(minutes=30 * k + 240 * slot)
    return group_end(sess, slot, k) - s == dt.timedelta(hours=4)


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


def chart_url(name):
    # Yahoo's chart is free with intraday bars (free TradingView only allows D/W/M on CME futures)
    sym = MARKETS.get(name)
    if not sym:
        return None
    return "https://finance.yahoo.com/chart/" + urllib.parse.quote(sym)


def plt_mod():
    try:
        import matplotlib
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--break-system-packages", "matplotlib"], check=False)
        import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    return plt


def draw_png(name, k, gs, i, side, p):
    """Picture of this 4h version: last ~36 candles, signal candle marked."""
    plt = plt_mod()
    view = gs[max(0, i - 33): i + 1]
    fig, ax = plt.subplots(figsize=(8, 4.5), dpi=110)
    fig.patch.set_facecolor("#111418"); ax.set_facecolor("#111418")
    for x, g in enumerate(view):
        up = g["c"] >= g["o"]
        col = "#26a69a" if up else "#ef5350"
        ax.vlines(x, g["l"], g["h"], color=col, linewidth=1)
        lo, hi = min(g["o"], g["c"]), max(g["o"], g["c"])
        ax.add_patch(plt.Rectangle((x - 0.32, lo), 0.64, max(hi - lo, (g["h"] - g["l"]) * 0.01 + 1e-9),
                                   color=col, ec="white" if g is gs[i] else col, lw=1.5 if g is gs[i] else 0))
    xs = len(view) - 1
    g = gs[i]
    if side is None:
        p = None
    lvl = None if p is None else p["l"] if side == "bull" else p["h"]
    if p is not None:
        body = max(p["o"], p["c"]) if side == "bull" else min(p["o"], p["c"])
        ax.hlines([lvl], xs - 1.5, xs + 0.6, colors="#ffca28", linestyles="dashed", linewidth=1)
        ax.hlines([body], xs - 1.5, xs + 0.6, colors="#90caf9", linestyles="dotted", linewidth=1)
    if side == "bull":
        ax.annotate("▲", (xs, g["l"]), xytext=(0, -16), textcoords="offset points", ha="center", color="#26a69a", fontsize=14)
    elif side == "bear":
        ax.annotate("▼", (xs, g["h"]), xytext=(0, 6), textcoords="offset points", ha="center", color="#ef5350", fontsize=14)
    ticks = list(range(0, len(view), max(1, len(view) // 6)))
    ax.set_xticks(ticks)
    ax.set_xticklabels([day_clock(view[t]["s"]) for t in ticks], color="#aaa", fontsize=8)
    ax.tick_params(axis="y", colors="#aaa", labelsize=8)
    ax.yaxis.tick_right()
    for sp in ax.spines.values():
        sp.set_visible(False)
    ax.set_axisbelow(True)
    ax.grid(color="#222", linewidth=0.6)
    ax.set_xlim(-1, len(view) + 0.5)
    ax.set_title(f"{NAMES.get(name, name)} · 4h {vname(k)} version (Calgary time) · yellow = swept level, blue = prior body",
                 color="#ddd", fontsize=9, loc="left")
    buf = io.BytesIO()
    fig.tight_layout(); fig.savefig(buf, format="png", facecolor=fig.get_facecolor()); plt.close(fig)
    return buf.getvalue()


def hdr(text):
    return "=?UTF-8?B?" + base64.b64encode(text.encode("utf-8")).decode() + "?="


def notify(title, msg, tags="chart_with_upwards_trend", prio="high", click=None, png=None, fname="chart.png"):
    if png:
        headers = {"Title": hdr(title), "Message": hdr(msg), "Tags": tags,
                   "Priority": "4" if prio == "high" else "3", "Filename": fname}
        if click:
            headers["Actions"] = "view, Open Yahoo chart, " + click
        req = urllib.request.Request("https://ntfy.sh/" + NTFY_TOPIC, data=png, headers=headers, method="PUT")
        urllib.request.urlopen(req, timeout=30).read()
        return

    body = {"topic": NTFY_TOPIC, "title": title, "message": msg,
            "tags": [tags], "priority": 4 if prio == "high" else 3}
    if click:
        body["click"] = click
        body["actions"] = [{"action": "view", "label": "Open chart", "url": click}]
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
            for i in range(1, len(gs)):
                p, g = gs[i - 1], gs[i]
                if not (is_full(p, k) and is_full(g, k)):   # skip short candles
                    continue
                hit = engulf(p, g)
                if not hit:
                    continue
                end = g["e"] + BAR
                key = f"{name}|{vkey(k)}|{g['s'].isoformat()}"
                if key in sent or now - end > dt.timedelta(hours=ALERT_WINDOW_H):
                    continue
                side = hit
                arrow = "▲" if side == "bull" else "▼"
                title = f"{arrow} {NAMES.get(name, name)} {'BULLISH' if side == 'bull' else 'BEARISH'} engulfing"
                if side == "bull":
                    how = f"Swept prior low {fmt(p['l'])} (to {fmt(g['l'])}), closed above prior body {fmt(max(p['o'], p['c']))}"
                else:
                    how = f"Swept prior high {fmt(p['h'])} (to {fmt(g['h'])}), closed below prior body {fmt(min(p['o'], p['c']))}"
                msg = (f"4h {vname(k)} version\n"
                       f"Candle {day_clock(g['s'])}–{clock(end)} Calgary time, closed {fmt(g['c'])}\n"
                       + how)
                found.append((key, title, msg, side, name, k, gs, i, p))
    for key, title, msg, side, name, k, gs, i, p in found:
        try:
            try:
                png = draw_png(name, k, gs, i, side, p)
            except Exception as e:
                log("chart failed:", e)
                png = None
            send(title, msg, "green_circle" if side == "bull" else "red_circle", "high", chart_url(name),
                 png, f"{name}_{vkey(k).replace(':', '')}.png")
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


def test(only=None):
    """Send the most recent real engulfing (one market or any, any version) as an example."""
    now = dt.datetime.now(CT) - dt.timedelta(minutes=DATA_DELAY_MIN)
    best = None
    for name, sym in MARKETS.items():
        if only and name != only:
            continue
        try:
            bars = fetch(sym)
        except Exception as e:
            log(name, "fetch failed:", e)
            continue
        for k in range(VERSIONS):
            gs = build(bars, k, now)
            for i in range(1, len(gs)):
                if not (is_full(gs[i - 1], k) and is_full(gs[i], k)):   # skip short candles
                    continue
                side = engulf(gs[i - 1], gs[i])
                if side and (best is None or gs[i]["e"] > best[3][best[4]]["e"]):
                    best = (name, k, side, gs, i)
    if not best:
        notify("4H alerts test", f"No {only or ''} engulfing found in the last 15 days.", "warning", "default")
        return
    name, k, side, gs, i = best
    p, g = gs[i - 1], gs[i]
    end = g["e"] + BAR
    if side == "bull":
        how = f"Swept prior low {fmt(p['l'])} (to {fmt(g['l'])}), closed above prior body {fmt(max(p['o'], p['c']))}"
    else:
        how = f"Swept prior high {fmt(p['h'])} (to {fmt(g['h'])}), closed below prior body {fmt(min(p['o'], p['c']))}"
    title = f"TEST {'▲' if side == 'bull' else '▼'} {NAMES.get(name, name)} {'BULLISH' if side == 'bull' else 'BEARISH'} engulfing"
    msg = (f"4h {vname(k)} version (latest real signal)\n"
           f"Candle {day_clock(g['s'])}–{clock(end)} Calgary time, closed {fmt(g['c'])}\n" + how)
    try:
        png = draw_png(name, k, gs, i, side, p)
    except Exception as e:
        log("test chart failed:", e)
        png = None
    notify(title, msg, "white_check_mark", "default", chart_url(name), png, f"{name}_test.png")
    print("Test notification sent:", title, "|", msg.replace("\n", " | "))


if __name__ == "__main__":
    if "--test" in sys.argv:
        m = (os.environ.get("TEST_MARKET") or "MES").strip().upper()   # test shows the latest MES signal
        test(m if m in MARKETS else None)
    else:
        scan()
