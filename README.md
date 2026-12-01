# flask-mcp-native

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
