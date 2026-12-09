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
BOT_LABELS = {"follow_channel": "Full Signal Coverage", "copy_channel": "Channel Signals Only",
              "aggressive_scalper": "Aggressive Scalper", "aggressive": "Aggressive Scalper",
              "flip_sr": "Account Flip", "account_flip": "Account Flip"}
PERIODS = (("7d", 7), ("14d", 14))
MIN_START_BALANCE = 20.0
MIN_TRADES = 3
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


def _name_for(uid):
    """App users: their app username. Telegram users: first name only (never a full name)."""
    uid = str(uid)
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
                    return _first_word(p[0].get("display_name"))
            return ""
        return _first_word(_d["tgname"](uid))
    except Exception:
        return ""


def _num(v):
    try:
        if isinstance(v, dict):
            v = v.get("amount")
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _add(best, group, key, uid, pnl, trades, wins, start, bot):
    if trades < MIN_TRADES or pnl <= 0 or start < MIN_START_BALANCE:
        return
    e = {"uid": str(uid), "pct": pnl / start * 100.0, "pnl": pnl, "trades": trades, "wins": wins, "bot": bot}
    cur = best[group][key].get(e["uid"])
    if not cur or e["pct"] > cur["pct"]:
        best[group][key][e["uid"]] = e


def _forex_sync(best, now):
    """Exness live accounts (PrimeXBT joins once its own history has built up). One request per 7 days of history per account,
    spaced out, and an account that is busy is simply skipped this round."""
    import journal
    rows = _get("mt5_auto_trade_accounts?select=user_id,metaapi_account_id,bot_choice,is_active&is_active=eq.true&limit=1000")
    done = busy = 0
    for r in rows:
        ref = str(r.get("metaapi_account_id") or "")
        if not ref.startswith("exness:") or not r.get("bot_choice"):
            continue
        try:
            if _d["demo"](ref) is not False:
                continue                      # demo or unknown: never on the board
            deps, cov = [], []
            tr = journal._exness_account_trades_sync(ref, now - timedelta(days=14), now + timedelta(minutes=1),
                                                     deposits_out=deps, covered_out=cov)
            reach = (now - min(cov)).days + 1 if cov else 0
            b = _d["broker"](ref)
            bal = (b.account_info() or {}).get("balance") if b else None
            if bal is None:
                continue
            for key, days in PERIODS:
                if reach < days:
                    continue                  # not fully covered: never show a partial period
                since = now - timedelta(days=days)
                win = [x for x in tr if x[0] and x[0] >= since]
                pnl = sum(x[1] for x in win)
                dep = sum(a for t, a in deps if t and t >= since)
                _add(best, "forex", key, r["user_id"], pnl, len(win), sum(1 for x in win if x[1] > 0),
                     float(bal) - pnl - dep, BOT_LABELS.get(r["bot_choice"], "Auto trading"))
            done += 1
        except Exception as ex:
            busy += 1
            print(f"[TOP] Forex account {ref} skipped: {type(ex).__name__}: {str(ex)[:80]}")
        time.sleep(4)
    return done, busy


def _deriv_sync(best, now):
    """Deriv: results come from our own trade records (auto_copy_trades), no broker history needed.
    Only users who finished the period in profit get a balance lookup."""
    since14 = (now - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = _get(f"auto_copy_trades?status=eq.CLOSED&profit=not.is.null&closed_at=gte.{since14}&select=user_id,profit,closed_at&limit=10000")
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
            since = now - timedelta(days=days)
            win = [p for t, p in tr if t >= since]
            wins_by[key] = (sum(win), len(win), sum(1 for p in win if p > 0))
        if not any(v[0] > 0 and v[1] >= MIN_TRADES for v in wins_by.values()):
            continue
        bal = _d["derivbal"](uid) if _d.get("derivbal") else None
        if bal is None:
            continue                          # not connected, demo, or Deriv busy
        try:
            acct = _get(f"deriv_accounts?user_id=eq.{uid}&select=deriv_bot_choice&limit=1")
            bot = BOT_LABELS.get((acct[0] if acct else {}).get("deriv_bot_choice"), "Auto trading")
        except Exception:
            bot = "Auto trading"
        for key, (pnl, n, w) in wins_by.items():
            _add(best, "deriv", key, uid, pnl, n, w, float(bal) - pnl, bot)
        done += 1
    return done, 0


def _build_and_save(best, now, counts, prev):
    groups = {}
    for g in best:
        if g not in counts:
            groups[g] = (prev or {}).get(g) or {k: [] for k, _ in PERIODS}   # not read yet this round: keep the last result
            continue
        groups[g] = {}
        for key, _ in PERIODS:
            lst = sorted(best[g][key].values(), key=lambda e: e["pct"], reverse=True)
            board = []
            for e in lst:
                nm = _name_for(e["uid"])
                if not nm:
                    continue
                board.append({"rank": len(board) + 1, "name": nm, "pct": round(e["pct"], 1), "pnl": round(e["pnl"]),
                              "bot": e["bot"], "trades": e["trades"], "wins": e["wins"]})
                if len(board) >= 20:
                    break
            groups[g][key] = board
    value = {"updated": now.isoformat(), "groups": groups}
    _rest("POST", "top_board?on_conflict=key", json={"key": "board", "value": value, "updated_at": now.isoformat()},
          headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})
    return value


def refresh_sync():
    now = datetime.now(timezone.utc)
    best = {g: {k: {} for k, _ in PERIODS} for g in ("forex", "deriv")}
    counts = {}
    prev = (read_board() or {}).get("groups")
    value = None
    for g, fn in (("deriv", _deriv_sync), ("forex", _forex_sync)):
        try:
            counts[g] = fn(best, now)
        except Exception as ex:
            counts[g] = (0, 0)
            print(f"[TOP] {g} group error {type(ex).__name__}: {str(ex)[:120]}")
        value = _build_and_save(best, now, counts, prev)      # saved after each group, so Deriv shows up without waiting for Forex
        gg = value["groups"][g]
        print(f"[TOP] {g}: {counts[g][0]} read, {counts[g][1]} skipped; 7d={len(gg['7d'])} 14d={len(gg['14d'])}")
    return value


def read_board():
    r = _get("top_board?key=eq.board&select=value&limit=1")
    v = r[0]["value"] if r else None
    if not v or "groups" not in v:
        return {"updated": (v or {}).get("updated"), "groups": {"forex": {"7d": [], "14d": []}, "deriv": {"7d": [], "14d": []}}}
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
    for g, title in (("forex", "Forex"), ("deriv", "Deriv")):
        lst = (groups.get(g) or {}).get("7d") or []
        if lst:
            lines += ["", f"<b>{title}</b>"]
            for e in lst[:3]:
                lines.append(f"{e['rank']}. <b>{e['name']}</b>  +{e['pct']}%  ({e['bot']})")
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
