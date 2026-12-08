"""SpiritFX weekly trading contest (Exness accounts).

Self-contained on purpose: nothing here touches the trading engines. trading_bot.py only
(1) calls register() once, (2) schedules job() every few minutes, (3) hooks the /contest command.

Rules (all editable below / by env):
  * Free to enter. Entry needs: email verified through our Exness partner link (verified_users),
    a real (not demo) Exness account already connected to us, and at least MIN_BALANCE in it.
  * Week = Monday 00:00 UTC to Sunday 23:59:59 UTC. Joining closes JOIN_CLOSES_DAYS days after the Monday.
  * Ranking = growth in %: (realized profit of trades closed since joining + floating profit now)
    divided by the balance saved at the moment of joining. Deposits and withdrawals are never counted,
    because only trade results are added up.
  * Prizes only for entries that traded at least MIN_LOTS lots (closed) during the week.
  * Balance under MIN_BALANCE during the week = out for that week.
  * 1st place PRIZE1, 2nd place PRIZE2, paid by hand in USDT. Ties: more lots traded wins.
"""
import asyncio
import html as _html
import json
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import requests
from aiohttp import web

MIN_BALANCE = float(os.getenv("CONTEST_MIN_BALANCE", "100"))
MIN_LOTS = float(os.getenv("CONTEST_MIN_LOTS", "1"))
PRIZE1 = float(os.getenv("CONTEST_PRIZE1", "100"))
PRIZE2 = float(os.getenv("CONTEST_PRIZE2", "50"))
JOIN_CLOSES_DAYS = float(os.getenv("CONTEST_JOIN_CLOSES_DAYS", "4"))   # Monday 00:00 + 4 days = Friday 00:00 UTC
REFRESH_SECONDS = int(os.getenv("CONTEST_REFRESH_SECONDS", "600"))
ENABLED = os.getenv("CONTEST_ENABLED", "1") != "0"
BOT_LINK = os.getenv("CONTEST_BOT_LINK", "https://t.me/NexoraConsoleBot?start=contest")

_d = {}   # dependencies given by trading_bot.register()


def init(sb_headers, supabase_url, broker_fn, is_demo_fn, is_exness_fn):
    _d.update(sb_headers=sb_headers, url=supabase_url, broker=broker_fn, is_demo=is_demo_fn, is_exness=is_exness_fn)


# --------------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------------
def _now():
    return datetime.now(timezone.utc)


def _num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def week_start_of(dt=None):
    dt = dt or _now()
    d = (dt - timedelta(days=dt.weekday())).date()
    return d


def week_bounds(ws):
    start = datetime(ws.year, ws.month, ws.day, tzinfo=timezone.utc)
    return start, start + timedelta(days=7), start + timedelta(days=JOIN_CLOSES_DAYS)


def _rest(method, path, **kw):
    r = requests.request(method, f"{_d['url']}/rest/v1/{path}", headers={**_d["sb_headers"](), **kw.pop("headers", {})},
                         timeout=15, **kw)
    return r


def _get(path):
    r = _rest("GET", path)
    if r.status_code != 200:
        raise RuntimeError(f"db {r.status_code}: {r.text[:200]}")
    return r.json()


def _short_name(raw):
    """First name + first letter of the next word: 'Chidi Okafor' -> 'Chidi O.'"""
    parts = [p for p in "".join(c if c.isprintable() else " " for c in (raw or "")).split() if p]
    if not parts:
        return "Trader"
    first = parts[0][:14]
    if len(parts) > 1 and parts[1][:1].isalpha():
        return f"{first} {parts[1][:1].upper()}."
    return first


# --------------------------------------------------------------------------------------------
# Weeks
# --------------------------------------------------------------------------------------------
def ensure_week_sync(ws=None):
    ws = ws or week_start_of()
    _, end, _ = week_bounds(ws)
    rows = _get(f"contest_weeks?week_start=eq.{ws.isoformat()}&select=*")
    if rows:
        return rows[0]
    r = _rest("POST", "contest_weeks", json={"week_start": ws.isoformat(), "ends_at": end.isoformat(),
                                             "prize1": PRIZE1, "prize2": PRIZE2},
              headers={"Prefer": "resolution=ignore-duplicates,return=representation"})
    if r.status_code not in (200, 201):
        raise RuntimeError(f"db {r.status_code}: {r.text[:200]}")
    rows = _get(f"contest_weeks?week_start=eq.{ws.isoformat()}&select=*")
    return rows[0]


