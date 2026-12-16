"""SpiritFX Academy course list served from our own server (Supabase), instead of spiritfx.org.

Tables: sfx_courses (one row per tutor playlist) and sfx_course_videos (cached lectures).
Lectures, tutor name and picture are pulled from YouTube with YOUTUBE_API_KEY and refreshed
in the background. Public endpoints (no login), shaped like the app's existing course models:
  GET /api/public/courses?lvl=Beginner|Advanced|Robot|It|Crypto
  GET /api/public/courses/{cid}/videos
"""
import os
import re
import json
import asyncio
import threading
import time
import traceback
from datetime import datetime, timezone, timedelta

import requests
from aiohttp import web

YT_KEY = os.getenv("YOUTUBE_API_KEY", "").strip()
RESYNC_HOURS = 12
_deps = {}


def _sb(path, method="GET", body=None, prefer=None):
    h = dict(_deps["sb_headers"]())
    if prefer:
        h["Prefer"] = prefer
    url = f"{_deps['supabase_url']}/rest/v1/{path}"
    r = requests.request(method, url, headers=h, data=json.dumps(body) if body is not None else None, timeout=20)
    try:
        return r.status_code, (r.json() if r.text else None)
    except Exception:
        return r.status_code, None


def _j(data, status=200, max_age=60):
    return web.json_response(data, status=status, headers={"Access-Control-Allow-Origin": "*", "Cache-Control": f"public, max-age={max_age}"})


async def courses_handler(request):
    lvl = request.query.get("lvl", "").strip()
    if lvl not in ("Beginner", "Advanced", "Robot", "It", "Crypto"):
        return _j([])
    st, rows = await asyncio.to_thread(
        _sb, f"sfx_courses?lvl=eq.{lvl}&active=eq.true&video_count=gt.0&select=*&order=sort.asc,created_at.asc")
    if st != 200 or not isinstance(rows, list):
        return _j([])
    out = []
    for r in rows:
        out.append({
            "courseId": r["course_id"], "title": r["title"], "creatorId": r["course_id"],
            "tutor": r["tutor"], "videoCount": str(r["video_count"]), "lvl": r["lvl"],
            "playlistId": r["playlist_id"], "language": r["language"], "descr": r["descr"],
            "img": r["img"], "telegram": "", "youtube": r.get("channel_url") or "", "x": "", "instagram": "",
            "datetime": r.get("created_at") or "", "region": r.get("region") or "",
        })
    return _j(out)


LVLS = ("Beginner", "Advanced", "Robot", "It", "Crypto")


async def mirror_handler(request):
    """The app posts the course list it got from spiritfx.org. New playlists are saved here switched OFF (active=false);
    nothing shows until we switch them on. Playlist ids already known are skipped, and only a few are taken per call."""
    try:
        body = await request.json()
    except Exception:
        return _j({"ok": False}, 400, 0)
    items = body.get("items") if isinstance(body, dict) else None
    if not isinstance(items, list):
        return _j({"ok": False}, 400, 0)
    st, existing = await asyncio.to_thread(_sb, "sfx_courses?select=course_id,playlist_id&limit=3000")
    if st != 200 or not isinstance(existing, list):
        return _j({"ok": False}, 502, 0)
    have_pl = {str(r.get("playlist_id")) for r in existing}
    pending = sum(1 for r in existing if str(r.get("course_id", "")).startswith("nx_lg"))
    added = 0
    for it in items[:60]:
        if pending + added >= 400 or not isinstance(it, dict):
            break
        pl = str(it.get("playlistId") or "").strip()
        lvl = str(it.get("lvl") or "").strip()
        cid = re.sub(r"[^A-Za-z0-9]", "", str(it.get("courseId") or ""))[:40]
        if not cid or lvl not in LVLS or pl in have_pl or not re.fullmatch(r"[A-Za-z0-9_-]{10,60}", pl):
            continue
        row = {"course_id": "nx_lg" + cid, "lvl": lvl, "title": str(it.get("title") or "")[:160],
               "tutor": str(it.get("tutor") or "")[:120], "language": (str(it.get("language") or "English"))[:40],
               "descr": str(it.get("descr") or "")[:600], "img": str(it.get("img") or "")[:400],
               "playlist_id": pl, "sort": 200, "active": False}
        st2, _ = await asyncio.to_thread(_sb, "sfx_courses", "POST", [row], "return=minimal")
        if st2 in (200, 201):
            added += 1
            have_pl.add(pl)
    return _j({"ok": True, "added": added}, 200, 0)


async def videos_handler(request):
    cid = request.match_info["cid"]
    if not cid.replace("_", "").replace("-", "").isalnum():
        return _j([])
    st, rows = await asyncio.to_thread(
        _sb, f"sfx_course_videos?course_id=eq.{cid}&select=sn,title,video_id&order=sn.asc")
    if st != 200 or not isinstance(rows, list):
        return _j([])
    return _j([{"sn": str(r["sn"]), "courseId": cid, "title": r["title"], "videoId": r["video_id"], "datetime": ""} for r in rows])


