"""A small, careful HTTP client built on urllib.

Everything outbound goes through here so that timeouts, size limits, redirect
limits, retries and byte accounting are applied uniformly. Remote content is
untrusted data: it is never executed, and responses are truncated to a
configured maximum.
"""

from __future__ import annotations

import gzip
import logging
import random
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

log = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "dropwatch/2.0 (+https://github.com/skale-07/dropwatch-v2)"
RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504, 509})
MAX_REDIRECTS = 5


@dataclass
class Response:
    status: int
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    from_cache: bool = False

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def header(self, name: str, default: str = "") -> str:
        for key, value in self.headers.items():
            if key.lower() == name.lower():
                return value
        return default


class HttpError(RuntimeError):
    """A request failed in a way the caller should handle."""

    def __init__(self, message: str, status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Captures the redirect target instead of following it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102, ANN001
        raise _Redirect(code, newurl)


class _Redirect(Exception):
    def __init__(self, status: int, location: str):
        super().__init__(location)
        self.status = status
        self.location = location


@dataclass
class HttpStats:
    requests: int = 0
    bytes: int = 0
    failures: int = 0


class HttpClient:
    """Shared HTTP client with retries, byte accounting and size limits."""

    def __init__(
        self,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 30.0,
        max_bytes: int = 25 * 1024 * 1024,
        max_attempts: int = 3,
        backoff_seconds: float = 1.5,
        backoff_max_seconds: float = 20.0,
        sleeper: Callable[[float], None] = time.sleep,
        stats: HttpStats | None = None,
    ):
        self.user_agent = user_agent
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_attempts = max_attempts
        self.backoff_seconds = backoff_seconds
        self.backoff_max_seconds = backoff_max_seconds
        self.sleeper = sleeper
        self.stats = stats or HttpStats()

    # -- core --------------------------------------------------------------

    def request(
        self,
        url: str,
        method: str = "GET",
        headers: Mapping[str, str] | None = None,
        data: bytes | None = None,
        timeout: float | None = None,
        allow_redirects: bool = True,
        retry: bool = True,
    ) -> Response:
        """Perform one request, retrying transient failures."""
        attempts = self.max_attempts if retry else 1
        last_error: HttpError | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self._once(url, method, headers, data, timeout, allow_redirects)
            except HttpError as exc:
                last_error = exc
                self.stats.failures += 1
                if not exc.retryable or attempt == attempts:
                    raise
                delay = min(
                    self.backoff_seconds * (2 ** (attempt - 1)), self.backoff_max_seconds
                )
                delay = random.uniform(0, delay)
                log.warning(
                    "%s %s failed (%s); retry %d/%d in %.1fs",
                    method,
                    url,
                    exc,
                    attempt,
                    attempts,
                    delay,
                )
                self.sleeper(delay)
        raise last_error or HttpError(f"{method} {url} failed")

    def _once(
        self,
        url: str,
        method: str,
        headers: Mapping[str, str] | None,
        data: bytes | None,
        timeout: float | None,
        allow_redirects: bool,
    ) -> Response:
        request_headers = {
            "User-Agent": self.user_agent,
            "Accept-Encoding": "gzip, deflate",
            **{k: v for k, v in (headers or {}).items()},
        }
        request = urllib.request.Request(  # noqa: S310 - http(s) enforced below
            url, data=data, method=method, headers=request_headers
        )
        if request.type not in {"http", "https"}:
            raise HttpError(f"refusing non-HTTP URL: {url}")

        opener = urllib.request.build_opener(
            *([] if allow_redirects else [_NoRedirect])
        )
        self.stats.requests += 1
        try:
            with opener.open(request, timeout=timeout or self.timeout) as response:
                body = response.read(self.max_bytes + 1)
                if len(body) > self.max_bytes:
                    body = body[: self.max_bytes]
                    log.warning("%s truncated at %d bytes", url, self.max_bytes)
                body = _decode_body(body, response.headers.get("Content-Encoding", ""))
                self.stats.bytes += len(body)
                return Response(
                    status=int(response.status or 0),
                    url=response.url,
                    headers={k: v for k, v in response.headers.items()},
                    body=body,
                )
        except _Redirect as redirect:
            return Response(
                status=redirect.status,
                url=url,
                headers={"Location": redirect.location},
            )
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = exc.read(self.max_bytes)
            except Exception:  # noqa: BLE001 - best effort only
                pass
            self.stats.bytes += len(body)
            if exc.code == 304:  # Not Modified is a success for our purposes
                return Response(
                    status=304,
                    url=url,
                    headers={k: v for k, v in (exc.headers or {}).items()},
                    from_cache=True,
                )
            raise HttpError(
                f"HTTP {exc.code} for {url}",
                status=exc.code,
                retryable=exc.code in RETRY_STATUS,
            ) from exc
        except urllib.error.URLError as exc:
            raise HttpError(f"{type(exc).__name__}: {exc.reason}", retryable=True) from exc
        except (TimeoutError, OSError) as exc:
            raise HttpError(f"{type(exc).__name__}: {exc}", retryable=True) from exc

    # -- conveniences ------------------------------------------------------

    def get(self, url: str, **kwargs: Any) -> Response:
        return self.request(url, "GET", **kwargs)

    def post_json(self, url: str, payload: dict[str, Any], **kwargs: Any) -> Response:
        import json

        headers = {"Content-Type": "application/json", **(kwargs.pop("headers", {}) or {})}
        return self.request(
            url, "POST", headers=headers, data=json.dumps(payload).encode("utf-8"), **kwargs
        )

    def resolve_redirect(self, url: str, max_hops: int = MAX_REDIRECTS) -> str:
        """Follow redirects manually and return the final URL.

        Used to turn aggregator short links into employer URLs without
        downloading the destination page.
        """
        current = url
        for _ in range(max_hops):
            try:
                response = self.request(
                    current, "HEAD", allow_redirects=False, retry=False, timeout=15
                )
            except HttpError as exc:
                if exc.status and 300 <= exc.status < 400:
                    break
                # Some hosts reject HEAD; fall back to a ranged GET.
                try:
                    response = self.request(
                        current,
                        "GET",
                        headers={"Range": "bytes=0-2048"},
                        allow_redirects=False,
                        retry=False,
                        timeout=15,
                    )
                except HttpError:
                    break
            location = response.header("Location")
            if 300 <= response.status < 400 and location:
                current = urllib.parse.urljoin(current, location)
                continue
            break
        return current


def _decode_body(body: bytes, encoding: str) -> bytes:
    encoding = (encoding or "").lower()
    try:
        if "gzip" in encoding:
            return gzip.decompress(body)
        if "deflate" in encoding:
            return zlib.decompress(body)
    except (OSError, zlib.error):
        return body
    return body
