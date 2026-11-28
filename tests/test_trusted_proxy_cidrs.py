"""X-Forwarded-For is read only from a peer in TRUSTED_PROXY_CIDRS (#723).

Before #723 the header was read from any connection peer. With
TRUSTED_PROXY_HOPS >= 1, a caller who reached the gateway without passing
through the proxy could send a different valid address in every request and
get a fresh key each time (measured: with hops=1, any peer sending
`X-Forwarded-For: 198.51.100.7` was keyed as 198.51.100.7).
"""
import logging
import re
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.core import client_ip
from app.core.client_ip import UNKNOWN, get_client_ip
from app.core.config import DEFAULT_TRUSTED_PROXY_CIDRS, Settings, settings

FORWARDED = "198.51.100.7"
OUTSIDER = "203.0.113.9"           # a peer outside every default range
LIMIT = 3


def _request(headers=None, peer=None):
    r = MagicMock(spec=Request)
    r.headers = headers or {}
    if peer is None:
        r.client = None
    else:
        r.client = MagicMock()
        r.client.host = peer
    return r


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", DEFAULT_TRUSTED_PROXY_CIDRS)
    monkeypatch.setattr(client_ip, "_warned_untrusted_peers", set())
    monkeypatch.setattr(client_ip, "_warned_cap_reached", False)


class TestTheDefault:
    def test_the_default_is_caddys_private_ranges(self):
        assert [e.strip() for e in DEFAULT_TRUSTED_PROXY_CIDRS.split(",")] == [
            "127.0.0.0/8", "::1", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"]
        assert Settings.model_fields["TRUSTED_PROXY_CIDRS"].default == DEFAULT_TRUSTED_PROXY_CIDRS

    def test_a_peer_outside_the_list_is_keyed_on_itself(self):
        """The #723 measurement, reversed."""
        got = get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer=OUTSIDER))
        assert got == OUTSIDER

    def test_rotating_the_header_from_outside_the_list_gives_one_key(self):
        keys = {get_client_ip(_request({"X-Forwarded-For": f"198.51.100.{i}"}, peer=OUTSIDER))
                for i in range(20)}
        assert keys == {OUTSIDER}

    @pytest.mark.parametrize("peer", ["127.0.0.1", "127.8.9.10", "::1", "10.0.0.2",
                                      "172.17.0.1", "172.31.255.254", "192.168.1.1", "fd00::1"])
    def test_a_peer_in_the_list_has_the_header_read(self, peer):
        assert get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer=peer)) == FORWARDED

    @pytest.mark.parametrize("peer", ["172.32.0.1", "11.0.0.1", "192.169.0.1", "fe80::1", "::2"])
    def test_neighbours_of_the_ranges_are_outside(self, peer):
        assert get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer=peer)) == peer

    def test_an_ipv4_mapped_peer_is_checked_as_ipv4(self):
        assert get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer="::ffff:10.0.0.2")) == FORWARDED
        assert get_client_ip(_request({"X-Forwarded-For": FORWARDED},
                                      peer="::ffff:203.0.113.9")) == "::ffff:203.0.113.9"

    def test_a_peer_that_is_not_an_address_is_outside(self):
        """Starlette's TestClient peer is "testclient"."""
        assert get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer="testclient")) == "testclient"

    def test_a_scoped_peer_is_outside(self):
        got = get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer="fe80::1%eth0"))
        assert got == "fe80::1%eth0"

    def test_no_peer_is_outside(self):
        assert get_client_ip(_request({"X-Forwarded-For": FORWARDED})) == UNKNOWN

    def test_hops_zero_still_ignores_the_header_from_a_listed_peer(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 0)
        assert get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer="10.0.0.2")) == "10.0.0.2"

    def test_the_peer_fallbacks_still_apply_behind_a_listed_peer(self):
        """A listed peer gets exactly the #697 rules: a bad entry means the peer."""
        assert get_client_ip(_request({"X-Forwarded-For": "unknown"}, peer="10.0.0.2")) == "10.0.0.2"


