import os
FILES = {}

FILES["flask_mcp_native/__init__.py"] = '''from .extension import FlaskMCP
__version__ = "0.1.0"
__all__ = ["FlaskMCP"]
'''

FILES["flask_mcp_native/extension.py"] = '''from __future__ import annotations
import asyncio, inspect, re
from typing import Any, Callable, Optional
from flask import Flask
from mcp.server.fastmcp import FastMCP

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
        self.mcp = FastMCP(name or "flask-mcp-native")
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
'''

FILES["examples/__init__.py"] = ""

FILES["examples/demo_app.py"] = '''from flask import Flask, jsonify, request
from flask_mcp_native import FlaskMCP

app = Flask(__name__)
mcp = FlaskMCP(app, name="demo-mcp")

@app.route("/hello")
def hello():
    """Say hello from the Flask app."""
    return jsonify({"message": "hello from flask"})

@app.route("/user/<int:uid>")
def user(uid: int):
    """Get a user by ID."""
    return jsonify({"id": uid, "name": f"user{uid}"})

@app.route("/add", methods=["POST"])
def add():
    """Add a and b (pass as JSON body)."""
    data = request.get_json() or {}
    return jsonify({"result": data.get("a", 0) + data.get("b", 0)})

@mcp.tool
def multiply(a: float, b: float) -> float:
    """Multiply two numbers."""
    return a * b

if __name__ == "__main__":
    import sys
    if "--run" in sys.argv:
        mcp.run(transport="stdio")
    else:
        app.run(debug=True, port=5000)
'''

FILES["mcp_server.py"] = '''import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from examples.demo_app import mcp
mcp.run(transport="stdio")
'''

FILES["run_web.py"] = '''from examples.demo_app import app
app.run(port=5000)
'''

FILES["tests/__init__.py"] = ""

FILES["tests/test_basic.py"] = '''from flask import Flask
from flask_mcp_native import FlaskMCP

def test_lazy_discovery():
    app = Flask(__name__)
    mcp = FlaskMCP(app)
    @app.route("/ping")
    def ping():
        """Ping."""
        return {"ok": True}
    mcp.discover()
    assert "ping" in mcp._tool_manager._tools

def test_url_param():
    app = Flask(__name__)
    mcp = FlaskMCP(app)
    @app.route("/user/<int:uid>")
    def user(uid):
        """User."""
        return {"id": uid}
    mcp.discover()
    assert "user" in mcp._tool_manager._tools

def test_manual_tool():
    app = Flask(__name__)
    mcp = FlaskMCP(app, auto_discover=False)
    @mcp.tool
    def double(x: int) -> int:
        """Double."""
        return x * 2
    assert "double" in mcp._tool_manager._tools
'''

FILES["pyproject.toml"] = '''[project]
name = "flask-mcp-native"
version = "0.1.0"
description = "Expose Flask routes as MCP tools with one line."
readme = "README.md"
requires-python = ">=3.10"
license = {text = "MIT"}
dependencies = ["flask>=3.0", "mcp>=1.0"]

[project.optional-dependencies]
dev = ["pytest>=8.0"]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["flask_mcp_native"]

[tool.pytest.ini_options]
testpaths = ["tests"]
'''

FILES["README.md"] = '''# flask-mcp-native

Expose Flask routes as MCP tools. One line, no rewrite.

    from flask import Flask
    from flask_mcp_native import FlaskMCP

    app = Flask(__name__)
    mcp = FlaskMCP(app)

    @app.route("/hello")
    def hello():
        """Say hello."""
        return {"message": "hi"}

    mcp.run()

Routes auto-register as MCP tools (lazy discovery at run time).
URL params become typed tool args. POST body becomes a `body: dict`.
Add custom tools with `@mcp.tool`. MIT.
'''

FILES["LICENSE"] = '''MIT License

Copyright (c) 2026 nazil

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND.
'''

for path, content in FILES.items():
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    print("wrote", path)
print("done.")
