"""Metrics for alerting and autoscaling: queue backlog, what needs a person, response classes, database health."""

import time

import pytest
from fakeredis import FakeAsyncRedis

from hotload import engine, metrics, scheduler, tiers

PW = "correct horse battery"


def scrape(client) -> dict[str, float]:
    out = {}
    for line in client.get("/metrics").text.splitlines():
        if line and not line.startswith("#"):
            name, value = line.rsplit(" ", 1)
            out[name] = float(value)
    return out


async def test_queue_depth_counts_waiting_jobs_only():
    r = FakeAsyncRedis(decode_responses=True)
    now = 1_800_000_000.0
    ms = now * 1000
    await r.zadd("arq:queue", {"waiting-old": ms - 90_000, "waiting-new": ms - 5_000, "running": ms - 200_000,
                               "deferred": ms + 60_000})
    await r.set(metrics.ARQ_IN_PROGRESS + "running", "1")
    await r.zadd(tiers.PRIORITY_QUEUE, {"p1": ms - 1_000})
    lines = await metrics.queue_lines(r, {"arq:queue": "default", tiers.PRIORITY_QUEUE: "priority"}, now)
    assert 'hotload_queue_depth{queue="default"} 2' in lines  # the running and the deferred job are not waiting
    assert 'hotload_queue_oldest_seconds{queue="default"} 90' in lines  # not 200: the running job is not waiting
    assert 'hotload_queue_depth{queue="priority"} 1' in lines
    assert "hotload_jobs_running 1" in lines


async def test_empty_queue_reports_zero_not_nothing():
    lines = await metrics.queue_lines(FakeAsyncRedis(decode_responses=True), {"arq:queue": "default"}, time.time())
    assert lines == ['hotload_queue_depth{queue="default"} 0', 'hotload_queue_oldest_seconds{queue="default"} 0',
                     "hotload_jobs_running 0"]


def test_metrics_endpoint_reports_backlog_and_what_needs_a_person(client):
    state = client.app.state
    now = time.time()
    client.portal.call(lambda: state.redis.zadd("arq:queue", {"j1": (now - 30) * 1000}))
    client.portal.call(lambda: state.redis.zadd(scheduler.RUNNING, {"rec1": now + 600, "stale": now - 5}))
    m = scrape(client)
    assert m['hotload_queue_depth{queue="default"}'] == 1 and m['hotload_queue_oldest_seconds{queue="default"}'] >= 30
    assert m['hotload_queue_depth{queue="priority"}'] == 0
    assert m["hotload_scheduled_running"] == 1  # an entry past its finish-by time has self-healed away
    assert m["hotload_db_up"] == 1
    # every label value is present at 0, so an alert on "> 0" resolves cleanly once the item is handled
    assert m['hotload_payments_attention{status="held"}'] == 0 and m['hotload_reports_open{kind="csam"}'] == 0

    db = state.db
    uid = client.post("/api/v1/auth/register", json={"email": "a@example.com", "password": PW}).json()["id"]
    pro = client.portal.call(lambda: db.create_payment(user_id=uid, provider="paystack", plan="pro_30", amount_minor=1, currency="USD"))
    assert client.portal.call(db.complete_payment, pro.id) == "granted"
    cheap = client.portal.call(lambda: db.create_payment(user_id=uid, provider="paystack", plan="premium_30", amount_minor=1, currency="USD"))
    assert client.portal.call(db.complete_payment, cheap.id) == "held"  # a cheaper plan never extends a higher one
    client.portal.call(lambda: db.reverse_payment(pro.id, "dispute", "provider:paystack"))
    client.portal.call(lambda: db.add_report(url="https://example.com/x", kind="csam", contact="r@example.com", details=""))
    m = scrape(client)
    assert m['hotload_payments_attention{status="held"}'] == 1
    assert m['hotload_payments_attention{status="disputed"}'] == 1
    assert m['hotload_reports_open{kind="csam"}'] == 1 and m['hotload_reports_open{kind="copyright"}'] == 0
    assert 0 <= m['hotload_reports_oldest_open_seconds{kind="csam"}'] < 60
    assert m['hotload_reports_oldest_open_seconds{kind="copyright"}'] == 0


