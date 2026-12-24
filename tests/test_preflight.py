import json
import tempfile
from pathlib import Path

from hotload import preflight
from hotload.config import Settings
from hotload.preflight import FAIL, OK, WARN, check

HAVE_ALL = lambda tool: f"/usr/bin/{tool}"  # noqa: E731


def levels(findings, topic):
    return {f.level for f in findings if f.topic == topic}


def web_build(**pages) -> Path:
    """A built web app whose legal pages hold the given text (default: finished pages)."""
    web = Path(tempfile.mkdtemp())
    (web / "legal").mkdir()
    for name in ("terms", "privacy", "copyright"):
        text = pages.get(name, f"# {name}\n\nOperated by Example Ltd, 1 Example Street. See the [Report page](/report/).")
        if text is not None:
            (web / "legal" / f"{name}.md").write_text(text)
    return web


GOOD_HOSTED = dict(web_dir=web_build(), quotas_enabled=True, secret_key="x" * 40, public_url="https://hotload.example",
                   database_url="postgresql+asyncpg://u:p@db/hotload", redis_url="redis://redis:6379/0",
                   storage_backend="s3", s3_bucket="b", trust_proxy_headers=True, egress_filtered=True, metrics_token="m" * 20,
                   btcpay_url="https://btcpay.example", btcpay_store_id="s", btcpay_api_key="k", btcpay_webhook_secret="w")


def test_a_correct_hosted_configuration_has_no_failures():
    found = check(Settings(**GOOD_HOSTED), HAVE_ALL)
    assert not [f for f in found if f.level == FAIL], found
    assert levels(found, "secrets") == {OK} and levels(found, "cookies") == {OK}


def test_the_dangerous_mistakes_from_the_review_are_failures_when_hosted():
    bad = dict(quotas_enabled=True, allow_private_targets=True, require_age_gate=False, secret_key="", public_url="http://hotload.example")
    found = check(Settings(**bad), HAVE_ALL)
    for topic in ("ssrf", "compliance", "secrets", "transport", "cookies", "database"):
        assert FAIL in levels(found, topic), topic


def test_self_hosting_is_judged_more_leniently_but_the_ssrf_bypass_still_fails():
    found = check(Settings(), HAVE_ALL)
    assert not [f for f in found if f.level == FAIL]
    assert FAIL in levels(check(Settings(allow_private_targets=True), HAVE_ALL), "ssrf")


def test_https_public_url_makes_cookies_secure_and_explicit_override_is_flagged():
    assert levels(check(Settings(public_url="https://h.example"), HAVE_ALL), "cookies") == {OK}
    assert WARN in levels(check(Settings(public_url="https://h.example", cookie_secure=False), HAVE_ALL), "cookies")


def test_unconfirmed_egress_filter_and_paystack_policy_are_called_out():
    found = check(Settings(quotas_enabled=True, secret_key="x" * 40, paystack_secret_key="sk_live_x"), HAVE_ALL)
    assert WARN in levels(found, "egress") and any("adult" in f.message for f in found if f.topic == "payments")


def test_missing_tools_and_unsafe_integrations():
    found = check(Settings(), lambda t: None)
    assert FAIL in levels(found, "tools") and WARN in levels(found, "tools")
    assert FAIL in levels(check(Settings(btcpay_url="http://btcpay.example"), HAVE_ALL), "payments")
    assert FAIL in levels(check(Settings(telegram_bot_token="1:x"), HAVE_ALL), "bot")
    assert FAIL in levels(check(Settings(storage_backend="s3", s3_bucket="b", s3_prefix=""), HAVE_ALL), "storage")


def test_cli_exit_status_and_json(monkeypatch, capsys):
    monkeypatch.setattr(preflight, "get_settings", lambda: Settings(allow_private_targets=True))
    assert preflight.main([]) == 1 and "FAIL" in capsys.readouterr().out
    monkeypatch.setattr(preflight, "get_settings", lambda: Settings(**GOOD_HOSTED))
    monkeypatch.setattr(preflight.shutil, "which", HAVE_ALL)
    assert preflight.main(["--json"]) == 0
    assert isinstance(json.loads(capsys.readouterr().out), list)


