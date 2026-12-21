<div align="center">

# 🧪 **flask-mcp-native**

<p align="center">
  <a href="https://pypi.org/project/flask-mcp-native/">
    <img src="docs/logo.svg" alt="flask-mcp-native" height="64">
  </a>
</p>

[![PyPI version](https://img.shields.io/pypi/v/flask-mcp-native.svg?color=blue)](https://pypi.org/project/flask-mcp-native/)
[![Python Version](https://img.shields.io/pypi/pyversions/flask-mcp-native.svg?color=orange)](https://pypi.org/project/flask-mcp-native/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Tests](https://img.shields.io/github/actions/workflow/status/nazil561/flask-mcp-native/test.yml.svg)](https://github.com/nazil561/flask-mcp-native/actions/workflows/test.yml)
[![Stars](https://img.shields.io/github/stars/nazil561/flask-mcp-native.svg?style=social)](https://github.com/nazil561/flask-mcp-native/stargazers)
[![fortune](https://img.shields.io/badge/made%20with-Flask-6600ff.svg)](https://flask.palletsprojects.com/)

</div>
[![Python Version](https://img.shields.io/pypi/pyversions/flask-mcp-native.svg?color=orange)](https://pypi.org/project/flask-mcp-native/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Tests](https://img.shields.io/github/actions/workflow/status/nazil561/flask-mcp-native/test.yml.svg)](https://github.com/nazil561/flask-mcp-native/actions/workflows/test.yml)
[![Stars](https://img.shields.io/github/stars/nazil561/flask-mcp-native.svg?style=social)](https://github.com/nazil561/flask-mcp-native/stargazers)
[![fortune](https://img.shields.io/badge/made%20with-Flask-6600ff.svg)](https://flask.palletsprojects.com/)

**Status:** `v0.2.5` — early release. Core is tested. See [Limitations](#limitations-v010) and [Agent Sandbox Branching](#agent-sandbox-branching-v1) before production use.

---

## 🚀 Quick Start

Expose your Flask application as an MCP server with **one line** of code:

```python
from flask import Flask
from flask_mcp_native import FlaskMCP

app = Flask(__name__)
mcp = FlaskMCP(app)

@app.route("/hello")
def hello():
    """Say hello."""
    return {"message": "hi"}

mcp.run()
```

Routes auto-register as MCP tools (lazy discovery at run time).
URL params become typed tool args. POST body becomes a `body: dict`.
Add custom tools with `@mcp.tool`.

📦 **Download the logo:** [logo.svg](docs/logo.svg) | [logo-dark.svg](docs/logo-dark.svg)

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
| Agent sandbox branching | ❌ | ✅ (v0.2.5, opt-in) |

The alternative was: migrate to FastAPI, or hand-write an MCP server duplicating every route. This is the third option — keep Flask, get MCP.

---

## 🛠️ Installation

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

## 📁 Project Structure

```
flask-mcp-native/
├── flask_mcp_native/
│   ├── __init__.py       # Package init, version v0.2.5
│   └── extension.py      # FlaskMCP core implementation
├── docs/
│   ├── logo.svg          # Professional main logo (128×128)
│   └── logo-dark.svg     # Dark mode wordmark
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

---

## Agent Sandbox Branching (v1)

Branching runs tool calls against an isolated sandbox of your application's state. Create a branch, call tools on it, inspect the diff, then commit or rewind. The feature is opt in.

```python
mcp = FlaskMCP(app, include=["cart.*"], read_only=False, branchable=True, state_adapter=None, side_effect_interceptor=None, commit_authorize=None)
branch = mcp.branch(name="sim-1")       # name optional; auto-generated if None
# Branch attributes: .id, .name, .created_at, .parent
result = mcp.call("cart.add", branch=branch.id, user_id=42, item={"sku": "A1", "qty": 2})
diff = mcp.diff(branch.id)              # BranchDiff dataclass; use diff.to_dict() if dict output wanted
mcp.commit(branch.id)                   # raises CommitDeniedError if commit_authorize returns False
mcp.rewind(branch.id)                   # safe no-op if already rewound/committed
mcp.close_branch(branch.id)             # rewind + free memory
```

`branchable=False` is the default. Existing behavior is unchanged unless you opt in.

### Calling tools on a branch

`branch` is a reserved keyword argument of `mcp.call`. It accepts a branch id, a branch name, or a `Branch` object. All other arguments pass through to the view like any tool call.

`mcp.call` is synchronous in Python. MCP-registered tools remain async; only the direct `mcp.call` path blocks.

A branch exposes `.id`, `.name`, `.created_at`, and `.parent`. The `name` argument of `mcp.branch()` is optional and auto-generated when omitted.

### BranchDiff

`mcp.diff(branch.id)` returns a `BranchDiff` dataclass with these fields:

- `branch_id`
- `name`
- `mutations`
- `risk`
- `reversible`
- `simulated_side_effects`

Use `diff.to_dict()` when a plain dict is wanted instead of the dataclass.

### Commit, rewind, and close

- `mcp.commit(branch.id)` applies the branch's mutations. It raises `CommitDeniedError` when `commit_authorize` returns `False`.
- `mcp.rewind(branch.id)` is a safe no-op when the branch was already rewound or committed.
- `mcp.close_branch(branch.id)` rewinds the branch and frees its memory.

### StateAdapter

`StateAdapter` defines three methods: `snapshot()`, `restore(snapshot)`, and `apply(snapshot)`. The default is a no-op adapter. Database state is not forked and not rolled back unless a configured adapter does so. Atomicity provided by an adapter is the adapter's responsibility; the library does not promise a single atomic commit across database, files, and external effects.

### SideEffectInterceptor

`SideEffectInterceptor` defines four methods: `record(event)`, `events()`, `replay(events)`, and `discard()`. The default is a no-op, so `simulated_side_effects` stays `[]` unless the application routes its effects through the interceptor. The library cannot auto-detect or roll back Stripe, S3, webhooks, smtplib, or queues.

### Cookies and session

The fork covers the Werkzeug test client cookie dict, which carries Flask's default signed session cookie. There is no separate session store by default. Cookies and session are not two independent forked stores.

### Branch-local flask.g

Branch calls sync `flask.g` through a branch-local application context. This sync is best effort. It does not cover module globals, background threads, files, or long-lived outer contexts beyond what is synced.

### Non-goals

Branching cannot:

- roll back arbitrary external API calls without an interceptor
- roll back arbitrary module globals or background threads
- roll back file writes without a filesystem interceptor
- automatically roll back ORM writes without a configured StateAdapter
