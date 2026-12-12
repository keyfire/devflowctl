"""devflowctl extension points: profiles and commands provided by external packages.

Two entry-point groups are discovered at runtime when DEVFLOWCTL_NO_PLUGINS is not set:

- "devflowctl.profiles" - named TOML profiles shipped by internal or team packages.
  An entry point may refer to a ProfileEntry, a Path/str to a .toml file, an iterable
  of those, or a zero-argument callable returning any of them. Marking a ProfileEntry
  with default=True makes it the fallback profile when no local devflowctl.toml or
  explicit --profile / DEVFLOWCTL_PROFILE is given.
- "devflowctl.commands" - extra commands (Spec objects from devflowctl.commands), an
  iterable of them, or a zero-argument callable returning either. Each Spec becomes a
  CLI subcommand and, unless cli_only=True, an MCP tool on `devflowctl mcp`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path

from .errors import DevflowError

PROFILES_GROUP = "devflowctl.profiles"
COMMANDS_GROUP = "devflowctl.commands"
ENV_DISABLE = "DEVFLOWCTL_NO_PLUGINS"

SURFACE_CLI = "cli"
SURFACE_MCP = "mcp"

_FALSY = {"", "0", "false", "no"}


class PluginError(DevflowError):
    """Raised when a plugin entry point returns an invalid declaration."""


@dataclass(frozen=True)
class ProfileEntry:
    """A named TOML profile registered by a plugin package."""

    name: str
    path: Path
    default: bool = False
    source: str = ""


@dataclass(frozen=True)
class PluginCommand:
    """A command Spec loaded from a plugin entry point together with its origin."""

    spec: object
    source: str


@dataclass(frozen=True)
class PluginFailure:
    """A plugin entry point that failed to load or validate."""

    source: str
    error: Exception


def disabled(environ=None) -> bool:
    """Whether plugin discovery is turned off via DEVFLOWCTL_NO_PLUGINS."""
    env = os.environ if environ is None else environ
    return env.get(ENV_DISABLE, "").strip().lower() not in _FALSY


def _points(group: str, environ=None) -> list[EntryPoint]:
    if disabled(environ):
        return []
    return sorted(entry_points(group=group), key=lambda ep: ep.name)


def _source_label(ep: EntryPoint) -> str:
    dist = getattr(ep, "dist", None)
    pkg = getattr(dist, "name", "") if dist is not None else ""
    return f"{pkg}:{ep.name}" if pkg else f"{ep.name} ({ep.value})"


def _coerce_profiles(raw, source: str, ep_name: str) -> list[ProfileEntry]:
    if callable(raw):
        raw = raw()
    if isinstance(raw, (ProfileEntry, Path, str, dict)):
        items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise PluginError(
            f"plugin {source}: expected ProfileEntry, path or list, got {type(raw).__name__}"
        )
    entries: list[ProfileEntry] = []
    for item in items:
        if isinstance(item, ProfileEntry):
            target = Path(item.path)
            name = item.name.strip() or target.stem or ep_name
            entries.append(
                ProfileEntry(name=name, path=target, default=bool(item.default), source=source)
            )
        elif isinstance(item, (Path, str)):
            target = Path(item)
            name = target.stem or ep_name
            entries.append(ProfileEntry(name=name, path=target, default=False, source=source))
        elif isinstance(item, dict):
            raw_path = item.get("path")
            if not raw_path:
                raise PluginError(f"plugin {source}: profile dict is missing 'path'")
            target = Path(raw_path)
            name = str(item.get("name") or target.stem or ep_name).strip()
            entries.append(
                ProfileEntry(
                    name=name,
                    path=target,
                    default=bool(item.get("default", False)),
                    source=source,
                )
            )
        else:
            raise PluginError(
                f"plugin {source}: unsupported profile entry {type(item).__name__}"
            )
    for entry in entries:
        if not entry.path.is_file():
            raise PluginError(f"plugin {source}: profile file not found: {entry.path}")
    return entries


def discover_profiles(environ=None) -> tuple[list[ProfileEntry], list[PluginFailure]]:
    """Discover all plugin-registered TOML profiles."""
    found: list[ProfileEntry] = []
    failures: list[PluginFailure] = []
    seen: set[str] = set()
    for ep in _points(PROFILES_GROUP, environ=environ):
        source = _source_label(ep)
        try:
            loaded = ep.load()
            entries = _coerce_profiles(loaded, source, ep.name)
        except Exception as error:  # noqa: BLE001 - isolate broken plugin
            failures.append(PluginFailure(source=source, error=error))
            continue
        for entry in entries:
            if entry.name in seen:
                failures.append(
                    PluginFailure(
                        source=source,
                        error=PluginError(f"duplicate plugin profile name '{entry.name}'"),
                    )
                )
                continue
            seen.add(entry.name)
            found.append(entry)
    return found, failures


def default_profile(environ=None) -> ProfileEntry | None:
    """Return the first plugin profile marked default=True, or None."""
    entries, _ = discover_profiles(environ=environ)
    for entry in entries:
        if entry.default:
            return entry
    return None


def discover_commands(environ=None) -> tuple[list[PluginCommand], list[PluginFailure]]:
    """Discover all plugin-registered command Specs."""
    found: list[PluginCommand] = []
    failures: list[PluginFailure] = []
    for ep in _points(COMMANDS_GROUP, environ=environ):
        source = _source_label(ep)
        try:
            loaded = ep.load()
            raw = loaded() if callable(loaded) else loaded
            items = list(raw) if isinstance(raw, (list, tuple)) else [raw]
            for item in items:
                name = getattr(item, "name", "")
                handler = getattr(item, "handler", None)
                arguments = getattr(item, "arguments", None)
                if not isinstance(name, str) or not name.strip() or not callable(handler) or arguments is None:
                    raise PluginError(
                        f"plugin {source}: command must be a Spec with name, handler and arguments"
                    )
                found.append(PluginCommand(spec=item, source=source))
        except Exception as error:  # noqa: BLE001 - isolate broken plugin
            failures.append(PluginFailure(source=source, error=error))
    return found, failures


__all__ = [
    "COMMANDS_GROUP",
    "ENV_DISABLE",
    "PROFILES_GROUP",
    "PluginCommand",
    "PluginError",
    "PluginFailure",
    "ProfileEntry",
    "SURFACE_CLI",
    "SURFACE_MCP",
    "default_profile",
    "disabled",
    "discover_commands",
    "discover_profiles",
]
