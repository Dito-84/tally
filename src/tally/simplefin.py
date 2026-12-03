"""Minimal SimpleFIN protocol client (stdlib only).

Protocol: https://www.simplefin.org/protocol.html
The access URL embeds HTTP Basic credentials and must be treated as a secret.
"""

from __future__ import annotations

import base64
import binascii
import json
import ssl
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects. urllib would otherwise replay the Authorization header to
    whatever host a redirect points at, leaking the bank-data credentials."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirect refused", headers, fp)


def _default_opener(request: urllib.request.Request, timeout: float):
    context = ssl.create_default_context()  # verifies certificates and hostnames
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), _NoRedirect())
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
    def __init__(self, access_url: str, opener: Opener = _default_opener, timeout: float = 60):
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
        self._timeout = timeout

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
        try:
            with self._opener(request, self._timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                raise SimpleFinAuthError("Access revoked or credentials invalid.") from exc
            if exc.code == 402:
                raise SimpleFinPaymentRequired("SimpleFIN Bridge reports payment required.") from exc
            raise SimpleFinError(f"GET /accounts failed with HTTP {exc.code}.") from exc
        except urllib.error.URLError as exc:
            raise SimpleFinError(f"Network error contacting {self.host}: {exc.reason}") from exc
