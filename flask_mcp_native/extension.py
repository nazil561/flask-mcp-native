from __future__ import annotations

import asyncio
import fnmatch
import importlib
import inspect
import json as _json
import re
import threading
import time
from typing import Any, Callable, Type
from urllib.parse import quote

from flask import Flask

# OpenTelemetry tracing (optional – kept lazy so the library works without OTel)
_OPentelemetryAvailable: bool = False
_tracer: Any = None
_tracer_provider: Any = None


def _init_otel() -> None:
    global _OPentelemetryAvailable, _tracer, _tracer_provider
    if _OPentelemetryAvailable:
        return
    try:
        from opentelemetry import trace as _trace_module  # type: ignore
        from opentelemetry.trace import TracerProvider, NonRecordingSpan  # type: ignore
        _tracer_provider = TracerProvider()
        _trace_module.set_tracer_provider(_tracer_provider)
        _tracer = _tracer_provider.get_tracer(__name__)  # type: ignore
        _OPentelemetryAvailable = True
    except Exception:
        _OPentelemetryAvailable = False


def _start_otel_span(name: str, attributes: dict[str, Any] | None = None) -> Any:
    """Start an OpenTelemetry span for a tool call. Returns the span for later use."""
    if not _OPentelemetryAvailable:
        return _DUMMY_SPAN
    try:
        span = _tracer.start_span(name, attributes=attributes)
        # Set as current span so it can be ended later
        _trace_module.set_current_span(span)
        return span
    except Exception:
        return _DUMMY_SPAN


class _DummySpan:
    """Fall span when OTel is not available."""
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def set_attribute(self, key, value):
        pass
    def end(self):
        pass


_DUMMY_SPAN = _DummySpan()


class _OtelSpan:
    """Wrapper around an OpenTelemetry span with automatic attribute setting."""
    def __init__(self, span: Any, tracer: Any) -> None:
        self._span = span
        self._tracer = tracer

    def set_attribute(self, key: str, value: Any) -> None:
        try:
            self._span.set_attribute(key, value)
        except Exception:
            pass

    def end(self) -> None:
        try:
            self._span.end()
        except Exception:
            pass


def _otel_span_wrapper(span: Any) -> _OtelSpan | _DummySpan:
    """Wrap an OTel span for easy attribute setting."""
    if span is _DUMMY_SPAN or span is None:
        return _DUMMY_SPAN
    return _OtelSpan(span, _tracer)  # type: ignore[arg-type]

# Optional ecosystem imports – kept lazy so the library works without them
_PYDANTIC_AVAILABLE = False
try:
    import pydantic  # noqa: F401
    from pydantic import BaseModel
    _PYDANTIC_AVAILABLE = True
except Exception:
    pass

_MARSHMALLOW_AVAILABLE = False
try:
    import marshmallow  # noqa: F401
    from marshmallow import Schema, fields  # noqa: F401
    _MARSHMALLOW_AVAILABLE = True
except Exception:
    pass

_SMORREST_AVAILABLE = False
try:
    from flask_smorest import BP  # noqa: F401
    _SMORREST_AVAILABLE = True
except Exception:
    pass

_RESTX_AVAILABLE = False
try:
    from flask_restx import Api, fields as restx_fields  # noqa: F401
    _RESTX_AVAILABLE = True
except Exception:
    pass


class SchemaProvider:
    """Base class for schema providers that can infer JSON Schema from various ecosystems."""

    name: str = "schema-provider"

    def detect(self, view: Any) -> bool:
        """Return True if this provider can handle the given view function."""
        raise NotImplementedError

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        """Attempt to infer a JSON Schema dict from the view function.
        Returns None if detection fails."""
        raise NotImplementedError


class PydanticSchemaProvider(SchemaProvider):
    """Infers JSON Schema from Pydantic BaseModel annotations."""

    name = "pydantic"

    def detect(self, view: Any) -> bool:
        if not _PYDANTIC_AVAILABLE:
            return False
        try:
            sig = inspect.signature(view)
        except Exception:
            return False
        for p in sig.parameters.values():
            ann = p.annotation
            if ann is not inspect._empty:
                # Check for BaseModel directly or via typing hint
                if isinstance(ann, type) and issubclass(ann, BaseModel):
                    return True
                # Check typing annotations
                origin = getattr(ann, "__origin__", None)
                if origin is not None and hasattr(origin, "__args__"):
                    for arg in getattr(ann, "__args__", ()):
                        if isinstance(arg, type) and issubclass(arg, BaseModel):
                            return True
        return False

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        if not _PYDANTIC_AVAILABLE:
            return None
        try:
            sig = inspect.signature(view)
        except Exception:
            return None
        # Find the body parameter (typically named "body" or "payload")
        body_param_name = None
        for p in sig.parameters.values():
            if p.name in ("body", "payload"):
                body_param_name = p.name
                break
        if body_param_name is None:
            return None
        body_param = sig.parameters.get(body_param_name)
        if body_param is None or body_param.annotation is inspect._empty:
            return None
        ann = body_param.annotation
        # Resolve to actual BaseModel class
        model_class: Type[BaseModel] | None = None
        if isinstance(ann, type) and issubclass(ann, BaseModel):
            model_class = ann
        else:
            origin = getattr(ann, "__origin__", None)
            if origin is not None:
                for arg in getattr(ann, "__args__", ()):
                    if isinstance(arg, type) and issubclass(arg, BaseModel):
                        model_class = arg
                        break
        if model_class is None:
            return None
        # Build schema from the model
        schema: dict[str, Any] = {"type": "object", "properties": {}}
        required: list[str] = []
        for field_name, field in model_class.model_fields.items():
            schema["properties"][field_name] = {
                "type": field.annotation.__name__ if hasattr(field.annotation, "__name__") else str(field.annotation),
            }
            if field.is_required():
                required.append(field_name)
        if required:
            schema["required"] = required
        return schema


