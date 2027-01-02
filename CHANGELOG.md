# Changelog

All notable changes to this project are documented in this file.

## Unreleased

### Changed
- Route discovery now matches whole, case-sensitive Flask endpoints and URL templates. Review include and exclude patterns that relied on partial matches or dot/underscore substitution. Blueprint static routes and non-dispatchable rules are skipped.
- Route tools use Werkzeug converters and reject parameter values that select another view. The manifest mirrors MCP input schemas and includes successful response schemas for supported annotations. See the [support matrix and migration notes](docs/schema-discovery.md).

## 0.2.6 - 2026-12-31

### Added
- Pre-flight route auditing (`audit_routes`, `Finding`) and `flask mcp-audit` CLI command (entry point) for scanning routes before MCP exposure (#5).
- Blueprint-native namespacing, glob include/exclude, MethodView grouping, custom URL converter support, WSGI middleware awareness, and route-map hot reload with a Blinker `flask-mcp-routes-changed` signal.
- Agent context propagation from selected headers into `flask.g`.
- Multi-ecosystem schema providers: `PydanticSchemaProvider`, `MarshmallowSchemaProvider`, `SmorestSchemaProvider`, `RestxSchemaProvider`, `DocstringSchemaProvider`, and `TypeHintSchemaProvider`.
- Composite tools, tool contracts, policy engine, per-tool token budgets, structured audit log, mock mode with fixtures, replay, snapshots, and OpenAPI 3 export.
- Brand assets: `logo.svg` and `docs/banner.svg`.
- Data-level Policy Engine (`DataPolicy`, `apply_data_policy`, `compile_data_policies`): key/path/regex redaction, `allow_fields`/`deny_fields` with `*` wildcards, per-path and default array limits, applied on a deep copy before byte capping and token counting; configurable via `data_policy`, `data_policy_per_tool`, or inline entries in `policies=[...]`.
- Real `tiktoken` token counting (`get_token_counter`, optional extra `[tokens]`, `token_encoding="cl100k_base"`) and opt-in structural truncation (`token_truncation=True`, `truncate_to_token_budget`) that shrinks arrays, drops fields, then shortens strings by tokens, always returning valid JSON with `truncated`, `tokens`, and `budget`; default over-budget behavior remains HTTP 413.
- Data policies and token budgets now also apply to results from `mcp.call()` on manual `@mcp.tool` and `compose()` tools.

### Fixed
- Hardened FlaskMCP security hooks and route handling around pre-flight auditing (#5).
- Removed UTF-8 BOM from the core extension module.
- Replaced the broken OpenTelemetry stub with no-op-safe span handling.
- Fixed undefined-name collision in namespaced tool naming.
- Made schema-provider selection deterministic and stopped generated schemas from overwriting provider-derived schemas.
- Corrected Marshmallow and Python type-hint schema types.

### Tests
- 95+ tests passing locally (includes audit/CLI/route-hook/policy coverage).

## 0.2.5 - 2026-12-21

### Added
- Opt-in sandbox branching (`branchable=True`): `mcp.branch()` (optional auto-generated `name`; branch attributes `.id`, `.name`, `.created_at`, `.parent`), synchronous `mcp.call(..., branch=...)` where `branch` is a reserved kwarg accepting an id, name, or `Branch`, `mcp.diff()`, `mcp.commit()`, `mcp.rewind()` (safe no-op when already rewound or committed), and `mcp.close_branch()` (rewind plus free memory).
- `BranchDiff` dataclass with `branch_id`, `name`, `mutations`, `risk`, `reversible`, `simulated_side_effects`, and `to_dict()`.
- `StateAdapter` (`snapshot()`, `restore(snapshot)`, `apply(snapshot)`) and `SideEffectInterceptor` (`record(event)`, `events()`, `replay(events)`, `discard()`), both no-op by default.
- `CommitDeniedError` when `commit_authorize` returns `False`.
- Branch-local `flask.g` sync per branch call via a branch-local application context.

### Changed
- `__version__` 0.2.4 -> 0.2.5.

### Limitations
- Cannot roll back arbitrary external API calls without an interceptor.
- Cannot roll back arbitrary module globals or background threads.
- Cannot roll back file writes without a filesystem interceptor.
- Cannot automatically roll back ORM writes without a configured `StateAdapter`.
- The fork covers the Werkzeug test client cookie dict carrying Flask's default signed session cookie; there is no separate session store by default, and cookies and session are not two independent forked stores.

## 0.2.4 - 2026-12-14

### Fixed
- Corrected the MCP compatibility floor to `mcp>=1.22,<3.0`; older MCP releases either lack the FastMCP API or break against current Pydantic.
- Added a CI matrix across MCP `1.22`, `1.26`, `2.0`, and `2.3`.
- Manual-only `FlaskMCP(app)` setups no longer fail discovery when only `@mcp.tool` functions are registered.
- `init_app()` now removes route-derived tools from the previous app before rediscovery, preventing stale names and docstrings.
- Safeguard hooks now receive `body`, `form`, `data`, and `headers` in their context for payload-aware authorization.

### Changed
- Version is now sourced from `flask_mcp_native/__init__.py` by Hatch instead of being duplicated in `pyproject.toml`.
- Excluded development scripts from source distributions.

## 0.2.3 - 2026-12-08

### Fixed
- MCP SDK 2.x compatibility (`FastMCP` renamed to `MCPServer`) while keeping 1.x support.
- CI/test compatibility across supported MCP versions.

## 0.2.2 - 2026-12-08

### Added
- `rate_limit_scope` ("global" or "tool") for per-tool throttling.
- `require_mutation_confirmation` fail-closed option for mutating methods.

### Docs
- Clarified safeguard context fields and process-local limits in README.

## 0.2.1 - 2026-12-08

### Added
- MCP-layer safeguards: `authorize(ctx)`, `rate_limit_per_minute`, `confirm_mutations(ctx)`.
- Tool-call support for `form`, `data`, and `headers` (in addition to `body`/`query`).
- `flask-mcp-native[async]` extra (asgiref) and clearer async-view runtime error.

### Fixed
- DELETE routes can carry body/form/data like other mutating methods.
- Tool execution errors are returned as structured tool errors instead of crashing.

## 0.2.0 - 2026-12-08

### Security / breaking
- `discover()`/`run()` now refuses to expose routes unless `include=[...]` is provided or `expose_all=True` is set explicitly (deny-by-default exposure).
- Default remains `read_only=True` (GET-only).

### Fixed / hardened
- Persistent Flask test client (cookies/session persist across tool calls).
- Idempotent route discovery (no duplicate tool registration on repeated `discover()`).
- Per-method tool registration (GET+POST no longer collapsed).
- Structured error returns for HTTP 4xx/5xx; preserve non-200 2xx status codes.
- Response body size cap (`max_response_bytes`, default 256k) to protect agent context.
- Query params supported; body only sent when provided (avoids 415 on empty POST).
- Tool name sanitization and collision checks for manual `@mcp.tool(...)`.
- Path params URL-quoted safely when building request paths.

## [0.1.0] - 2026-12-01
- Initial release.
- Auto-discovery of Flask routes as MCP tools.
- Typed URL converters -> typed tool arguments.
- POST/PUT/PATCH body passed as `body: dict`.
- Manual `@mcp.tool` registration.
- stdio transport.
