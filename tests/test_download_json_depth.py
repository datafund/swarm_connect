# tests/test_download_json_depth.py
"""
A deeply nested JSON document downloaded from Swarm is served as plain
content, 200, instead of a RecursionError from the content-type sniff
answered as 500 (#707).

json.loads recurses once per level. On CPython 3.12 its C parser raises
RecursionError at about 9994 to 9998 levels, depending on how deep the call
stack already is; the same on Linux and macOS (measured in the app process,
where py_ecc has raised the recursion limit to 100000). DEEP is well past it.
"""
import base64
import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.api.endpoints import data as data_endpoint
from app.api.endpoints.data import SNIFF_FULL_PARSE_BYTES
from app.main import app

client = TestClient(app)

REF = "c0ffee12" + "a" * 56
DEEP = 20000


def nested(depth: int, kind: str = "array") -> bytes:
    """A valid JSON document nested exactly `depth` levels."""
    if kind == "array":
        return b"[" * depth + b"]" * depth
    return b'{"a":' * (depth - 1) + b"{}" + b"}" * (depth - 1)


def largest_deep_document() -> bytes:
    """The deepest array document that still gets a full parse (<= 1 MB)."""
    return nested(SNIFF_FULL_PARSE_BYTES // 2)


def download(body: bytes):
    with patch.object(data_endpoint, "download_data_from_swarm", return_value=body):
        return client.get(f"/api/v1/data/{REF}")


def download_json(body: bytes):
    with patch.object(data_endpoint, "download_data_from_swarm", return_value=body):
        return client.get(f"/api/v1/data/{REF}/json")


@pytest.mark.parametrize("body", [nested(DEEP), nested(DEEP, "object"), largest_deep_document()],
                         ids=["arrays", "objects", "1MB"])
def test_documents_really_exceed_the_parser(body):
    # The endpoint tests below only mean something if the parser raises here.
    assert len(body) <= SNIFF_FULL_PARSE_BYTES
    with pytest.raises(RecursionError):
        json.loads(body.decode("utf-8"))


class TestRawDownload:
    @pytest.mark.parametrize("body", [nested(DEEP), nested(DEEP, "object"), largest_deep_document()],
                             ids=["arrays", "objects", "1MB"])
    def test_deep_json_is_200_plain_text(self, body):
        response = download(body)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        assert response.headers["content-disposition"] == 'attachment; filename="text-c0ffee12.txt"'
        assert response.content == body

    def test_at_the_limit_is_still_json(self):
        response = download(nested(data_endpoint.SNIFF_MAX_JSON_DEPTH))
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        assert response.headers["content-disposition"] == 'attachment; filename="provenance-c0ffee12.json"'

    def test_one_over_the_limit_is_plain_text(self):
        response = download(nested(data_endpoint.SNIFF_MAX_JSON_DEPTH + 1))
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")

    def test_brackets_inside_strings_do_not_count(self):
        body = json.dumps({"a": "[" * DEEP, "b": "{" * DEEP}).encode()
        response = download(body)
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"

    def test_recursion_error_fallback(self):
        # Should the depth check ever let a document through, the parser's
        # RecursionError still means "not JSON", never 500.
        with patch.object(data_endpoint, "json_depth_within", return_value=True):
            response = download(nested(DEEP))
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")


class TestJsonDownload:
    def test_deep_json_is_200_plain_text(self):
        body = nested(DEEP)
        response = download_json(body)
        assert response.status_code == 200
        payload = response.json()
        assert payload["content_type"] == "text/plain"
        assert base64.b64decode(payload["data"]) == body
        assert payload["size"] == len(body)

    def test_recursion_error_fallback(self):
        with patch.object(data_endpoint, "json_depth_within", return_value=True):
            response = download_json(nested(DEEP, "object"))
        assert response.status_code == 200
        assert response.json()["content_type"] == "text/plain"
