"""
Read-only study (Dec 8): what the Aggressive Scalper would have made trading the signals the bot POSTED (scheduled ones) on
Gold, Oil, Bitcoin and GBPJPY, with its own stop and trailing, versus the signals' own result. Never places a trade.
Started by the bot only while SIGSC_STUDY=1 is set. Entry = the posted entry price at the posted time; exit walked on 1-minute
Exness candles: stop (25 pips; GBPJPY 15), at one stop in profit the stop goes to break-even and trails half a stop behind,
closed at market after 24h, 2 pips charged per trade for spread, one trade at a time per market. Also run with a 50-pip stop.
"""
import os
import sys
from datetime import datetime, timezone, timedelta

import numpy as np
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import burst_all as ba  # noqa: E402
import m4_tf_study as m4  # noqa: E402

DAYS = int(os.getenv("SIGSC_DAYS", "90"))
# name -> (Exness symbol, signal_log pair_name, pip in price, dollars per pip on 0.01 lot, normal stop pips)
MK = {"Gold": ("XAUUSDm", "XAUUSD", 0.1, 0.10, 25), "Bitcoin": ("BTCUSDm", "BTCUSD", 9.918, 0.10, 25),
      "US Oil": ("USOILm", "USOIL", 0.01, 0.10, 25), "GBPJPY": ("GBPJPYm", "GBPJPY", 0.01, 0.065, 15)}
SPREAD_PIPS = 2.0


def log(m):
    print(f"[SIGSC] {m}", flush=True)


def signals(pair):
    since = (datetime.utcnow() - timedelta(days=DAYS)).isoformat()
    h = {"apikey": os.getenv("SUPABASE_KEY"), "Authorization": f"Bearer {os.getenv('SUPABASE_KEY')}"}
    r = requests.get(f"{os.getenv('SUPABASE_URL')}/rest/v1/signal_log?source=eq.scheduled&pair_name=eq.{pair}&posted_at=gte.{since}"
                     f"&select=id,direction,entry_price,stop_loss,take_profit,tp1,status,posted_at&order=posted_at.asc&limit=1000", headers=h, timeout=30)
    return r.json() if r.status_code == 200 else []


def main():
    try:
        os.nice(10)
    except Exception:
        pass
    lines = [f"Posted-signal test, last ~{DAYS} days, Aggressive Scalper stop/trailing on the signals the bot posted, 0.01 lot, 2 pips spread", ""]
    tot = {25: [0, 0, 0, 0.0], 50: [0, 0, 0, 0.0]}
    for name, (sym, pair, pip, usd, stop_pips) in MK.items():
        try:
            sigs = signals(pair)
            rows = ba.fetch(sym, DAYS)
        except Exception as e:
            log(f"{name} failed: {type(e).__name__}: {e}")
            continue
        a = np.array(rows, dtype=float)
        if len(a) < 5000 or not sigs:
            lines.append(f"{name}: not enough data ({len(sigs)} signals)")
            continue
        t1, o1, h1, l1, c1 = a[:, 0].astype(np.int64), a[:, 1], a[:, 2], a[:, 3], a[:, 4]
        tp_hit = sum(1 for s in sigs if s["status"] == "TP_HIT")
        sl_hit = sum(1 for s in sigs if s["status"] == "SL_HIT")
        lines.append(f"{name}: {len(sigs)} posted signals. The signals' own result: {tp_hit} reached the target, {sl_hit} hit the stop"
                     f" ({tp_hit / max(1, tp_hit + sl_hit) * 100:.0f}% reached the target)")
        for label, sp in (("scalper stop " + str(stop_pips) + " pips", stop_pips), ("scalper stop 50 pips", 50)):
            stop_d = sp * pip
            res = []
            busy = 0
            for s in sigs:
                try:
                    ts = int(datetime.fromisoformat(str(s["posted_at"]).replace("Z", "")).replace(tzinfo=timezone.utc).timestamp())
                except Exception:
                    continue
                if ts < busy or s["direction"] not in ("BUY", "SELL"):
                    continue
                d = 1 if s["direction"] == "BUY" else -1
                i0 = int(np.searchsorted(t1, ts))
                if i0 >= len(t1) - 2:
                    continue
                r, j = m4.trade(t1, o1, h1, l1, c1, i0, d, float(s["entry_price"]), stop_d)
                res.append(r + m4.COST - SPREAD_PIPS * pip / stop_d)   # swap the study's 0.1-stop cost for a fixed 2-pip spread
                busy = t1[min(j, len(t1) - 1)]
            if not res:
                lines.append(f"  {label}: no trades")
                continue
            r = np.array(res)
            dollars = r * sp * usd
            n, w = len(r), int((r > 0).sum())
            lines.append(f"  {label}: {n} trades, won {w / n * 100:.0f}%, lost {(n - w) / n * 100:.0f}%, total {dollars.sum():+.0f}$ ({dollars.mean():+.2f}$ a trade)")
            if sp in tot and (sp == 50 or sp == stop_pips):
                k = 50 if sp == 50 else 25
                tot[k][0] += n; tot[k][1] += w; tot[k][2] += n - w; tot[k][3] += float(dollars.sum())
        lines.append("")
        log(f"{name}: done")
    for k, lab in ((25, "normal stops (gold/oil/Bitcoin 25 pips, GBPJPY 15)"), (50, "50-pip stops")):
        n, w, lo, d = tot[k]
        if n and not (k == 25 and False):
            lines.append(f"All four together, {lab}: {n} trades, won {w / n * 100:.0f}%, lost {lo / n * 100:.0f}%, total {d:+.0f}$")
    msg = "\n".join(lines)
    log("RESULT")
    for ln in msg.split("\n"):
        log(ln)
    try:
        tok, uid = os.getenv("TELEGRAM_TOKEN"), os.getenv("ADMIN_USER_ID")
        for i in range(0, len(msg), 3800):
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", json={"chat_id": int(uid), "text": msg[i:i + 3800]}, timeout=20)
    except Exception as e:
        log(f"telegram send failed: {type(e).__name__}")


if __name__ == "__main__":
    main()
