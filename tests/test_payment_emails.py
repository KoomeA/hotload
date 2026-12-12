"""Receipts and notices about payments: who gets what, exactly once, and never at the cost of the money side."""

import hashlib
import hmac
import json
import time

import httpx
import pytest
from fakeredis import FakeAsyncRedis
from fastapi.testclient import TestClient

from hotload.api.app import create_app
from hotload.billing.base import Verified
from hotload.billing.service import BillingService
from hotload.config import Settings
from hotload.db import Database

DAY = 86400
PS_KEY = "sk_test_secret"
PW = "correct horse battery"
SELLER = r"Example Ltd\n1 Example Street\nCompany no. 12345"


class FakeMailer:
    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []

    async def send(self, to, subject, body):
        self.sent.append((to, subject, body))


@pytest.fixture
async def db(tmp_path):
    d = Database(Settings(data_dir=tmp_path))
    await d.migrate()
    yield d
    await d.dispose()


@pytest.fixture
def mailer():
    return FakeMailer()


def service(db, mailer, tmp_path, **kw):
    cfg = Settings(data_dir=tmp_path, public_url="https://hotload.test", receipt_seller=SELLER, **kw)
    return BillingService(cfg, db, {}, mailer=mailer)


async def paid(svc, db, user, plan="premium_30"):
    p = await db.create_payment(user_id=user.id, provider="paystack", plan=plan, amount_minor=999, currency="USD")
    return await svc.apply(p, Verified("paid", 999, "USD"))


async def test_a_granted_payment_sends_one_receipt(db, mailer, tmp_path):
    svc = service(db, mailer, tmp_path)
    user = await db.add_user(email="a@example.com", password_hash="x")
    p = await paid(svc, db, user)
    await svc.apply(p, Verified("paid", 999, "USD"))  # a replayed webhook
    await svc.idle()
    assert len(mailer.sent) == 1
    to, subject, body = mailer.sent[0]
    assert to == "a@example.com" and subject == "Receipt for your Hotload payment (Premium, 30 days)"
    for part in (f"Receipt reference: {p.id}", "Item: Premium, 30 days", "Amount paid: 9.99 USD", "Paid with: Paystack",
                 "Your Premium plan is active until", "https://hotload.test/account/",
                 "Sold by:\nExample Ltd\n1 Example Street\nCompany no. 12345"):
        assert part in body, part


async def test_receipt_shows_the_expiry_after_stacking(db, mailer, tmp_path):
    svc = service(db, mailer, tmp_path)
    user = await db.add_user(email="a@example.com", password_hash="x")
    await paid(svc, db, user)
    await paid(svc, db, user)
    await svc.idle()
    expires = (await db.user_by_id(user.id)).tier_expires
    assert abs(expires - (time.time() + 60 * DAY)) < 60
    assert time.strftime("%d %B %Y", time.gmtime(expires)).lstrip("0") in mailer.sent[1][2]


async def test_a_held_payment_says_it_is_being_checked(db, mailer, tmp_path):
    svc = service(db, mailer, tmp_path)
    user = await db.add_user(email="a@example.com", password_hash="x")
    await paid(svc, db, user, "pro_30")
    held = await paid(svc, db, user, "premium_30")  # a lower plan while Pro is active is held, not granted
    await svc.idle()
    assert held.status == "held"
    assert [s for _, s, _ in mailer.sent] == ["Receipt for your Hotload payment (Pro, 30 days)",
                                              "We received your Hotload payment and are checking it"]
    assert held.id in mailer.sent[1][2] and "Your Pro plan is active until" in mailer.sent[1][2]


async def test_a_refund_sends_one_notice_with_the_plan_left(db, mailer, tmp_path):
    svc = service(db, mailer, tmp_path)
    user = await db.add_user(email="a@example.com", password_hash="x")
    p = await paid(svc, db, user)
    for _ in range(3):  # admin double click, then the provider's own webhook: only the first changes anything
        await svc.reverse(p.id, "refund", "admin1")
    await svc.idle()
    assert [s for _, s, _ in mailer.sent] == ["Receipt for your Hotload payment (Premium, 30 days)",
                                              "Your Hotload payment was refunded"]
    body = mailer.sent[1][2]
    assert "9.99 USD" in body and p.id in body and "Your account is now on the free plan." in body


