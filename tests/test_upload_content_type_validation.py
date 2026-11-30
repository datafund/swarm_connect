"""An upload content_type with control characters is refused at the route.

Such a value cannot be sent as an HTTP header, so it used to fail inside the
gateway's own Bee call and be counted and diagnosed as a storage-node failure.
It is now refused with 422 before any Bee call.
"""
import io
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app

VALID_STAMP_ID = "a" * 64


@pytest.mark.parametrize("value", ["text/plain%0D%0AX-Extra:%201", "text/plain%00", "text/plain%0A",
                                   "", "text/plain%09", "text/pl%C3%A4in", "text/plain%7F",
                                   "%20", "%20%20%20", "%20text/plain",
                                   "text/plain%20", "text/plain%20%20"])
def test_control_characters_are_refused_before_any_bee_call(value):
    upload = AsyncMock(return_value="b" * 64)
    diagnose = AsyncMock(return_value=None)
    with patch("app.api.endpoints.data.upload_data_to_swarm", upload), \
         patch("app.api.endpoints.data.check_upload_failure_reason", diagnose):
        r = TestClient(app).post(
            f"/api/v1/data/?stamp_id={VALID_STAMP_ID}&content_type={value}",
            files={"file": ("a.txt", io.BytesIO(b"hello"), "text/plain")},
        )
    assert r.status_code == 422, f"{value}: status {r.status_code}, upload awaited {upload.await_count}"
    upload.assert_not_awaited()
    diagnose.assert_not_awaited()


@pytest.mark.parametrize("value", ["text/plain", "application/json; charset=utf-8", "a",
                                   "multipart/form-data; boundary=a b"])
def test_ordinary_media_types_are_accepted(value):
    upload = AsyncMock(return_value="b" * 64)
    with patch("app.api.endpoints.data.upload_data_to_swarm", upload):
        r = TestClient(app).post(
            "/api/v1/data/",
            params={"stamp_id": VALID_STAMP_ID, "content_type": value},
            files={"file": ("a.txt", io.BytesIO(b"hello"), "text/plain")},
        )
    assert r.status_code == 200, r.text
    assert upload.await_args.kwargs["content_type"] == value


def test_the_rule_is_in_the_openapi_description():
    params = app.openapi()["paths"]["/api/v1/data/"]["post"]["parameters"]
    content_type = next(p for p in params if p["name"] == "content_type")
    description = content_type["description"]
    assert "printable ascii" in description.lower()
    assert "empty" in description and "only spaces" in description
    assert "starting and ending with a character that is not a space" in description
    assert "422" in description
