import pytest

from hotload.config import Settings
from hotload.security import UnsafeURL, validate_url


def PUBLIC(host, port):
    return [(2, 1, 6, "", ("93.184.216.34", port))]


def PRIVATE(host, port):
    return [(2, 1, 6, "", ("10.0.0.5", port))]


def test_accepts_public_https():
    assert validate_url("https://example.com/v?x=1", Settings(), resolve=PUBLIC) == "https://example.com/v?x=1"


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com/a", "javascript:alert(1)",
    "http://user:pw@example.com/", "http:///nohost", "http://127.0.0.1/", "http://[::1]/",
    "http://169.254.169.254/latest/meta-data", "http://10.1.2.3/", "http://192.168.0.1:8080/",
])
def test_rejects_unsafe(url):
    with pytest.raises(UnsafeURL):
        validate_url(url, Settings(), resolve=PUBLIC)


def test_rejects_hostname_resolving_to_private():
    with pytest.raises(UnsafeURL):
        validate_url("https://evil.example/", Settings(), resolve=PRIVATE)


def test_blocklist_and_allowlist():
    with pytest.raises(UnsafeURL):
        validate_url("https://sub.bad.example/", Settings(blocked_hosts=["bad.example"]), resolve=PUBLIC)
    with pytest.raises(UnsafeURL):
        validate_url("https://other.example/", Settings(allowed_hosts=["good.example"]), resolve=PUBLIC)
    validate_url("https://cdn.good.example/", Settings(allowed_hosts=["good.example"]), resolve=PUBLIC)


def test_rejects_overlong():
    with pytest.raises(UnsafeURL):
        validate_url("https://example.com/" + "a" * 3000, Settings(), resolve=PUBLIC)


# --- behind the egress filter the app has no outside DNS; the filtering proxy resolves and decides ---------------------

def _no_dns(host, port):
    import socket

    raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")


def test_an_unresolvable_name_is_refused_without_the_egress_filter():
    with pytest.raises(UnsafeURL, match="cannot be resolved"):
        validate_url("https://example.com/v", Settings(), resolve=_no_dns)


def test_behind_the_egress_filter_an_unresolvable_name_is_left_to_the_proxy():
    s = Settings(egress_filtered=True)
    assert validate_url("https://example.com/v", s, resolve=_no_dns) == "https://example.com/v"


@pytest.mark.parametrize("url", ["http://10.0.0.1/", "http://169.254.169.254/", "http://[::ffff:10.0.0.1]/", "http://127.0.0.1:8000/"])
def test_behind_the_egress_filter_internal_literals_are_still_refused_locally(url):
    with pytest.raises(UnsafeURL):
        validate_url(url, Settings(egress_filtered=True), resolve=_no_dns)


def test_behind_the_egress_filter_a_name_that_resolves_to_a_private_address_is_still_refused():
    private = lambda host, port: [(2, 1, 6, "", ("10.1.2.3", port))]  # noqa: E731 - e.g. the compose service names
    with pytest.raises(UnsafeURL, match="non-public"):
        validate_url("http://redis:6379/", Settings(egress_filtered=True), resolve=private)


def test_behind_the_egress_filter_blocked_sites_are_still_refused():
    with pytest.raises(UnsafeURL, match="blocked"):
        validate_url("https://bad.example/v", Settings(egress_filtered=True, blocked_hosts=["bad.example"]), resolve=_no_dns)
