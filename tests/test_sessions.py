"""Signed-in devices: each sign-in is a row the owner can see and end; ending it kills every copy of that cookie."""

import time

import pytest
from fakeredis import FakeAsyncRedis
from fastapi.testclient import TestClient

from hotload import auth
from hotload.api.app import create_app
from hotload.config import Settings
from hotload.db import SESSION_TOUCH_SECONDS, SESSIONS_PER_USER, Database

PW = "correct horse battery"
FIREFOX = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0"
IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
          "Version/18.1 Mobile/15E148 Safari/604.1")


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port, *a, **k: [(2, 1, 6, "", ("93.184.216.34", port))])
    cfg = Settings(data_dir=tmp_path, rate_limit_per_minute=10000, secret_key="s", trust_proxy_headers=True)

    async def enqueue(job_id, _q=None):
        pass

    with TestClient(create_app(cfg, redis=FakeAsyncRedis(decode_responses=True), enqueue=enqueue)) as client:
        yield client


def sign_in(c, ua=FIREFOX, ip="203.0.113.7", register=False) -> str:
    """Signs in as a new browser and returns its cookie (the client keeps it too)."""
    c.cookies.clear()
    path = "/api/v1/auth/register" if register else "/api/v1/auth/login"
    r = c.post(path, json={"email": "u@example.com", "password": PW}, headers={"user-agent": ua, "x-forwarded-for": ip})
    assert r.status_code in (200, 201), r.text
    return c.cookies.get(auth.COOKIE)


def use(c, cookie):
    c.cookies.clear()
    c.cookies.set(auth.COOKIE, cookie)


def listing(c):
    r = c.get("/api/v1/me/sessions")
    assert r.status_code == 200, r.text
    return r.json()["sessions"]


def test_each_sign_in_is_listed_with_a_label_and_a_coarse_network(c):
    sign_in(c, register=True)
    phone = sign_in(c, ua=IPHONE, ip="2001:db8:abcd:12::1")
    use(c, phone)
    rows = listing(c)
    assert [(r["label"], r["network"], r["current"]) for r in rows] == [
        ("Safari on iPhone", "2001:db8:abcd::/48", True), ("Firefox on Windows", "203.0.113.0/24", False)]
    assert set(rows[0]) == {"id", "label", "network", "created", "last_seen", "current"}  # no address, no User-Agent


def test_ending_another_session_signs_that_browser_out_and_only_that_one(c):
    laptop = sign_in(c, register=True)
    phone = sign_in(c, ua=IPHONE)
    use(c, laptop)
    other = next(r["id"] for r in listing(c) if not r["current"])
    assert c.delete(f"/api/v1/me/sessions/{other}").status_code == 204
    assert c.get("/api/v1/me").status_code == 200 and len(listing(c)) == 1
    use(c, phone)
    assert c.get("/api/v1/me").status_code == 401


def test_ending_this_session_signs_out_here(c):
    sign_in(c, register=True)
    me = next(r["id"] for r in listing(c) if r["current"])
    r = c.delete(f"/api/v1/me/sessions/{me}")
    assert r.status_code == 204 and 'hl_session=""' in r.headers["set-cookie"]


def test_nobody_can_end_or_see_someone_else_s_sessions(c):
    victim = sign_in(c, register=True)
    victim_id = listing(c)[0]["id"]
    c.cookies.clear()
    c.post("/api/v1/auth/register", json={"email": "x@example.com", "password": PW})
    assert [r["id"] for r in listing(c)] != [victim_id] and len(listing(c)) == 1
    assert c.delete(f"/api/v1/me/sessions/{victim_id}").status_code == 404
    assert c.delete("/api/v1/me/sessions/nope").status_code == 404
    use(c, victim)
    assert c.get("/api/v1/me").status_code == 200
    c.cookies.clear()
    assert c.get("/api/v1/me/sessions").status_code == 401


def test_an_api_key_cannot_list_or_end_sessions(c):
    sign_in(c, register=True)
    key = c.post("/api/v1/me/keys", json={"name": "k"}).json()["key"]
    c.cookies.clear()
    bearer = {"authorization": f"Bearer {key}"}
    assert c.get("/api/v1/me/sessions", headers=bearer).status_code == 401
    assert c.post("/api/v1/me/sessions/end-others", headers=bearer).status_code == 401


def test_end_others_keeps_this_browser_and_kills_the_rest(c):
    laptop = sign_in(c, register=True)
    phone = sign_in(c, ua=IPHONE)
    tablet = sign_in(c)
    use(c, laptop)
    r = c.post("/api/v1/me/sessions/end-others")
    assert r.status_code == 200 and r.json() == {"ended": 2}
    assert c.get("/api/v1/me").status_code == 200  # re-issued with the new epoch
    assert [row["current"] for row in listing(c)] == [True]
    for gone in (phone, tablet, laptop):  # the laptop's OLD cookie has the old epoch, so a copy of it is dead too
        use(c, gone)
        assert c.get("/api/v1/me").status_code == 401


def test_cookies_from_before_the_device_list_still_work_and_can_be_ended(c):
    uid = c.post("/api/v1/auth/register", json={"email": "u@example.com", "password": PW}).json()["id"]
    old = c.app.state.sessions.issue(uid, 0)  # what the previous release issued: no session id
    use(c, old)
    assert c.get("/api/v1/me").status_code == 200
    r = c.get("/api/v1/me/sessions").json()
    assert r["current_listed"] is False and len(r["sessions"]) == 1  # the registration's own session, not this one
    assert c.post("/api/v1/me/sessions/end-others").json() == {"ended": 1}
    assert c.get("/api/v1/me").status_code == 200  # this browser was moved onto a listed session
    assert [row["current"] for row in listing(c)] == [True]
    use(c, old)
    assert c.get("/api/v1/me").status_code == 401