def _entries_sync(ws):
    return _get(f"contest_entries?week_start=eq.{ws.isoformat()}&select=*&order=growth_pct.desc")


def _prize_eligible(e):
    return e.get("status") == "active" and _num(e.get("lots")) >= MIN_LOTS and int(e.get("trades") or 0) >= 1


def _ranked(entries):
    """Active entries first, best growth on top (ties: more lots), out entries last."""
    act = [e for e in entries if e.get("status") == "active"]
    out = [e for e in entries if e.get("status") != "active"]
    act.sort(key=lambda e: (-_num(e.get("growth_pct")), -_num(e.get("lots"))))
    return act + out


# --------------------------------------------------------------------------------------------
# Exness reads
# --------------------------------------------------------------------------------------------
def _read_account_sync(account_ref):
    b = _d["broker"](account_ref)
    if b is None:
        raise RuntimeError("Exness connection not found")
    return b.account_info()


def _read_deals_sync(account_ref, since):
    """(realized_profit, lots_closed, trades_closed) for deals since `since`. Only deals that belong to a
    position are counted, so deposits and withdrawals can never be mistaken for trading profit."""
    b = _d["broker"](account_ref)
    if b is None:
        raise RuntimeError("Exness connection not found")
    now = _now()
    q = urlencode({"from": since.strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "to": (now + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), "limit": 500})
    code, d = b._call("GET", f"/v1/history/accounts/{b.account_id}/deals?{q}")
    if code != 200 or not isinstance(d, dict):
        raise RuntimeError(f"deals HTTP {code}")
    items = d.get("items") or d.get("deals") or []
    if len(items) >= 500:
        print(f"[CONTEST] warning: 500 deals returned for {account_ref}, older ones may be cut")
    realized = lots = 0.0
    trades = 0
    for x in items:
        pid = str(x.get("position_id") or "").strip()
        if not pid or pid in ("0", "None"):
            continue
        realized += _num(x.get("profit")) + _num(x.get("commission")) + _num(x.get("swap"))
        if str(x.get("type")).lower() == "close":
            lots += _num(x.get("volume") or x.get("lots") or x.get("quantity"))
            trades += 1
    return round(realized, 2), round(lots, 2), trades


# --------------------------------------------------------------------------------------------
# Join
# --------------------------------------------------------------------------------------------
def _account_row_sync(user_id):
    rows = _get(f"mt5_auto_trade_accounts?user_id=eq.{user_id}&select=account_number,metaapi_account_id&limit=1")
    return rows[0] if rows else None


def _verified_sync(user_id):
    rows = _get(f"verified_users?user_id=eq.{user_id}&select=email&limit=1")
    return bool(rows and rows[0].get("email") and "@" in rows[0]["email"])


def join_sync(user_id, display_name):
    """-> (ok, code, message). Codes: closed, not_verified, no_account, demo, low_balance, taken, error, ok."""
    if not ENABLED:
        return False, "closed", "The contest is not running right now."
    try:
        ws = week_start_of()
        wk = ensure_week_sync(ws)
        _, end, join_close = week_bounds(ws)
        if _now() >= join_close or wk.get("status") != "open":
            return False, "closed", "Joining for this week is closed. The next contest starts Monday."
        existing = _get(f"contest_entries?week_start=eq.{ws.isoformat()}&user_id=eq.{user_id}&select=id,status&limit=1")
        if existing:
            return True, "already", "You are already in this week's contest."
        if not _verified_sync(user_id):
            return False, "not_verified", ("Your Exness account must be opened through the SpiritFX link and verified "
                                           "first.")
        row = _account_row_sync(user_id)
        ref = (row or {}).get("metaapi_account_id")
        if not row or not ref or not _d["is_exness"](ref):
            return False, "no_account", "Connect your Exness account first, then come back and join."
        if _d["is_demo"](ref) is True:
            return False, "demo", "Demo accounts cannot enter. Use your real Exness account."
        info = _read_account_sync(ref)
        bal = info.get("balance")
        if bal is None:
            return False, "error", "Could not read your Exness balance right now. Try again in a minute."
        if bal < MIN_BALANCE:
            return False, "low_balance", f"You need at least ${MIN_BALANCE:,.0f} in the account to enter."
        acct = str(row.get("account_number") or ref)
        clash = _get(f"contest_entries?week_start=eq.{ws.isoformat()}&account_ref=eq.{ref}&select=id&limit=1")
        if clash:
            return False, "taken", "This Exness account is already entered by another user."
        r = _rest("POST", "contest_entries", json={
            "week_start": ws.isoformat(), "user_id": user_id, "account_ref": ref, "account_number": acct,
            "display_name": _short_name(display_name), "start_balance": round(bal, 2), "balance": round(bal, 2),
            "updated_at": _now().isoformat()})
        if r.status_code not in (200, 201):
            return False, "error", "Could not save your entry. Try again."
        return True, "ok", "You're in! Trade as usual. The leaderboard updates every few minutes."
    except Exception as e:
        print(f"[CONTEST] join error {type(e).__name__}: {e}")
        return False, "error", "Something went wrong. Try again in a minute."


