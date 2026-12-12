"""Environment proxy handling: env toggle, profile key, and network error hint.

DEVFLOWCTL_NO_PROXY and the [net] no-proxy profile key control proxy bypass for one-off CLI
invocations and profile-wide settings (including MCP), respectively. Network errors include a
proxy hint only when the request actually went through a proxy; when bypass is enabled or no
proxy is configured, the message is unchanged.
"""

from __future__ import annotations

import os
import urllib.request

import pytest

from devflowctl import confluence, gitlab, httpjson, jira, profile
from devflowctl.errors import TransportError
from devflowctl.httpjson import (
    DEFAULT_TIMEOUT,
    DEFAULT_TOTAL_TIMEOUT,
    NO_PROXY_ENV,
    HttpResponse,
    JsonApi,
    Transport,
    _no_proxy_requested,
    proxy_for,
)

#: Original registry lookup captured before the autouse fixture stubs it out, used by tests
#: exercising the function directly.
REGISTRY_PROXIES = httpjson._registry_proxies

GITLAB_CONTOUR = {
    "gitlab": {"base": "https://git-internal.example.com", "token-env": ["GITLAB_TOKEN"]},
    "net": {"no-proxy": True},
}


@pytest.fixture(autouse=True)
def silent_system_settings(monkeypatch):
    """Isolate tests from host proxy configuration.

    Stubs the Windows registry lookup and clears HTTP_PROXY/NO_PROXY env vars so results do
    not depend on the runner machine; tests covering system proxies inject values explicitly
    via `system` or by patching this hook.
    """
    monkeypatch.setattr(httpjson, "_registry_proxies", lambda host: {})
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name, raising=False)



# -- DEVFLOWCTL_NO_PROXY toggle ----------------------------------------------------


def test_switch_is_off_without_the_variable():
    assert _no_proxy_requested({}) is False


@pytest.mark.parametrize("value", ["1", "true", "yes", "да", "TRUE", " 1 ", "anything"])
def test_switch_recognizes_any_value_outside_the_falsy_list(value):
    """Like ELEMCTL_NO_PROXY: falsy-value denylist rather than truthy-value allowlist."""
    assert _no_proxy_requested({NO_PROXY_ENV: value}) is True


@pytest.mark.parametrize("value", ["", "0", "false", "no", "False", "NO", "  "])
def test_switch_recognizes_the_falsy_values(value):
    assert _no_proxy_requested({NO_PROXY_ENV: value}) is False


# -- proxy resolution for target URL -----------------------------------------------


def test_proxy_for_reads_the_matching_scheme():
    env = {"HTTPS_PROXY": "http://127.0.0.1:12334", "HTTP_PROXY": "http://127.0.0.1:12335"}
    https = proxy_for("https://git-internal.example.com/api/v4/projects", env)
    http = proxy_for("http://git-internal.example.com/api/v4/projects", env)
    assert (https.url, https.from_system) == ("http://127.0.0.1:12334", False)
    assert (http.url, http.from_system) == ("http://127.0.0.1:12335", False)


def test_proxy_for_is_none_without_a_configured_proxy():
    assert proxy_for("https://git-internal.example.com/api/v4/projects", {}, system={}) is None


def test_proxy_for_reads_the_system_settings_when_the_environment_is_silent():
    """Matches urlopen precedence: read Windows registry when env vars are unset."""
    found = proxy_for(
        "https://git-internal.example.com/api/v4/projects", {}, system={"https": "http://corp.local:3128"},
    )
    assert (found.url, found.from_system) == ("http://corp.local:3128", True)


def test_the_environment_outranks_the_system_settings():
    """When both are present, urlopen uses env vars and skips the Windows registry."""
    found = proxy_for(
        "https://git-internal.example.com/api/v4/projects",
        {"HTTPS_PROXY": "http://127.0.0.1:12334"},
        system={"https": "http://corp.local:3128"},
    )
    assert (found.url, found.from_system) == ("http://127.0.0.1:12334", False)


