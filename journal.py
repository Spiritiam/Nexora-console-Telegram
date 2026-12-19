"""Trading Journal: monthly profit calendar, monthly goal, and the once-a-day recap.

Self-contained on purpose: this only READS finished-trade results (acct_trade_results for the Forex
side, auto_copy_trades for Deriv) and never touches the trading engines.

Rules:
  * At most ONE journal message per user per day (the daily recap). First win and the calm
    after-loss note are lines inside that single recap, never separate messages.
  * No trade closed that day = no message.
  * All wording that may change lives in TEXTS below (or the JOURNAL_* env vars).
"""
import asyncio
import html as _html
import os
import time
from datetime import datetime, timedelta, timezone

import requests
from aiohttp import web

ENABLED = os.getenv("JOURNAL_ENABLED", "1") != "0"
RECAP_ENABLED = os.getenv("JOURNAL_RECAP_ENABLED", "1") != "0"
RECAP_HOUR = int(os.getenv("JOURNAL_RECAP_HOUR", "20"))          # user's local hour the recap goes out
DEFAULT_OFFSET_MIN = int(os.getenv("JOURNAL_DEFAULT_OFFSET_MIN", "60"))   # Lagos, when a user has no saved timezone
SITE_URL = os.getenv("CONTEST_SITE_URL", "https://nexora-console-telegram-production.up.railway.app")
# Short links shown to people (forward to SITE_URL pages); set to "" to use the long address
SHORT_URL = os.getenv("JOURNAL_SHORT_URL", "https://spiritfxtradingacademy.com").rstrip("/")
APP_USER_MIN = 9000000000000

_d = {}


def init(sb_headers, supabase_url, broker_fn=None):
    _d.update(sb_headers=sb_headers, url=supabase_url, broker=broker_fn)


# Wording (plain, no strategy details, no promises of profit)
TEXTS = {
    "level_new": "Getting started",
    "level_mid": "Growing trader",
    "level_pro": "Experienced trader",
    "first_win": "Your first winning trade. Well done, this is a real step.",
    "calm_new": "A losing day happens to every trader, even the best ones. It does not mean something is wrong. Nobody wins every trade, and one day is a very small part of the picture.",
    "calm_mid": "A red day is part of trading. Look at the whole month, not one day. Keep your trade size steady and stay calm.",
    "calm_pro": "Red days come with the job. Your month is what counts, not one day.",
    "explain_new": "How to read this: a green day means you ended the day in profit, a red day means a small loss. Both are normal.",
    "push_title": "Your trading day",
}


# --------------------------------------------------------------------------------------------
def _rest(method, path, **kw):
    return requests.request(method, f"{_d['url']}/rest/v1/{path}",
                            headers={**_d["sb_headers"](), **kw.pop("headers", {})}, timeout=15, **kw)


def _get(path):
    r = _rest("GET", path)
    if r.status_code != 200:
        raise RuntimeError(f"db {r.status_code}: {r.text[:200]}")
    return r.json()


def _num(v, default=0.0):
    try:
        if isinstance(v, dict):          # Exness sends money as {"amount": "12.5", "currency": "USD"}
            v = v.get("amount")
        return float(v)
    except (TypeError, ValueError):
        return default


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(ts):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None


def offset_minutes(user_id):
    try:
        rows = _get(f"user_timezones?user_id=eq.{user_id}&select=utc_offset_minutes&limit=1")
        if rows and rows[0].get("utc_offset_minutes") is not None:
            return int(rows[0]["utc_offset_minutes"])
    except Exception:
        pass
    return DEFAULT_OFFSET_MIN


PLATFORMS = (("exness", "Exness"), ("deriv", "Deriv"), ("pxt", "PrimeXBT"))
_cache = {}


def _cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    if len(_cache) > 3000:
        _cache.clear()
    _cache[key] = (time.time(), val)
    return val


def _deriv_trades_sync(user_id, start_utc, end_utc):
    """Deriv: finished trades with their profit (auto_copy_trades is the one place Deriv results live)."""
    rng = f"closed_at=gte.{_iso(start_utc)}&closed_at=lt.{_iso(end_utc)}"
    rows = _get(f"auto_copy_trades?user_id=eq.{user_id}&status=eq.CLOSED&profit=not.is.null&{rng}"
                f"&select=symbol,profit,closed_at&order=closed_at.asc&limit=1000")
    out = []
    for r in rows:
        t = _parse(r.get("closed_at"))
        if t:
            out.append((t, _num(r.get("profit")), str(r.get("symbol") or "")[:14]))
    return out


_trade_sample_logged = [False]
_deal_keys_logged = False  # logs one sample deal per restart


def _deal_time(x):
    for k in ("event_time", "time", "close_time", "executed_at", "created_at", "time_msc", "timestamp"):
        v = x.get(k)
        if v in (None, ""):
            continue
        try:
            f = float(v)
            if f > 1e12:
                f /= 1000.0
            return datetime.fromtimestamp(f, tz=timezone.utc)
        except (TypeError, ValueError):
            t = _parse(v)
            if t:
                return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    return None


