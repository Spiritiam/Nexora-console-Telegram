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
APP_USER_MIN = 9000000000000

_d = {}


def init(sb_headers, supabase_url):
    _d.update(sb_headers=sb_headers, url=supabase_url)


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


def _closed_trades_sync(user_id, start_utc, end_utc):
    """[(closed_at_utc, profit, label)] for finished trades of one user in [start, end)."""
    out = []
    rng = f"closed_at=gte.{_iso(start_utc)}&closed_at=lt.{_iso(end_utc)}"
    rows = _get(f"acct_trade_results?user_id=eq.{user_id}&status=eq.CLOSED&profit=not.is.null&{rng}"
                f"&select=pair,profit,closed_at&order=closed_at.asc&limit=2000")
    for r in rows:
        t = _parse(r.get("closed_at"))
        if t:
            out.append((t, _num(r.get("profit")), str(r.get("pair") or "")[:14]))
    rows = _get(f"auto_copy_trades?user_id=eq.{user_id}&status=eq.CLOSED&profit=not.is.null&{rng}"
                f"&select=symbol,profit,closed_at&order=closed_at.asc&limit=2000")
    for r in rows:
        t = _parse(r.get("closed_at"))
        if t:
            out.append((t, _num(r.get("profit")), str(r.get("symbol") or "")[:14]))
    out.sort(key=lambda x: x[0])
    return out


def _lifetime_sync(user_id):
    """(total closed trades, total wins, first trade datetime)."""
    n = w = 0
    first = None
    for tbl, col in (("acct_trade_results", "closed_at"), ("auto_copy_trades", "closed_at")):
        rows = _get(f"{tbl}?user_id=eq.{user_id}&status=eq.CLOSED&profit=not.is.null&select=profit,{col}&limit=5000")
        for r in rows:
            n += 1
            if _num(r.get("profit")) > 0:
                w += 1
            t = _parse(r.get(col))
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


def month_sync(user_id, ym=None, name=""):
    off = offset_minutes(user_id)
    now_local = datetime.now(timezone.utc) + timedelta(minutes=off)
    ym = ym if (ym and len(ym) == 7 and ym[4] == "-") else now_local.strftime("%Y-%m")
    s_local, e_local, s_utc, e_utc = _month_bounds(ym, off)
    trades = _closed_trades_sync(user_id, s_utc, e_utc)
    days = {}
    for t, p, lab in trades:
        key = (t + timedelta(minutes=off)).strftime("%Y-%m-%d")
        d = days.setdefault(key, {"d": key, "pnl": 0.0, "n": 0, "wins": 0, "trades": []})
        d["pnl"] += p
        d["n"] += 1
        d["wins"] += 1 if p > 0 else 0
        if len(d["trades"]) < 40:
            d["trades"].append({"t": (t + timedelta(minutes=off)).strftime("%H:%M"), "s": lab, "p": round(p, 2)})
    for d in days.values():
        d["pnl"] = round(d["pnl"], 2)
    total = round(sum(d["pnl"] for d in days.values()), 2)
    n_all, _w_all, first = _lifetime_sync(user_id)
    lv = level_key(n_all, first)
    g = _goal_row(user_id) or {}
    target = _num(g.get("goal_target"), 0) if g.get("goal_month") == ym else 0
    nm = name or display_name_sync(user_id)
    return {
        "month": ym, "name": nm, "level": level_label(lv), "level_key": lv,
        "days": sorted(days.values(), key=lambda x: x["d"]),
        "total": total, "trades": sum(d["n"] for d in days.values()), "wins": sum(d["wins"] for d in days.values()),
        "green_days": sum(1 for d in days.values() if d["pnl"] > 0), "red_days": sum(1 for d in days.values() if d["pnl"] < 0),
        "goal": target, "today": now_local.strftime("%Y-%m-%d"),
        "has_any": n_all > 0, "first_day": first.strftime("%Y-%m-%d") if first else None,
    }


def set_goal_sync(user_id, amount):
    off = offset_minutes(user_id)
    ym = (datetime.now(timezone.utc) + timedelta(minutes=off)).strftime("%Y-%m")
    amount = max(0.0, min(float(amount), 1000000.0))
    row = {"user_id": str(user_id), "goal_month": ym, "goal_target": amount, "updated_at": _iso(datetime.now(timezone.utc))}
    r = _rest("POST", "journal_users?on_conflict=user_id", json=row,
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


def register(app, sb_headers, supabase_url):
    init(sb_headers, supabase_url)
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
    lines.append(f"{n} trade{'s' if n != 1 else ''} finished: {wins} won, {losses} lost. Day result: {_money(pnl)}.")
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
    """Users with a finished trade in the last ~30 hours."""
    since = _iso(datetime.now(timezone.utc) - timedelta(hours=30))
    ids = set()
    for tbl in ("acct_trade_results", "auto_copy_trades"):
        rows = _get(f"{tbl}?status=eq.CLOSED&profit=not.is.null&closed_at=gte.{since}&select=user_id&limit=5000")
        ids.update(str(r["user_id"]) for r in rows if r.get("user_id"))
    return ids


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
    todays = _closed_trades_sync(user_id, day_start_utc, day_start_utc + timedelta(days=1))
    if not todays:
        return None
    n_all, w_all, first = _lifetime_sync(user_id)
    m = month_sync(user_id, local.strftime("%Y-%m"))
    lines, first_win_now = build_recap(user_id, m["name"], todays, n_all, w_all, first,
                                       bool(g.get("first_win_done")), m["total"], m["goal"])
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
