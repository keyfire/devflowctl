"""Built-in stdio MCP server for devflowctl.

Exposes all non-cli_only devflowctl commands (core and plugin-registered) as MCP tools
over stdio. Supports both major versions of the `mcp` package (1.x FastMCP and 2.x MCPServer).
"""

from __future__ import annotations

import difflib
import functools
import inspect
import json
import sys

try:
    from mcp.server.mcpserver import MCPServer as McpServer  # mcp 2.x
except ImportError:
    try:
        from mcp.server.fastmcp import FastMCP as McpServer  # mcp 1.x
    except ImportError as error:
        raise ImportError(
            'the MCP server requires the extra: pip install "devflowctl[mcp]"'
        ) from error

try:
    from mcp.server.mcpserver.exceptions import ToolError as _McpToolError
except ImportError:
    try:
        from mcp.server.fastmcp.exceptions import ToolError as _McpToolError
    except ImportError:
        _McpToolError = None

try:
    import anyio
except ImportError:  # pragma: no cover - mcp depends on anyio
    anyio = None

from . import commands as declarations
from . import i18n, plugins
from .errors import ConfigError, DevflowError

FULL = "full"

if isinstance(_McpToolError, type) and issubclass(_McpToolError, Exception):
    class _InvalidToolArgumentsError(DevflowError, _McpToolError):
        """Raised when an MCP tool receives keys absent from its input schema."""
else:
    class _InvalidToolArgumentsError(DevflowError):
        """Raised when an MCP tool receives keys absent from its input schema."""

INSTRUCTIONS_RU = (
    "Инструменты процесса разработки devflowctl: задачи Jira, Merge Request и CI GitLab, "
    "страницы и проектные документы Confluence. Пишущие команды по умолчанию работают в "
    "режиме проверки без записи (возвращают план без изменений); для записи передайте apply=True, "
    "для необратимых действий (слияние MR, перевод статуса, перезапись чужой страницы) – "
    "apply=True и force=True. Ответы по умолчанию краткие; полный отчет возвращает full=True. "
    "Долгие операции с ожиданием конвейера (task_close, mr_create с apply=True, target_push, "
    "wait) запускайте фоновой CLI-командой devflowctl, а через MCP вызывайте проверку плана и "
    "быстрые операции чтения/записи."
)

INSTRUCTIONS_EN = (
    "devflowctl development workflow tools: Jira issues, GitLab merge requests and CI, "
    "Confluence pages and project documents. Mutating tools run in dry-run mode by default "
    "(returning a plan without side effects); pass apply=True to apply changes, and both "
    "apply=True and force=True for irreversible operations (merging an MR, transitioning an "
    "issue, overwriting another author's page). Responses are compact by default; pass "
    "full=True for the complete report. Run long pipeline-waiting procedures (task_close, "
    "mr_create with apply=True, target_push, wait) via the devflowctl CLI in the background."
)


def _instructions() -> str:
    return INSTRUCTIONS_EN if i18n.get_lang() == "en" else INSTRUCTIONS_RU


def tool_input_schema(tool) -> dict:
    """Return the JSON input schema of a tool from list_tools() across mcp 1.x and 2.x."""
    schema = getattr(tool, "input_schema", None)
    if schema is None:
        schema = getattr(tool, "inputSchema", None)
    return schema or {}


def call_result_content(result) -> list:
    """Return the content blocks of a call_tool() result across mcp 1.x and 2.x."""
    if hasattr(result, "content"):
        return list(result.content)
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], list):
        return list(result[0])
    return list(result)


def call_result_dict(result) -> dict:
    """Decode the first text block of a call_tool() result as JSON."""
    blocks = call_result_content(result)
    if not blocks:
        return {}
    text = getattr(blocks[0], "text", "")
    return json.loads(text) if text else {}


def _offload_sync_tool(fn):
    """Run synchronous tool handlers in a worker thread when anyio is available."""
    if anyio is None or inspect.iscoroutinefunction(fn):
        return fn

    @functools.wraps(fn)
    async def async_wrapper(**kwargs):
        return await anyio.to_thread.run_sync(functools.partial(fn, **kwargs))

    async_wrapper.__signature__ = inspect.signature(fn)
    async_wrapper.__annotations__ = dict(getattr(fn, "__annotations__", {}))
    return async_wrapper