def _exness_account_trades_sync(ref, start_utc, end_utc, deposits_out=None, covered_out=None):
    """One Exness account: each position that CLOSED in the window, its total result (profit + commission + swap)."""
    global _deal_keys_logged
    from urllib.parse import urlencode
    b = _d["broker"](ref)
    if b is None:
        raise RuntimeError("Exness connection not found")
    end_q = min(end_utc, datetime.now(timezone.utc) + timedelta(minutes=1))
    # Exness answers at most 200 deals per request, so a month is read in 7-day pieces and joined (no double counting).
    seen, items = set(), []
    chunks = []
    cs = start_utc
    while cs < end_q:
        ce = min(cs + timedelta(days=7), end_q)
        chunks.append((cs, ce))
        cs = ce
    first_chunk = True
    for cs, ce in (reversed(chunks) if covered_out is not None else chunks):   # board: newest first, stop at Exness's history limit
        q = urlencode({"from": _iso(cs), "to": _iso(ce), "limit": 200})
        code, d = b._call("GET", f"/v1/history/accounts/{b.account_id}/deals?{q}")
        if covered_out is not None and code == 400 and "INVALID_TIME_RANGE" in str(d) and not first_chunk:
            break
        if code != 200 or not isinstance(d, dict):
            print(f"[JOURNAL] deals HTTP {code} for {ref} {_iso(cs)}..{_iso(ce)}: {str(d)[:200]}")
            raise RuntimeError(f"deals HTTP {code}")
        part = d.get("items") or d.get("deals") or []
        if len(part) >= 200:
            print(f"[JOURNAL] warning: 200 deals in one week for {ref}, some may be cut")
        for x in part:
            if isinstance(x.get("deal"), dict):
                x = {**x["deal"], "event_time": x.get("event_time"), **{k2: v2 for k2, v2 in x.items() if k2 != "deal"}}
            k = str(x.get("id") or x.get("deal_id") or x.get("ticket") or x.get("deal") or id(x))
            if k in seen:
                continue
            seen.add(k)
            items.append(x)
            if deposits_out is not None and str(x.get("type")).lower() == "balance":
                deposits_out.append((_deal_time(x), _money_usd(x.get("profit"))))
        first_chunk = False
        if covered_out is not None:
            covered_out.append(cs)
    tr = next((x for x in items if str(x.get("type")).lower() != "balance"), None)
    if tr is not None and not _trade_sample_logged[0]:
        _trade_sample_logged[0] = True
        print(f"[JOURNAL] Exness trade deal sample: {str(tr)[:500]}")
    if items and not _deal_keys_logged:
        _deal_keys_logged = True
        print(f"[JOURNAL] Exness deal fields: {sorted(items[0].keys())} sample={str(items[0])[:400]}")
    pos = {}
    for x in items:
        pid = str(x.get("position_id") or "").strip()
        if not pid or pid in ("0", "None"):
            continue          # deposits, withdrawals and balance entries are never trading results
        p = pos.setdefault(pid, {"pnl": 0.0, "close": None, "sym": ""})
        p["pnl"] += _money_usd(x.get("profit")) + _money_usd(x.get("commission")) + _money_usd(x.get("swap"))
        p["sym"] = str(x.get("symbol") or x.get("instrument") or p["sym"])[:14]
        if str(x.get("type")).lower() == "close":
            p["close"] = _deal_time(x) or p["close"]
    return [(v["close"], round(v["pnl"], 2), v["sym"]) for v in pos.values()
            if v["close"] and start_utc <= v["close"] < end_utc]


def _exness_trades_sync(user_id, start_utc, end_utc, ttl):
    rows = _get(f"exness_api_accounts?user_id=eq.{user_id}&select=account_number&limit=5")
    out = []
    for r in rows:
        ref = "exness:" + str(r["account_number"])
        key = ("ex", ref, start_utc.strftime("%Y%m%d"), end_utc.strftime("%Y%m%d"))
        out += _cached(key, ttl, lambda ref=ref: _exness_account_trades_sync(ref, start_utc, end_utc))
    return out


def connected_platforms_sync(user_id):
    """Which of Exness / Deriv / PrimeXBT this user has connected (only those get a tab)."""
    have = []
    for key, tbl in (("exness", "exness_api_accounts"), ("deriv", "deriv_accounts"), ("pxt", "pxt_api_accounts")):
        try:
            if _get(f"{tbl}?user_id=eq.{user_id}&select=user_id&limit=1"):
                have.append(key)
        except Exception:
            pass
    if "deriv" not in have:
        try:
            if _get(f"auto_copy_trades?user_id=eq.{user_id}&select=id&limit=1"):
                have.append("deriv")
        except Exception:
            pass
    return [k for k, _ in PLATFORMS if k in have]


def _balance_sync(user_id, key):
    """Live balance for Exness or PrimeXBT (sum of the user's accounts), or None when it cannot be read."""
    try:
        if key == "exness":
            refs = ["exness:" + str(r["account_number"]) for r in _get(f"exness_api_accounts?user_id=eq.{user_id}&select=account_number&limit=5")]
        elif key == "pxt":
            refs = ["pxt:" + str(r["account_id"]) for r in _get(f"pxt_api_accounts?user_id=eq.{user_id}&select=account_id&limit=5")]
        else:
            return None
        total, got = 0.0, False
        for ref in refs:
            def one(ref=ref):
                b = _d["broker"](ref)
                v = (account_usd_info(b) or {}).get("balance") if b else None
                return v
            v = _cached(f"bal:{ref}", 60, one)
            if v is not None:
                total += float(v)
                got = True
        return round(total, 2) if got else None
    except Exception as e:
        print(f"[JOURNAL] balance {key} error for {user_id}: {type(e).__name__}: {str(e)[:100]}")
        return None


PXT_TRACK_NOTE = "PrimeXBT results are recorded here as your trades close, starting 9 Dec 2026, so they can differ slightly from PrimeXBT's own history."


def _pxt_trades_sync(user_id, start_utc, end_utc):
    """PrimeXBT's own finished orders (real realised result) first; our watcher records are the backup."""
    try:
        ac = _get(f"pxt_api_accounts?user_id=eq.{user_id}&select=account_id&limit=1")
        b = _d["broker"]("pxt:" + str(ac[0]["account_id"])) if ac else None
        if b is not None:
            oh = b.order_history(from_ms=int(start_utc.timestamp() * 1000), to_ms=int(end_utc.timestamp() * 1000), max_rows=8000)
            res = []
            for o in oh:
                if o.get("rpl") is None or not o.get("executedAt"):
                    continue
                t = datetime.fromtimestamp(int(o["executedAt"]) / 1000, timezone.utc)
                if start_utc <= t < end_utc:
                    res.append((t, round(_num(o.get("rpl")), 2), str(o.get("symbol") or "")[:14]))
            if res:
                res.sort(key=lambda x: x[0])
                return res
    except Exception as e:
        print(f"[JOURNAL] pxt orders not read for {user_id}, watcher used: {type(e).__name__}: {str(e)[:80]}")
    rows = _get(f"pxt_closed_trades?user_id=eq.{user_id}&closed_at=gte.{_iso(start_utc)}&closed_at=lt.{_iso(end_utc)}"
                f"&select=symbol,pnl,closed_at&order=closed_at.asc&limit=1000")
    out = []
    for r in rows:
        t = _parse(r.get("closed_at"))
        if t:
            out.append((t if t.tzinfo else t.replace(tzinfo=timezone.utc), round(_num(r.get("pnl")), 2), str(r.get("symbol") or "")[:14]))
    return out


