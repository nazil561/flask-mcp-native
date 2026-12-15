from __future__ import annotations

import asyncio
import inspect
import json as _json
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import quote

from flask import Flask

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
        if endpoint in self._exclude or rule_str in self._exclude:
            return False
        if self._include is not None:
            return endpoint in self._include or rule_str in self._include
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
        base_name = _sanitize_name(rule.endpoint) if len(methods) == 1 else _sanitize_name(method.lower(), rule.endpoint)
        tool_name = base_name
        if tool_name in self._registered_names:
            tool_name = _sanitize_name(method.lower(), rule.endpoint, rule_str)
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
                        return {"error": True, "status_code": 429, "body": f"Rate limiter error: {e}"}
                    if not allowed_rl:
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
                        return {"error": True, "status_code": 429, "body": "Rate limit exceeded"}

                # Authorization hook.
                if self._authorize is not None:
                    try:
                        allowed = bool(self._authorize(ctx))
                    except Exception as e:
                        return {"error": True, "status_code": 403, "body": f"Authorization error: {e}"}
                    if not allowed:
                        return {"error": True, "status_code": 403, "body": "Not authorized"}

                # Confirmation gate for mutating methods.
                if m in ("POST", "PUT", "PATCH", "DELETE"):
                    if self._confirm_mutations is not None:
                        try:
                            ok = bool(self._confirm_mutations(ctx))
                        except Exception as e:
                            return {"error": True, "status_code": 400, "body": f"Confirmation error: {e}"}
                        if not ok:
                            return {"error": True, "status_code": 400, "body": "Mutation not confirmed"}
                    elif self._require_mutation_confirmation:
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
                        return {
                            "error": True,
                            "status_code": 500,
                            "body": "Async Flask view requires Flask async support. Install with: pip install flask[async] (provides asgiref). Original: " + msg,
                        }
                    return {"error": True, "status_code": 500, "body": msg}
                except Exception as e:
                    return {"error": True, "status_code": 500, "body": f"Tool execution error: {e}"}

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
                    return out

                # For successful responses, return parsed body directly (back-compat).
                # If non-200 2xx or truncated, return structured so info is not lost.
                if status_code != 200 or truncated:
                    out = {"status_code": status_code, "body": _json_safe(parsed)}
                    if truncated:
                        out["truncated"] = True
                    return out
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
