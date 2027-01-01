"""Delivery outbox: durable, per-target, rate-limited alert delivery.

The scanner never sends a message itself. It calls `Outbox.publish(...)`,
which inserts one row per target into `alert_outbox` and returns immediately.
Two worker loops (discord, telegram) claim due rows, pace themselves per
destination, send, and record the result. A failed send is retried with
exponential backoff; a restart of the process loses nothing.

Rows are deduplicated by (dedupe_key, target_id), so re-publishing the same
event for the same target is a no-op.
"""
import asyncio
import json
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from config import Config


def jsonable(value):
    """Recursively make asyncpg/Decimal/datetime values JSON-serialisable."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(v) for v in value]
    try:
        return {str(k): jsonable(v) for k, v in value.items()}
    except Exception:
        return str(value)


def quiet_until(target, now=None):
    """If `target` is inside its quiet window right now, return the UTC datetime
    at which the window ends; else None. Quiet window is local-time minutes
    since midnight (may wrap around midnight, e.g. 23:00 -> 07:00)."""
    start, end = target.get("quiet_start"), target.get("quiet_end")
    if start is None or end is None or int(start) == int(end):
        return None
    now = now or datetime.now(timezone.utc)
    tz_name = (target.get("timezone") or "UTC").strip()
    if tz_name.upper() in ("UTC", "ETC/UTC", "GMT", "Z"):
        tz = timezone.utc
    else:
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc
    local = now.astimezone(tz)
    minutes = local.hour * 60 + local.minute
    start, end = int(start) % 1440, int(end) % 1440
    if start < end:
        inside = start <= minutes < end
    else:
        inside = minutes >= start or minutes < end
    if not inside:
        return None
    if end > start:
        until = end - minutes
    elif minutes >= start:
        until = (1440 - minutes) + end
    else:
        until = end - minutes
    return (local + timedelta(minutes=until)).astimezone(timezone.utc)


class Outbox:
    def __init__(self, db):
        self.db = db
        self._senders = {}
        self._tasks = []
        self._hits = {}
        self.running = False
        self.stats = {"sent": 0, "failed": 0, "dead": 0, "requeued": 0}

    # ------------------------------------------------------------------ publish
    def set_sender(self, platform, sender):
        """sender: async callable(row: dict) -> platform message id."""
        self._senders[platform] = sender

    async def publish(self, kind, payload, targets, *, coin_id=None,
                      dedupe_key=None, destination=None):
        """Queue one card for every target. Returns the number of rows inserted."""
        if not targets:
            return 0
        now = datetime.now(timezone.utc)
        rows = []
        for t in targets:
            tid = int(t["target_id"])
            platform = t.get("platform") or "discord"
            dest = destination or (
                t.get("fresh_channel_id") if kind == "fresh" else t.get("alert_channel_id")
            ) or t.get("alert_channel_id")
            if not dest:
                continue
            body = dict(payload) if isinstance(payload, dict) else {"value": payload}
            body["_target"] = {
                "target_id": tid,
                "platform": platform,
                "ping_role_id": t.get("ping_role_id"),
                "title": t.get("title"),
                "timezone": t.get("timezone"),
                # Stored so the worker can also hold *retries* that land
                # inside a quiet window (see _deliver / _deliver_digest).
                "quiet_start": t.get("quiet_start"),
                "quiet_end": t.get("quiet_end"),
            }
            when = now
            until = quiet_until(t, now)
            if until and until > when:
                when = until
            status = "pending"
            digest = int(t.get("digest_minutes") or 0)
            if kind == "fresh" and digest > 0:
                status = "digest"
                when = max(when, now + timedelta(minutes=digest))
            rows.append({
                "kind": kind,
                "coin_id": coin_id,
                "target_id": tid,
                "platform": platform,
                "destination_id": int(dest),
                "dedupe_key": dedupe_key or f"{kind}:{coin_id}:{int(now.timestamp())}",
                "payload_json": json.dumps(jsonable(body)),
                "status": status,
                "next_attempt_at": when,
            })
        return await self.db.enqueue_outbox(rows)

    # ------------------------------------------------------------------ workers
    async def start(self):
        self.running = True
        for platform in list(self._senders):
            self._tasks.append(asyncio.create_task(
                self._worker(platform), name=f"outbox-{platform}"
            ))

    async def stop(self):
        self.running = False
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks = []

    def _wait_for_slot(self, platform, target_id):
        limit, window = (
            Config.TELEGRAM_RATE_LIMIT if platform == "telegram" else Config.DISCORD_RATE_LIMIT
        )
        key = (platform, int(target_id))
        dq = self._hits.setdefault(key, deque())
        now = time.monotonic()
        while dq and now - dq[0] >= window:
            dq.popleft()
        if len(dq) >= limit:
            return window - (now - dq[0]) + 0.05
        dq.append(now)
        return 0.0

    async def _worker(self, platform):
        while self.running:
            did_work = False
            attempted = False
            try:
                sender = self._senders.get(platform)
                if sender is None:
                    await asyncio.sleep(Config.OUTBOX_POLL_SECONDS)
                    continue
                rows = await self.db.claim_outbox(platform, Config.OUTBOX_CLAIM_LIMIT)
                did_work = bool(rows)
                for row in rows:
                    try:
                        if await self._deliver(row, sender):
                            attempted = True
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        # One row's bookkeeping failure must not abandon the
                        # rest of the claimed batch: they would otherwise sit
                        # locked until the stale-lock window expires.
                        attempted = True
                        print(f"[outbox:{platform}] delivery error for row "
                              f"{row.get('id')}: {type(exc).__name__}: {exc}")
                for target_id in await self.db.claim_digest_targets(platform):
                    did_work = True
                    try:
                        if await self._deliver_digest(platform, target_id, sender):
                            attempted = True
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        attempted = True
                        print(f"[outbox:{platform}] digest error for target "
                              f"{target_id}: {type(exc).__name__}: {exc}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[outbox:{platform}] loop error: {type(exc).__name__}: {exc}")
            if not did_work or not attempted:
                # Nothing claimed, or every claimed row was pacing/quiet
                # requeued: don't hot-spin on the DB until the next slot.
                await asyncio.sleep(Config.OUTBOX_POLL_SECONDS)

    @staticmethod
    def _payload(row):
        payload = row.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload or "{}")
            except ValueError:
                payload = {}
        return payload or {}

    async def _deliver(self, row, sender):
        """Deliver one claimed row. Returns True when a send was attempted,
        False when the row was requeued (pacing / quiet hours) instead."""
        row = dict(row)
        row["payload"] = self._payload(row)      # asyncpg returns the JSONB as text
        # Quiet hours also gate retries: a row whose backoff lands inside a
        # quiet window waits for the window to end instead of waking the chat.
        until = quiet_until(row["payload"].get("_target") or {})
        if until:
            delay = (until - datetime.now(timezone.utc)).total_seconds()
            if delay > 0:
                await self.db.requeue_outbox(row["id"], delay)
                self.stats["requeued"] += 1
                return False
        wait = self._wait_for_slot(row["platform"], row["target_id"])
        if wait > 0:
            await self.db.requeue_outbox(row["id"], wait)
            self.stats["requeued"] += 1
            return False
        try:
            message_id = await asyncio.wait_for(
                sender(row), timeout=Config.OUTBOX_SEND_TIMEOUT_SECONDS
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            attempts = int(row.get("attempts") or 0)
            retry_after = getattr(exc, "retry_after", None)
            if getattr(exc, "permanent", False):
                dead = True                        # no access / chat gone: retrying cannot help
            else:
                dead = attempts >= Config.OUTBOX_MAX_ATTEMPTS
            if retry_after:
                delay = min(max(float(retry_after), 1.0), 300.0)
            else:
                delay = min(30 * (2 ** max(attempts - 1, 0)), 900)
            await self.db.mark_outbox_failed(
                row["id"], f"{type(exc).__name__}: {exc}",
                None if dead else delay, dead=dead,
            )
            self.stats["dead" if dead else "failed"] += 1
            print(f"[outbox:{row['platform']}] send failed "
                  f"({row['kind']} -> {row['destination_id']}): {type(exc).__name__}: {exc}")
            return True
        # The message is out; only the bookkeeping can still fail. A failure
        # here must NOT be treated as a send failure (that would re-send and
        # eventually dead-letter a message the user already received). Leave
        # the row locked: the stale-lock reclaim re-sends it (at-least-once).
        try:
            await self.db.mark_outbox_sent(row["id"], message_id)
            self.stats["sent"] += 1
        except Exception as exc:
            print(f"[outbox:{row['platform']}] sent but could not record row "
                  f"{row['id']} ({row['kind']} -> {row['destination_id']}): "
                  f"{type(exc).__name__}: {exc}")
        return True

    async def _deliver_digest(self, platform, target_id, sender):
        """Deliver one digest batch. Returns True when a send was attempted,
        False when the rows were requeued (pacing / quiet hours) instead."""
        rows = await self.db.claim_digest_rows(target_id, Config.FRESH_DIGEST_BATCH)
        if not rows:
            return False
        bodies = [self._payload(r) for r in rows]
        target_meta = bodies[0].get("_target") or {}
        until = quiet_until(target_meta)
        if until:
            delay = (until - datetime.now(timezone.utc)).total_seconds()
            if delay > 0:
                for row in rows:
                    await self.db.requeue_outbox(row["id"], delay)
                self.stats["requeued"] += len(rows)
                return False
        wait = self._wait_for_slot(platform, target_id)
        if wait > 0:
            for row in rows:
                await self.db.requeue_outbox(row["id"], wait)
            self.stats["requeued"] += len(rows)
            return False
        # digest renderers take the raw callout dicts (fresh payload = {"callout": {...}})
        items = [b.get("callout") or b for b in bodies]
        base = rows[0]
        digest_row = {
            "id": base["id"], "kind": "digest_fresh", "coin_id": None,
            "target_id": target_id, "platform": platform,
            "destination_id": base["destination_id"], "attempts": base.get("attempts") or 1,
            "payload": {"items": items, "_target": target_meta},
        }
        try:
            message_id = await asyncio.wait_for(
                sender(digest_row), timeout=Config.OUTBOX_SEND_TIMEOUT_SECONDS
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            attempts = max(int(r.get("attempts") or 0) for r in rows)
            retry_after = getattr(exc, "retry_after", None)
            dead = getattr(exc, "permanent", False) or attempts >= Config.OUTBOX_MAX_ATTEMPTS
            if retry_after:
                delay = min(max(float(retry_after), 1.0), 300.0)
            else:
                delay = min(30 * (2 ** max(attempts - 1, 0)), 900)
            for r in rows:
                await self.db.mark_outbox_failed(
                    r["id"], f"{type(exc).__name__}: {exc}",
                    None if dead else delay, dead=dead,
                )
            print(f"[outbox:{platform}] digest failed for {target_id}: {type(exc).__name__}: {exc}")
            return True
        # As in _deliver: the digest is out; a bookkeeping failure must not
        # be treated as a send failure (rows stay locked and are re-sent).
        try:
            await self.db.mark_outbox_rows_sent([r["id"] for r in rows], message_id)
            self.stats["sent"] += 1
        except Exception as exc:
            print(f"[outbox:{platform}] digest sent but could not record "
                  f"{len(rows)} rows for target {target_id}: {type(exc).__name__}: {exc}")
        return True