def pxt_fills_sync(days=3, compare=False):
    """Read-only toward PrimeXBT: pulls each account's executed fills (report/fills) into pxt_fills, so results come from
    PrimeXBT's own numbers (realised P&L and fees) instead of only our own watcher. The watcher stays as the backup.
    Returns a short text per account when compare=True."""
    lines = []
    try:
        rows = _get("pxt_api_accounts?select=user_id,account_id&limit=500")
    except Exception as e:
        print(f"[JOURNAL] pxt fills: accounts read error {type(e).__name__}: {str(e)[:100]}")
        return lines
    now = datetime.now(timezone.utc)
    frm = int((now - timedelta(days=days)).timestamp() * 1000)
    for r in rows:
        acct = str(r.get("account_id"))
        try:
            b = _d["broker"]("pxt:" + acct)
            if b is None:
                continue
            fl = b.fills(from_ms=frm, to_ms=int(now.timestamp() * 1000) + 60000)
            recs = []
            for f in fl:
                try:
                    recs.append({"user_id": str(r["user_id"]), "account_id": acct, "fill_id": str(f.get("id")),
                                 "order_id": str(f.get("orderId")), "symbol": str(f.get("symbol") or "")[:20],
                                 "side": str(f.get("side") or ""), "qty": _num(f.get("qty")), "price": _num(f.get("price")),
                                 "fee": _num(f.get("fee")), "rpl": _num(f.get("rpl")),
                                 "filled_at": _iso(datetime.fromtimestamp(int(f.get("time")) / 1000, timezone.utc))})
                except Exception:
                    continue
            for i in range(0, len(recs), 200):
                _rest("POST", "pxt_fills?on_conflict=account_id,fill_id", json=recs[i:i + 200],
                      headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})
            if compare:
                try:                                       # PrimeXBT's finished orders carry the realised P&L (fills do not)
                    import json as _json2
                    oh = b.order_history(from_ms=frm, to_ms=int(now.timestamp() * 1000) + 60000)
                    withr = [o for o in oh if o.get("rpl") is not None]
                    lines.append(f"ORDERS {acct}: {len(oh)} orders, {len(withr)} with a result | result {round(sum(_num(o.get('rpl')) for o in withr), 2)}, fees {round(sum(_num(o.get('fee')) for o in oh), 2)}")
                    if withr:
                        lines.append(f"RAW ORDER {acct}: " + _json2.dumps(withr[0], separators=(",", ":"))[:600])
                    elif oh:
                        lines.append(f"RAW ORDER {acct}: " + _json2.dumps(oh[0], separators=(",", ":"))[:600])
                except Exception as e2:
                    lines.append(f"ORDERS {acct}: error {type(e2).__name__}: {str(e2)[:80]}")
                since = _iso(now - timedelta(days=days))
                w = _get(f"pxt_closed_trades?account_id=eq.{acct}&closed_at=gte.{since}&select=pnl&limit=1000")
                wsum = round(sum(_num(x.get("pnl")) for x in w), 2)
                rpl = round(sum(x["rpl"] for x in recs), 2)
                fee = round(sum(x["fee"] for x in recs), 2)
                closing = sum(1 for x in recs if abs(x["rpl"]) > 0)
                if fl:
                    import json as _json
                    lines.append(f"RAW {acct}: " + _json.dumps(fl[0], separators=(",", ":"))[:400])
                lines.append(f"{acct}: {len(recs)} fills, {closing} with a result | PrimeXBT result {rpl}, fees {fee} | our watcher {wsum} ({len(w)} trades)")
        except Exception as e:
            lines.append(f"{acct}: error {type(e).__name__}: {str(e)[:80]}")
            print(f"[JOURNAL] pxt fills error for {acct}: {type(e).__name__}: {str(e)[:100]}")
        time.sleep(0.3)
    return lines


def _led_post(row, merge=True):
    """One row into trade_ledger (our own full record of every trade: entry, stop, target, balances, result). Never raises."""
    try:
        row = {k: v for k, v in row.items() if v is not None}
        pref = "resolution=merge-duplicates,return=minimal" if merge else "resolution=ignore-duplicates,return=minimal"
        _rest("POST", "trade_ledger?on_conflict=account_id,position_id", json=row, headers={"Prefer": pref, "Content-Type": "application/json"})
    except Exception as e:
        print(f"[LEDGER] write error {type(e).__name__}: {str(e)[:80]}")


def _led_open_ids(broker):
    """{account_id: {position ids we logged as open}} or None if the read failed (then nothing is closed by guess this round)."""
    try:
        out = {}
        for x in _get(f"trade_ledger?broker=eq.{broker}&status=eq.OPEN&select=account_id,position_id&limit=5000"):
            out.setdefault(str(x["account_id"]), set()).add(str(x["position_id"]))
        return out
    except Exception as e:
        print(f"[LEDGER] open read error {type(e).__name__}: {str(e)[:80]}")
        return None


_raw_deal_logged = [False]
_raw_pxt_logged = [False]


_FX = {}


def _usd_rate(ccy):
    """How many units of this currency make 1 USD (USD = 1, US cents = 100). None if unknown. Cached for an hour."""
    c = str(ccy or "USD").upper()
    if c in ("", "USD", "USDT", "USDC"):
        return 1.0
    if c in ("USC", "USCENT"):
        return 100.0
    hit = _FX.get(c)
    if hit and time.time() - hit[1] < 3600:
        return hit[0]
    try:
        r = requests.get("https://open.er-api.com/v6/latest/USD", timeout=10)
        v = float((r.json().get("rates") or {}).get(c))
        if v > 0:
            _FX[c] = (v, time.time())
            return v
    except Exception:
        pass
    return hit[0] if hit else None



def _money_usd(v):
    """An Exness money field ({"amount": "12.5", "currency": "NGN"}) as US dollars. Plain numbers are taken as dollars."""
    if isinstance(v, dict):
        r = _usd_rate(v.get("currency"))
        a = _num(v, 0.0)
        return a / r if r else 0.0
    return _num(v, 0.0)


_acct_keys_logged = [False]
_ccy_cache = {"at": 0.0, "map": {}}


def _known_ccy(account_id):
    """Account currency learned from its deal history (trade_ledger.ccy). Refreshed every 10 minutes. '' = not known (then dollars)."""
    if time.time() - _ccy_cache["at"] > 600:
        try:
            m = {}
            for x in _get("trade_ledger?ccy=not.is.null&select=account_id,ccy&limit=3000"):
                m[str(x["account_id"])] = str(x["ccy"]).upper()
            _ccy_cache.update(at=time.time(), map=m)
        except Exception:
            _ccy_cache["at"] = time.time() - 540
    return _ccy_cache["map"].get(account_id, "")


def account_usd_info(b):
    """Balance and equity of an Exness account in US dollars (some accounts are kept in naira etc.), plus the account currency.
    Read-only; falls back to the broker's own numbers when the currency is not given."""
    snap = b.snapshot() or {}
    st = snap.get("account_state") or (snap if snap.get("balance") is not None else {})   # Exness nests it, PrimeXBT answers it at the top level (PrimeXBT is always dollars)
    if not _acct_keys_logged[0]:
        _acct_keys_logged[0] = True
        print(f"[LEDGER] account_state keys: {sorted(st.keys())}", flush=True)
    ccy = ""
    for k in ("currency", "account_currency", "ccy"):
        if st.get(k):
            ccy = str(st[k]).upper()
            break
    if not ccy and isinstance(st.get("balance"), dict):
        ccy = str(st["balance"].get("currency") or "").upper()
    if not ccy:
        ccy = _known_ccy(str(getattr(b, "account_id", "")))     # learned from the account's own deals
    rate = _usd_rate(ccy) if ccy else 1.0
    def f(k):
        try:
            return _num(st.get(k), None) / (rate or 1.0)
        except Exception:
            return None
    return {"balance": f("balance"), "equity": f("equity"), "ccy": ccy or None, "ok": bool(rate)}


