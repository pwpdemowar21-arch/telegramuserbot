"""Bridge between the always-awake userbot and the @wznmovbot music service.

The userbot owns the Telegram *user* session and is the only component able to
read the source channels/groups. The music bot (aiogram) owns the bot token and
is the only one allowed to post into the library channel. They coordinate
through the shared MongoDB database ``wzn_repost`` (same Atlas cluster):

  * music bot -> ``job`` doc ``_id="current"`` with ``stage="requested"``
  * this worker claims it (``stage="sending"``), forwards the next N posts into
    the bot's DM, then records ``stage="sent"`` + ``count`` + ``ids``.
  * the music bot reposts and finally deletes the job.

A daily scheduler at ``REPOST_DAILY`` (default 15:00 MMT) walks the state's
source order and issues one job per source.
"""

import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger("repost_bridge")

MMT = timezone(timedelta(hours=6, minutes=30))
DB_NAME = os.getenv("REPOST_DB", "wzn_repost").strip() or "wzn_repost"
HEALTH_URL = os.getenv("MUSIC_BOT_HEALTH_URL", "").strip()
DAILY_AT = os.getenv("REPOST_DAILY", "15:00").strip() or "15:00"

_fetcher = None
_client = None


def configure(fetcher):
    """Provide an ``async (url, limit, after) -> (ok, payload)`` callable."""
    global _fetcher
    _fetcher = fetcher


def _db():
    global _client
    if _client is None:
        from pymongo import MongoClient

        uri = os.environ.get("MONGODB_URI", "").strip()
        _client = MongoClient(uri, serverSelectionTimeoutMS=8000)
    return _client[DB_NAME]


# ---------------------------------------------------------------------------
# small async wrappers around the blocking pymongo / urllib calls
# ---------------------------------------------------------------------------

async def _get_job():
    return await asyncio.to_thread(lambda: _db().job.find_one({"_id": "current"}))


async def _get_state():
    return await asyncio.to_thread(lambda: _db().state.find_one({"_id": "main"}))


async def _claim(job_id):
    def run():
        from pymongo import ReturnDocument

        return _db().job.find_one_and_update(
            {"_id": "current", "stage": "requested",
             "id": job_id or {"$exists": False}},
            {"$set": {"stage": "sending", "claimed": time.time()}},
            return_document=ReturnDocument.AFTER,
        )

    return await asyncio.to_thread(run)


async def _finish(job_id, fields):
    def run():
        _db().job.update_one({"_id": "current", "id": job_id},
                             {"$set": fields})

    await asyncio.to_thread(run)


async def _delete_job(job_id):
    def run():
        _db().job.delete_one({"_id": "current", "id": job_id})

    await asyncio.to_thread(run)


async def _advance_cursor(key, value):
    if not key or not value:
        return

    def run():
        _db().state.update_one(
            {"_id": "main"},
            {"$max": {"sources.%s.cursor" % key: int(value)}})

    await asyncio.to_thread(run)