# --------------------------------------------------------------------------------------------
# Refresh and finish
# --------------------------------------------------------------------------------------------
def refresh_entry_sync(e):
    try:
        joined = datetime.fromisoformat(str(e["joined_at"]).replace("Z", "+00:00"))
        info = _read_account_sync(e["account_ref"])
        bal, eq = info.get("balance"), info.get("equity")
        if bal is None:
            return
        realized, lots, trades = _read_deals_sync(e["account_ref"], joined)
        floating = round((eq - bal), 2) if eq is not None else 0.0
        start = _num(e["start_balance"], 1.0) or 1.0
        growth = round((realized + floating) / start * 100.0, 2)
        upd = {"balance": round(bal, 2), "realized": realized, "floating": floating, "lots": lots,
               "trades": trades, "growth_pct": growth, "updated_at": _now().isoformat()}
        if bal < MIN_BALANCE and e.get("status") == "active":
            upd.update({"status": "out", "out_reason": f"balance under ${MIN_BALANCE:,.0f}"})
        _rest("PATCH", f"contest_entries?id=eq.{e['id']}", json=upd)
    except Exception as ex:
        print(f"[CONTEST] refresh {e.get('account_number')}: {type(ex).__name__}: {str(ex)[:120]}")


def finalize_sync(ws_row):
    """Pick the winners of a finished week. -> list of winners (maybe empty)."""
    ws = datetime.fromisoformat(ws_row["week_start"]).date() if isinstance(ws_row["week_start"], str) else ws_row["week_start"]
    entries = _entries_sync(ws)
    elig = [e for e in _ranked(entries) if _prize_eligible(e) and _num(e.get("growth_pct")) > 0]
    prizes = [_num(ws_row.get("prize1"), PRIZE1), _num(ws_row.get("prize2"), PRIZE2)]
    winners = []
    for i, e in enumerate(elig[:2]):
        winners.append({"place": i + 1, "prize": prizes[i], "user_id": e["user_id"], "name": e["display_name"],
                        "account": e["account_number"], "growth_pct": _num(e["growth_pct"]), "lots": _num(e["lots"])})
    _rest("PATCH", f"contest_weeks?week_start=eq.{ws.isoformat()}",
          json={"status": "final", "winners": winners, "finalized_at": _now().isoformat()})
    return winners


async def job(context):
    """Scheduled every REFRESH_SECONDS: close finished weeks, refresh the open one."""
    if not ENABLED:
        return
    try:
        await asyncio.to_thread(ensure_week_sync)
        old = await asyncio.to_thread(lambda: _get(
            f"contest_weeks?status=eq.open&ends_at=lt.{_now().strftime('%Y-%m-%dT%H:%M:%SZ')}&select=*"))
        for w in old:
            # last refresh so the final numbers are as late as possible
            ws = datetime.fromisoformat(w["week_start"]).date()
            for e in await asyncio.to_thread(_entries_sync, ws):
                if e.get("status") == "active":
                    await asyncio.to_thread(refresh_entry_sync, e)
                    await asyncio.sleep(0.6)
            winners = await asyncio.to_thread(finalize_sync, w)
            await _announce(context, w, winners)
        ws = week_start_of()
        for e in await asyncio.to_thread(_entries_sync, ws):
            if e.get("status") == "active":
                await asyncio.to_thread(refresh_entry_sync, e)
                await asyncio.sleep(0.6)
    except Exception as ex:
        print(f"[CONTEST] job error {type(ex).__name__}: {ex}")


