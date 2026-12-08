## 0.2.0 - 2026-06-08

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

# Changelog

## [0.1.0] - 2026-12-01
- Initial release.
- Auto-discovery of Flask routes as MCP tools.
- Typed URL converters -> typed tool arguments.
- POST/PUT/PATCH body passed as `body: dict`.
- Manual `@mcp.tool` registration.
- stdio transport.
