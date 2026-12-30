# tests/test_chunks_upload.py
"""
Tests for stamped-chunk forwarding: service + endpoint + toggle (issue #219).
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from fastapi.testclient import TestClient

from app.main import app

VALID_STAMP = "a" * 226  # 113-byte marshaled stamp, hex-encoded


@pytest.fixture
def client():
    return TestClient(app)


def _enabled_settings(max_bytes=4104):
    # X402 off: these tests cover pure forwarding without bandwidth billing
    # (billing/credit behavior is covered in test_chunks_billing.py).
    ms = MagicMock()
    ms.CHUNK_UPLOAD_ENABLED = True
    ms.CHUNK_UPLOAD_MAX_BYTES_PER_REQUEST = max_bytes
    ms.X402_ENABLED = False
    return ms


# --------------------------------------------------------------------------- #
# Service layer
# --------------------------------------------------------------------------- #
class TestUploadChunkService:
    def _mock_client(self, reference="ref123"):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json = MagicMock(return_value={"reference": reference})
        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=resp)
        return mock_client

    @pytest.mark.asyncio
    async def test_forwards_stamp_header_and_no_batch_id(self):
        from app.services.swarm_api import upload_chunk_to_swarm

        mock_client = self._mock_client("abc")
        with patch("app.services.swarm_api.get_client", return_value=mock_client):
            ref = await upload_chunk_to_swarm(b"chunkdata", VALID_STAMP, deferred=False)

        assert ref == "abc"
        _, kwargs = mock_client.post.call_args
        headers = kwargs["headers"]
        assert headers["Swarm-Postage-Stamp"] == VALID_STAMP
        assert "Swarm-Postage-Batch-Id" not in headers
        assert headers["Swarm-Deferred-Upload"] == "false"
        assert kwargs["content"] == b"chunkdata"

    @pytest.mark.asyncio
    async def test_deferred_maps_to_header(self):
        from app.services.swarm_api import upload_chunk_to_swarm

        bee = _FakeBee()
        with patch("app.services.swarm_api.get_client", return_value=bee):
            await upload_chunk_to_swarm(b"x", VALID_STAMP, deferred=True)

        assert bee.chunk_headers()["Swarm-Deferred-Upload"] == "true"

    @pytest.mark.asyncio
    async def test_http_error_propagates(self):
        from app.services.swarm_api import upload_chunk_to_swarm

        mock_client = MagicMock()
        mock_client.post = AsyncMock(side_effect=httpx2.HTTPError("boom"))
        with patch("app.services.swarm_api.get_client", return_value=mock_client):
            with pytest.raises(httpx2.HTTPError):
                await upload_chunk_to_swarm(b"x", VALID_STAMP)

    @pytest.mark.asyncio
    async def test_missing_reference_raises_value_error(self):
        from app.services.swarm_api import upload_chunk_to_swarm

        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json = MagicMock(return_value={})
        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=resp)
        with patch("app.services.swarm_api.get_client", return_value=mock_client):
            with pytest.raises(ValueError):
                await upload_chunk_to_swarm(b"x", VALID_STAMP)


# --------------------------------------------------------------------------- #
# Endpoint
# --------------------------------------------------------------------------- #
class TestUploadChunkEndpoint:
    def test_happy_path_returns_reference(self, client):
        with patch("app.api.endpoints.chunks.settings", _enabled_settings()):
            with patch("app.api.endpoints.chunks.upload_chunk_to_swarm",
                       new=AsyncMock(return_value="ref123")):
                r = client.post(
                    "/api/v1/chunks/",
                    content=b"hello-chunk",
                    headers={"Swarm-Postage-Stamp": VALID_STAMP},
                )
        assert r.status_code == 201
        assert r.json()["reference"] == "ref123"

    def test_deferred_query_passed_through(self, client):
        mock_up = AsyncMock(return_value="ref")
        with patch("app.api.endpoints.chunks.settings", _enabled_settings()):
            with patch("app.api.endpoints.chunks.upload_chunk_to_swarm", new=mock_up):
                r = client.post(
                    "/api/v1/chunks/?deferred=true",
                    content=b"data",
                    headers={"Swarm-Postage-Stamp": VALID_STAMP},
                )
        assert r.status_code == 201
        assert mock_up.call_args.kwargs["deferred"] is True

    def test_disabled_returns_404(self, client):
        ms = MagicMock()
        ms.CHUNK_UPLOAD_ENABLED = False
        with patch("app.api.endpoints.chunks.settings", ms):
            r = client.post(
                "/api/v1/chunks/",
                content=b"data",
                headers={"Swarm-Postage-Stamp": VALID_STAMP},
            )
        assert r.status_code == 404

    def test_missing_stamp_header_400(self, client):
        with patch("app.api.endpoints.chunks.settings", _enabled_settings()):
            r = client.post("/api/v1/chunks/", content=b"data")
        assert r.status_code == 400
        assert r.json()["detail"]["code"] == "MISSING_STAMP"

    def test_invalid_stamp_400(self, client):
        with patch("app.api.endpoints.chunks.settings", _enabled_settings()):
            r = client.post(
                "/api/v1/chunks/",
                content=b"data",
                headers={"Swarm-Postage-Stamp": "not-hex-and-too-short"},
            )
        assert r.status_code == 400
        assert r.json()["detail"]["code"] == "INVALID_STAMP"

    def test_empty_body_400(self, client):
        with patch("app.api.endpoints.chunks.settings", _enabled_settings()):
            r = client.post(
                "/api/v1/chunks/",
                content=b"",
                headers={"Swarm-Postage-Stamp": VALID_STAMP},
            )
        assert r.status_code == 400
        assert r.json()["detail"]["code"] == "EMPTY_CHUNK"

    def test_oversize_body_413(self, client):
        with patch("app.api.endpoints.chunks.settings", _enabled_settings(max_bytes=10)):
            r = client.post(
                "/api/v1/chunks/",
                content=b"x" * 20,
                headers={"Swarm-Postage-Stamp": VALID_STAMP},
            )
        assert r.status_code == 413
        assert r.json()["detail"]["code"] == "CHUNK_TOO_LARGE"

    def test_bee_error_returns_502(self, client):
        with patch("app.api.endpoints.chunks.settings", _enabled_settings()):
            with patch("app.api.endpoints.chunks.upload_chunk_to_swarm",
                       new=AsyncMock(side_effect=httpx2.HTTPError("bee down"))):
                r = client.post(
                    "/api/v1/chunks/",
                    content=b"data",
                    headers={"Swarm-Postage-Stamp": VALID_STAMP},
                )
        assert r.status_code == 502


class _FakeBee:
    """Shared-client stand-in that answers Bee's /tags and /chunks (#818)."""

    def __init__(self, uid=7, reference="ref123", tag_error=None, chunk_error=None,
                 delete_error=None, tag_body=None, chunk_post=None):
        self.uid = uid
        self.reference = reference
        self.tag_error = tag_error
        self.chunk_error = chunk_error
        self.delete_error = delete_error
        self.tag_body = tag_body
        self.chunk_post = chunk_post  # optional coroutine run in place of the chunk POST
        self.calls = []  # (method, path, headers)

    @staticmethod
    def _resp(body):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json = MagicMock(return_value=body)
        return resp

    async def post(self, url, content=None, headers=None, timeout=None):
        path = url.rsplit("/", 1)[-1]
        self.calls.append(("POST", path, dict(headers or {})))
        if path == "tags":
            if self.tag_error:
                raise self.tag_error
            return self._resp(self.tag_body if self.tag_body is not None else {"uid": self.uid})
        if self.chunk_post is not None:
            await self.chunk_post()
        if self.chunk_error:
            raise self.chunk_error
        return self._resp({"reference": self.reference})

    async def delete(self, url, timeout=None):
        # Yield first, as a real request does: a cancelled caller never gets
        # past this point, so the call is recorded only once it "reaches Bee".
        await asyncio.sleep(0)
        self.calls.append(("DELETE", url.split("/tags/", 1)[-1] if "/tags/" in url else url, {}))
        if self.delete_error:
            raise self.delete_error
        return self._resp({})

    def methods(self):
        return [(m, p) for m, p, _ in self.calls]

    def chunk_headers(self):
        return next(h for m, p, h in self.calls if m == "POST" and p == "chunks")


