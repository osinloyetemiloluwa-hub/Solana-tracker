"""Outbox contract tests against an in-memory DB that mirrors db.py semantics."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from config import Config
from outbox import Outbox, jsonable, quiet_until


def target(tid=1, platform="discord", alert=100, fresh=None, **extra):
    t = {"target_id": tid, "platform": platform, "alert_channel_id": alert,
         "fresh_channel_id": fresh, "title": "Server", "ping_role_id": None,
         "timezone": None, "quiet_start": None, "quiet_end": None, "digest_minutes": 0}
    t.update(extra)
    return t


class MemoryDB:
    """Same behaviour as the SQL in db.py for the outbox methods (payload is JSON text,
    as asyncpg returns it for JSONB)."""

    def __init__(self):
        self.rows = {}
        self.next_id = 1
        self.calls = []

    async def enqueue_outbox(self, rows):
        inserted = 0
        for r in rows:
            key = (r["dedupe_key"], r["target_id"])
            if any((x["dedupe_key"], x["target_id"]) == key for x in self.rows.values()):
                continue
            rid = self.next_id
            self.next_id += 1
            self.rows[rid] = {
                "id": rid, "kind": r["kind"], "coin_id": r.get("coin_id"),
                "target_id": r["target_id"], "platform": r["platform"],
                "destination_id": r["destination_id"], "dedupe_key": r["dedupe_key"],
                "payload": r["payload_json"], "status": r.get("status", "pending"),
                "attempts": 0, "next_attempt_at": r.get("next_attempt_at") or datetime.now(timezone.utc),
                "locked_at": None, "platform_message_id": None, "error": None, "sent_at": None,
            }
            inserted += 1
        return inserted

    def _due(self, row, status, now):
        if row["status"] != status or row["next_attempt_at"] > now:
            return False
        return row["locked_at"] is None or row["locked_at"] < now - timedelta(seconds=Config.OUTBOX_LOCK_STALE_SECONDS)

    async def claim_outbox(self, platform, limit):
        now = datetime.now(timezone.utc)
        due = [r for r in self.rows.values() if r["platform"] == platform and self._due(r, "pending", now)]
        due.sort(key=lambda r: r["next_attempt_at"])
        out = due[:limit]
        for r in out:
            r["locked_at"] = now
            r["attempts"] += 1
        self.calls.append(("claim", platform))
        return [dict(r) for r in out]

    async def requeue_outbox(self, row_id, delay_seconds):
        r = self.rows[row_id]
        r["locked_at"] = None
        r["attempts"] = max(r["attempts"] - 1, 0)
        r["next_attempt_at"] = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
        self.calls.append(("requeue", row_id, delay_seconds))

    async def mark_outbox_sent(self, row_id, platform_message_id=None):
        r = self.rows[row_id]
        r.update(status="sent", sent_at=datetime.now(timezone.utc), locked_at=None,
                 platform_message_id=str(platform_message_id), error=None)
        self.calls.append(("sent", row_id, platform_message_id))

    async def mark_outbox_failed(self, row_id, error, retry_seconds=None, dead=False):
        r = self.rows[row_id]
        if dead or retry_seconds is None:
            r.update(status="dead", locked_at=None, error=error)
            self.calls.append(("dead", row_id, error))
        else:
            r.update(locked_at=None, error=error,
                     next_attempt_at=datetime.now(timezone.utc) + timedelta(seconds=retry_seconds))
            self.calls.append(("failed", row_id, retry_seconds, error))

    async def claim_digest_targets(self, platform, limit=20):
        now = datetime.now(timezone.utc)
        ids = sorted({r["target_id"] for r in self.rows.values()
                      if r["platform"] == platform and self._due(r, "digest", now)})
        return ids[:limit]

    async def claim_digest_rows(self, target_id, limit=8):
        now = datetime.now(timezone.utc)
        due = [r for r in self.rows.values()
               if r["target_id"] == target_id and self._due(r, "digest", now)]
        due.sort(key=lambda r: r["id"])
        out = due[:limit]
        for r in out:
            r["locked_at"] = now
            r["attempts"] += 1
        return [dict(r) for r in out]

    async def mark_outbox_rows_sent(self, ids, platform_message_id=None):
        now = datetime.now(timezone.utc)
        for rid in ids:
            self.rows[rid].update(status="sent", sent_at=now, locked_at=None,
                                  platform_message_id=str(platform_message_id), error=None)
        self.calls.append(("rows_sent", list(ids), platform_message_id))


@pytest.mark.asyncio
async def test_publish_fans_out_one_row_per_target_and_dedupes():
    db = MemoryDB()
    ob = Outbox(db)
    t1, t2 = target(1, alert=100), target(2, platform="telegram", alert=200)
    n = await ob.publish("band", {"token_data": {"mint_address": "M"}, "score_data": {"label": "high"}},
                         [t1, t2], coin_id=7, dedupe_key="band:7")
    assert n == 2 and len(db.rows) == 2
    again = await ob.publish("band", {"token_data": {}}, [t1, t2], coin_id=7, dedupe_key="band:7")
    assert again == 0 and len(db.rows) == 2                      # (dedupe_key, target_id) unique
    row = next(r for r in db.rows.values() if r["platform"] == "telegram")
    assert row["destination_id"] == 200 and row["target_id"] == 2
    body = json.loads(row["payload"])
    assert body["_target"]["platform"] == "telegram" and body["_target"]["target_id"] == 2
    assert body["score_data"]["label"] == "high"


@pytest.mark.asyncio
async def test_fresh_uses_fresh_channel_and_destination_override_wins():
    db = MemoryDB()
    ob = Outbox(db)
    await ob.publish("fresh", {"callout": {"mint_address": "M"}},
                     [target(1, alert=100, fresh=555)], dedupe_key="fresh:M")
    assert db.rows[1]["destination_id"] == 555
    await ob.publish("fresh", {"callout": {}}, [target(2, alert=100, fresh=None)], dedupe_key="fresh:M")
    assert db.rows[2]["destination_id"] == 100
    await ob.publish("wallet_dev", {}, [target(3, alert=100)], dedupe_key="w", destination=900)
    assert db.rows[3]["destination_id"] == 900
    n = await ob.publish("band", {}, [target(4, alert=None, fresh=None)], dedupe_key="x")
    assert n == 0                                                # no destination → skipped


def test_quiet_until_wraps_midnight_and_respects_timezone():
    t = {"quiet_start": 23 * 60, "quiet_end": 7 * 60, "timezone": "UTC"}
    assert quiet_until(t, datetime(2026, 1, 1, 23, 30, tzinfo=timezone.utc)) == datetime(2026, 1, 2, 7, 0, tzinfo=timezone.utc)
    assert quiet_until(t, datetime(2026, 1, 2, 3, 0, tzinfo=timezone.utc)) == datetime(2026, 1, 2, 7, 0, tzinfo=timezone.utc)
    assert quiet_until(t, datetime(2026, 1, 2, 7, 0, tzinfo=timezone.utc)) is None
    assert quiet_until(t, datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)) is None
    day = {"quiet_start": 13 * 60, "quiet_end": 14 * 60, "timezone": "UTC"}
    assert quiet_until(day, datetime(2026, 1, 2, 13, 20, tzinfo=timezone.utc)) == datetime(2026, 1, 2, 14, 0, tzinfo=timezone.utc)
    assert quiet_until({"quiet_start": None, "quiet_end": None}) is None
    assert quiet_until({"quiet_start": 60, "quiet_end": 60}) is None
    # 23:30 UTC is 00:30 in Europe/London (winter) → inside a 23:00-07:00 London window
    london = {"quiet_start": 23 * 60, "quiet_end": 7 * 60, "timezone": "Europe/London"}
    assert quiet_until(london, datetime(2026, 1, 1, 23, 30, tzinfo=timezone.utc)) == datetime(2026, 1, 2, 7, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_publish_inside_quiet_window_is_scheduled_for_window_end():
    db = MemoryDB()
    ob = Outbox(db)
    tz = timezone(timedelta(hours=0))
    now_local = datetime.now(tz)
    start = ((now_local.hour - 1) % 24) * 60
    end = ((now_local.hour + 2) % 24) * 60
    before = datetime.now(timezone.utc)
    await ob.publish("band", {}, [target(1, quiet_start=start, quiet_end=end, timezone="UTC")], dedupe_key="q")
    when = db.rows[1]["next_attempt_at"]
    assert when > before + timedelta(minutes=30)


@pytest.mark.asyncio
async def test_delivery_parses_payload_and_marks_sent():
    db = MemoryDB()
    ob = Outbox(db)
    await ob.publish("test", {"hello": "world"}, [target(1)], dedupe_key="t:1")
    seen = {}

    async def sender(row):
        seen.update(row)
        return 4242

    row = (await db.claim_outbox("discord", 10))[0]
    assert isinstance(row["payload"], str)                      # as asyncpg hands it over
    await ob._deliver(row, sender)
    assert seen["payload"] == {"hello": "world", "_target": seen["payload"]["_target"]}
    assert db.rows[1]["status"] == "sent" and db.rows[1]["platform_message_id"] == "4242"
    assert ob.stats["sent"] == 1


@pytest.mark.asyncio
async def test_failures_back_off_then_dead_letter():
    db = MemoryDB()
    ob = Outbox(db)

    async def broken(row):
        raise RuntimeError("boom")

    await ob.publish("test", {}, [target(1)], dedupe_key="t:1")
    delays = []
    for attempt in range(1, Config.OUTBOX_MAX_ATTEMPTS + 1):
        ob._hits.clear()                                         # ignore per-chat pacing here
        db.rows[1]["next_attempt_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.rows[1]["locked_at"] = None
        rows = await db.claim_outbox("discord", 10)
        assert len(rows) == 1 and rows[0]["attempts"] == attempt
        await ob._deliver(rows[0], broken)
        entry = [c for c in db.calls if c[0] in ("failed", "dead")][-1]
        if entry[0] == "failed":
            delays.append(entry[2])
        else:
            assert attempt == Config.OUTBOX_MAX_ATTEMPTS
            assert db.rows[1]["status"] == "dead"
    assert delays == [30, 60, 120, 240, 480]
    assert db.rows[1]["status"] == "dead" and "boom" in db.rows[1]["error"]


@pytest.mark.asyncio
async def test_permanent_error_is_dead_immediately_and_retry_after_is_honoured():
    db = MemoryDB()
    ob = Outbox(db)
    await ob.publish("test", {}, [target(1)], dedupe_key="t:1")

    async def forbidden(row):
        err = RuntimeError("no access")
        err.permanent = True
        raise err

    rows = await db.claim_outbox("discord", 10)
    await ob._deliver(rows[0], forbidden)
    assert db.rows[1]["status"] == "dead" and db.rows[1]["attempts"] == 1

    await ob.publish("test", {}, [target(2, alert=200)], dedupe_key="t:2")

    async def limited(row):
        err = RuntimeError("rate limited")
        err.retry_after = 12.0
        raise err

    rows = await db.claim_outbox("discord", 10)
    await ob._deliver(rows[0], limited)
    assert db.rows[2]["status"] == "pending"
    entry = [c for c in db.calls if c[0] == "failed"][-1]
    assert entry[1] == 2 and entry[2] == 12.0


@pytest.mark.asyncio
async def test_per_chat_pacing_requeues_instead_of_dropping():
    db = MemoryDB()
    ob = Outbox(db)
    ob._hits.clear()
    sent = []

    async def sender(row):
        sent.append(row["id"])
        return row["id"]

    for i in range(6):
        await ob.publish("test", {}, [target(1)], dedupe_key=f"t:1:{i}")
    rows = await db.claim_outbox("discord", 10)
    assert len(rows) == 6
    for row in rows:
        await ob._deliver(row, sender)
    limit, _window = Config.DISCORD_RATE_LIMIT
    assert len(sent) == limit                                    # only 5 in the window
    requeued = [c for c in db.calls if c[0] == "requeue"]
    assert len(requeued) == 1 and requeued[0][2] > 0
    assert db.rows[requeued[0][1]]["status"] == "pending" and db.rows[requeued[0][1]]["attempts"] == 0  # pacing costs no attempt


@pytest.mark.asyncio
async def test_fresh_digest_batches_rows_into_one_message():
    db = MemoryDB()
    ob = Outbox(db)
    t = target(5, alert=500, digest_minutes=10)
    for i in range(3):
        await ob.publish("fresh", {"callout": {"mint_address": f"M{i}"}}, [t], dedupe_key=f"fresh:M{i}")
    assert all(r["status"] == "digest" for r in db.rows.values())
    first = db.rows[1]["next_attempt_at"]
    assert first > datetime.now(timezone.utc) + timedelta(minutes=9)

    # a non-fresh alert for the same target is still delivered immediately
    await ob.publish("band", {"token_data": {}, "score_data": {}}, [t], dedupe_key="band:9")
    assert db.rows[4]["status"] == "pending"

    for r in db.rows.values():
        r["next_attempt_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    captured = {}

    async def sender(row):
        captured.update(row)
        return 777

    ob._hits.clear()
    targets = await db.claim_digest_targets("discord")
    assert targets == [5]
    await ob._deliver_digest("discord", 5, sender)
    assert captured["kind"] == "digest_fresh"
    assert [item["mint_address"] for item in captured["payload"]["items"]] == ["M0", "M1", "M2"]
    assert captured["payload"]["_target"]["target_id"] == 5
    assert all(db.rows[i]["status"] == "sent" and db.rows[i]["platform_message_id"] == "777" for i in (1, 2, 3))
    assert db.rows[4]["status"] == "pending"


@pytest.mark.asyncio
async def test_worker_loop_delivers_and_stops_cleanly():
    db = MemoryDB()
    ob = Outbox(db)
    got = []

    async def sender(row):
        got.append(row["kind"])
        return 1

    ob.set_sender("discord", sender)
    await ob.publish("test", {}, [target(1)], dedupe_key="t:1")
    old_poll = Config.OUTBOX_POLL_SECONDS
    Config.OUTBOX_POLL_SECONDS = 0.02
    try:
        await ob.start()
        for _ in range(50):
            if got:
                break
            await asyncio.sleep(0.02)
        await ob.stop()
    finally:
        Config.OUTBOX_POLL_SECONDS = old_poll
    assert got == ["test"] and db.rows[1]["status"] == "sent"
    assert not ob.running and ob._tasks == []


def test_jsonable_converts_asyncpg_types():
    from decimal import Decimal
    value = {"a": Decimal("1.5"), "b": datetime(2026, 1, 1, tzinfo=timezone.utc), "c": (Decimal(2), {3: "x"})}
    out = jsonable(value)
    assert out == {"a": 1.5, "b": "2026-01-01T00:00:00+00:00", "c": [2.0, {"3": "x"}]}
    json.dumps(out)

    class Weird:
        def items(self):
            return [("k", 1)]

    assert jsonable(Weird()) == {"k": 1}


def _quiet_window_covering_now():
    now_local = datetime.now(timezone.utc)
    return ((now_local.hour - 1) % 24) * 60, ((now_local.hour + 2) % 24) * 60


@pytest.mark.asyncio
async def test_quiet_hours_gate_retries_not_just_publishes():
    """A retry whose backoff lands inside a quiet window must wait for the
    window to end instead of waking the chat (and must not burn an attempt)."""
    db = MemoryDB()
    ob = Outbox(db)
    start, end = _quiet_window_covering_now()
    await ob.publish("band", {}, [target(1, quiet_start=start, quiet_end=end, timezone="UTC")], dedupe_key="q")
    # Simulate a retry: the row is due again while still inside the window.
    db.rows[1]["next_attempt_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.rows[1]["locked_at"] = None
    sent = []

    async def sender(row):
        sent.append(row["id"])
        return row["id"]

    rows = await db.claim_outbox("discord", 10)
    assert await ob._deliver(rows[0], sender) is False      # requeued, not attempted
    assert sent == []                                       # nothing was sent
    assert db.rows[1]["status"] == "pending"
    assert db.rows[1]["attempts"] == 0                      # quiet requeue costs no attempt
    assert db.rows[1]["next_attempt_at"] > datetime.now(timezone.utc) + timedelta(minutes=30)
    assert ob.stats["requeued"] == 1


@pytest.mark.asyncio
async def test_send_timeout_is_recorded_as_a_failure(monkeypatch):
    db = MemoryDB()
    ob = Outbox(db)
    monkeypatch.setattr(Config, "OUTBOX_SEND_TIMEOUT_SECONDS", 0.05)
    await ob.publish("test", {}, [target(1)], dedupe_key="t:1")

    async def hanging(row):
        await asyncio.sleep(5)
        return 1

    rows = await db.claim_outbox("discord", 10)
    assert await ob._deliver(rows[0], hanging) is True      # a send was attempted
    assert db.rows[1]["status"] == "pending"                # retryable, not dead
    assert "TimeoutError" in db.rows[1]["error"]
    assert ob.stats["failed"] == 1 and ob.stats["sent"] == 0


@pytest.mark.asyncio
async def test_bookkeeping_failure_after_send_does_not_dead_letter():
    """If the message went out but recording it fails, the row must not be
    treated as a send failure (which would re-send and eventually dead-letter
    a message the user already received)."""
    db = MemoryDB()
    ob = Outbox(db)
    await ob.publish("test", {}, [target(1)], dedupe_key="t:1")

    async def sender(row):
        return 123

    async def broken_mark(row_id, platform_message_id=None):
        raise RuntimeError("db blip")

    db.mark_outbox_sent = broken_mark
    rows = await db.claim_outbox("discord", 10)
    assert await ob._deliver(rows[0], sender) is True
    assert db.rows[1]["status"] == "pending"                # neither sent nor dead
    assert db.rows[1]["locked_at"] is not None              # still locked → reclaimed later
    assert ob.stats == {"sent": 0, "failed": 0, "dead": 0, "requeued": 0}


@pytest.mark.asyncio
async def test_worker_isolates_a_row_whose_failure_recording_crashes():
    """One row whose bookkeeping raises must not abandon the rest of the
    claimed batch (they would sit locked until the stale-lock window)."""
    db = MemoryDB()
    ob = Outbox(db)
    await ob.publish("test", {}, [target(1)], dedupe_key="t:1")
    await ob.publish("test", {}, [target(1)], dedupe_key="t:2")
    orig_failed = db.mark_outbox_failed

    async def flaky_failed(row_id, error, retry_seconds=None, dead=False):
        if row_id == 1:
            raise RuntimeError("db blip while recording failure")
        return await orig_failed(row_id, error, retry_seconds, dead)

    db.mark_outbox_failed = flaky_failed
    sent = []

    async def sender(row):
        if row["id"] == 1:
            raise RuntimeError("send boom")
        sent.append(row["id"])
        return row["id"]

    ob.set_sender("discord", sender)
    old_poll = Config.OUTBOX_POLL_SECONDS
    Config.OUTBOX_POLL_SECONDS = 0.02
    try:
        await ob.start()
        for _ in range(100):
            if sent:
                break
            await asyncio.sleep(0.02)
        await ob.stop()
    finally:
        Config.OUTBOX_POLL_SECONDS = old_poll
    assert sent == [2] and db.rows[2]["status"] == "sent"
    assert db.rows[1]["status"] == "pending" and db.rows[1]["locked_at"] is not None


@pytest.mark.asyncio
async def test_worker_still_drains_everything_despite_pacing_requeues(monkeypatch):
    """The hot-loop guard must not starve delivery: pacing-requeued rows are
    delivered once their window opens."""
    db = MemoryDB()
    ob = Outbox(db)
    monkeypatch.setattr(Config, "DISCORD_RATE_LIMIT", (1, 0.3))
    monkeypatch.setattr(Config, "OUTBOX_POLL_SECONDS", 0.02)
    sent = []

    async def sender(row):
        sent.append(row["id"])
        return row["id"]

    ob.set_sender("discord", sender)
    for i in range(3):
        await ob.publish("test", {}, [target(1)], dedupe_key=f"t:1:{i}")
    await ob.start()
    try:
        for _ in range(200):
            if len(sent) == 3:
                break
            await asyncio.sleep(0.02)
    finally:
        await ob.stop()
    assert sorted(sent) == [1, 2, 3]
    assert all(r["status"] == "sent" for r in db.rows.values())


@pytest.mark.asyncio
async def test_enqueue_outbox_is_atomic():
    """All rows of a publish land in one transaction (no partial fan-out)."""
    from db import Database
    events = []

    class FakeTx:
        async def __aenter__(self):
            events.append("tx_begin")
            return self

        async def __aexit__(self, *exc):
            events.append("tx_end")
            return False

    class FakeConn:
        def transaction(self):
            return FakeTx()

        async def execute(self, *args):
            events.append("insert")
            return "INSERT 0 1"

    class FakeAcquire:
        async def __aenter__(self):
            return FakeConn()

        async def __aexit__(self, *exc):
            return False

    class FakePool:
        def acquire(self):
            return FakeAcquire()

    db = Database()
    db.pool = FakePool()
    now = datetime.now(timezone.utc)
    rows = [
        {"kind": "band", "coin_id": 1, "target_id": tid, "platform": "discord",
         "destination_id": 10 + tid, "dedupe_key": "a", "payload_json": "{}",
         "status": "pending", "next_attempt_at": now}
        for tid in (1, 2)
    ]
    assert await db.enqueue_outbox(rows) == 2
    assert events == ["tx_begin", "insert", "insert", "tx_end"]