async def test_dispute_then_win_then_chargeback_notices(db, mailer, tmp_path):
    svc = service(db, mailer, tmp_path)
    user = await db.add_user(email="a@example.com", password_hash="x")
    p = await paid(svc, db, user)
    await svc.reverse(p.id, "dispute", "provider:paystack")
    await svc.reverse(p.id, "dispute_won", "admin1")
    await svc.reverse(p.id, "chargeback", "admin1")
    await svc.idle()
    subjects = [s for _, s, _ in mailer.sent[1:]]
    assert subjects == ["Your Hotload plan is paused while a payment dispute is open", "Your Hotload plan is restored",
                        "Your Hotload payment was reversed by your bank"]
    assert "free plan" in mailer.sent[1][2] and "active until" in mailer.sent[2][2] and "free plan" in mailer.sent[3][2]


async def test_no_mail_without_a_mailer_or_a_public_url(db, mailer, tmp_path):
    user = await db.add_user(email="a@example.com", password_hash="x")
    quiet = BillingService(Settings(data_dir=tmp_path, public_url="https://hotload.test"), db, {}, mailer=None)
    p = await paid(quiet, db, user)
    no_url = BillingService(Settings(data_dir=tmp_path), db, {}, mailer=mailer)
    await no_url.reverse(p.id, "refund", "admin1")
    await no_url.idle()
    assert mailer.sent == [] and (await db.get_payment(p.id)).status == "refunded"


async def test_a_broken_mailer_never_breaks_the_payment(db, tmp_path, logs):
    class Broken:
        async def send(self, *_):
            raise RuntimeError("smtp down")

    svc = service(db, Broken(), tmp_path)
    user = await db.add_user(email="a@example.com", password_hash="x")
    p = await paid(svc, db, user)
    await svc.idle()
    assert p.status == "paid" and (await db.user_by_id(user.id)).tier == "premium"
    assert "payment email failed" in logs.text and "smtp down" not in logs.text


async def test_a_slow_mailer_does_not_hold_up_the_caller(db, tmp_path):
    import asyncio

    release = asyncio.Event()

    class Slow:
        sent = 0

        async def send(self, *_):
            await release.wait()
            Slow.sent += 1

    svc = service(db, Slow(), tmp_path)
    user = await db.add_user(email="a@example.com", password_hash="x")
    p = await asyncio.wait_for(paid(svc, db, user), 5)  # returns while the email is still stuck
    assert p.status == "paid" and Slow.sent == 0
    release.set()
    await svc.idle()
    assert Slow.sent == 1


async def test_deleted_account_gets_nothing_and_nothing_fails(db, mailer, tmp_path):
    svc = service(db, mailer, tmp_path)
    user = await db.add_user(email="a@example.com", password_hash="x")
    p = await paid(svc, db, user)
    await svc.idle()
    await db.delete_user(user.id)
    await svc.reverse(p.id, "refund", "admin1")
    await svc.idle()
    assert len(mailer.sent) == 1  # the receipt only


# --- through the app: a signed provider webhook, then an admin refund ----------------------------------------------