def test_the_system_settings_of_the_scheme_are_the_ones_that_count():
    """Registry specifies an HTTP proxy, so an HTTPS request does not use it."""
    assert proxy_for(
        "https://git-internal.example.com/api/v4/projects", {}, system={"http": "http://corp.local:3128"},
    ) is None


def test_the_system_settings_are_not_read_outside_windows(monkeypatch):
    """Skip Windows registry lookup on Linux and macOS and return an empty result.

    Tests the real REGISTRY_PROXIES function with a raising stub to verify the registry
    reader is never called.
    """
    def explode():
        raise AssertionError("реестр на этой системе трогать нельзя")

    monkeypatch.setattr(httpjson.os, "name", "posix")
    monkeypatch.setattr(urllib.request, "getproxies_registry", explode, raising=False)
    assert REGISTRY_PROXIES("git-internal.example.com") == {}


def test_the_system_settings_survive_a_registry_that_refuses_to_answer(monkeypatch):
    """If reading the registry fails, omit the hint rather than masking the network error."""
    def refuse():
        raise OSError("реестр недоступен")

    monkeypatch.setattr(httpjson.os, "name", "nt")
    monkeypatch.setattr(urllib.request, "getproxies_registry", refuse, raising=False)
    assert REGISTRY_PROXIES("git-internal.example.com") == {}


def test_the_system_settings_honour_the_registrys_own_bypass_list(monkeypatch):
    """Hosts matching registry ProxyOverride bypass the proxy, so no proxy hint is shown."""
    monkeypatch.setattr(httpjson.os, "name", "nt")
    monkeypatch.setattr(
        urllib.request, "getproxies_registry", lambda: {"https": "http://corp.local:3128"},
        raising=False,
    )
    monkeypatch.setattr(
        urllib.request, "proxy_bypass_registry", lambda host: host == "git-internal.example.com",
        raising=False,
    )
    assert REGISTRY_PROXIES("git-internal.example.com") == {}
    assert REGISTRY_PROXIES("issues-internal.example.com") == {"https": "http://corp.local:3128"}


def test_proxy_for_honours_the_environments_own_no_proxy_list(monkeypatch):
    """Process no_proxy host list is separate from DEVFLOWCTL_NO_PROXY and must come from
    os.environ (see getproxies_environment), since a scheme->proxy dict lacks the bypass
    suffix list used by urllib.
    """
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:12334")
    monkeypatch.setenv("NO_PROXY", "git-internal.example.com")
    assert proxy_for("https://git-internal.example.com/api/v4/projects") is None
    assert proxy_for("https://issues-internal.example.com/rest/api/2").url == "http://127.0.0.1:12334"


# -- profile key -------------------------------------------------------------------


def test_profile_declares_no_proxy_for_its_servers():
    contour = profile.parse({"net": {"no-proxy": True}}, source="тест")
    assert contour.net.no_proxy is True


def test_no_proxy_defaults_to_false():
    assert profile.parse({}, source="тест").net.no_proxy is False


def test_profile_can_enable_no_proxy_for_its_servers():
    """Profile [net] no-proxy enables direct connections for both CLI and MCP."""
    assert profile.load(profile.DEFAULT_NAME).net.no_proxy is False
    assert profile.parse({"net": {"no-proxy": True}}, source="test").net.no_proxy is True


# -- client: opener selection ------------------------------------------------------