_det_err_logged = [0.0]


def _exness_position_detail(b, position_id, closed_at=None):
    """From Exness deal history (one position): final result incl. commission and swap, plus entry details when the deals carry them."""
    now = datetime.now(timezone.utc)
    from urllib.parse import urlencode
    ca = closed_at or now
    frm = max(ca - timedelta(hours=12), now - timedelta(days=6))    # Exness only answers inside a short recent window and 200 deals a page: look right around the close
    q = urlencode({"from": frm.strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "to": min(now, ca + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"), "limit": 200})
    code, d = b._call("GET", f"/v1/history/accounts/{b.account_id}/deals?{q}")
    if code != 200:
        if time.time() - _det_err_logged[0] > 120:
            _det_err_logged[0] = time.time()
            print(f"[LEDGER] Exness deals answer {code}: {str(d)[:160]}", flush=True)
        return None
    _flat = []
    for x in (d.get("items") or d.get("deals") or []):             # Exness wraps each deal: {"event_time":..., "deal": {...}}
        if isinstance(x.get("deal"), dict):
            x = {**x["deal"], "event_time": x.get("event_time")}
        _flat.append(x)
    deals = [x for x in _flat if str(x.get("position_id")) == str(position_id)]
    if not any(str(x.get("type")).lower() == "close" for x in deals):
        if time.time() - _det_err_logged[0] > 60:
            _det_err_logged[0] = time.time()
            _all = [x for x in _flat if str(x.get("type")).lower() != "balance"]
            import json as _j3
            print(f"[LEDGER] Exness deals 200 but no close deal for position {position_id}: {len(_all)} deals back, sample "
                  + _j3.dumps(_all[0], separators=(",", ":"))[:400] if _all else f"[LEDGER] Exness deals 200 but empty: {str(d)[:200]}", flush=True)
        return None
    if not _raw_deal_logged[0] and deals:
        _raw_deal_logged[0] = True
        import json as _j
        print("[LEDGER] RAW deal " + _j.dumps(deals[0], separators=(",", ":"))[:500], flush=True)
    total = sum(_num(x.get(k), 0.0) for x in deals for k in ("profit", "commission", "swap"))
    ccy = ""
    for x in deals:                                              # Exness reports money in the ACCOUNT's currency (some accounts are NGN etc.): turn it into USD
        for k in ("profit", "commission", "swap"):
            if isinstance(x.get(k), dict) and x[k].get("currency"):
                ccy = str(x[k]["currency"]).upper()
    rate = _usd_rate(ccy)
    if rate is None:
        return None                                              # cannot turn it into dollars safely: keep the last seen result
    out = {"pnl": round(total / rate, 2), "ccy": ccy or "USD"}
    op = [x for x in deals if str(x.get("type")).lower() in ("open", "in")]
    if op:
        o = op[0]
        for k_out, ks in (("direction", ("side", "direction", "order_type", "action")), ("entry_price", ("price", "open_price")),
                          ("volume", ("volume", "lots", "quantity"))):
            for k in ks:
                v = o.get(k)
                if v is not None:
                    if k_out == "direction":
                        v = "BUY" if "BUY" in str(v).upper() else ("SELL" if "SELL" in str(v).upper() else None)
                    else:
                        v = _num(v, None)
                    if v is not None:
                        out[k_out] = v
                        break
        _t = _parse(o.get("create_time") or o.get("time") or o.get("event_time") or o.get("execution_time"))
        if _t:
            out["opened_at"] = _iso(_t)
    return out


_BAD_KEY_ACCTS = {}   # account_id -> time until which exact-profit lookups are skipped (broker says the API key is invalid)


def ledger_exact_sync(max_rows=5):
    """Every ~2 min: swaps the last seen result of recently closed trades for the broker's exact final one (result + commission + swap),
    and fills entry details the watcher missed. Exness may refuse (busy): the trade keeps its last seen result and is tried again later."""
    now = datetime.now(timezone.utc)
    try:
        rows = _get("trade_ledger?status=eq.CLOSED&pnl_exact=eq.false&exact_tries=lt.12&closed_at=gte." + _iso(now - timedelta(days=14))
                    + "&select=id,broker,user_id,account_id,position_id,symbol,closed_at,exact_tries&order=closed_at.desc&limit=80")
    except Exception as e:
        print(f"[LEDGER] exact read error {type(e).__name__}: {str(e)[:80]}")
        return
    done = ok = 0
    pxt_cache = {}
    _px = [x for x in rows if x.get("broker") == "pxt"][:3]          # PrimeXBT gets its own turns so Exness rows never crowd it out
    _ex = [x for x in rows if x.get("broker") != "pxt"][:max_rows]
    for x in _px + _ex:
        if done >= max_rows + 3:
            break
        tries = int(x.get("exact_tries") or 0)
        t = _parse(x.get("closed_at"))
        if t and (now - t).total_seconds() < min(tries, 10) * 240:
            continue
        if _BAD_KEY_ACCTS.get(str(x["account_id"]), 0) > time.time():
            continue                                                   # revoked key: skip this account for a while so it does not use up the round
        done += 1
        acct, pid, br = str(x["account_id"]), str(x["position_id"]), x["broker"]
        det = None
        try:
            if br == "exness":
                b = _d["broker"]("exness:" + acct)
                det = _exness_position_detail(b, pid, t) if b else None
            elif br == "pxt":
                if acct not in pxt_cache:
                    b = _d["broker"]("pxt:" + acct)
                    frm = int((now - timedelta(days=14)).timestamp() * 1000)
                    pxt_cache[acct] = b.order_history(from_ms=frm, to_ms=int(now.timestamp() * 1000) + 60000, max_rows=1500) if b else []
                tot, hit = 0.0, False
                if pxt_cache[acct] and not _raw_pxt_logged[0]:
                    _raw_pxt_logged[0] = True
                    import json as _j2
                    print("[LEDGER] RAW pxt order " + _j2.dumps(pxt_cache[acct][0], separators=(",", ":"))[:500], flush=True)
                for o in pxt_cache[acct]:
                    if str(o.get("positionId") or o.get("position_id") or o.get("posId")) == pid and o.get("rpl") is not None:
                        tot += _num(o.get("rpl"), 0.0) - abs(_num(o.get("fee"), 0.0))
                        hit = True
                det = {"pnl": round(tot, 2)} if hit else None
        except Exception as _ex:
            print(f"[LEDGER] exact lookup error {br} {acct}: {type(_ex).__name__}: {str(_ex)[:120]}", flush=True)
            if "AUTH_INVALID_API_KEY" in str(_ex) or "Invalid api_key" in str(_ex):
                _BAD_KEY_ACCTS[acct] = time.time() + 6 * 3600
            det = None
        if det is None:
            _rest("PATCH", f"trade_ledger?id=eq.{x['id']}", json={"exact_tries": tries + 1}, headers={"Prefer": "return=minimal", "Content-Type": "application/json"})
            time.sleep(0.4)
            continue
        ok += 1
        patch = dict(det)
        patch.update({"pnl_exact": True})
        _rest("PATCH", f"trade_ledger?id=eq.{x['id']}", json=patch, headers={"Prefer": "return=minimal", "Content-Type": "application/json"})
        legacy = "exness_closed_trades" if br == "exness" else "pxt_closed_trades"
        _rest("POST", f"{legacy}?on_conflict=account_id,position_id",
              json={"user_id": str(x["user_id"]), "account_id": acct, "position_id": pid, "symbol": x.get("symbol"),
                    "pnl": det["pnl"], "closed_at": x["closed_at"]},
              headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})
        _rest("PATCH", f"acct_trade_results?order_id=eq.{pid}&acct_ref=eq.{br}:{acct}", json={"profit": det["pnl"]},
              headers={"Prefer": "return=minimal", "Content-Type": "application/json"})
        time.sleep(0.4)
    if done:
        print(f"[LEDGER] exact results: tried {done}, filled {ok}", flush=True)


def balance_daily_sync(max_accts=4):
    """Once a day per active Forex account (Lagos day): saves the balance and equity, so account size is our own record too."""
    day = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%d")
    try:
        accts = _get("mt5_auto_trade_accounts?is_active=eq.true&select=user_id,metaapi_account_id&limit=1000")
        have = {str(x["account_id"]) for x in _get(f"account_balance_daily?day=eq.{day}&select=account_id&limit=3000")}
    except Exception as e:
        print(f"[LEDGER] balance read error {type(e).__name__}: {str(e)[:80]}")
        return
    n = 0
    for a in accts:
        ref = str(a.get("metaapi_account_id") or "")
        if not (ref.startswith("exness:") or ref.startswith("pxt:")):
            continue
        acct = ref.split(":", 1)[1]
        if acct in have:
            continue
        if n >= max_accts:
            break
        n += 1
        try:
            b = _d["broker"](ref)
            info = account_usd_info(b) if b else None
            if not info or info.get("balance") is None:
                continue
            _rest("POST", "account_balance_daily?on_conflict=account_id,day",
                  json={"account_id": acct, "day": day, "broker": ref.split(":", 1)[0], "user_id": str(a["user_id"]),
                        "balance": info.get("balance"), "equity": info.get("equity"), "ccy": info.get("ccy")},
                  headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})
        except Exception:
            pass
        time.sleep(0.4)


def pxt_record_sync():
    """Every minute: remember the user's open PrimeXBT positions; when one has gone, store it as a closed trade
    with its last seen result. Read-only toward PrimeXBT (one positions call per account)."""
    try:
        rows = _get("pxt_api_accounts?select=user_id,account_id&limit=500")
        led = _led_open_ids("pxt")
    except Exception as e:
        print(f"[JOURNAL] pxt record: accounts read error {type(e).__name__}: {str(e)[:100]}")
        return
    for r in rows:
        acct = str(r.get("account_id"))
        try:
            b = _d["broker"]("pxt:" + acct)
            if b is None:
                continue
            cur = {}
            for p in b._positions_raw():
                cur[str(p.get("id"))] = {"s": str(p.get("symbol") or "")[:14], "p": _num(p.get("upl")),
                                         "d": str(p.get("side") or "").upper(), "v": p.get("qty"), "e": p.get("openPrice"),
                                         "sl": p.get("stopLossPrice"), "tp": p.get("takeProfitPrice"), "t": p.get("openTime")}
            snap = _get(f"pxt_open_snapshot?account_id=eq.{acct}&select=positions")
            old = (snap[0].get("positions") or {}) if snap else None
            _lids = led.get(acct, set()) if led is not None else None
            _bo = None
            for pid in [x for x in cur if _lids is not None and x not in _lids]:     # ledger: every new trade at its entry
                v = cur[pid]
                try:
                    _ot = datetime.fromtimestamp(int(v["t"]) / 1000 if int(v["t"]) > 1e11 else int(v["t"]), timezone.utc) if v.get("t") else None
                except Exception:
                    _ot = None
                if _bo is None and _ot and (datetime.now(timezone.utc) - _ot) < timedelta(minutes=5):
                    try:
                        _bo = b.account_info().get("balance")
                    except Exception:
                        _bo = None
                _led_post({"broker": "pxt", "user_id": str(r["user_id"]), "account_id": acct, "position_id": pid, "symbol": v.get("s"),
                           "direction": v.get("d"), "volume": _num(v.get("v"), None), "entry_price": _num(v.get("e"), None),
                           "stop_loss": _num(v.get("sl"), None), "take_profit": _num(v.get("tp"), None), "status": "OPEN",
                           "opened_at": _iso(_ot) if _ot else None, "balance_open": (_bo if _ot and (datetime.now(timezone.utc) - _ot) < timedelta(minutes=5) else None)}, merge=False)
            _seen_gone = set()
            if old:
                gone = [(pid, v) for pid, v in old.items() if pid not in cur]
                for pid, v in gone:
                    _seen_gone.add(pid)
                    _led_post({"broker": "pxt", "user_id": str(r["user_id"]), "account_id": acct, "position_id": pid, "symbol": v.get("s"),
                               "status": "CLOSED", "closed_at": _iso(datetime.now(timezone.utc)), "pnl": round(_num(v.get("p")), 2),
                               "direction": v.get("d"), "volume": _num(v.get("v"), None), "entry_price": _num(v.get("e"), None)})
                    _rest("POST", "pxt_closed_trades?on_conflict=account_id,position_id",
                          json={"user_id": str(r["user_id"]), "account_id": acct, "position_id": pid,
                                "symbol": v.get("s"), "pnl": round(_num(v.get("p")), 2), "closed_at": _iso(datetime.now(timezone.utc))},
                          headers={"Prefer": "resolution=ignore-duplicates,return=minimal", "Content-Type": "application/json"})
                if gone:
                    print(f"[JOURNAL] pxt recorded {len(gone)} closed trade(s) for {r['user_id']}")
            for pid in [x for x in (_lids or set()) if x not in cur and x not in _seen_gone]:      # went while we were not looking
                _led_post({"broker": "pxt", "user_id": str(r["user_id"]), "account_id": acct, "position_id": pid,
                           "status": "CLOSED", "closed_at": _iso(datetime.now(timezone.utc))})
            _rest("POST", "pxt_open_snapshot?on_conflict=account_id",
                  json={"account_id": acct, "positions": cur, "updated_at": _iso(datetime.now(timezone.utc))},
                  headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})
        except Exception as e:
            print(f"[JOURNAL] pxt record error for {acct}: {type(e).__name__}: {str(e)[:100]}")


