"""Market mood routing for scheduled and manual signals.

mood(c1h)  -> "trending" | "reversing" | "choppy" (+ direction of the big move that is now turning back)
route(res, c1h, c15, pair_key) -> the bank result, changed only when the market is reversing or choppy:
  reversing: entries WITH the big move are stopped; a reversal entry (bounce / dip, failed breakout, pivot reversal) is used when one fires
  choppy:    the first structure break is used when it fires, otherwise the normal bank answer stays
  trending:  nothing changes
Same label rules as the 90-day test ("B relaxed"). Never makes the bank say yes where it said no, except through the reversal /
structure ideas above, so the number of signals does not go down in trending markets.
"""
import os
import time

import ema_trend

MOOD_ROUTE = os.getenv("MOOD_ROUTE", "1") == "1"
ER_T, BIGK, FRAC, BACK = 0.18, 1.2, 0.20, 6


def _clean(c, secs):
    out = []
    for x in ema_trend.closed_only(c or [], secs):
        t = ema_trend._ts(x.get("time"))
        if t is None:
            continue
        try:
            out.append({"t": t, "ct": t + secs, "o": float(x["open"]), "h": float(x["high"]), "l": float(x["low"]), "c": float(x["close"])})
        except Exception:
            continue
    return out


def _adr(H):
    """Normal daily range: mean of the earlier days' high-low (needs 5 days)."""
    days = {}
    for x in H:
        d = int(x["t"] // 86400)
        r = days.setdefault(d, [x["h"], x["l"]])
        r[0] = max(r[0], x["h"])
        r[1] = min(r[1], x["l"])
    cur = int(H[-1]["t"] // 86400)
    prev = [v[0] - v[1] for d, v in days.items() if cur - 20 <= d < cur]
    return (sum(prev) / len(prev)) if len(prev) >= 5 else None


def mood(H):
    """H = cleaned closed 1-hour candles. Returns (mood, impulse) where impulse is +1 (big rise) / -1 (big fall) / 0."""
    if len(H) < 30:
        return "unknown", 0
    adr = _adr(H)
    if not adr:
        return "unknown", 0
    i = len(H) - 1
    w = H[i - 23:i + 1]
    path = sum(abs(H[k]["c"] - H[k - 1]["c"]) for k in range(i - 22, i + 1))
    er = abs(H[i]["c"] - H[i - 23]["c"]) / path if path > 0 else 0.0
    hi, lo = max(x["h"] for x in w), min(x["l"] for x in w)
    rng = hi - lo
    imp = 0
    if rng >= BIGK * adr:
        ih = max(range(24), key=lambda k: w[k]["h"])
        il = min(range(24), key=lambda k: w[k]["l"])
        up = ih > il
        imp = 1 if up else -1
        last = H[i]["c"] - H[i - BACK]["c"]
        against = -last if up else last
        if against >= FRAC * rng:
            return "reversing", imp
    return ("trending" if er >= ER_T else "choppy"), 0


def _idea_dict(name, label, direction):
    return {"name": name, "family": "reversal", "direction": direction, "label": label, "agree_labels": [label]}


def idea_r1(Q, H, adr):
    """Sell the bounce / buy the dip after a big move."""
    i = len(Q) - 1
    if i < 2 or len(H) < 24 or not adr:
        return None
    w = H[-24:]
    hi, lo = max(x["h"] for x in w), min(x["l"] for x in w)
    rng = hi - lo
    if rng <= 0 or rng < 0.6 * adr:
        return None
    ih = max(range(24), key=lambda k: w[k]["h"])
    il = min(range(24), key=lambda k: w[k]["l"])
    q, p = Q[i], Q[i - 1]
    if ih < il:
        ret = (q["c"] - lo) / rng
        if 0.4 <= ret <= 0.65 and q["c"] < q["o"] and q["c"] < p["l"]:
            return "SELL"
    elif il < ih:
        ret = (hi - q["c"]) / rng
        if 0.4 <= ret <= 0.65 and q["c"] > q["o"] and q["c"] > p["h"]:
            return "BUY"
    return None


def idea_r5(Q):
    """Failed breakout: closed beyond the last hours' high (low), then back inside within 3 candles."""
    n = len(Q)
    i = n - 1
    if n < 30:
        return None
    hh = max(x["h"] for x in Q[i - 24:i - 3])
    ll = min(x["l"] for x in Q[i - 24:i - 3])
    q = Q[i]
    for j in (i - 3, i - 2, i - 1):
        if Q[j]["c"] > hh and q["c"] < hh and q["c"] < q["o"] and max(x["c"] for x in Q[i - 3:i]) > hh:
            return "SELL"
        if Q[j]["c"] < ll and q["c"] > ll and q["c"] > q["o"] and min(x["c"] for x in Q[i - 3:i]) < ll:
            return "BUY"
    return None


def idea_r4(H):
    """First structure break after a 24h high (low): close under the last swing low (over the last swing high)."""
    n = len(H)
    i = n - 1
    if n < 40:
        return None
    sl = sh = None
    for j in range(i - 3, i - 14, -1):
        if sl is None and all(H[j]["l"] <= H[j + k]["l"] for k in (-2, -1, 1, 2)):
            sl = H[j]["l"]
        if sh is None and all(H[j]["h"] >= H[j + k]["h"] for k in (-2, -1, 1, 2)):
            sh = H[j]["h"]
    w = H[i - 23:i + 1]
    top = max(range(24), key=lambda k: w[k]["h"]) + i - 23
    bot = min(range(24), key=lambda k: w[k]["l"]) + i - 23
    c, pc = H[i]["c"], H[i - 1]["c"]
    if sl is not None and c < sl and pc >= sl and top >= i - 12 and top > bot:
        return "SELL"
    if sh is not None and c > sh and pc <= sh and bot >= i - 12 and bot > top:
        return "BUY"
    return None


# ---- 18 Dec 2026 (Henry): more entries for choppy and reversing Forex markets, tried before the fallbacks ----
def _atr(Q, n=14):
    if len(Q) < n + 2:
        return None
    trs = [max(Q[k]["h"] - Q[k]["l"], abs(Q[k]["h"] - Q[k - 1]["c"]), abs(Q[k]["l"] - Q[k - 1]["c"])) for k in range(len(Q) - n, len(Q))]
    return sum(trs) / n


def _rsi_series(closes, n=14):
    """Wilder RSI for every candle (None until n candles exist)."""
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    g = l = 0.0
    for k in range(1, n + 1):
        d = closes[k] - closes[k - 1]
        g += max(d, 0.0)
        l += max(-d, 0.0)
    g, l = g / n, l / n
    out[n] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    for k in range(n + 1, len(closes)):
        d = closes[k] - closes[k - 1]
        g = (g * (n - 1) + max(d, 0.0)) / n
        l = (l * (n - 1) + max(-d, 0.0)) / n
        out[k] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    return out


def _adx_last_two(H, n=14):
    """(ADX now, ADX one candle ago) on 1-hour candles, or None."""
    if len(H) < 3 * n:
        return None
    pdm, mdm, tr = [], [], []
    for k in range(1, len(H)):
        up, dn = H[k]["h"] - H[k - 1]["h"], H[k - 1]["l"] - H[k]["l"]
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
        tr.append(max(H[k]["h"] - H[k]["l"], abs(H[k]["h"] - H[k - 1]["c"]), abs(H[k]["l"] - H[k - 1]["c"])))
    sp, sm, st = sum(pdm[:n]), sum(mdm[:n]), sum(tr[:n])
    dxs = []
    for k in range(n, len(tr) + 1):
        if k > n:
            sp = sp - sp / n + pdm[k - 1]
            sm = sm - sm / n + mdm[k - 1]
            st = st - st / n + tr[k - 1]
        if st <= 0:
            dxs.append(0.0)
            continue
        pi, mi = 100 * sp / st, 100 * sm / st
        dxs.append(100 * abs(pi - mi) / (pi + mi) if pi + mi > 0 else 0.0)
    if len(dxs) < n + 1:
        return None
    a = sum(dxs[:n]) / n
    series = [a]
    for d in dxs[n:]:
        a = (a * (n - 1) + d) / n
        series.append(a)
    return series[-1], series[-2]


def _trend_still_strong(H):
    """Reversal ideas wait when the 1-hour trend is still strong: ADX above 40 and still rising."""
    try:
        r = _adx_last_two(H)
        return bool(r and r[0] > 40 and r[0] > r[1])
    except Exception:
        return False


def _fresh(Q):
    return bool(Q) and (time.time() - Q[-1]["ct"]) <= 1200


def idea_sweep(Q):
    """Liquidity sweep: last closed 15-minute candle wicks past the last 20 candles' high (low) and closes back inside, or the candle
    before did and the last one closes beyond its far side."""
    n = len(Q)
    if n < 40 or not _fresh(Q):
        return None
    a = _atr(Q)
    if not a:
        return None
    i = n - 1
    hi, lo = max(x["h"] for x in Q[i - 20:i]), min(x["l"] for x in Q[i - 20:i])
    q = Q[i]
    rng = q["h"] - q["l"]
    if rng > 0:
        if q["h"] > hi + 0.1 * a and q["c"] < hi and q["c"] < q["o"] and (q["h"] - max(q["o"], q["c"])) >= 0.5 * rng:
            return "SELL"
        if q["l"] < lo - 0.1 * a and q["c"] > lo and q["c"] > q["o"] and (min(q["o"], q["c"]) - q["l"]) >= 0.5 * rng:
            return "BUY"
    hi2, lo2 = max(x["h"] for x in Q[i - 21:i - 1]), min(x["l"] for x in Q[i - 21:i - 1])
    p = Q[i - 1]
    if p["h"] > hi2 + 0.1 * a and p["c"] < hi2 and q["c"] < p["l"] and q["c"] < q["o"]:
        return "SELL"
    if p["l"] < lo2 - 0.1 * a and p["c"] > lo2 and q["c"] > p["h"] and q["c"] > q["o"]:
        return "BUY"
    return None


def idea_bb_rsi(Q):
    """Band and RSI extreme: the candle before closed outside the 20-candle band (2 deviations) with RSI over 70 / under 30,
    and the last candle closes back inside the band in the turning direction."""
    n = len(Q)
    if n < 40 or not _fresh(Q):
        return None
    cl = [x["c"] for x in Q]
    rsi = _rsi_series(cl)
    i = n - 1
    w = cl[i - 20:i]
    m = sum(w) / 20
    sd = (sum((v - m) ** 2 for v in w) / 20) ** 0.5
    if sd <= 0 or rsi[i - 1] is None:
        return None
    up, dn = m + 2 * sd, m - 2 * sd
    p, q = Q[i - 1], Q[i]
    if p["c"] > up and rsi[i - 1] >= 70 and q["c"] < up and q["c"] < q["o"]:
        return "SELL"
    if p["c"] < dn and rsi[i - 1] <= 30 and q["c"] > dn and q["c"] > q["o"]:
        return "BUY"
    return None


def idea_avg_return(Q):
    """Return to average price: price is far (2.2 x ATR) from today's average price and the last candle turns back toward it."""
    n = len(Q)
    if n < 40 or not _fresh(Q):
        return None
    a = _atr(Q)
    if not a:
        return None
    day = int(Q[-1]["t"] // 86400)
    D = [x for x in Q if int(x["t"] // 86400) == day]
    if len(D) < 8:
        return None
    avg = sum((x["h"] + x["l"] + x["c"]) / 3 for x in D) / len(D)
    q, p = Q[-1], Q[-2]
    dev = q["c"] - avg
    if dev >= 2.2 * a and q["c"] < q["o"] and q["c"] < p["c"]:
        return "SELL"
    if dev <= -2.2 * a and q["c"] > q["o"] and q["c"] > p["c"]:
        return "BUY"
    return None


def idea_rsi_div(Q):
    """RSI divergence: price makes a higher high (lower low) than the last swing but RSI does not; the last candle then turns."""
    n = len(Q)
    if n < 60 or not _fresh(Q):
        return None
    cl = [x["c"] for x in Q]
    rsi = _rsi_series(cl)
    i = n - 1
    sh, sl = [], []
    for j in range(i - 40, i):
        if all(Q[j]["h"] >= Q[j + k]["h"] for k in (-2, -1, 1)):
            sh.append(j)
        if all(Q[j]["l"] <= Q[j + k]["l"] for k in (-2, -1, 1)):
            sl.append(j)
    q, p = Q[i], Q[i - 1]
    if len(sh) >= 2:
        a, b = sh[-2], sh[-1]
        if (i - b) <= 6 and b - a >= 4 and Q[b]["h"] > Q[a]["h"] and rsi[a] and rsi[b] and rsi[a] >= 60 and rsi[b] <= rsi[a] - 3 \
                and q["c"] < q["o"] and q["c"] < p["l"]:
            return "SELL"
    if len(sl) >= 2:
        a, b = sl[-2], sl[-1]
        if (i - b) <= 6 and b - a >= 4 and Q[b]["l"] < Q[a]["l"] and rsi[a] and rsi[b] and rsi[a] <= 40 and rsi[b] >= rsi[a] + 3 \
                and q["c"] > q["o"] and q["c"] > p["h"]:
            return "BUY"
    return None


def idea_reversal_candle(Q):
    """Reversal candle at the day's extreme: a shooting star / bearish engulfing near the last 24 hours' high (SELL),
    a hammer / bullish engulfing near the 24-hour low (BUY)."""
    n = len(Q)
    if n < 100 or not _fresh(Q):
        return None
    a = _atr(Q)
    if not a:
        return None
    w = Q[-96:]
    top, bot = max(x["h"] for x in w), min(x["l"] for x in w)
    q, p = Q[-1], Q[-2]
    rng = q["h"] - q["l"]
    if rng <= 0:
        return None
    body = abs(q["c"] - q["o"])
    upw, lw = q["h"] - max(q["o"], q["c"]), min(q["o"], q["c"]) - q["l"]
    if q["h"] >= top - 0.25 * a or p["h"] >= top - 0.25 * a:
        star = upw >= 2 * max(body, 0.05 * rng) and upw >= 0.6 * rng and q["c"] < q["o"] + 0.0
        engulf = p["c"] > p["o"] and q["c"] < q["o"] and q["o"] >= p["c"] and q["c"] <= p["o"]
        if star or engulf:
            return "SELL"
    if q["l"] <= bot + 0.25 * a or p["l"] <= bot + 0.25 * a:
        ham = lw >= 2 * max(body, 0.05 * rng) and lw >= 0.6 * rng and q["c"] > q["o"] - 0.0
        engulf = p["c"] < p["o"] and q["c"] > q["o"] and q["o"] <= p["c"] and q["c"] >= p["o"]
        if ham or engulf:
            return "BUY"
    return None


def idea_pivot(c15):
    """The bank's own pivot-reversal idea on the latest closed 15-minute candle."""
    import strategy_bank
    r = strategy_bank.evaluate(c15)
    for x in (r or {}).get("ideas") or []:
        if x.get("name") == "pivotrev":
            return x["direction"]
    return None


def route(res, c1h, c15, pair_key=""):
    """Returns (res, note). res is the bank result, possibly replaced; note is a short log line or ''."""
    if not MOOD_ROUTE:
        return res, ""
    try:
        H = _clean(c1h, 3600)
        m, imp = mood(H)
        if m in ("trending", "unknown"):
            return res, f"mood {m}"
        best = (res or {}).get("best")
        out = dict(res or {"ideas": [], "agree": 0})
        out.setdefault("ideas", [])
        out.setdefault("agree", 0)
        Q = _clean(c15, 900)
        adr = _adr(H)
        if m == "reversing":
            d = idea_r1(Q, H, adr)
            name, label = "r1_bounce", "Reversal after a big move"
            if not d:
                d = idea_r5(Q)
                name, label = "r5_failed_break", "Failed breakout reversal"
            if not d and c15:
                d = idea_pivot(c15)
                name, label = "pivotrev", "Pivot reversal"
            if d:
                dd = d if d in ("BUY", "SELL") else None
                if dd:
                    out["best"] = _idea_dict(name, label, dd)
                    out["agree"] = max(out.get("agree", 0), 1)
                    return out, f"mood reversing: {label} {dd}"
            # no reversal entry: stop entries WITH the big move, leave the rest of the bank alone
            if best and imp and ((imp > 0 and best["direction"] == "BUY") or (imp < 0 and best["direction"] == "SELL")):
                out["best"] = None
                out["why"] = "the market made a big move and is now turning back: no entry in the direction of that move"
                return out, "mood reversing: bank entry with the big move blocked"
            return res, "mood reversing: no reversal entry, bank unchanged"
        if m == "choppy":
            d = idea_r4(H)
            if d and (time.time() - H[-1]["ct"]) <= 1200:
                out["best"] = _idea_dict("r4_structure", "First structure break", d)
                out["agree"] = max(out.get("agree", 0), 1)
                return out, f"mood choppy: First structure break {d}"
            return res, "mood choppy: bank unchanged"
    except Exception as e:
        return res, f"mood router skipped: {type(e).__name__}: {str(e)[:80]}"
    return res, ""


def mood_and_idea(c1h, c15, extra=False):
    """(mood, idea, note). idea is {"name","family","direction","label","agree_labels"} or None.
    reversing: sell the bounce / buy the dip, then failed breakout, then pivot reversal. choppy: first structure break."""
    H = _clean(c1h, 3600)
    m, imp = mood(H)
    if m in ("trending", "unknown"):
        return m, None, ""
    Q = _clean(c15, 900)
    adr = _adr(H)
    if m == "reversing":
        for fn, name, label in ((lambda: idea_r1(Q, H, adr), "r1_bounce", "Reversal after a big move"),
                                (lambda: idea_r5(Q), "r5_failed_break", "Failed breakout reversal"),
                                (lambda: idea_pivot(c15), "pivotrev", "Pivot reversal")) + _extra_rev(extra, Q, H):
            try:
                d = fn()
            except Exception:
                d = None
            if d in ("BUY", "SELL"):
                return m, _idea_dict(name, label, d), f"{label} {d}"
        return m, None, "no reversal entry, fallbacks"
    # choppy (Dec 11, Henry): range edge (added in trading_bot, runs before this), then failed breakout, pivot reversal, first structure break
    for fn, name, label in ((lambda: idea_r5(Q), "r5_failed_break", "Failed breakout reversal"),
                            (lambda: idea_pivot(c15), "pivotrev", "Pivot reversal"),
                            (lambda: idea_r4(H) if (time.time() - H[-1]["ct"]) <= 1200 else None, "r4_structure", "First structure break")) + _extra_chop(extra, Q):
        try:
            d = fn()
        except Exception:
            d = None
        if d in ("BUY", "SELL"):
            return m, _idea_dict(name, label, d), f"{label} {d}"
    return m, None, "no range entry, fallbacks"


def _extra_rev(extra, Q, H):
    """Forex only (extra=True): more reversing-market entries, tried after the old ones. Waits while the 1-hour trend is still strong."""
    if not extra:
        return ()
    strong = _trend_still_strong(H)
    out = [(lambda: idea_sweep(Q), "sweep", "Liquidity sweep reversal")]
    if not strong:
        out += [(lambda: idea_rsi_div(Q), "rsi_div", "RSI divergence"),
                (lambda: idea_reversal_candle(Q), "rev_candle", "Reversal candle at the day's extreme")]
    return tuple(out)


def _extra_chop(extra, Q):
    """Forex only (extra=True): more choppy-market entries, tried after the old ones."""
    if not extra:
        return ()
    return ((lambda: idea_sweep(Q), "sweep", "Liquidity sweep reversal"),
            (lambda: idea_bb_rsi(Q), "bb_rsi", "Band and RSI extreme"),
            (lambda: idea_avg_return(Q), "avg_return", "Return to average price"))


def day_size(c1h):
    """How big the last 24 hours are against the pair's normal day: (ratio, "quiet" | "normal" | "wild" | "unknown").
    quiet = under 0.8 of a normal day, wild = 1.3 or more. Only a label (logged); it does not change any signal."""
    try:
        H = _clean(c1h, 3600)
        if len(H) < 30:
            return None, "unknown"
        adr = _adr(H)
        if not adr:
            return None, "unknown"
        w = H[-24:]
        r = (max(x["h"] for x in w) - min(x["l"] for x in w)) / adr
        return r, ("wild" if r >= 1.3 else "quiet" if r < 0.8 else "normal")
    except Exception:
        return None, "unknown"