def test_the_opener_uses_environment_proxy_and_safe_redirect_by_default(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:12334")
    monkeypatch.delenv(NO_PROXY_ENV, raising=False)
    transport = Transport()
    transport._opener("https://git-internal.example.com/api")
    assert transport._proxied is not None
    assert transport._direct is None
    assert any(isinstance(h, urllib.request.ProxyHandler) for h in transport._proxied.handlers)
    assert any(isinstance(h, httpjson._SafeRedirectHandler) for h in transport._proxied.handlers)


def test_the_opener_bypasses_the_proxy_when_the_switch_is_on(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:12334")
    monkeypatch.setenv(NO_PROXY_ENV, "1")
    transport = Transport()
    transport._opener("https://git-internal.example.com/api")
    assert transport._direct is not None
    assert transport._proxied is None
    assert not any(isinstance(h, urllib.request.ProxyHandler) for h in transport._direct.handlers)
    assert any(isinstance(h, httpjson._SafeRedirectHandler) for h in transport._direct.handlers)


def test_the_opener_bypasses_the_proxy_when_the_profile_key_is_set(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:12334")
    monkeypatch.delenv(NO_PROXY_ENV, raising=False)
    transport = Transport(no_proxy=True)
    transport._opener("https://git-internal.example.com/api")
    assert transport._direct is not None
    assert transport._proxied is None
    assert not any(isinstance(h, urllib.request.ProxyHandler) for h in transport._direct.handlers)
    assert any(isinstance(h, httpjson._SafeRedirectHandler) for h in transport._direct.handlers)


def test_the_direct_opener_is_built_once_and_reused(monkeypatch):
    """The opener is a bound method object recreated on every attribute access, even on the same
    instance, so check the cache on the built object rather than `.open`.
    """
    monkeypatch.setenv(NO_PROXY_ENV, "1")
    transport = Transport()
    transport._opener("https://a.internal/x")
    built = transport._direct
    assert built is not None
    transport._opener("https://b.internal/y")
    assert transport._direct is built


# -- network error hint --------------------------------------------------------


def test_the_hint_names_the_proxy_and_both_ways_around_it(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:12334")
    monkeypatch.delenv(NO_PROXY_ENV, raising=False)
    transport = Transport()

    message = transport._failure(
        "GET", "https://git-internal.example.com/api/v4/projects",
        OSError("[WinError 10060] удалённый узел не ответил"),
    )

    assert message.startswith("сетевая ошибка GET https://git-internal.example.com/api/v4/projects: ")
    assert "127.0.0.1:12334" in message
    assert "из переменной окружения" in message
    assert NO_PROXY_ENV in message
    assert "no-proxy" in message


def test_the_hint_appears_for_a_proxy_taken_from_the_system_settings(monkeypatch):
    """Proxy is configured in Windows settings without env vars: urlopen uses it, so the hint must
    be included (previously missing).
    """
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv(NO_PROXY_ENV, raising=False)
    monkeypatch.setattr(
        httpjson, "_registry_proxies", lambda host: {"https": "http://corp.local:3128"},
    )
    transport = Transport()

    message = transport._failure(
        "GET", "https://git-internal.example.com/api/v4/projects",
        OSError("[WinError 10060] удалённый узел не ответил"),
    )

    assert "http://corp.local:3128" in message
    assert "из настроек Windows" in message
    assert NO_PROXY_ENV in message
    assert "no-proxy" in message


def test_the_hint_names_the_environment_when_both_sources_have_a_proxy(monkeypatch):
    """Reports the actual proxy source used for the request."""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:12334")
    monkeypatch.delenv(NO_PROXY_ENV, raising=False)
    monkeypatch.setattr(
        httpjson, "_registry_proxies", lambda host: {"https": "http://corp.local:3128"},
    )
    transport = Transport()

    message = transport._failure("GET", "https://git-internal.example.com/api/v4/projects", OSError("boom"))

    assert "127.0.0.1:12334" in message
    assert "из переменной окружения" in message
    assert "corp.local" not in message


def test_the_hint_hides_the_credentials_of_a_system_proxy_too(monkeypatch):
    """Proxy credentials in the URL are redacted regardless of proxy source."""
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv(NO_PROXY_ENV, raising=False)
    monkeypatch.setattr(
        httpjson, "_registry_proxies",
        lambda host: {"https": "http://corpuser:s3cr3t@proxy.corp.local:3128"},
    )
    transport = Transport()

    message = transport._failure("GET", "https://git-internal.example.com/api/v4/projects", OSError("boom"))

    assert "corpuser" not in message and "s3cr3t" not in message and "@" not in message
    assert "http://proxy.corp.local:3128" in message
    assert "из настроек Windows" in message


def test_no_hint_when_neither_source_has_a_proxy(monkeypatch):
    """Neither env vars nor system proxy settings are present - error message stays unchanged."""
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(NO_PROXY_ENV, raising=False)
    transport = Transport()

    message = transport._failure("GET", "https://git-internal.example.com/api/v4/projects", OSError("boom"))

    assert message == "сетевая ошибка GET https://git-internal.example.com/api/v4/projects: boom"


def test_no_hint_for_a_system_proxy_when_the_switch_bypasses_it(monkeypatch):
    """Proxy bypass disables both sources, so system proxy is not blamed either."""
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.setenv(NO_PROXY_ENV, "1")
    monkeypatch.setattr(
        httpjson, "_registry_proxies", lambda host: {"https": "http://corp.local:3128"},
    )
    transport = Transport()

    message = transport._failure("GET", "https://git-internal.example.com/api/v4/projects", OSError("boom"))

    assert "corp.local" not in message


def test_the_hint_never_prints_the_proxys_credentials(monkeypatch):
    """HTTPS_PROXY often contains credentials - the hint must show only scheme://host:port and
    strip anything before @.
    """
    monkeypatch.setenv("HTTPS_PROXY", "http://corpuser:s3cr3t@proxy.corp.local:3128")
    monkeypatch.delenv(NO_PROXY_ENV, raising=False)
    transport = Transport()

    message = transport._failure("GET", "https://git-internal.example.com/api/v4/projects", OSError("boom"))

    assert "corpuser" not in message
    assert "s3cr3t" not in message
    assert "@" not in message
    assert "http://proxy.corp.local:3128" in message


def test_no_hint_without_a_configured_proxy(monkeypatch):
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv(NO_PROXY_ENV, raising=False)
    transport = Transport()

    message = transport._failure("GET", "https://git-internal.example.com/api/v4/projects", OSError("boom"))

    assert message == "сетевая ошибка GET https://git-internal.example.com/api/v4/projects: boom"


def test_no_hint_when_the_switch_already_bypasses_the_proxy(monkeypatch):
    """Proxy bypass is already enabled - request bypassed the proxy, so no proxy is blamed."""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:12334")
    monkeypatch.setenv(NO_PROXY_ENV, "1")
    transport = Transport()

    message = transport._failure("GET", "https://git-internal.example.com/api/v4/projects", OSError("boom"))

    assert "127.0.0.1:12334" not in message


def test_no_hint_when_the_profile_key_already_bypasses_the_proxy(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:12334")
    monkeypatch.delenv(NO_PROXY_ENV, raising=False)
    transport = Transport(no_proxy=True)

    message = transport._failure("GET", "https://git-internal.example.com/api/v4/projects", OSError("boom"))

    assert "127.0.0.1:12334" not in message


# -- JsonApi: field propagates to the default-constructed transport ------------


def test_json_api_passes_no_proxy_to_its_own_transport():
    client = JsonApi(base="https://git-internal.example.com", no_proxy=True)
    assert client.transport.no_proxy is True


def test_json_api_no_proxy_defaults_to_false():
    client = JsonApi(base="https://git-internal.example.com")
    assert client.transport.no_proxy is False


# -- building clients from profile: gitlab.api and peers -----------------------


def test_gitlab_api_carries_the_profile_key_to_the_transport(monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", "секрет")
    contour = profile.parse(GITLAB_CONTOUR, source="тест")
    client = gitlab.api(contour)
    assert client.transport.no_proxy is True


def test_jira_api_carries_the_profile_key_to_the_transport(monkeypatch):
    monkeypatch.setenv("JIRA_USER", "тестов")
    monkeypatch.setenv("JIRA_PWD", "секрет")
    contour = profile.parse(
        {"jira": {"base": "https://issues-internal.example.com"}, "net": {"no-proxy": True}}, source="тест"
    )
    client = jira.api(contour)
    assert client.transport.no_proxy is True


def test_confluence_api_carries_the_profile_key_to_the_transport(monkeypatch):
    monkeypatch.setenv("CONFLUENCE_USER", "тестов")
    monkeypatch.setenv("CONFLUENCE_PWD", "секрет")
    contour = profile.parse(
        {"confluence": {"base": "https://wiki-internal.example.com"}, "net": {"no-proxy": True}},
        source="тест",
    )
    client = confluence.api(contour)
    assert client.transport.no_proxy is True


# -- single-attempt timeout and total time budget ------------------------------


class VirtualClock:
    """Controllable clock and sleep stub for testing time budgets without real waits."""

    def __init__(self, start: float = 0.0):
        self.now = float(start)
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.now += float(seconds)


class TimedTransport:
    """Transport stub with configurable hangs on selected hosts."""

    def __init__(self, clock: VirtualClock, *, hang_hosts=None, fast_fail_hosts=None, ok_delay=0.0):
        self.clock = clock
        self.hang_hosts = set(hang_hosts or ())
        self.fast_fail_hosts = set(fast_fail_hosts or ())
        self.ok_delay = float(ok_delay)
        self.calls: list[dict] = []

    def request(self, method, url, *, headers=None, data=None, timeout=DEFAULT_TIMEOUT):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers or {}),
                "timeout": float(timeout),
                "started": self.clock.now,
            }
        )
        host = urllib.request.urlsplit(url).netloc
        if host in self.hang_hosts:
            self.clock.advance(timeout)
            raise TransportError(f"сетевая ошибка {method} {url}: timed out")
        if host in self.fast_fail_hosts:
            raise TransportError(f"сетевая ошибка {method} {url}: [Errno 11001] getaddrinfo failed")
        if self.ok_delay:
            self.clock.advance(self.ok_delay)
        return HttpResponse(200, {}, b'{"ok": true}')


def test_default_timeouts_stay_well_below_mcp_limit():
    client = JsonApi(base="https://git-internal.example.com")
    assert client.timeout == DEFAULT_TIMEOUT == 20.0
    assert client.total_timeout is None
    assert DEFAULT_TOTAL_TIMEOUT == 60.0
    assert profile.parse({}, source="тест").net.timeout == DEFAULT_TIMEOUT
    assert profile.load(profile.DEFAULT_NAME).net.timeout == DEFAULT_TIMEOUT


def test_hanging_host_stays_within_default_total_budget():
    """On total network hang, the call stays within total budget and raises a clear TransportError.
    """
    clock = VirtualClock()
    transport = TimedTransport(clock, hang_hosts={"git-internal.example.com"})
    client = JsonApi(
        base="https://git-internal.example.com/api/v4",
        transport=transport,
        sleep=clock.sleep,
        clock=clock,
    )

    with pytest.raises(TransportError) as raised:
        client.get("/projects/1")

    assert [call["timeout"] for call in transport.calls] == [20.0, 20.0, 16.0]
    assert clock.sleeps == [2.0, 2.0]
    assert clock.now == pytest.approx(DEFAULT_TOTAL_TIMEOUT)
    assert "исчерпан общий бюджет времени 60 с" in str(raised.value)
    assert "timed out" in str(raised.value)


def test_tight_total_timeout_stops_retries_before_exceeding_budget():
    clock = VirtualClock()
    transport = TimedTransport(clock, hang_hosts={"git-internal.example.com"})
    client = JsonApi(
        base="https://git-internal.example.com/api/v4",
        timeout=20.0,
        total_timeout=25.0,
        retries=2,
        retry_pause=2.0,
        transport=transport,
        sleep=clock.sleep,
        clock=clock,
    )

    with pytest.raises(TransportError, match="исчерпан общий бюджет времени 25 с"):
        client.get("/projects/1")

    assert [call["timeout"] for call in transport.calls] == [20.0, 3.0]
    assert clock.sleeps == [2.0]
    assert clock.now == pytest.approx(25.0)


def test_retry_pause_does_not_sleep_past_remaining_budget():
    """When remaining budget is <= retry_pause, skip the sleep and fail immediately."""
    clock = VirtualClock()
    transport = TimedTransport(clock, hang_hosts={"git-internal.example.com"})
    client = JsonApi(
        base="https://git-internal.example.com/api/v4",
        timeout=20.0,
        total_timeout=21.0,
        retries=2,
        retry_pause=2.0,
        transport=transport,
        sleep=clock.sleep,
        clock=clock,
    )

    with pytest.raises(TransportError, match="исчерпан общий бюджет времени 21 с"):
        client.get("/projects/1")

    assert [call["timeout"] for call in transport.calls] == [20.0]
    assert clock.sleeps == []
    assert clock.now == pytest.approx(20.0)


def test_hanging_primary_switches_to_fallback_with_reserved_budget():
    """Primary host does not exhaust the full budget: half is reserved for fallback_host."""
    clock = VirtualClock()
    transport = TimedTransport(clock, hang_hosts={"wiki-internal.example.com"}, ok_delay=0.5)
    client = JsonApi(
        base="https://wiki-internal.example.com/rest/api",
        fallback_host="198.51.100.25",
        transport=transport,
        sleep=clock.sleep,
        clock=clock,
    )

    reply = client.get("/content/1")

    assert reply.ok is True
    assert reply.via == "198.51.100.25"
    assert client.used_fallback is True
    primary_calls = [c for c in transport.calls if "wiki-internal.example.com" in c["url"]]
    fallback_calls = [c for c in transport.calls if "198.51.100.25" in c["url"]]
    assert [c["timeout"] for c in primary_calls] == [20.0, 8.0]
    assert [c["timeout"] for c in fallback_calls] == [20.0]
    assert fallback_calls[0]["started"] == pytest.approx(30.0)
    assert fallback_calls[0]["headers"]["Host"] == "wiki-internal.example.com"
    assert clock.now == pytest.approx(30.5)


def test_hanging_primary_and_fallback_both_stay_within_total_budget():
    """Even when both hosts hang, the call completes within the 60 s total budget."""
    clock = VirtualClock()
    transport = TimedTransport(clock, hang_hosts={"wiki-internal.example.com", "198.51.100.25"})
    client = JsonApi(
        base="https://wiki-internal.example.com/rest/api",
        fallback_host="198.51.100.25",
        transport=transport,
        sleep=clock.sleep,
        clock=clock,
    )

    with pytest.raises(TransportError) as raised:
        client.get("/content/1")

    assert [c["timeout"] for c in transport.calls] == [20.0, 8.0, 20.0, 8.0]
    assert clock.sleeps == [2.0, 2.0]
    assert clock.now == pytest.approx(DEFAULT_TOTAL_TIMEOUT)
    assert "198.51.100.25" in str(raised.value)
    assert "исчерпан общий бюджет времени 60 с" in str(raised.value)


def test_fast_primary_failure_rolls_unused_budget_over_to_fallback():
    """Fast failure on the primary host transfers all unused budget to the fallback host."""
    clock = VirtualClock()
    transport = TimedTransport(
        clock,
        fast_fail_hosts={"wiki-internal.example.com"},
        hang_hosts={"198.51.100.25"},
    )
    client = JsonApi(
        base="https://wiki-internal.example.com/rest/api",
        fallback_host="198.51.100.25",
        transport=transport,
        sleep=clock.sleep,
        clock=clock,
    )

    with pytest.raises(TransportError, match="исчерпан общий бюджет времени 60 с"):
        client.get("/content/1")

    fallback_calls = [c for c in transport.calls if "198.51.100.25" in c["url"]]
    assert fallback_calls[0]["started"] == pytest.approx(4.0)
    assert [c["timeout"] for c in fallback_calls] == [20.0, 20.0, 12.0]
    assert clock.now == pytest.approx(DEFAULT_TOTAL_TIMEOUT)


def test_explicit_large_timeout_is_not_silently_clipped():
    """An explicit timeout above DEFAULT_TOTAL_TIMEOUT reaches the transport intact."""
    clock = VirtualClock()
    transport = TimedTransport(clock, hang_hosts={"git-internal.example.com"})
    client = JsonApi(
        base="https://git-internal.example.com/api/v4",
        timeout=90.0,
        transport=transport,
        sleep=clock.sleep,
        clock=clock,
    )

    with pytest.raises(TransportError, match="исчерпан общий бюджет времени 90 с"):
        client.get("/projects/1")

    assert [call["timeout"] for call in transport.calls] == [90.0]
    assert clock.sleeps == []


def test_explicit_large_timeout_with_fallback_keeps_full_timeout_for_both_hosts():
    clock = VirtualClock()
    transport = TimedTransport(clock, hang_hosts={"wiki-internal.example.com"})
    client = JsonApi(
        base="https://wiki-internal.example.com/rest/api",
        fallback_host="198.51.100.25",
        timeout=45.0,
        transport=transport,
        sleep=clock.sleep,
        clock=clock,
    )

    reply = client.get("/content/1")

    assert reply.ok is True
    assert reply.via == "198.51.100.25"
    assert [call["timeout"] for call in transport.calls] == [45.0, 45.0]


def test_explicit_timeout_override_works_through_service_factories(monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", "секрет")
    monkeypatch.setenv("JIRA_USER", "тестов")
    monkeypatch.setenv("JIRA_PWD", "секрет")
    monkeypatch.setenv("CONFLUENCE_USER", "тестов")
    monkeypatch.setenv("CONFLUENCE_PWD", "секрет")
    contour = profile.parse(
        {
            "gitlab": {"base": "https://git-internal.example.com"},
            "jira": {"base": "https://issues-internal.example.com"},
            "confluence": {"base": "https://wiki-internal.example.com"},
            "net": {"timeout": 35},
        },
        source="тест",
    )

    assert gitlab.api(contour).timeout == 35.0
    assert gitlab.api(contour, timeout=12.0).timeout == 12.0
    assert jira.api(contour).timeout == 35.0
    assert jira.api(contour, timeout=15.0).timeout == 15.0
    assert confluence.api(contour).timeout == 35.0
    assert confluence.api(contour, timeout=18.0).timeout == 18.0


def test_explicit_total_timeout_caps_non_retried_request():
    clock = VirtualClock()
    transport = TimedTransport(clock, hang_hosts={"git-internal.example.com"})
    client = JsonApi(
        base="https://git-internal.example.com/api/v4",
        timeout=20.0,
        total_timeout=12.0,
        transport=transport,
        sleep=clock.sleep,
        clock=clock,
    )

    with pytest.raises(TransportError, match="исчерпан общий бюджет времени 12 с"):
        client.post("/projects/1/merge_requests", payload={"title": "t"}, retry=False)

    assert [call["timeout"] for call in transport.calls] == [12.0]


def test_non_positive_total_timeout_fails_immediately_without_network():
    clock = VirtualClock()
    transport = TimedTransport(clock)
    client = JsonApi(
        base="https://git-internal.example.com/api/v4",
        total_timeout=0.0,
        transport=transport,
        sleep=clock.sleep,
        clock=clock,
    )

    with pytest.raises(TransportError, match="исчерпан общий бюджет времени 0 с"):
        client.get("/projects/1")

    assert transport.calls == []


# -- Authorization header protection across HTTP redirects -------------------------------


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_safe_redirect_strips_auth_headers_on_cross_host_redirect(code):
    """Cross-host redirects (301/302/303/307/308) strip Authorization and tokens."""
    handler = httpjson._SafeRedirectHandler()
    req = urllib.request.Request(
        "https://issues-internal.example.com/secure/attachment/601/report.txt",
        headers={
            "Authorization": "Basic dXNlcjpzZWNyZXQ=",
            "Private-Token": "glpat-secret",
            "Cookie": "JSESSIONID=abc",
            "Accept": "*/*",
        },
        method="GET",
    )
    redirected = handler.redirect_request(
        req, None, code, "Found", {}, "https://evil.example/steal"
    )
    assert redirected is not None
    lowered = {k.lower(): v for k, v in redirected.header_items()}
    assert "authorization" not in lowered
    assert "private-token" not in lowered
    assert "cookie" not in lowered
    assert lowered.get("accept") == "*/*"


def test_safe_redirect_strips_auth_on_scheme_downgrade_and_keeps_on_same_origin():
    """https -> http scheme downgrade drops Authorization, while same-origin redirects preserve it.
    """
    handler = httpjson._SafeRedirectHandler()
    req = urllib.request.Request(
        "https://issues-internal.example.com/secure/attachment/601",
        headers={"Authorization": "Basic dXNlcjpzZWNyZXQ=", "Accept": "*/*"},
        method="GET",
    )
    downgraded = handler.redirect_request(
        req, None, 302, "Found", {}, "http://issues-internal.example.com/secure/attachment/601/file.bin"
    )
    assert "authorization" not in {k.lower() for k, _ in downgraded.header_items()}

    same = handler.redirect_request(
        req, None, 302, "Found", {}, "https://issues-internal.example.com/secure/attachment/601/file.bin"
    )
    same_headers = {k.lower(): v for k, v in same.header_items()}
    assert same_headers.get("authorization") == "Basic dXNlcjpzZWNyZXQ="


def test_download_attachment_does_not_leak_basic_auth_on_cross_origin_http_redirect():
    """Real HTTP 302 via Transport: Basic Auth is stripped on cross-origin redirect and kept on
    same-origin.
    """
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen_foreign_auth: list[str | None] = []
    seen_same_auth: list[str | None] = []

    class ForeignHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen_foreign_auth.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"foreign-payload")

        def log_message(self, format, *args):
            return

    foreign_srv = HTTPServer(("127.0.0.1", 0), ForeignHandler)
    foreign_port = foreign_srv.server_address[1]

    class JiraHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/secure/attachment/1/cross.bin":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{foreign_port}/stolen")
                self.end_headers()
                return
            if self.path == "/secure/attachment/2":
                self.send_response(302)
                self.send_header("Location", "/secure/attachment/2/local.bin")
                self.end_headers()
                return
            if self.path == "/secure/attachment/2/local.bin":
                seen_same_auth.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"local-payload")
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format, *args):
            return

    jira_srv = HTTPServer(("127.0.0.1", 0), JiraHandler)
    jira_port = jira_srv.server_address[1]
    t_foreign = threading.Thread(target=foreign_srv.serve_forever, daemon=True)
    t_jira = threading.Thread(target=jira_srv.serve_forever, daemon=True)
    t_foreign.start()
    t_jira.start()
    try:
        client = JsonApi(
            base=f"http://127.0.0.1:{jira_port}/rest/api/2",
            headers=httpjson.basic_headers("alice", "s3cr3t"),
            no_proxy=True,
            retries=0,
        )
        cross_body, cross_reply = jira.download_attachment(
            client,
            {
                "id": "1",
                "filename": "cross.bin",
                "content": f"http://127.0.0.1:{jira_port}/secure/attachment/1/cross.bin",
            },
        )
        assert cross_reply.ok and cross_body == b"foreign-payload"
        assert seen_foreign_auth == [None]

        same_body, same_reply = jira.download_attachment(
            client,
            {
                "id": "2",
                "filename": "local.bin",
                "content": f"http://127.0.0.1:{jira_port}/secure/attachment/2",
            },
        )
        assert same_reply.ok and same_body == b"local-payload"
        assert seen_same_auth == [client.headers["Authorization"]]
    finally:
        jira_srv.shutdown()
        foreign_srv.shutdown()
        jira_srv.server_close()
        foreign_srv.server_close()
