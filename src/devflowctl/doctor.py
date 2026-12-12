"""Diagnose local CLI and MCP configuration sources without exposing credentials."""

from __future__ import annotations

import re
import sys
from pathlib import Path

from . import __version__, confluence, profile as profiles
from .errors import ConfigError
from .httpjson import environ

NEXT = (
    "Сравните doctor в CLI и MCP: process.python, process.cwd, profile.path и selected у реквизитов.",
    "Укажите один абсолютный путь profile на обеих поверхностях либо один DEVFLOWCTL_PROFILE.",
    "Реквизиты devflowctl берутся только из окружения процесса; файлы .env "
    "автоматически для Jira, GitLab и Confluence не загружаются.",
    "Запустите CLI и хост сервера MCP из окружения с одинаковыми именами переменных профиля; "
    "для MCP передайте их при запуске процесса сервера через настройки его хоста.",
    "После изменения окружения перезапустите сервер MCP; если окружение наследуется от хоста, "
    "перезапустите и хост. Затем повторите doctor на обеих поверхностях.",
)


def _env_names(names, explicit_name=""):
    """Validate names before reading the environment or serializing; invalid values are never
    echoed.
    """
    if explicit_name is not None and not isinstance(explicit_name, str):
        raise ConfigError("Неверное имя переменной окружения")
    candidates = [explicit_name.strip()] if (explicit_name or "").strip() else list(names)
    if any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
           for name in candidates):
        raise ConfigError("Неверное имя переменной окружения")
    return candidates


def _variables(
    names, env, *, explicit_name="", explicit_value="", argument="", login=False, fallback=False,
):
    """Report only validated names and presence; the first non-empty candidate matches client
    resolution.
    """
    candidates = _env_names(names, explicit_name)
    selected = next((name for name in candidates if env.get(name)), None)
    available = selected is not None
    if login and selected is not None:
        available = bool(env[selected].strip())
    source = "environment" if available else "missing"
    if fallback and not available:
        source, available, selected = "profile", True, None
    if (explicit_value or "").strip():
        source, available, selected = "argument " + argument, True, None
    return {
        "variables": [
            {"name": name, "present": name in env, "nonempty": bool(env.get(name))}
            for name in candidates
        ],
        "selected": selected,
        "source": source,
        "available": available,
    }


def diagnose(
    *, surface="unknown", profile="", repo=".", token_env="", password_env="", user="",
    gitlab_base="", jira_base="", base="", fallback_host="", verify_tls=None,
):
    """Never include HTTP clients, profile contents, or environment values in the output."""
    env = environ()
    report = {
        "ok": True,
        "process": {
            "surface": surface,
            "python": sys.executable,
            "cwd": str(Path.cwd()),
            "version": __version__,
        },
        "environment": {
            "source": "process environment",
            "env-file-loaded": False,
            "profile-variable": {
                "name": profiles.ENV_PROFILE,
                "present": bool(env.get(profiles.ENV_PROFILE) or env.get(profiles.LEGACY_ENV_PROFILE)),
            },
        },
        "next": list(NEXT),
    }
    try:
        # Avoid `commands._profile` so an arbitrary key from a corrupt profile cannot leak into
        # warnings; diagnostics only need a boolean flag indicating warnings exist.
        contour = profiles.load(profile or "", start=repo or ".", environ=env)
    except (ConfigError, UnicodeError):
        report.update(ok=False, error="Профиль не прочитан. Проверьте путь и формат TOML локально.")
        return report
    try:
        _env_names((), token_env)
        _env_names((), password_env)
        for name in ("gitlab", "jira", "confluence"):
            section = getattr(contour, name)
            for key in ("base_env", "token_env", "user_env", "password_env", "fallback_env"):
                if hasattr(section, key):
                    _env_names(getattr(section, key))
    except ConfigError:
        report.update(
            ok=False,
            error="Неверное имя переменной окружения в реквизитах. "
                  "Используйте латинские буквы, цифры и подчеркивание; первая позиция не цифра.",
        )
        return report
    report["profile"] = {
        "source": contour.source,
        "path": str(Path(contour.path).resolve()),
        "warnings": bool(contour.warnings),
    }
    report["net"] = {
        "verify-tls": contour.net.verify_tls if verify_tls is None else verify_tls,
        "source": "profile" if verify_tls is None else "argument",
    }
    overrides = {"gitlab": (gitlab_base, "--gitlab-base"),
                 "jira": (jira_base, "--jira-base"), "confluence": (base, "--base")}
    services = {}
    for name in ("gitlab", "jira", "confluence"):
        section = getattr(contour, name)
        override, key = overrides[name]
        fields = {"base": _variables(
            section.base_env, env, login=True, fallback=bool(section.base.strip()),
            explicit_value=override, argument=key,
        )}
        if name == "gitlab":
            fields["token"] = _variables(section.token_env, env, explicit_name=token_env)
        else:
            fields["user"] = _variables(section.user_env, env, explicit_value=user, argument="--user", login=True)
            fields["password"] = _variables(section.password_env, env, explicit_name=password_env)
        if name == "confluence":
            fields["fallback-host"] = _variables(
                section.fallback_env, env, login=True, fallback=bool(section.fallback_host),
                explicit_value=fallback_host, argument="--fallback-host",
            )
            value = (fallback_host or "").strip()
            if not value:
                selected = next((name for name in section.fallback_env if env.get(name)), None)
                value = env[selected].strip() if selected is not None else ""
            if not value:
                value = section.fallback_host
            fields["fallback-host"]["available"] = confluence.fallback_enabled(value)
            fields["fallback-host"]["disabled"] = bool(value) and not confluence.fallback_enabled(value)
        services[name] = fields
    report["services"] = services
    return report