async def _ping_once():
    if not HEALTH_URL:
        return False

    def run():
        import urllib.request

        req = urllib.request.Request(
            HEALTH_URL, headers={"User-Agent": "wzn-repost-bridge"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status

    try:
        status = await asyncio.to_thread(run)
        return status < 500
    except Exception as exc:
        log.info("music bot wake ping failed: %s", type(exc).__name__)
        return False


async def _wake(timeout=90):
    """Ping the music bot health URL until it responds (Render may be asleep)."""
    if not HEALTH_URL:
        return True
    deadline = time.time() + timeout
    while time.time() < deadline:
        if await _ping_once():
            await asyncio.sleep(3)
            return True
        await asyncio.sleep(5)
    return False


# ---------------------------------------------------------------------------
# job handling
# ---------------------------------------------------------------------------

async def _handle(job):
    job_id = job.get("id")
    url = job.get("url") or ""
    try:
        limit = int(job.get("limit") or 30)
    except (TypeError, ValueError):
        limit = 30
    try:
        after = int(job.get("after") or 0)
    except (TypeError, ValueError):
        after = 0

    log.info("claim job %s source=%s after=%s limit=%s",
             job_id, url, after, limit)
    await _wake()

    if _fetcher is None:
        await _finish(job_id, {"stage": "error", "error": "no fetcher"})
        return
    try:
        ok, payload = await _fetcher(url, limit, after)
    except Exception as exc:
        log.exception("forward failed")
        ok, payload = False, type(exc).__name__

    if not ok:
        log.warning("job %s forward failed: %s", job_id, payload)
        await _finish(job_id, {"stage": "error", "error": str(payload)})
        return

    parts = str(payload or "").split("|")
    bridge = int(parts[0]) if parts and parts[0].isdigit() else 0
    count = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    ids = parts[2] if len(parts) > 2 else ""
    scan_max = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
    if count == 0 and scan_max:
        # The window contained no songs; move past it so we don't rescan it
        # every day.
        await _advance_cursor(job.get("key"), scan_max)
    log.info("job %s forwarded %s post(s)", job_id, count)
    await _finish(job_id, {
        "stage": "sent", "count": count, "bridge": bridge,
        "ids": ids, "sent_ts": time.time(), "error": "",
    })


async def _wait_job_done(job_id, timeout=1800):
    """Wait until the music bot posts and deletes the job."""
    deadline = time.time() + timeout
    last_ping = time.time()
    while time.time() < deadline:
        job = await _get_job()
        if not job or job.get("id") != job_id:
            return True
        if job.get("stage") == "error":
            return False
        if time.time() - last_ping > 60:
            last_ping = time.time()
            await _ping_once()
        await asyncio.sleep(3)
    return False


async def job_worker():
    log.info("repost bridge: job worker started (db=%s)", DB_NAME)
    while True:
        try:
            job = await _get_job()
            if job and job.get("stage") == "requested":
                claimed = await _claim(job.get("id"))
                if claimed:
                    await _handle(claimed)
            await asyncio.sleep(2.5)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("repost bridge job worker error")
            await asyncio.sleep(5)


# ---------------------------------------------------------------------------
# daily scheduler
# ---------------------------------------------------------------------------

async def _create_job(key):
    def run():
        state = _db().state.find_one({"_id": "main"}) or {}
        sources = state.get("sources") or {}
        src = sources.get(key)
        if not src:
            return None
        try:
            limit = int(state.get("per_run") or 30)
        except (TypeError, ValueError):
            limit = 30
        job = {
            "id": os.urandom(6).hex(), "key": key, "url": src.get("url"),
            "after": int(src.get("cursor") or 0), "limit": limit,
            "chat": None, "stage": "requested", "bridge": None,
            "count": 0, "error": "", "stop": False, "ts": time.time(),
        }
        res = _db().job.update_one(
            {"_id": "current"}, {"$setOnInsert": job}, upsert=True)
        return job["id"] if res.upserted_id is not None else None

    return await asyncio.to_thread(run)


async def run_all_sources():
    state = await _get_state()
    if not state:
        log.info("daily repost: state not initialised yet (skipping)")
        return
    keys = list(state.get("order") or [])
    if not keys:
        log.info("daily repost: no sources configured")
        return
    log.info("daily repost: %d source(s)", len(keys))
    for key in keys:
        # Wait for any current job to clear before queueing the next one.
        for _ in range(60):
            if not await _get_job():
                break
            await asyncio.sleep(5)
        job_id = await _create_job(key)
        if not job_id:
            log.info("daily repost: %s skipped (job busy)", key)
            continue
        ok = await _wait_job_done(job_id)
        if not ok:
            log.info("daily repost: %s did not finish; moving on", key)
            await _delete_job(job_id)
        await asyncio.sleep(5)


async def _claim_daily(day):
    def run():
        res = _db().state.update_one(
            {"_id": "main", "last_daily": {"$ne": day}},
            {"$set": {"last_daily": day}})
        return res.modified_count == 1

    return await asyncio.to_thread(run)


async def schedule_worker():
    log.info("repost bridge: scheduler started (daily at %s MMT)", DAILY_AT)
    while True:
        try:
            now = datetime.now(MMT)
            today = now.strftime("%Y-%m-%d")
            if now.strftime("%H:%M") >= DAILY_AT:
                if await _claim_daily(today):
                    log.info("daily repost triggered for %s", today)
                    await run_all_sources()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("repost bridge scheduler error")
        await asyncio.sleep(30)


async def worker():
    await asyncio.gather(job_worker(), schedule_worker())
