import asyncio, inspect
from flask import Flask
from flask_mcp_native import FlaskMCP

def _fn(tool):
    return getattr(tool, "fn", getattr(tool, "func", tool))

def test_lazy_discovery():
    app = Flask(__name__)
    mcp = FlaskMCP(app, expose_all=True)
    @app.route("/ping")
    def ping():
        """Ping."""
        return {"ok": True}
    mcp.discover()
    assert "ping" in mcp._tool_manager._tools

def test_url_param_typed():
    app = Flask(__name__)
    mcp = FlaskMCP(app, expose_all=True)
    @app.route("/user/<int:uid>")
    def user(uid):
        """User."""
        return {"id": uid}
    mcp.discover()
    sig = inspect.signature(_fn(mcp._tool_manager._tools["user"]))
    assert sig.parameters["uid"].annotation is int
    assert asyncio.run(_fn(mcp._tool_manager._tools["user"])(uid=5)) == {"id": 5}
