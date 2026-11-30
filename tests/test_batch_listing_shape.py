"""A batch listing of an unexpected shape is a failed read, not an empty node.

Bee can answer GET /batches with HTTP 200 and a body that is neither a list nor
{"batches": [...]}. Read as an empty list, it told the pool that every batch it
holds had left the node: the pool dropped them, deleted their ownership records
and bought a full reserve again. An HTTP error already pauses the pool; an
unexpected shape must do the same.

Bee is faked in process with httpx2.MockTransport; no socket is opened.
"""
import asyncio
import json

import httpx2
import pytest

from app.core.config import settings
from app.services import stamp_pool as stamp_pool_module
from app.services.stamp_ownership import POOL_OWNER, stamp_ownership_manager
from app.services.stamp_pool import StampPoolManager

A, B = "a" * 64, "b" * 64
DEPTH = 17


class FakeNode:
    def __init__(self, held, batches_shape):
        self.held = list(held)
        self.batches_shape = batches_shape

    def _global(self, b):
        return {"batchID": b, "value": "1000", "start": 1, "depth": DEPTH, "bucketDepth": 16,
                "immutable": False, "batchTTL": 604800}

    def _local(self, b):
        return {"batchID": b, "utilization": 0, "usable": True, "label": "", "depth": DEPTH,
                "amount": "1000", "bucketDepth": 16, "blockNumber": 1, "immutableFlag": False,
                "exists": True, "batchTTL": 604800}

    def handler(self, request):
        path = request.url.path
        if path == "/batches":
            shape = self.batches_shape
            if shape == "ok":
                return httpx2.Response(200, json={"batches": [self._global(b) for b in self.held]})
            if shape == "extra":
                return httpx2.Response(200, json={"batches": [self._global(b) for b in self.held], "other": 1})
            if shape == "notjson":
                return httpx2.Response(200, content=b"not json")
            if shape == "null":
                return httpx2.Response(200, json={"batches": None})
            if shape == "message":
                return httpx2.Response(200, json={"code": 200, "message": "node is starting"})
            if shape == "text":
                return httpx2.Response(200, json="starting")
            return httpx2.Response(503, json={"code": 503, "message": "syncing"})
        if path == "/stamps":
            return httpx2.Response(200, json={"stamps": [self._local(b) for b in self.held]})
        if path.startswith("/stamps/"):
            return httpx2.Response(200, json=self._local(path.rsplit("/", 1)[1]))
        return httpx2.Response(404, json={"message": "not found"})

    def client(self):
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler))