async def _announce(context, w, winners):
    admin = os.getenv("ADMIN_USER_ID")
    lines = [f"🏆 Contest week of {w['week_start']} finished."]
    if not winners:
        lines.append("No winner this week (nobody reached the minimum lots with a positive result).")
    for x in winners:
        lines.append(f"{x['place']}. {x['name']} · account {x['account']} · {x['growth_pct']:+.2f}% · "
                     f"{x['lots']:.2f} lots · pay ${x['prize']:,.0f} USDT")
    if admin:
        try:
            await context.bot.send_message(chat_id=int(admin), text="\n".join(lines))
        except Exception as ex:
            print(f"[CONTEST] admin notify failed: {type(ex).__name__}")
    for x in winners:
        try:
            await context.bot.send_message(
                chat_id=int(x["user_id"]),
                text=(f"🏆 Congratulations! You came {'1st' if x['place'] == 1 else '2nd'} in this week's SpiritFX "
                      f"Trading Contest with {x['growth_pct']:+.2f}%.\nYour prize is ${x['prize']:,.0f}. "
                      f"We will contact you to pay it in USDT."))
        except Exception:
            pass   # app-only users have no Telegram chat; admin list above covers them


# --------------------------------------------------------------------------------------------
# What users see
# --------------------------------------------------------------------------------------------
def state_sync(user_id=None):
    ws = week_start_of()
    wk = ensure_week_sync(ws)
    start, end, join_close = week_bounds(ws)
    entries = _ranked(_entries_sync(ws))
    elig = [e for e in entries if _prize_eligible(e) and _num(e.get("growth_pct")) > 0]
    top_ids = {e["user_id"]: i + 1 for i, e in enumerate(elig[:2])}
    board = []
    for i, e in enumerate(entries):
        board.append({"rank": i + 1 if e["status"] == "active" else None, "name": e["display_name"],
                      "growth_pct": _num(e["growth_pct"]), "trades": int(e.get("trades") or 0),
                      "lots": round(_num(e.get("lots")), 2), "prize_place": top_ids.get(e["user_id"]),
                      "out": e["status"] != "active", "me": bool(user_id and e["user_id"] == user_id)})
    out = {"enabled": ENABLED, "week_start": ws.isoformat(), "ends_at": end.isoformat(),
           "join_closes_at": join_close.isoformat(), "can_join": _now() < join_close,
           "prize1": _num(wk.get("prize1"), PRIZE1), "prize2": _num(wk.get("prize2"), PRIZE2),
           "min_balance": MIN_BALANCE, "min_lots": MIN_LOTS, "entries": len(entries), "board": board[:50],
           "updated": _now().isoformat()}
    last = _get("contest_weeks?status=eq.final&select=week_start,winners&order=week_start.desc&limit=4")
    out["past_winners"] = [{"week_start": w["week_start"],
                            "winners": [{k: x.get(k) for k in ("place", "prize", "name", "growth_pct")}
                                        for x in (w.get("winners") or [])]} for w in last]
    if user_id:
        mine = next((e for e in entries if e["user_id"] == user_id), None)
        out["joined"] = bool(mine)
        if mine:
            out["me"] = {"status": mine["status"], "out_reason": mine.get("out_reason"),
                         "growth_pct": _num(mine["growth_pct"]), "lots": round(_num(mine["lots"]), 2),
                         "trades": int(mine.get("trades") or 0), "start_balance": _num(mine["start_balance"]),
                         "account": str(mine.get("account_number") or "")[-4:],
                         "rank": (entries.index(mine) + 1) if mine["status"] == "active" else None,
                         "prize_ready": _prize_eligible(mine)}
    return out


