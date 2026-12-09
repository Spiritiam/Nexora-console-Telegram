"""Top Performers board: live accounts growing the most over the last 7 and 30 days, by app username or first name only.
Read-only toward the brokers. The figures are worked out every few hours and stored (table top_board), the page only reads them.
Growth % = result of closed trades / balance at the start of the period, with deposits and withdrawals taken out."""
import os
import time
from datetime import datetime, timedelta, timezone

import requests
from aiohttp import web

_d = {}
APP_USER_MIN = 9000000000000
SITE_URL = os.getenv("SITE_URL", "https://spiritfxtradingacademy.com")
BOT_LABELS = {"follow_channel": "Full Signal Coverage", "copy_channel": "Channel Signals Only",
              "aggressive_scalper": "Aggressive Scalper", "flip_sr": "Account Flip", "account_flip": "Account Flip"}
MIN_START_BALANCE = 20.0
MIN_TRADES = 3
_PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "toppers_page.html")


def init(sb_headers, supabase_url, broker_fn, is_demo_fn, tg_name_fn):
    _d.update(h=sb_headers, url=supabase_url, broker=broker_fn, demo=is_demo_fn, tgname=tg_name_fn)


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


def refresh_sync():
    import journal
    now = datetime.now(timezone.utc)
    rows = _get("mt5_auto_trade_accounts?select=user_id,metaapi_account_id,bot_choice,is_active&is_active=eq.true&limit=1000")
    best = {"7d": {}, "30d": {}}
    done = 0
    window_days = 0
    for r in rows:
        ref = str(r.get("metaapi_account_id") or "")
        if not ref.startswith("exness:") or not r.get("bot_choice"):
            continue
        try:
            if _d["demo"](ref) is not False:
                continue                      # demo or unknown: never on the board
            deps, cov = [], []
            tr = journal._exness_account_trades_sync(ref, now - timedelta(days=30), now + timedelta(minutes=1), deposits_out=deps, covered_out=cov)
            oldest = min(cov) if cov else now
            reach = (now - oldest).days + 1          # how many days back Exness let us read for this account
            b = _d["broker"](ref)
            bal = (b.account_info() or {}).get("balance") if b else None
            if bal is None:
                continue
            window_days = max(window_days, reach)
            for key, days in (("7d", 7), ("30d", 30)):
                if reach < days:
                    continue                      # not fully covered: never show a partial period
                since = now - timedelta(days=days)
                win = [x for x in tr if x[0] and x[0] >= since]
                pnl = sum(x[1] for x in win)
                dep = sum(a for t, a in deps if t and t >= since)
                start = float(bal) - pnl - dep
                if len(win) < MIN_TRADES or pnl <= 0 or start < MIN_START_BALANCE:
                    continue
                e = {"uid": str(r["user_id"]), "pct": pnl / start * 100.0, "pnl": pnl, "trades": len(win),
                     "wins": sum(1 for x in win if x[1] > 0), "bot": BOT_LABELS.get(r["bot_choice"], "Auto trading")}
                cur = best[key].get(e["uid"])
                if not cur or e["pct"] > cur["pct"]:
                    best[key][e["uid"]] = e
            done += 1
        except Exception as ex:
            print(f"[TOP] account {ref} error {type(ex).__name__}: {str(ex)[:100]}")
            if "429" in str(ex):
                print("[TOP] Exness rate limit reached: stopping this run, keeping the previous board")
                return None
        time.sleep(1.5)
    out = {}
    for key in ("7d", "30d"):
        lst = sorted(best[key].values(), key=lambda e: e["pct"], reverse=True)
        board = []
        for e in lst:
            nm = _name_for(e["uid"])
            if not nm:
                continue
            board.append({"rank": len(board) + 1, "name": nm, "pct": round(e["pct"], 1), "pnl": round(e["pnl"]),
                          "bot": e["bot"], "trades": e["trades"], "wins": e["wins"]})
            if len(board) >= 20:
                break
        out[key] = board
    value = {"updated": now.isoformat(), "periods": out}
    _rest("POST", "top_board?on_conflict=key", json={"key": "board", "value": value, "updated_at": now.isoformat()},
          headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})
    print(f"[TOP] board refreshed: {done} account(s) read, longest history reached {window_days} day(s), 7d={len(out['7d'])}, 30d={len(out['30d'])}")
    return value


def read_board():
    r = _get("top_board?key=eq.board&select=value&limit=1")
    return r[0]["value"] if r else {"updated": None, "periods": {"7d": [], "30d": []}}


def last_post_day():
    r = _get("top_board?key=eq.last_post&select=value&limit=1")
    return (r[0]["value"] or {}).get("day") if r else None


def mark_posted(day):
    _rest("POST", "top_board?on_conflict=key", json={"key": "last_post", "value": {"day": day}},
          headers={"Prefer": "resolution=merge-duplicates,return=minimal", "Content-Type": "application/json"})


def channel_text(board7):
    lines = ["<b>Top performers this week</b>", "Live accounts with the biggest growth over the last 7 days:", ""]
    for e in board7[:5]:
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
    app.router.add_get("/api/nexora/top", api_handler)
