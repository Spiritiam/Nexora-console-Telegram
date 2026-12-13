"""13 Dec 2026 (Henry): buy entries for the Deriv Aggressive Scalper and Account Flip, ported one-to-one from the 37-day pattern test.
Three patterns on 30-minute candles, looked at on the LAST closed candle only: Bullish Engulfing, Falling Wedge (breakout up), Bullish Flag (breakout up).
Pure Python (no numpy). Input: lists of open / high / low / close of closed candles, oldest first, at least 31 of them."""


def _fit(xs, ys):
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    vx = sum((x - mx) ** 2 for x in xs)
    if vx == 0:
        return 0.0, my
    s = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / vx
    return s, my - s * mx


def _pivots(h, l, k):
    n = len(h)
    ph, pl = [], []
    for i in range(k, n - k):
        if h[i] == max(h[i - k:i + k + 1]) and h[i] > max(h[i - k:i]):
            ph.append(i)
        if l[i] == min(l[i - k:i + k + 1]) and l[i] < min(l[i - k:i]):
            pl.append(i)
    return ph, pl


def bullish_engulfing(o, h, l, c, i):
    if i < 3:
        return False
    if not (c[i] < c[i - 3] and c[i - 1] < c[i - 3]):
        return False
    po, pc = o[i - 1], c[i - 1]
    return (pc < po) and (c[i] > o[i]) and (c[i] >= po) and (o[i] <= pc) and (abs(c[i] - o[i]) > abs(pc - po))


def falling_wedge(o, h, l, c, i):
    a = max(0, i - 45)
    ph, pl = _pivots(h[a:i + 1], l[a:i + 1], 2)
    ph = [p for p in ph if p <= i - a - 2]
    pl = [p for p in pl if p <= i - a - 2]
    if len(ph) < 3 or len(pl) < 3:
        return False
    xh = [p + a for p in ph[-4:]]
    xl = [p + a for p in pl[-4:]]
    su, bu = _fit(xh, [h[x] for x in xh])
    sl, bl = _fit(xl, [l[x] for x in xl])
    up_i = su * i + bu
    up_p = su * (i - 1) + bu
    width0 = (su * xh[0] + bu) - (sl * xh[0] + bl)
    width1 = up_i - (sl * i + bl)
    return bool(su < 0 and sl < 0 and abs(su) > abs(sl) * 1.15 and width1 < width0 * 0.75 and width1 > 0
                and c[i] > up_i and c[i - 1] <= up_p and xh[0] >= i - 45)


def bullish_flag(o, h, l, c, i):
    n = len(c)
    avg = sum(h[k] - l[k] for k in range(max(0, i - 19), i + 1)) / 20.0
    for w in range(5, 13):
        s = i - w - 1
        if s < 10:
            break
        xs = list(range(s + 1, i))
        hh = h[s + 1:i]
        ll = l[s + 1:i]
        pole = h[s] - min(l[max(0, s - 8):s + 1])
        if pole < 3 * avg:
            continue
        su, bu = _fit(xs, hh)
        sl, bl = _fit(xs, ll)
        up_res = max(hh[k] - (su * xs[k] + bu) for k in range(len(xs)))
        upper = su * i + bu + up_res
        upper_prev = su * (i - 1) + bu + up_res
        depth = max(hh) - min(ll)
        if depth > 0.5 * pole or min(ll) < h[s] - 0.6 * pole:
            continue
        if not (c[i] > upper and c[i - 1] <= upper_prev):
            continue
        ratio = (sl / su) if abs(su) > 1e-12 else 0
        if su < 0 and sl < 0 and 0.5 <= ratio <= 2.0:
            return True
        if su < 0 and sl > 0:
            break      # a pennant: the test stopped here, so does this
    return False


def pattern_buy(o, h, l, c):
    """Name of the pattern that just completed on the last candle, or None."""
    i = len(c) - 1
    if i < 30:
        return None
    if bullish_engulfing(o, h, l, c, i):
        return "Bullish Engulfing"
    if falling_wedge(o, h, l, c, i):
        return "Falling Wedge"
    if bullish_flag(o, h, l, c, i):
        return "Bullish Flag"
    return None
