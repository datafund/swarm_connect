# tests/test_bee_topology_metrics.py
"""Bee network availability and topology in Grafana (#810).

On 2026-12-24 the production Bee node reported network availability
"Unavailable" for hours while holding a normal peer count, and Grafana could
not show it: Alloy kept only bee_eth_backend_* and up from the Bee scrape, and
Bee has no metric for the flag. These tests pin the Alloy keep list, the
gateway gauge for the flag, the dashboard panels that read both, and the
decision not to add a second alert for what "Bee node not healthy" covers.
"""
import json
import os
import re
import subprocess
import sys
import time

import pytest
from fastapi.testclient import TestClient

from app.services import health_snapshot
from app.services.health_snapshot import HealthSnapshot

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ALLOY = os.path.join(REPO_ROOT, "monitoring", "alloy", "config.alloy")
ALERT_RULES = os.path.join(REPO_ROOT, "monitoring", "alerting", "alert-rules.json")
DASHBOARD = os.path.join(REPO_ROOT, "monitoring", "provisioning", "dashboards", "gateway-overview.json")

# From the Bee v2.8.1 source: pkg/topology/kademlia/metrics.go and
# pkg/p2p/libp2p/metrics.go (namespace "bee").
TOPOLOGY_NAMES = (
    "bee_kademlia_currently_connected_peers",
    "bee_kademlia_current_depth",
    "bee_kademlia_total_outbound_connection_attempts",
    "bee_kademlia_total_outbound_connection_failed_attempts",
    "bee_libp2p_created_connection_count",
    "bee_libp2p_connect_breaker_count",
    "bee_libp2p_stream_reset_count",
)
# Still kept from before (#298).
EXISTING_NAMES = ("bee_eth_backend_total_rpc_errors", "bee_eth_backend_calls_eth_call", "up")
# Bee series next to the kept ones that must stay out (Grafana Cloud cost).
DROPPED_NAMES = (
    "bee_kademlia_pick_calls",
    "bee_kademlia_currently_known_peers",
    "bee_kademlia_total_inbound_connections",
    "bee_kademlia_peers_reachability_status",
    "bee_kademlia_reachability_status",
    "bee_libp2p_created_stream_count",
    "bee_libp2p_disconnect_count",
    "bee_kademlia_currently_connected_peers_extra",
    "go_goroutines",
)
GAUGE = "gateway_bee_network_available"


def _bee_keep_regexes():
    with open(ALLOY) as f:
        text = f.read()
    regexes = {}
    for name in ("bee_main", "bee_development"):
        block = re.search(r'prometheus\.relabel "%s" \{(.*?)\n\}' % name, text, re.S)
        assert block, f"relabel block {name} not found"
        keep = re.search(r'action\s*=\s*"keep".*?regex\s*=\s*"([^"]+)"', block.group(1), re.S)
        assert keep, f"no keep rule in {name}"
        regexes[name] = keep.group(1)
    return regexes


def _dashboard_panels():
    with open(DASHBOARD) as f:
        return {p["id"]: p for p in json.load(f)["dashboard"]["panels"]}


def _rules():
    with open(ALERT_RULES) as f:
        return {r["title"]: r for r in json.load(f)}


# --- Alloy keep list ---------------------------------------------------------------

def test_both_bee_scrapes_keep_the_same_list():
    regexes = _bee_keep_regexes()
    assert regexes["bee_main"] == regexes["bee_development"]


@pytest.mark.parametrize("name", TOPOLOGY_NAMES + EXISTING_NAMES)
def test_keep_list_keeps(name):
    for block, regex in _bee_keep_regexes().items():
        # Prometheus relabel regexes are fully anchored.
        assert re.fullmatch(regex, name), f"{block} drops {name}"


@pytest.mark.parametrize("name", DROPPED_NAMES)
def test_keep_list_drops_everything_else(name):
    for block, regex in _bee_keep_regexes().items():
        assert not re.fullmatch(regex, name), f"{block} keeps {name}"


# --- the gateway gauge --------------------------------------------------------------

@pytest.fixture
def snapshot(monkeypatch):
    """Install a snapshot as the current one; restore afterwards."""
    health_snapshot.reset()

    def install(node, failed=False, taken_at=None):
        if taken_at is None:
            taken_at = time.monotonic()
        snap = HealthSnapshot(node=node, gnosis=None, base_eth=None, x402=False, taken_at=taken_at)
        monkeypatch.setattr(health_snapshot, "_current", snap)
        monkeypatch.setattr(health_snapshot, "_last_failure", "refresh failed" if failed else None)
        return snap

    yield install
    health_snapshot.reset()


def _gauge_value():
    from app.services.metrics import bee_network_available
    return bee_network_available.collect()[0].samples[0].value


def test_gauge_is_minus_one_without_a_snapshot(snapshot):
    assert _gauge_value() == -1