def telegram_text(st):
    ends = datetime.fromisoformat(st["ends_at"])
    left = max(0, int((ends - _now()).total_seconds()))
    lines = ["🏆 <b>SpiritFX Weekly Trading Contest</b>",
             f"1st place <b>${st['prize1']:,.0f}</b> · 2nd place <b>${st['prize2']:,.0f}</b>",
             f"Ends in {left // 86400}d {left % 86400 // 3600}h · {st['entries']} trader(s) in", ""]
    if st.get("joined") and st.get("me"):
        m = st["me"]
        if m["status"] == "active":
            lines.append(f"You: <b>{m['growth_pct']:+.2f}%</b> · rank {m['rank']} · {m['lots']:.2f} lots"
                         + ("" if m["prize_ready"] else f"\n(Trade at least {st['min_lots']:.0f} lot to be eligible for a prize.)"))
        else:
            lines.append(f"You are out this week ({m.get('out_reason') or 'rules'}).")
        lines.append("")
    medals = {1: "🥇", 2: "🥈"}
    shown = 0
    for b in st["board"]:
        if b["out"] or shown >= 10:
            continue
        shown += 1
        lines.append(f"{medals.get(b['prize_place'], str(b['rank']) + '.')} {_html.escape(b['name'])}"
                     f"{' (you)' if b['me'] else ''} — {b['growth_pct']:+.2f}%")
    if not shown:
        lines.append("Nobody has joined yet. Be the first!")
    lines += ["", f"Free to enter · Exness account opened through SpiritFX · at least ${st['min_balance']:,.0f} in the account · "
                  "ranked by account growth in %. Official rules apply."]
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------
# Web page + public JSON
# --------------------------------------------------------------------------------------------
async def state_handler(request):
    try:
        st = await asyncio.to_thread(state_sync, None)
        for b in st["board"]:
            b["me"] = False
        return web.json_response(st, headers={"Cache-Control": "public, max-age=30", "Access-Control-Allow-Origin": "*"})
    except Exception as e:
        print(f"[CONTEST] state error {type(e).__name__}: {e}")
        return web.json_response({"error": "server"}, status=503)


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SpiritFX Weekly Trading Contest</title><style>
*{box-sizing:border-box;margin:0;padding:0}body{background:#121416;color:#f2f3f1;font-family:"Helvetica Neue",Arial,sans-serif;line-height:1.4}
.w{max-width:560px;margin:0 auto;padding:22px 18px 60px}.logo{font-weight:800;letter-spacing:1px;font-size:15px}.logo b:nth-child(2){color:#2fbf5b}.logo b:nth-child(3){color:#e0443a}
.sub{color:#9aa0a6;font-size:14px}h1{font-size:30px;line-height:1.1;margin:8px 0 6px}
.timer{display:flex;gap:8px;margin:18px 0}.timer div{flex:1;background:#1c1f22;border-radius:12px;padding:10px 0;text-align:center}
.timer b{display:block;font-size:24px}.timer span{font-size:11px;color:#8a9097}
.prize{display:flex;gap:10px}.p1,.p2{border-radius:18px;padding:16px 14px}.p1{flex:1.25;background:linear-gradient(160deg,#1f8f43,#14552a)}
.p2{flex:1;background:#1c1f22;border:1px solid #2c3034}.rk{font-size:12px;letter-spacing:.5px;opacity:.85}.amt{font-size:46px;font-weight:800;line-height:1.05;margin-top:4px}
.p2 .amt{font-size:36px;color:#dfe2dd}.tag{font-size:12px;margin-top:6px;opacity:.9}
.rules{margin:18px 0;display:grid;gap:8px}.rule{display:flex;gap:10px;align-items:center;background:#181b1d;border-radius:12px;padding:11px 12px;font-size:14px}
.dot{width:22px;height:22px;border-radius:50%;background:#2fbf5b;color:#06210f;font-weight:800;font-size:13px;display:flex;align-items:center;justify-content:center;flex:none}
.btn{display:block;background:#2fbf5b;color:#06210f;text-align:center;font-weight:800;font-size:17px;padding:16px;border-radius:16px;text-decoration:none;margin:16px 0}
h2{font-size:20px;margin:26px 0 10px}.row{display:flex;align-items:center;gap:12px;padding:11px 12px;border-radius:12px;margin-bottom:6px;background:#181b1d}
.n{width:26px;font-weight:800;font-size:16px;color:#8a9097}.nm{flex:1;font-size:15px;font-weight:600}.nm small{display:block;font-weight:400;color:#7d838a;font-size:11.5px}
.g{font-weight:800;font-size:16px;color:#2fbf5b}.g.neg{color:#e0443a}.top1{background:linear-gradient(90deg,#17492a,#181b1d)}.top1 .n{color:#2fbf5b}.top2{background:linear-gradient(90deg,#26292c,#181b1d)}.top2 .n{color:#dfe2dd}
.pz{font-size:11px;background:#2fbf5b;color:#06210f;border-radius:6px;padding:2px 6px;font-weight:800;margin-left:6px}.pz.s{background:#cfd3cc}
.fine{font-size:11.5px;color:#767c82;text-align:center;margin-top:22px}
</style></head><body><div class="w">
<div class="logo"><b>SPIRIT</b><b>F</b><b>X</b></div>
<div class="sub" id="wk">Weekly contest</div><h1>Weekly Trading Contest</h1>
<div class="sub">Grow your Exness account the most this week.</div>
<div class="timer"><div><b id="d">--</b><span>days</span></div><div><b id="h">--</b><span>hours</span></div><div><b id="m">--</b><span>min</span></div><div><b id="s">--</b><span>sec</span></div></div>
<div class="prize"><div class="p1"><div class="rk">1st PLACE</div><div class="amt" id="p1">$100</div><div class="tag">paid in USDT</div></div>
<div class="p2"><div class="rk">2nd PLACE</div><div class="amt" id="p2">$50</div></div></div>
<div class="rules"><div class="rule"><span class="dot">✓</span>Free to enter</div>
<div class="rule"><span class="dot">✓</span>Exness account opened through SpiritFX</div>
<div class="rule"><span class="dot">✓</span><span id="r3">At least $100 in the account</span></div>
<div class="rule"><span class="dot">✓</span>Ranked by account growth in %</div>
<div class="rule"><span class="dot">✓</span><span id="r5">Trade at least 1 lot to be eligible for a prize</span></div></div>
<a class="btn" href="__BOT__">Join this week's contest</a>
<h2>Leaderboard</h2><div id="board"><div class="sub">Loading…</div></div>
<h2>Past winners</h2><div id="past"><div class="sub">Loading…</div></div>
<div class="fine">Official rules apply. Deposits and withdrawals do not count as growth. Apple is not a sponsor of this contest.</div>
</div><script>
let ends=null;function tick(){if(!ends)return;let s=Math.max(0,Math.floor((ends-Date.now())/1000));
d.textContent=String(Math.floor(s/86400)).padStart(2,'0');h.textContent=String(Math.floor(s%86400/3600)).padStart(2,'0');
m.textContent=String(Math.floor(s%3600/60)).padStart(2,'0');document.getElementById('s').textContent=String(s%60).padStart(2,'0')}
const esc=t=>String(t).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function load(){try{const r=await fetch('/api/contest/state');const j=await r.json();if(j.error)throw 0;
ends=new Date(j.ends_at).getTime();wk.textContent='Week of '+j.week_start;p1.textContent='$'+j.prize1;p2.textContent='$'+j.prize2;
r3.textContent='At least $'+j.min_balance+' in the account';r5.textContent='Trade at least '+j.min_lots+' lot to be eligible for a prize';
const b=j.board.filter(x=>!x.out);board.innerHTML=b.length?b.map(x=>`<div class="row ${x.prize_place==1?'top1':x.prize_place==2?'top2':''}"><span class="n">${x.rank}</span><span class="nm">${esc(x.name)}${x.prize_place?`<span class="pz ${x.prize_place==2?'s':''}">$${x.prize_place==1?j.prize1:j.prize2}</span>`:''}<small>${x.trades} trade${x.trades==1?'':'s'} · ${x.lots} lots</small></span><span class="g ${x.growth_pct<0?'neg':''}">${x.growth_pct>=0?'+':''}${x.growth_pct.toFixed(2)}%</span></div>`).join(''):'<div class="sub">Nobody has joined yet. Be the first!</div>';
past.innerHTML=j.past_winners.length?j.past_winners.map(w=>`<div class="row"><span class="nm">Week of ${w.week_start}<small>${w.winners.length?w.winners.map(x=>`${x.place==1?'🥇':'🥈'} ${esc(x.name)} ${x.growth_pct>=0?'+':''}${x.growth_pct}%`).join(' · '):'No winner'}</small></span></div>`).join(''):'<div class="sub">The first winners will appear here on Monday.</div>'}catch(e){board.innerHTML='<div class="sub">Could not load. Refresh in a minute.</div>'}}
load();setInterval(load,60000);setInterval(tick,1000);
</script></body></html>"""


async def page_handler(request):
    return web.Response(text=PAGE.replace("__BOT__", BOT_LINK), content_type="text/html",
                        headers={"Cache-Control": "no-cache"})


def register(app, sb_headers, supabase_url, broker_fn, is_demo_fn, is_exness_fn):
    init(sb_headers, supabase_url, broker_fn, is_demo_fn, is_exness_fn)
    app.router.add_get("/contest", page_handler)
    app.router.add_get("/api/contest/state", state_handler)


# --------------------------------------------------------------------------------------------
# Admin: look at what Exness really returns for a user's deals (to confirm field names)
# --------------------------------------------------------------------------------------------
def probe_sync(user_id):
    row = _account_row_sync(user_id)
    ref = (row or {}).get("metaapi_account_id")
    if not ref:
        return "No Exness account on that user."
    b = _d["broker"](ref)
    now = _now()
    q = urlencode({"from": (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "to": (now + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), "limit": 5})
    code, d = b._call("GET", f"/v1/history/accounts/{b.account_id}/deals?{q}")
    return f"info={b.account_info()}\nHTTP {code}\n{json.dumps(d, default=str)[:1800]}"
