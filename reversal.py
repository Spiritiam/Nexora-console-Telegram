"""Reversal detector for the 3 EMA strategy: tells us when a trend is turning.

Two independent signals (both built from the 5-minute candles the bot already fetches):

1. Flip ladder - the 15 and 30 minute charts (5 minute and 1 hour are reported too) are each checked:
   price on the far side of its 25 EMA AND the 25 EMA on the far side of the 50 EMA.
   When 15 and 30 minute both point the same way, and they did not a couple of hours ago, the trend is turning.
   The 15 / 30 minute / 1 hour candles are built from the last 3 / 6 / 12 closed 5-minute candles
   (rolling blocks that always end on the latest closed bar), so no extra candle feeds are needed.

2. Pattern - double top / double bottom and head and shoulders (top and inverse) on the 15 minute and
   1 hour candles. Only counts once price has CLOSED through the neckline.

analyze(candles5) -> {"ladder": "DOWN"|"UP"|None, "ladder_fresh": same, "pattern": "TOP"|"BOTTOM"|None, "detail": {...}}
"""
import os

REV_FAST, REV_MID = 25, 50
LADDER_TFS = [t.strip() for t in os.getenv("REV_LADDER_TFS", "m15,m30").split(",") if t.strip()]
FRESH_BARS = int(os.getenv("REV_FRESH_BARS", "48"))  # a flip counts as fresh (a real turn) if the ladder was not already that way this many 5-minute bars ago
TF_BLOCK = {"m5": 1, "m15": 3, "m30": 6, "h1": 12}
PIVOT = int(os.getenv("REV_PIVOT_BARS", "3"))       # bars each side that make a swing high / low
PEAK_TOL_ATR = float(os.getenv("REV_PEAK_TOL_ATR", "0.5"))   # two tops count as equal within this many ATR
MIN_DEPTH_ATR = float(os.getenv("REV_MIN_DEPTH_ATR", "1.0"))  # the dip between two tops must be this deep
HEAD_ATR = float(os.getenv("REV_HEAD_ATR", "0.5"))  # the head must stand this far above the shoulders
RECENT_BARS = int(os.getenv("REV_PATTERN_RECENT", "40"))      # the last peak must be this recent (in that timeframe's bars)


def _ema(values, period):
    if len(values) < period:
        return []
    k = 2.0 / (period + 1)
    prev = sum(values[:period]) / period
    out = [None] * (period - 1) + [prev]
    for v in values[period:]:
        prev = v * k + prev * (1 - k)
        out.append(prev)
    return out