def exness_record_sync():
    """Every minute: remember each active Exness account's open positions; when one has gone, store it as a closed trade with its
    last seen result (exness_closed_trades). Read-only: it only asks Exness for open positions, never for history, so Exness's
    history limit does not apply. Does not touch the auto-trade code. A position is only recorded when the previous look was recent."""
    try:
        rows = _get("mt5_auto_trade_accounts?is_active=eq.true&metaapi_account_id=like.exness:*&select=user_id,metaapi_account_id,bot_choice&limit=1000")
    except Exception as e:
        print(f"[JOURNAL] exness record: accounts read error {type(e).__name__}: {str(e)[:100]}")
        return
    now = datetime.now(timezone.utc)
    led = _led_open_ids("exness")
    def _one(r):
        out = [0, 0, 0]          # looked at, busy, recorded
        ref = str(r.get("metaapi_account_id") or "")
        acct = ref.split(":", 1)[-1]
        try:
            b = _d["broker"](ref)
            if b is None:
                return out
            cur = {}
            for p in b.positions_metaapi():
                cur[str(p.get("id"))] = {"s": str(p.get("symbol") or "")[:14], "p": _num(p.get("profit")),
                                         "d": ("BUY" if "BUY" in str(p.get("type")).upper() else "SELL"), "v": p.get("volume"),
                                         "e": p.get("openPrice"), "sl": p.get("stopLoss"), "tp": p.get("takeProfit"), "t": p.get("time")}
            snap = _get(f"exness_open_snapshot?account_id=eq.{acct}&select=positions,updated_at")
            old = (snap[0].get("positions") or {}) if snap else {}
            fresh = False
            if snap:
                t0 = _parse(snap[0].get("updated_at"))
                fresh = bool(t0) and (now - t0) < timedelta(minutes=15)
            gone = [(pid, v) for pid, v in old.items() if pid not in cur] if fresh else []
            _lids = led.get(acct, set()) if led is not None else None
            _newp = [pid for pid in cur if _lids is not None and pid not in _lids]
            _missed = [pid for pid in (_lids or set()) if pid not in cur and pid not in {g[0] for g in gone}]
            _bal = None
            if _newp:                                           # ledger: log every new trade at its entry (direction, lot, entry, stop, target, balance)
                try:
                    _bo = account_usd_info(b).get("balance")
                except Exception:
                    _bo = None
                for pid in _newp:
                    v = cur[pid]
                    _ot = _parse(v.get("t")) if v.get("t") else None
                    _led_post({"broker": "exness", "user_id": str(r["user_id"]), "account_id": acct, "position_id": pid, "symbol": v.get("s"),
                               "direction": v.get("d"), "volume": v.get("v"), "entry_price": v.get("e"), "stop_loss": v.get("sl"),
                               "take_profit": v.get("tp"), "bot_choice": r.get("bot_choice"), "status": "OPEN",
                               "opened_at": _iso(_ot) if _ot else None,
                               "balance_open": (_bo if (_ot and (now - _ot) < timedelta(minutes=5)) else None)}, merge=False)
            if gone or _missed:
                try:
                    _bal = account_usd_info(b).get("balance")     # one extra look, only when a trade has just closed
                except Exception:
                    _bal = None
            for pid, v in gone:
                _row = {"user_id": str(r["user_id"]), "account_id": acct, "position_id": pid, "symbol": v.get("s"),
                        "pnl": round(_num(v.get("p")), 2), "closed_at": _iso(now)}
                try:                                            # the extra detail: direction, lot size, entry, stop, target, open time, balance after
                    _row.update({"direction": v.get("d"), "volume": v.get("v"), "entry_price": v.get("e"), "stop_loss": v.get("sl"),
                                 "take_profit": v.get("tp"), "balance_after": _bal})
                    _ot = _parse(v.get("t")) if v.get("t") else None
                    if _ot:
                        _row["opened_at"] = _iso(_ot)
                except Exception:
                    pass
                _rest("POST", "exness_closed_trades?on_conflict=account_id,position_id",
                      json=_row,
                      headers={"Prefer": "resolution=ignore-duplicates,return=minimal", "Content-Type": "application/json"})
            for pid, v in gone:                                 # ledger: closed (last seen result for now, the exact one is filled in by ledger_exact_sync)
                _led_post({"broker": "exness", "user_id": str(r["user_id"]), "account_id": acct, "position_id": pid, "symbol": v.get("s"),
                           "status": "CLOSED", "closed_at": _iso(now), "pnl": round(_num(v.get("p")), 2), "balance_after": _bal,
                           "direction": v.get("d"), "volume": v.get("v"), "entry_price": v.get("e"), "stop_loss": v.get("sl"),
                           "take_profit": v.get("tp"), "bot_choice": r.get("bot_choice")})
            for pid in _missed:                                 # went while we were not looking: closed now, result unknown until the exact one is read
                _led_post({"broker": "exness", "user_id": str(r["user_id"]), "account_id": acct, "position_id": pid,
                           "status": "CLOSED", "closed_at": _iso(now), "balance_after": _bal})
            out[2] += len(gone) + len(_missed)
            if cur or old or not snap:
                _rest("POST", "exness_open_snapshot?on_conflict=account_id",
                      json={"account_id": acct, "positions": cur, "updated_at": _iso(now)},
                      headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})
            else:
                _rest("PATCH", f"exness_open_snapshot?account_id=eq.{acct}", json={"updated_at": _iso(now)},
                      headers={"Prefer": "return=minimal", "Content-Type": "application/json"})
            out[0] += 1
        except Exception:
            out[1] += 1                      # Exness busy or refused: leave the last snapshot as it is, nothing is recorded wrongly
        return out

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as ex:       # 73 accounts one by one took longer than the minute, so a few run side by side
        res = list(ex.map(_one, rows))
    saw = sum(x[0] for x in res); bad = sum(x[1] for x in res); rec = sum(x[2] for x in res)
    if rec or bad > saw:
        print(f"[JOURNAL] exness watcher: looked at {saw} account(s), {bad} busy, recorded {rec} closed trade(s)")


