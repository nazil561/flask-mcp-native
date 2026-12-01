from flask import Flask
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
