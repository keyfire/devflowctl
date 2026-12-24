"""Offline tests for `devflowctl self-update`: wheel unpacking, rollback, holders, and PyPI."""

from __future__ import annotations

import io
import json
import os
import subprocess
import urllib.error
import zipfile
from http.client import IncompleteRead

import pytest

import devflowctl
from devflowctl import cli, i18n, selfupdate
from devflowctl.errors import DevflowError


def _fake_wheel(version: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("devflowctl/__init__.py", f'__version__ = "{version}"\n')
        archive.writestr(f"devflowctl-{version}.dist-info/METADATA", f"Version: {version}\n")
    return buf.getvalue()


class _FakeResp:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _IncompleteResp(_FakeResp):
    def read(self):
        raise IncompleteRead(b"", 1)


def _install(monkeypatch, tmp_path, payload=None):
    site = tmp_path / "site-packages"
    (site / "devflowctl").mkdir(parents=True)
    (site / "devflowctl" / "__init__.py").write_text(
        '__version__ = "0.0.1"\n', encoding="utf-8", newline="\n"
    )
    (site / "devflowctl-0.0.1.dist-info").mkdir()
    monkeypatch.setattr(selfupdate, "_site_packages", lambda: site)
    monkeypatch.setattr(
        selfupdate,
        "_wheel_url",
        lambda version, log=None: ("https://files.test/devflowctl-9.9.9-py3-none-any.whl", "9.9.9"),
    )
    monkeypatch.setattr(
        selfupdate.urllib.request,
        "urlopen",
        lambda url, timeout=0: _FakeResp(_fake_wheel("9.9.9") if payload is None else payload),
    )
    return site


def test_self_update_extracts_wheel_and_preserves_plugins(monkeypatch, tmp_path):
    """Unpacking replaces only devflowctl and keeps sibling plugins and dependencies intact."""
    site = _install(monkeypatch, tmp_path)
    (site / "acme_plugin").mkdir()
    (site / "acme_plugin" / "__init__.py").write_text("PLUGIN = True\n", encoding="utf-8", newline="\n")
    (site / "acme_plugin-1.2.0.dist-info").mkdir()
    (site / "acme_plugin-1.2.0.dist-info" / "METADATA").write_text(
        "Name: acme-plugin\nVersion: 1.2.0\n", encoding="utf-8", newline="\n"
    )

    old, new = selfupdate.self_update(log=lambda *args: None)

    assert old == devflowctl.__version__ and new == "9.9.9"
    assert '__version__ = "9.9.9"' in (site / "devflowctl" / "__init__.py").read_text(encoding="utf-8")
    assert not (site / "devflowctl-0.0.1.dist-info").exists()
    assert (site / "devflowctl-9.9.9.dist-info").exists()
    assert not list(site.glob("*" + selfupdate._BACKUP_SUFFIX))
    assert (site / "acme_plugin" / "__init__.py").read_text(encoding="utf-8") == "PLUGIN = True\n"
    assert (site / "acme_plugin-1.2.0.dist-info" / "METADATA").is_file()


def test_self_update_noop_when_current(monkeypatch):
    monkeypatch.setattr(
        selfupdate,
        "_wheel_url",
        lambda version, log=None: ("https://files.test/x.whl", devflowctl.__version__),
    )

    def boom(*args, **kwargs):
        raise AssertionError("must not download when already current")

    monkeypatch.setattr(selfupdate.urllib.request, "urlopen", boom)
    old, new = selfupdate.self_update(log=lambda *args: None)
    assert old == new == devflowctl.__version__


@pytest.mark.parametrize(
    "site_rel",
    [
        ("venv", "Lib", "site-packages"),
        ("venv", "lib", "python3.12", "site-packages"),
    ],
)
def test_updates_pipx_metadata_and_keeps_injected_packages(monkeypatch, tmp_path, site_rel):
    """pipx_metadata.json updates main package_version while preserving injected_packages."""
    site = tmp_path.joinpath(*site_rel)
    (site / "devflowctl").mkdir(parents=True)
    (site / "devflowctl" / "__init__.py").write_text(
        '__version__ = "0.0.1"\n', encoding="utf-8", newline="\n"
    )
    meta = tmp_path / "venv" / "pipx_metadata.json"
    meta.write_text(
        json.dumps(
            {
                "main_package": {"package": "devflowctl", "package_version": "0.0.1"},
                "injected_packages": {"acme-plugin": {"package": "acme-plugin", "package_version": "1.2.0"}},
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setattr(selfupdate, "_site_packages", lambda: site)
    monkeypatch.setattr(
        selfupdate,
        "_wheel_url",
        lambda version, log=None: ("https://files.test/x.whl", "9.9.9"),
    )
    monkeypatch.setattr(
        selfupdate.urllib.request,
        "urlopen",
        lambda url, timeout=0: _FakeResp(_fake_wheel("9.9.9")),
    )

    selfupdate.self_update(log=lambda *args: None)

    updated = json.loads(meta.read_text(encoding="utf-8"))
    assert updated["main_package"]["package_version"] == "9.9.9"
    assert updated["injected_packages"]["acme-plugin"]["package_version"] == "1.2.0"


def test_cli_self_update_and_json_flag(monkeypatch, capsys):
    monkeypatch.setattr(
        selfupdate,
        "self_update",
        lambda version=None, log=print, stop="": ("0.10.0", "0.11.0"),
    )
    rc = cli.main(["self-update", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {
        "ok": True,
        "updated": True,
        "from": "0.10.0",
        "to": "0.11.0",
    }


@pytest.mark.parametrize("flag", ["--check", "--dry-run"])
def test_cli_self_update_check_and_dry_run_touch_nothing(monkeypatch, capsys, tmp_path, flag):
    """--check and --dry-run inspect PyPI and holders without downloading or modifying files."""
    site = tmp_path / "site-packages"
    (site / "devflowctl").mkdir(parents=True)
    monkeypatch.setattr(selfupdate, "_site_packages", lambda: site)
    monkeypatch.setattr(selfupdate, "__version__", "0.10.0")
    monkeypatch.setattr(
        selfupdate,
        "_wheel_url",
        lambda version, log=None: ("https://files.test/devflowctl-0.11.0-py3-none-any.whl", "0.11.0"),
    )
    monkeypatch.setattr(
        selfupdate,
        "holders",
        lambda: [{"pid": 5150, "ppid": 1, "name": "devflowctl.exe", "kind": selfupdate.SERVER, "command_line": "devflowctl mcp"}],
    )

    def no_download(*args, **kwargs):
        raise AssertionError("check mode must not download or stop anything")

    monkeypatch.setattr(selfupdate.urllib.request, "urlopen", no_download)
    monkeypatch.setattr(selfupdate, "_end", no_download)

    rc = cli.main(["self-update", flag, "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["mode"] == "check"
    assert payload["updated"] is False
    assert payload["update-available"] is True
    assert payload["current"] == "0.10.0"
    assert payload["target"] == "0.11.0"
    assert payload["holders"][0]["pid"] == 5150


@pytest.mark.parametrize(
    ("argv", "stop", "version"),
    [
        ([], "", None),
        (["--stop-holders"], selfupdate.STOP_SERVERS, None),
        (["--stop-holders=servers"], selfupdate.STOP_SERVERS, None),
        (["--stop-holders=all"], selfupdate.STOP_ALL, None),
        (["--stop-holders", "all"], selfupdate.STOP_ALL, None),
        (["--stop-holders", "--version", "9.9.9"], selfupdate.STOP_SERVERS, "9.9.9"),
        (["--version", "0.11.0"], "", "0.11.0"),
    ],
)
def test_cli_stop_holders_and_version_parsing(monkeypatch, capsys, argv, stop, version):
    asked = {}

    def fake_update(version=None, log=print, stop=""):
        asked["stop"] = stop
        asked["version"] = version
        return "0.10.0", "0.10.0"

    monkeypatch.setattr(selfupdate, "self_update", fake_update)
    assert cli.main(["self-update", *argv]) == 0
    assert asked == {"stop": stop, "version": version}
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_unknown_stop_mode_is_refused_and_root_version_still_works(capsys):
    with pytest.raises(SystemExit) as refusal:
        cli.main(["self-update", "--stop-holders=everything"])
    assert refusal.value.code == 2
    assert "everything" in capsys.readouterr().err

    with pytest.raises(SystemExit) as root_ver:
        cli.main(["--version"])
    assert root_ver.value.code == 0
    assert f"devflowctl {devflowctl.__version__}" in capsys.readouterr().out


def test_self_update_help_localizes_in_english(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--lang", "en", "self-update", "--help"])
    assert exit_info.value.code == 0
    text = capsys.readouterr().out
    assert "safely update devflowctl" in text.lower()
    assert "install a specific version" in text.lower()
    assert "stop servers holding the installation" in text.lower()
    assert "only check whether a newer version is available" in text.lower()
    assert "alias of --check" in text.lower()


def test_check_update_reports_already_current_and_newer_installed(monkeypatch, tmp_path):
    site = tmp_path / "site-packages"
    (site / "devflowctl").mkdir(parents=True)
    monkeypatch.setattr(selfupdate, "_site_packages", lambda: site)
    monkeypatch.setattr(selfupdate, "holders", lambda: [])

    monkeypatch.setattr(selfupdate, "__version__", "0.11.0")
    monkeypatch.setattr(
        selfupdate,
        "_wheel_url",
        lambda version, log=None: ("https://files.test/devflowctl-0.11.0-py3-none-any.whl", "0.11.0"),
    )
    same = selfupdate.check_update(log=lambda *args: None)
    assert same["ok"] is True and same["update-available"] is False and same["current"] == same["target"] == "0.11.0"

    monkeypatch.setattr(selfupdate, "__version__", "0.12.0")
    newer = selfupdate.check_update(log=lambda *args: None)
    assert newer["ok"] is True and newer["update-available"] is False and newer["current"] == "0.12.0" and newer["target"] == "0.11.0"


def test_busy_installation_refused_before_removing_anything(monkeypatch, tmp_path):
    site = _install(monkeypatch, tmp_path)
    original = selfupdate.Path.rename

    def refuse(self, target):
        if self.name == "devflowctl":
            raise OSError(13, "File locked by another process")
        return original(self, target)

    monkeypatch.setattr(selfupdate.Path, "rename", refuse)
    monkeypatch.setattr(
        selfupdate,
        "holders",
        lambda: [
            {
                "pid": 4242,
                "ppid": 1,
                "name": "devflowctl.exe",
                "kind": selfupdate.SERVER,
                "command_line": "devflowctl mcp",
            }
        ],
    )

    with pytest.raises(DevflowError) as error:
        selfupdate.self_update(log=lambda *args: None)

    message = str(error.value)
    assert "pid 4242 – devflowctl mcp" in message and "--stop-holders" in message
    assert '__version__ = "0.0.1"' in (site / "devflowctl" / "__init__.py").read_text(encoding="utf-8")


def test_broken_archive_and_failed_import_roll_back(monkeypatch, tmp_path):
    site = _install(monkeypatch, tmp_path, payload=b"not a zip")
    with pytest.raises(DevflowError, match="возвращена на место"):
        selfupdate.self_update(log=lambda *args: None)
    assert '__version__ = "0.0.1"' in (site / "devflowctl" / "__init__.py").read_text(encoding="utf-8")
    assert not list(site.glob("*" + selfupdate._BACKUP_SUFFIX))

    site2 = _install(monkeypatch, tmp_path / "case2")
    monkeypatch.setattr(selfupdate, "verify_install", lambda _site: "")
    with pytest.raises(DevflowError, match="не импортируется"):
        selfupdate.self_update(log=lambda *args: None)
    assert '__version__ = "0.0.1"' in (site2 / "devflowctl" / "__init__.py").read_text(encoding="utf-8")
    assert not list(site2.glob("*" + selfupdate._BACKUP_SUFFIX))


SERVER, COMMAND = selfupdate.SERVER, selfupdate.COMMAND


@pytest.mark.parametrize(
    ("name", "line", "kind"),
    [
        ("devflowctl.exe", "devflowctl mcp", SERVER),
        ("python.exe", r'"C:\venv\Scripts\python.exe" "C:\bin\devflowctl.exe" mcp', SERVER),
        ("devflowctl.exe", "devflowctl --lang en mcp", SERVER),
        ("devflowctl.exe", "devflowctl --lang=en mcp", SERVER),
        ("python3", "/usr/bin/python3 -m devflowctl mcp", SERVER),
        ("python3", "/usr/bin/python3 -m devflowctl.mcp_server", SERVER),
        ("python3.12", "/opt/py/bin/python3.12 -X utf8 -m devflowctl --quiet mcp", SERVER),
        ("devflowctl", "/usr/bin/python3 /home/u/.local/bin/devflowctl mcp", SERVER),
        ("python.exe", r"C:\Program Files\Python\python.exe -m devflowctl mcp", SERVER),
        ("devflowctl.exe", r'"C:\bin\devflowctl.exe" task-close --issue WEB-42', COMMAND),
        ("devflowctl.exe", "devflowctl --report mcp issue-get WEB-42", COMMAND),
        ("python3", "/usr/bin/python3 -m devflowctl doctor", COMMAND),
        ("python.exe", "python.exe -Pm devflowctl self-update", COMMAND),
        ("devflowctl.exe", "", COMMAND),
        ("claude.exe", "claude.exe --mcp-server devflowctl mcp", ""),
        ("python.exe", "python.exe -m http.server", ""),
        ("python.exe", 'python.exe -c "import devflowctl" mcp', ""),
        ("python.exe", r"python.exe tools\watch.py --tool C:\bin\devflowctl.exe mcp", ""),
        ("Code.exe", r"Code.exe --folder-uri file:///c:/work/devflowctl", ""),
    ],
)
def test_holder_classification(name, line, kind):
    assert selfupdate.holder_kind(name, line) == kind
    assert selfupdate.is_holder(name, line) is bool(kind)


def test_holders_exclude_own_process_tree_and_survive_parent_cycle(monkeypatch):
    own = os.getpid()
    monkeypatch.setattr(
        selfupdate,
        "_process_listing",
        lambda: [
            (70, 1, "explorer.exe", "explorer.exe"),
            (77, 70, "devflowctl.exe", "devflowctl self-update"),
            (own, 77, "python.exe", "python -m devflowctl self-update"),
            (88, own, "devflowctl.exe", "devflowctl helper"),
            (11, 1, "devflowctl.exe", "devflowctl mcp"),
        ],
    )
    assert {item["pid"] for item in selfupdate.holders()} == {11}
    cycle_rows = [
        (own, 50, "python.exe", "python -m devflowctl self-update"),
        (50, 51, "devflowctl.exe", "devflowctl self-update"),
        (51, 50, "cmd.exe", "cmd"),
    ]
    assert selfupdate._family_pids(cycle_rows) == {own, 50, 51}


def _listing(monkeypatch):
    monkeypatch.setattr(
        selfupdate,
        "_process_listing",
        lambda: [
            (10, 1, "agent.exe", "agent.exe"),
            (11, 10, "devflowctl.exe", "devflowctl mcp"),
            (12, 11, "python.exe", r'"C:\venv\Scripts\python.exe" "C:\bin\devflowctl.exe" mcp'),
            (20, 1, "pwsh.exe", "pwsh.exe"),
            (21, 20, "devflowctl.exe", r'"C:\bin\devflowctl.exe" task-close --issue WEB-42'),
            (22, 21, "python.exe", r'"C:\venv\Scripts\python.exe" "C:\bin\devflowctl.exe" task-close'),
        ],
    )


def test_stop_holders_servers_vs_all_and_english_messages(monkeypatch, tmp_path):
    site = _install(monkeypatch, tmp_path)
    _listing(monkeypatch)
    ended: list[int] = []
    monkeypatch.setattr(selfupdate, "_end", lambda pid: ended.append(pid) or "")
    said: list[str] = []

    selfupdate.self_update(log=said.append, stop=selfupdate.STOP_SERVERS)
    assert sorted(ended) == [11, 12]
    assert "остановлен сервер: pid 11 – devflowctl mcp" in "\n".join(said)
    assert "не трогаю идущую команду: pid 21" in "\n".join(said)

    ended.clear()
    said.clear()
    _install(monkeypatch, tmp_path / "all")
    selfupdate.self_update(log=said.append, stop=selfupdate.STOP_ALL)
    assert sorted(ended) == [11, 12, 21, 22]
    assert "остановлена команда: pid 21" in "\n".join(said)

    # English i18n check
    ended.clear()
    said.clear()
    _install(monkeypatch, tmp_path / "en")
    i18n.set_lang("en")
    try:
        selfupdate.self_update(log=said.append, stop=selfupdate.STOP_SERVERS)
        msg = selfupdate._holders_message(selfupdate.holders())
    finally:
        i18n.set_lang(None)
    text = "\n".join(line for line in said if "pid" in line) + "\n" + msg
    assert "stopped the server: pid 11" in text
    assert "leaving a running command alone: pid 21" in text
    assert "Servers holding the installation" in text
    assert not any("а" <= char <= "я" for char in text.lower())
    assert (site / "devflowctl" / "__init__.py").is_file()


def _wheel_entry(version: str) -> dict:
    name = f"devflowctl-{version}-py3-none-any.whl"
    return {"filename": name, "url": f"https://files.test/{name}"}


def _simple_index(*versions: str, yanked: tuple[str, ...] = ()) -> dict:
    files = []
    for version in versions:
        files.append({**_wheel_entry(version), "yanked": version in yanked})
        files.append({"filename": f"devflowctl-{version}.tar.gz", "url": f"https://files.test/devflowctl-{version}.tar.gz"})
    return {"meta": {"api-version": "1.1"}, "files": files}


def _version_page(version: str, *, yanked: bool = False) -> dict:
    return {"info": {"version": version, "yanked": yanked}, "urls": [_wheel_entry(version)]}


def test_pypi_simple_index_summary_next_pages_and_fallbacks(monkeypatch):
    def serve(table: dict) -> list[str]:
        asked: list[str] = []

        def fake_open(target, timeout=0):
            url = getattr(target, "full_url", target)
            asked.append(url)
            if url == selfupdate.PYPI_SIMPLE:
                assert getattr(target, "headers", {}).get("Accept") == selfupdate.SIMPLE_ACCEPT
            if url not in table:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            ans = table[url]
            if isinstance(ans, BaseException):
                raise ans
            if isinstance(ans, _FakeResp):
                return ans
            raw = ans if isinstance(ans, bytes) else json.dumps(ans).encode("utf-8")
            return _FakeResp(raw)

        monkeypatch.setattr(selfupdate.urllib.request, "urlopen", fake_open)
        return asked

    # 1. Both listings lag behind a newly published version page.
    v11_url = selfupdate.PYPI_VERSION.format(version="0.11.0")
    serve({
        selfupdate.PYPI_SIMPLE: _simple_index("0.9.0", "0.10.0"),
        selfupdate.PYPI_LATEST: _version_page("0.10.0"),
        v11_url: _version_page("0.11.0"),
    })
    lines: list[str] = []
    url, ver = selfupdate._wheel_url(None, log=lines.append)
    assert ver == "0.11.0" and url.endswith("devflowctl-0.11.0-py3-none-any.whl")
    assert lines and "0.11.0" in lines[0]

    # 2. Yanked and pre-release files never win latest.
    serve({
        selfupdate.PYPI_SIMPLE: _simple_index("0.9.0", "0.10.0", "0.11.0rc1", yanked=("0.10.0",)),
        selfupdate.PYPI_LATEST: _version_page("0.9.0"),
    })
    assert selfupdate._wheel_url(None)[1] == "0.9.0"

    # 3. Incomplete simple index falls back to JSON summary.
    serve({
        selfupdate.PYPI_SIMPLE: _IncompleteResp(b""),
        selfupdate.PYPI_LATEST: _version_page("0.10.0"),
    })
    assert selfupdate._wheel_url(None)[1] == "0.10.0"

    # 4. Explicit version missing from lagging simple index falls back to version page; 404 raises.
    asked = serve({
        selfupdate.PYPI_SIMPLE: _simple_index("0.10.0"),
        v11_url: _version_page("0.11.0"),
    })
    assert selfupdate._wheel_url("0.11.0")[1] == "0.11.0"
    assert asked == [selfupdate.PYPI_SIMPLE, v11_url]
    with pytest.raises(DevflowError, match="версия не найдена"):
        selfupdate._wheel_url("9.9.9")

    # 5. Newer installed version is never downgraded when listings lag.
    monkeypatch.setattr(selfupdate, "__version__", "0.12.0")
    serve({
        selfupdate.PYPI_SIMPLE: _simple_index("0.11.0"),
        selfupdate.PYPI_LATEST: _version_page("0.11.0"),
    })
    assert selfupdate.self_update(log=lambda *args: None) == ("0.12.0", "0.12.0")
