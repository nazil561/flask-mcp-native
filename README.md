<p align="center">
  <img src="docs/logo.svg" alt="flask-mcp-native" width="720" />
</p>

<p align="center">Expose Flask routes as MCP tools with minimal glue code.</p>

[![PyPI version](https://img.shields.io/pypi/v/flask-mcp-native.svg)](https://pypi.org/project/flask-mcp-native/)
[![Python versions](https://img.shields.io/pypi/pyversions/flask-mcp-native.svg)](https://pypi.org/project/flask-mcp-native/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Tests](https://img.shields.io/github/actions/workflow/status/nazil561/flask-mcp-native/test.yml.svg)](https://github.com/nazil561/flask-mcp-native/actions/workflows/test.yml)

`flask-mcp-native` discovers Flask routes and registers them as MCP tools. Tool calls execute through Flask's normal request stack (`test_client()`), so routing, request parsing, auth hooks, and error handlers behave like normal Flask requests.

**Current line:** `0.2.x` (package `0.2.4`, `main`). Core behavior is covered by tests locally; MCP exposure is security-sensitive—use the safeguards below.

---

## What it does

The [Model Context Protocol](https://modelcontextprotocol.io) (MCP) lets AI agents call your application's functions as tools. FastAPI got its integration first — [`fastapi-mcp`](https://github.com/tadata-org/fastapi_mcp) has 11k+ stars and is used in production. Flask did not.

This library fills the gap — keep your Flask app, get MCP support without migrating frameworks.

**Assets:** [logo.svg](docs/logo.svg) ? [logo-dark.svg](docs/logo-dark.svg) ? [banner.svg](docs/banner.svg)


---

## Security defaults (read first)

MCP tools are executable capabilities. Defaults are intentionally restrictive:

- `read_only=True` by default (only `GET` routes exposed).
- `discover()` / `run()` refuses to auto-expose routes unless you pass `include=[...]` (recommended) or `expose_all=True`.
- `include=[]` means expose nothing (explicit empty allowlist).
- Tool responses are capped (`max_response_bytes`, default `256000`).

Do **not** expose write/admin routes to untrusted agents.

---

## Installation

```bash
pip install flask-mcp-native
```


```python
from flask import Flask
from flask_mcp_native import FlaskMCP

app = Flask(__name__)
