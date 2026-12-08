"""
Read-only study (Dec 8): the manipulation-candle entry on 5 / 15 / 30 minutes (and the live 4-hour / 30-minute setups for comparison)
on Gold, Bitcoin, US Oil and GBPJPY. Never places a trade. Started by the bot only while M4TF_STUDY=1 is set.

Entry = close of a manipulation candle (SELL: high above the previous high, close back under it and under the open;
BUY: mirror image). Exit = the Aggressive Scalper's own: stop (gold/oil/BTC 25 pips, GBPJPY 15), once price is one
stop in profit the stop goes to break-even then trails half a stop behind. Walked on 1-minute candles, stop checked
first, closed at market after 24h, 0.1 of a stop charged per trade for spread. One trade at a time per market.
Result goes to the admin on Telegram as a plain table.
"""
import os
import sys
import time

import numpy as np
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import burst_all as ba  # noqa: E402

DAYS = int(os.getenv("M4TF_DAYS", "90"))
# symbol -> (name, stop distance in price, dollars per pip on 0.01 lot, pip in price)
STOP_PIPS = float(os.getenv("M4TF_STOP_PIPS", "50"))
MK = {"XAUUSDm": ("Gold", STOP_PIPS * 0.1, 0.10, 0.1),
      "BTCUSDm": ("Bitcoin", STOP_PIPS * 9.918, 0.10, 9.918),
      "USOILm": ("US Oil", STOP_PIPS * 0.01, 0.10, 0.01)}
COST = 0.10
HORIZON_MIN = 1440


def log(m):
    print(f"[M4TF] {m}", flush=True)


def agg(t, o, h, l, c, secs):
    """1-minute arrays -> candles of `secs` seconds aligned to UTC. Returns open time, o, h, l, c, close time."""
    b = (t // secs) * secs
    idx = np.flatnonzero(np.diff(b)) + 1
    st = np.concatenate(([0], idx))
    en = np.concatenate((idx, [len(t)]))
    # drop the last (maybe unfinished) bucket
    st, en = st[:-1], en[:-1]
    return (b[st], o[st], np.maximum.reduceat(h, st)[: len(st)], np.minimum.reduceat(l, st)[: len(st)], c[en - 1], b[st] + secs)


def trade(t1, o1, h1, l1, c1, i_end, d, entry, stop_d):
    """Walk 1-minute candles from index i_end. Returns (result in stops after cost, exit index)."""
    stop = entry - d * stop_d
    best = entry
    n = len(c1)
    end = min(i_end + HORIZON_MIN, n)
    j = i_end
    while j < end:
        if d > 0:
            if o1[j] <= stop:
                return (o1[j] - entry) / stop_d - COST, j
            if l1[j] <= stop:
                return (stop - entry) / stop_d - COST, j
            best = max(best, h1[j])
        else:
            if o1[j] >= stop:
                return (entry - o1[j]) / stop_d - COST, j
            if h1[j] >= stop:
                return (entry - stop) / stop_d - COST, j
            best = min(best, l1[j])
        if (best - entry) * d >= stop_d:
            tr = best - d * 0.5 * stop_d
            stop = max(stop, max(entry, tr)) if d > 0 else min(stop, min(entry, tr))
        j += 1
    return (c1[min(j, n) - 1] - entry) * d / stop_d - COST, j


def run(arr, secs, stop_d, hours=None):
    t1, o1, h1, l1, c1 = arr
    ct, co, ch, cl, cc, ce = agg(t1, o1, h1, l1, c1, secs)
    res = []
    busy_until = 0
    for k in range(1, len(ct)):
        if ce[k] <= busy_until or ct[k] - ct[k - 1] != secs:
            continue
        if hours is not None and (int(ct[k]) // 3600) % 24 not in hours:
            continue
        pH, pL = ch[k - 1], cl[k - 1]
        d = -1 if (ch[k] > pH and cc[k] < pH and cc[k] < co[k]) else (1 if (cl[k] < pL and cc[k] > pL and cc[k] > co[k]) else 0)
        if not d:
            continue
        i_end = int(np.searchsorted(t1, ce[k]))
        if i_end >= len(t1) - 2:
            continue
        r, j = trade(t1, o1, h1, l1, c1, i_end, d, cc[k], stop_d)
        res.append(r)
        busy_until = t1[min(j, len(t1) - 1)]
    return res


SETUPS = [("5 min, all day", 300, None), ("5 min, 08-20 UTC", 300, set(range(8, 20))),
          ("15 min, all day", 900, None), ("15 min, 08-20 UTC", 900, set(range(8, 20))),
          ("30 min, all day", 1800, None), ("30 min, 08-20 UTC", 1800, set(range(8, 20))),
          ("4 hour, all day (live: Bitcoin)", 14400, None), ("4 hour, 08/12/16 only (live: Oil)", 14400, {8, 12, 16})]


def main():
    try:
        os.nice(10)
    except Exception:
        pass
    out = {}
    for sym, (name, stop_d, usd_pip, pip) in MK.items():
        try:
            rows = ba.fetch(sym, DAYS)
        except Exception as e:
            log(f"{sym} failed: {type(e).__name__}: {e}")
            continue
        a = np.array(rows, dtype=float)
        if len(a) < 5000:
            log(f"{sym}: too little data ({len(a)})")
            continue
        arr = (a[:, 0].astype(np.int64), a[:, 1], a[:, 2], a[:, 3], a[:, 4])
        days = (arr[0][-1] - arr[0][0]) / 86400
        for lab, secs, hrs in SETUPS:
            r = np.array(run(arr, secs, stop_d, hrs))
            if len(r) == 0:
                out[(name, lab)] = (0, 0, 0, 0, 0, days)
                continue
            dollars = r * (stop_d / pip) * usd_pip      # result in stops -> pips -> dollars on 0.01 lot
            out[(name, lab)] = (len(r), int((r > 0).sum()), int((r <= 0).sum()), float(dollars.sum()), float(dollars.mean()), days)
        log(f"{name}: done")
    lines = [f"Manipulation candle test, last ~{DAYS} days, {STOP_PIPS:.0f}-pip stop + Aggressive Scalper trailing, 0.01 lot", ""]
    for name in [v[0] for v in MK.values()]:
        rows = [(lab, out[(name, lab)]) for lab, _, _ in SETUPS if (name, lab) in out]
        if not rows:
            continue
        lines.append(name)
        for lab, (n, w, lo, tot, avg, days) in rows:
            if n == 0:
                lines.append(f"  {name} | {lab}: no trades")
            else:
                lines.append(f"  {name} | {lab}: {n} trades ({n / days:.1f}/day), won {w / n * 100:.0f}%, lost {lo / n * 100:.0f}%, total {tot:+.0f}$ ({avg:+.2f}$ a trade)")
        lines.append("")
    msg = "\n".join(lines)
    log("RESULT\n" + msg)
    try:
        tok, uid = os.getenv("TELEGRAM_TOKEN"), os.getenv("ADMIN_USER_ID")
        for i in range(0, len(msg), 3800):
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", json={"chat_id": int(uid), "text": msg[i:i + 3800]}, timeout=20)
    except Exception as e:
        log(f"telegram send failed: {type(e).__name__}")


if __name__ == "__main__":
    main()