async def _drain_tasks():
    """Let detached tasks (the tag delete after a cancellation) run."""
    for _ in range(10):
        await asyncio.sleep(0)


# --------------------------------------------------------------------------- #
# Deferred chunk uploads need a Bee tag (#818)
# --------------------------------------------------------------------------- #
class TestDeferredChunkTag:
    """Bee defers a pre-stamped chunk only when Swarm-Tag names an existing tag
    (pkg/api/chunk.go: `deferred := tag != 0`); Swarm-Deferred-Upload is ignored
    on POST /chunks. The gateway creates one tag per deferred request and deletes
    it afterwards."""

    @pytest.mark.asyncio
    async def test_deferred_creates_tag_sends_it_and_deletes_it(self):
        from app.services.swarm_api import upload_chunk_to_swarm

        bee = _FakeBee(uid=7, reference="abc")
        with patch("app.services.swarm_api.get_client", return_value=bee):
            ref = await upload_chunk_to_swarm(b"x", VALID_STAMP, deferred=True)

        assert ref == "abc"
        assert bee.methods() == [("POST", "tags"), ("POST", "chunks"), ("DELETE", "7")]
        assert bee.chunk_headers()["Swarm-Tag"] == "7"

    @pytest.mark.asyncio
    async def test_direct_upload_uses_no_tag(self):
        from app.services.swarm_api import upload_chunk_to_swarm

        bee = _FakeBee()
        with patch("app.services.swarm_api.get_client", return_value=bee):
            await upload_chunk_to_swarm(b"x", VALID_STAMP, deferred=False)

        assert bee.methods() == [("POST", "chunks")]
        assert "Swarm-Tag" not in bee.chunk_headers()

    @pytest.mark.asyncio
    async def test_tag_deleted_when_chunk_post_fails(self):
        from app.services.swarm_api import upload_chunk_to_swarm

        bee = _FakeBee(uid=9, chunk_error=httpx2.HTTPError("boom"))
        with patch("app.services.swarm_api.get_client", return_value=bee):
            with pytest.raises(httpx2.HTTPError):
                await upload_chunk_to_swarm(b"x", VALID_STAMP, deferred=True)

        assert bee.methods() == [("POST", "tags"), ("POST", "chunks"), ("DELETE", "9")]

    @pytest.mark.asyncio
    async def test_tag_create_failure_fails_upload_without_direct_fallback(self):
        from app.services.swarm_api import upload_chunk_to_swarm

        bee = _FakeBee(tag_error=httpx2.HTTPError("no tag"))
        with patch("app.services.swarm_api.get_client", return_value=bee):
            with pytest.raises(httpx2.HTTPError):
                await upload_chunk_to_swarm(b"x", VALID_STAMP, deferred=True)

        assert bee.methods() == [("POST", "tags")]

    @pytest.mark.asyncio
    async def test_tag_response_without_uid_fails_upload(self):
        from app.services.swarm_api import upload_chunk_to_swarm

        bee = _FakeBee(tag_body={"split": 0})
        with patch("app.services.swarm_api.get_client", return_value=bee):
            with pytest.raises(ValueError):
                await upload_chunk_to_swarm(b"x", VALID_STAMP, deferred=True)

        assert bee.methods() == [("POST", "tags")]

    @pytest.mark.asyncio
    async def test_tag_delete_failure_keeps_the_upload(self):
        from app.services.swarm_api import upload_chunk_to_swarm

        bee = _FakeBee(uid=3, reference="kept", delete_error=httpx2.HTTPError("gone"))
        with patch("app.services.swarm_api.get_client", return_value=bee):
            ref = await upload_chunk_to_swarm(b"x", VALID_STAMP, deferred=True)

        assert ref == "kept"
        assert ("DELETE", "3") in bee.methods()

    @pytest.mark.asyncio
    async def test_cancelled_chunk_post_still_deletes_tag(self):
        """asyncio cancellation (client disconnect) during the chunk POST."""
        from app.services.swarm_api import upload_chunk_to_swarm

        started = asyncio.Event()

        async def hang():
            started.set()
            await asyncio.Event().wait()

        bee = _FakeBee(uid=11, chunk_post=hang)
        with patch("app.services.swarm_api.get_client", return_value=bee):
            task = asyncio.ensure_future(upload_chunk_to_swarm(b"x", VALID_STAMP, deferred=True))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await _drain_tasks()

        assert bee.methods() == [("POST", "tags"), ("POST", "chunks"), ("DELETE", "11")]

    @pytest.mark.asyncio
    async def test_cancel_scope_still_deletes_tag(self):
        """Starlette/anyio cancel scopes cancel every later await in the scope,
        so an inline delete in `finally` would never reach Bee."""
        import anyio
        from app.services.swarm_api import upload_chunk_to_swarm

        started = asyncio.Event()

        async def hang():
            started.set()
            await asyncio.Event().wait()

        bee = _FakeBee(uid=12, chunk_post=hang)
        with patch("app.services.swarm_api.get_client", return_value=bee):
            async def run():
                with anyio.CancelScope() as scope:
                    async def cancel_when_started():
                        await started.wait()
                        scope.cancel()
                    asyncio.ensure_future(cancel_when_started())
                    await upload_chunk_to_swarm(b"x", VALID_STAMP, deferred=True)
            await run()
            await _drain_tasks()

        assert ("DELETE", "12") in bee.methods()

    def test_endpoint_tag_create_failure_refunds_credit(self, client):
        mgr = MagicMock()
        mgr.resolve_token.return_value = "0xowner"
        mgr.debit.return_value = (True, 4096)
        ms = _enabled_settings()
        ms.X402_ENABLED = True
        bee = _FakeBee(tag_error=httpx2.HTTPError("no tag"))
        with patch("app.api.endpoints.chunks.settings", ms), \
                patch("app.api.endpoints.chunks.bandwidth_credit_manager", mgr), \
                patch("app.services.swarm_api.get_client", return_value=bee):
            r = client.post(
                "/api/v1/chunks/?deferred=true",
                content=b"x" * 8,
                headers={"Swarm-Postage-Stamp": VALID_STAMP, "X-Bandwidth-Credit-Token": "tok"},
            )
        assert r.status_code == 502
        assert bee.methods() == [("POST", "tags")]
        mgr.credit.assert_called_once_with("0xowner", 8)

    def test_endpoint_tag_create_failure_refunds_free_quota(self, client):
        from app.services.bandwidth_free_tier import BandwidthFreeTierTracker

        tracker = BandwidthFreeTierTracker()
        ms = _enabled_settings()
        ms.X402_ENABLED = True
        ms.CHUNK_UPLOAD_FREE_TIER_ENABLED = True
        ms.CHUNK_UPLOAD_FREE_TIER_MB_PER_DAY = 1
        bee = _FakeBee(tag_error=httpx2.HTTPError("no tag"))
        with patch("app.api.endpoints.chunks.settings", ms), \
                patch("app.api.endpoints.chunks.free_tier_tracker", tracker), \
                patch("app.services.swarm_api.get_client", return_value=bee):
            r = client.post(
                "/api/v1/chunks/?deferred=true",
                content=b"x" * 8,
                headers={"Swarm-Postage-Stamp": VALID_STAMP, "X-Payment-Mode": "free"},
            )
        assert r.status_code == 502
        assert bee.methods() == [("POST", "tags")]
        assert sum(e.get("bytes_used", 0) for e in tracker._usage.values()) == 0

    def test_endpoint_deferred_success_sends_tag(self, client):
        bee = _FakeBee(uid=5, reference="r5")
        with patch("app.api.endpoints.chunks.settings", _enabled_settings()), \
                patch("app.services.swarm_api.get_client", return_value=bee):
            r = client.post(
                "/api/v1/chunks/?deferred=true",
                content=b"data",
                headers={"Swarm-Postage-Stamp": VALID_STAMP},
            )
        assert r.status_code == 201
        assert r.json()["reference"] == "r5"
        assert bee.methods() == [("POST", "tags"), ("POST", "chunks"), ("DELETE", "5")]
