<div align="center">

<img src="./docs/banner.svg" alt="flask-mcp-native — Native Model Context Protocol for Flask" width="100%" />

<br />

**Expose Flask routes and Python functions as MCP tools.**

Keep your Flask application and give MCP-compatible clients a simple stdio interface to its tools.

[![PyPI version](https://img.shields.io/pypi/v/flask-mcp-native.svg?style=for-the-badge&logo=pypi&logoColor=white)](https://pypi.org/project/flask-mcp-native/)
[![Python versions](https://img.shields.io/pypi/pyversions/flask-mcp-native.svg?style=for-the-badge&logo=python&logoColor=white)](https://pypi.org/project/flask-mcp-native/)
[![License](https://img.shields.io/badge/License-Apache_2.0-0e9688.svg?style=for-the-badge)](LICENSE)
[![Tests](https://img.shields.io/github/actions/workflow/status/nazil561/flask-mcp-native/test.yml?style=for-the-badge&label=tests)](https://github.com/nazil561/flask-mcp-native/actions/workflows/test.yml)
[![MCP SDK](https://img.shields.io/badge/MCP_SDK-1.x-06b6d4?style=for-the-badge)](https://modelcontextprotocol.io/)

[Getting started](#-getting-started) · [How it works](#-how-it-works) · [Security notes](#-security-notes) · [Configuration](#️-configuration) · [Development](#-development)

</div>

---

## What it does

`flask-mcp-native` is a small Flask extension built on the official MCP Python SDK. It can:

- Discover non-static Flask URL rules and register them as MCP tools.
- Use Flask URL converter types such as `<int:user_id>` for tool argument types.
- Pass a JSON `body` argument to routes using `POST`, `PUT`, or `PATCH`.
- Register ordinary Python functions as tools with `@mcp.tool`.
- Run the MCP server over stdio.

The package is intentionally lightweight. It does not currently provide route allowlists, authorization hooks, response policies, rate limiting, schema-provider integrations, or HTTP transport.

## 🚀 Getting started

### Install

```bash
pip install flask-mcp-native
```

Requires Python 3.10 or later.

### Create a Flask MCP server

```python
from flask import Flask, request
from flask_mcp_native import FlaskMCP

app = Flask(__name__)
mcp = FlaskMCP(app, name="orders-service")


@app.get("/hello/<name>")
def hello(name: str):
    """Say hello to someone."""
    return {"message": f"Hello, {name}!"}


@app.post("/add")
def add():
    """Add two numbers supplied in a JSON body."""
    data = request.get_json(silent=True) or {}
    return {"result": data["a"] + data["b"]}


@mcp.tool
def multiply(a: float, b: float) -> float:
    """Multiply two numbers."""
    return a * b


if __name__ == "__main__":
    mcp.run()  # stdio transport
```

Route discovery is lazy by default: define your Flask routes, then `run()` discovers them before starting the MCP server. You can also call `mcp.discover()` to trigger discovery explicitly.

### Configure an MCP client

Add the Python application to your MCP client's server configuration. The exact configuration-file location depends on the client.

```json
{
  "mcpServers": {
    "orders-service": {
      "command": "python",
      "args": ["/absolute/path/to/app.py"],
      "env": {
        "PYTHONUNBUFFERED": "1"
      }
    }
  }
}
```

For stdio transport, keep standard output reserved for MCP messages. Send application logs to standard error rather than using `print()` or stdout logging.

## 🔍 How it works

When discovery runs, the extension walks `app.url_map`, skips Flask's `static` endpoint, and registers the associated view functions with the MCP server. URL converter types are translated to Python argument annotations where supported. For `POST`, `PUT`, and `PATCH` routes, the generated tool accepts an optional dictionary argument named `body`.

You can add standalone tools with either decorator form:

```python
@mcp.tool
def square(value: int) -> int:
    """Return the square of a number."""
    return value * value


@mcp.tool(name="greet", description="Greet a person.")
def greeting(name: str) -> str:
    return f"Hello, {name}!"
```

## 🔐 Security and execution notes

Review these limitations before exposing an application to an MCP client:

- **Discovery is broad.** Auto-discovery registers non-static routes; there is no built-in `include`/`exclude` allowlist or per-tool authorization hook.
- **Views are called directly.** The extension creates a Flask request context and calls the view function. It does not dispatch through Flask's full HTTP request lifecycle, so hooks such as `before_request` and `after_request`, normal URL dispatch, and error handlers should not be assumed to run.
- **No mutation gate is built in.** Routes selected for tool registration do not get an authorization or confirmation check from this package.
- **stdio is the supported transport.** The package does not provide an HTTP/SSE server or network authentication layer.

Run the server only with clients and processes you trust, and do not rely on Flask request hooks as the access-control boundary for these tool calls. Add and verify appropriate controls in your application before exposing sensitive operations.

## ⚙️ Configuration

```python
FlaskMCP(app=None, name=None, auto_discover=True)
```

| Argument | Default | Description |
| --- | --- | --- |
| `app` | `None` | Flask application to associate with the extension. |
| `name` | `"flask-mcp-native"` | Name advertised by the MCP server. |
| `auto_discover` | `True` | Automatically discover routes when `run()` starts. |

Use the application-factory pattern with `init_app`:

```python
mcp = FlaskMCP()

def create_app():
    app = Flask(__name__)
    mcp.init_app(app)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return app
```

`mcp.run(transport="stdio", **kwargs)` starts the underlying MCP server and forwards additional keyword arguments to the MCP SDK.

## 🧪 Development

Clone the repository and install it with the development dependency:

```bash
git clone https://github.com/nazil561/flask-mcp-native.git
cd flask-mcp-native
pip install -e ".[dev]"
pytest -q
```

The current test suite covers route discovery and typed URL parameters.

## 📄 License

Apache-2.0. See [LICENSE](LICENSE).

<div align="center">

**A lightweight MCP bridge for existing Flask applications.**

</div>
