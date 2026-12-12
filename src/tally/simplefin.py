"""Minimal SimpleFIN protocol client (stdlib only).

Protocol: https://www.simplefin.org/protocol.html
The access URL embeds HTTP Basic credentials and must be treated as a secret.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

USER_AGENT = "tally/0.1 (+personal finance tracker)"


class SimpleFinError(Exception):
    """Base error for SimpleFIN calls."""


class SimpleFinAuthError(SimpleFinError):
    """403: token already claimed, access revoked, or wrong credentials."""


class SimpleFinPaymentRequired(SimpleFinError):
    """402: the SimpleFIN Bridge subscription needs attention."""


Opener = Callable[[urllib.request.Request, float], object]
log = logging.getLogger(__name__)

# Worth one more try in the same run: timeouts, network errors, refused redirects, 429, 5xx.
_TRANSIENT_HTTP = {307, 308, 301, 302, 303, 408, 429, 500, 502, 503, 504}


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only if it stays on HTTPS and on the same host and port.

    SimpleFIN Bridge sometimes answers 307 (retry at another address). urllib, left alone,
    would follow a redirect anywhere and replay the Authorization header, leaking the
    bank-data credentials. So: same origin only, at most 3 hops, and every hop is logged
    (host and path, never the query or credentials).
    """

    max_redirections = 3
    max_repeats = 2

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if new.scheme != "https" or new.hostname != old.hostname or new.port != old.port:
            log.warning("SimpleFIN redirect %s to another origin refused: %s", code, new.hostname)
            raise urllib.error.HTTPError(req.full_url, code, "Redirect to another origin refused", headers, fp)
        log.warning("SimpleFIN redirect %s followed: %s%s", code, new.hostname, new.path)
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and req.has_header("Authorization") and not new_req.has_header("Authorization"):
            new_req.add_header("Authorization", req.get_header("Authorization"))  # same origin only
        return new_req


def _default_opener(request: urllib.request.Request, timeout: float):
    context = ssl.create_default_context()  # verifies certificates and hostnames
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), _SameHostRedirect())
    return opener.open(request, timeout=timeout)


def decode_setup_token(setup_token: str) -> str:
    try:
        claim_url = base64.b64decode(setup_token.strip(), validate=True).decode("utf-8").strip()
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise SimpleFinError("Setup token is not valid Base64.") from exc
    if not claim_url.startswith("https://"):
        raise SimpleFinError("Decoded claim URL is not HTTPS; refusing to use it.")
    return claim_url


def claim_access_url(setup_token: str, opener: Opener = _default_opener, timeout: float = 30) -> str:
    """Exchange a one-time setup token for the long-lived access URL."""
    claim_url = decode_setup_token(setup_token)
    request = urllib.request.Request(
        claim_url, data=b"", method="POST", headers={"User-Agent": USER_AGENT}
    )
    try:
        with opener(request, timeout) as response:
            access_url = response.read().decode("utf-8").strip()
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise SimpleFinAuthError(
                "Token doesn't exist or was already claimed. If you didn't claim it, "
                "disable it in SimpleFIN Bridge: your data may be exposed."
            ) from exc
        raise SimpleFinError(f"Claim failed with HTTP {exc.code}.") from exc
    if not access_url.startswith("https://"):
        raise SimpleFinError("Claim response was not an HTTPS access URL.")
    return access_url


class SimpleFinClient:
    def __init__(self, access_url: str, opener: Opener = _default_opener, timeout: float = 120,
                 attempts: int = 2, retry_delay: float = 5, sleep: Callable[[float], None] = time.sleep):
        parts = urllib.parse.urlsplit(access_url)
        if parts.scheme != "https":
            raise SimpleFinError("Access URL must be HTTPS.")
        if not parts.username or parts.password is None:
            raise SimpleFinError("Access URL is missing embedded credentials.")
        host = parts.hostname or ""
        netloc = f"{host}:{parts.port}" if parts.port else host
        self._base = urllib.parse.urlunsplit(("https", netloc, parts.path.rstrip("/"), "", ""))
        user = urllib.parse.unquote(parts.username)
        password = urllib.parse.unquote(parts.password)
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        self._auth_header = f"Basic {token}"
        self._opener = opener
        self._timeout = timeout  # per attempt; 2 x 120 s + 5 s = 245 s stays inside the 300 s Lambda timeout
        self._attempts = max(1, attempts)
        self._retry_delay = retry_delay
        self._sleep = sleep

    @property
    def host(self) -> str:
        """Host only: safe to log."""
        return urllib.parse.urlsplit(self._base).hostname or ""

    def get_accounts(self, start_ts: int, end_ts: int, include_pending: bool = True) -> dict:
        params = {"start-date": str(start_ts), "end-date": str(end_ts), "version": "2"}
        if include_pending:
            params["pending"] = "1"
        url = f"{self._base}/accounts?{urllib.parse.urlencode(params)}"
        request = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Authorization": self._auth_header,
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        for attempt in range(1, self._attempts + 1):
            try:
                return self._fetch_json(request)
            except _Transient as exc:
                if attempt == self._attempts:
                    raise exc.error from exc.__cause__
                log.warning("SimpleFIN attempt %s failed (%s); retrying in %ss", attempt, exc.error, self._retry_delay)
                self._sleep(self._retry_delay)
        raise AssertionError("unreachable")

    def _fetch_json(self, request: urllib.request.Request) -> dict:
        try:
            with self._opener(request, self._timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                raise SimpleFinAuthError("Access revoked or credentials invalid.") from exc
            if exc.code == 402:
                raise SimpleFinPaymentRequired("SimpleFIN Bridge reports payment required.") from exc
            error = SimpleFinError(f"GET /accounts failed with HTTP {exc.code}.")
            if exc.code in _TRANSIENT_HTTP:
                raise _Transient(error) from exc
            raise error from exc
        except urllib.error.URLError as exc:
            raise _Transient(SimpleFinError(f"Network error contacting {self.host}: {exc.reason}")) from exc
        except TimeoutError as exc:  # socket read timeouts surface as TimeoutError, not URLError
            raise _Transient(SimpleFinError(f"Timed out reading from {self.host}.")) from exc


class _Transient(Exception):
    """Internal: wraps a SimpleFinError that is worth retrying."""

    def __init__(self, error: SimpleFinError):
        super().__init__(str(error))
        self.error = error
