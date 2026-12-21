<p align="center">
  <img src="docs/logo.svg" alt="flask-mcp-native" width="720" />
</p>

<p align="center">Expose Flask routes as MCP tools with minimal glue code.</p>

[![PyPI version](https://img.shields.io/pypi/v/flask-mcp-native.svg)](https://pypi.org/project/flask-mcp-native/)
[![Python versions](https://img.shields.io/pypi/pyversions/flask-mcp-native.svg)](https://pypi.org/project/flask-mcp-native/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![tests](https://github.com/nazil561/flask-mcp-native/actions/workflows/test.yml/badge.svg)](https://github.com/nazil561/flask-mcp-native/actions/workflows/test.yml)

`flask-mcp-native` discovers Flask routes and registers them as MCP tools. Tool calls execute through Flask's normal request stack (`test_client()`), so routing, request parsing, auth hooks, and error handlers behave like normal Flask requests.

**Current line:** `0.2.x` (package `0.2.4`, `main`). Core behavior is covered by tests locally; MCP exposure is security-sensitive—use the safeguards below.

---

## What it does

- **Route auto-discovery** from `app.url_map` (skips `static`).
- **Typed URL args** from Flask converters (`int`, `float`, `path`, `string`, `uuid`).
- **Typed query/body hints (best-effort)** from view function annotations (e.g. `limit: int = 5`, `body: Item`).
- **Manual tools** with `@mcp.tool` for non-route functions.
- **Tool manifest/introspection** with `mcp.list_tools()` and `mcp.describe()`.
- **stdio transport** via `mcp.run()`.
- **Safety controls**: deny-by-default discovery, read-only default, allow/exclude lists, per-call auth hook, rate limiting, mutation confirmation, response size cap.
- **MCP SDK compatibility**: MCP 1.x (`FastMCP`) and 2.x (`MCPServer`) in the supported dependency range (`mcp>=1.22,<3.0`).
- **Flask-native discovery extras**: blueprint namespacing, glob include/exclude, MethodView grouping, custom URL converters, WSGI middleware awareness, and route-map hot reload via Blinker signal or signature check.
- **Multi-ecosystem schemas**: Pydantic, Marshmallow, flask-smorest, flask-restx, docstrings, and type hints.
- **Operational tooling**: policy engine, tool contracts, token budgets, structured audit log, mock mode, fixtures, replay, snapshots, OpenAPI 3 export, and composite tools.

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

Optional async Flask view support:

```bash
pip install "flask-mcp-native[async]"
```

---

## Quick start

```python
from flask import Flask
from flask_mcp_native import FlaskMCP

app = Flask(__name__)
mcp = FlaskMCP(
    app,
    name="my-api",
    include=["hello", "add"],  # explicit allowlist (recommended)
)

@app.get("/hello/<name>")
def hello(name: str):
    """Say hello to someone."""
    return {"message": f"Hello, {name}!"}

@app.get("/add/<int:a>/<int:b>")
def add(a: int, b: int):
    """Add two numbers."""
    return {"result": a + b}

if __name__ == "__main__":
    mcp.run()  # stdio
```

Run:

```bash
python app.py
```

Each allowed route becomes an MCP tool. URL parameters are passed as typed tool arguments.

---

## Exposure control

Discovery is deny-by-default.

```python
# Recommended: explicit allowlist (GET-only by default)
mcp = FlaskMCP(app, include=["hello", "add"])

# Allow mutating routes too (explicit)
mcp = FlaskMCP(app, include=["hello", "create_item"], read_only=False)

# Expose all GET routes (trusted/local dev only)
mcp = FlaskMCP(app, expose_all=True)

# Expose everything (dangerous; avoid for agents)
mcp = FlaskMCP(app, expose_all=True, read_only=False)

# Expose nothing (explicit)
mcp = FlaskMCP(app, include=[])
```

`include` / `exclude` entries can be endpoint names or route rules (for example `"/hello/<name>"`).

---

## Manual tools

Use `@mcp.tool` for functions that are not Flask routes:

```python
@mcp.tool
def multiply(x: int, y: int) -> int:
    """Multiply two numbers."""
    return x * y
```

Manual tools are preserved when `init_app(...)` rebinds the app; route-derived tools are refreshed.

---

## Request inputs (query/body/form/data/headers)

Tool calls support these optional arguments when relevant:

- `query` (`dict`): query-string parameters
- `body` (JSON-serializable): JSON body
- `form` (`dict`): form payload
- `data` (any): raw data payload
- `headers` (`dict`): request headers

For mutating requests, payload precedence is: `body` (JSON) > `form` > `data`.

```python
from flask import Flask, request
from flask_mcp_native import FlaskMCP

app = Flask(__name__)
mcp = FlaskMCP(app, include=["create_item", "search"], read_only=False)

@app.post("/items")
def create_item():
    data = request.get_json(silent=True) or {}
    return {"created": data}, 201

@app.get("/search")
def search():
    return {"q": request.args.get("q", "")}
```

Conceptually, a tool call can pass `body={...}` for POST or `query={"q": "hello"}` for GET.

---

## Typed schema inference (best-effort)

When view signatures include typed parameters, `flask-mcp-native` exposes them in the tool signature and manifest.

```python
from pydantic import BaseModel
from flask import request

class Item(BaseModel):
    name: str
    count: int

@app.get("/search")
def search(limit: int = 5, name: str = ""):
    return {"limit": request.args.get("limit"), "name": request.args.get("name")}

@app.post("/items")
def create(body: Item = None):
    return request.get_json(silent=True) or {}
```

Notes:
- URL/path parameters remain the source of truth for route path args.
- Non-path typed args (not reserved names) are exposed as tool args and merged into `query` when calling the Flask route.
- A typed `body`/`payload` annotation is used as the MCP `body` argument annotation/schema hint.
- Schema detail varies across MCP SDK/Pydantic versions; inspect the real output with `mcp.describe()`.

---

## Tool manifest / introspection

Use the manifest APIs to see exactly what is exposed:

```python
mcp = FlaskMCP(app, name="demo", include=["hello"], read_only=True)
mcp.discover()

print(mcp.list_tools())  # list[dict]
print(mcp.describe())    # {name, version, read_only, expose_all, include, exclude, tools}
```

`list_tools()` / `describe()` include metadata such as:
- `name`, `source` (`route` or `manual`), `description`
- route details: `method`, `rule`, `endpoint`, `parameters`
- `input_schema` when available from the MCP tool object/SDK

Useful for audits, exposure review, and debugging schema generation.

---

## Safeguards (recommended)

```python
mcp = FlaskMCP(
    app,
    include=["hello", "create_item"],
    read_only=False,
    authorize=lambda ctx: ctx["tool"] in {"hello", "create_item"},
    rate_limit_per_minute=60,
    rate_limit_scope="tool",      # "global" (default) or "tool"
    # rate_limiter=my_redis_limiter,  # optional shared limiter; return False to block
    require_mutation_confirmation=True,
    # confirm_mutations=lambda ctx: my_approval_flow(ctx),
    max_response_bytes=256_000,
)
```

### Hook context

`authorize`, `confirm_mutations`, and `rate_limiter` receive a context dict:
`tool`, `method`, `endpoint`, `rule`, `path`, `query`, `has_body`, `body`, `form`, `data`, `headers`.

Behavior:
- `authorize` returns `False`/raises -> call denied.
- `rate_limiter` returns `False`/raises -> call blocked.
- Mutating methods (`POST/PUT/PATCH/DELETE`) can require confirmation.
- `require_mutation_confirmation=True` with no `confirm_mutations` hook = fail-closed deny for mutations.

Built-in rate limiting is **per-process**. For multi-worker/shared deployments, use a shared limiter and enforce limits at infrastructure boundaries too.

---

## How it works

1. Reads Flask routes from `app.url_map`.
2. Filters by `include` / `exclude` / `read_only` / `expose_all`.
3. Registers MCP tools (manual + discovered routes).
4. Translates MCP tool calls into Flask `test_client()` requests.
5. Returns JSON when possible (or text/structured error responses).

Implementation details:
- Tool names are sanitized (`[a-zA-Z0-9_-]`); multi-method routes get per-method names.
- A persistent Flask test client is reused (cookies/session can persist across calls).
- Calls are serialized with a process-local lock.
- Large responses are truncated to `max_response_bytes`.

---

## Advanced capabilities (implemented in this working tree)

These are implemented and covered by tests locally; they are not yet released in PyPI `0.2.4`.

```python
from flask_mcp_native import FlaskMCP, SmorestSchemaProvider, RestxSchemaProvider

mcp = FlaskMCP(
    app,
    name="advanced",
    include=["get_user", "create_user"],
    read_only=False,
    namespace_blueprints=True,
    hot_reload=True,
    context_propagation={"X-Actor": "g.actor"},
    max_response_tokens=8000,
    token_budget_per_tool=2000,
    policies=[{"tool": "secret", "allow": False}],
    contracts={"get_user": {"input_schema": {"type": "object"}}},
    audit_log=lambda event: print(event),
    mode="live",  # or "mock"
    fixtures={"get_user": {"id": 1, "name": "Ada"}},
    record_calls=True,
)
```

- `context_propagation` maps selected request headers into `flask.g`.
- `hot_reload=True` refreshes route tools when the URL map changes; call `mcp.notify_routes_changed()` to emit the Blinker signal `flask-mcp-routes-changed` after dynamic registration.
- `namespace_blueprints=True` prefixes tool names with the owning Flask blueprint.
- `SmorestSchemaProvider` reads `view_schema`; `RestxSchemaProvider` reads `@api.expect(...)`.
- `@mcp.tool(..., contract={...})` attaches a contract; `mcp.openapi()` exports a minimal OpenAPI 3 document.
- `mcp.compose(...)` registers a composite tool with `dry_run` and optional `rollback`.
- `mcp.replay(index=-1, overrides={...})` replays a recorded call from `mcp.snapshot()`.
- `audit_log` receives structured events with `tool`, `method`, `endpoint`, `path`, `status_code`, `duration_ms`, `tokens`, `source`, and `error`.

## Limitations / status

- **Transport:** `stdio` is the default/tested path. `run()` forwards kwargs to the MCP SDK, but HTTP/SSE deployment is not covered by this repo's tests.
- **Schema depth:** best-effort (depends on MCP SDK/Pydantic behavior); not full OpenAPI parity.
- **Safeguards scope:** built-in controls are process-local; distributed deployments need infra-level auth/rate limits/approval.
- **Execution model:** sync WSGI via Flask test client; calls are serialized per process.
- **Async views:** supported when Flask async support is installed (`flask[async]` / `asgiref`).

---

## Production checklist

- [ ] Use an explicit `include=[...]` allowlist.
- [ ] Keep `read_only=True` unless writes are intentionally required.
- [ ] Add `authorize=` for per-call authorization.
- [ ] Keep Flask-side auth/validation in place.
- [ ] Configure `rate_limit_per_minute` and/or `rate_limiter`.
- [ ] Require confirmation for mutating tools.
- [ ] Set `max_response_bytes` appropriately.
- [ ] Enforce network/auth/rate limits at infrastructure for remote or multi-worker deployments.

---

## Development

```bash
pip install -e ".[dev]"
pytest -q
```

Package checks (same as CI package job):

```bash
python -m build
python -m twine check dist/*
```

---

## Migration (0.1.x -> 0.2.x)

```python
# Before (0.1.x): auto-exposed routes by default
mcp = FlaskMCP(app)

# After (0.2.x): explicit allowlist required
mcp = FlaskMCP(app, include=["safe_route_1", "safe_route_2"])

# Local/dev only
mcp = FlaskMCP(app, expose_all=True)
```

---

## License

Apache-2.0. See [LICENSE](LICENSE).
