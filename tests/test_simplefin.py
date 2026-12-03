import base64
import io
import json
import urllib.error

import pytest

from tally.simplefin import (
    SimpleFinAuthError,
    SimpleFinClient,
    SimpleFinError,
    SimpleFinPaymentRequired,
    claim_access_url,
)


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def recording_opener(body: bytes = b"{}", error_code: int | None = None):
    calls = []

    def opener(request, timeout):
        calls.append(request)
        if error_code:
            raise urllib.error.HTTPError(request.full_url, error_code, "err", {}, None)
        return FakeResponse(body)

    return opener, calls


def test_client_sends_basic_auth_and_strips_credentials_from_url():
    opener, calls = recording_opener(json.dumps({"accounts": []}).encode())
    client = SimpleFinClient("https://user%40x:p%3Ass@bridge.example.org/simplefin", opener=opener)
    client.get_accounts(100, 200)
    req = calls[0]
    assert "user" not in req.full_url and "p%3Ass" not in req.full_url
    assert req.full_url.startswith("https://bridge.example.org/simplefin/accounts?")
    assert "start-date=100" in req.full_url and "pending=1" in req.full_url and "version=2" in req.full_url
    expected = base64.b64encode(b"user@x:p:ss").decode()
    assert req.get_header("Authorization") == f"Basic {expected}"
    assert client.host == "bridge.example.org"


def test_client_rejects_http_and_missing_credentials():
    with pytest.raises(SimpleFinError):
        SimpleFinClient("http://u:p@bridge.example.org/simplefin")
    with pytest.raises(SimpleFinError):
        SimpleFinClient("https://bridge.example.org/simplefin")


@pytest.mark.parametrize(
    "code,exc", [(403, SimpleFinAuthError), (402, SimpleFinPaymentRequired), (500, SimpleFinError)]
)
def test_client_maps_http_errors(code, exc):
    opener, _ = recording_opener(error_code=code)
    with pytest.raises(exc):
        SimpleFinClient("https://u:p@h.example.org/simplefin", opener=opener).get_accounts(0, 1)


def test_claim_posts_to_decoded_url():
    opener, calls = recording_opener(b"https://u:p@bridge.example.org/simplefin\n")
    token = base64.b64encode(b"https://bridge.example.org/simplefin/claim/abc").decode()
    assert claim_access_url(token, opener=opener) == "https://u:p@bridge.example.org/simplefin"
    assert calls[0].get_method() == "POST"
    assert calls[0].full_url.endswith("/claim/abc")


def test_claim_rejects_non_https_and_bad_base64():
    with pytest.raises(SimpleFinError):
        claim_access_url(base64.b64encode(b"http://evil.example/claim/1").decode())
    with pytest.raises(SimpleFinError):
        claim_access_url("not base64!!")


def test_claim_already_claimed_is_auth_error():
    opener, _ = recording_opener(error_code=403)
    token = base64.b64encode(b"https://bridge.example.org/simplefin/claim/abc").decode()
    with pytest.raises(SimpleFinAuthError):
        claim_access_url(token, opener=opener)