def _atr(c, n=14):
    trs = []
    for i in range(1, len(c)):
        h, l, pc = c[i]["high"], c[i]["low"], c[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < n:
        return None
    a = sum(trs[:n]) / n
    for t in trs[n:]:
        a = (a * (n - 1) + t) / n
    return a


def resample(c, k):
    """Group closed candles in blocks of k, counted back from the newest one (the newest block is always complete)."""
    if k <= 1:
        return list(c)
    out = []
    end = len(c)
    while end - k >= 0:
        blk = c[end - k:end]
        out.append({"open": blk[0]["open"], "high": max(x["high"] for x in blk),
                    "low": min(x["low"] for x in blk), "close": blk[-1]["close"]})
        end -= k
    out.reverse()
    return out


def tf_flip(c):
    """'DOWN' / 'UP' / None for one timeframe's closed candles."""
    if len(c) < REV_MID + 10:
        return None
    closes = [x["close"] for x in c]
    e25, e50 = _ema(closes, REV_FAST), _ema(closes, REV_MID)
    if not e25 or not e50 or e25[-1] is None or e50[-1] is None:
        return None
    last = closes[-1]
    if last < e25[-1] < e50[-1]:
        return "DOWN"
    if last > e25[-1] > e50[-1]:
        return "UP"
    return None


def _pivots(c, s=PIVOT):
    hi, lo = [], []
    for i in range(s, len(c) - s):
        w = c[i - s:i + s + 1]
        if c[i]["high"] == max(x["high"] for x in w):
            hi.append(i)
        if c[i]["low"] == min(x["low"] for x in w):
            lo.append(i)
    return hi, lo


def pattern_on(c):
    """'TOP' / 'BOTTOM' / None for one timeframe, only when the neckline has been closed through."""
    if len(c) < 60:
        return None
    a = _atr(c)
    if not a or a <= 0:
        return None
    hi, lo = _pivots(c)
    n = len(c)
    last_close = c[-1]["close"]
    tol = PEAK_TOL_ATR * a

    # double top: two similar highs, a real dip between them, price now closed under the dip's low
    if len(hi) >= 2:
        i1, i2 = hi[-2], hi[-1]
        p1, p2 = c[i1]["high"], c[i2]["high"]
        if i2 - i1 >= 5 and n - i2 <= RECENT_BARS and abs(p1 - p2) <= tol:
            neck = min(x["low"] for x in c[i1:i2 + 1])
            if min(p1, p2) - neck >= MIN_DEPTH_ATR * a and max(x["high"] for x in c[i2:]) <= max(p1, p2) + tol \
                    and last_close < neck:
                return "TOP"
    # double bottom (mirror)
    if len(lo) >= 2:
        i1, i2 = lo[-2], lo[-1]
        p1, p2 = c[i1]["low"], c[i2]["low"]
        if i2 - i1 >= 5 and n - i2 <= RECENT_BARS and abs(p1 - p2) <= tol:
            neck = max(x["high"] for x in c[i1:i2 + 1])
            if neck - max(p1, p2) >= MIN_DEPTH_ATR * a and min(x["low"] for x in c[i2:]) >= min(p1, p2) - tol \
                    and last_close > neck:
                return "BOTTOM"
    # head and shoulders (top)
    if len(hi) >= 3:
        i1, i2, i3 = hi[-3], hi[-2], hi[-1]
        p1, p2, p3 = c[i1]["high"], c[i2]["high"], c[i3]["high"]
        if n - i3 <= RECENT_BARS and p2 - max(p1, p3) >= HEAD_ATR * a and abs(p1 - p3) <= 1.6 * tol:
            neck = min(min(x["low"] for x in c[i1:i2 + 1]), min(x["low"] for x in c[i2:i3 + 1]))
            if last_close < neck and max(x["high"] for x in c[i3:]) <= p2:
                return "TOP"
    # inverse head and shoulders
    if len(lo) >= 3:
        i1, i2, i3 = lo[-3], lo[-2], lo[-1]
        p1, p2, p3 = c[i1]["low"], c[i2]["low"], c[i3]["low"]
        if n - i3 <= RECENT_BARS and min(p1, p3) - p2 >= HEAD_ATR * a and abs(p1 - p3) <= 1.6 * tol:
            neck = max(max(x["high"] for x in c[i1:i2 + 1]), max(x["high"] for x in c[i2:i3 + 1]))
            if last_close > neck and min(x["low"] for x in c[i3:]) >= p2:
                return "BOTTOM"
    return None


def _ladder(c5):
    tfs = {name: resample(c5, k) for name, k in TF_BLOCK.items()}
    flips = {name: tf_flip(tfs[name]) for name in tfs}
    states = [flips.get(t) for t in LADDER_TFS]
    side = None
    if states and all(s == "DOWN" for s in states):
        side = "DOWN"
    elif states and all(s == "UP" for s in states):
        side = "UP"
    return side, flips, tfs


def analyze(c5):
    """c5: closed 5-minute candles, oldest first, dicts with open/high/low/close (about 900 for the 1 hour view).

    ladder        : DOWN / UP when every timeframe in LADDER_TFS (default 15 and 30 minute) points that way right now.
    ladder_fresh  : same, but only when it was NOT already that way FRESH_BARS 5-minute bars ago, i.e. a real turn,
                    not a long-running trend. The 5-minute chart is left out on purpose: it always agrees with the
                    5-minute signal itself, so it can never contradict it.
    pattern       : TOP / BOTTOM when double top/bottom or head and shoulders is confirmed on the 15 minute and/or 1 hour."""
    ladder, flips, tfs = _ladder(c5)
    fresh = None
    if ladder:
        prev, _, _ = _ladder(c5[:-FRESH_BARS]) if len(c5) > FRESH_BARS + 200 else (None, None, None)
        if prev != ladder:
            fresh = ladder
    pats = {name: pattern_on(tfs[name]) for name in ("m15", "h1")}
    pattern = None
    vals = [v for v in pats.values() if v]
    if vals and all(v == vals[0] for v in vals):
        pattern = vals[0]
    return {"ladder": ladder, "ladder_fresh": fresh, "pattern": pattern,
            "detail": {"flips": flips, "patterns": pats}}
