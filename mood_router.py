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


def mood_and_idea(c1h, c15):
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
                                (lambda: idea_pivot(c15), "pivotrev", "Pivot reversal")):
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
                            (lambda: idea_r4(H) if (time.time() - H[-1]["ct"]) <= 1200 else None, "r4_structure", "First structure break")):
        try:
            d = fn()
        except Exception:
            d = None
        if d in ("BUY", "SELL"):
            return m, _idea_dict(name, label, d), f"{label} {d}"
    return m, None, "no range entry, fallbacks"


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
