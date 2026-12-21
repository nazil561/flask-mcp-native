from __future__ import annotations
import asyncio, inspect, re
from typing import Any, Callable, Optional
from flask import Flask

try:
    from mcp.server.fastmcp import FastMCP as MCPServer
except ImportError:
    from mcp.server.mcpserver import MCPServer

_CONVERTER_TYPES = {
    "IntegerConverter": int, "FloatConverter": float,
    "StringConverter": str, "AnyConverter": str,
    "PathConverter": str, "UnicodeConverter": str,
}

def _build_path(rule_str, kwargs):
    def repl(m):
        name = m.group(1).split(":")[-1]
        return str(kwargs[name])
    return re.sub(r"<([^>]+)>", repl, rule_str)

def _arg_type(rule, name):
    conv = getattr(rule, "_converters", {}).get(name)
    return _CONVERTER_TYPES.get(type(conv).__name__, str) if conv else str

class FlaskMCP:
    def __init__(self, app=None, name=None, auto_discover=True):
        self.app = None
        self.mcp = MCPServer(name or "flask-mcp-native")
        self._auto_discover = auto_discover
        self._discovered = False
        if app is not None:
            self.init_app(app, auto_discover=auto_discover)

    @property
    def _tool_manager(self):
        return self.mcp._tool_manager

    def init_app(self, app, auto_discover=True):
        self.app = app
        self._auto_discover = auto_discover
        self._discovered = False
        if not hasattr(app, "extensions"):
            app.extensions = {}
        app.extensions["flask_mcp_native"] = self

    def discover(self):
        self._discovered = False
        self._ensure_discovered()

    def _ensure_discovered(self):
        if self._discovered or not self._auto_discover or self.app is None:
            return
        self._discover_routes()
        self._discovered = True

    def _discover_routes(self):
        for rule in self.app.url_map.iter_rules():
            if rule.endpoint == "static":
                continue
            view = self.app.view_functions.get(rule.endpoint)
            if view is not None:
                self._register_route_tool(rule, view)

    def _register_route_tool(self, rule, view):
        methods = rule.methods - {"HEAD", "OPTIONS"}
        if not methods:
            return
        method = sorted(methods)[0]
        app, rule_str = self.app, rule.rule
        tool_name = rule.endpoint.replace("_", "-")
        arg_names = list(rule.arguments)
        needs_body = method in ("POST", "PUT", "PATCH")

        params = [inspect.Parameter(a, inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                     annotation=_arg_type(rule, a)) for a in arg_names]
        if needs_body:
            params.append(inspect.Parameter("body", inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                             annotation=dict, default=None))

        async def _tool(**kwargs):
            path = _build_path(rule_str, kwargs) if arg_names else rule_str
            body = kwargs.pop("body", None) if needs_body else None
            path_kwargs = {k: kwargs[k] for k in arg_names if k in kwargs}
            query = {k: v for k, v in kwargs.items() if k not in arg_names}

            def run():
                with app.test_request_context(path, method=method, json=body, query_string=query):
                    result = view(**path_kwargs)
                    if isinstance(result, tuple):
                        result = result[0]
                    if hasattr(result, "get_json"):
                        try:
                            return result.get_json()
                        except Exception:
                            return result.get_data(as_text=True)
                    return result
            return await asyncio.to_thread(run)

        _tool.__signature__ = inspect.Signature(params)
        _tool.__name__ = rule.endpoint
        _tool.__doc__ = view.__doc__ or f"{method} {rule_str}"
        self.mcp.add_tool(_tool, name=tool_name, description=_tool.__doc__)

    def tool(self, fn=None, *, name=None, description=None):
        def decorator(func):
            self.mcp.add_tool(func, name=name or func.__name__,
                              description=description or func.__doc__)
            return func
        return decorator(fn) if fn is not None else decorator

    def run(self, transport="stdio", **kwargs):
        self._ensure_discovered()
        self.mcp.run(transport=transport, **kwargs)
