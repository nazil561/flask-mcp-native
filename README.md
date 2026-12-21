# flask-mcp-native

> Expose a Flask application as an MCP server with one line of code.

[![PyPI version](https://img.shields.io/pypi/v/flask-mcp-native.svg?style=for-the-badge&logo=pypi&logoColor=white)](https://pypi.org/project/flask-mcp-native/)
[![Python versions](https://img.shields.io/pypi/pyversions/flask-mcp-native.svg?style=for-the-badge&logo=python&logoColor=white)](https://pypi.org/project/flask-mcp-native/)
[![License](https://img.shields.io/badge/License-Apache_2.0-0e9688.svg?style=for-the-badge)](https://opensource.org/licenses/Apache-2.0)
[![Tests](https://img.shields.io/github/actions/workflow/status/nazil561/flask-mcp-native/test.yml?style=for-the-badge&label=tests)](https://github.com/nazil561/flask-mcp-native/actions/workflows/test.yml)
[![MCP Protocol](https://img.shields.io/badge/MCP-1.x%20%7C%202.x-06b6d4?style=for-the-badge)](https://modelcontextprotocol.io)

<div align="center">

<img src="./docs/logo.svg" alt="flask-mcp-native logo" width="200" />

<h1 style="margin:10px 0 5px;">flask-mcp-native</h1>
<p style="color:64748b; margin-bottom:20px;">Zero-Trust Native MCP Server for Flask.</p>

</div>

---

## Why this exists

The [Model Context Protocol](https://modelcontextprotocol.io) (MCP) lets AI agents call your application's functions as tools. FastAPI got its integration first — [`fastapi-mcp`](https://github.com/tadata-org/fastapi_mcp) has 11k+ stars and is used in production. Flask did not.

This library fills the gap — keep your Flask app, get MCP support without migrating frameworks.

| Feature | `fastapi-mcp` (FastAPI) | `flask-mcp-native` (Flask) |
| :--- | :---: | :---: |
| Route auto-discovery | ✅ | ✅ |
| Typed tool arguments | ✅ | ✅ (from URL converters) |
| stdio transport | ✅ | ✅ |
| HTTP/SSE transport | ✅ | 🔜 roadmap |
| Auth | ✅ | 🔜 roadmap |
| Framework | FastAPI (ASGI) | Flask (WSGI) |

The alternative was: migrate to FastAPI, or hand-write an MCP server duplicating every route. This is the third option — keep Flask, get MCP.

---

## Installation

```bash
pip install flask-mcp-native
```

---

## Usage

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

## 📦 Logo

<div align="center">
<img src="./docs/logo.svg" alt="flask-mcp-native logo" width="150" />
<img src="./docs/logo-dark.svg" alt="flask-mcp-native dark wordmark" width="250" />
</div>

---

## 🎯 Limitations (v0.1.0)

- HTTP/SSE transport roadmap (coming soon)
- Authentication/authorization roadmap
- Production use requires review of scope enforcement