class TestTheSetting:
    def test_star_trusts_any_peer(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "*")
        for peer in (OUTSIDER, "testclient", None):
            assert get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer=peer)) == FORWARDED

    def test_a_custom_list_replaces_the_default(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "203.0.113.0/24")
        assert get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer=OUTSIDER)) == FORWARDED
        assert get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer="127.0.0.1")) == "127.0.0.1"

    def test_a_bare_address_is_one_host(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "203.0.113.9")
        assert get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer=OUTSIDER)) == FORWARDED
        assert get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer="203.0.113.8")) == "203.0.113.8"

    def test_spaces_and_empty_entries_are_tolerated(self):
        s = Settings(TRUSTED_PROXY_CIDRS=" 10.0.0.0/8 , ,::1, ")
        assert s.TRUSTED_PROXY_CIDRS == "10.0.0.0/8,::1"

    @pytest.mark.parametrize("value", ["garbage", "10.0.0.1/8", "10.0.0.0/33", "*,10.0.0.0/8",
                                       "fe80::1%eth0", "10.0.0.0/8,nope", "2001:db8::/129"])
    def test_an_invalid_value_fails_at_startup(self, value):
        with pytest.raises(ValueError, match="TRUSTED_PROXY_CIDRS"):
            Settings(TRUSTED_PROXY_CIDRS=value)

    @pytest.mark.parametrize("value, ipv4", [("::ffff:10.0.0.0/104", "10.0.0.0/8"),
                                             ("::ffff:10.0.0.2", "10.0.0.2/32"),
                                             ("::ffff:0:0/96", "0.0.0.0/0"),
                                             ("10.0.0.0/8,::ffff:192.168.0.0/112", "192.168.0.0/16")])
    def test_an_ipv4_mapped_network_fails_with_the_ipv4_form(self, value, ipv4):
        """A mapped peer is matched as IPv4, so a mapped entry could never match."""
        with pytest.raises(ValueError, match=f"IPv4-mapped.*use {re.escape(ipv4)} instead"):
            Settings(TRUSTED_PROXY_CIDRS=value)

    def test_an_ipv6_network_merely_containing_the_mapped_range_is_accepted(self):
        assert Settings(TRUSTED_PROXY_CIDRS="::/0").TRUSTED_PROXY_CIDRS == "::/0"

    def test_an_invalid_value_fails_at_startup_with_hops_zero_too(self):
        with pytest.raises(ValueError, match="TRUSTED_PROXY_CIDRS"):
            Settings(TRUSTED_PROXY_CIDRS="garbage", TRUSTED_PROXY_HOPS=0)

    @pytest.mark.parametrize("value", ["", " ", " , "])
    def test_an_empty_list_with_hops_fails_at_startup(self, value):
        with pytest.raises(ValueError, match="TRUSTED_PROXY_HOPS=0"):
            Settings(TRUSTED_PROXY_CIDRS=value, TRUSTED_PROXY_HOPS=1)

    def test_an_empty_list_with_hops_zero_is_accepted(self):
        assert Settings(TRUSTED_PROXY_CIDRS="", TRUSTED_PROXY_HOPS=0).TRUSTED_PROXY_CIDRS == ""

    def test_the_error_does_not_echo_other_settings(self):
        with pytest.raises(ValueError) as e:
            Settings(TRUSTED_PROXY_CIDRS="garbage", NOTARY_PRIVATE_KEY="f" * 64)
        assert "f" * 64 not in str(e.value)