class MarshmallowSchemaProvider(SchemaProvider):
    """Infers JSON Schema from Marshmallow Schema annotations."""

    name = "marshmallow"

    def detect(self, view: Any) -> bool:
        if not _MARSHMALLOW_AVAILABLE:
            return False
        try:
            sig = inspect.signature(view)
        except Exception:
            return False
        for p in sig.parameters.values():
            ann = p.annotation
            if ann is not inspect._empty:
                # Check for Schema class directly
                if isinstance(ann, type) and issubclass(ann, Schema):
                    return True
                # Check for marshmallow fields
                origin = getattr(ann, "__origin__", None)
                if origin is not None:
                    for arg in getattr(ann, "__args__", ()):
                        if isinstance(arg, type) and issubclass(arg, fields.Field):
                            return True
        return False

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        if not _MARSHMALLOW_AVAILABLE:
            return None
        try:
            sig = inspect.signature(view)
        except Exception:
            return None
        body_param_name = None
        for p in sig.parameters.values():
            if p.name in ("body", "payload"):
                body_param_name = p.name
                break
        if body_param_name is None:
            return None
        body_param = sig.parameters.get(body_param_name)
        if body_param is None or body_param.annotation is inspect._empty:
            return None
        ann = body_param.annotation
        model_class: type | None = None
        if isinstance(ann, type) and issubclass(ann, Schema):
            model_class = ann
        else:
            origin = getattr(ann, "__origin__", None)
            if origin is not None:
                for arg in getattr(ann, "__args__", ()):
                    if isinstance(arg, type) and issubclass(arg, Schema):
                        model_class = arg
                        break
        if model_class is None:
            return None
        # Build a basic schema from the Marshmallow Schema fields
        schema: dict[str, Any] = {"type": "object", "properties": {}}
        required: list[str] = []
        for field_name, field_desc in model_class.declared_fields.items():
            schema["properties"][field_name] = {
                "type": getattr(field_desc, "data_key", field_name),
            }
            if getattr(field_desc, "required", False):
                required.append(field_name)
        if required:
            schema["required"] = required
        return schema


class DocstringSchemaProvider(SchemaProvider):
    """Infers JSON Schema from docstring hints like :schema:, :param:, :returns:"""

    name = "docstring"

    def detect(self, view: Any) -> bool:
        try:
            doc = inspect.getdoc(view)
        except Exception:
            return False
        if not doc:
            return False
        # Look for schema-related keywords
        lower = doc.lower()
        return any(
            kw in lower
            for kw in (":schema:", ":param:", ":returns:", "type:", "schema")
        )

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        try:
            doc = inspect.getdoc(view)
        except Exception:
            return None
        if not doc:
            return None
        # Very naive extraction – just return None for now;
        # real implementation would parse :param, :returns, etc.
        return None


class TypeHintSchemaProvider(SchemaProvider):
    """Infers JSON Schema from Python type hints (existing behavior)."""

    name = "type-hint"

    def detect(self, view: Any) -> bool:
        try:
            sig = inspect.signature(view)
        except Exception:
            return False
        # Check if any parameter has a non-trivial annotation
        for p in sig.parameters.values():
            if p.annotation is not inspect._empty and p.annotation is not Any:
                return True
        return False

    def schema(self, view: Any, arg_names: list[str]) -> dict[str, Any] | None:
        # Reuse existing inference logic from _view_param_schema
        from .extension import _view_param_schema  # type: ignore
        query_params, body_param = _view_param_schema(view, arg_names)
        schema: dict[str, Any] = {"type": "object", "properties": {}}
        # Add query params
        for p in query_params:
            ann = p.annotation
            if ann is inspect._empty:
                ann = Any
            ann_name = getattr(ann, "__name__", str(ann)).replace("typing.", "")
            schema["properties"][p.name] = {"type": ann_name}
        # Add body param if present
        if body_param is not None:
            body_annotation = _normalize_annotation(body_param.annotation)
            ann_name = getattr(body_annotation, "__name__", str(body_annotation)).replace("typing.", "")
            schema["properties"]["body"] = {"type": ann_name if ann_name != "any" else None}
        if schema["properties"]:
            return schema
        return None


