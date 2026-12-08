# flask-mcp-native

> Expose a Flask application as an MCP server with one line of code.

[![PyPI version](https://img.shields.io/pypi/v/flask-mcp-native.svg)](https://pypi.org/project/flask-mcp-native/)
[![Python versions](https://img.shields.io/pypi/pyversions/flask-mcp-native.svg)](https://pypi.org/project/flask-mcp-native/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![tests](https://github.com/nazil561/flask-mcp-native/actions/workflows/test.yml/badge.svg)](https://github.com/nazil561/flask-mcp-native/actions/workflows/test.yml)

**Status:** `v0.1.1` — early release. Core is tested. See [Limitations](#limitations-v011) before production use.

> **Security defaults (v0.2 behavior on main):** `read_only=True` (GET only) and `discover()`/`run()` refuses to expose routes unless you pass `include=[...]` (recommended) or `expose_all=True`. This prevents accidental exposure of unintended endpoints.

---

## Why this exists

The [Model Context Protocol](https://modelcontextprotocol.io) (MCP) lets AI agents call your application's functions as tools. FastAPI got its integration first — [`fastapi-mcp`](https://github.com/tadata-org/fastapi_mcp) has 11k+ stars. Flask did not.

| Feature | `fastapi-mcp` (FastAPI) | `flask-mcp-native` (Flask) |
| :--- | :--- | :--- |
| Route auto-discovery | ✅ | ✅ |
| Typed tool arguments | ✅ | ✅ (from URL converters) |
| stdio transport | ✅ | ✅ |
| HTTP/SSE transport | ✅ | roadmap |
| Auth | ✅ | bring your own (Flask hooks run) |
| Framework | FastAPI (ASGI) | Flask (WSGI) |

The alternative was: migrate to FastAPI, or hand-write an MCP server duplicating every route. This is the third option — keep Flask, get MCP.

---

## Installation

```bash
pip install flask-mcp-native
```

---

## Quick start

```python
from flask import Flask
from flask_mcp_native import FlaskMCP

app = Flask(__name__)
mcp = FlaskMCP(app, name="my-api", include=["hello", "add"])  # explicit allowlist (recommended)

@app.route("/hello/<name>")
def hello(name: str):
    """Say hello to someone."""
    return {"message": f"Hello, {name}!"}

@app.route("/add/<int:a>/<int:b>")
def add(a: int, b: int):
    """Add two numbers."""
    return {"result": a + b}

if __name__ == "__main__":
    mcp.run()  # stdio transport
```

Run it:

```bash
python app.py
```

Each route becomes an MCP tool. URL converters (`int`, `float`, `path`, `string`, `uuid`) are mapped to typed tool arguments.

### Manual tool registration

```python
@mcp.tool
def multiply(x: int, y: int) -> int:
    """Multiply two numbers."""
    return x * y
```

### POST / query params

- `POST`/`PUT`/`PATCH` routes accept a `body` argument (JSON).
- All routes accept an optional `query` dict for query-string parameters.

```python
@app.route("/items", methods=["POST"])
def create_item():
    data = request.get_json(silent=True) or {}
    return {"created": data}, 201
```

### Controlling exposure (important)

The library is **deny-by-default for discovery**. Pick what to expose:

```python
mcp = FlaskMCP(app, include=["hello", "add"])                      # recommended: explicit allowlist (GET-only by default)
mcp = FlaskMCP(app, include=["hello", "items"], read_only=False)   # allow mutating routes too (explicit)
mcp = FlaskMCP(app, expose_all=True)                                  # expose all GET routes (use only for trusted/local dev)
mcp = FlaskMCP(app, expose_all=True, read_only=False)                 # expose everything (dangerous; avoid for agents)
```

### MCP-layer safeguards (optional but recommended)

```python
mcp = FlaskMCP(
    app,
    include=["hello", "add"],
    authorize=lambda ctx: ctx["tool"] in {"hello", "add"},   # deny/allow per call
    rate_limit_per_minute=60,                                # per-process throttle
    rate_limit_scope="tool",                                 # "global" (default) or "tool"
    require_mutation_confirmation=True,                      # fail-closed for mutating methods
    confirm_mutations=lambda ctx: my_approval_flow(ctx),     # optional custom confirmation hook
    max_response_bytes=256_000,                              # cap tool output size
)
```

Notes:
- `authorize` / `confirm_mutations` receive a context dict (`tool`, `method`, `endpoint`, `rule`, `path`, `query`, `has_body`).
- For mutating routes, tool calls accept `body=`, `form=`, `data=`, and `headers=`.
- Safeguards are **process-local** (good for a single MCP server process). For multi-worker/networked deployments, enforce auth/rate-limits at the infrastructure layer too.

`include` entries may be endpoint names or route rules (e.g. `"/hello/<name>"`).

`include` entries may be endpoint names or route rules (e.g. `"/hello/<name>"`).

---

## How it works

- Discovers Flask routes from `app.url_map` and registers them as MCP tools (FastMCP).
- Invokes routes through Flask's `test_client()` so the normal Flask stack runs: `before_request`, auth, error handlers, status codes, and JSON parsing.
- Tool names are sanitized (`[a-zA-Z0-9_-]`); multi-method routes get per-method tools.

---

## Limitations (v0.1.1)

- **stdio transport only.** HTTP/SSE transport is not implemented yet.
- **Auth/rate-limit/confirmation hooks (built-in):** use `authorize=`, `rate_limit_per_minute=`, and `confirm_mutations=` for MCP-layer controls. Flask `before_request` / auth decorators still run because routes execute through Flask's stack.
- **Schema is basic.** Argument types come from URL converters; request/response bodies are not fully JSON-schema-described (but tools accept `body`/`form`/`data`/`headers` where relevant).
- **Sync WSGI execution.** Route calls run in a worker thread via a persistent Flask test client (cookies/session persist across tool calls). A global per-process lock serializes client calls for safety.
- **Exposure:** `read_only=True` by default and `include=` (allowlist) is required unless `expose_all=True` is set explicitly. Do not expose destructive routes to agents without confirmation.
- **Response size:** tool responses are capped (`max_response_bytes`, default 256k) to avoid blowing agent context/memory.
- **Async Flask views:** supported when Flask async support is installed (`pip install flask-mcp-native[async]` / `flask[async]`).

---

## Development

```bash
pip install -e ".[dev]"
pytest -q
```

## License

Apache-2.0. See [LICENSE](LICENSE).
