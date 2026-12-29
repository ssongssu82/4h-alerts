#!/usr/bin/env python3
"""4H offset engulfing alerts.

Every 30 minutes, reads 30-minute futures candles, rebuilds the 8 versions of
the 4-hour chart (each shifted 30 minutes of market time), and sends a
phone notification (ntfy app) when a just-closed 4h candle is an engulfing.
Times in the alerts are shown in Calgary time with AM/PM.
Every 4h candle is 4 hours of real market time: the daily 1-hour break and the
weekend are skipped. Candles with missing bars (holidays, data gaps) are skipped.
Also sends a FAILED alert when price goes beyond the far end of a signal candle
(above its high for a bearish signal, below its low for a bullish one).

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
FAIL_WINDOW_H = 72   # watch each signal for failure for 3 days after it closes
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


VERSIONS = 8          # 8 versions, each shifted 30 minutes of market time from the last
BAR = dt.timedelta(minutes=30)

# 4h candles count MARKET time only: the daily 4-5 PM CT break and the weekend are skipped,
# so every candle is 8 half-hour bars (4 real hours). Because a trading day is 23 hours,
# candle start times move 1 hour earlier each day.
ANCHOR = dt.datetime(2026, 1, 4, 17, 0)   # a Sunday 5 PM CT open (wall clock), slot 0
SLOTS_DAY = 46                            # 23 trading hours x 2
SLOTS_WEEK = 5 * SLOTS_DAY                # Sun 5 PM -> Fri 4 PM
NEW_RULE_FROM = dt.datetime(2026, 12, 29, 10, 0, tzinfo=ZoneInfo("America/Chicago"))  # no alerts for candles before this
FAIL_FROM = dt.datetime(2026, 12, 29, 10, 0, tzinfo=ZoneInfo("America/Chicago"))      # no failure alerts for breaks before this


def t_min(ts):
    m = dt.datetime.fromtimestamp(ts, CT).minute
    return 0 if m < 30 else 30


def slot_of(t):
    """Market-time slot number of a 30-min bar starting at t (CT), or None if outside trading hours."""
    w = t.replace(tzinfo=None) - ANCHOR
    mins = int(w.total_seconds() // 60)
    week, r = divmod(mins, 7 * 1440)
    day, m = divmod(r, 1440)
    if day > 4 or m >= 23 * 60:          # Saturday/Sunday daytime, or the 4-5 PM break
        return None
    return week * SLOTS_WEEK + day * SLOTS_DAY + m // 30


def slot_time(n):
    """Start time (CT) of market-time slot n."""
    week, r = divmod(n, SLOTS_WEEK)
    day, q = divmod(r, SLOTS_DAY)
    wall = ANCHOR + dt.timedelta(days=7 * week + day, minutes=30 * q)
    return wall.replace(tzinfo=CT)


def vkey(k):
    """Fixed ID of version k, used to remember sent alerts."""
    return f"v{k + 1}"


def vname(k):
    return f"Version {k + 1}"


def build(bars, k, now):
    """4h candles for version k: groups of 8 market-time half-hours, shifted by k."""
    groups = {}
    for b in bars:
        if b["t"] + BAR > now:   # 30-min candle not finished yet
            break
        n = slot_of(b["t"])
        if n is None:
            continue
        key = (n - k) // 8
        g = groups.get(key)
        if g:
            g["h"], g["l"], g["c"], g["e"], g["n"] = max(g["h"], b["h"]), min(g["l"], b["l"]), b["c"], b["t"], g["n"] + 1
        else:
            groups[key] = {"key": key, "s": b["t"], "e": b["t"], "o": b["o"], "h": b["h"],
                           "l": b["l"], "c": b["c"], "n": 1}
    out = []
    for key in sorted(groups):
        g = groups[key]
        g["s"] = slot_time(key * 8 + k)                      # official start
        g["end"] = slot_time(key * 8 + k + 7) + BAR          # official end (4 market hours later)
        if g["end"] <= now:
            out.append(g)
    return out


def is_full(g, k):
    """True if the candle really has all 8 half-hour bars (no holiday gap or missing data)."""
    return g["n"] == 8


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


def draw_png(name, k, gs, i, side, p, after=False, fail=None):
    """Picture of this 4h version: ~36 candles, signal candle marked.
    after=True also shows the candles that came after the signal."""
    plt = plt_mod()
    n_after = min(len(gs) - 1 - i, 24) if after else 0
    start = max(0, i - (12 if fail is not None else max(10, 33 - n_after)))
    view = gs[start: i + 1 + n_after]
    fig, ax = plt.subplots(figsize=(8, 4.5), dpi=110)
    fig.patch.set_facecolor("#111418"); ax.set_facecolor("#111418")
    for x, g in enumerate(view):
        up = g["c"] >= g["o"]
        col = "#26a69a" if up else "#ef5350"
        ax.vlines(x, g["l"], g["h"], color=col, linewidth=1)
        lo, hi = min(g["o"], g["c"]), max(g["o"], g["c"])
        ax.add_patch(plt.Rectangle((x - 0.32, lo), 0.64, max(hi - lo, (g["h"] - g["l"]) * 0.01 + 1e-9),
                                   color=col, ec="white" if g is gs[i] else col, lw=1.5 if g is gs[i] else 0))
    xs = i - start
    g = gs[i]
    if n_after:
        ax.axvspan(xs + 0.5, len(view) - 0.5, color="#ffffff", alpha=0.04)
        ax.text(xs + 0.6, 1, " after signal", transform=ax.get_xaxis_transform(),
                color="#888", fontsize=8, va="top")
    if fail is not None:                   # failure line = far end of the signal candle
        ax.hlines([fail], xs - 0.4, len(view) - 0.5, colors="#ff5252", linestyles="dashed", linewidth=1.2)
        ax.text(xs - 0.5, fail, "fail line ", color="#ff5252", fontsize=8, va="center", ha="right")
    if side is None:
        p = None
    lvl = None if p is None else p["l"] if side == "bull" else p["h"]
    if p is not None:
        body = max(p["o"], p["c"]) if side == "bull" else min(p["o"], p["c"])
        ax.hlines([lvl], xs - 1.5, xs + 0.6, colors="#ffca28", linestyles="dashed", linewidth=1)
        ax.hlines([body], xs - 1.5, xs + 0.6, colors="#90caf9", linestyles="dotted", linewidth=1)
    for x in range(1, len(view)):          # mark the earlier/later signals on this chart too
        j = start + x
        if j == i or not (is_full(gs[j - 1], k) and is_full(gs[j], k)):
            continue
        sd = engulf(gs[j - 1], gs[j])
        if not sd:
            continue
        later = gs[j + 1:]
        failed = any(c["h"] > gs[j]["h"] for c in later) if sd == "bear" else any(c["l"] < gs[j]["l"] for c in later)
        if sd == "bull":
            ax.annotate("▲", (x, gs[j]["l"]), xytext=(0, -14), textcoords="offset points", ha="center",
                        color="#26a69a", fontsize=12, alpha=0.9)
            if failed:
                ax.annotate("failed", (x, gs[j]["l"]), xytext=(0, -24), textcoords="offset points", ha="center",
                            color="#ff8a80", fontsize=7)
        else:
            ax.annotate("▼", (x, gs[j]["h"]), xytext=(0, 5), textcoords="offset points", ha="center",
                        color="#ef5350", fontsize=12, alpha=0.9)
            if failed:
                ax.annotate("failed", (x, gs[j]["h"]), xytext=(0, 18), textcoords="offset points", ha="center",
                            color="#ff8a80", fontsize=7)
    if side == "bull":
        ax.annotate("▲", (xs, g["l"]), xytext=(0, -16), textcoords="offset points", ha="center", color="#26a69a", fontsize=18)
    elif side == "bear":
        ax.annotate("▼", (xs, g["h"]), xytext=(0, 6), textcoords="offset points", ha="center", color="#ef5350", fontsize=18)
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
    ax.set_title(f"{NAMES.get(name, name)} · 4h {vname(k)} (Calgary time) · big arrow = this signal, small = earlier signals",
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
    fails = {}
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
                end = g["end"]
                key = f"{name}|{vkey(k)}|{g['s'].isoformat()}"
                # --- failure check: price goes beyond the far end of the signal candle
                if now - end <= dt.timedelta(hours=FAIL_WINDOW_H) and "FAIL|" + key not in sent:
                    for b in bars:
                        if b["t"] < end or b["t"] + BAR > now:
                            continue
                        broke = b["h"] > g["h"] if hit == "bear" else b["l"] < g["l"]
                        if broke:
                            if b["t"] >= FAIL_FROM:
                                fails.setdefault((name, hit), []).append((key, k, g, b, gs, i, p))
                            else:
                                sent.add("FAIL|" + key)   # failed before alerts started: don't report
                            break
                if key in sent or now - end > dt.timedelta(hours=ALERT_WINDOW_H) or end < NEW_RULE_FROM:
                    continue
                side = hit
                arrow = "▲" if side == "bull" else "▼"
                title = f"{arrow} {NAMES.get(name, name)} {'BULLISH' if side == 'bull' else 'BEARISH'} engulfing"
                if side == "bull":
                    how = f"Swept prior low {fmt(p['l'])} (to {fmt(g['l'])}), closed above prior body {fmt(max(p['o'], p['c']))}"
                else:
                    how = f"Swept prior high {fmt(p['h'])} (to {fmt(g['h'])}), closed below prior body {fmt(min(p['o'], p['c']))}"
                msg = (f"4h {vname(k)}\n"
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
    for (name, side), items in fails.items():   # one failure alert per market + direction
        try:
            word = "BULLISH" if side == "bull" else "BEARISH"
            vers = ", ".join(str(k + 1) for _, k, *_ in items)
            key0, k0, g0, b0, gs0, i0, p0 = items[0]
            if side == "bear":
                how = f"Price went above the signal high {fmt(g0['h'])} (to {fmt(b0['h'])})"
            else:
                how = f"Price went below the signal low {fmt(g0['l'])} (to {fmt(b0['l'])})"
            title = f"✖ FAILED: {NAMES.get(name, name)} {word} signal"
            msg = (f"{how} at {day_clock(b0['t'])}\n"
                   f"Signal candle {day_clock(g0['s'])}–{clock(g0['end'])} closed {fmt(g0['c'])} "
                   f"(version{'s' if len(items) > 1 else ''} {vers})")
            try:
                png = draw_png(name, k0, gs0, i0, side, p0, after=True,
                               fail=g0["h"] if side == "bear" else g0["l"])
            except Exception as e:
                log("chart failed:", e)
                png = None
            send(title, msg, "x", "high", chart_url(name), png, f"{name}_failed.png")
            for key, *_ in items:
                sent.add("FAIL|" + key)
                st["sent"].append("FAIL|" + key)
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
    log(f"checked {ok}/{len(MARKETS)} markets, {len(found)} new signals, {len(fails)} failure alerts")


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
    end = g["end"]
    if side == "bull":
        how = f"Swept prior low {fmt(p['l'])} (to {fmt(g['l'])}), closed above prior body {fmt(max(p['o'], p['c']))}"
    else:
        how = f"Swept prior high {fmt(p['h'])} (to {fmt(g['h'])}), closed below prior body {fmt(min(p['o'], p['c']))}"
    title = f"TEST {'▲' if side == 'bull' else '▼'} {NAMES.get(name, name)} {'BULLISH' if side == 'bull' else 'BEARISH'} engulfing"
    last = gs[-1]
    move = last["c"] - g["c"]
    since = (f"\nSince then: {len(gs) - 1 - i} candles, last close {fmt(last['c'])} "
             f"({'+' if move >= 0 else ''}{fmt(move) if abs(move) >= 10 else f'{move:.2f}'}), "
             f"high {fmt(max(x['h'] for x in gs[i + 1:]))}, low {fmt(min(x['l'] for x in gs[i + 1:]))}"
             if i < len(gs) - 1 else "")
    msg = (f"4h {vname(k)} (latest real signal)\n"
           f"Candle {day_clock(g['s'])}–{clock(end)} Calgary time, closed {fmt(g['c'])}\n" + how + since)
    try:
        png = draw_png(name, k, gs, i, side, p, after=True)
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