@pytest.mark.parametrize("availability, expected", [
    ("Available", 1), ("Unavailable", 0), ("Unknown", -1), (None, -1),
])
def test_gauge_follows_network_availability(snapshot, monkeypatch, availability, expected):
    snapshot({"network_availability": availability})
    monkeypatch.setattr(health_snapshot, "too_old", lambda snap: False)
    assert _gauge_value() == expected


def test_gauge_is_minus_one_when_the_summary_could_not_be_built(snapshot, monkeypatch):
    snapshot(None)
    monkeypatch.setattr(health_snapshot, "too_old", lambda snap: False)
    assert _gauge_value() == -1


def test_gauge_is_minus_one_when_the_snapshot_is_too_old(snapshot):
    # Older than max_trusted_age() by a margin, and the last refresh failed,
    # so too_old() is true for real.
    taken_at = time.monotonic() - (health_snapshot.max_trusted_age() + 60)
    snap = snapshot({"network_availability": "Available"}, failed=True, taken_at=taken_at)
    assert health_snapshot.too_old(snap)
    assert _gauge_value() == -1


def test_reading_the_gauge_starts_no_refresh(snapshot, monkeypatch):
    snapshot({"network_availability": "Available"})
    monkeypatch.setattr(health_snapshot, "too_old", lambda snap: False)
    started = []
    monkeypatch.setattr(health_snapshot, "_start_refresh", lambda x402: started.append(x402))
    _gauge_value()
    assert started == []


def test_gauge_exists_at_startup():
    code = (
        "import app.services.metrics\n"
        "from prometheus_client import REGISTRY, generate_latest\n"
        "print(generate_latest(REGISTRY).decode())\n"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    assert f"{GAUGE} -1.0" in result.stdout.splitlines()


def test_gauge_is_served_on_metrics_endpoint():
    from app.main import app
    text = TestClient(app).get("/metrics").text
    assert any(line.startswith(f"{GAUGE} ") for line in text.splitlines())


# --- dashboard ----------------------------------------------------------------------

def _exprs(panel):
    return [t["expr"] for t in panel["targets"]]


def test_dashboard_has_the_three_panels():
    panels = _dashboard_panels()
    titles = {p["title"]: p for p in panels.values()}
    availability = titles["Bee Network Availability"]
    peers = titles["Bee Connected Peers and Depth"]
    connections = titles["Bee Outbound Connections and Failures"]
    assert any(GAUGE in e for e in _exprs(availability))
    # The lowest value across hosts: an Unavailable (0) on one host must not be
    # hidden by Available (1) on another.
    for expr in _exprs(availability):
        assert expr.startswith("min by (environment)"), expr
    assert any("bee_kademlia_currently_connected_peers" in e for e in _exprs(peers))
    assert any("bee_kademlia_current_depth" in e for e in _exprs(peers))
    assert any("bee_kademlia_total_outbound_connection_failed_attempts" in e for e in _exprs(connections))
    # Depth (about 10) on its own right axis, next to peers (about 140).
    overrides = peers["fieldConfig"]["overrides"]
    depth_legends = [t["legendFormat"] for t in peers["targets"] if "current_depth" in t["expr"]]
    right = [o for o in overrides
             if {"id": "custom.axisPlacement", "value": "right"} in o["properties"]]
    assert right, "depth has no right-axis override"
    assert all(re.match(o["matcher"]["options"], legend)
               for o in right for legend in depth_legends)
    assert not any(re.match(o["matcher"]["options"], t["legendFormat"])
                   for o in right for t in peers["targets"] if "connected_peers" in t["expr"])
    for panel in (availability, peers, connections):
        for expr in _exprs(panel):
            assert 'environment=~\"$environment\"' in expr, expr


def test_every_bee_topology_name_on_the_dashboard_is_kept_by_alloy():
    regex = _bee_keep_regexes()["bee_main"]
    used = set()
    for panel in _dashboard_panels().values():
        for target in panel.get("targets", []):
            used.update(re.findall(r"bee_(?:kademlia|libp2p)_[a-z_]+", target.get("expr", "")))
    assert used, "no Bee topology metric on the dashboard"
    missing = [n for n in sorted(used) if not re.fullmatch(regex, n)]
    assert not missing, f"dashboard reads Bee series Alloy drops: {missing}"


# --- alerting -----------------------------------------------------------------------

def test_bee_not_healthy_description_says_to_restart_only_bee():
    rule = _rules()["Bee node not healthy (public /health)"]
    text = rule["annotations"]["description"]
    assert "restarting only the Bee container" in text
    assert "Bee Network Availability" in text
    assert "v2.8.1" in text
    # The condition itself is unchanged: the probe's body check.
    assert "probe_failed_due_to_regex" in rule["data"][0]["model"]["expr"]


def test_no_second_alert_on_the_gauge():
    # "Bee node not healthy (public /health)" already fires whenever network
    # availability is not Available; a rule on the gauge would page twice.
    for title, rule in _rules().items():
        assert GAUGE not in json.dumps(rule["data"]), title
