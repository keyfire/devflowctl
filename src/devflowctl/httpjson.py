"""Shared JSON-over-HTTP transport layer for GitLab, Jira, and Confluence.

Handles common transport constraints across all three systems:

- **Self-signed certificates**: TLS verification is enabled by default and can be
disabled per environment via `verify-tls = false` or `--insecure`.
- **Hostname-blocking proxies**: automatically falls back to `fallback_host`
(typically an IP) with a `Host` header and records this in `via`.
- **Total proxy blocks**: bypasses environment and Windows proxies via
`DEVFLOW_NO_PROXY` or `[net] no-proxy`; network failures report the active
proxy, its source, and bypass hints (see `proxy_for`, `Transport._failure`).
- **Windows encoding**: request/response payloads use raw bytes and UTF-8 files
rather than process stdin/stdout; `save_json` is the sole response writer.

Secrets (passwords and tokens) are read only from environment variables defined by the profile;
reports may include variable names, never their values.
"""

from __future__ import annotations

import base64
import json
import os
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .errors import ConfigError, TransportError

# Maximum body characters shown when a response is not valid JSON (e.g., proxy error or login
# HTML); full body is still written to file.
TEXT_LIMIT = 600

#: Default timeout for a single HTTP attempt (seconds).
DEFAULT_TIMEOUT = 20.0

#: Default total time budget for a single JsonApi call (seconds), including retries, backoff
#: delays, and switching to `fallback_host`. Kept well below typical 3-minute MCP client
#: timeouts so fallback or `TransportError` returns in time.
DEFAULT_TOTAL_TIMEOUT = 60.0

#: Env toggle to send all devflow requests directly, bypassing configured proxies (parallels
#: `ELEMCTL_NO_PROXY`). Profile key `[net] no-proxy` provides the same bypass per environment,
#: including under MCP where per-call env vars cannot be set.
NO_PROXY_ENV = "DEVFLOWCTL_NO_PROXY"
LEGACY_NO_PROXY_ENV = "DEVFLOW_NO_PROXY"


def _no_proxy_requested(source=None) -> bool:
    """Whether proxy bypass is requested via DEVFLOWCTL_NO_PROXY or DEVFLOW_NO_PROXY."""
    env = environ(source)
    for var_name in (NO_PROXY_ENV, LEGACY_NO_PROXY_ENV):
        value = env.get(var_name, "")
        if value.strip().lower() not in ("", "0", "false", "no"):
            return True
    return False


@dataclass(frozen=True)
class Proxy:
    """Proxy that would handle the request along with its configuration source.

    Identifying the source (environment variable vs. Windows registry settings) tells the
    user where to inspect or disable the proxy on failure.
    """

    url: str
    from_system: bool = False

    @property
    def display(self) -> str:
        """Sanitized proxy address for error hints without credentials (see `_proxy_display`)."""
        return _proxy_display(self.url)

    @property
    def origin(self) -> str:
        """Human-readable description of where the proxy setting came from."""
        return "из настроек Windows" if self.from_system else "из переменной окружения"


def _environment_proxies(source=None) -> dict:
    """Mapping of scheme to proxy URL read from environment variables."""
    if source is None:
        return urllib.request.getproxies_environment()
    return {
        name.lower()[:-6]: value for name, value in source.items()
        if name.lower().endswith("_proxy") and name.lower() != "no_proxy" and value
    }


def _registry_proxies(host: str) -> dict:
    """Mapping of scheme to proxy URL and bypass list from Windows registry settings.

    Matches `urlopen` proxy resolution so error hints surface system proxies too. Returns an
    empty result on non-Windows platforms or if registry access fails.
    """
    if os.name != "nt":
        return {}
    read = getattr(urllib.request, "getproxies_registry", None)
    if read is None:
        return {}
    bypass = getattr(urllib.request, "proxy_bypass_registry", None)
    try:
        if bypass is not None and bypass(host):
            return {}
        return read() or {}
    except OSError:
        return {}


