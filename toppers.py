"""Top Performers board: live accounts growing the most over the last 7 and 14 days, by app username or first name only.
Two groups: Forex (Exness and PrimeXBT together) and Deriv. Read-only toward the brokers. The figures are worked out every few
hours and stored (table top_board), the page only reads them.
Growth % = result of closed trades / balance at the start of the period (Forex: deposits and withdrawals taken out)."""
import os
import time
from datetime import datetime, timedelta, timezone

import requests
from aiohttp import web

_d = {}
APP_USER_MIN = 9000000000000
SITE_URL = os.getenv("SITE_URL", "https://spiritfxtradingacademy.com")
BOT_LABELS = {"follow_channel": "Full Signal Coverage", "copy_channel": "SpiritFX Signals Only",
              "aggressive_scalper": "Aggressive Scalper", "aggressive": "Aggressive Scalper",
              "flip_sr": "Account Flip", "account_flip": "Account Flip"}
PERIODS = (("1d", 1), ("7d", 7), ("30d", 30), ("90d", 90))
OWN_DAYS = 7          # Today and 7 days come only from our own trade records (trade_ledger), never from the broker's history; 1 month and 3 months keep the broker history as well until our own records are long enough
MIN_START_BALANCE = 10.0
MIN_TRADES = 1
OWNER_PXT_DEMO = {"9000000000025"}   # the owner's own PrimeXBT account D1426267, kept on the board at his request (other demo accounts stay off)
_PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "toppers_page.html")


def init(sb_headers, supabase_url, broker_fn, is_demo_fn, tg_name_fn, deriv_balance_fn=None):
    _d.update(h=sb_headers, url=supabase_url, broker=broker_fn, demo=is_demo_fn, tgname=tg_name_fn, derivbal=deriv_balance_fn)


def _rest(method, path, **kw):
    return requests.request(method, f"{_d['url']}/rest/v1/{path}",
                            headers={**_d["h"](), **kw.pop("headers", {})}, timeout=20, **kw)


def _get(path):
    r = _rest("GET", path)
    if r.status_code != 200:
        raise RuntimeError(f"db {r.status_code}: {r.text[:150]}")
    return r.json()


def _first_word(s, n=14):
    w = "".join(ch for ch in str(s or "").strip().split(" ")[0] if ch.isalnum() or ch in "-_'.")
    return w[:n]


def _masked_email(user_key):
    """App user with no name on file: the first letters of the email name, the rest hidden (e.g. henro***). Never the full address."""
    k = str(user_key or "")
    if not k.startswith("email:") or "@" not in k:
        return ""
    local = "".join(ch for ch in k[6:].split("@")[0] if ch.isalnum())
    if len(local) < 2:
        return ""
    keep = 5 if len(local) >= 8 else 4 if len(local) >= 6 else 2
    return local[:keep] + "***"


def _name_for(uid, plat=""):
    """App users: their app username. Telegram users: first name only (never a full name).
    A name the owner set for one platform of a user ("uid|PrimeXBT") wins over a name set for the user ("uid")."""
    uid = str(uid)
    try:
        ov = (_get("top_board?key=eq.name_override&select=value&limit=1") or [{}])[0].get("value") or {}
        for k in ((f"{uid}|{plat}",) if plat else ()) + (uid,):
            if str(ov.get(k) or "").strip():
                return str(ov[k]).strip()[:20]                  # a name the owner confirmed for this account
    except Exception:
        pass
    try:
        if int(uid) >= APP_USER_MIN:
            ident = _get(f"app_deriv_identity?synthetic_id=eq.{uid}&select=user_key&limit=1")
            if ident:
                from urllib.parse import quote
                p = _get(f"sfx_profiles?user_key=eq.{quote(str(ident[0]['user_key']), safe='')}&select=username,display_name&limit=1")
                if p:
                    u = str(p[0].get("username") or "").strip()
                    if u:
                        return u[:20]
                    fw = _first_word(p[0].get("display_name"))
                    if fw:
                        return fw
                return _masked_email(ident[0].get("user_key"))
            return ""
        nm = _first_word(_d["tgname"](uid))
        if nm:
            return nm
        for tbl in ("verified_users", "pxt_verified_users"):          # no Telegram name: the first letters of the email they verified with
            try:
                em = _get(f"{tbl}?user_id=eq.{uid}&select=email&limit=1")
                if em and em[0].get("email"):
                    m = _masked_email("email:" + str(em[0]["email"]).strip().lower())
                    if m:
                        return m
            except Exception:
                continue
        return ""
    except Exception:
        return ""


_stats = {}
_stat_done = {}


def _stat(gk, uid, n, w):
    """Plain community figures for the board: accounts with closed trades, trades closed, how many won."""
    if n <= 0:
        return
    d = _stats.setdefault(gk, {"accounts": set(), "trades": 0, "wins": 0})
    d["accounts"].add(str(uid))
    d["trades"] += n
    d["wins"] += w


def _num(v):
    try:
        if isinstance(v, dict):
            v = v.get("amount")
        return float(v)
    except (TypeError, ValueError):
        return 0.0


_snap_now = {}      # balance seen for each account during this round, saved once per day (top_bal_snap)
_snap_hist = {}     # {"plat:uid": [(epoch, balance)]} from earlier days