@pytest.fixture
def start(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STAMP_POOL_ENABLED", True)
    monkeypatch.setattr(settings, "STAMP_OWNERSHIP_FILE", str(tmp_path / "stamp_owners.json"))
    monkeypatch.setattr(settings, "STAMP_POOL_RESERVE_SMALL", 2)
    monkeypatch.setattr(settings, "STAMP_POOL_RESERVE_MEDIUM", 0)
    monkeypatch.setattr(settings, "STAMP_POOL_RESERVE_LARGE", 0)
    stamp_ownership_manager._registry = {}
    real_sleep = asyncio.sleep

    async def no_wait(_seconds):
        await real_sleep(0)

    monkeypatch.setattr(stamp_pool_module.asyncio, "sleep", no_wait)

    def _start(shape, restart=False):
        state_file = str(tmp_path / "pool_state.json")
        mgr = StampPoolManager(state_file=state_file)
        mgr.add_stamp_to_pool(A, DEPTH, 1000, 604800)
        mgr.add_stamp_to_pool(B, DEPTH, 1000, 604800)
        if restart:
            mgr = StampPoolManager(state_file=state_file)
        node = FakeNode([A, B], shape)
        client = node.client()
        monkeypatch.setattr("app.services.swarm_api.get_client", lambda: client)
        monkeypatch.setattr("app.services.http_client.get_client", lambda: client)
        bought = []

        async def buy(depth, max_retries=3):
            batch_id = f"{len(bought) + 1:064x}"
            bought.append(batch_id)
            mgr.add_stamp_to_pool(batch_id=batch_id, depth=depth, amount=1000, ttl=604800)
            return batch_id

        monkeypatch.setattr(mgr, "_purchase_stamp", buy)
        return mgr, bought, state_file

    return _start


def _owner(batch_id):
    record = stamp_ownership_manager.get_stamp_info(batch_id)
    return None if record is None else record.get("owner")


def _assert_paused_and_untouched(mgr, bought, results, state_file, restart):
    assert results.get("skipped") is True
    assert mgr._last_sync_ok is False
    assert bought == []
    if not restart:
        assert set(mgr._pool) == {A, B}
    assert _owner(A) == POOL_OWNER and _owner(B) == POOL_OWNER
    with open(state_file) as f:
        assert json.load(f) == sorted([A, B])


def test_a_well_formed_listing_keeps_both_batches(start):
    mgr, bought, state_file = start("ok")
    results = asyncio.run(mgr.check_and_replenish())
    assert set(mgr._pool) == {A, B} and bought == [] and results["stamps_purchased"] == 0


def test_a_listing_with_extra_top_level_keys_syncs_and_is_not_an_error(start):
    from app.services.metrics import bee_api_errors_total

    counter = bee_api_errors_total.labels(endpoint="batches")
    before = counter._value.get()
    mgr, bought, state_file = start("extra")
    results = asyncio.run(mgr.check_and_replenish())
    assert results.get("skipped") is not True and mgr._last_sync_ok is True
    assert set(mgr._pool) == {A, B} and bought == [] and results["stamps_purchased"] == 0
    assert counter._value.get() - before == 0


@pytest.mark.parametrize("restart", [False, True], ids=["running", "after_restart"])
@pytest.mark.parametrize("shape", ["null", "message", "text", "notjson", "503"])
def test_unexpected_listing_shape_pauses_the_pool_like_an_error(start, shape, restart):
    mgr, bought, state_file = start(shape, restart=restart)
    results = asyncio.run(mgr.check_and_replenish())
    _assert_paused_and_untouched(mgr, bought, results, state_file, restart)


def _upload_with_validation(monkeypatch, shape):
    """Upload with validate_stamp=true against a Bee that answers /batches in `shape`."""
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services.metrics import bee_api_errors_total

    client = FakeNode([A], shape).client()
    monkeypatch.setattr("app.services.swarm_api.get_client", lambda: client)
    monkeypatch.setattr("app.services.http_client.get_client", lambda: client)
    counter = bee_api_errors_total.labels(endpoint="batches")
    before = counter._value.get()
    response = TestClient(app).post(
        f"/api/v1/data/?stamp_id={A}&validate_stamp=true",
        files={"file": ("test.json", b'{"test": "data"}', "application/json")},
    )
    return response, counter._value.get() - before


def test_upload_with_validation_answers_502_for_an_unexpected_listing(monkeypatch):
    # A Bee fault, not the caller's request: the same answer as an HTTP error from Bee.
    response, counted = _upload_with_validation(monkeypatch, "null")
    assert response.status_code == 502
    assert response.json()["detail"] == "Failed to upload data to Swarm. The Bee node may be unavailable."
    assert counted == 1


def test_upload_with_validation_answers_502_for_a_listing_that_is_not_json(monkeypatch):
    response, counted = _upload_with_validation(monkeypatch, "notjson")
    assert response.status_code == 502
    assert response.json()["detail"] == "Failed to upload data to Swarm. The Bee node may be unavailable."
    assert counted == 1


def test_upload_with_validation_answers_502_for_a_bee_http_error(monkeypatch):
    # The answer the unexpected shape must match. The route looks the stamp up
    # again to explain the failure, so Bee is called, and counted, twice here.
    response, counted = _upload_with_validation(monkeypatch, "503")
    assert response.status_code == 502
    assert response.json()["detail"] == "Failed to upload data to Swarm. The Bee node may be unavailable."
    assert counted >= 1


def test_an_unexpected_listing_is_a_bee_response_error_and_still_a_value_error(monkeypatch):
    from app.services import swarm_api

    client = FakeNode([A], "message").client()
    monkeypatch.setattr("app.services.swarm_api.get_client", lambda: client)
    with pytest.raises(swarm_api.BeeResponseError) as exc_info:
        asyncio.run(swarm_api.get_all_stamps())
    assert isinstance(exc_info.value, ValueError)


def test_manifest_upload_with_validation_answers_502_for_an_unexpected_listing(monkeypatch):
    import io
    import tarfile

    from fastapi.testclient import TestClient

    from app.main import app
    from app.services.metrics import bee_api_errors_total

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("a.txt")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"a"))
    client = FakeNode([A], "null").client()
    monkeypatch.setattr("app.services.swarm_api.get_client", lambda: client)
    monkeypatch.setattr("app.services.http_client.get_client", lambda: client)
    counter = bee_api_errors_total.labels(endpoint="batches")
    before = counter._value.get()
    response = TestClient(app).post(
        f"/api/v1/data/manifest?stamp_id={A}&validate_stamp=true",
        files={"file": ("test.tar", buf.getvalue(), "application/x-tar")},
    )
    assert response.status_code == 502
    assert response.json()["detail"] == "Failed to upload collection to Swarm. The Bee node may be unavailable."
    assert counter._value.get() - before == 1