MAIL = dict(smtp_host="smtp.example", mail_from="Hotload <no-reply@hotload.example>")


def test_email_checks():
    on = check(Settings(**GOOD_HOSTED, **MAIL), HAVE_ALL)
    assert OK in levels(on, "email") and FAIL not in levels(on, "email")
    half = check(Settings(**{**GOOD_HOSTED, "public_url": None}, smtp_host="smtp.example"), HAVE_ALL)
    assert WARN in levels(half, "email")  # configured host but mail cannot turn on
    plain = check(Settings(**GOOD_HOSTED, **MAIL, smtp_security="none"), HAVE_ALL)
    assert FAIL in levels(plain, "email")  # clear-text SMTP to a remote host, hosted
    local = check(Settings(**{**GOOD_HOSTED}, smtp_host="localhost", mail_from="a@hotload.example", smtp_security="none"), HAVE_ALL)
    assert FAIL not in levels(local, "email")  # a local relay is fine
    stuck = check(Settings(**GOOD_HOSTED, require_verified_email=True), HAVE_ALL)
    assert FAIL in levels(stuck, "email")  # nobody could ever verify


def test_hosted_without_a_mail_provider_is_warned():
    assert WARN in levels(check(Settings(**GOOD_HOSTED), HAVE_ALL), "email")


def test_discord_checks():
    pub = "ab" * 32
    ok_cfg = dict(discord_public_key=pub, discord_application_id="123")
    on = check(Settings(**GOOD_HOSTED, **ok_cfg), HAVE_ALL)
    assert FAIL not in levels(on, "bot")
    half = check(Settings(**GOOD_HOSTED, discord_public_key=pub), HAVE_ALL)
    assert WARN in levels(half, "bot")                       # no application id: the bot stays off
    insecure = check(Settings(**{**GOOD_HOSTED, "public_url": "http://hotload.example"}, **ok_cfg), HAVE_ALL)
    assert FAIL in levels(insecure, "bot")                   # Discord only calls https endpoints


def test_scheduling_checks():
    base = check(Settings(**GOOD_HOSTED, **MAIL), HAVE_ALL)
    assert not [f for f in base if f.topic == "scheduling" and f.level != "INFO"]
    greedy = check(Settings(**GOOD_HOSTED, **MAIL, max_scheduled_running=6), HAVE_ALL)
    assert WARN in levels(greedy, "scheduling")                      # could take every worker slot
    off = check(Settings(**GOOD_HOSTED, **MAIL, max_scheduled_running=6, scheduled_enabled=False), HAVE_ALL)
    assert "scheduling" not in {f.topic for f in off}


def test_legal_pages_must_be_published_and_finished_when_hosted():
    ok = check(Settings(**GOOD_HOSTED), HAVE_ALL)
    assert levels(ok, "legal") == {OK}
    draft = check(Settings(**{**GOOD_HOSTED, "web_dir": web_build(terms="Operated by [COMPANY NAME].",
                                                                  copyright="We reply within [24-72 hours].")}), HAVE_ALL)
    failed = [f.message for f in draft if f.topic == "legal" and f.level == FAIL]
    assert len(failed) == 2 and any("/legal/terms/" in m for m in failed) and any("/legal/copyright/" in m for m in failed)
    missing = check(Settings(**{**GOOD_HOSTED, "web_dir": web_build(privacy=None)}), HAVE_ALL)
    assert any("/legal/privacy/ is not published" in f.message for f in missing if f.level == FAIL)
    no_build = check(Settings(**{**GOOD_HOSTED, "web_dir": None}), HAVE_ALL)
    assert FAIL in levels(no_build, "legal")
    self_hosted = check(Settings(**{**GOOD_HOSTED, "quotas_enabled": False, "web_dir": None}), HAVE_ALL)
    assert levels(self_hosted, "legal") == set()  # a private instance needs no public legal pages


def test_the_shipped_drafts_are_not_publishable_as_they_are():
    drafts = Path(__file__).resolve().parents[1] / "docs" / "legal"
    for name in ("TERMS.md", "PRIVACY.md", "DMCA.md"):
        assert preflight.PLACEHOLDER.search((drafts / name).read_text()), name