async def test_report_age_is_the_oldest_open_one(tmp_path):
    from hotload.config import Settings
    from hotload.db import Database

    db = Database(Settings(data_dir=tmp_path))
    await db.migrate()
    try:
        old = await db.add_report(url="https://example.com/a", kind="copyright", contact="r@example.com", details="")
        await db.add_report(url="https://example.com/b", kind="copyright", contact="r@example.com", details="")
        handled = await db.add_report(url="https://example.com/c", kind="abuse", contact="r@example.com", details="")
        await db.resolve_report(handled.id, "actioned")
        later = old.created + 2 * 86400
        g = await db.attention_counts(now=later)
        assert g[("hotload_reports_open", (("kind", "copyright"),))] == 2
        assert g[("hotload_reports_oldest_open_seconds", (("kind", "copyright"),))] == pytest.approx(2 * 86400, abs=5)
        assert g[("hotload_reports_oldest_open_seconds", (("kind", "abuse"),))] == 0  # handled reports do not count
    finally:
        await db.dispose()


def test_database_outage_is_reported_without_hiding_the_queue(client, monkeypatch):
    async def down(now=None):
        raise OSError("connection refused")

    monkeypatch.setattr(client.app.state.db, "attention_counts", down)
    m = scrape(client)
    assert m["hotload_db_up"] == 0 and 'hotload_queue_depth{queue="default"}' in m


def test_a_hanging_database_reports_down_instead_of_stalling_the_scrape(client, monkeypatch):
    import asyncio

    async def hang(now=None):
        await asyncio.sleep(3600)

    monkeypatch.setattr(client.app.state.db, "attention_counts", hang)
    real_wait_for = asyncio.wait_for
    monkeypatch.setattr(asyncio, "wait_for", lambda aw, timeout: real_wait_for(aw, 0.2))  # 5 s in production
    started = time.monotonic()
    m = scrape(client)
    assert m["hotload_db_up"] == 0 and time.monotonic() - started < 3


def test_responses_are_counted_by_class(client, monkeypatch):
    class Broken:
        def values(self):
            raise RuntimeError("bug")

    client.get("/healthz")
    client.get("/api/v1/jobs/nope")
    client.post("/api/v1/jobs", json={"url": "https://example.com/v"}, headers={"origin": "https://evil.example"})
    with monkeypatch.context() as mp, pytest.raises(RuntimeError):
        mp.setattr(engine, "PRESETS", Broken())  # an unhandled exception in a route
        client.get("/api/v1/presets")
    m = scrape(client)
    assert m['hotload_http_responses_total{class="2xx"}'] >= 1
    assert m['hotload_http_responses_total{class="4xx"}'] >= 2  # the 404 and the cross-site 403 (outermost counter)
    assert m['hotload_http_responses_total{class="5xx"}'] == 1


def test_counting_never_breaks_a_response(client, monkeypatch):
    async def broken(*a, **k):
        raise ConnectionError("redis down")

    monkeypatch.setattr(metrics, "inc", broken)
    assert client.get("/api/v1/presets").status_code == 200


def test_every_metric_the_alert_rules_use_exists():
    """A renamed metric would silently disable its alert (Prometheus treats an unknown name as "no data")."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    rules = (root / "deploy/monitoring/alerts.yml").read_text()
    source = "\n".join(p.read_text() for p in (root / "src/hotload").rglob("*.py"))
    used = set(re.findall(r"\bhotload_[a-z_]+", rules))
    assert used >= {"hotload_queue_oldest_seconds", "hotload_payments_attention", "hotload_http_responses_total"}
    missing = {m for m in used if not re.search(rf'["\s]{m}[" {{]', source)}
    assert not missing, f"alert rules use metrics the code never emits: {missing}"
