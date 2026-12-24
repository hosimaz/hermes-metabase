"""A small Metabase REST client. Standard library only.

* Authenticates with an API key (``x-api-key``) or a user's password: a session
  (``X-Metabase-Session``) is opened on first use, kept in memory only (per
  server, user and password, so profiles never share one), and reopened once if
  Metabase answers 401. A failed sign-in is never retried: Metabase locks an
  account after repeated failures.
* Redirects are never followed: urllib would replay the credential header to
  wherever a redirect points, including another host.
* A query Metabase reports as ``failed`` is an error whatever the HTTP status
  (Metabase 0.58 answers 202, 0.65 answers 400), never an empty result.
* GETs are retried on rate limits, gateway errors and dropped connections; a
  query or a change only when the server refused it outright (429, 503). A change
  that got no clear answer is reported as such (``unclear``), never repeated.
* The credential never appears in an error message.
"""
from __future__ import annotations

import hashlib
import json
import random
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional, Tuple

VERSION = "2.0.3"
_MAX_RESPONSE = 64 * 1024 * 1024
_RETRY_GET = (429, 502, 503, 504)
_RETRY_POST = (429, 503)
_ATTEMPTS = 3

_SESSIONS: Dict[Tuple[str, str, str], str] = {}
_SESSIONS_LOCK = threading.Lock()


class MetabaseError(Exception):
    """An API call failed. ``status`` is the HTTP status (0 = no response).
    ``query_error`` marks a query Metabase ran and reported as failed (bad SQL, timeout…)."""

    def __init__(self, message: str, status: int = 0, *, query_error: bool = False, sign_in_failed: bool = False):
        super().__init__(message)
        self.status = status
        self.query_error = query_error
        self.sign_in_failed = sign_in_failed

    @property
    def unclear(self) -> bool:
        """The server may have done what it was asked although no success came back."""
        return self.status == 0 or self.status == 200 or self.status >= 500


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise urllib.error.HTTPError(
            req.full_url, code,
            f"the server redirected to {newurl}; set the URL to the final address "
            "(redirects are not followed so the credential cannot leak)",
            headers, fp,
        )


def _opener(ca_file: Optional[str]):
    context = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
    return urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=context))


def forget_sessions() -> None:
    """Drop every cached session (tests; a password change)."""
    with _SESSIONS_LOCK:
        _SESSIONS.clear()


