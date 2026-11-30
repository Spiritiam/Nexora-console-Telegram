"""TEST ONLY (not used by the live bot): pattern-first strategy.

Setup  = a double top / double bottom or a head and shoulders (top / inverse) has formed on the chart.
Trigger = the EMAs (25 / 50) confirm the turn. Several trigger rules are tested side by side.
Walks one instrument's candles bar by bar and returns every simulated trade.
"""
import bisect

PIVOT = 3
PEAK_TOL_ATR = 0.5
MIN_DEPTH_ATR = 1.0
HEAD_ATR = 0.5
TRIG_WINDOW = 40        # bars after the last peak during which a trigger may still fire
MAX_SPAN = 60           # the two tops of a double top may be at most this many bars apart
RULES = ("A_close_vs_ema25", "B_ema25_crosses_ema50", "C_neckline_break", "D_neckline_and_ema_stack", "E_close_vs_ema25_and_stack")


def _ema(values, period):
    if len(values) < period:
        return [None] * len(values)
    k = 2.0 / (period + 1)
    prev = sum(values[:period]) / period
    out = [None] * (period - 1) + [prev]
    for v in values[period:]:
        prev = v * k + prev * (1 - k)
        out.append(prev)
    return out


def _atr_series(c, n=14):
    out = [None] * len(c)
    trs = []
    a = None
    for i in range(1, len(c)):
        h, l, pc = c[i]["high"], c[i]["low"], c[i - 1]["close"]
        tr = max(h - l, abs(h - pc), abs(l - pc))
        trs.append(tr)
        if len(trs) == n:
            a = sum(trs) / n
        elif len(trs) > n:
            a = (a * (n - 1) + tr) / n
        out[i] = a
    return out


def _pivots(c, s=PIVOT):
    hi, lo = [], []
    for i in range(s, len(c) - s):
        w = c[i - s:i + s + 1]
        if c[i]["high"] == max(x["high"] for x in w):
            hi.append(i)
        if c[i]["low"] == min(x["low"] for x in w):
            lo.append(i)
    return hi, lo


def _setups(c, atr, hi, lo, i):
    """Patterns formed and still valid at closed bar i. Each: dict(key, kind, side, neck, extreme, last_peak)."""
    a = atr[i]
    if not a:
        return []
    out = []
    tol = PEAK_TOL_ATR * a
    kh = bisect.bisect_right(hi, i - PIVOT)
    kl = bisect.bisect_right(lo, i - PIVOT)
    # double top
    if kh >= 2:
        i1, i2 = hi[kh - 2], hi[kh - 1]
        p1, p2 = c[i1]["high"], c[i2]["high"]
        if 5 <= i2 - i1 <= MAX_SPAN and i - i2 <= TRIG_WINDOW and abs(p1 - p2) <= tol:
            neck = min(x["low"] for x in c[i1:i2 + 1])
            top = max(p1, p2)
            if top - neck >= MIN_DEPTH_ATR * a and max(x["high"] for x in c[i2:i + 1]) <= top + tol:
                out.append({"key": ("dt", i1, i2), "kind": "double", "side": "SELL", "neck": neck, "extreme": top})
    # head and shoulders (top)
    if kh >= 3:
        i1, i2, i3 = hi[kh - 3], hi[kh - 2], hi[kh - 1]
        p1, p2, p3 = c[i1]["high"], c[i2]["high"], c[i3]["high"]
        if i - i3 <= TRIG_WINDOW and i3 - i1 <= 2 * MAX_SPAN and p2 - max(p1, p3) >= HEAD_ATR * a and abs(p1 - p3) <= 1.6 * tol:
            neck = min(min(x["low"] for x in c[i1:i2 + 1]), min(x["low"] for x in c[i2:i3 + 1]))
            if max(x["high"] for x in c[i3:i + 1]) <= p2:
                out.append({"key": ("hst", i1, i2, i3), "kind": "hs", "side": "SELL", "neck": neck, "extreme": p2})
    # double bottom
    if kl >= 2:
        i1, i2 = lo[kl - 2], lo[kl - 1]
        p1, p2 = c[i1]["low"], c[i2]["low"]
        if 5 <= i2 - i1 <= MAX_SPAN and i - i2 <= TRIG_WINDOW and abs(p1 - p2) <= tol:
            neck = max(x["high"] for x in c[i1:i2 + 1])
            bot = min(p1, p2)
            if neck - bot >= MIN_DEPTH_ATR * a and min(x["low"] for x in c[i2:i + 1]) >= bot - tol:
                out.append({"key": ("db", i1, i2), "kind": "double", "side": "BUY", "neck": neck, "extreme": bot})
    # inverse head and shoulders
    if kl >= 3:
        i1, i2, i3 = lo[kl - 3], lo[kl - 2], lo[kl - 1]
        p1, p2, p3 = c[i1]["low"], c[i2]["low"], c[i3]["low"]
        if i - i3 <= TRIG_WINDOW and i3 - i1 <= 2 * MAX_SPAN and min(p1, p3) - p2 >= HEAD_ATR * a and abs(p1 - p3) <= 1.6 * tol:
            neck = max(max(x["high"] for x in c[i1:i2 + 1]), max(x["high"] for x in c[i2:i3 + 1]))
            if min(x["low"] for x in c[i3:i + 1]) >= p2:
                out.append({"key": ("hsb", i1, i2, i3), "kind": "hs", "side": "BUY", "neck": neck, "extreme": p2})
    return out