def _anchored_start(plat, uid, bal, since_ep, tr, dp, fallback):
    """Balance at the start of a period. Uses the balance the bot saved on an earlier day (nearest to the period start) and
    adds back or takes off the trades and deposits in between. No saved balance near the period yet: the old estimate."""
    try:
        if bal is None:
            return fallback
        k = f"{plat}:{uid}"
        _snap_now[k] = float(bal)
        h = _snap_hist.get(k)
        if not h:
            return fallback
        s_ep, sb = min(h, key=lambda x: abs(x[0] - since_ep))
        lo, hi = (since_ep, s_ep) if s_ep > since_ep else (s_ep, since_ep)
        flows = sum(p for t, p in tr if lo <= t < hi) + sum(p for t, p in (dp or []) if lo <= t < hi)
        start = sb - flows if s_ep > since_ep else sb + flows
        return start if start > 0 else fallback
    except Exception:
        return fallback


def _snap_load(now):
    _snap_hist.clear()
    try:
        since = (now - timedelta(days=100)).strftime("%Y-%m-%d")
        off = 0
        while True:
            part = _get(f"top_bal_snap?day=gte.{since}&select=plat,uid,taken_at,bal&order=taken_at.asc&limit=1000&offset={off}")
            for r in part:
                t = datetime.fromisoformat(str(r["taken_at"]).replace("Z", "+00:00"))
                _snap_hist.setdefault(f"{r['plat']}:{r['uid']}", []).append((_ep(t), float(r["bal"])))
            if len(part) < 1000 or off > 50000:
                break
            off += 1000
    except Exception as ex:
        print(f"[TOP] balance history not read: {type(ex).__name__}: {str(ex)[:100]}")


def _snap_save(now):
    """Once a day per account (the first round after midnight Lagos time) the balance is kept, so later periods have a true starting balance."""
    try:
        day = (now + timedelta(hours=1)).strftime("%Y-%m-%d")
        recs = [{"plat": k.split(":", 1)[0], "uid": k.split(":", 1)[1], "day": day, "taken_at": now.isoformat(), "bal": round(v, 2)}
                for k, v in _snap_now.items()]
        for i in range(0, len(recs), 200):
            _rest("POST", "top_bal_snap?on_conflict=plat,uid,day", json=recs[i:i + 200],
                  headers={"Prefer": "resolution=ignore-duplicates,return=minimal", "Content-Type": "application/json"})
    except Exception as ex:
        print(f"[TOP] balance history not saved: {type(ex).__name__}: {str(ex)[:100]}")


_allacc = {}        # every account with closed trades (also the ones that are down), only used for the per-bot averages
_prev_bots = {}
BOT_PUBLIC = ("Account Flip", "Aggressive Scalper", "Full Signal Coverage", "SpiritFX Signals Only")
BOT_MIN_ACCOUNTS = 1
BOT_MIN_START = 10.0
BOT_MAX_PCT = 1000.0


def _ek(uid, plat=""):
    """Board key of one account. A user can have an Exness and a PrimeXBT account under the same id: PrimeXBT gets its own key so the
    two never replace each other (Exness and Deriv keep the plain id, other code looks them up that way)."""
    return f"{uid}|{plat}" if plat == "PrimeXBT" else str(uid)


def _add(best, group, key, uid, pnl, trades, wins, start, bot, plat=""):
    ek = _ek(uid, plat)
    if trades >= MIN_TRADES:
        b = str(bot).replace("Channel Signals Only", "SpiritFX Signals Only")
        d = _allacc.setdefault((group, key), {})
        old = d.get(ek)
        pc = (pnl / start * 100.0) if (start >= BOT_MIN_START and abs(pnl / start * 100.0) <= BOT_MAX_PCT) else None   # None = starting balance unknown: still counted, just not used to order the bots
        if not old or trades > old[2]:
            d[ek] = (pc, pnl, trades, wins, b)
    if trades < MIN_TRADES or pnl <= 0:   # only accounts that are up are ever listed
        return
    e = {"uid": str(uid), "pct": (pnl / start * 100.0) if start > 0 else 0.0, "pnl": pnl, "trades": trades, "wins": wins, "bot": bot, "plat": plat}
    cur = best[group][key].get(ek)
    if not cur or e["pnl"] > cur["pnl"]:
        best[group][key][ek] = e


def _store_get():
    r = _get("top_board?key=eq.forex_accts&select=value&limit=1")
    return (r[0]["value"] if r else None) or {}


def _store_put(store, now):
    _rest("POST", "top_board?on_conflict=key", json={"key": "forex_accts", "value": store, "updated_at": now.isoformat()},
          headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})


def _read_range(ref, start, end):
    """One slice of an account's history. A 'too many requests' answer is retried once after a pause; a second one raises."""
    import journal
    for attempt in (0, 1):
        try:
            deps, cov = [], []
            tr = journal._exness_account_trades_sync(ref, start, end, deposits_out=deps, covered_out=cov)
            return tr, deps, cov
        except Exception as ex:
            if "429" in str(ex) and attempt == 0:
                time.sleep(25)
                continue
            raise


def _since(now, days):
    """'Today' starts at midnight Lagos time (UTC+1); '7 days' starts at midnight Lagos time 6 days earlier (7 calendar days, today included); the other periods are a plain number of days back."""
    if days in (1, 7):                         # 7 days = the last 7 calendar days in Lagos time, today included (owner's choice, 10 Dec 2026)
        lagos = now + timedelta(hours=1)
        return lagos.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=1) - timedelta(days=days - 1)
    return now - timedelta(days=days)