def test_password_reset_and_logout_all_clear_the_list(c):
    sign_in(c, register=True)
    sign_in(c, ua=IPHONE)
    assert c.post("/api/v1/auth/logout-all").status_code == 204
    sign_in(c)
    assert len(listing(c)) == 1


def test_logout_removes_the_row(c):
    sign_in(c, register=True)
    laptop = sign_in(c, ua=IPHONE)
    assert c.post("/api/v1/auth/logout").status_code == 204
    sign_in(c)
    assert len(listing(c)) == 2  # the registration's session and this one; the phone's is gone
    use(c, laptop)
    assert c.get("/api/v1/me").status_code == 401


# --- straight against the database ---------------------------------------------------------------------------------

@pytest.fixture
async def db(tmp_path):
    d = Database(Settings(data_dir=tmp_path))
    await d.migrate()
    yield d
    await d.dispose()


async def test_last_seen_is_written_at_most_every_few_minutes(db):
    user = await db.add_user(email="a@example.com", password_hash="x")
    t0 = time.time()
    row = await db.start_session(user.id, "Firefox on Linux", "203.0.113.0/24", auth.MAX_AGE, now=t0)
    await db.touch_session(row, "203.0.113.0/24", now=t0 + 60)
    assert (await db.session_user(row.id, user.id))[1].last_seen == t0  # too soon: no write
    await db.touch_session(row, "198.51.100.0/24", now=t0 + 61)  # but a new network is written at once
    seen = (await db.session_user(row.id, user.id))[1]
    assert seen.last_seen == t0 + 61 and seen.network == "198.51.100.0/24"
    await db.touch_session(seen, "198.51.100.0/24", now=t0 + 61 + SESSION_TOUCH_SECONDS)
    assert (await db.session_user(row.id, user.id))[1].last_seen == t0 + 61 + SESSION_TOUCH_SECONDS


async def test_the_list_cannot_grow_without_bound(db):
    user = await db.add_user(email="a@example.com", password_hash="x")
    t0 = time.time() - auth.MAX_AGE - 10
    expired = await db.start_session(user.id, "old", "", auth.MAX_AGE, now=t0)
    now = time.time()
    rows = [await db.start_session(user.id, f"s{i}", "", auth.MAX_AGE, now=now + i) for i in range(SESSIONS_PER_USER + 5)]
    listed = await db.list_sessions(user.id)
    assert len(listed) == SESSIONS_PER_USER
    assert expired.id not in {r["id"] for r in listed} and rows[-1].id == listed[0]["id"]
    assert await db.session_user(rows[0].id, user.id) is None  # the oldest went first


async def test_a_session_row_only_answers_for_its_own_user(db):
    a = await db.add_user(email="a@example.com", password_hash="x")
    b = await db.add_user(email="b@example.com", password_hash="x")
    row = await db.start_session(a.id, "x", "", auth.MAX_AGE)
    assert await db.session_user(row.id, b.id) is None
    assert not await db.end_session(b.id, row.id)
    await db.delete_user(a.id)
    assert await db.session_user(row.id, a.id) is None and await db.list_sessions(a.id) == []


# --- the two helpers ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("ua,label", [
    (FIREFOX, "Firefox on Windows"),
    (IPHONE, "Safari on iPhone"),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
     "Chrome on macOS"),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 Edg/131.0",
     "Edge on Windows"),
    ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36",
     "Chrome on Android"),
    ("curl/8.5.0", "Unknown browser"),
    (None, "Unknown browser"),
])
def test_describe_agent(ua, label):
    assert auth.describe_agent(ua) == label


@pytest.mark.parametrize("ip,net", [
    ("203.0.113.77", "203.0.113.0/24"),
    ("2001:db8:1:2:3::4", "2001:db8:1::/48"),
    ("::ffff:198.51.100.9", "198.51.100.0/24"),
    ("testclient", ""),
    ("", ""),
])
def test_coarse_network(ip, net):
    assert auth.coarse_network(ip) == net


def test_signing_out_with_an_old_cookie_kills_its_copies(c):
    uid = c.post("/api/v1/auth/register", json={"email": "u@example.com", "password": PW}).json()["id"]
    old = c.app.state.sessions.issue(uid, 0)
    use(c, old)
    assert c.post("/api/v1/auth/logout").status_code == 204
    use(c, old)  # a copy taken before the sign-out
    assert c.get("/api/v1/me").status_code == 401


async def test_a_long_lived_session_still_in_use_is_not_purged(db):
    user = await db.add_user(email="a@example.com", password_hash="x")
    now = time.time()
    old = await db.start_session(user.id, "kept", "", auth.MAX_AGE, now=now - auth.MAX_AGE - 100)
    await db.touch_session(old, "", now=now - 60)  # signed in 30+ days ago, its cookie re-issued and used a minute ago
    stale = await db.start_session(user.id, "stale", "", auth.MAX_AGE, now=now - auth.MAX_AGE - 50)
    await db.start_session(user.id, "new", "", auth.MAX_AGE, now=now)
    assert {r["label"] for r in await db.list_sessions(user.id)} == {"kept", "new"}
    assert stale.id not in {r["id"] for r in await db.list_sessions(user.id)}