async def status_handler(request):
    st, rows = await asyncio.to_thread(_sb, "sfx_status?active=eq.true&select=*&order=sort.asc,created_at.asc")
    if st != 200 or not isinstance(rows, list):
        return _j([])
    return _j([{"statusId": str(r["id"]), "seen": "false", "mediaType": r["media_type"], "url": r["url"],
                "caption": r["caption"], "duration": int(r["duration"]), "datetime": r.get("created_at") or ""} for r in rows])


async def status_image_handler(request):
    name = request.match_info["name"]
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sfx_status_assets")
    path = os.path.join(base, os.path.basename(name))
    if not name.endswith(".png") or not os.path.isfile(path):
        return web.Response(status=404)
    return web.FileResponse(path, headers={"Cache-Control": "public, max-age=3600"})


# ------------------------------------------------------------------ Signals (from our own signal_log)

SIGNAL_WINDOW_DAYS = 30
_SIG_STAT = {"OPEN": "ACTIVE", "TP_HIT": "TP HIT", "SL_HIT": "SL HIT"}


_SIG_CACHE = {"t": 0.0, "rows": None}
_SIG_CACHE_LOCK = threading.Lock()
SIG_CACHE_S = 5


def _signal_rows():
    """The app's signal list. Kept for 5 seconds (16 Dec 2026, Henry) so many phones asking at once make one database request, not hundreds.
    While one request is refreshing, the others get the last good list; if the database fails, the last good list is kept too."""
    now = time.time()
    c = _SIG_CACHE
    if c["rows"] is not None and now - c["t"] < SIG_CACHE_S:
        return c["rows"]
    if not _SIG_CACHE_LOCK.acquire(blocking=c["rows"] is None):
        return c["rows"] if c["rows"] is not None else []
    try:
        if c["rows"] is not None and time.time() - c["t"] < SIG_CACHE_S:
            return c["rows"]
        since = (datetime.utcnow() - timedelta(days=SIGNAL_WINDOW_DAYS)).isoformat()
        st, rows = _sb("signal_log?source=eq.scheduled&posted_at=gte." + since +
                       "&select=id,pair_name,direction,entry_price,stop_loss,take_profit,tp1,posted_at,status&order=id.desc&limit=200")
        if st == 200 and isinstance(rows, list):
            c["t"], c["rows"] = time.time(), rows
            return rows
        return c["rows"] if c["rows"] is not None else []
    except Exception:
        return c["rows"] if c["rows"] is not None else []
    finally:
        _SIG_CACHE_LOCK.release()


def _fmt_price(v):
    s = f"{float(v):.5f}".rstrip("0").rstrip(".")
    return s


def _rr(r):
    try:
        risk = abs(float(r["entry_price"]) - float(r["stop_loss"]))
        reward = abs(float(r["take_profit"]) - float(r["entry_price"]))
        x = reward / risk if risk else 0
        return "1:" + (str(int(round(x))) if abs(x - round(x)) < 0.15 else f"{x:.1f}")
    except Exception:
        return "1:2"


def _ms(iso):
    try:
        return str(int(datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp() * 1000))
    except Exception:
        return "0"


async def signals_handler(request):
    rows = await asyncio.to_thread(_signal_rows)
    out = []
    for r in rows:
        out.append({"id": str(r["id"]), "pair": r["pair_name"], "type": (r["direction"] or "").upper(),
                    "entry": _fmt_price(r["entry_price"]), "sl": _fmt_price(r["stop_loss"]),
                    "tp": _fmt_price(r["take_profit"]),
                    # Dec 8: TP1 / TP2 for the Home card (older app builds ignore these keys; Deriv has no TP1 so it is "")
                    "tp1": _fmt_price(r["tp1"]) if r.get("tp1") not in (None, "") else "",
                    "tp2": _fmt_price(r["take_profit"]),
                    "lots": "0.01", "rr": _rr(r),
                    "stat": _SIG_STAT.get(r["status"], "ACTIVE"), "datetime": _ms(r["posted_at"])})
    return _j(out, max_age=10)


async def signal_stats_handler(request):
    rows = await asyncio.to_thread(_signal_rows)
    active = sum(1 for r in rows if r["status"] == "OPEN")
    wins = sum(1 for r in rows if r["status"] == "TP_HIT")
    losses = sum(1 for r in rows if r["status"] == "SL_HIT")
    closed = wins + losses
    rate = f"{wins / closed * 100:.1f}%" if closed else "0%"
    return _j({"active": str(active), "wins": str(wins), "losses": str(losses), "winrate": rate}, max_age=10)


# ------------------------------------------------------------------ YouTube sync

def _yt(endpoint, **params):
    params["key"] = YT_KEY
    r = requests.get(f"https://www.googleapis.com/youtube/v3/{endpoint}", params=params, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"YouTube {endpoint} {r.status_code}: {r.text[:200]}")
    return r.json()