def _tool_description(spec) -> str:
    base = i18n.command_help(spec.name, spec.help)
    if not spec.compact or not spec.compact_note or i18n.get_lang() == "en":
        if spec.compact and i18n.get_lang() == "en":
            return f"{base.rstrip('. ')}. Compact response by default; pass full=True for the complete report."
        return base
    return f"{base.rstrip('. ')}. {spec.compact_note}"


def _normalize_mapping_arg(mapping: dict) -> list[str]:
    """Convert a {KEY: VALUE} dict into ["KEY=VALUE", ...] before handing off to handlers."""
    pairs: list[str] = []
    for raw_key, raw_val in mapping.items():
        key = str(raw_key or "").strip()
        if not key or "=" in key:
            raise ConfigError(
                f"некорректное имя переменной \"{raw_key}\": допустимы латиница, цифры и \"_\""
            )
        value = "" if raw_val is None else str(raw_val)
        pairs.append(f"{key}={value}")
    return pairs


def _build_spec_tool(spec, *, default_profile: str = "", default_timeout: float | None = None):
    """Build a typed callable from a command Spec so MCP derives an exact JSON schema."""
    aliased = {opt.alias_of for opt in spec.arguments if opt.alias_of}
    mapping_fields = {opt.dest for opt in spec.arguments if getattr(opt, "accepts_mapping", False)}
    parameters: list[inspect.Parameter] = []
    seen_names: set[str] = set()
    for opt in spec.arguments:
        dest = opt.dest
        if dest in seen_names:
            continue
        seen_names.add(dest)
        if opt.multiple and getattr(opt, "accepts_mapping", False):
            ann = list[opt.type] | dict[str, str]
        elif opt.multiple:
            ann = list[opt.type]
        else:
            ann = opt.type
        is_req = bool(opt.required) and dest not in aliased and opt.default is None and not opt.multiple and opt.type is not bool
        if is_req:
            default = inspect.Parameter.empty
        else:
            val = opt.value_default
            if val is None and opt.type is str and not opt.multiple:
                val = ""
            default = val
        parameters.append(
            inspect.Parameter(
                dest,
                inspect.Parameter.KEYWORD_ONLY,
                annotation=ann,
                default=default,
            )
        )
    if spec.compact and FULL not in seen_names:
        parameters.append(
            inspect.Parameter(FULL, inspect.Parameter.KEYWORD_ONLY, annotation=bool, default=False)
        )

    def tool(**values):
        extra = (FULL,) if spec.compact else ()
        declarations.check_values(spec, values, extra=extra)
        for field_name in mapping_fields:
            if isinstance(values.get(field_name), dict):
                values[field_name] = _normalize_mapping_arg(values[field_name])
        full = bool(values.pop(FULL, False)) if spec.compact else True
        if default_profile and "profile" in seen_names and not values.get("profile"):
            values["profile"] = default_profile
        lines: list[str] = []
        runtime = declarations.Runtime(
            surface=plugins.SURFACE_MCP,
            log=lines.append if full else None,
            events=None if full else lines.append,
            timeout=default_timeout,
        )
        report = declarations.invoke(spec, runtime, values)
        if not isinstance(report, dict):
            return report
        if not full and spec.compact:
            answer = spec.compact(report, spec.name)
            if (
                values.get("custom_fields")
                and "custom-fields" in report
                and isinstance(answer, dict)
            ):
                answer = dict(answer)
                answer["custom-fields"] = report["custom-fields"]
                answer.pop("custom-fields-count", None)
            if isinstance(answer, dict):
                return {**answer, "log": lines} if lines else answer
            return answer
        return {**report, "log": lines} if lines else report

    tool_name = spec.name.replace("-", "_")
    tool.__name__ = tool_name
    tool.__doc__ = _tool_description(spec)
    tool.__signature__ = inspect.Signature(parameters)
    tool.__annotations__ = {p.name: p.annotation for p in parameters}
    return tool


def _tool_schema(tool) -> dict | None:
    schema = getattr(tool, "parameters", None)
    if schema is None:
        schema = tool_input_schema(tool)
    return schema if isinstance(schema, dict) else None