class TestTheWarning:
    MARKER = "198.51.100.77"

    def _warnings(self, caplog):
        return [r.getMessage() for r in caplog.records
                if r.name == "app.core.client_ip" and "TRUSTED_PROXY_CIDRS" in r.getMessage()]

    def test_a_header_from_outside_the_list_is_logged_once_per_peer(self, caplog):
        caplog.set_level(logging.WARNING, logger="app.core.client_ip")
        for _ in range(5):
            get_client_ip(_request({"X-Forwarded-For": self.MARKER}, peer=OUTSIDER))
        get_client_ip(_request({"X-Forwarded-For": self.MARKER}, peer="203.0.113.10"))
        msgs = self._warnings(caplog)
        assert len(msgs) == 2
        assert OUTSIDER in msgs[0] and "203.0.113.10" in msgs[1]

    def test_the_header_value_is_never_logged(self, caplog):
        caplog.set_level(logging.DEBUG)
        get_client_ip(_request({"X-Forwarded-For": self.MARKER + ", 192.0.2.1"}, peer=OUTSIDER))
        assert self._warnings(caplog)
        assert all(self.MARKER not in r.getMessage() for r in caplog.records)

    def test_a_long_peer_is_cut(self, caplog):
        caplog.set_level(logging.WARNING, logger="app.core.client_ip")
        get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer="x" * 5000))
        (msg,) = self._warnings(caplog)
        assert len(msg) < 400

    def test_no_warning_without_the_header_or_with_hops_zero(self, caplog, monkeypatch):
        caplog.set_level(logging.WARNING, logger="app.core.client_ip")
        get_client_ip(_request({}, peer=OUTSIDER))
        monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 0)
        get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer="203.0.113.11"))
        assert self._warnings(caplog) == []

    def test_no_warning_from_a_listed_peer(self, caplog):
        caplog.set_level(logging.WARNING, logger="app.core.client_ip")
        get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer="10.0.0.2"))
        assert self._warnings(caplog) == []

    def test_the_warned_peers_are_capped(self, caplog, monkeypatch):
        monkeypatch.setattr(client_ip, "_UNTRUSTED_PEER_WARN_CAP", 3)
        caplog.set_level(logging.WARNING, logger="app.core.client_ip")
        for i in range(10):
            get_client_ip(_request({"X-Forwarded-For": FORWARDED}, peer=f"203.0.113.{i}"))
        msgs = self._warnings(caplog)
        assert len(msgs) == 4          # three peers, then one "no further peers" line
        assert "not be logged" in msgs[-1]
        assert len(client_ip._warned_untrusted_peers) == 3


# --- through the real global limiter -----------------------------------------

def _global_app():
    from app.middleware.rate_limit import RateLimitMiddleware, SlidingWindowCounter
    app = FastAPI()

    @app.get("/x")
    async def x():
        return {"ok": True}

    app.add_middleware(RateLimitMiddleware, counter=SlidingWindowCounter())
    return app


@pytest.fixture
def global_limit(monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_PER_MINUTE", LIMIT)
    monkeypatch.setattr(settings, "RATE_LIMIT_BURST", 0)


def test_a_direct_caller_rotating_valid_addresses_is_limited(global_limit):
    client = TestClient(_global_app(), client=(OUTSIDER, 50000))
    codes = [client.get("/x", headers={"X-Forwarded-For": f"198.51.100.{i}"}).status_code
             for i in range(LIMIT + 2)]
    assert codes == [200] * LIMIT + [429, 429]


def test_callers_behind_a_listed_proxy_keep_their_own_budgets(global_limit):
    client = TestClient(_global_app(), client=("172.17.0.1", 50000))
    for ip in ("198.51.100.20", "198.51.100.21"):
        codes = [client.get("/x", headers={"X-Forwarded-For": ip}).status_code for _ in range(LIMIT + 1)]
        assert codes == [200] * LIMIT + [429], (ip, codes)


# --- deploy.yml ----------------------------------------------------------------

@pytest.mark.parametrize("step_name", ["write env file for dev", "write env file for main"])
def test_both_environments_write_the_setting_with_the_default(step_name, tmp_path):
    from tests import deploy_env_steps
    step = deploy_env_steps.steps()[step_name]
    expression = f"${{{{ vars.TRUSTED_PROXY_CIDRS || '{DEFAULT_TRUSTED_PROXY_CIDRS}' }}}}"
    assert step["env"]["TRUSTED_PROXY_CIDRS"] == expression
    assert deploy_env_steps.written_names(step).count("TRUSTED_PROXY_CIDRS") == 1
    for variables, want in (({}, DEFAULT_TRUSTED_PROXY_CIDRS), ({"TRUSTED_PROXY_CIDRS": "*"}, "*")):
        proc, env_file = deploy_env_steps.run_step(step, variables, tmp_path)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert f"TRUSTED_PROXY_CIDRS={want}\n" in env_file.read_text()
