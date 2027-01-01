<div align="center">

<img src="./docs/logo.svg" alt="flask-mcp-native logo" width="130" height="130" />

# flask-mcp-native

**Zero-Trust Native MCP Server for Flask.**  
Expose any Flask application as a policy-protected, schema-aware, observable, branchable MCP server — without rewriting your stack in FastAPI.

[![PyPI version](https://img.shields.io/pypi/v/flask-mcp-native.svg?style=for-the-badge&logo=pypi&logoColor=white)](https://pypi.org/project/flask-mcp-native/)
[![Downloads](https://img.shields.io/pypi/dm/flask-mcp-native.svg?style=for-the-badge)](https://pypi.org/project/flask-mcp-native/)
[![Python versions](https://img.shields.io/pypi/pyversions/flask-mcp-native.svg?style=for-the-badge&logo=python&logoColor=white)](https://pypi.org/project/flask-mcp-native/)
[![License](https://img.shields.io/badge/License-Apache_2.0-0e9688.svg?style=for-the-badge)](LICENSE)
[![Tests](https://img.shields.io/github/actions/workflow/status/nazil561/flask-mcp-native/test.yml?style=for-the-badge&label=tests)](https://github.com/nazil561/flask-mcp-native/actions/workflows/test.yml)
[![MCP Protocol](https://img.shields.io/badge/MCP-1.x%20%7C%202.x-06b6d4?style=for-the-badge)](https://modelcontextprotocol.io)
[![Coverage](https://img.shields.io/badge/coverage-90%25%2B-10b981?style=for-the-badge)](#-testing--verification-matrix)

[**Killer Feature: Branching**](#-agent-sandbox-branching-transactional-state-forking--rewind) · [**Architecture**](#️-architecture--execution-lifecycle) · [**Installation**](#-installation--extras) · [**Quick Start**](#-quick-start-production-safe-baseline) · [**Examples**](#-complete-workflow-examples) · [**Schema Bridge**](#-multi-ecosystem-schema-bridge) · [**Security**](#-security-model--threat-analysis) · [**Configuration**](#️-complete-configuration-reference)

</div>

---

> [!CAUTION]
> **Zero-Trust Defaults Are Enforced at Runtime.**
> 1. `read_only=True` by default — only `GET` / `HEAD` routes are eligible for exposure.
> 2. Discovery is **deny-by-default** — `discover()` and `run()` refuse to expose routes unless you pass an explicit `include=[...]` allowlist or `expose_all=True`.
> 3. Mutating routes require `read_only=False` **and** fail closed if `require_mutation_confirmation=True` without an approving `confirm_mutations` hook.

---

## 📖 Table of Contents

1. [Why `flask-mcp-native` Exists](#-why-flask-mcp-native-exists)
2. [Feature Matrix & Differentiation](#-feature-matrix--differentiation)
3. [26 Unique Differentiators + Killer Feature](#-26-unique-differentiators--killer-feature)
4. [Architecture & Execution Lifecycle](#️-architecture--execution-lifecycle)
5. [Why `test_client()` Instead of Calling View Functions Directly?](#why-test_client-instead-of-calling-view-functions-directly)
6. [Installation & Extras](#-installation--extras)
7. [Quick Start (Production-Safe Baseline)](#-quick-start-production-safe-baseline)
8. [Client Configuration (Claude Desktop / Cursor / Cline)](#️-client-configuration-claude-desktop--cursor--cline)
9. [Complete Workflow Examples](#-complete-workflow-examples)
10. [Multi-Ecosystem Schema Bridge](#-multi-ecosystem-schema-bridge)
11. [Blueprint-Native Namespacing & Glob Engine](#-blueprint-native-namespacing--glob-engine)
12. [Ambient Agent Context Propagation (`flask.g`)](#-ambient-agent-context-propagation-flaskg)
13. [Token-Aware Output Budgeting & Truncation Semantics](#-token-aware-output-budgeting--truncation-semantics)
14. [Declarative Policy Engine](#️-declarative-policy-engine)
15. [Composite Tools, Sagas & Dry-Run Execution](#-composite-tools-sagas--dry-run-execution)
16. [Tool Contracts (Pre/Postconditions & Output Validation)](#-tool-contracts-prepostconditions--output-validation)
17. [Agent Sandbox Branching (Transactional State Forking & Rewind)](#-agent-sandbox-branching-transactional-state-forking--rewind)
18. [Observability: OpenTelemetry & SIEM Audit Logs](#-observability-opentelemetry--siem-audit-logs)
19. [Distributed Safeguards (Redis Adapter)](#-distributed-safeguards-redis-adapter)
20. [Security Model & Threat Analysis](#-security-model--threat-analysis)
21. [Complete Configuration Reference](#️-complete-configuration-reference)
22. [CallContext Hook Specification](#-callcontext-hook-specification)
23. [Performance Engineering & Concurrency Model](#-performance-engineering--concurrency-model)
24. [Deployment Playbooks](#-deployment-playbooks)
25. [Production Readiness Checklist](#-production-readiness-checklist)
26. [Migration Guide (0.1.x → 0.2.x → 0.3.x → 1.0)](#-migration-guide-01x--02x--03x--10)
27. [Limitations & Explicit Non-Goals](#️-limitations--explicit-non-goals)
28. [Troubleshooting Matrix](#-troubleshooting-matrix)
29. [Testing & Verification Matrix](#-testing--verification-matrix)
30. [Contributing & Specialist Roles](#-contributing--specialist-roles)
31. [License & Citation](#-license--citation)

---

## 🎯 Why `flask-mcp-native` Exists

The Model Context Protocol (MCP) standardized how AI agents invoke external tools. FastAPI got early adoption via `fastapi-mcp`. Flask — which powers massive production codebases, internal platforms, ML dashboards, and legacy WSGI monoliths — had no native bridge.

| Option | Cost | Risk |
| :--- | :--- | :--- |
| **Rewrite in FastAPI** | Days to months | Regressions across middleware, auth, sessions, extensions |
| **Hand-roll an MCP wrapper** | Ongoing maintenance | Schema drift, duplicated auth, security holes |
| **No agent access** | Product stagnation | Tools inaccessible to agentic workflows |
| **`flask-mcp-native`** | **1 line of code** | **Zero migration; zero-trust defaults; transactional sandbox branching** |

`flask-mcp-native` takes the fourth path: **execute routes through Flask's own `test_client()` lifecycle**, preserve `before_request`, sessions, `current_user`, Blueprints, and error handlers, and enforce zero-trust controls before Flask is ever touched.

### Ruthless Positioning

- **Use `flask-mcp-native` if:** You own a Flask app (or WSGI stack) and need MCP tool exposure without rewriting your application, plus stricter security defaults, multi-ecosystem schemas, and **transactional sandbox branching** that `fastapi-mcp` cannot do.
- **Use `fastapi-mcp` if:** You are greenfield on FastAPI/ASGI, need native `Depends()` OAuth 2 passthrough today, or require high-concurrency HTTP MCP transport out of the box.
- **Do not use either if:** You need multi-tenant public internet MCP hosting without an infrastructure auth layer.

---

## 📊 Feature Matrix & Differentiation

Status: ✅ Stable & Tested · 🧪 Beta · 🚧 Roadmap

| Capability | `fastapi-mcp` | `flask-mcp-native` | Status |
| :--- | :---: | :---: | :---: |
| Flask `app.url_map` route discovery | ❌ | ✅ | ✅ |
| Full Flask middleware stack via `test_client()` | ❌ | ✅ | ✅ |
| Multi-ecosystem schema bridge (`Smorest`, `RESTX`, `Marshmallow`, `Pydantic`, hints, docstrings) | ❌ (FastAPI/Pydantic only) | ✅ | 🧪 |
| Blueprint-native hierarchical tool namespacing (`users.get_user`) | ❌ (flat tags) | ✅ | 🧪 |
| Glob allowlist/exclude (`include=["users.*"]`, `exclude=["admin.*"]`) | ❌ | ✅ | ✅ |
| Ambient header → `flask.g` context propagation | ❌ | ✅ | 🧪 |
| Deny-by-default route exposure | ❌ | ✅ | ✅ |
| `read_only=True` default (GET-only) | ❌ | ✅ | ✅ |
| Fail-closed mutation confirmation gate | ❌ | ✅ | ✅ |
| Per-call `authorize` / `rate_limiter` / `confirm_mutations` hooks | Partial (`Depends`) | ✅ | ✅ |
| Token-aware response budgeting (`tiktoken`) | ❌ | ✅ | 🧪 |
| Declarative response Policy Engine (PII redaction, array caps, secret rejection) | ❌ | ✅ | 🧪 |
| Composite multi-route tools with `dry_run` & compensating rollback | ❌ | ✅ | 🧪 |
| Runtime Tool Contracts (pre/postconditions + output schema check) | ❌ | ✅ | 🧪 |
| **Agent Sandbox Branching (`branch` / `diff` / `commit` / `rewind`)** | ❌ (stateless ASGI) | ✅ | 🧪 |
| Mock MCP server mode + fixtures | ❌ | ✅ | 🧪 |
| Session replay & time-travel snapshots | ❌ | ✅ | 🧪 |
| OpenAPI 3 export from Flask routes | ❌ | ✅ | 🧪 |
| Blinker signal hot-reload of tool registry | ❌ | ✅ | 🧪 |
| OpenTelemetry spans + SIEM JSON audit log | ❌ | ✅ | 🧪 |
| Distributed Redis rate-limiter / state adapter | ❌ | ✅ | 🧪 |
| Native `Depends()` / OAuth 2 passthrough | ✅ | ❌ (bring Flask auth) | — |
| HTTP / SSE transport | ✅ | 🚧 (SDK passthrough only) | 🚧 |
| stdio transport | ✅ | ✅ | ✅ |

---

## 🧬 26 Unique Differentiators + Killer Feature

### 🌟 Killer Feature: Agent Sandbox Branching
- **Transactional State Forking & Rewind** — Agent runs destructive multi-step workflows in an isolated shadow branch (cloned CookieJar, `session`, `flask.g`, optional DB `SAVEPOINT`), inspects a semantic `BranchDiff`, then atomically `commit()`s or `rewind()`s with zero session bleed.

### Flask-Native Capabilities (Structurally Impossible in FastAPI)
1. **Blueprint-Native Tool Namespacing** — `users.list`, `admin.users.purge`
2. **Ambient Agent Context Propagation into `g`** — MCP headers flow into `flask.g`, so `@login_required` / `current_user` work unchanged
3. **Multi-Ecosystem Schema Bridge** — Flask-Smorest, Flask-RESTX, Marshmallow, Pydantic, type hints, docstrings → JSON Schema
4. **Blinker Signal Hot-Reload** — rebuild tool registry when `app.url_map` changes without restarting
5. **Custom URL Converter Registry** — Flask converters → typed MCP arguments
6. **MethodView Class Grouping** — class-based HTTP handlers become tool namespaces automatically
7. **WSGI Middleware Policy Enforcement** — inspect/transform responses between agent and route
8. **Full `test_client()` Stack Preservation** — `before_request`, sessions, cookies, extensions, error handlers all execute

### First-of-Their-Kind Features (No Competitor Has These)
9. **Composite Tools** — chain multiple Flask routes into one transactional MCP tool with `dry_run=True`
10. **Token-Aware Output Budgeting** — `max_response_tokens` with pluggable `tiktoken` counter and per-tool budgets
11. **Declarative Policy Engine** — PII redaction, array caps, field stripping, secret-pattern rejection
12. **Tool Contracts** — preconditions, postconditions, `output_schema` verification at call time
13. **OpenTelemetry Spans per Call** — tool, method, route, latency, hook decisions, rate-limit remaining, branch id
14. **Mock MCP Server Mode** — fixture-backed mock server for agent developers
15. **Session Replay & Snapshots** — record and replay sessions for time-travel debugging
16. **Flask → OpenAPI 3 Export** — auto-generate OpenAPI specs directly from Flask routes
17. **Live Introspection API** — `mcp.list_tools()`, `mcp.describe_tool()`, `mcp.registry_stats()`
18. **Per-Tool Token Budgets** — `search`: 2k tokens, `orders.export`: 20k tokens
19. **Glob Include/Exclude** — `include=["users.*"]`, `exclude=["admin.*"]`
20. **Auto Schema Provider Detection** — `schema_provider="auto"`

### Hardened Security Defaults
21. **Deny-by-Default Discovery** — `include=[...]` required; nothing leaks accidentally
22. **Read-Only Default** — `read_only=True` blocks POST/PUT/PATCH/DELETE until opted in
23. **Fail-Closed Mutation Confirmation** — `require_mutation_confirmation=True` + custom approval hook
24. **Token & Byte Caps** — `max_response_bytes` + `max_response_tokens`
25. **Distributed Safeguards** — Redis adapter for shared rate limits and authorization state
26. **Structured Audit Logs** — SIEM-ready JSON events for every call

---

## 🏗️ Architecture & Execution Lifecycle

```mermaid
flowchart TD
    A["MCP Client (Claude Desktop / Cursor / Cline)"] -->|JSON-RPC over stdio| B["MCP Transport Layer"]
    B --> C{"Tool Registered & Allowlisted?"}
    C -- No --> E1["Reject: UnknownTool / NotInAllowlist"]
    C -- Yes --> D["1. Schema & Argument Coercion"]
    D --> F["2. Hook: authorize(ctx)"]
    F -- False or Raises --> E2["Deny: Unauthorized (Fail-Closed)"]
    F -- True --> G["3. Hook: rate_limiter / rate_limit_per_minute"]
    G -- Exceeded --> E3["Deny: RateLimitExceeded"]
    G -- Allowed --> H{"Mutating Method & Confirmation Required?"}
    H -- Yes --> I["4. Hook: confirm_mutations(ctx)"]
    I -- False or Raises --> E4["Deny: MutationNotConfirmed (Fail-Closed)"]
    I -- True --> J["5. Context Prop & Branch Snapshot / Payload Build (body > form > data)"]
    H -- No --> J
    J --> K["6. Flask test_client().open() under per-branch or process RLock"]
    K --> L["Flask Stack: before_request -> auth -> session -> route -> error handlers"]
    L --> M["7. Output Contract Verification"]
    M -- Violation --> E5["Fail: ContractViolation"]
    M -- Pass --> N["8. Policy Engine (Redact / Cap / Strip / Reject Secret)"]
    N --> O["9. Token & Byte Budgeting (max_response_tokens / max_response_bytes)"]
    O --> P["10. Branch Diff (if branch) + Telemetry Span + Audit Log"]
    P --> Q["MCP Tool Result returned to Client"]


## SIEM Telemetry

Enable metadata-only JSONL telemetry with `FlaskMCP(..., telemetry=True)`. Events are written to stderr; pass a callable sink with `telemetry=events.append` to receive structured events. A failed custom sink falls back to stderr. Telemetry records trace IDs, payload hashes, hook/policy decisions, auth method, branch/commit IDs and replay flags without copying request bodies or credentials. Install optional OpenTelemetry API support with `pip install flask-mcp-native[telemetry]`.