def _platform_trades_sync(user_id, key, start_utc, end_utc, ttl=300):
    if key == "deriv":
        return _deriv_trades_sync(user_id, start_utc, end_utc)
    if key == "exness":
        return _exness_trades_sync(user_id, start_utc, end_utc, ttl)
    if key == "pxt":
        return _pxt_trades_sync(user_id, start_utc, end_utc)
    return []


def _lifetime_sync(user_id):
    """(total finished trades, total wins, first trade datetime) for the level badge."""
    n = w = 0
    first = None
    rows = _get(f"auto_copy_trades?user_id=eq.{user_id}&status=eq.CLOSED&profit=not.is.null&select=profit,closed_at&limit=1000")
    for r in rows:
        n += 1
        w += 1 if _num(r.get("profit")) > 0 else 0
        t = _parse(r.get("closed_at"))
        if t and (first is None or t < first):
            first = t
    rows = _get(f"acct_trade_results?user_id=eq.{user_id}&status=eq.CLOSED&profit=is.null&select=won,closed_at&limit=1000")
    for r in rows:
        n += 1
        w += 1 if r.get("won") else 0
        t = _parse(r.get("closed_at"))
        if t and (first is None or t < first):
            first = t
    return n, w, first


def level_key(total_trades, first_dt):
    days = (datetime.now(timezone.utc) - first_dt).days if first_dt else 0
    if total_trades < 15 or days < 14:
        return "new"
    if total_trades < 100:
        return "mid"
    return "pro"