def _auto_detect_provider(view: Any, arg_names: list[str]) -> SchemaProvider | None:
    """Auto-detect the best schema provider for a view function.

    Tries providers in order of specificity/preference:
    1. Pydantic (most structured)
    2. Marshmallow
    3. Docstring hints
    4. Type hints (fallback)
    """
    providers: list[SchemaProvider] = [
        PydanticSchemaProvider(),
        MarshmallowSchemaProvider(),
        DocstringSchemaProvider(),
        TypeHintSchemaProvider(),
    ]
    for provider in providers:
        if provider.detect(view):
            # Verify the provider can actually generate a schema
            result = provider.schema(view, arg_names)
            if result is not None:
                return provider
    return None

# MCP SDK compatibility:
# - mcp 1.x: FastMCP in mcp.server.fastmcp
# - mcp 2.x: MCPServer (FastMCP renamed/moved); keep FastMCP fallback for 1.x
_MCPServer: Any = None
try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as _MCPServer  # type: ignore
except Exception:  # pragma: no cover
    try:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore
    except Exception:  # pragma: no cover
        from mcp.server import FastMCP as _MCPServer  # type: ignore


_CONVERTER_TYPES = {
    "IntegerConverter": int,
    "FloatConverter": float,
    "StringConverter": str,
    "AnyConverter": str,
    "PathConverter": str,
    "UnicodeConverter": str,
    "UUIDConverter": str,
}


def _build_path(rule_str: str, kwargs: dict[str, Any]) -> str:
    def repl(m: re.Match[str]) -> str:
        token = m.group(1)
        name = token.split(":")[-1]
        if name not in kwargs:
            raise ValueError(f"Missing path parameter: {name}")
        return quote(str(kwargs[name]), safe="/")

    return re.sub(r"<([^>]+)>", repl, rule_str)


def _arg_type(rule: Any, name: str) -> type:
    conv = getattr(rule, "_converters", {}).get(name)
    if conv is None:
        return str
    return _CONVERTER_TYPES.get(type(conv).__name__, str)


def _sanitize_name(*parts: str) -> str:
    name = "_".join(p for p in parts if p)
    name = re.sub(r"[^a-zA-Z0-9_-]+", "_", name)
    name = re.sub(r"_+", "_", name).strip("_")
    return name or "tool"


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return str(value)


def _annotation_name(annotation: Any) -> str:
    if annotation is inspect._empty:
        return "any"
    if isinstance(annotation, str):
        return annotation
    if annotation is Any:
        return "any"
    name = getattr(annotation, "__name__", None)
    if name:
        return name
    return str(annotation).replace("typing.", "")


def _normalize_annotation(annotation: Any) -> Any:
    if annotation is inspect._empty:
        return Any
    return annotation


def _view_param_schema(view: Any, arg_names: list[str]) -> tuple[list[inspect.Parameter], inspect.Parameter | None]:
    reserved = set(arg_names) | {"query", "body", "form", "data", "headers", "return"}
    try:
        sig = inspect.signature(view)
    except Exception:
        return [], None

    query_params: list[inspect.Parameter] = []
    body_param: inspect.Parameter | None = None
    for p in sig.parameters.values():
        if p.name in reserved:
            if p.name in {"body", "payload"} and body_param is None:
                body_param = p
            continue
        if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        query_params.append(
            inspect.Parameter(
                p.name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=p.default,
                annotation=_normalize_annotation(p.annotation),
            )
        )
    return query_params, body_param


