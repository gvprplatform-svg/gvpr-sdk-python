import httpx
import pytest

from gvpr_sdk.errors import GvprApiError
from gvpr_sdk.transport import bounded_request


class Chunks(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    def __iter__(self):
        yield from self.chunks


def test_bounded_request_streams_and_returns_complete_response():
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={"content-type": "application/json"},
        stream=Chunks([b'{"value":', b'1}'])
    ))
    with httpx.Client(transport=transport) as client:
        response = bounded_request(client, "GET", "https://service.example.test", service="test", max_response_bytes=32)
    assert response.json() == {"value": 1}
    assert response.status_code == 200


def test_bounded_request_rejects_streamed_overflow_before_buffering():
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, stream=Chunks([b"1234", b"5678", b"9"])
    ))
    with httpx.Client(transport=transport) as client:
        with pytest.raises(GvprApiError) as error:
            bounded_request(client, "GET", "https://service.example.test", service="test", max_response_bytes=8)
    assert error.value.status == 502
    assert error.value.code == "response_too_large"


def test_bounded_request_rejects_declared_oversize_before_reading():
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={"content-length": "9"}, stream=Chunks([b"123456789"])
    ))
    with httpx.Client(transport=transport) as client:
        with pytest.raises(GvprApiError):
            bounded_request(client, "GET", "https://service.example.test", service="test", max_response_bytes=8)