def level_label(key):
    return TEXTS["level_" + key]


def display_name_sync(user_id):
    try:
        uid = str(user_id)
        if int(uid) >= APP_USER_MIN:
            ident = _get(f"app_deriv_identity?synthetic_id=eq.{uid}&select=user_key&limit=1")
            if ident:
                p = _get(f"sfx_profiles?user_key=eq.{requests.utils.quote(str(ident[0]['user_key']), safe='')}&select=display_name,username&limit=1")
                if p:
                    return (p[0].get("display_name") or p[0].get("username") or "").strip()[:30]
    except Exception:
        pass
    return ""


def _goal_row(user_id):
    rows = _get(f"journal_users?user_id=eq.{user_id}&select=*&limit=1")
    return rows[0] if rows else None


def _month_bounds(ym, off):
    y, m = int(ym[:4]), int(ym[5:7])
    start_local = datetime(y, m, 1)
    end_local = datetime(y + (m == 12), 1 if m == 12 else m + 1, 1)
    delta = timedelta(minutes=off)
    return start_local, end_local, (start_local - delta).replace(tzinfo=timezone.utc), (end_local - delta).replace(tzinfo=timezone.utc)


def _summarise(trades, off):
    days = {}
    for t, p, lab in trades:
        loc = t + timedelta(minutes=off)
        d = days.setdefault(loc.strftime("%Y-%m-%d"), {"d": loc.strftime("%Y-%m-%d"), "pnl": 0.0, "n": 0, "wins": 0, "trades": []})
        d["pnl"] += p
        d["n"] += 1
        d["wins"] += 1 if p > 0 else 0
        if len(d["trades"]) < 40:
            d["trades"].append({"t": loc.strftime("%H:%M"), "s": lab, "p": round(p, 2)})
    for d in days.values():
        d["pnl"] = round(d["pnl"], 2)
    dl = sorted(days.values(), key=lambda x: x["d"])
    return {"days": dl, "total": round(sum(d["pnl"] for d in dl), 2), "trades": sum(d["n"] for d in dl),
            "wins": sum(d["wins"] for d in dl)}


def month_sync(user_id, ym=None, name="", extra=None):
    off = offset_minutes(user_id)
    now_local = datetime.now(timezone.utc) + timedelta(minutes=off)
    ym = ym if (ym and len(ym) == 7 and ym[4] == "-") else now_local.strftime("%Y-%m")
    _s, _e, s_utc, e_utc = _month_bounds(ym, off)
    ttl = 300 if ym == now_local.strftime("%Y-%m") else 3600
    have = connected_platforms_sync(user_id)

    def _one(key, label):
        if key not in have:
            return {"key": key, "label": label, "connected": False, "supported": key != "pxt", "days": [], "total": 0, "trades": 0, "wins": 0}
        try:
            sm = _summarise(_platform_trades_sync(user_id, key, s_utc, e_utc, ttl), off)
            return {"key": key, "label": label, "connected": True, "supported": True, "balance": _balance_sync(user_id, key), **sm,
                    **({"note": PXT_TRACK_NOTE} if key == "pxt" else {})}
        except Exception as e:
            print(f"[JOURNAL] {key} history error for {user_id}: {type(e).__name__}: {str(e)[:120]}")
            return {"key": key, "label": label, "connected": True, "supported": True, "error": True, "days": [], "total": 0, "trades": 0, "wins": 0}
    # 19 Dec 2026: the platforms and the lifetime count are read at the same time (was one after the other, so the first open of the page was slow)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=len(PLATFORMS) + 1) as _ex:
        _life = _ex.submit(_lifetime_sync, user_id)
        _futs = [_ex.submit(_one, k, l) for k, l in PLATFORMS]
        plats = [f.result() for f in _futs]
        n_all, _w, first = _life.result()
    combined = sum(p.get("total", 0) for p in plats if p.get("connected") and not p.get("error"))
    for p in plats:
        if p["key"] == "deriv" and p.get("connected") and extra and extra.get("deriv") is not None:
            p["balance"] = extra["deriv"]
    lv = level_key(n_all, first)
    gl = {}
    try:
        for r in _get(f"journal_goals?user_id=eq.{user_id}&select=platform,goal_month,goal_target&limit=10"):
            if r.get("goal_month") == ym:
                gl[r["platform"]] = _num(r.get("goal_target"), 0)
    except Exception as e:
        print(f"[JOURNAL] goals read error {type(e).__name__}: {str(e)[:100]}")
    for p in plats:
        p["goal"] = gl.get(p["key"], 0)
    target = round(sum(p["goal"] for p in plats), 2)
    progress = round(sum(p.get("total", 0) for p in plats if p["goal"] > 0), 2)
    return {
        "month": ym, "name": name or display_name_sync(user_id), "level": level_label(lv), "level_key": lv,
        "platforms": plats, "combined_total": round(combined, 2), "goal": target, "goal_progress": progress, "today": now_local.strftime("%Y-%m-%d"),
        "first_day": first.strftime("%Y-%m-%d") if first else None,
    }


def set_goal_sync(user_id, amount, platform="exness"):
    if platform not in ("exness", "deriv", "pxt"):
        return False
    off = offset_minutes(user_id)
    ym = (datetime.now(timezone.utc) + timedelta(minutes=off)).strftime("%Y-%m")
    amount = max(0.0, min(float(amount), 1000000.0))
    row = {"user_id": str(user_id), "platform": platform, "goal_month": ym, "goal_target": amount,
           "updated_at": _iso(datetime.now(timezone.utc))}
    r = _rest("POST", "journal_goals?on_conflict=user_id,platform", json=row,
              headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})
    return r.status_code in (200, 201, 204)


