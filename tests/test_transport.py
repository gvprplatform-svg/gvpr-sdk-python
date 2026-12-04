import pytest

from gvpr_sdk.errors import GvprApiError
from gvpr_sdk.transport import bounded_body, bounded_json_body


def test_bounded_json_body_uses_utf8_bytes_and_rejects_overflow():
    assert bounded_json_body({"value": "é"}, "file-sync", 16) == '{"value":"é"}'.encode()
    with pytest.raises(GvprApiError) as error:
        bounded_json_body({"value": "é" * 20}, "file-sync", 16)
    assert error.value.status == 413
    assert error.value.code == "request_too_large"


def test_bounded_body_rejects_oversized_binary_and_text():
    assert bounded_body(b"1234", "vfs", 4) == b"1234"
    with pytest.raises(GvprApiError):
        bounded_body(b"12345", "vfs", 4)
    with pytest.raises(GvprApiError):
        bounded_body("ééé", "vfs", 4)
