# Aqsa — Audit, Security, Identity & Context

## Implemented modules

- `flask_mcp_native/audit.py`: route/method/signature inspection, optional deep source scan, allow/review/deny findings, readable report, and fail-closed authorization callback.
- `flask_mcp_native/cli.py`: `flask-mcp-audit --app module:app` CLI with deep scan, repeatable auth decorators, allow/deny endpoint patterns, table/JSON output, and file output.
- `flask_mcp_native/auth.py`: `AgentIdentity`, `AgentAuthenticator`, API-key, HS256 JWT, timestamp-checked HMAC-SHA256, and WSGI mTLS authenticators.
- `extension.py`: authenticator integration before authorization/rate limiting/mutation confirmation; verified identity is exposed as `ctx["agent_identity"]` and `g.mcp_agent_identity`; reserved identity context cannot be populated from an ordinary header; audit logs redact credential headers.

## Authentication examples

```python
from flask_mcp_native import FlaskMCP, APIKeyAuthenticator

mcp = FlaskMCP(
    app,
    include=["users.*"],
    authenticator=APIKeyAuthenticator({"replace-with-secret": "worker-17"}),
    authorize=lambda ctx: ctx["agent_identity"].subject == "worker-17",
)
```

Use environment variables or a secret manager for credentials; never hard-code production secrets. JWT supports HS256 only and requires `exp`. HMAC signs the timestamp plus a canonicalized actual tool payload when invoked through `FlaskMCP`. WSGI mTLS requires the reverse proxy/WSGI server to validate the client certificate and populate trusted `SSL_CLIENT_VERIFY` and subject environ values; do not accept these values from HTTP headers.

## Security notes

- Route discovery remains deny-by-default unless an explicit include allowlist or intentional `expose_all=True` is configured. `expose_all=True` now emits a runtime warning.
- Authentication failures return a generic 401 and do not disclose verifier details.
- Authorization, rate-limit and mutation-confirmation hook exceptions fail closed with generic error messages.
- Verified identity is reserved; `context_propagation` cannot map an untrusted header to `g.mcp_agent_identity`.
- Credential-bearing headers are redacted from audit log entries.
- mTLS verification is intended to be called at a trusted WSGI boundary with the actual WSGI environ.

## Verification

The code was syntax-compiled. Standalone smoke tests passed for API key, JWT, HMAC and mTLS authenticator primitives. Full pytest execution is still required in an environment with the project's declared dependencies (`flask`, `mcp`, `pytest`). The current build container does not have Flask/MCP installed and cannot reach package indexes, so the integrated test suite could not be executed here. Do not mark this workstream release-ready until CI passes.


## Security review follow-up (2026-12-29)

- **Trusted WSGI mTLS integration:** `FlaskMCP` accepts an optional
  `trusted_wsgi_environ` mapping or zero-argument provider. This value must be
  supplied by trusted deployment/middleware code; it is never read from MCP
  headers or tool arguments. Only the certificate verification and subject
  fields configured on the authenticator are forwarded to authentication.
  Configure it with the trusted WSGI environ at the MCP transport boundary.
- **Conservative audit authentication detection:** before-request hook names
  are no longer treated as authentication evidence by keyword. A hook is
  recognized only when its exact name is explicitly listed in
  `auth_decorators`.
- **CLI allow override:** `--allow` cannot change a route with detected
  security risks from `deny` to `allow`; the report records that the override
  was ignored.
- Added regression tests for all three review findings, including integrated
  mTLS identity propagation through `FlaskMCP`.

## Reviewer follow-up fixes

- Merged the security integration into the current `dev`-branch `extension.py` baseline while retaining its existing commit-history and trunk Flask-context changes.
- Audit events redact the configured API-key header and configured HMAC timestamp/signature headers, in addition to standard credential headers.
- JWT `exp` and `nbf` claims are validated defensively; malformed values raise `AuthenticationError` rather than leaking `ValueError`, `TypeError`, or `OverflowError`.
- Added regression tests for custom credential-header redaction and malformed JWT time claims.


## Telemetry / OTel / Replay hardening

- `FlaskMCP(..., telemetry=True)` emits metadata-only SIEM JSONL events to stderr. A callable such as `telemetry=events.append` can be used as a structured sink; sink failures fall back to stderr and do not interrupt tool execution.
- Events include `trace_id`, `payload_sha256`, hook decisions, policy decisions, auth method, branch/commit IDs and replay flags. Raw request bodies, headers, and credentials are excluded from SIEM events. Audit/recording payloads recursively redact common secret-bearing fields, and credential headers remain redacted.
- OpenTelemetry spans use `mcp.tool.*`, `mcp.branch.fork`, and `mcp.branch.commit` names when `opentelemetry-api` is installed; otherwise span operations are no-op safe.
- Recorded calls mark replay events and never restore credential header values; callers must supply fresh credentials through replay overrides when replaying an authenticated operation.
- Install optional tracing support with `pip install flask-mcp-native[telemetry]`.