def _tool_allowed_parameters(tool) -> tuple[str, ...] | None:
    schema = _tool_schema(tool)
    if schema is None or schema.get("additionalProperties") is True:
        return None
    properties = schema.get("properties")
    return tuple(properties) if isinstance(properties, dict) else None


def _is_plain_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _schema_accepts_type(schema: dict, types: tuple[str, ...]) -> bool:
    schema_type = schema.get("type")
    if schema_type in types:
        return True
    if isinstance(schema_type, list) and any(item in types for item in schema_type):
        return True
    for key in ("anyOf", "oneOf"):
        variants = schema.get(key)
        if isinstance(variants, list) and any(
            isinstance(v, dict) and _schema_accepts_type(v, types) for v in variants
        ):
            return True
    return False


def _array_item_schemas(schema: dict) -> list[dict]:
    items: list[dict] = []
    schema_type = schema.get("type")
    if schema_type == "array" or (isinstance(schema_type, list) and "array" in schema_type):
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            items.append(item_schema)
    for key in ("anyOf", "oneOf"):
        variants = schema.get(key)
        if isinstance(variants, list):
            for v in variants:
                if isinstance(v, dict):
                    items.extend(_array_item_schemas(v))
    return items


def _coerce_value_for_schema(value, schema: dict):
    if isinstance(value, str):
        if not _schema_accepts_type(schema, ("string",)):
            item_schemas = _array_item_schemas(schema)
            if item_schemas and any(_schema_accepts_type(i, ("string",)) for i in item_schemas):
                return [value]
        return value
    if _is_plain_int(value):
        if _schema_accepts_type(schema, ("integer", "number")):
            return value
        if _schema_accepts_type(schema, ("string",)):
            return str(value)
        item_schemas = _array_item_schemas(schema)
        if item_schemas:
            if any(_schema_accepts_type(i, ("integer", "number")) for i in item_schemas):
                return [value]
            if any(_schema_accepts_type(i, ("string",)) for i in item_schemas):
                return [str(value)]
        return value
    if isinstance(value, dict) and _schema_accepts_type(schema, ("object",)):
        if any(
            v is None or isinstance(v, (int, float, bool))
            for v in value.values()
        ):
            return {
                k: ("" if v is None else str(v))
                if (v is None or isinstance(v, (int, float, bool)))
                else v
                for k, v in value.items()
            }
        return value
    if isinstance(value, list) and any(_is_plain_int(item) for item in value):
        item_schemas = _array_item_schemas(schema)
        if (
            item_schemas
            and any(_schema_accepts_type(i, ("string",)) for i in item_schemas)
            and not any(_schema_accepts_type(i, ("integer", "number")) for i in item_schemas)
        ):
            return [str(item) if _is_plain_int(item) else item for item in value]
    return value


def _coerce_tool_arguments(tool, arguments: dict) -> dict:
    schema = _tool_schema(tool)
    if schema is None:
        return arguments
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return arguments
    coerced = None
    for key, value in arguments.items():
        prop_schema = properties.get(key)
        if not isinstance(prop_schema, dict):
            continue
        new_value = _coerce_value_for_schema(value, prop_schema)
        if new_value is not value:
            if coerced is None:
                coerced = dict(arguments)
            coerced[key] = new_value
    return arguments if coerced is None else coerced


def _suggest_parameter(name: str, allowed: tuple[str, ...]) -> str | None:
    if not allowed:
        return None
    matches = difflib.get_close_matches(name, allowed, n=1, cutoff=0.6)
    if matches:
        return matches[0]
    norm = name.lower().replace("-", "_")
    by_norm: dict[str, str] = {}
    for candidate in allowed:
        by_norm.setdefault(candidate.lower().replace("-", "_"), candidate)
    norm_matches = difflib.get_close_matches(norm, list(by_norm), n=1, cutoff=0.6)
    return by_norm[norm_matches[0]] if norm_matches else None