def sync_course(row):
    cid, pid = row["course_id"], row["playlist_id"]
    info = _yt("playlists", part="snippet", id=pid)
    items = info.get("items") or []
    if not items:
        raise RuntimeError("playlist not found or private")
    sn = items[0]["snippet"]
    channel_id, channel_title = sn.get("channelId"), sn.get("channelTitle", "")

    vids, token = [], None
    while True:
        p = {"part": "snippet", "playlistId": pid, "maxResults": 50}
        if token:
            p["pageToken"] = token
        d = _yt("playlistItems", **p)
        for it in d.get("items", []):
            s = it["snippet"]
            t = (s.get("title") or "").strip()
            vid = (s.get("resourceId") or {}).get("videoId")
            if not vid or t in ("Private video", "Deleted video"):
                continue
            vids.append((t, vid))
        token = d.get("nextPageToken")
        if not token or len(vids) >= 300:
            break

    avatar = ""
    if channel_id:
        try:
            ch = _yt("channels", part="snippet", id=channel_id)
            th = ((ch.get("items") or [{}])[0].get("snippet") or {}).get("thumbnails") or {}
            avatar = (th.get("medium") or th.get("default") or {}).get("url", "")
        except Exception:
            pass

    _sb(f"sfx_course_videos?course_id=eq.{cid}", "DELETE")
    for i in range(0, len(vids), 100):
        chunk = [{"course_id": cid, "sn": i + j + 1, "title": t[:200], "video_id": v} for j, (t, v) in enumerate(vids[i:i + 100])]
        _sb("sfx_course_videos", "POST", chunk)
    patch = {"video_count": len(vids), "synced_at": datetime.now(timezone.utc).isoformat()}
    if channel_id:
        patch["channel_url"] = f"https://www.youtube.com/channel/{channel_id}"
    if not row.get("tutor"):
        patch["tutor"] = channel_title
    if not row.get("img") and avatar:
        patch["img"] = avatar
    _sb(f"sfx_courses?course_id=eq.{cid}", "PATCH", patch)
    return len(vids)


def sync_all(force=False):
    if not YT_KEY:
        print("[COURSES] YOUTUBE_API_KEY not set, skipping sync")
        return
    st, rows = _sb("sfx_courses?active=eq.true&select=*")
    if st != 200 or not isinstance(rows, list):
        return
    cutoff = datetime.now(timezone.utc) - timedelta(hours=RESYNC_HOURS)
    for r in rows:
        try:
            sa = r.get("synced_at")
            if not force and sa and datetime.fromisoformat(sa.replace("Z", "+00:00")) > cutoff:
                continue
            n = sync_course(r)
            print(f"[COURSES] synced {r['course_id']}: {n} lectures")
        except Exception as e:
            print(f"[COURSES] sync failed for {r['course_id']}: {type(e).__name__}: {e}")


def discover(queries):
    """Log candidate playlists for each search (set YT_DISCOVER="query one|query two"). Read from the Railway logs."""
    for q in queries:
        try:
            d = _yt("search", part="snippet", type="playlist", q=q, maxResults=15, relevanceLanguage="en")
            ids = [it["id"]["playlistId"] for it in d.get("items", [])]
            if not ids:
                continue
            det = _yt("playlists", part="snippet,contentDetails", id=",".join(ids), maxResults=15)
            print(f"[DISCOVER] === {q}")
            for it in det.get("items", []):
                sn = it["snippet"]
                print(f"[DISCOVER] {it['id']} | {it['contentDetails']['itemCount']} videos | {sn['channelTitle']} | {sn['title'][:90]} | lang={sn.get('defaultLanguage','')}")
        except Exception as e:
            print(f"[DISCOVER] failed for {q}: {e}")


async def _loop(app):
    await asyncio.sleep(25)
    qs = [x.strip() for x in os.getenv("YT_DISCOVER", "").split("|") if x.strip()]
    if qs and YT_KEY:
        await asyncio.to_thread(discover, qs)
    while True:
        try:
            await asyncio.to_thread(sync_all)
        except Exception:
            traceback.print_exc()
        await asyncio.sleep(3 * 3600)


async def _on_start(app):
    app["courses_task"] = asyncio.create_task(_loop(app))


async def _on_cleanup(app):
    t = app.get("courses_task")
    if t:
        t.cancel()


def register(app, sb_headers, supabase_url):
    _deps.update(sb_headers=sb_headers, supabase_url=supabase_url)
    app.router.add_get("/api/public/courses", courses_handler)
    app.router.add_post("/api/public/courses/mirror", mirror_handler)
    app.router.add_get("/api/public/status", status_handler)
    app.router.add_get("/api/public/signals", signals_handler)
    app.router.add_get("/api/public/signals/stats", signal_stats_handler)
    app.router.add_get("/status-img/{name}", status_image_handler)
    app.router.add_get("/api/public/courses/{cid}/videos", videos_handler)
    app.on_startup.append(_on_start)
    app.on_cleanup.append(_on_cleanup)