class MetabaseClient:
    def __init__(self, url: str, credentials: Dict[str, str], *, timeout: float = 120.0,
                 ca_file: Optional[str] = None, sleep=None):
        self.url = url.rstrip("/")
        self._creds = dict(credentials)
        self.timeout = timeout
        self._sleep = sleep
        self._opener = _opener(ca_file)
        self._secrets = [v for k, v in self._creds.items() if k in ("api_key", "password") and len(v) >= 6]
        password = self._creds.get("password", "")
        self._session_key = (self.url, self._creds.get("username", ""),
                             hashlib.sha256(password.encode()).hexdigest()) if password else None

    @property
    def uses_api_key(self) -> bool:
        return "api_key" in self._creds

    # ------------------------------------------------------------------ auth
    def _redact(self, text: str) -> str:
        for secret in self._secrets + ([self._cached_session()] if self._session_key else []):
            if secret:
                text = text.replace(secret, "***")
        return text

    def hide(self, value: str) -> None:
        """Keep a secret sent in a request body out of every later error message."""
        if len(value) >= 4:
            self._secrets.append(value)

    def _cached_session(self) -> str:
        with _SESSIONS_LOCK:
            return _SESSIONS.get(self._session_key, "") if self._session_key else ""

    def _login(self) -> str:
        body = json.dumps({"username": self._creds["username"], "password": self._creds["password"]}).encode()
        try:
            data = self._send("POST", "/api/session", body, {})
        except MetabaseError as exc:
            if exc.status in (400, 401):
                raise MetabaseError(f"signing in to Metabase as {self._creds['username']} failed: wrong username "
                                    "or password (not retried: Metabase locks accounts after repeated failures)",
                                    exc.status, sign_in_failed=True) from None
            raise
        session = str((data or {}).get("id") or "")
        if not session:
            raise MetabaseError("signing in to Metabase returned no session")
        with _SESSIONS_LOCK:
            _SESSIONS[self._session_key] = session
        return session

    def _auth_headers(self, fresh: bool = False) -> Dict[str, str]:
        if self.uses_api_key:
            return {"x-api-key": self._creds["api_key"]}
        session = "" if fresh else self._cached_session()
        return {"X-Metabase-Session": session or self._login()}

    # ------------------------------------------------------------------ calls
    def call(self, method: str, path: str, *, query: Optional[Dict[str, Any]] = None, body: Any = None,
             form: Optional[Dict[str, str]] = None, raw: bool = False, plain: bool = False) -> Any:
        """``raw``: the response bytes. ``plain``: not a query; a ``status: failed`` field is data (a failed
        background task), and a response that is not JSON (one setting's value) comes back as text."""
        q = [(k, v) for k, v in (query or {}).items() if v is not None and v != "" and not isinstance(v, list)]
        q += [(k, item) for k, v in (query or {}).items() if isinstance(v, list) for item in v]
        url_path = path + (("?" + urllib.parse.urlencode(q)) if q else "")
        if form is not None:
            payload = urllib.parse.urlencode(form).encode("utf-8")
            ctype = "application/x-www-form-urlencoded"
        else:
            payload = None if body is None else json.dumps(body).encode("utf-8")
            ctype = "application/json"
        retry_on = _RETRY_GET if method == "GET" else _RETRY_POST
        relogged = False
        attempt = 0
        while True:
            try:
                headers = {**self._auth_headers(), "Content-Type": ctype}
                data = self._send(method, url_path, payload, headers, raw=raw, plain=plain)
            except MetabaseError as exc:
                if exc.sign_in_failed:
                    raise
                if exc.status == 401 and not self.uses_api_key and not relogged:
                    relogged = True
                    with _SESSIONS_LOCK:
                        _SESSIONS.pop(self._session_key, None)
                    continue
                attempt += 1
                retryable = exc.status in retry_on or (exc.status == 0 and method == "GET")
                if not retryable or attempt >= _ATTEMPTS:
                    raise
                delay = getattr(exc, "retry_after", None) or min(8.0, 0.5 * 2 ** attempt)
                (self._sleep or time.sleep)(delay + random.uniform(0, 0.25))
                continue
            if not raw and not plain and isinstance(data, dict) and data.get("status") == "failed":
                raise self._query_failed(f"{method} {path}", data, 202)
            return data

    def _send(self, method: str, path: str, payload: Optional[bytes], headers: Dict[str, str],
              raw: bool = False, plain: bool = False) -> Any:
        request = urllib.request.Request(self.url + path, data=payload, method=method, headers={
            "Content-Type": "application/json", "Accept": "application/json, text/csv, */*",
            "User-Agent": f"hermes-metabase/{VERSION}", **headers})
        label = f"{method} {path.split('?')[0]}"
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                body = response.read(_MAX_RESPONSE + 1)
        except urllib.error.HTTPError as exc:
            raise self._http_error(label, exc) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise MetabaseError(self._redact(f"{label}: no answer from {self.url}: {reason}")) from None
        if len(body) > _MAX_RESPONSE:
            raise MetabaseError(f"{label}: the response is larger than {_MAX_RESPONSE // 1024 // 1024} MB")
        if raw:
            return body
        if not body.strip():
            return None
        try:
            return json.loads(body.decode("utf-8"))
        except ValueError:
            if plain and not body.lstrip()[:1] == b"<":
                return body.decode("utf-8", "replace")
            raise MetabaseError(f"{label}: the server did not return JSON (is the url setting right?)", 200) from None

    def _query_failed(self, label: str, data: Dict[str, Any], status: int) -> MetabaseError:
        error = str(data.get("error") or "the query failed")
        kind = str(data.get("error_type") or "")
        if kind == "missing-required-permission" or "permission" in kind:
            return MetabaseError(self._redact(f"{label}: this Metabase user may not run this ({error})"), 403)
        return MetabaseError(self._redact(f"{label}: {error}"), status, query_error=True)

    def _http_error(self, label: str, exc: urllib.error.HTTPError) -> MetabaseError:
        text = exc.read(256 * 1024).decode("utf-8", "replace")
        data: Any = None
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("status") == "failed":
            return self._query_failed(label, data, exc.code)
        message = ""
        if isinstance(data, dict):
            message = str(data.get("message") or data.get("errors") or "")
        message = (message or text.strip() or str(exc.reason or ""))[:500]
        hint = {
            401: " (the API key or session is invalid, expired or revoked)",
            403: " (this Metabase user's groups do not allow this)",
            404: " (not found, or not visible to this Metabase user)",
            429: " (rate limited)",
        }.get(exc.code, "")
        err = MetabaseError(self._redact(f"{label}: HTTP {exc.code} {message}{hint}"), exc.code)
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        if retry_after:
            try:
                err.retry_after = min(30.0, float(retry_after))  # type: ignore[attr-defined]
            except ValueError:
                pass
        return err