def _validate_tool_arguments(
    tool_name: str, arguments: dict, allowed: tuple[str, ...] | None
) -> None:
    if allowed is None:
        return
    allowed_set = set(allowed)
    unknown = sorted(key for key in arguments if key not in allowed_set)
    if not unknown:
        return
    if not allowed:
        key = "mcp.no-params-arg" if len(unknown) == 1 else "mcp.no-params-args"
        raise _InvalidToolArgumentsError(
            i18n.t(key, tool=tool_name, unknown=", ".join(unknown))
        )
    allowed_list = ", ".join(allowed)
    if len(unknown) == 1:
        suggestion = _suggest_parameter(unknown[0], allowed)
        if suggestion:
            raise _InvalidToolArgumentsError(
                i18n.t(
                    "mcp.unknown-arg-hint",
                    tool=tool_name,
                    unknown=unknown[0],
                    suggestion=suggestion,
                    allowed=allowed_list,
                )
            )
        raise _InvalidToolArgumentsError(
            i18n.t("mcp.unknown-arg", tool=tool_name, unknown=unknown[0], allowed=allowed_list)
        )
    hints = [
        (bad, good)
        for bad in unknown
        if (good := _suggest_parameter(bad, allowed)) is not None
    ]
    if hints:
        suggestions = ", ".join(f"{bad} -> {good}" for bad, good in hints)
        raise _InvalidToolArgumentsError(
            i18n.t(
                "mcp.unknown-args-hint",
                tool=tool_name,
                unknown=", ".join(unknown),
                suggestions=suggestions,
                allowed=allowed_list,
            )
        )
    raise _InvalidToolArgumentsError(
        i18n.t(
            "mcp.unknown-args",
            tool=tool_name,
            unknown=", ".join(unknown),
            allowed=allowed_list,
        )
    )


def _lookup_tool(manager, name: str):
    getter = getattr(manager, "get_tool", None)
    if callable(getter):
        return getter(name)
    lister = getattr(manager, "list_tools", None)
    if callable(lister):
        for tool in lister():
            if getattr(tool, "name", None) == name:
                return tool
    return None


def _install_strict_arguments(server) -> None:
    manager = getattr(server, "_tool_manager", None)
    original = getattr(manager, "call_tool", None)
    if not callable(original):
        return

    async def strict_call_tool(name: str, arguments=None, *args, **kwargs):
        if isinstance(arguments, dict) and arguments:
            tool = _lookup_tool(manager, name)
            if tool is not None:
                _validate_tool_arguments(name, arguments, _tool_allowed_parameters(tool))
                arguments = _coerce_tool_arguments(tool, arguments)
        return await original(name, arguments, *args, **kwargs)

    manager.call_tool = strict_call_tool


def create_server(*, default_profile: str = "", default_timeout: float | None = None):
    """Create and return the configured devflowctl MCPServer instance."""
    server = McpServer("devflowctl", instructions=_instructions())
    taken: set[str] = set()
    for spec in declarations.specs(mcp_only=True):
        tool_name = spec.name.replace("-", "_")
        taken.add(tool_name)
        fn = _build_spec_tool(
            spec, default_profile=default_profile, default_timeout=default_timeout
        )
        if getattr(server, "_tool_manager", None) is not None:
            fn = _offload_sync_tool(fn)
        server.add_tool(fn, name=tool_name, description=_tool_description(spec))

    plugin_cmds, failures = plugins.discover_commands()
    for entry in plugin_cmds:
        spec = entry.spec
        if getattr(spec, "cli_only", False):
            continue
        tool_name = spec.name.replace("-", "_")
        if tool_name in taken:
            failures.append(
                plugins.PluginFailure(
                    source=entry.source,
                    error=plugins.PluginError(f"tool name '{tool_name}' is already taken"),
                )
            )
            continue
        taken.add(tool_name)
        fn = _build_spec_tool(
            spec, default_profile=default_profile, default_timeout=default_timeout
        )
        if getattr(server, "_tool_manager", None) is not None:
            fn = _offload_sync_tool(fn)
        server.add_tool(fn, name=tool_name, description=_tool_description(spec))

    for failure in failures:
        print(
            i18n.t("mcp.plugin-failed", source=failure.source, error=failure.error),
            file=sys.stderr,
        )

    _install_strict_arguments(server)
    return server


def main(*, default_profile: str = "", default_timeout: float | None = None) -> None:
    """Start the devflowctl MCP server over stdio."""
    create_server(default_profile=default_profile, default_timeout=default_timeout).run()


__all__ = [
    "FULL",
    "McpServer",
    "call_result_content",
    "call_result_dict",
    "create_server",
    "main",
    "tool_input_schema",
]
