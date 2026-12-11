"""
Read-only study (Dec 11): does the market's MOOD (trending / reversing / choppy) decide which strategies work?
Never places a trade, never touches the live path. Started by the bot only while MOOD_STUDY=1 is set.

Data: 1-minute Exness candles (gold, Bitcoin, US oil), about MOOD_DAYS days.
Mood (worked out on 1-hour candles, only from candles already closed at the time of the signal):
  reversing = the last 24 hours moved at least 1.5 x the normal daily range AND price has since turned back against that move
              by at least a quarter of it (over the last 4 hours)
  trending  = not reversing, and price travelled in a fairly straight line over 24 hours (efficiency ratio >= ER_T)
  choppy    = everything else (price zig-zagged and went nowhere)
Every strategy gets the SAME exit so they can be compared: the live scheduled-signal stop, TP1 (half the lot, then break-even)
and TP2 (other half). Entry = open of the candle after the signal. 0.1 of a stop charged per trade for spread.
Result goes to the admin on Telegram as plain tables.
"""
import os
import sys
import time

import numpy as np
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DAYS = int(os.getenv("MOOD_DAYS", "90"))
ER_T = float(os.getenv("MOOD_ER", "0.25"))
BIG = float(os.getenv("MOOD_BIG", "1.5"))
SYNTH = os.getenv("MOOD_SYNTH") == "1"
# symbol -> (name, stop, tp1, tp2 in price, dollars per 1.0 price move on 0.01 lot)
MK = {"XAUUSDm": ("Gold", 10.0, 15.0, 30.0, 1.0),
      "BTCUSDm": ("Bitcoin", 495.9, 495.9, 991.8, 0.01),
      "USOILm": ("US Oil", 0.5, 0.75, 1.5, 10.0)}
COST = 0.10
HORIZON = 1440
MOODS = ["trending", "reversing", "choppy"]


def log(m):
    print(f"[MOOD] {m}", flush=True)


