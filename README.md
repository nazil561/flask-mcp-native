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
```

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
