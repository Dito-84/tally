"""SimpleFIN Bridge intermittently answers 307 and sometimes times out (Dec 2026 incident).

Redirects are followed only on the same HTTPS origin, with credentials kept; transient
failures get one retry inside the run.
"""

import http.server
import io
import json
import pathlib
import re
import ssl
import threading
import urllib.error
import urllib.request

import pytest

from tally.simplefin import (
    SimpleFinAuthError,
    SimpleFinClient,
    SimpleFinError,
    _SameHostRedirect,
)

LAMBDA_TIMEOUT = 300  # template.yaml Globals.Function.Timeout


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _scripted_opener(*outcomes):
    """Each call pops the next outcome: an exception to raise, or a dict to return as JSON."""
    calls = []

    def opener(request, timeout):
        calls.append(request)
        outcome = outcomes[len(calls) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return FakeResponse(json.dumps(outcome).encode())

    return opener, calls


def _http_error(code):
    return urllib.error.HTTPError("https://h.example.org/simplefin/accounts", code, "x", {}, None)


def _client(opener, sleeps=None):
    return SimpleFinClient("https://u:p@h.example.org/simplefin", opener=opener,
                           sleep=(sleeps.append if sleeps is not None else (lambda _: None)))


# ---------------------------------------------------------------- redirect policy

def test_same_origin_redirect_is_followed_and_keeps_credentials():
    handler = _SameHostRedirect()
    req = urllib.request.Request("https://bridge.example.org/simplefin/accounts?start-date=1",
                                 headers={"Authorization": "Basic c2VjcmV0"})
    new = handler.redirect_request(req, io.BytesIO(), 307, "Temporary Redirect", {},
                                   "https://bridge.example.org/simplefin/accounts?start-date=1&x=2")
    assert new.full_url.endswith("x=2")
    assert new.get_method() == "GET"
    assert new.get_header("Authorization") == "Basic c2VjcmV0"


def test_redirect_hops_are_capped():
    assert _SameHostRedirect.max_redirections == 3


def test_redirect_log_never_contains_credentials_or_query(caplog):
    handler = _SameHostRedirect()
    req = urllib.request.Request("https://bridge.example.org/simplefin/accounts?start-date=1",
                                 headers={"Authorization": "Basic c2VjcmV0"})
    with caplog.at_level("WARNING"):
        handler.redirect_request(req, io.BytesIO(), 307, "Temporary Redirect", {},
                                 "https://bridge.example.org/simplefin/accounts?start-date=1")
    assert "bridge.example.org/simplefin/accounts" in caplog.text
    assert "c2VjcmV0" not in caplog.text and "start-date" not in caplog.text


# ---------------------------------------------------------------- in-run retry

@pytest.mark.parametrize("first_failure", [
    _http_error(307), _http_error(503), _http_error(429),
    urllib.error.URLError("connection reset"), TimeoutError("The read operation timed out"),
])
def test_one_transient_failure_is_retried_and_succeeds(first_failure):
    opener, calls = _scripted_opener(first_failure, {"accounts": []})
    sleeps = []
    assert _client(opener, sleeps).get_accounts(0, 1) == {"accounts": []}
    assert len(calls) == 2 and sleeps == [5]


def test_two_transient_failures_raise_simplefin_error():
    opener, calls = _scripted_opener(_http_error(307), _http_error(307))
    with pytest.raises(SimpleFinError, match="HTTP 307"):
        _client(opener).get_accounts(0, 1)
    assert len(calls) == 2


def test_timeout_is_reported_as_simplefin_error_not_raw_timeout():
    opener, _ = _scripted_opener(TimeoutError("t"), TimeoutError("t"))
    with pytest.raises(SimpleFinError, match="Timed out"):
        _client(opener).get_accounts(0, 1)


@pytest.mark.parametrize("code,exc", [(403, SimpleFinAuthError), (400, SimpleFinError)])
def test_permanent_errors_are_not_retried(code, exc):
    opener, calls = _scripted_opener(_http_error(code), {"accounts": []})
    with pytest.raises(exc):
        _client(opener).get_accounts(0, 1)
    assert len(calls) == 1


def test_worst_case_time_fits_inside_lambda_timeout():
    c = SimpleFinClient("https://u:p@h.example.org/simplefin")
    worst = c._attempts * c._timeout + c._retry_delay
    assert worst < LAMBDA_TIMEOUT - 30  # leave room for DynamoDB writes and the digest
    assert c._timeout >= 120  # SimpleFIN can take well over a minute when busy (2026-12-12)


def test_lambda_timeout_matches_template():
    text = (pathlib.Path(__file__).parents[1] / "template.yaml").read_text()
    assert re.search(rf"^    Timeout: {LAMBDA_TIMEOUT}$", text, re.M)


# ---------------------------------------------------------------- real urllib round trip

class _Handler(http.server.BaseHTTPRequestHandler):
    seen_auth: list = []

    def do_GET(self):  # noqa: N802
        _Handler.seen_auth.append(self.headers.get("Authorization"))
        if self.path.startswith("/simplefin/accounts") and "hop=1" not in self.path:
            self.send_response(307)
            self.send_header("Location", self.path + "&hop=1")
            self.end_headers()
            return
        body = json.dumps({"accounts": [], "hop": "hop=1" in self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_real_307_round_trip_over_tls(tmp_path):
    """End to end with urllib's real redirect machinery (self-signed TLS on localhost)."""
    trustme = pytest.importorskip("trustme")
    ca = trustme.CA()
    cert = ca.issue_cert("localhost")
    server = http.server.HTTPServer(("localhost", 0), _Handler)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    cert.configure_cert(server_ctx)
    server.socket = server_ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client_ctx = ssl.create_default_context()
    ca.configure_trust(client_ctx)

    def opener(request, timeout):
        o = urllib.request.build_opener(urllib.request.HTTPSHandler(context=client_ctx), _SameHostRedirect())
        return o.open(request, timeout=timeout)

    try:
        _Handler.seen_auth.clear()
        port = server.server_address[1]
        data = SimpleFinClient(f"https://u:p@localhost:{port}/simplefin", opener=opener).get_accounts(0, 1)
        assert data["hop"] is True
        assert len(_Handler.seen_auth) == 2 and all(a and a.startswith("Basic ") for a in _Handler.seen_auth)
    finally:
        server.shutdown()