def test_webhook_payment_and_admin_refund_email_the_customer(tmp_path, monkeypatch, mailer):
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port, *a, **k: [(2, 1, 6, "", ("93.184.216.34", port))])

    def paystack(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/transaction/verify/"):
            return httpx.Response(200, json={"status": True, "data": {"status": "success", "amount": 999, "currency": "USD"}})
        if request.url.path == "/refund":
            return httpx.Response(200, json={"status": True, "data": {"id": 9, "status": "pending"}})
        return httpx.Response(404, json={})

    cfg = Settings(data_dir=tmp_path, rate_limit_per_minute=1000, secret_key="s", paystack_secret_key=PS_KEY,
                   public_url="https://hotload.test", smtp_host="smtp.test", mail_from="Hotload <no-reply@hotload.test>",
                   secure_cookies=False, cookie_secure=False)

    async def enqueue(_, _queue=None):
        pass

    app = create_app(cfg, redis=FakeAsyncRedis(decode_responses=True), enqueue=enqueue, mailer=mailer,
                     http_client=httpx.AsyncClient(transport=httpx.MockTransport(paystack)))
    with TestClient(app, base_url="http://testserver") as c:
        uid = c.post("/api/v1/auth/register", json={"email": "buyer@example.com", "password": PW}).json()["id"]
        c.post("/api/v1/auth/logout")
        db = app.state.db
        p = c.portal.call(lambda: db.create_payment(user_id=uid, provider="paystack", plan="pro_30", amount_minor=999,
                                                    currency="USD"))
        body = json.dumps({"event": "charge.success", "data": {"reference": p.id}}).encode()
        sig = hmac.new(PS_KEY.encode(), body, hashlib.sha512).hexdigest()
        assert c.post("/api/v1/billing/webhooks/paystack", content=body,
                      headers={"x-paystack-signature": sig, "content-type": "application/json"}).status_code == 200
        c.post("/api/v1/auth/register", json={"email": "boss@example.com", "password": PW})
        assert c.portal.call(db.set_admin, "boss@example.com", True)
        c.post("/api/v1/auth/login", json={"email": "boss@example.com", "password": PW})
        assert c.post(f"/api/v1/admin/payments/{p.id}/refund", json={"through_provider": True}).status_code == 200
        c.portal.call(app.state.billing.idle)
    mine = [(s, b) for to, s, b in mailer.sent if to == "buyer@example.com" and "Confirm" not in s]
    assert [s for s, _ in mine] == ["Receipt for your Hotload payment (Pro, 30 days)", "Your Hotload payment was refunded"]


# --- the email says what actually happened to the plan ---------------------------------------------------------------

async def test_a_chargeback_after_a_dispute_does_not_claim_to_take_time_twice(db, mailer, tmp_path):
    svc = service(db, mailer, tmp_path)
    user = await db.add_user(email="a@example.com", password_hash="x")
    p = await paid(svc, db, user)
    await svc.reverse(p.id, "dispute", "provider:paystack")
    await svc.reverse(p.id, "chargeback", "admin1")
    await svc.idle()
    dispute, chargeback = mailer.sent[1][2], mailer.sent[2][2]
    assert "taken off your plan" in dispute
    assert "taken off" not in chargeback and "free plan" in chargeback  # the dispute already took it


async def test_a_higher_plan_left_alone_is_described_as_such(db, mailer, tmp_path):
    svc = service(db, mailer, tmp_path)
    user = await db.add_user(email="a@example.com", password_hash="x")
    cheap = await paid(svc, db, user, "premium_30")
    await paid(svc, db, user, "pro_30")  # an upgrade: Pro now
    await svc.reverse(cheap.id, "chargeback", "admin1")
    await svc.idle()
    _, subject, body = mailer.sent[-1]
    assert subject == "Your Hotload payment was reversed by your bank"
    assert "taken off" not in body and "higher plan active now, so it was left as it is" in body
    assert "Your Pro plan is active until" in body


async def test_a_won_dispute_that_cannot_be_granted_says_so(db, mailer, tmp_path):
    svc = service(db, mailer, tmp_path)
    user = await db.add_user(email="a@example.com", password_hash="x")
    p = await paid(svc, db, user, "premium_30")
    await svc.reverse(p.id, "dispute", "provider:paystack")
    await paid(svc, db, user, "pro_30")  # bought Pro while the dispute was open
    await svc.reverse(p.id, "dispute_won", "admin1")
    await svc.idle()
    _, subject, body = mailer.sent[-1]
    assert (await db.get_payment(p.id)).status == "held"
    assert subject == "The dispute about your Hotload payment is closed" and "credit or refund you" in body
    assert "already has a higher plan" not in body


async def test_changes_racing_on_one_payment_email_in_the_order_they_were_made(db, mailer, tmp_path, monkeypatch):
    """The first change's email is slow to write (a slow database read). The second change must not overtake it."""
    import asyncio

    svc = service(db, mailer, tmp_path)
    user = await db.add_user(email="a@example.com", password_hash="x")
    p = await paid(svc, db, user)
    await svc.idle()
    real, delays = db.user_by_id, [0.3]

    async def slow_first(user_id):
        await asyncio.sleep(delays.pop() if delays else 0)
        return await real(user_id)

    monkeypatch.setattr(db, "user_by_id", slow_first)
    first = asyncio.create_task(svc.reverse(p.id, "dispute", "provider:paystack"))
    await asyncio.sleep(0.05)  # the dispute is recorded and its email is being written
    await svc.reverse(p.id, "chargeback", "admin1")
    await first
    await svc.idle()
    assert [e["kind"] for e in await db.payment_events(p.id)] == ["dispute", "chargeback"]
    assert [s for _, s, _ in mailer.sent[1:]] == ["Your Hotload plan is paused while a payment dispute is open",
                                                  "Your Hotload payment was reversed by your bank"]


async def test_emails_still_stuck_at_shutdown_are_logged(db, tmp_path, logs):
    import asyncio

    class Stuck:
        async def send(self, *_):
            await asyncio.sleep(60)

    svc = service(db, Stuck(), tmp_path)
    user = await db.add_user(email="a@example.com", password_hash="x")
    p = await paid(svc, db, user)
    await svc.idle(timeout=0.05)
    assert "payment email NOT SENT before shutdown" in logs.text and p.id in logs.text
    for task in list(svc._mail_tasks):
        task.cancel()
