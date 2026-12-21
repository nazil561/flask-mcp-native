<div align="center">

<img src="./docs/banner.svg" alt="flask-mcp-native — Zero-Trust Native MCP Server for Flask" width="100%" />

<br/>

**Zero-Trust Native MCP Server for Flask.**  
Expose your Flask application as a policy-protected, schema-aware, observable MCP server — without rewriting your app in FastAPI.

[![PyPI version](https://img.shields.io/pypi/v/flask-mcp-native.svg?style=for-the-badge&logo=pypi&logoColor=white)](https://pypi.org/project/flask-mcp-native/)
[![Python versions](https://img.shields.io/pypi/pyversions/flask-mcp-native.svg?style=for-the-badge&logo=python&logoColor=white)](https://pypi.org/project/flask-mcp-native/)
[![License](https://img.shields.io/badge/License-Apache_2.0-0e9688.svg?style=for-the-badge)](LICENSE)
[![Tests](https://img.shields.io/github/actions/workflow/status/nazil561/flask-mcp-native/test.yml?style=for-the-badge&label=tests)](https://github.com/nazil561/flask-mcp-native/actions/workflows/test.yml)
[![MCP Protocol](https://img.shields.io/badge/MCP-1.x%20%7C%202.x-06b6d4?style=for-the-badge)](https://modelcontextprotocol.io)
[![Coverage](https://img.shields.io/badge/coverage-90%25%2B-10b981?style=for-the-badge)](#testing--verification-matrix)

[**Architecture**](#-architecture--execution-lifecycle) · [**Quick Start**](#-quick-start) · [**Schema Bridge**](#-multi-ecosystem-schema-bridge) · [**Security Model**](#-security-model--threat-analysis) · [**Feature Matrix**](#-feature-matrix--differentiation) · [**Configuration**](#-complete-configuration-reference) · [**Troubleshooting**](#-troubleshooting-matrix)

</div>

---

> [!CAUTION]
> **Zero-Trust Defaults Are Enforced at Runtime.**
> 1. `read_only=True` by default — only `GET` routes are eligible for exposure.
> 2. Discovery is **deny-by-default** — `discover()` and `run()` refuse to expose routes unless an explicit `include=[...]` allowlist or `expose_all=True` is provided.
> 3. Mutating routes require `read_only=False` **and** fail closed if `require_mutation_confirmation=True` without an approving `confirm_mutations` hook.

---

## 📖 Table of Contents

1. [Why `flask-mcp-native` Exists](#-why-flask-mcp-native-exists)
2. [Feature Matrix & Differentiation](#-feature-matrix--differentiation)
3. [Architecture & Execution Lifecycle](#-architecture--execution-lifecycle)
4. [Installation & Extras](#-installation--extras)
5. [Quick Start (Production-Safe Baseline)](#-quick-start-production-safe-baseline)
6. [Multi-Ecosystem Schema Bridge](#-multi-ecosystem-schema-bridge)
7. [Blueprint-Native Namespacing & Glob Engine](#-blueprint-native-namespacing--glob-engine)
8. [Ambient Agent Context Propagation (`flask.g`)](#-ambient-agent-context-propagation-flaskg)
9. [Token-Aware Output Budgeting & Truncation Semantics](#-token-aware-output-budgeting--truncation-semantics)
10. [Declarative Policy Engine](#-declarative-policy-engine)
11. [Composite Tools, Sagas & Dry-Run Execution](#-composite-tools-sagas--dry-run-execution)
12. [Tool Contracts (Pre/Postconditions & Output Validation)](#-tool-contracts-prepostconditions--output-validation)
13. [Observability: OpenTelemetry & Structured SIEM Audit Logs](#-observability-opentelemetry--structured-siem-audit-logs)
14. [Distributed Safeguards (Redis Adapter)](#-distributed-safeguards-redis-adapter)
15. [Security Model & Threat Analysis](#-security-model--threat-analysis)
16. [Complete Configuration Reference](#-complete-configuration-reference)
17. [CallContext Hook Specification](#-callcontext-hook-specification)
18. [Performance Engineering & Concurrency Model](#-performance-engineering--concurrency-model)
19. [Deployment Playbooks](#-deployment-playbooks)
20. [Production Readiness Checklist](#-production-readiness-checklist)
21. [Migration Guide (0.1.x → 0.2.x → 0.3.x → 1.0)](#-migration-guide-01x--02x--03x--10)
22. [Limitations & Explicit Non-Goals](#-limitations--explicit-non-goals)
23. [Troubleshooting Matrix](#-troubleshooting-matrix)
24. [Testing & Verification Matrix](#-testing--verification-matrix)
25. [Contributing & Specialist Roles (Data / Perf / Security)](#-contributing--specialist-roles)
26. [License & Citation](#-license--citation)

---

## 🎯 Why `flask-mcp-native` Exists

The Model Context Protocol (MCP) standardized how AI agents invoke external tools. FastAPI gained early adoption via `fastapi-mcp`. Flask — which powers massive production codebases, internal platforms, ML dashboards, and legacy monoliths — had no native bridge.

You had three bad options:

| Option | Cost | Risk |
| :--- | :--- | :--- |
| **Rewrite in FastAPI** | Days to months | Regressions across middleware, auth, sessions, extensions |
| **Hand-roll an MCP wrapper** | Ongoing maintenance | Schema drift, duplicated auth, ad-hoc security holes |
| **No agent access** | Product stagnation | Tools inaccessible to agentic workflows |

`flask-mcp-native` takes the fourth path: **execute routes through Flask's own `test_client()` lifecycle**, preserve your `before_request`, sessions, `current_user`, Blueprints, and error handlers, and enforce zero-trust controls before Flask is ever touched.

### Ruthless Positioning (Read Before Choosing)

- **Use `flask-mcp-native` if:** You own a Flask app (or WSGI stack) and need MCP tool exposure without rewriting your application, plus stricter security defaults than `fastapi-mcp`.
- **Use `fastapi-mcp` if:** You are greenfield on FastAPI/ASGI, need native `Depends()` OAuth 2 passthrough today, or require high-concurrency HTTP MCP transport out of the box.
- **Do not use either if:** You need multi-tenant public internet MCP hosting without an infrastructure auth layer.

---

## 📊 Feature Matrix & Differentiation

Status legend: ✅ Stable & Tested · 🧪 Beta · 🚧 Roadmap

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
| OpenTelemetry spans + SIEM JSON audit log | ❌ | ✅ | 🧪 |
| Distributed Redis rate-limiter / state adapter | ❌ | ✅ | 🧪 |
| Blinker signal hot-reload of tool registry | ❌ | ✅ | 🧪 |
| Native `Depends()` / OAuth 2 passthrough | ✅ | ❌ (bring Flask auth) | — |
| HTTP / SSE transport | ✅ | 🚧 (SDK passthrough only) | 🚧 |
| stdio transport | ✅ | ✅ | ✅ |

---

## 🏗️ Architecture & Execution Lifecycle

```mermaid
flowchart TD
    A["MCP Client (Claude Desktop / Cursor / Cline)"] -->|JSON-RPC over stdio| B["MCP Transport Layer"]
    B --> C{"Tool Registered? & Allowlisted?"}
    C -- No --> E1["Reject: UnknownTool / NotInAllowlist"]
    C -- Yes --> D["1. Schema & Argument Coercion"]
    D --> F["2. Hook: authorize(ctx)"]
    F -- False / Raises --> E2["Deny: Unauthorized (Fail-Closed)"]
    F -- True --> G["3. Hook: rate_limiter / rate_limit_per_minute"]
    G -- Exceeded --> E3["Deny: RateLimitExceeded"]
    G -- Allowed --> H{"Mutating Method & require_mutation_confirmation?"}
    H -- Yes --> I["4. Hook: confirm_mutations(ctx)"]
    I -- False / Raises --> E4["Deny: MutationNotConfirmed (Fail-Closed)"]
    I -- True --> J["5. Context Prop & Payload Build (body > form > data)"]
    H -- No --> J
    J --> K["6. Flask test_client().open() under per-process lock"]
    K --> L["Flask Stack: before_request → auth → session → route → error handlers"]
    L --> M["7. Output Contract Verification (if configured)"]
    M -- Violation --> E5["Fail: ContractViolation"]
    M -- Pass --> N["8. Policy Engine (Redact / Cap / Strip / Reject Secret)"]
    N --> O["9. Token & Byte Budgeting (max_response_tokens / max_response_bytes)"]
    O --> P["10. Telemetry Span + Audit Log Event"]
    P --> Q["MCP Tool Result returned to Client"]