def _ep(t):
    return int(t.timestamp())


def _pxt_data(now):
    """PrimeXBT: results come from our own records of closed trades (pxt_closed_trades, kept since 9 Dec 2026), so no PrimeXBT
    history is requested. Read once per round. Returns {uid: {"tr": [(epoch, pnl)], "bal": balance or None, "bot": label}}."""
    import journal
    since = (now - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows, off = [], 0
    while True:
        part = _get(f"trade_ledger?broker=eq.pxt&status=eq.CLOSED&pnl=not.is.null&closed_at=gte.{since}&select=user_id,pnl,closed_at&order=closed_at.asc&limit=1000&offset={off}")
        rows += part
        if len(part) < 1000 or off > 50000:
            break
        off += 1000
    per = {}
    for x in rows:
        try:
            t = datetime.fromisoformat(str(x["closed_at"]).replace("Z", "+00:00"))
            per.setdefault(str(x["user_id"]), []).append((_ep(t), _num(x["pnl"])))
        except Exception:
            continue
    out = {}
    for uid, tr in per.items():
        try:                                   # PrimeXBT numbers its accounts D... (demo) and L... (live): demo never goes on the board
            ac = _get(f"pxt_api_accounts?user_id=eq.{uid}&select=account_id&limit=1")
            if not ac or not (str(ac[0].get("account_id", "")).upper().startswith("L") or str(uid) in OWNER_PXT_DEMO):
                continue
        except Exception:
            continue
        bal = journal._balance_sync(uid, "pxt")
        if bal is None:
            continue
        try:
            acct = _get(f"mt5_auto_trade_accounts?user_id=in.({uid},2{uid})&metaapi_account_id=like.pxt:*&select=bot_choice&limit=1")
            bot = BOT_LABELS.get((acct[0] if acct else {}).get("bot_choice"), "Auto trading")
        except Exception:
            bot = "Auto trading"
        out[uid] = {"tr": tr, "bal": float(bal), "bot": bot, "otr": None, "ofrom": None}
        try:                                   # PrimeXBT's own finished orders carry the real realised result: preferred over our watcher
            b = _d["broker"]("pxt:" + str(ac[0].get("account_id")))
            if b is not None:
                # read newest to oldest in 7-day slices (one long request can be refused); an unread older stretch is simply not trusted
                oh, ok_from, step = [], None, 7
                for i in range(0, 90, step):
                    t1 = now - timedelta(days=i)
                    t0 = now - timedelta(days=min(i + step, 90))
                    try:
                        part = b.order_history(from_ms=int(t0.timestamp() * 1000), to_ms=int(t1.timestamp() * 1000) + (60000 if i == 0 else 0), max_rows=5000)
                    except Exception as ex2:
                        print(f"[TOP] PrimeXBT orders slice for {uid} failed: {type(ex2).__name__}: {str(ex2)[:80]}")
                        break
                    oh += part
                    ok_from = int(t0.timestamp())
                    if len(oh) > 20000:
                        break
                ot = {}
                for o in oh:
                    if o.get("rpl") is not None and o.get("executedAt"):
                        ot[str(o.get("id") or o.get("orderId") or (o.get("executedAt"), o.get("rpl"), o.get("symbol")))] = (int(o["executedAt"]) // 1000, _num(o["rpl"]))
                ot = list(ot.values())
                if ot and ok_from is not None:
                    out[uid]["otr"] = ot
                    out[uid]["ofrom"] = ok_from
        except Exception as ex:
            print(f"[TOP] PrimeXBT orders for {uid} not read, watcher used: {type(ex).__name__}: {str(ex)[:80]}")
    return out


_pxt_cache = {}
_tried = {}


def _fill_forex(best, now, store):
    """Rebuild the Forex group from what is stored (Exness) and from our own PrimeXBT records. Safe to call more than once."""
    for key, _ in PERIODS:
        best["forex"][key].clear()
        _stats.pop(("forex", key), None)
        _allacc.pop(("forex", key), None)
    for ref, st in store.items():
        try:
            at = datetime.fromisoformat(st["at"])
        except Exception:
            continue
        if (now - at) > timedelta(hours=60) or st.get("bal") is None:
            continue
        for key, days in PERIODS:
            if days <= OWN_DAYS:
                continue                               # Today and 7 days: our own records only (see _fill_exness_watched)
            since = _ep(_since(now, days))
            if not st.get("ex") and (st.get("from") or 0) > since + 86400:
                # this stretch is not read in full yet: never show a partial figure on the account list, but the account still
                # counts for its bot (from what is read so far) so no account is left out of the Bots tab
                pw = [x for x in st["tr"] if x[0] >= since]
                if pw:
                    bl = str(st["bot"]).replace("Channel Signals Only", "SpiritFX Signals Only")
                    _allacc.setdefault(("forex", key), {}).setdefault(str(st["uid"]), (None, sum(x[1] for x in pw), len(pw), sum(1 for x in pw if x[1] > 0), bl))
                continue
            win = [x for x in st["tr"] if x[0] >= since]
            pnl = sum(x[1] for x in win)
            dep = sum(x[1] for x in st["dp"] if x[0] >= since)
            n, w = len(win), sum(1 for x in win if x[1] > 0)
            sb = _anchored_start("fx", st["uid"], st["bal"], since, st["tr"], st["dp"], st["bal"] - pnl - dep)
            _add(best, "forex", key, st["uid"], pnl, n, w, sb, st["bot"], "Exness")
            _stat(("forex", key), st["uid"], n, w)
    try:                                       # Exness accounts Exness will not give history for: use our own watcher records (exness_closed_trades)
        _fill_exness_watched(best, now, store)
    except Exception as ex:
        print(f"[TOP] Exness watcher part skipped: {type(ex).__name__}: {str(ex)[:100]}")
    try:
        if _pxt_cache.get("at") is None or (now - _pxt_cache["at"]) > timedelta(minutes=30):
            _pxt_cache.update(at=now, data=_pxt_data(now))
        try:                                   # figures the owner read from PrimeXBT's own screen for his own account (top_board row 'owner_override')
            ov = _get("top_board?key=eq.owner_override&select=value&limit=1")
            ov = (ov[0]["value"] if ov else None) or {}
        except Exception:
            ov = {}
        for uid, e in (_pxt_cache.get("data") or {}).items():
            for key, days in PERIODS:
                since = _ep(_since(now, days))
                trs = e["tr"]
                if e.get("otr") and (e.get("ofrom") is None or since >= e["ofrom"]):
                    trs = e["otr"]
                win = [x for x in trs if x[0] >= since]
                pnl = sum(x[1] for x in win)
                n, w = len(win), sum(1 for x in win if x[1] > 0)
                o = (ov.get(uid) or {}).get(key)
                if o is not None:
                    pnl, n, w = float(o), max(n, 1), max(w, 1)
                sb = _anchored_start("pxt", uid, e["bal"], since, trs, [], e["bal"] - pnl)
                _add(best, "forex", key, uid, pnl, n, w, sb, e["bot"], "PrimeXBT")
                _stat(("forex", key), "pxt:" + str(uid), n, w)      # counted as its own account, even when the same user also has an Exness one
    except Exception as ex:
        print(f"[TOP] PrimeXBT part skipped: {type(ex).__name__}: {str(ex)[:100]}")


_demo_seen = {}
_sb_bal_cache = {}


def _fill_exness_watched(best, now, store):
    """Our own recorder (journal.exness_record_sync) keeps each Exness trade's last seen result when it closes. For a period the broker
    history does not cover in full for an account, that account's recorded trades are used instead (so nothing is counted twice)."""
    since90 = (now - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows, off = [], 0
    while True:
        part = _get(f"trade_ledger?broker=eq.exness&status=eq.CLOSED&pnl=not.is.null&closed_at=gte.{since90}&select=user_id,account_id,pnl,closed_at&order=closed_at.asc&limit=1000&offset={off}")
        rows += part
        if len(part) < 1000 or off > 50000:
            break
        off += 1000
    per = {}
    watch_start = None
    for x in rows:
        try:
            t = datetime.fromisoformat(str(x["closed_at"]).replace("Z", "+00:00"))
            per.setdefault((str(x["account_id"]), str(x["user_id"])), {"uid": str(x["user_id"]), "tr": []})["tr"].append((_ep(t), _num(x["pnl"])))   # one entry per user on an account: an account handed to another user never mixes their results
            watch_start = _ep(t) if watch_start is None else min(watch_start, _ep(t))
        except Exception:
            continue
    try:                                           # accounts the owner knows the starting balance of: profit = balance now - that start (periods that cover the whole time since it started)
        sb = (_get("top_board?key=eq.start_balance&select=value&limit=1") or [{}])[0].get("value") or {}
    except Exception:
        sb = {}
    for ref, cfg in sb.items():
        try:
            st = store.get(ref) or {}
            shown = st.get("bal") is not None and st.get("at") and (now - datetime.fromisoformat(st["at"])) <= timedelta(hours=60)
            if shown:
                continue
            row = _get(f"mt5_auto_trade_accounts?metaapi_account_id=eq.{ref}&is_active=eq.true&select=user_id,bot_choice&limit=1")
            if not row or _d["demo"](ref) is not False:
                continue
            c = _sb_bal_cache.get(ref)
            if not c or (now - c[0]) > timedelta(minutes=10):
                b = _d["broker"](ref)
                import journal as _jn
                v = (_jn.account_usd_info(b) or {}).get("balance") if b else None
                if v is None:
                    continue
                c = _sb_bal_cache[ref] = (now, float(v))
            pnl = c[1] - float(cfg["start"])
            since_ep = _ep(datetime.fromisoformat(cfg["from"]))
            bot = BOT_LABELS.get(row[0].get("bot_choice"), "Auto trading")
            try:                                   # Today: balance now minus the first balance we saw after Lagos midnight (only when that reading is from the first 2 hours of the day)
                day0 = _since(now, 1)
                snaps = (_get("top_board?key=eq.bal_snap&select=value&limit=1") or [{}])[0].get("value") or {}
                mine = snaps.get(ref) or {}
                if mine.get("d") != day0.strftime("%Y-%m-%d"):
                    mine = {"d": day0.strftime("%Y-%m-%d"), "bal": c[1], "at": now.isoformat()}
                    snaps[ref] = mine
                    _rest("POST", "top_board?on_conflict=key", json={"key": "bal_snap", "value": snaps, "updated_at": now.isoformat()},
                          headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})
                tp, tb = None, None
                try:                               # 1) the broker's own history for today, if it answers
                    import journal
                    deps, cov = [], []
                    tr = journal._exness_account_trades_sync(ref, day0, now, deposits_out=deps, covered_out=cov)
                    if cov and tr:
                        tp, tb = sum(x[1] for x in tr), c[1]
                except Exception:
                    pass
                if tp is None and (datetime.fromisoformat(mine["at"]) - day0) <= timedelta(hours=2):
                    tp, tb = c[1] - float(mine["bal"]), float(mine["bal"])      # 2) first balance after midnight
                if tp is None and cfg.get("today_base") and cfg.get("today_day") == day0.strftime("%Y-%m-%d"):
                    tp, tb = c[1] - float(cfg["today_base"]), float(cfg["today_base"])   # 3) balance the owner gave for today
                if tp is not None and tp > 0:
                    _add(best, "forex", "1d", str(row[0]["user_id"]), tp, 1, 1, tb, bot, "Exness")
            except Exception as ex:
                print(f"[TOP] today snapshot {ref} skipped: {type(ex).__name__}: {str(ex)[:80]}")
            for key, days in PERIODS:
                if _ep(_since(now, days)) > since_ep or days < 7:
                    continue                       # only periods that include the whole time the account has traded
                _add(best, "forex", key, str(row[0]["user_id"]), pnl, 1, 1 if pnl > 0 else 0, float(cfg["start"]), bot, "Exness")
        except Exception as ex:
            print(f"[TOP] start-balance entry {ref} skipped: {type(ex).__name__}: {str(ex)[:80]}")
    try:                                           # only users who still have the account switched on are listed (a user who disconnected is no longer a live account)
        live_now = {(str(r["user_id"]), str(r.get("metaapi_account_id") or "")) for r in _get("mt5_auto_trade_accounts?is_active=eq.true&select=user_id,metaapi_account_id&limit=2000")}
    except Exception:
        live_now = None
    for (acct, _u), e in per.items():
        ref = "exness:" + acct
        if live_now is not None and (e["uid"], ref) not in live_now:
            continue
        if _demo_seen.get(ref) is None:
            _demo_seen[ref] = _d["demo"](ref)
        if _demo_seen.get(ref) is not False:
            if _demo_seen.get(ref) is None:
                _demo_seen.pop(ref, None)
            continue                              # demo or unknown: never on the board
        st = store.get(ref) or {}
        try:
            bot = _get(f"mt5_auto_trade_accounts?metaapi_account_id=eq.{ref}&select=bot_choice&limit=1")
            bot = BOT_LABELS.get((bot[0] if bot else {}).get("bot_choice"), "Auto trading")
        except Exception:
            bot = "Auto trading"
        for key, days in PERIODS:
            since = _ep(_since(now, days))
            try:
                shown = st.get("bal") is not None and (now - datetime.fromisoformat(st["at"])) <= timedelta(hours=60)
            except Exception:
                shown = False
            if days <= OWN_DAYS or (watch_start is not None and since >= watch_start - 3600):
                # our own full record (trade_ledger) covers this whole period: it comes first, the broker's history is not needed
                win = [x for x in e["tr"] if x[0] >= since]
                if win:
                    had = best["forex"][key].pop(str(e["uid"]), None)
                    sb = _anchored_start("fx", e["uid"], st.get("bal"), since, e["tr"], st.get("dp") or [], 0.0)
                    _add(best, "forex", key, e["uid"], sum(x[1] for x in win), len(win), sum(1 for x in win if x[1] > 0), sb, bot, "Exness")
                    if had is None:
                        _stat(("forex", key), e["uid"], len(win), sum(1 for x in win if x[1] > 0))
                continue
            if shown and (st.get("ex") or (st.get("from") or 10**12) <= since + 86400):
                # broker history covers this period in full, but only up to the last time Exness answered (it often refuses for hours):
                # add what our own records saw close after that, so today's trades are never missing
                try:
                    at_ep = _ep(datetime.fromisoformat(st["at"]))
                except Exception:
                    continue
                extra = [x for x in e["tr"] if x[0] > at_ep + 60 and x[0] >= since]
                if not extra:
                    continue
                base = [x for x in (st.get("tr") or []) if x[0] >= since]
                pnl = sum(x[1] for x in base) + sum(x[1] for x in extra)
                sb = _anchored_start("fx", e["uid"], st.get("bal"), since, st.get("tr") or [], st.get("dp") or [], 0.0)
                best["forex"][key].pop(str(e["uid"]), None)
                _add(best, "forex", key, e["uid"], pnl, len(base) + len(extra), sum(1 for x in base + extra if x[1] > 0), sb, bot, "Exness")
                _stat(("forex", key), e["uid"], len(extra), sum(1 for x in extra if x[1] > 0))
                continue
            win = [x for x in e["tr"] if x[0] >= since]
            if not win:
                continue
            sb = _anchored_start("fx", e["uid"], st.get("bal"), since, e["tr"], st.get("dp") or [], 0.0)
            _add(best, "forex", key, e["uid"], sum(x[1] for x in win), len(win), sum(1 for x in win if x[1] > 0), sb, bot, "Exness")
            _stat(("forex", key), e["uid"], len(win), sum(1 for x in win if x[1] > 0))


def _switched_on():
    """How many accounts have each bot switched on right now. Forex = active Exness + PrimeXBT auto-trade accounts; Deriv = accounts with auto trading on
    (Full Signal Coverage uses its own auto-copy switch). Returns None if it cannot be read, so the board falls back to the period counts."""
    try:
        out = {"forex": {}, "deriv": {}}
        seen = set()
        for r in _get("mt5_auto_trade_accounts?is_active=eq.true&select=metaapi_account_id,bot_choice&limit=5000"):
            ref = str(r.get("metaapi_account_id") or "")
            b = BOT_LABELS.get(r.get("bot_choice"))
            if b and (ref.startswith("exness:") or ref.startswith("pxt:")) and ref not in seen:
                seen.add(ref)
                out["forex"][b] = out["forex"].get(b, 0) + 1
        for r in _get("deriv_accounts?select=deriv_bot_choice,auto_copy_enabled,deriv_autotrade_enabled&limit=5000"):
            c = r.get("deriv_bot_choice")
            b = BOT_LABELS.get(c)
            if not b:
                continue
            if (r.get("auto_copy_enabled") if c == "follow_channel" else r.get("deriv_autotrade_enabled")):
                out["deriv"][b] = out["deriv"].get(b, 0) + 1
        return out
    except Exception as e:
        print(f"[TOP] switched-on count failed: {e}")
        return None


def _forex_sync(best, now, save_cb=None):
    """Exness live accounts (PrimeXBT joins once its own history has built up). Gentle on purpose: one account at a time, spaced out.
    Each account keeps its own stored history (up to 90 days). A round only reads what is new, plus one older slice of at most 4 weeks
    until the 90 days are filled, so a busy broker only slows the board down, it never empties it."""
    rows = _get("mt5_auto_trade_accounts?select=user_id,metaapi_account_id,bot_choice,is_active&is_active=eq.true&limit=1000")
    store = _store_get()
    live = {}
    for r in rows:
        ref = str(r.get("metaapi_account_id") or "")
        if ref.startswith("exness:") and r.get("bot_choice"):
            live[ref] = r
    for ref in list(store):
        if ref not in live:
            store.pop(ref, None)              # no longer an active auto-trading account
    import random
    order = sorted(live, key=lambda k: (_tried.get(k, ""), (store.get(k) or {}).get("at") or "", random.random()))   # least recently tried first: refused accounts no longer block the rest
    _fill_forex(best, now, store)               # show what is already known (and PrimeXBT) right away, before the slow reading
    if save_cb:
        save_cb()
    try:                                       # one read-only look at what Exness says its limits are, for the logs
        b0 = _d["broker"](order[0]) if order else None
        if b0 is not None:
            c0, d0 = b0._call("GET", f"/v1/configuration/accounts/{b0.account_id}/limits")
            print(f"[TOP] Exness limits answer {c0}: {str(d0)[:700]}")
    except Exception as ex:
        print(f"[TOP] Exness limits lookup failed: {type(ex).__name__}: {str(ex)[:100]}")
    floor = now - timedelta(days=90)
    done = busy = streak = 0
    for ref in order:
        r = live[ref]
        _tried[ref] = now.isoformat()
        try:
            if _d["demo"](ref) is not False:
                store.pop(ref, None)          # demo or unknown: never on the board
                continue
            st = store.get(ref) or {"tr": [], "dp": [], "from": None, "to": None, "ex": False}
            newtr, newdp, cov = [], [], []
            if st["to"] is None:              # first time: the newest 4 weeks
                lo = now - timedelta(days=28)
                t, d, c = _read_range(ref, lo, now + timedelta(minutes=1))
                newtr += t; newdp += d
                st["from"], st["to"] = _ep(min(c)) if c else _ep(lo), _ep(now)
                st["ex"] = bool(c) and min(c) > lo + timedelta(days=1)
            else:
                lo = datetime.fromtimestamp(st["to"], timezone.utc) - timedelta(days=1)
                t, d, c = _read_range(ref, lo, now + timedelta(minutes=1))
                newtr += t; newdp += d
                st["to"] = _ep(now)
                if not st["ex"] and datetime.fromtimestamp(st["from"], timezone.utc) > floor:
                    frm = datetime.fromtimestamp(st["from"], timezone.utc)
                    lo2 = max(floor, frm - timedelta(days=28))
                    time.sleep(3)
                    t, d, c2 = _read_range(ref, lo2, frm)
                    newtr += t; newdp += d
                    st["from"] = _ep(min(c2)) if c2 else st["from"]
                    st["ex"] = (bool(c2) and min(c2) > lo2 + timedelta(days=1)) or lo2 <= floor
            seen = {(x[0], x[1]) for x in st["tr"]}
            for x in newtr:
                k = (_ep(x[0]), x[1])
                if k not in seen:
                    seen.add(k); st["tr"].append([k[0], k[1]])
            sd = {(x[0], x[1]) for x in st["dp"]}
            for t_, a_ in newdp:
                k = (_ep(t_) if t_ else 0, a_)
                if k not in sd and k[0]:
                    sd.add(k); st["dp"].append([k[0], k[1]])
            cut = _ep(floor)
            st["tr"] = [x for x in st["tr"] if x[0] >= cut]
            st["dp"] = [x for x in st["dp"] if x[0] >= cut]
            b = _d["broker"](ref)
            import journal as _jn2
            bal = (_jn2.account_usd_info(b) or {}).get("balance") if b else None
            if bal is None:
                raise RuntimeError("balance 429")
            st.update(uid=str(r["user_id"]), bot=BOT_LABELS.get(r["bot_choice"], "Auto trading"), at=now.isoformat(), bal=float(bal))
            store[ref] = st
            done += 1
            streak = 0
        except Exception as ex:
            busy += 1
            streak += 1
            print(f"[TOP] Forex account {ref} skipped: {type(ex).__name__}: {str(ex)[:80]}")
            if streak >= 10:
                print("[TOP] Forex: broker keeps refusing, stopping this round (stored results are kept)")
                break
        if (done + busy) % 5 == 0:
            _store_put(store, now)
        time.sleep(6)
    _store_put(store, now)
    _fill_forex(best, now, store)
    return done, busy


def _deriv_sync(best, now):
    """Deriv: results come from our own trade records (auto_copy_trades), no broker history needed.
    Only users who finished the period in profit get a balance lookup."""
    since14 = (now - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows, off = [], 0
    while True:
        part = _get(f"auto_copy_trades?status=eq.CLOSED&profit=not.is.null&closed_at=gte.{since14}&select=user_id,profit,closed_at&order=closed_at.asc&limit=1000&offset={off}")
        rows += part
        if len(part) < 1000 or off > 50000:
            break
        off += 1000
    per = {}
    for x in rows:
        try:
            t = datetime.fromisoformat(str(x["closed_at"]).replace("Z", "+00:00"))
            per.setdefault(str(x["user_id"]), []).append((t, _num(x["profit"])))
        except Exception:
            continue
    done = 0
    for uid, tr in per.items():
        wins_by = {}
        for key, days in PERIODS:
            since = _since(now, days)
            win = [p for t, p in tr if t >= since]
            wins_by[key] = (sum(win), len(win), sum(1 for p in win if p > 0))
            _stat(("deriv", key), uid, len(win), sum(1 for p in win if p > 0))
        if not any(v[0] > 0 and v[1] >= MIN_TRADES for v in wins_by.values()):
            continue
        bal = _d["derivbal"](uid) if _d.get("derivbal") else None
        if bal is None:
            print(f"[TOP] Deriv user {uid} left out: balance not readable (demo, not USD, or Deriv busy)")
            continue                          # not connected, demo, or Deriv busy
        try:
            acct = _get(f"deriv_accounts?user_id=eq.{uid}&select=deriv_bot_choice&limit=1")
            bot = BOT_LABELS.get((acct[0] if acct else {}).get("deriv_bot_choice"), "Auto trading")
        except Exception:
            bot = "Auto trading"
        for key, (pnl, n, w) in wins_by.items():
            since_d = _ep(_since(now, dict(PERIODS)[key]))
            sb = _anchored_start("dv", uid, float(bal), since_d, [(_ep(t), p) for t, p in tr], [], float(bal) - pnl)
            _add(best, "deriv", key, uid, pnl, n, w, sb, bot, "Deriv")
        done += 1
    return done, 0


def _build_and_save(best, now, counts, prev, prev_stats=None):
    groups = {}
    for g in best:
        if g not in counts:
            groups[g] = (prev or {}).get(g) or {k: [] for k, _ in PERIODS}   # not read yet this round: keep the last result
            continue
        groups[g] = {}
        for key, _ in PERIODS:
            lst = sorted(best[g][key].values(), key=lambda e: e["pnl"], reverse=True)
            board = []
            for e in lst:
                nm = _name_for(e["uid"], e.get("plat", ""))
                if not nm and key == "7d":
                    print(f"[TOP] {g} 7d: {e.get('plat', '')} account of user {e['uid']} is in profit but has no name on file, so it is not listed")
                if not nm:
                    continue                    # no real username or first name on file: never listed under an invented name
                board.append({"rank": len(board) + 1, "name": nm, "pct": round(e["pct"], 1), "pnl": round(e["pnl"], 2),
                              "bot": e["bot"].replace("Channel Signals Only", "SpiritFX Signals Only"), "plat": e.get("plat", ""), "trades": e["trades"], "wins": e["wins"]})
                if len(board) >= 20:
                    break
            groups[g][key] = board
    stats = dict((prev_stats or {}))
    for g in best:
        if g in counts:
            stats[g] = {}
            for key, _ in PERIODS:
                d = _stats.get((g, key)) or {"accounts": set(), "trades": 0, "wins": 0}
                stats[g][key] = {"accounts": len(d["accounts"]), "trades": d["trades"],
                                 "win_pct": round(d["wins"] / d["trades"] * 100) if d["trades"] else None}
    bots = dict(_prev_bots)
    on = _switched_on()                                               # people who have each bot switched on right now (same number on every period tab)
    for g in best:
        if g in counts:
            bots[g] = {}
            for key, _ in PERIODS:
                names = BOT_PUBLIC if g == "forex" else tuple(x for x in BOT_PUBLIC if x != "SpiritFX Signals Only")   # Deriv has no "SpiritFX Signals Only" bot
                agg = {b: [0, 0.0, 0, 0, 0, 0.0] for b in names}      # every bot is always listed
                users = {}
                for pct, pnl, n, w, b in (_allacc.get((g, key)) or {}).values():
                    if b not in agg:
                        continue
                    users[b] = users.get(b, 0) + 1                    # fallback only: accounts that traded with this bot in the period
                    if pnl > 0:                                       # the ranking itself still looks at the accounts in profit
                        a = agg[b]
                        a[0] += 1; a[2] += n; a[3] += w; a[5] += pnl
                        if pct is not None:
                            a[1] += pct; a[4] += 1
                if on is not None:
                    users = (on.get(g) or {})
                rows = [{"bot": b, "accounts": a[0], "users": users.get(b, 0), "avg_pct": round(a[1] / a[4], 1) if a[4] else 0.0,
                         "win_pct": round(a[3] / a[2] * 100) if a[2] else None, "pnl": round(a[5], 2)}
                        for b, a in agg.items()]
                rows.sort(key=lambda r: (r["accounts"] > 0, r["avg_pct"], r["pnl"], r["users"]), reverse=True)
                bots[g][key] = rows
    value = {"updated": now.isoformat(), "groups": groups, "stats": stats, "bots": bots}
    _rest("POST", "top_board?on_conflict=key", json={"key": "board", "value": value, "updated_at": now.isoformat()},
          headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})
    return value


def refresh_sync():
    now = datetime.now(timezone.utc)
    best = {g: {k: {} for k, _ in PERIODS} for g in ("forex", "deriv")}
    counts = {}
    pb = read_board() or {}
    prev = pb.get("groups")
    prev_stats = pb.get("stats")
    _stats.clear()
    _allacc.clear()
    _snap_now.clear()
    _snap_load(now)
    _prev_bots.clear()
    _prev_bots.update(pb.get("bots") or {})
    value = None
    for g, fn in (("deriv", _deriv_sync), ("forex", _forex_sync)):
        try:
            if g == "forex":
                counts[g] = fn(best, now, lambda: _build_and_save(best, now, {**counts, "forex": (0, 0)}, prev, prev_stats))
            else:
                counts[g] = fn(best, now)
        except Exception as ex:
            counts[g] = (0, 0)
            print(f"[TOP] {g} group error {type(ex).__name__}: {str(ex)[:120]}")
        value = _build_and_save(best, now, counts, prev, prev_stats)      # saved after each group, so Deriv shows up without waiting for Forex
        gg = value["groups"][g]
        _snap_save(now)
        print(f"[TOP] {g}: {counts[g][0]} read, {counts[g][1]} skipped; 1d={len(gg['1d'])} 7d={len(gg['7d'])} 30d={len(gg['30d'])} 90d={len(gg['90d'])}")
    return value


def read_board():
    r = _get("top_board?key=eq.board&select=value&limit=1")
    v = r[0]["value"] if r else None
    if not v or "groups" not in v:
        v = {"updated": (v or {}).get("updated"), "groups": {g: {k: [] for k, _ in PERIODS} for g in ("forex", "deriv")}}
    try:                                       # groups hidden from the page for now (app_push_state row 'top_hidden', default deriv; empty text shows all)
        h = _get("app_push_state?key=eq.top_hidden&select=value&limit=1")
        v["hidden"] = [x.strip() for x in str(h[0]["value"]).split(",") if x.strip()] if h else ["deriv"]
    except Exception:
        v["hidden"] = ["deriv"]
    return v


def last_post_day():
    r = _get("top_board?key=eq.last_post&select=value&limit=1")
    return (r[0]["value"] or {}).get("day") if r else None


def mark_posted(day):
    _rest("POST", "top_board?on_conflict=key", json={"key": "last_post", "value": {"day": day}},
          headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})


def channel_text(groups):
    """Weekly channel message: the top 3 of Forex and of Deriv over the last 7 days."""
    lines = ["<b>Top performers this week</b>", "Live accounts with the biggest growth over the last 7 days:"]
    for g, title in (("forex", "Forex"),):          # Deriv is left out of the channel post for now (its profits are still too small to show); add ("deriv", "Deriv") back when he says so
        lst = (groups.get(g) or {}).get("7d") or []
        if lst:
            lines += ["", f"<b>{title}</b>"]
            for e in [x for x in lst if x["pnl"] > 0][:3]:
                lines.append(f"{e['rank']}. <b>{e['name']}</b>  +${e['pnl']:,.0f}  ({e['bot']})")
    lines += ["", "Past results are not a promise of future results."]
    return "\n".join(lines)


async def page_handler(request):
    with open(_PAGE, encoding="utf-8") as f:
        return web.Response(text=f.read(), content_type="text/html", headers={"Cache-Control": "no-cache"})


async def api_handler(request):
    import asyncio
    try:
        return web.json_response(await asyncio.to_thread(read_board), headers={"Cache-Control": "public, max-age=120"})
    except Exception as e:
        print(f"[TOP] api error {type(e).__name__}: {str(e)[:100]}")
        return web.json_response({"error": "server"}, status=503)


def register(app):
    app.router.add_get("/top", page_handler)
    app.router.add_get("/leaderboard", page_handler)
    app.router.add_get("/api/nexora/top", api_handler)