def proxy_for(url: str, source=None, system=None):
    """Return the proxy and source that would be used for this URL, or None.

    Used only for network error hints; devflow does not auto-detect internal hosts,
    requiring explicit bypass via env toggle or profile. Follows `urlopen` (`getproxies`)
    precedence: environment variables first, then system settings. `source` and `system`
    allow injecting both sources in tests.
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    proxies = _environment_proxies(source)
    if proxies:
        if urllib.request.proxy_bypass_environment(host, proxies):
            return None
        found = proxies.get(parts.scheme)
        return Proxy(found) if found else None
    proxies = _registry_proxies(host) if system is None else dict(system)
    found = proxies.get(parts.scheme)
    return Proxy(found, from_system=True) if found else None


def _proxy_display(proxy: str) -> str:
    """Format a proxy URL for error hints without exposing credentials.

    Strips userinfo (e.g. from `http://user:pass@host:port`) so only scheme, host, and port
    appear in reports, `next` hints, or MCP responses.
    """
    parts = urlsplit(proxy)
    if not parts.hostname:
        return proxy
    host = f"{parts.scheme}://{parts.hostname}" if parts.scheme else parts.hostname
    return f"{host}:{parts.port}" if parts.port else host


class HttpResponse:
    """HTTP response: status code, headers, and raw body bytes."""

    def __init__(self, status, headers, body):
        self.status = int(status)
        self.headers = dict(headers or {})
        self.body = body or b""

    def text(self) -> str:
        """Response body decoded as UTF-8 string (invalid bytes replaced)."""
        return self.body.decode("utf-8", errors="replace")

    def json(self):
        """Parsed JSON body, or None if the body is empty."""
        if not self.body:
            return None
        return json.loads(self.text())


def environ(source=None):
    """Environment variable mapping (overridable in tests)."""
    return os.environ if source is None else source


def resolve_secret(names, explicit_name: str = "", source=None) -> tuple[str, str]:
    """Read a secret from the environment and return `(var_name, value)`.

    Exposes the variable name for 401 diagnostics without ever leaking its value.
    """
    source = environ(source)
    candidates = [explicit_name.strip()] if (explicit_name or "").strip() else list(names)
    if not candidates:
        raise ConfigError(
            "не задано имя переменной окружения с секретом: укажите его в профиле "
            "контура либо аргументом --token-env / --password-env"
        )
    for name in candidates:
        value = source.get(name)
        if value:
            return name, value
    raise ConfigError(
        "не найден секрет в окружении: ожидается переменная "
        + " / ".join(candidates)
        + " (значение аргументом командной строки не принимается)"
    )


def resolve_login(explicit: str, names, source=None) -> str:
    """Resolve login from an explicit argument or environment variable, raising clearly if empty.
    """
    source = environ(source)
    value = (explicit or "").strip()
    if value:
        return value
    for name in names:
        if source.get(name):
            return source[name].strip()
    raise ConfigError(
        "не задан логин: укажите --user либо переменную окружения "
        + (" / ".join(names) if names else "(имена переменных задаёт профиль контура)")
    )


_SENSITIVE_REDIRECT_HEADERS = frozenset(
    {"authorization", "private-token", "cookie", "proxy-authorization"}
)


def _same_origin(first_url: str, second_url: str) -> bool:
    """Whether two URLs share the same (scheme, netloc) pair (case-insensitive)."""
    first = urlsplit(first_url)
    second = urlsplit(second_url)
    return (
        first.scheme.lower() == second.scheme.lower()
        and first.netloc.lower() == second.netloc.lower()
    )


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip credential headers when following an HTTP redirect to a different (scheme, netloc).

    The standard HTTPRedirectHandler copies req.headers (including Authorization and
    Private-Token) to the new URL without checking the host. Sensitive headers are removed
    when scheme or host changes, and preserved for same-origin redirects (for example,
    /secure/attachment/1 -> /secure/attachment/1/file.png).
    """

    # Python 3.10's HTTPRedirectHandler only binds 301/302/303/307; 308 was added in 3.11.
    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        effective_code = 307 if (code == 308 and req.get_method() in ("GET", "HEAD")) else code
        new_req = super().redirect_request(req, fp, effective_code, msg, headers, newurl)
        if new_req is None:
            return None
        if not _same_origin(req.full_url, new_req.full_url):
            for name in list(new_req.headers):
                if name.lower() in _SENSITIVE_REDIRECT_HEADERS:
                    del new_req.headers[name]
            for name in list(new_req.unredirected_hdrs):
                if name.lower() in _SENSITIVE_REDIRECT_HEADERS:
                    del new_req.unredirected_hdrs[name]
        return new_req


