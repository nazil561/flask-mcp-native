# make_project.py — run once: python make_project.py
import os

FILES = {}

FILES["flask_mcp_native/__init__.py"] = '''from .extension import FlaskMCP
__version__ = "0.1.0"
__all__ = ["FlaskMCP"]
'''

FILES["flask_mcp_native/extension.py"] = '''from __future__ import annotations
import asyncio
from typing import Any, Callable, Optional
from flask import Flask
from mcp.server.fastmcp import FastMCP


class FlaskMCP:
    def __init__(self, app: Optional[Flask] = None, name: Optional[str] = None,
                 auto_discover: bool = True) -> None:
        self.app: Optional[Flask] = None
        self.mcp = FastMCP(name or "flask-mcp-native")
        if app is not None:
            self.init_app(app, auto_discover=auto_discover)

    def init_app(self, app: Flask, auto_discover: bool = True) -> None:
        self.app = app
        if not hasattr(app, "extensions"):
            app.extensions = {}
        app.extensions["flask_mcp_native"] = self
        if auto_discover:
            self._discover_routes()

    def _discover_routes(self) -> None:
        assert self.app is not None
        for rule in self.app.url_map.iter_rules():
            if rule.endpoint == "static" or rule.arguments:
                continue
            view = self.app.view_functions.get(rule.endpoint)
            if view is not None:
                self._register_route_tool(rule, view)

    def _register_route_tool(self, rule: Any, view: Callable) -> None:
        assert self.app is not None
        methods = rule.methods - {"HEAD", "OPTIONS"}
        if not methods:
            return
        method = sorted(methods)[0]
        app, path = self.app, rule.rule
        tool_name = rule.endpoint.replace("_", "-")

        async def tool(**kwargs: Any) -> Any:
            def run() -> Any:
                with app.test_request_context(
                    path, method=method,
                    json=kwargs if method in ("POST", "PUT", "PATCH") else None,
                    query_string=kwargs if method == "GET" else None,
                ):
                    result = view(**kwargs)
                    if isinstance(result, tuple):
                        result = result[0]
                    if hasattr(result, "get_json"):
                        try:
                            return result.get_json()
                        except Exception:
                            return result.get_data(as_text=True)
                    return result
            return await asyncio.to_thread(run)

        tool.__name__ = rule.endpoint
        tool.__doc__ = view.__doc__ or (method + " " + path)
        self.mcp.add_tool(tool, name=tool_name, description=tool.__doc__)

    def tool(self, fn: Optional[Callable] = None, *, name: Optional[str] = None,
             description: Optional[str] = None) -> Any:
        def decorator(func: Callable) -> Callable:
            self.mcp.add_tool(func, name=name or func.__name__,
                              description=description or func.__doc__)
            return func
        return decorator(fn) if fn is not None else decorator

    def run(self, transport: str = "stdio", **kwargs: Any) -> None:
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


@app.route("/add", methods=["POST"])
def add():
    """Add two numbers (pass a and b in JSON)."""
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

FILES["run_web.py"] = '''from examples.demo_app import app
app.run(port=5000)
'''

for path, content in FILES.items():
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    print("wrote", path)
print("done.")