# --------------------------------------------------------------------------------------------
# Website: page + API (API auth is done by trading_bot.py, which passes the user id in)
# --------------------------------------------------------------------------------------------
_PAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "journal_page.html")


async def page_handler(request):
    with open(_PAGE_FILE, encoding="utf-8") as f:
        page = f.read()
    return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-cache"})


def register(app, sb_headers, supabase_url, broker_fn=None):
    init(sb_headers, supabase_url, broker_fn)
    app.router.add_get("/journal", page_handler)


# --------------------------------------------------------------------------------------------
# Daily recap: ONE message per user per day, only on days they had a finished trade
# --------------------------------------------------------------------------------------------
def _money(v):
    return f"{'+' if v >= 0 else '-'}${abs(v):,.2f}"


def build_recap(user_id, name, today_trades, lifetime_n, lifetime_wins, first_dt, first_win_done, month_total, goal):
    lv = level_key(lifetime_n, first_dt)
    pnl = sum(p for _, p, _ in today_trades)
    n = len(today_trades)
    wins = sum(1 for _, p, _ in today_trades if p > 0)
    losses = n - wins
    hi = f"Hi {name}" if name else "Hi"
    lines = [f"{hi}, here is your trading day."]
    _bk = _recap_brokers.get(str(user_id)) or []
    _bk_txt = (" and ".join(_bk) + ": ") if _bk else ""                      # the broker (Exness, Deriv, ...) leads the message
    lines.append(f"{_bk_txt}{n} trade{'s' if n != 1 else ''} finished: {wins} won, {losses} lost. Day result: {_money(pnl)}.")
    lines.append(f"This month so far: {_money(month_total)}.")
    if goal and goal > 0:
        lines.append(f"Monthly goal: ${max(month_total, 0):,.2f} of ${goal:,.2f} ({min(100, int(max(month_total, 0) / goal * 100))}%).")
    first_win_now = (not first_win_done) and wins > 0 and lifetime_wins == wins
    if first_win_now:
        lines.append(TEXTS["first_win"])
    if pnl < 0:
        lines.append(TEXTS["calm_" + lv])
    if lv == "new" and not first_win_now and pnl >= 0:
        lines.append(TEXTS["explain_new"])
    return lines, first_win_now


def _candidates_sync():
    """Users who may have had a finished trade in the last ~30 hours."""
    since = _iso(datetime.now(timezone.utc) - timedelta(hours=30))
    ids = set()
    rows = _get(f"auto_copy_trades?status=eq.CLOSED&closed_at=gte.{since}&select=user_id&limit=1000")
    ids.update(str(r["user_id"]) for r in rows if r.get("user_id"))
    # Forex auto-trade users: any activity row in the window (the Forex results themselves come from the broker)
    rows = _get(f"acct_trade_results?opened_at=gte.{since}&select=user_id&limit=1000")
    ids.update(str(r["user_id"]) for r in rows if r.get("user_id"))
    return ids


_BROKER_NAMES = {"exness": "Exness", "deriv": "Deriv", "pxt": "PrimeXBT"}
_recap_brokers = {}


def _today_trades_sync(user_id, day_start_utc):
    out = []
    _recap_brokers[str(user_id)] = []
    for key in connected_platforms_sync(user_id):
        try:
            _got = _platform_trades_sync(user_id, key, day_start_utc, day_start_utc + timedelta(days=1), ttl=60)
            if _got:
                _recap_brokers[str(user_id)].append(_BROKER_NAMES.get(key, key))
            out += _got
        except Exception as e:
            print(f"[JOURNAL] recap {key} read failed for {user_id}: {type(e).__name__}")
    return out


def _recap_for_sync(user_id):
    """Returns (lines, first_win_now, local_date) if this user is due a recap right now, else None."""
    off = offset_minutes(user_id)
    local = datetime.now(timezone.utc) + timedelta(minutes=off)
    if local.hour != RECAP_HOUR:
        return None
    today = local.strftime("%Y-%m-%d")
    g = _goal_row(user_id) or {}
    if g.get("recap_off") or g.get("last_recap_date") == today:
        return None
    day_start_utc = datetime(local.year, local.month, local.day, tzinfo=timezone.utc) - timedelta(minutes=off)
    todays = _today_trades_sync(user_id, day_start_utc)
    if not todays:
        return None
    n_all, w_all, first = _lifetime_sync(user_id)
    m = month_sync(user_id, local.strftime("%Y-%m"))
    lines, first_win_now = build_recap(user_id, m["name"], todays, max(n_all, len(todays)), w_all, first,
                                       bool(g.get("first_win_done")), m["goal_progress"], m["goal"])
    return lines, first_win_now, today


def _mark_sent_sync(user_id, today, first_win_now, existing_first_win):
    row = {"user_id": str(user_id), "last_recap_date": today,
           "first_win_done": bool(existing_first_win or first_win_now), "updated_at": _iso(datetime.now(timezone.utc))}
    _rest("POST", "journal_users?on_conflict=user_id", json=row,
          headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})


async def recap_job(context, tg_send, app_push, link_for):
    """Hourly. tg_send(uid:int, text_html, link_url) / app_push(synth, title, body) are given by trading_bot.py."""
    if not (ENABLED and RECAP_ENABLED):
        return
    try:
        uids = await asyncio.to_thread(_candidates_sync)
    except Exception as e:
        print(f"[JOURNAL] candidates error {type(e).__name__}: {e}")
        return
    sent = 0
    for uid in sorted(uids):
        try:
            res = await asyncio.to_thread(_recap_for_sync, uid)
            if not res:
                continue
            lines, first_win_now, today = res
            g = await asyncio.to_thread(_goal_row, uid) or {}
            ok = False
            if int(uid) >= APP_USER_MIN:
                body = " ".join(lines[1:3])
                await asyncio.to_thread(app_push, uid, TEXTS["push_title"], body)
                ok = True
            else:
                text = "\U0001F4D2 <b>Your trading day</b>\n\n" + "\n".join(_html.escape(x) for x in lines)
                ok = await tg_send(int(uid), text, link_for(uid))
            if ok:
                await asyncio.to_thread(_mark_sent_sync, uid, today, first_win_now, g.get("first_win_done"))
                sent += 1
            await asyncio.sleep(0.3)
        except Exception as e:
            print(f"[JOURNAL] recap error for {uid}: {type(e).__name__}: {e}")
    if sent:
        print(f"[JOURNAL] daily recap sent to {sent} user(s)")