class Transport:
    """urllib wrapper with three additions: optional TLS verification, Host override, and safe
    redirects.

    Non-2xx responses are returned normally (status code and body are needed to explain
    failures); network errors raise TransportError with method and URL to show which target
    endpoint was hit. Failures through an environment proxy also include the proxy address -
    see _failure.
    """

    def __init__(self, *, verify_tls: bool = True, no_proxy: bool = False):
        self.verify_tls = verify_tls
        # Profile `[net] no-proxy` flag marking all servers in the environment as internal hosts
        # unreachable via proxy; acts alongside `NO_PROXY_ENV`.
        self.no_proxy = bool(no_proxy)
        # Openers are built once - on the first request - and reused afterwards.
        self._proxied = None
        self._direct = None

    def _context(self):
        if self.verify_tls:
            return None
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context

    def _bypasses_proxy(self) -> bool:
        """Whether to bypass proxies based on profile `no_proxy` or `NO_PROXY_ENV`."""
        return self.no_proxy or _no_proxy_requested()

    def _opener(self, url):
        """Request opener: standard (via environment proxy) or direct.

        Both use _SafeRedirectHandler to strip authorization headers on cross-(scheme,
        netloc) redirects. The standard opener keeps the default ProxyHandler (reads
        environment and registry proxies), while direct sets an empty ProxyHandler({}).
        """
        if not self._bypasses_proxy():
            if self._proxied is None:
                self._proxied = urllib.request.build_opener(
                    urllib.request.HTTPSHandler(context=self._context()),
                    _SafeRedirectHandler(),
                )
            return self._proxied.open
        if self._direct is None:
            self._direct = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=self._context()),
                _SafeRedirectHandler(),
            )
        return self._direct.open

    def request(self, method, url, *, headers=None, data=None, timeout=DEFAULT_TIMEOUT):
        request = urllib.request.Request(url, data=data, method=method)
        for name, value in (headers or {}).items():
            # `Host` must be an unredirected header so `http.client` sets `skip_host` and IP
            # requests reach the intended virtual host.
            if name.lower() == "host":
                request.add_unredirected_header("Host", value)
            else:
                request.add_header(name, value)
        opener = self._opener(url)
        try:
            with opener(request, timeout=timeout) as response:
                return HttpResponse(response.status, response.headers, response.read())
        except urllib.error.HTTPError as error:
            return HttpResponse(error.code, error.headers, error.read())
        except OSError as error:
            raise TransportError(self._failure(method, url, error)) from error

    def _failure(self, method, url, error) -> str:
        """Format a network failure message, appending a proxy hint if a proxy was active.

        A proxy blocking an internal host often surfaces as a connection drop (`WinError
        10060`, `SSL: UNEXPECTED_EOF`). Checks env and system proxies like `urlopen` and
        names the source, unless bypass is enabled or no proxy applies.
        """
        message = f"сетевая ошибка {method} {url}: {error}"
        if self._bypasses_proxy():
            return message
        proxy = proxy_for(url)
        if not proxy:
            return message
        return message + (
            f" (шёл через прокси {proxy.display} {proxy.origin} – в обход: переменная "
            f"{NO_PROXY_ENV}=1 либо ключ профиля [net] no-proxy = true)"
        )


@dataclass
class Reply:
    """API response: status code, parsed JSON, decoded text, and request URL.

    Retains headers (`X-Next-Page` pagination) and raw bytes so GitLab job artifacts and
    repository files preserve original BOM and line endings.
    """

    status: int
    data: object = None
    text: str = ""
    url: str = ""
    via: str = ""
    headers: dict = field(default_factory=dict)
    body: bytes = b""

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def header(self, name: str, default=None):
        """Case-insensitive header lookup, returning `default` if absent."""
        wanted = name.casefold()
        for key, value in (self.headers or {}).items():
            if str(key).casefold() == wanted:
                return value
        return default

    def brief(self) -> dict:
        """Short summary for reporting without the full response body."""
        report = {"status": self.status, "url": self.url}
        if self.via:
            report["via"] = self.via
        if not self.ok:
            report["body"] = (self.text or "")[:TEXT_LIMIT]
        return report