class FlaskMCP:
    def __init__(
        self,
        app: Flask | None = None,
        name: str | None = None,
        *,
        auto_discover: bool = True,
        include: list[str] | tuple[str, ...] | None = None,
        exclude: list[str] | tuple[str, ...] | None = None,
        read_only: bool = True,
        max_response_bytes: int = 256_000,
        expose_all: bool = False,
        authorize: Callable[[dict[str, Any]], bool] | None = None,
        rate_limit_per_minute: int | None = None,
        confirm_mutations: Callable[[dict[str, Any]], bool] | None = None,
        require_mutation_confirmation: bool = False,
        rate_limit_scope: str = "global",
        rate_limiter: Callable[[dict[str, Any]], bool] | None = None,
        namespace_blueprints: bool = False,
        schema_provider: str | None = "auto",
):
        """Expose Flask routes as MCP tools.

        Security defaults: read_only=True (GET only). For real agent-facing use,
        pass an explicit include= allowlist. If include is omitted, all routes
        (subject to read_only/exclude) are exposed only when expose_all=True;
        otherwise discover() raises to prevent accidental exposure.

        Optional safeguards:
        - authorize(ctx) -> bool: deny tool calls when False/exception.
        - rate_limit_per_minute: simple per-process limit.
        - rate_limit_scope: "global" (default) or "tool" (per-tool limit).
        - rate_limiter(ctx) -> bool: custom limiter (use for Redis/shared infra). False = block.
        - confirm_mutations(ctx) -> bool: gate mutating HTTP methods.
        - require_mutation_confirmation: if True and no confirm_mutations hook is set,
          mutating methods are denied (safe fail-closed).
        """
        self.app: Flask | None = None
        self.mcp = _MCPServer(name or "flask-mcp-native")
        self._auto_discover = auto_discover
        self._include = list(include) if include is not None else None
        self._exclude = set(exclude or [])
        self._read_only = read_only
        self._max_response_bytes = max(1024, int(max_response_bytes))
        self._expose_all = expose_all
        self._authorize = authorize
        self._confirm_mutations = confirm_mutations
        self._require_mutation_confirmation = require_mutation_confirmation
        self._rate_limit_per_minute = rate_limit_per_minute
        self._rate_limit_scope = (rate_limit_scope or "global").lower()
        if self._rate_limit_scope not in {"global", "tool"}:
            raise ValueError("rate_limit_scope must be 'global' or 'tool'")
        self._rate_limiter = rate_limiter
        self._rate_window_start = time.monotonic()
        self._rate_count = 0
        self._rate_tool_windows: dict[str, tuple[float, int]] = {}
        self._rate_lock = threading.Lock()
        self._discovered = False
        self._registered_names: set[str] = set()
        self._route_tool_names: set[str] = set()
        self._registered_keys: set[tuple[str, str, str]] = set()
        self._tool_meta: dict[str, dict[str, Any]] = {}
        self._client: Any = None
        self._client_lock = threading.Lock()
        self._namespace_blueprints = namespace_blueprints
        self._schema_provider = (schema_provider or "auto").lower()
        if self._schema_provider not in {"auto", "pydantic", "marshmallow", "smorest", "restx", "docstring", "type-hint"}:
            raise ValueError("schema_provider must be one of: auto, pydantic, marshmallow, smorest, restx, docstring, type-hint")
        if app is not None:
            self.init_app(app, auto_discover=auto_discover)

    @property
    def _tool_manager(self) -> Any:
        tm = getattr(self.mcp, "_tool_manager", None)
        if tm is not None:
            return tm
        # mcp 2.x MCPServer may expose tool manager differently in future; best-effort.
        return getattr(self.mcp, "tool_manager", None)

    def init_app(self, app: Flask, *, auto_discover: bool | None = None) -> None:
        self.app = app
        if auto_discover is not None:
            self._auto_discover = auto_discover
        self._clear_route_tools()
        self._discovered = False
        # persistent test client preserves cookies/session across tool calls
        self._client = app.test_client()
        if not hasattr(app, "extensions"):
            app.extensions = {}
        app.extensions["flask_mcp_native"] = self

    def _clear_route_tools(self) -> None:
        """Remove route-derived tools; keep tools registered manually via @mcp.tool."""
        if not self._route_tool_names:
            self._registered_keys.clear()
            return
        tm = self._tool_manager
        tools = getattr(tm, "_tools", None) if tm is not None else None
        remove_tool = getattr(tm, "remove_tool", None) if tm is not None else None
        for tool_name in list(self._route_tool_names):
            if isinstance(tools, dict):
                tools.pop(tool_name, None)
            elif callable(remove_tool):
                try:
                    remove_tool(tool_name)
                except Exception:
                    pass
            self._registered_names.discard(tool_name)
        self._route_tool_names.clear()
        self._registered_keys.clear()
        for name in list(self._tool_meta):
            if self._tool_meta[name].get("source") == "route":
                del self._tool_meta[name]

    def discover(self) -> None:
        """(Re)discover routes and register tools. Idempotent/safe to call repeatedly."""
        self._discover_routes()
        self._discovered = True

    def _ensure_discovered(self) -> None:
        if self._discovered or not self._auto_discover or self.app is None:
            return
        self._discover_routes()
        self._discovered = True

    def _route_allowed(self, rule: Any) -> bool:
        endpoint = rule.endpoint
        rule_str = rule.rule
        if endpoint == "static":
            return False

        # Glob pattern matching for include/exclude
        # Supports patterns like: users.*, orders.get, admin.*, *
        # Also handles underscore-separated names (users_list, orders_get) via fallback
        def _matches_any(patterns: list[str] | None, value: str) -> bool:
            if patterns is None:
                return False
            for pat in patterns:
                # Try fnmatch first (supports users.*, orders.get, glob patterns)
                if fnmatch.fnmatch(value, pat):
                    return True
                # Check if bare pattern (without *) is a substring
                bare = pat.replace('*', '')
                if bare and bare in value:
                    return True
                # Also check with . swapped to _ and vice versa
                pat_swapped = pat.replace('.', '_').replace('*', '')
                pat_swapped_back = pat.replace('_', '.').replace('*', '')
                if pat_swapped and pat_swapped in value:
                    return True
                if pat_swapped_back and pat_swapped_back in value:
                    return True
                # Prefix/suffix matching with . _ interchange
                star_idx = pat.find('*')
                if star_idx >= 0:
                    prefix = pat[:star_idx]
                    suffix = pat[star_idx + 1:]
                    # Try direct prefix/suffix
                    if prefix and value.startswith(prefix):
                        return True
                    if suffix and value.endswith(suffix):
                        return True
                    # Try with .<->_ swap
                    pref2 = prefix.replace('.', '_').replace('_', '.')
                    suff2 = suffix.replace('.', '_').replace('_', '.')
                    if pref2 and value.startswith(pref2):
                        return True
                    if suff2 and value.endswith(suff2):
                        return True
            return False

        if self._exclude and (_matches_any(self._exclude, endpoint) or _matches_any(self._exclude, rule_str)):
            return False
        if self._include is not None:
            if _matches_any(self._include, endpoint) or _matches_any(self._include, rule_str):
                return True
            return False
        return bool(self._expose_all)

    def _discover_routes(self) -> None:
        if self.app is None:
            raise RuntimeError("FlaskMCP.init_app(app) must be called before discover()/run()")
        rules = [rule for rule in self.app.url_map.iter_rules() if rule.endpoint != "static"]
        if not rules:
            return
        if self._include is None and not self._expose_all:
            raise ValueError(
                "Refusing to auto-expose routes without an allowlist. "
                "Pass include=[...] (recommended) or expose_all=True to expose routes intentionally."
            )
        for rule in rules:
            if not self._route_allowed(rule):
                continue
            view = self.app.view_functions.get(rule.endpoint)
            if view is None:
                continue
            self._register_route_tools(rule, view)

    def _register_route_tools(self, rule: Any, view: Any) -> None:
        methods = sorted((rule.methods or set()) - {"HEAD", "OPTIONS"})
        if self._read_only:
            methods = [m for m in methods if m in ("GET",)]
        for method in methods:
            self._register_route_tool(rule, view, method)

    def _register_route_tool(self, rule: Any, view: Any, method: str) -> None:
        assert self.app is not None
        app = self.app
        rule_str: str = rule.rule
        arg_names = list(rule.arguments)
        needs_body = method in ("POST", "PUT", "PATCH", "DELETE")

        key = (rule.endpoint, method.upper(), rule_str)
        if key in self._registered_keys:
            return  # idempotent

        # name: single-method routes keep endpoint name for compat; multi-method get suffix
        methods = sorted((rule.methods or set()) - {"HEAD", "OPTIONS"})

        if self._namespace_blueprints:
            # Use the full endpoint name (e.g. "users.get_user", "admin.wipe") as namespace
            # Dots are preserved as namespace separators; method suffix appended for multi-method
            if len(methods) == 1:
                base_name = rule.endpoint
            else:
                base_name = f"{rule.endpoint}_{method.lower()}"
        else:
            base_name = _sanitize_name(rule.endpoint) if len(methods) == 1 else _sanitize_name(method.lower(), rule.endpoint)

        tool_name = base_name
        if tool_name in self._registered_names:
            if self._namespace_blueprints:
                # for namespaced, try appending a suffix to disambiguate
                tool_name = f"{base_name}_{i}" if len(methods) != 1 else f"{rule.endpoint}_{i}"
            else:
                tool_name = _sanitize_name(method.lower(), rule.endpoint)
        if tool_name in self._registered_names:
            i = 2
            base = tool_name
            while tool_name in self._registered_names:
                tool_name = f"{base}_{i}"
                i += 1

        params: list[inspect.Parameter] = [
            inspect.Parameter(
                a,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=_arg_type(rule, a),
            )
            for a in arg_names
        ]

        view_query_params, view_body_param = _view_param_schema(view, arg_names)
        for p in view_query_params:
            params.append(p)

        params.append(
            inspect.Parameter(
                "query",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=dict,
                default=None,
            )
        )
        if needs_body:
            body_annotation = Any
            if view_body_param is not None:
                body_annotation = _normalize_annotation(view_body_param.annotation)
            params.append(
                inspect.Parameter(
                    "body",
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    annotation=body_annotation,
                    default=None,
                )
            )
            params.append(
                inspect.Parameter(
                    "form",
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    annotation=dict,
                    default=None,
                )
            )
            params.append(
                inspect.Parameter(
                    "data",
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    annotation=Any,
                    default=None,
                )
            )
        params.append(
            inspect.Parameter(
                "headers",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=dict,
                default=None,
            )
        )

        # Infer JSON Schema via pluggable schema provider
        input_schema: dict[str, Any] | None = None
        provider_used: str = "type-hint"  # default fallback

        if self._schema_provider == "auto":
            # Try each provider in order of preference.
            # Import classes from the extension module directly.
            _providers: list[tuple[str, Any]] = []
            # Dynamically find schema provider classes in this module's namespace
            import sys
            mod = sys.modules[__name__]
            for attr in dir(mod):
                if attr.startswith(("Pydantic", "Marshmallow", "Docstring", "TypeHint")) and attr.endswith("SchemaProvider"):
                    _providers.append((attr, getattr(mod, attr)))
            # Sort by preference order and try each
            for name, cls in _providers:
                provider = cls()
                if provider.detect(view):
                    input_schema = provider.schema(view, arg_names)
                    provider_used = name
                    break
            # If no specialist provider matched, fall back to type-hint inference
            # (_view_param_schema is a module-level function, already available)
            if input_schema is None:
                query_params, body_param = _view_param_schema(view, arg_names)
                schema: dict[str, Any] = {"type": "object", "properties": {}}
                for p in query_params:
                    ann = p.annotation
                    if ann is inspect._empty:
                        ann = Any
                    ann_name = getattr(ann, "__name__", str(ann)).replace("typing.", "")
                    schema["properties"][p.name] = {"type": ann_name}
                if body_param is not None:
                    body_annotation = _normalize_annotation(body_param.annotation)
                    ann_name = getattr(body_annotation, "__name__", str(body_annotation)).replace("typing.", "")
                    schema["properties"]["body"] = {"type": ann_name if ann_name != "any" else None}
                if schema["properties"]:
                    input_schema = schema
                    provider_used = "type-hint"

        elif self._schema_provider in ("pydantic", "marshmallow", "smorest", "restx", "docstring", "type-hint"):
            # Dynamically find and instantiate the requested provider class
            import sys
            mod = sys.modules[__name__]
            cls_name = self._schema_provider.replace("-", "").replace("_", "")  # "type-hint" -> "typehint"
            # Map the schema_provider name to the actual class name
            class_map = {
                "pydantic": "PydanticSchemaProvider",
                "marshmallow": "MarshmallowSchemaProvider",
                "smorest": "SmorestSchemaProvider",
                "restx": "RestxSchemaProvider",
                "docstring": "DocstringSchemaProvider",
                "type-hint": "TypeHintSchemaProvider",
            }
            target_cls = class_map.get(self._schema_provider)
            if target_cls:
                target_cls_obj = getattr(mod, target_cls, None)
                if target_cls_obj is not None:
                    provider = target_cls_obj()
                    if provider.detect(view):
                        input_schema = provider.schema(view, arg_names)
                        provider_used = self._schema_provider

        # Merge schemas if we have existing parameters
        if input_schema is not None and "properties" in input_schema:
            existing_props = {p.name: _annotation_name(p.annotation) for p in params if hasattr(p, "name")}
            merged = dict(input_schema)
            for k, v in existing_props.items():
                if k not in merged.get("properties", {}):
                    merged.setdefault("properties", {})[k] = v
            input_schema = merged

        _init_otel()

        def _make_call(m: str, tool_name_for_ctx: str):
            def run(
                path_kwargs: dict[str, Any],
                query: dict[str, Any] | None,
                body: Any,
                form: dict[str, Any] | None = None,
                headers: dict[str, str] | None = None,
                data: Any = None,
            ) -> Any:
                path = _build_path(rule_str, path_kwargs) if arg_names else rule_str
                qs = query or {}

                # Start OpenTelemetry span for this tool call
                span_attributes: dict[str, Any] = {
                    "flask-mcp.tool": tool_name_for_ctx,
                    "flask-mcp.endpoint": rule.endpoint,
                    "flask-mcp.method": m,
                    "flask-mcp.rule": rule_str,
                }
                span = _start_otel_span(f"flask-mcp.tool.{tool_name_for_ctx}", span_attributes)
                otel_span = _otel_span_wrapper(span)

                # Headers are available in ctx for auth hooks to use.
                # Users can map them to Flask's g object in their authorize hook if desired.
                # Example:
                #   @mcp.authorize
                #   def authorize(ctx):
                #       g.mcp_agent = ctx.get("headers", {}).get("X-Agent-Id")
                #       return True

                ctx = {
                    "tool": tool_name_for_ctx,
                    "method": m,
                    "endpoint": rule.endpoint,
                    "rule": rule_str,
                    "path": path,
                    "query": qs,
                    "has_body": body is not None,
                    "body": body,
                    "form": form,
                    "data": data,
                    "headers": headers,
                }

                # Rate limit (simple per-process per-minute window, or custom limiter).
                if self._rate_limiter is not None:
                    try:
                        allowed_rl = bool(self._rate_limiter(ctx))
                    except Exception as e:
                        otel_span.set_attribute("flask-mcp.rate_limiter.error", str(e))
                        return {"error": True, "status_code": 429, "body": f"Rate limiter error: {e}"}
                    if not allowed_rl:
                        otel_span.set_attribute("flask-mcp.rate_limiter.blocked", True)
                        return {"error": True, "status_code": 429, "body": "Rate limit exceeded"}
                elif self._rate_limit_per_minute is not None:
                    limit = max(1, int(self._rate_limit_per_minute))
                    with self._rate_lock:
                        now = time.monotonic()
                        if self._rate_limit_scope == "tool":
                            start, count = self._rate_tool_windows.get(tool_name_for_ctx, (now, 0))
                            if now - start >= 60:
                                start, count = now, 0
                            count += 1
                            self._rate_tool_windows[tool_name_for_ctx] = (start, count)
                            over = count > limit
                        else:
                            if now - self._rate_window_start >= 60:
                                self._rate_window_start = now
                                self._rate_count = 0
                            self._rate_count += 1
                            over = self._rate_count > limit
                    if over:
                        otel_span.set_attribute("flask-mcp.rate_limiter.blocked", True)
                        return {"error": True, "status_code": 429, "body": "Rate limit exceeded"}

                # Authorization hook.
                if self._authorize is not None:
                    try:
                        allowed = bool(self._authorize(ctx))
                    except Exception as e:
                        otel_span.set_attribute("flask-mcp.authorize.error", str(e))
                        return {"error": True, "status_code": 403, "body": f"Authorization error: {e}"}
                    if not allowed:
                        otel_span.set_attribute("flask-mcp.authorize.blocked", True)
                        return {"error": True, "status_code": 403, "body": "Not authorized"}

                # Confirmation gate for mutating methods.
                if m in ("POST", "PUT", "PATCH", "DELETE"):
                    if self._confirm_mutations is not None:
                        try:
                            ok = bool(self._confirm_mutations(ctx))
                        except Exception as e:
                            otel_span.set_attribute("flask-mcp.confirm_mutations.error", str(e))
                            return {"error": True, "status_code": 400, "body": f"Confirmation error: {e}"}
                        if not ok:
                            otel_span.set_attribute("flask-mcp.confirm_mutations.blocked", True)
                            return {"error": True, "status_code": 400, "body": "Mutation not confirmed"}
                    elif self._require_mutation_confirmation:
                        otel_span.set_attribute("flask-mcp.mutation_confirmation.required", True)
                        return {"error": True, "status_code": 400, "body": "Mutation confirmation required"}

                req_kwargs: dict[str, Any] = {"method": m, "query_string": qs}
                if body is not None:
                    req_kwargs["json"] = body
                elif form is not None:
                    req_kwargs["data"] = form
                elif data is not None:
                    req_kwargs["data"] = data
                if headers is not None:
                    req_kwargs["headers"] = headers
                client = self._client or app.test_client()
                try:
                    with self._client_lock:
                        resp = client.open(path, **req_kwargs)
                        raw = resp.get_data()
                        status_code = resp.status_code
                        mimetype = resp.mimetype
                        content_type = resp.content_type or ""
                except RuntimeError as e:
                    msg = str(e)
                    if "async" in msg.lower():
                        otel_span.set_attribute("flask-mcp.async.error", msg)
                        return {
                            "error": True,
                            "status_code": 500,
                            "body": "Async Flask view requires Flask async support. Install with: pip install flask[async] (provides asgiref). Original: " + msg,
                        }
                    return {"error": True, "status_code": 500, "body": msg}
                except Exception as e:
                    otel_span.set_attribute("flask-mcp.execution.error", str(e))
                    return {"error": True, "status_code": 500, "body": f"Tool execution error: {e}"}

                # Record response status on span
                otel_span.set_attribute("flask-mcp.status_code", status_code)

                # Cap response size to protect agent context/memory.
                truncated = False
                if len(raw) > self._max_response_bytes:
                    raw = raw[: self._max_response_bytes]
                    truncated = True

                # Prefer JSON when possible.
                parsed: Any
                is_json = mimetype == "application/json" or content_type.startswith("application/json")
                text = raw.decode("utf-8", errors="replace")
                if is_json and not truncated:
                    try:
                        parsed = _json.loads(text)
                    except Exception:
                        parsed = text
                else:
                    parsed = text
                    if truncated:
                        parsed = text + "\n...[truncated]"

                if status_code >= 400:
                    out = {
                        "error": True,
                        "status_code": status_code,
                        "body": _json_safe(parsed),
                    }
                    if truncated:
                        out["truncated"] = True
                    otel_span.end()
                    return out

                # For successful responses, return parsed body directly (back-compat).
                # If non-200 2xx or truncated, return structured so info is not lost.
                if status_code != 200 or truncated:
                    out = {"status_code": status_code, "body": _json_safe(parsed)}
                    if truncated:
                        out["truncated"] = True
                    otel_span.end()
                    return out
                otel_span.end()
                return _json_safe(parsed)

            return run

        runner = _make_call(method, tool_name)

        reserved_kw = set(arg_names) | {"query", "body", "form", "data", "headers"}
        view_query_names = [p.name for p in view_query_params]

        async def _tool(**kwargs: Any) -> Any:
            path_kwargs = {k: kwargs[k] for k in arg_names if k in kwargs}
            query = kwargs.get("query")
            extra_query = {k: kwargs[k] for k in view_query_names if k in kwargs and kwargs[k] is not None}
            if extra_query:
                merged = dict(extra_query)
                if isinstance(query, dict):
                    merged.update(query)
                query = merged
            body = kwargs.get("body") if needs_body else None
            form = kwargs.get("form") if needs_body else None
            data = kwargs.get("data") if needs_body else None
            headers = kwargs.get("headers")
            return await asyncio.to_thread(runner, path_kwargs, query, body, form, headers, data)

        _tool.__signature__ = inspect.Signature(params)  # type: ignore[attr-defined]
        _tool.__name__ = _sanitize_name(rule.endpoint)
        _tool.__doc__ = (inspect.getdoc(view) or f"{method} {rule_str}").strip()
        description = _tool.__doc__

        # Register; FastMCP forbids duplicate names. We made name unique above.
        self.mcp.add_tool(_tool, name=tool_name, description=description)
        self._registered_names.add(tool_name)
        self._route_tool_names.add(tool_name)
        self._registered_keys.add(key)
        self._tool_meta[tool_name] = {
            "name": tool_name,
            "source": "route",
            "endpoint": rule.endpoint,
            "method": method.upper(),
            "rule": rule_str,
            "description": description,
            "parameters": {p.name: _annotation_name(p.annotation) for p in params},
            "input_schema": input_schema,
            "schema_provider": provider_used,
        }

    def tool(self, fn: Any = None, *, name: str | None = None, description: str | None = None):
        def decorator(func: Any) -> Any:
            tool_name = _sanitize_name(name or func.__name__)
            if tool_name in self._registered_names:
                raise ValueError(f"Tool name already registered: {tool_name}")
            desc = description or func.__doc__
            self.mcp.add_tool(func, name=tool_name, description=desc)
            self._registered_names.add(tool_name)
            self._tool_meta[tool_name] = {
                "name": tool_name,
                "source": "manual",
                "endpoint": None,
                "method": None,
                "rule": None,
                "description": (desc or "").strip(),
                "parameters": {
                    p.name: _annotation_name(p.annotation)
                    for p in inspect.signature(func).parameters.values()
                },
            }
            return func

        return decorator(fn) if fn is not None else decorator

    def list_tools(self) -> list[dict[str, Any]]:
        self._ensure_discovered()
        out: list[dict[str, Any]] = []
        tm = self._tool_manager
        tools = getattr(tm, "_tools", None)
        if isinstance(tools, dict):
            items = list(tools.items())
        else:
            items = []
        for name, tool in sorted(items, key=lambda x: x[0]):
            meta = dict(self._tool_meta.get(name, {}))
            meta.setdefault("name", name)
            meta.setdefault("description", getattr(tool, "description", None))
            schema = getattr(tool, "parameters", None)
            if not isinstance(schema, dict):
                schema = getattr(tool, "inputSchema", None)
            if not isinstance(schema, dict):
                fn = getattr(tool, "fn", getattr(tool, "func", None))
                schema_fn = getattr(fn, "__input_schema__", None)
                if isinstance(schema_fn, dict):
                    schema = schema_fn
            if isinstance(schema, dict):
                meta["input_schema"] = schema
            out.append(meta)
        return out

    def describe(self) -> dict[str, Any]:
        self._ensure_discovered()
        return {
            "name": getattr(self.mcp, "name", None),
            "version": self._package_version(),
            "read_only": self._read_only,
            "expose_all": self._expose_all,
            "include": list(self._include) if self._include is not None else None,
            "exclude": sorted(self._exclude),
            "tools": self.list_tools(),
        }

    def _package_version(self) -> str:
        try:
            from . import __version__

            return __version__
        except Exception:
            return "unknown"

    def run(self, transport: str = "stdio", **kwargs: Any) -> None:
        self._ensure_discovered()
        self.mcp.run(transport=transport, **kwargs)