# ---------------------------------------------------------------- data
def load(sym):
    if SYNTH:
        rng = np.random.default_rng(abs(hash(sym)) % 1000)
        n = DAYS * 1440
        base = {"XAUUSDm": 3700.0, "BTCUSDm": 47000.0, "USOILm": 80.0}[sym]
        vol = base * 0.0003
        c = base + np.cumsum(rng.normal(0, vol, n) + np.sin(np.arange(n) / 3000.0) * vol * 0.15)
        o = np.concatenate(([c[0]], c[:-1]))
        h = np.maximum(o, c) + np.abs(rng.normal(0, vol * 0.4, n))
        l = np.minimum(o, c) - np.abs(rng.normal(0, vol * 0.4, n))
        t = (time.time() // 60 * 60) - (n - np.arange(n)) * 60
        return [[int(a), b, cc, d, e, 0.0] for a, b, cc, d, e in zip(t, o, h, l, c)]
    import burst_all as ba
    return ba.fetch(sym, DAYS)


def agg(t, o, h, l, c, secs):
    """1-minute arrays -> candles of `secs` seconds (UTC aligned), unfinished last one dropped."""
    b = (t // secs) * secs
    idx = np.flatnonzero(np.diff(b)) + 1
    st = np.concatenate(([0], idx))
    en = np.concatenate((idx, [len(t)]))
    st, en = st[:-1], en[:-1]
    return {"t": b[st], "o": o[st], "h": np.maximum.reduceat(h, st)[: len(st)],
            "l": np.minimum.reduceat(l, st)[: len(st)], "c": c[en - 1], "ct": b[st] + secs}


# ---------------------------------------------------------------- mood
VARIANTS = {"A strict": (0.25, 1.5, 0.25, 4), "B relaxed": (0.18, 1.2, 0.20, 6),
            "C wild day": (0.18, 1.3, -9.0, 6)}   # C: any 24h range of 1.3x the normal day counts as 'reversing' (wild), direction ignored
_only = os.getenv("MOOD_VARIANTS_ONLY", "")
if _only:
    VARIANTS = {k: v for k, v in VARIANTS.items() if k in [x.strip() for x in _only.split(",")]}
_KEY = os.getenv("MOOD_KEY_PREFIX", "mood_res_")


def mood_series(H, er_t, bigk, frac, back):
    """Mood label (0 trending, 1 reversing, 2 choppy) for every closed 1-hour candle. Label is valid from H['ct'][i]."""
    n = len(H["c"])
    c, h, l, t = H["c"], H["h"], H["l"], H["t"]
    day = (t // 86400).astype(int)
    ud = np.unique(day)
    dr = {d: float(h[day == d].max() - l[day == d].min()) for d in ud}
    udl = list(ud)
    mood = np.full(n, 2, dtype=np.int8)
    er_arr = np.full(n, np.nan)
    big_arr = np.zeros(n, dtype=bool)
    dc = np.abs(np.diff(c, prepend=c[0]))
    csum = np.cumsum(dc)
    for i in range(24, n):
        k = udl.index(day[i]) if False else None
        # normal daily range = mean of the 20 earlier days (needs 5)
        prev = [dr[d] for d in range(day[i] - 20, day[i]) if d in dr]
        if len(prev) < 5:
            continue
        adr = float(np.mean(prev))
        path = csum[i] - csum[i - 24]
        er = abs(c[i] - c[i - 24]) / path if path > 0 else 0.0
        er_arr[i] = er
        w = slice(i - 23, i + 1)
        hi, lo = h[w].max(), l[w].min()
        rng = hi - lo
        big = rng >= bigk * adr
        big_arr[i] = big
        rev = False
        if big:
            ih = i - 23 + int(np.argmax(h[w]))
            il = i - 23 + int(np.argmin(l[w]))
            up_impulse = ih > il          # the low came first, then the high
            last4 = c[i] - c[i - back]
            against = (-last4 if up_impulse else last4)
            rev = against >= frac * rng
        if rev:
            mood[i] = 1
        elif er >= er_t:
            mood[i] = 0
        else:
            mood[i] = 2
    return mood, er_arr, big_arr


# ---------------------------------------------------------------- trade walk
def sim(M, i0, d, entry, sd, t1d, t2d):
    """Walk 1-minute candles from index i0. Returns (code, pnl in price units per 1.0 lot-unit):
    0 lost, 1 TP1 then break-even, 2 TP2, 3 timed out (marked to market)."""
    o1, h1, l1, c1 = M
    end = min(i0 + HORIZON, len(c1))
    if end - i0 < 30:
        return None
    hh, ll = h1[i0:end], l1[i0:end]
    stop, p1, p2 = entry - d * sd, entry + d * t1d, entry + d * t2d
    if d > 0:
        s_hit, p_hit = ll <= stop, hh >= p1
    else:
        s_hit, p_hit = hh >= stop, ll <= p1
    si = int(np.argmax(s_hit)) if s_hit.any() else None
    pi = int(np.argmax(p_hit)) if p_hit.any() else None
    cost = COST * sd
    if si is not None and (pi is None or si <= pi):
        return 0, -sd - cost
    if pi is None:
        return 3, (c1[end - 1] - entry) * d - cost
    if d > 0:
        b_hit, q_hit = ll <= entry, hh >= p2
    else:
        b_hit, q_hit = hh >= entry, ll <= p2
    b_hit[:pi + 1] = False
    q_hit[:pi] = False
    bi = int(np.argmax(b_hit)) if b_hit.any() else None
    qi = int(np.argmax(q_hit)) if q_hit.any() else None
    if qi is not None and (bi is None or qi <= bi):
        return 2, 0.5 * t1d + 0.5 * t2d - cost
    if bi is not None:
        return 1, 0.5 * t1d - cost
    return 3, 0.5 * t1d + 0.5 * (c1[end - 1] - entry) * d - cost


# ---------------------------------------------------------------- indicators (numpy)
def ema(v, n):
    k = 2.0 / (n + 1)
    out = np.empty_like(v)
    p = v[0]
    for i, x in enumerate(v):
        p = x * k + p * (1 - k)
        out[i] = p
    return out


def sma(v, n):
    out = np.full(len(v), np.nan)
    cs = np.cumsum(np.insert(v, 0, 0.0))
    out[n - 1:] = (cs[n:] - cs[:-n]) / n
    return out


def rolling(v, n, fn):
    out = np.full(len(v), np.nan)
    for i in range(n - 1, len(v)):
        out[i] = fn(v[i - n + 1:i + 1])
    return out


def atr(h, l, c, n=14):
    tr = np.maximum(h - l, np.maximum(np.abs(h - np.roll(c, 1)), np.abs(l - np.roll(c, 1))))
    tr[0] = h[0] - l[0]
    out = np.full(len(c), np.nan)
    if len(c) > n:
        out[n] = tr[1:n + 1].mean()
        for i in range(n + 1, len(c)):
            out[i] = (out[i - 1] * (n - 1) + tr[i]) / n
    return out


def rsi(c, n=14):
    out = np.full(len(c), np.nan)
    g = lo = 0.0
    for i in range(1, len(c)):
        dd = c[i] - c[i - 1]
        up, dn = max(dd, 0), max(-dd, 0)
        if i <= n:
            g += up / n
            lo += dn / n
        else:
            g = (g * (n - 1) + up) / n
            lo = (lo * (n - 1) + dn) / n
        if i >= n:
            out[i] = 100.0 if lo == 0 else 100 - 100 / (1 + g / lo)
    return out


# ---------------------------------------------------------------- strategies -> list of (signal close time, direction)
def sig_bank(Q):
    """The 8 live bank strategies on 15-minute candles, one at a time and the 'at least 2 agree' bank."""
    import strategy_bank as sb
    c = [{"time": int(Q["t"][i]), "open": float(Q["o"][i]), "high": float(Q["h"][i]), "low": float(Q["l"][i]), "close": float(Q["c"][i])}
         for i in range(len(Q["c"]))]
    P = sb.indicators(c)
    out = {n: [] for n in sb.PRIORITY}
    out["bank (2+ agree)"] = []
    for i in range(130, len(c)):
        highs, lows = sb.swings(c, i)
        ideas = []
        for name in sb.PRIORITY:
            try:
                x = sb._idea(name, c, P, i, highs, lows)
            except Exception:
                x = None
            if x:
                ideas.append(x)
                out[name].append((float(Q["ct"][i]), 1 if x["direction"] == "BUY" else -1))
        buys = [x for x in ideas if x["direction"] == "BUY"]
        sells = [x for x in ideas if x["direction"] == "SELL"]
        if max(len(buys), len(sells)) >= 2 and len(buys) != len(sells):
            out["bank (2+ agree)"].append((float(Q["ct"][i]), 1 if len(buys) > len(sells) else -1))
    return {sb.LABELS.get(k, k): v for k, v in out.items()}


def sig_manip(X, hours=None, label_tf=None):
    """Sweep and rejection: the candle takes out the previous candle's high (or low), closes back inside and against it."""
    s = []
    for k in range(1, len(X["c"])):
        if hours is not None and (int(X["t"][k]) // 3600) % 24 not in hours:
            continue
        if X["h"][k] > X["h"][k - 1] and X["c"][k] < X["h"][k - 1] and X["c"][k] < X["o"][k]:
            s.append((float(X["ct"][k]), -1))
        elif X["l"][k] < X["l"][k - 1] and X["c"][k] > X["l"][k - 1] and X["c"][k] > X["o"][k]:
            s.append((float(X["ct"][k]), 1))
    return s


def prev_day_levels(Q):
    t, h, l = Q["t"], Q["h"], Q["l"]
    day = (t // 86400).astype(int)
    hi, lo = {}, {}
    for d in np.unique(day):
        m = day == d
        hi[d], lo[d] = h[m].max(), l[m].min()
    return day, hi, lo


def sig_r1_bounce(Q, H):
    """R1 Sell the bounce / buy the dip: big 24h move, price has retraced 40-65% of it, candle turns back with the big move."""
    s = []
    n = len(Q["c"])
    hc = H["ct"]
    for i in range(100, n):
        j = int(np.searchsorted(hc, Q["ct"][i], side="right")) - 1
        if j < 24:
            continue
        w = slice(j - 23, j + 1)
        hi, lo = H["h"][w].max(), H["l"][w].min()
        rng = hi - lo
        if rng <= 0:
            continue
        ih, il = int(np.argmax(H["h"][w])), int(np.argmin(H["l"][w]))
        px = Q["c"][i]
        if ih < il:   # high first, then the low: big drop
            ret = (px - lo) / rng
            if 0.4 <= ret <= 0.65 and Q["c"][i] < Q["o"][i] and Q["c"][i] < Q["l"][i - 1] and rng >= 0.6 * float(H.get("adr", 0)):
                s.append((float(Q["ct"][i]), -1))
        elif il < ih:   # low first, then the high: big rise
            ret = (hi - px) / rng
            if 0.4 <= ret <= 0.65 and Q["c"][i] > Q["o"][i] and Q["c"][i] > Q["h"][i - 1] and rng >= 0.6 * float(H.get("adr", 0)):
                s.append((float(Q["ct"][i]), 1))
    return s


def sig_r2_pdlevel(Q):
    """R2 Sweep of yesterday's high / low and rejection (15-minute)."""
    day, hi, lo = prev_day_levels(Q)
    s = []
    for i in range(1, len(Q["c"])):
        pd = day[i] - 1
        if pd not in hi:
            continue
        if Q["h"][i] > hi[pd] and Q["c"][i] < hi[pd] and Q["c"][i] < Q["o"][i]:
            s.append((float(Q["ct"][i]), -1))
        elif Q["l"][i] < lo[pd] and Q["c"][i] > lo[pd] and Q["c"][i] > Q["o"][i]:
            s.append((float(Q["ct"][i]), 1))
    return s


def sig_r3_stretch(H):
    """R3 Stretched too far: 1-hour close 2+ ATR from the 20-hour average and the candle turns back."""
    c = H["c"]
    e = ema(c, 20)
    a = atr(H["h"], H["l"], c, 14)
    s = []
    for i in range(30, len(c)):
        if np.isnan(a[i]):
            continue
        if c[i] - e[i] >= 2 * a[i] and c[i] < H["o"][i]:
            s.append((float(H["ct"][i]), -1))
        elif e[i] - c[i] >= 2 * a[i] and c[i] > H["o"][i]:
            s.append((float(H["ct"][i]), 1))
    return s


def sig_r4_structure(H):
    """R4 First structure break: after a 24h high (low) the price closes under the last swing low (over the last swing high)."""
    h, l, c = H["h"], H["l"], H["c"]
    n = len(c)
    s = []
    for i in range(30, n):
        w = slice(i - 23, i + 1)
        # last confirmed swing low / high (2 candles each side) before i-2
        sl = sh = None
        for j in range(i - 3, i - 14, -1):
            if sl is None and l[j] <= l[j - 1] and l[j] <= l[j - 2] and l[j] <= l[j + 1] and l[j] <= l[j + 2]:
                sl = l[j]
            if sh is None and h[j] >= h[j - 1] and h[j] >= h[j - 2] and h[j] >= h[j + 1] and h[j] >= h[j + 2]:
                sh = h[j]
        top = i - 23 + int(np.argmax(h[w]))
        bot = i - 23 + int(np.argmin(l[w]))
        if sl is not None and c[i] < sl and c[i - 1] >= sl and top >= i - 12 and top > bot:
            s.append((float(H["ct"][i]), -1))
        elif sh is not None and c[i] > sh and c[i - 1] <= sh and bot >= i - 12 and bot > top:
            s.append((float(H["ct"][i]), 1))
    return s


def sig_r5_failed_break(Q):
    """R5 Failed breakout: closes beyond the last 5 hours' high (low), then within 3 candles closes back inside."""
    c, h, l = Q["c"], Q["h"], Q["l"]
    n = len(c)
    s = []
    for i in range(25, n):
        hh = h[i - 24:i - 3].max()
        ll = l[i - 24:i - 3].min()
        for j in (i - 3, i - 2, i - 1):
            if c[j] > hh and c[i] < hh and c[i] < Q["o"][i] and max(c[i - 3:i]) > hh:
                s.append((float(Q["ct"][i]), -1))
                break
            if c[j] < ll and c[i] > ll and c[i] > Q["o"][i] and min(c[i - 3:i]) < ll:
                s.append((float(Q["ct"][i]), 1))
                break
    return s


def sig_c1_range_edge(H, Q):
    """C1 Range edges: price in the bottom (top) 12% of the last 16 hours' range, range not too wide, 15-minute candle turns back."""
    s = []
    hc = H["ct"]
    for i in range(100, len(Q["c"])):
        j = int(np.searchsorted(hc, Q["ct"][i], side="right")) - 1
        if j < 16:
            continue
        w = slice(j - 15, j + 1)
        hi, lo = H["h"][w].max(), H["l"][w].min()
        rng = hi - lo
        if rng <= 0:
            continue
        pos = (Q["c"][i] - lo) / rng
        if pos <= 0.12 and Q["c"][i] > Q["o"][i]:
            s.append((float(Q["ct"][i]), 1))
        elif pos >= 0.88 and Q["c"][i] < Q["o"][i]:
            s.append((float(Q["ct"][i]), -1))
    return s


def sig_c2_middle(Q):
    """C2 Back to the middle: 15-minute close outside the 20-candle band (2 sd), next candle closes back inside, RSI stretched."""
    c = Q["c"]
    m = sma(c, 20)
    sd = np.full(len(c), np.nan)
    for i in range(19, len(c)):
        sd[i] = c[i - 19:i + 1].std()
    r = rsi(c)
    s = []
    for i in range(25, len(c)):
        if np.isnan(sd[i - 1]) or np.isnan(r[i - 1]):
            continue
        up, lo = m[i - 1] + 2 * sd[i - 1], m[i - 1] - 2 * sd[i - 1]
        if c[i - 1] > up and c[i] < up and r[i - 1] > 68:
            s.append((float(Q["ct"][i]), -1))
        elif c[i - 1] < lo and c[i] > lo and r[i - 1] < 32:
            s.append((float(Q["ct"][i]), 1))
    return s


def sig_c3_squeeze(H):
    """C3 Squeeze breakout: 1-hour band width in the lowest fifth of the last 100 hours, then a close beyond the last 20 hours' high / low."""
    c = H["c"]
    m = sma(c, 20)
    w = np.full(len(c), np.nan)
    for i in range(19, len(c)):
        w[i] = 4 * c[i - 19:i + 1].std() / m[i]
    s = []
    for i in range(121, len(c)):
        past = w[i - 100:i]
        if np.isnan(w[i - 1]) or np.isnan(past).any():
            continue
        if w[i - 1] > np.percentile(past, 20):
            continue
        hh, ll = H["h"][i - 20:i].max(), H["l"][i - 20:i].min()
        if c[i] > hh:
            s.append((float(H["ct"][i]), 1))
        elif c[i] < ll:
            s.append((float(H["ct"][i]), -1))
    return s


# ---------------------------------------------------------------- run
def collect(name, M1, stop_d, t1d, t2d, usd):
    t1, o1, h1, l1, c1 = M1
    Q = agg(t1, o1, h1, l1, c1, 900)
    H = agg(t1, o1, h1, l1, c1, 3600)
    X4 = agg(t1, o1, h1, l1, c1, 14400)
    moods = {}
    for vn, prm in VARIANTS.items():
        mood, er, big = mood_series(H, *prm)
        moods[vn] = mood
        log(f"{name} [{vn}]: mood share trending {np.mean(mood == 0) * 100:.0f}%, reversing {np.mean(mood == 1) * 100:.0f}%, choppy {np.mean(mood == 2) * 100:.0f}%")
    q = np.nanpercentile(er, [25, 50, 75])
    log(f"{name}: efficiency ratio quartiles {q[0]:.2f} / {q[1]:.2f} / {q[2]:.2f}")
    sigs = {}
    try:
        for k, v in sig_bank(Q).items():
            sigs["Bank: " + k] = v
    except Exception as e:
        log(f"{name}: bank failed {type(e).__name__}: {e}")
    sigs["Live: 4-hour manipulation (08/12/16)"] = sig_manip(X4, {8, 12, 16})
    sigs["Sweep, 1 hour"] = sig_manip(H)
    sigs["Sweep, 15 min"] = sig_manip(Q)
    sigs["R1 Sell the bounce / buy the dip"] = sig_r1_bounce(Q, H)
    sigs["R2 Sweep of yesterday's high/low"] = sig_r2_pdlevel(Q)
    sigs["R3 Stretched too far, fade"] = sig_r3_stretch(H)
    sigs["R4 First structure break"] = sig_r4_structure(H)
    sigs["R5 Failed breakout"] = sig_r5_failed_break(Q)
    sigs["C1 Range edges"] = sig_c1_range_edge(H, Q)
    sigs["C2 Back to the middle"] = sig_c2_middle(Q)
    sigs["C3 Squeeze breakout"] = sig_c3_squeeze(H)
    t_end = float(t1[-1])
    rows = []   # (strategy, mood, code, pnl dollars, signal time, name)
    hc = H["ct"]
    for sname, lst in sigs.items():
        last = -1e18
        for ts, d in lst:
            if ts - last < 3600:          # one signal an hour per strategy, so the same setup isn't counted 4 times
                continue
            last = ts
            j = int(np.searchsorted(hc, ts, side="right")) - 1
            if j < 0 or j >= len(hc) or np.isnan(er[j]):
                continue
            i0 = int(np.searchsorted(t1, ts))
            if i0 >= len(t1) - 31:
                continue
            entry = float(o1[i0])
            r = sim((o1, h1, l1, c1), i0, d, entry, stop_d, t1d, t2d)
            if r is None:
                continue
            rows.append((sname, {vn: int(m[j]) for vn, m in moods.items()}, r[0], r[1] * usd, ts, name))
    # mood by day for the sanity check against what we saw (last 8 days)
    days = {vn: {} for vn in moods}
    for vn, m in moods.items():
        for j in range(len(m)):
            if np.isnan(er[j]):
                continue
            days[vn].setdefault(int(H["t"][j] // 86400), []).append(int(m[j]))
    return rows, days, t_end


def table(rows, mood_i, vn, since=None):
    by = {}
    for s, m, code, usd, ts, nm in rows:
        if m[vn] != mood_i:
            continue
        by.setdefault(s, []).append((code, usd, ts))
    out = []
    for s, v in by.items():
        n = len(v)
        won = sum(1 for x in v if x[0] in (1, 2)) / n * 100
        big = sum(1 for x in v if x[0] == 2) / n * 100
        lost = sum(1 for x in v if x[0] == 0) / n * 100
        per = sum(x[1] for x in v) / n
        rec = [x[1] for x in v if since and x[2] >= since]
        rper = (sum(rec) / len(rec)) if len(rec) >= 8 else None
        out.append((s, n, won, big, lost, per, rper))
    out.sort(key=lambda x: -x[5])
    return out


def fmt(rows, title, since, vn):
    lines = [title, "(won = hit the first target; big = hit the second target; lost = stop first; $ per trade on 0.01 lot after spread; last 30d = same, newest month only)", ""]
    for mi, mn in enumerate(MOODS):
        lines.append(f"== {mn.upper()} market ==")
        tb = table(rows, mi, vn, since=since)
        if not tb:
            lines.append("  no trades")
        for s, n, won, big, lost, per, rper in tb:
            flag = " (too few)" if n < 30 else ""
            rp = f", last 30d {rper:+.2f}$" if rper is not None else ""
            lines.append(f"  {s}: {n} trades, won {won:.0f}%, big {big:.0f}%, lost {lost:.0f}%, {per:+.2f}$ a trade{rp}{flag}")
        lines.append("")
    return "\n".join(lines)


def send(msg):
    log("RESULT\n" + msg)
    try:
        tok, uid = os.getenv("TELEGRAM_TOKEN"), os.getenv("ADMIN_USER_ID")
        for i in range(0, len(msg), 3800):
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", json={"chat_id": int(uid), "text": msg[i:i + 3800]}, timeout=20)
            time.sleep(0.5)
    except Exception as e:
        log(f"telegram send failed: {type(e).__name__}")


def main():
    try:
        os.nice(10)
    except Exception:
        pass
    allrows, perday = [], {}
    t_end = 0
    for sym, (name, sd, t1d, t2d, usd) in MK.items():
        try:
            rows = load(sym)
        except Exception as e:
            log(f"{sym} failed: {type(e).__name__}: {e}")
            continue
        a = np.array(rows, dtype=float)
        if len(a) < 20000:
            log(f"{sym}: too little data ({len(a)})")
            continue
        M1 = (a[:, 0].astype(np.int64), a[:, 1], a[:, 2], a[:, 3], a[:, 4])
        try:
            r, days, te = collect(name, M1, sd, t1d, t2d, usd)
        except Exception as e:
            import traceback
            log(f"{name}: collect failed {type(e).__name__}: {e}\n{traceback.format_exc()[-600:]}")
            continue
        allrows += r
        t_end = max(t_end, te)
        perday[name] = days
        log(f"{name}: {len(r)} test trades")
    if not allrows:
        send("Mood study: no data, nothing tested.")
        return
    since = t_end - 30 * 86400
    saved = []
    from datetime import datetime, timezone

    def out(msg):
        saved.append(msg)
        send(msg)

    for vn in VARIANTS:
        lines = [f"Mood label '{vn}' (efficiency {VARIANTS[vn][0]}, big move {VARIANTS[vn][1]}x, turn-back {VARIANTS[vn][2]} over {VARIANTS[vn][3]}h). Share of each day's hours, last 8 days", ""]
        for nm, dv in perday.items():
            lines.append(nm)
            for d in sorted(dv[vn])[-8:]:
                v = np.array(dv[vn][d])
                t, rv, ch = (np.mean(v == k) * 100 for k in range(3))
                lines.append(f"  {datetime.fromtimestamp(d * 86400, timezone.utc):%a %d %b}: trending {t:.0f}%, reversing {rv:.0f}%, choppy {ch:.0f}%")
            lines.append("")
        out("\n".join(lines))
        out(fmt(allrows, f"MOOD TEST [{vn}], gold + Bitcoin + US oil together, ~{DAYS} days", since, vn))
    for nm in perday:
        out(fmt([r for r in allrows if r[5] == nm], f"MOOD TEST [{list(VARIANTS)[0]}], {nm} only", since, list(VARIANTS)[0]))
    # keep a copy where I can read it
    try:
        url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY")
        h = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json",
             "Prefer": "resolution=merge-duplicates,return=minimal"}
        for i, m in enumerate(saved):
            requests.post(f"{url}/rest/v1/app_push_state?on_conflict=key", headers=h, timeout=15,
                          json={"key": f"{_KEY}{i:02d}", "value": m, "updated_at": datetime.utcnow().isoformat() + "Z"})
        log(f"saved {len(saved)} result blocks")
    except Exception as e:
        log(f"could not save results: {type(e).__name__}")


if __name__ == "__main__":
    main()