@dataclass
class JsonApi:
    """JSON API client for a single system with base URL, credentials, and fallback host.

    Falls back to `fallback_host` (typically an IP) if the primary host fails due to
    hostname-blocking proxies, recording the fallback in `via`.
    """

    base: str
    headers: dict = field(default_factory=dict)
    timeout: float = DEFAULT_TIMEOUT
    # Total time budget per `request()` call in seconds (retries + delays + `fallback_host`). If
    # None, uses `DEFAULT_TOTAL_TIMEOUT`, floored at explicit `timeout` (or `2 * timeout` when
    # `fallback_host` is set) so `--timeout` is not silently truncated.
    total_timeout: float | None = None
    verify_tls: bool = True
    # Profile `[net] no-proxy` flag for this system (see `Transport.no_proxy`); ignored when a
    # custom `transport` (e.g. `RouteTransport` in tests) is provided.
    no_proxy: bool = False
    fallback_host: str = ""
    transport: object = None
    name: str = ""
    used_fallback: bool = False
    # Retry transient network/DNS failures (e.g. `getaddrinfo failed`) after a short delay;
    # non-2xx HTTP responses are not retried.
    retries: int = 2
    retry_pause: float = 2.0
    sleep: object = None
    clock: object = None
    retried: int = 0

    def __post_init__(self):
        self.base = (self.base or "").rstrip("/")
        if "://" not in self.base:
            self.base = "https://" + self.base
        if self.transport is None:
            self.transport = Transport(verify_tls=self.verify_tls, no_proxy=self.no_proxy)

    @property
    def host(self) -> str:
        return urlsplit(self.base).netloc

    def url(self, path: str, params=None) -> str:
        url = self.base + "/" + str(path).lstrip("/")
        pairs = [(k, v) for k, v in (params or {}).items() if v not in (None, "")]
        if pairs:
            url += "?" + urlencode(pairs)
        return url

    def _fallback_url(self, url: str) -> str:
        """Same request path targeting `fallback_host` (host substituted)."""
        split = urlsplit(url)
        return url.replace(f"{split.scheme}://{split.netloc}", f"{split.scheme}://{self.fallback_host}", 1)

    def _budget(self, *, retry: bool, with_fallback: bool) -> float:
        """Total time budget per `request()` call (seconds)."""
        if self.total_timeout is not None:
            return float(self.total_timeout)
        attempt = float(self.timeout)
        minimum = attempt * 2.0 if (retry and with_fallback) else attempt
        return max(DEFAULT_TOTAL_TIMEOUT, minimum)

    def _budget_error(self, method: str, url: str, last, budget: float) -> TransportError:
        """Clear TransportError when the total time budget is exhausted."""
        if last is not None:
            return TransportError(f"{last} (исчерпан общий бюджет времени {budget:g} с)")
        return TransportError(
            f"сетевая ошибка {method} {url}: исчерпан общий бюджет времени {budget:g} с"
        )

    def _attempt(self, method, url, headers, data, *, deadline: float, now):
        """Execute a request retrying transport failures within deadline: returns (response, error,
        exhausted).

        Only transport errors (DNS resolution, dropped connections) are retried, since
        closing calls are idempotent when the request never reached the server. Each
        attempt is capped to the remaining time before deadline, and retry_pause never
        sleeps past the deadline or runs if no time remains for another attempt.
        """
        pause = self.sleep or time.sleep
        retry_pause = max(0.0, float(self.retry_pause))
        attempt_limit = max(0, int(self.retries)) + 1
        last = None
        for attempt in range(attempt_limit):
            remaining = deadline - now()
            if remaining <= 0:
                return None, last, True
            step_timeout = min(float(self.timeout), remaining)
            try:
                response = self.transport.request(
                    method, url, headers=headers, data=data, timeout=step_timeout
                )
                return response, None, False
            except TransportError as error:
                last = error
                remaining = deadline - now()
                if remaining <= 0:
                    return None, last, True
                if attempt + 1 >= attempt_limit:
                    return None, last, False
                if retry_pause > 0 and remaining <= retry_pause:
                    return None, last, True
                self.retried += 1
                if retry_pause > 0:
                    pause(retry_pause)
        return None, last, False

    def request(self, method: str, path: str, *, params=None, payload=None, headers=None,
                data=None, retry: bool = True, use_fallback: bool = False) -> Reply:
        """Send an HTTP request with UTF-8 request bytes and raw response bytes, returning non-2xx
        statuses as responses rather than exceptions so callers can report
        domain-specific errors (e.g., missing issue vs. missing branch).

        payload is serialized to JSON by this layer, whereas data supplies pre-encoded
        bytes (such as multipart uploads) whose Content-Type header must be set by the
        caller so uploads still go through retries and fallback routing. Set retry=False
        to disable retries, or use_fallback=True to route directly to the fallback host
        when prior reads have confirmed it is reachable.
        """
        if payload is not None and data is not None:
            raise ValueError("payload и data вместе не задаются")
        url = self.url(path, params)
        request_headers = dict(self.headers)
        via = ""
        if use_fallback:
            if not self.fallback_host:
                raise ValueError("запасной адрес не задан")
            url = self._fallback_url(url)
            request_headers["Host"] = self.host
            via = self.fallback_host
        request_headers.setdefault("Accept", "application/json")
        if payload is not None:
            request_headers["Content-Type"] = "application/json"
        request_headers.update(headers or {})
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        now = self.clock or time.monotonic
        started = now()
        with_fallback = bool(retry and not via and self.fallback_host)
        budget = self._budget(retry=retry, with_fallback=with_fallback)
        if budget <= 0:
            raise self._budget_error(method, url, None, budget)
        overall_deadline = started + budget

        if not retry:
            step_timeout = min(float(self.timeout), budget)
            try:
                response = self.transport.request(
                    method, url, headers=request_headers, data=data, timeout=step_timeout
                )
            except TransportError as error:
                if self.total_timeout is not None and now() >= overall_deadline:
                    raise self._budget_error(method, url, error, budget) from error
                raise
        else:
            # When fallback_host is configured, split the timeout budget in half so the primary
            # host cannot consume it all and fallback_host retains a guaranteed reserve plus any
            # unused primary time.
            primary_deadline = started + budget / 2.0 if with_fallback else overall_deadline
            response, error, exhausted = self._attempt(
                method, url, request_headers, data, deadline=primary_deadline, now=now
            )
            if response is None:
                if not with_fallback:
                    if exhausted or now() >= overall_deadline:
                        raise self._budget_error(method, url, error, budget) from error
                    raise error
                # Primary hostname unreachable or budget exhausted: retry the same request
                # against the profile-configured fallback address with the original Host header.
                fallback_url = self._fallback_url(url)
                request_headers["Host"] = self.host
                response, fallback_error, fallback_exhausted = self._attempt(
                    method, fallback_url, request_headers, data,
                    deadline=overall_deadline, now=now,
                )
                if response is None:
                    last = fallback_error if fallback_error is not None else error
                    if fallback_exhausted or now() >= overall_deadline:
                        raise self._budget_error(method, fallback_url, last, budget) from last
                    raise last
                url = fallback_url
                via = self.fallback_host
        if via:
            self.used_fallback = True
        text = response.text()
        try:
            data = response.json()
        except ValueError:
            data = None
        return Reply(
            status=response.status, data=data, text=text, url=url, via=via,
            headers=dict(response.headers or {}), body=response.body,
        )

    def get(self, path, **kwargs) -> Reply:
        return self.request("GET", path, **kwargs)

    def head(self, path, **kwargs) -> Reply:
        """Fetch headers only (file size and whether the storage supports Range requests)."""
        return self.request("HEAD", path, **kwargs)

    def post(self, path, **kwargs) -> Reply:
        return self.request("POST", path, **kwargs)

    def put(self, path, **kwargs) -> Reply:
        return self.request("PUT", path, **kwargs)

    def delete(self, path, **kwargs) -> Reply:
        return self.request("DELETE", path, **kwargs)


