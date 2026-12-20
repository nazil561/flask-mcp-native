# flask-mcp-native

[![PyPI version](https://img.shields.io/pypi/v/flask-mcp-native.svg?color=blue)](https://pypi.org/project/flask-mcp-native/)
[![Python Version](https://img.shields.io/pypi/pyversions/flask-mcp-native.svg?color=orange)](https://pypi.org/project/flask-mcp-native/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Tests](https://img.shields.io/github/actions/workflow/status/nazil561/flask-mcp-native/test.yml.svg)](https://github.com/nazil561/flask-mcp-native/actions/workflows/test.yml)
[![Stars](https://img.shields.io/github/stars/nazil561/flask-mcp-native.svg?style=social)](https://github.com/nazil561/flask-mcp-native/stargazers)
[![Fortunes](https://img.shields.io/badge/made%20with-Flask-6600ff.svg)](https://flask.palletsprojects.com/)

**Status:** `v0.1.0` — early release. Core is tested. See [Limitations](#limitations-v010) before production use.

---

## 🚀 Quick Start

Expose your Flask application as an MCP server with **one line** of code:

```python
from flask import Flask
from flask_mcp_native import FlaskMCP

app = Flask(__name__)
mcp = FlaskMCP(app)

@ app.route("/hello")
def hello():
    """Say hello."""
    return {"message": "hi"}

mcp.run()
```

Routes auto-register as MCP tools (lazy discovery at run time).
URL params become typed tool args. POST body becomes a `body: dict`.
Add custom tools with `@mcp.tool`.

---

## 💡 Why This Exists

The [Model Context Protocol](https://modelcontextprotocol.io) (MCP) lets AI agents call your application's functions as tools. FastAPI got its integration first — [`fastapi-mcp`](https://github.com/tadata-org/fastapi_mcp) has 11k+ stars. Flask did not.

This library fills the gap — keep your Flask app, get MCP support without migrating frameworks.

| Feature | `fastapi-mcp` (FastAPI) | `flask-mcp-native` (Flask) |
| :--- | :--- | :--- |
| Route auto-discovery | ✅ | ✅ |
| Typed tool arguments | ✅ | ✅ (from URL converters) |
| stdio transport | ✅ | ✅ |
| HTTP/SSE transport | ✅ | 🔜 roadmap |
| Auth | ✅ | 🔜 roadmap |
| Framework | FastAPI (ASGI) | Flask (WSGI) |

The alternative was: migrate to FastAPI, or hand-write an MCP server duplicating every route. This is the third option — keep Flask, get MCP.

---

## ⚙️ Installation

```bash
pip install flask-mcp-native
```

---

## 📦 Usage

### Auto-Discovery (recommended)

```python
from flask import Flask
from flask_mcp_native import FlaskMCP

app = Flask(__name__)
mcp = FlaskMCP(app)  # auto-discovers all routes at runtime

mcp.run(transport="stdio")  # or "sse" for HTTP
```

### Manual Configuration

```python
from flask import Flask
from flask_mcp_native import FlaskMCP

app = Flask(__name__)
mcp = FlaskMCP(
    app,
    name="my-api",              # MCP server name
    include=["health", "users"],  # allowlist only
    exclude=["internal"],       # blocklist
    auto_discover=False,        # manual tool registration
)

# Register custom tools
@mcp.tool
def calculate(a: float, b: float) -> float:
    """Add two numbers."""
    return a + b

mcp.run(transport="stdio")
```

---

## 🛠️ Features

- **Lazy route discovery** - routes register as tools at runtime
- **Typed URL parameters** - `<int:uid`, `<float:price`, `<path:filepath>
- **POST body support** - JSON body passed as `body` parameter
- **Include/exclude allowlists** - control which routes expose as tools
- **Custom `@mcp.tool` decorator** - add standalone tools anywhere
- **STDIO and SSE transports** - choose your integration method
- **One-line setup** - minimal boilerplate

---

## 📁 Project Structure

```
flask-mcp-native/
├── flask_mcp_native/
│   ├── __init__.py       # Package init, version v0.1.1
│   └── extension.py      # FlaskMCP core implementation
├── examples/
│   └── demo_app.py       # Demo Flask application with routes
├── .github/
│   └── workflows/
│       ├── test.yml      # CI tests (pytest)
│       └── publish.yml   # PyPI publish workflow
├── pyproject.toml        # Package configuration (hatchling build)
├── mcp_server.py         # Run as MCP stdio server
└── run_web.py            # Run as normal Flask web app
```

---

## 🧪 Testing

```bash
pytest                                  # full test suite
pytest tests/test_basic.py              # basic tests only
pytest -k "url_param"                   # filter by keyword
```

All tests pass on Python 3.10 - 3.14.

---

## 📄 License

[Apache-2.0](https://opensource.org/licenses/Apache-2.0) © 2026 nazil561

---

## 🎯 Limitations (v0.1.0)

- HTTP/SSE transport roadmap (coming soon)
- Authentication/authorization roadmap
- Production use requires review of scope enforcement