def _trigger(rule, side, c, e25, e50, i, neck):
    cl = c[i]["close"]
    if e25[i] is None or e50[i] is None or e25[i - 1] is None or e50[i - 1] is None:
        return False
    sell = side == "SELL"
    stack = e25[i] < e50[i] if sell else e25[i] > e50[i]
    if rule == "A_close_vs_ema25":
        return cl < e25[i] if sell else cl > e25[i]
    if rule == "B_ema25_crosses_ema50":
        return (e25[i] < e50[i] and e25[i - 1] >= e50[i - 1]) if sell else (e25[i] > e50[i] and e25[i - 1] <= e50[i - 1])
    if rule == "C_neckline_break":
        return cl < neck if sell else cl > neck
    if rule == "D_neckline_and_ema_stack":
        return (cl < neck if sell else cl > neck) and stack
    if rule == "E_close_vs_ema25_and_stack":
        return (cl < e25[i] if sell else cl > e25[i]) and stack
    return False


def _sim(c, i, side, sl, tp, hold):
    n = len(c)
    for j in range(i + 1, min(n, i + 1 + hold)):
        hi, lo = c[j]["high"], c[j]["low"]
        hit_sl = hi >= sl if side == "SELL" else lo <= sl
        hit_tp = lo <= tp if side == "SELL" else hi >= tp
        if hit_sl:
            return "SL", j
        if hit_tp:
            return "TP", j
    return None, None


def walk(c, hold_bars):
    """c: closed candles oldest first (dicts with open/high/low/close). Returns a list of trade dicts."""
    n = len(c)
    if n < 200:
        return []
    closes = [x["close"] for x in c]
    e25, e50 = _ema(closes, 25), _ema(closes, 50)
    atr = _atr_series(c)
    hi, lo = _pivots(c)
    trades = []
    done = set()
    free_at = {}
    for i in range(60, n - 2):
        a = atr[i]
        if not a:
            continue
        for st in _setups(c, atr, hi, lo, i):
            for rule in RULES:
                if (rule, st["key"]) in done:
                    continue
                if not _trigger(rule, st["side"], c, e25, e50, i, st["neck"]):
                    continue
                done.add((rule, st["key"]))
                side, entry = st["side"], c[i]["close"]
                for style in ("pattern", "atr"):
                    if free_at.get((rule, style), -1) >= i:
                        continue
                    if style == "pattern":
                        sl = st["extreme"] + 0.2 * a if side == "SELL" else st["extreme"] - 0.2 * a
                        dist = abs(sl - entry)
                        if not (0.4 * a <= dist <= 6 * a) or (side == "SELL" and sl <= entry) or (side == "BUY" and sl >= entry):
                            continue
                        tp = entry - 2 * dist if side == "SELL" else entry + 2 * dist
                    else:
                        sl = entry + 1.5 * a if side == "SELL" else entry - 1.5 * a
                        tp = entry - 3.0 * a if side == "SELL" else entry + 3.0 * a
                    out, j = _sim(c, i, side, sl, tp, hold_bars)
                    if not out:
                        continue
                    free_at[(rule, style)] = j
                    trades.append({"rule": rule, "style": style, "side": side, "pat": st["kind"], "win": out == "TP"})
                    if style == "atr" and rule == "C_neckline_break":
                        # control: the same bars traded the OTHER way with the same ATR exit
                        rs = "BUY" if side == "SELL" else "SELL"
                        sl2 = entry - 1.5 * a if rs == "BUY" else entry + 1.5 * a
                        tp2 = entry + 3.0 * a if rs == "BUY" else entry - 3.0 * a
                        o2, j2 = _sim(c, i, rs, sl2, tp2, hold_bars)
                        if o2:
                            trades.append({"rule": "CONTROL_opposite_direction", "style": "atr", "side": rs, "pat": st["kind"], "win": o2 == "TP"})
    return trades