def basic_headers(user: str, password: str) -> dict:
    """HTTP Basic header. Password stays here and never enters reports."""
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return {"Authorization": "Basic " + token}


def bearer_headers(token: str) -> dict:
    """HTTP Bearer header for Personal Access Tokens."""
    return {"Authorization": "Bearer " + token}


def save_json(path: str, payload, text: str = "") -> str:
    """Write the response to a UTF-8 file without BOM (the single disk output path)."""
    target = Path(path)
    if target.parent and not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
    body = (
        json.dumps(payload, ensure_ascii=False, indent=2)
        if payload is not None
        else (text or "")
    )
    target.write_text(body, encoding="utf-8", newline="\n")
    return str(target.resolve())


def save_text(path: str, text: str) -> str:
    """Write text (e.g., page storage markup) to a UTF-8 file without BOM."""
    target = Path(path)
    if target.parent and not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    return str(target.resolve())


def save_bytes(path: str, body: bytes) -> str:
    """Write raw bytes verbatim (job artifact, repository file) with no re-encoding."""
    target = Path(path)
    if target.parent and not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(body or b"")
    return str(target.resolve())


def read_text(path: str) -> str:
    """Read a user-edited file using utf-8-sig to strip any editor-added BOM."""
    target = Path(path)
    if not target.is_file():
        raise ConfigError(f"файл не найден: {target}")
    return target.read_text(encoding="utf-8-sig")


__all__ = [
    "DEFAULT_TIMEOUT",
    "DEFAULT_TOTAL_TIMEOUT",
    "HttpResponse",
    "JsonApi",
    "NO_PROXY_ENV",
    "Proxy",
    "Reply",
    "Transport",
    "basic_headers",
    "bearer_headers",
    "environ",
    "proxy_for",
    "read_text",
    "resolve_login",
    "resolve_secret",
    "save_bytes",
    "save_json",
    "save_text",
]
